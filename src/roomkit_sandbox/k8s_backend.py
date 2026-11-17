"""Kubernetes backend for roomkit-sandbox.

Creates lightweight pods with the sandbox image for command execution.
Requires the ``kubernetes`` Python SDK::

    pip install roomkit-sandbox[kubernetes]
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shlex
import time
from typing import Any

from roomkit_sandbox._shared import DEFAULT_IMAGE, ContainerInfo, ExecResult

logger = logging.getLogger("roomkit_sandbox.k8s")

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _env_payload(env: dict[str, str]) -> str:
    """``env`` as the one stdin line :func:`_wrap_command` reads: shell
    ``export`` statements, base64-encoded so the line holds no newline."""
    lines = []
    for key, value in env.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        lines.append(f"export {key}={shlex.quote(value)}")
    return base64.b64encode("\n".join(lines).encode()).decode() + "\n"


def _wrap_command(cmd: list[str], workdir: str, *, reads_env: bool) -> list[str]:
    """The exec argv: ``cd`` into ``workdir``, first exporting the env line
    read from stdin when ``reads_env``. The command itself is ``exec``-ed
    with stdin from ``/dev/null`` so a reader of stdin sees EOF, as it does
    when the exec has no stdin at all."""
    if not workdir and not reads_env:
        return cmd
    parts = []
    if reads_env:
        parts.append(
            'IFS= read -r __rks_env && eval "$(printf %s "$__rks_env" | base64 -d)"'
            " && unset __rks_env"
        )
    if workdir:
        parts.append(f"cd {shlex.quote(workdir)}")
    if len(cmd) == 3 and cmd[0] == "sh" and cmd[1] == "-c":
        run = f"exec sh -c {shlex.quote(cmd[2])}"
    else:
        run = f"exec {shlex.join(cmd)}"
    if reads_env:
        run += " </dev/null"
    parts.append(run)
    return ["sh", "-c", " && ".join(parts)]


#: Phases a pod never leaves: with ``restartPolicy: Never`` it will not run again.
_ENDED_PHASES = frozenset({"Failed", "Succeeded"})


def _hidden_sysfs() -> tuple[list[Any], list[Any]]:
    """The volume and mount that put an empty read-only tmpfs over ``/sys``.

    The runtime then drops its sysfs mount for this path, so nothing a command
    runs can read the node's device attributes.
    """
    from kubernetes.client import V1EmptyDirVolumeSource, V1Volume, V1VolumeMount

    name = "host-sysfs-hidden"
    volume = V1Volume(
        name=name, empty_dir=V1EmptyDirVolumeSource(medium="Memory", size_limit="1Mi")
    )
    return [volume], [V1VolumeMount(name=name, mount_path="/sys", read_only=True)]


def _safe_pod_name(session_id: str) -> str:
    """Convert a session ID to a valid K8s pod name."""
    name = re.sub(r"[^a-z0-9-]", "-", session_id.lower())
    return f"sandbox-{name}"[:63]


def _k8s_label(key: str) -> str:
    """Sanitize a label key to K8s-compatible format (alphanumeric, -, _, .)."""
    label = re.sub(r"[^a-zA-Z0-9_./-]", "-", key)
    label = label.strip("-_.")
    return label[:63] or "label"


def _k8s_label_value(value: str) -> str:
    """Sanitize a label value to K8s-compatible format (alphanumeric, -, _, .)."""
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "-", value)
    sanitized = sanitized.strip("-_.")
    return sanitized[:63] or "value"


class KubernetesSandboxBackend:
    """Kubernetes backend for running sandbox pods.

    Args:
        image: Container image for sandbox pods.
        namespace: Kubernetes namespace.
        service_account: Service account for pods.
        image_pull_secret: Optional image pull secret name.
        hide_host_sysfs: Mount an empty read-only tmpfs over ``/sys``, so a
            command never reads the node's sysfs. Reading some of its files
            hard-freezes some boards (a Rockchip RK3588 did, three times,
            under an agent searching the whole filesystem). On by default.
    """

    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        namespace: str = "luge",
        service_account: str = "default",
        image_pull_secret: str = "",  # nosec B107
        extra_env: dict[str, str] | None = None,
        hide_host_sysfs: bool = True,
    ) -> None:
        self._image = image
        self._namespace = namespace
        self._service_account = service_account
        self._image_pull_secret = image_pull_secret
        self._extra_env = extra_env or {}
        self._hide_host_sysfs = hide_host_sysfs
        self._core_api: Any = None
        self._stream: Any = None
        self._session_pods: dict[str, str] = {}

    def _init_client(self) -> None:
        if self._core_api is not None:
            return
        try:
            from kubernetes import client, config, stream
        except ImportError as exc:
            raise ImportError(
                "kubernetes package required: pip install roomkit-sandbox[kubernetes]"
            ) from exc
        in_cluster = False
        try:
            config.load_incluster_config()
            in_cluster = True
        except config.ConfigException:
            config.load_kube_config()

        if in_cluster:
            # Two things to fix here:
            #
            # 1. Kubelet rotates the projected SA token (~1h via
            #    BoundServiceAccountTokenVolume). The kubernetes client
            #    reads the file once at load_incluster_config() and
            #    caches it; every call past the TTL then 401s.
            #
            # 2. kubernetes-client v36 has an identifier mismatch:
            #    load_incluster_config() writes the token to
            #    api_key["authorization"] (legacy), but the generated
            #    API methods authenticate via auth_settings=
            #    ["BearerToken"] and look up api_key["BearerToken"].
            #    Lookup misses → no Authorization header → 401, even
            #    with a perfectly valid token. The fix is on
            #    kubernetes-client master (writes BearerToken) but
            #    is not in any released version as of v36.0.0.
            #
            # Solution: a per-call refresh hook that re-reads the
            # token AND writes it under the BearerToken identifier
            # the API methods expect. Drop this block once
            # kubernetes-client ships the fix in a release.
            def _refresh_sa_token(cfg):
                try:
                    with open("/var/run/secrets/kubernetes.io/serviceaccount/token") as f:
                        token = f.read().strip()
                    cfg.api_key["BearerToken"] = token
                    cfg.api_key_prefix["BearerToken"] = "Bearer"
                except FileNotFoundError:
                    pass

            default_cfg = client.Configuration.get_default_copy()
            default_cfg.refresh_api_key_hook = _refresh_sa_token
            # Seed once so the first call doesn't depend on the hook
            # firing — some kubernetes-client paths only invoke the
            # hook when api_key already has the identifier.
            _refresh_sa_token(default_cfg)
            client.Configuration.set_default(default_cfg)

        self._core_api = client.CoreV1Api()
        self._stream = stream

    async def create_container(
        self,
        session_id: str,
        labels: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        """Create a sandbox pod and return its name."""
        self._init_client()
        pod_name = _safe_pod_name(session_id)
        await self._create_pod(self._build_pod(pod_name, session_id, labels, env))
        await self._wait_for_pod_ready(pod_name)
        self._session_pods[session_id] = pod_name
        logger.info("Created sandbox pod %s (session=%s)", pod_name, session_id)
        return pod_name

    def _build_pod(
        self,
        pod_name: str,
        session_id: str,
        labels: dict[str, str] | None,
        env: dict[str, str] | None,
    ) -> Any:
        """The pod a session's sandbox runs in."""
        from kubernetes.client import (
            V1Container,
            V1EnvVar,
            V1LocalObjectReference,
            V1ObjectMeta,
            V1Pod,
            V1PodSpec,
            V1ResourceRequirements,
            V1SecurityContext,
        )

        # Build labels (sanitize values — K8s forbids colons etc.)
        k8s_labels = {
            "app": "roomkit-sandbox",
            "session": _k8s_label_value(session_id),
            "managed-by": "roomkit-sandbox",
        }
        for k, v in (labels or {}).items():
            k8s_labels[_k8s_label(k)] = _k8s_label_value(v)

        # Build env vars
        merged_env = dict(self._extra_env)
        if env:
            merged_env.update(env)
        env_vars = [V1EnvVar(name=k, value=v) for k, v in merged_env.items()]
        volumes, mounts = _hidden_sysfs() if self._hide_host_sysfs else (None, None)

        return V1Pod(
            metadata=V1ObjectMeta(name=pod_name, labels=k8s_labels),
            spec=V1PodSpec(
                restart_policy="Never",
                service_account_name=self._service_account,
                image_pull_secrets=(
                    [V1LocalObjectReference(name=self._image_pull_secret)]
                    if self._image_pull_secret
                    else None
                ),
                volumes=volumes,
                containers=[
                    V1Container(
                        name="sandbox",
                        image=self._image,
                        command=["tail", "-f", "/dev/null"],
                        working_dir="/workspace",
                        env=env_vars,
                        resources=V1ResourceRequirements(
                            requests={"cpu": "0.5", "memory": "256Mi"},
                            limits={"cpu": "1", "memory": "512Mi"},
                        ),
                        security_context=V1SecurityContext(run_as_user=1000),
                        volume_mounts=mounts,
                    )
                ],
            ),
        )

    async def _create_pod(self, pod: Any) -> None:
        """Create ``pod``, or keep the live pod that already holds its name.

        A pod that holds the name but has ended is replaced: a sandbox pod never
        restarts, so once its node rebooted under it, it stays ``Failed`` for
        good, and reusing it failed every later command of its session.
        """
        name = pod.metadata.name
        try:
            await asyncio.to_thread(self._core_api.create_namespaced_pod, self._namespace, pod)
            return
        except Exception as e:
            if "AlreadyExists" not in str(e):
                raise
        phase = await self._phase(name)
        if phase not in _ENDED_PHASES:
            logger.warning("Pod %s already exists, reusing", name)
            return
        logger.warning("Pod %s has ended (%s), replacing it", name, phase)
        await self._delete_and_wait(name)
        await asyncio.to_thread(self._core_api.create_namespaced_pod, self._namespace, pod)

    async def _phase(self, pod_name: str) -> str | None:
        """The pod's phase, or ``None`` once it is gone."""
        try:
            pod = await asyncio.to_thread(
                self._core_api.read_namespaced_pod, pod_name, self._namespace
            )
        except Exception as e:
            if "not found" in str(e).lower():
                return None
            raise
        return pod.status.phase

    async def _delete_and_wait(self, pod_name: str, timeout: int = 60) -> None:
        """Delete ``pod_name`` and return once the name is free again."""
        try:
            await asyncio.to_thread(self._core_api.delete_namespaced_pod, pod_name, self._namespace)
        except Exception as e:
            if "not found" not in str(e).lower():
                raise
        start = time.monotonic()
        while await self._phase(pod_name) is not None:
            if time.monotonic() - start > timeout:
                raise TimeoutError(f"Pod {pod_name} still present {timeout}s after deletion")
            await asyncio.sleep(1)

    async def _wait_for_pod_ready(self, pod_name: str, timeout: int = 60) -> None:
        """Wait for pod to reach Running state."""
        start = time.monotonic()

        while True:
            try:
                pod = await asyncio.to_thread(
                    self._core_api.read_namespaced_pod,
                    pod_name,
                    self._namespace,
                )
                if pod.status.phase == "Running":
                    if pod.status.container_statuses:
                        for cs in pod.status.container_statuses:
                            if cs.name == "sandbox" and cs.ready:
                                return
                elif pod.status.phase in ("Failed", "Succeeded"):
                    raise RuntimeError(f"Pod {pod_name} is in {pod.status.phase} state")
            except Exception as e:
                if "not found" not in str(e).lower():
                    raise

            if time.monotonic() - start > timeout:
                raise TimeoutError(f"Pod {pod_name} not ready after {timeout}s")
            await asyncio.sleep(1)

    async def exec_command(
        self,
        container_id: str,
        cmd: list[str],
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> ExecResult:
        """Execute a command in a sandbox pod.

        ``env`` never appears in the exec request: the request only carries a
        fixed wrapper, and the values are written to the exec's stdin as one
        base64 line that the wrapper reads, exports, then runs the command with
        stdin from ``/dev/null``. A value in the command would reach the API
        server's request log and the wrapping shell's command line (``ps``).
        """
        self._init_client()

        payload = _env_payload(env) if env else None
        exec_cmd = _wrap_command(cmd, workdir, reads_env=payload is not None)

        def _exec_blocking() -> ExecResult:
            resp = self._stream.stream(
                self._core_api.connect_get_namespaced_pod_exec,
                container_id,
                self._namespace,
                command=exec_cmd,
                container="sandbox",
                stderr=True,
                stdin=payload is not None,
                stdout=True,
                tty=False,
                _preload_content=False,
            )
            if payload is not None:
                resp.write_stdin(payload)
            stdout = ""
            stderr = ""
            while resp.is_open():
                resp.update(timeout=1)
                if resp.peek_stdout():
                    stdout += resp.read_stdout()
                if resp.peek_stderr():
                    stderr += resp.read_stderr()
            return ExecResult(
                exit_code=resp.returncode or 0,
                stdout=stdout,
                stderr=stderr,
            )

        return await asyncio.wait_for(
            asyncio.to_thread(_exec_blocking),
            timeout=timeout,
        )

    async def container_exists(self, container_id: str) -> bool:
        """Check if a pod exists and is running."""
        self._init_client()
        try:
            pod = await asyncio.to_thread(
                self._core_api.read_namespaced_pod,
                container_id,
                self._namespace,
            )
            return pod.status.phase == "Running"
        except Exception:
            return False

    async def find_container(self, session_id: str) -> str | None:
        """Find a running pod by session ID label."""
        # Check cache first
        pod_name = self._session_pods.get(session_id)
        if pod_name and await self.container_exists(pod_name):
            return pod_name

        self._init_client()
        try:
            safe_session = _k8s_label_value(session_id)
            pods = await asyncio.to_thread(
                self._core_api.list_namespaced_pod,
                namespace=self._namespace,
                label_selector=f"session={safe_session},managed-by=roomkit-sandbox",
            )
            for pod in pods.items:
                if pod.status.phase == "Running":
                    self._session_pods[session_id] = pod.metadata.name
                    return pod.metadata.name
        except Exception as e:
            logger.error("Error finding pod by session %s: %s", session_id, e)
        return None

    async def list_containers(self, labels: dict[str, str] | None = None) -> list[ContainerInfo]:
        """Every sandbox pod this backend manages, narrowed by ``labels``.

        Keys and values go through the same sanitizer ``create_container``
        applied, so a filter spelled like the labels handed in at creation
        matches the pod. Every phase is reported: a ``Pending`` or ``Failed``
        pod is still one to show and to delete.
        """
        self._init_client()
        selectors = ["managed-by=roomkit-sandbox"]
        selectors += [f"{_k8s_label(k)}={_k8s_label_value(v)}" for k, v in (labels or {}).items()]
        pods = await asyncio.to_thread(
            self._core_api.list_namespaced_pod,
            namespace=self._namespace,
            label_selector=",".join(selectors),
        )
        infos: list[ContainerInfo] = []
        for pod in pods.items:
            meta = pod.metadata
            pod_labels = dict(getattr(meta, "labels", None) or {})
            created = getattr(meta, "creation_timestamp", None)
            infos.append(
                ContainerInfo(
                    container_id=meta.name,
                    session_id=pod_labels.get("session"),
                    labels=pod_labels,
                    status=str((pod.status.phase if pod.status else None) or "unknown").lower(),
                    created_at=created.isoformat() if created is not None else None,
                )
            )
        return infos

    async def delete_container(self, container_id: str) -> None:
        """Delete a sandbox pod."""
        self._init_client()
        try:
            await asyncio.to_thread(
                self._core_api.delete_namespaced_pod,
                container_id,
                self._namespace,
            )
            # Clean up cache
            self._session_pods = {k: v for k, v in self._session_pods.items() if v != container_id}
            logger.info("Deleted sandbox pod %s", container_id)
        except Exception:
            logger.warning("Failed to delete pod %s", container_id, exc_info=True)
