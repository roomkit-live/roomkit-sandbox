"""Tests for KubernetesSandboxBackend using mocked K8s client."""

from __future__ import annotations

import asyncio
import base64
import json
import shlex
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from roomkit_sandbox import ExecNotStartedError
from roomkit_sandbox._shared import KEEP_ALIVE
from roomkit_sandbox.k8s_backend import (
    KubernetesSandboxBackend,
    _k8s_label,
    _k8s_label_value,
    _safe_pod_name,
)


def test_safe_pod_name():
    assert _safe_pod_name("sandbox:user123") == "sandbox-sandbox-user123"
    assert _safe_pod_name("test.session") == "sandbox-test-session"
    assert len(_safe_pod_name("a" * 100)) <= 63


def test_k8s_label():
    assert _k8s_label("app.tenant_id") == "app.tenant_id"
    assert _k8s_label("simple") == "simple"
    assert _k8s_label("key with spaces") == "key-with-spaces"
    assert len(_k8s_label("a" * 100)) <= 63


def test_k8s_label_value():
    assert _k8s_label_value("simple") == "simple"
    assert _k8s_label_value("sandbox:user123") == "sandbox-user123"
    assert _k8s_label_value("a-b_c.d") == "a-b_c.d"
    assert _k8s_label_value("has spaces!") == "has-spaces"
    assert len(_k8s_label_value("a" * 100)) <= 63


class MockPodStatus:
    def __init__(self, phase="Running", ready=True):
        self.phase = phase
        self.container_statuses = [MockContainerStatus(ready=ready)] if ready is not None else None


class MockContainerStatus:
    def __init__(self, ready=True):
        self.name = "sandbox"
        self.ready = ready


class MockPodMetadata:
    def __init__(self, name="test-pod", deleting=False):
        self.name = name
        self.uid = str(uuid4())
        self.deletion_timestamp = datetime.now(UTC) if deleting else None


class MockPod:
    def __init__(self, name="test-pod", phase="Running", ready=True, deleting=False):
        self.metadata = MockPodMetadata(name, deleting)
        self.status = MockPodStatus(phase, ready)


class MockPodList:
    def __init__(self, items=None):
        self.items = items or []


class MockCoreApi:
    def __init__(self):
        self.created_pods = []
        self.created_specs = []
        self.deleted_pods = []
        self.deletion_error = None
        self.on_a_dead_node = set()
        self._pods = {}

    def connect_get_namespaced_pod_exec(self, *args, **kwargs):
        pass

    def create_namespaced_pod(self, namespace, pod):
        name = pod.metadata.name
        if name in self._pods:
            # What the API server answers for a taken name.
            raise Exception('(409) Reason: Conflict ... "reason":"AlreadyExists"')
        self.created_pods.append(name)
        self.created_specs.append(pod)
        self._pods[name] = MockPod(name)

    def read_namespaced_pod(self, name, namespace):
        if name in self._pods:
            return self._pods[name]
        raise Exception("not found")

    def list_namespaced_pod(self, namespace, label_selector=""):
        return MockPodList(list(self._pods.values()))

    def delete_namespaced_pod(self, name, namespace, body=None):
        if body is not None and body.preconditions.uid != self._pods[name].metadata.uid:
            raise Exception("(409) Reason: Conflict ... Precondition failed: UID in precondition")
        if self.deletion_error is not None:
            raise self.deletion_error
        self.deleted_pods.append(name)
        # A node that is down never confirms: only a deletion without grace ends.
        if name not in self.on_a_dead_node or (body and body.grace_period_seconds == 0):
            self._pods.pop(name, None)
            self.on_a_dead_node.discard(name)


# Final statuses as a real cluster sends them (k3s v1.34.3, containerd 2.1.5).
def _exited(code):
    if code == 0:
        return '{"metadata":{},"status":"Success"}'
    message = f"command terminated with exit code {code}"
    return json.dumps(
        {
            "metadata": {},
            "status": "Failure",
            "message": f"command terminated with non-zero exit code: {message}",
            "reason": "NonZeroExitCode",
            "details": {"causes": [{"reason": "ExitCode", "message": str(code)}]},
        }
    )


def _internal_error(message):
    return json.dumps(
        {
            "metadata": {},
            "status": "Failure",
            "message": f"Internal error occurred: {message}",
            "reason": "InternalError",
            "details": {"causes": [{"message": message}]},
            "code": 500,
        }
    )


NO_PROCESS_SLOT = (
    "error executing command in container: failed to exec in container: failed to start exec "
    '"a2d31bd4": OCI runtime exec failed: exec failed: unable to start container process: error '
    "executing setns process: exit status 1; runc init error(s): nsexec-0[2689]: unable to spawn "
    "stage-1: Resource temporarily unavailable"
)
NODE_UNREACHABLE = (
    'error sending request: Post "https://172.20.0.3:10250/exec/sbx/sandbox-cut/sandbox": '
    "proxy error from 127.0.0.1:6443 while dialing 172.20.0.3:10250, code 502: 502 Bad Gateway"
)


class MockStreamResp:
    def __init__(self, stdout="", stderr="", exit_code=0, status=None):
        self._stdout = stdout
        self._stderr = stderr
        self._status = _exited(exit_code) if status is None else status
        self._open = True
        self.stdin_written: list[str] = []

    def write_stdin(self, data):
        self.stdin_written.append(data)

    def read_channel(self, channel):
        assert channel == 3
        return self._status

    def is_open(self):
        was_open = self._open
        self._open = False
        return was_open

    def update(self, timeout=1):
        pass

    def read_stdout(self):
        out = self._stdout
        self._stdout = ""
        return out

    def read_stderr(self):
        err = self._stderr
        self._stderr = ""
        return err


class MockStream:
    def __init__(self, result=None):
        self._result = result or MockStreamResp()
        self.kwargs: dict = {}
        self.apis: list = []

    def stream(self, api_method, *args, **kwargs):
        self.apis.append(api_method.__self__)
        self.kwargs = kwargs
        return self._result


@pytest.fixture
def backend():
    b = KubernetesSandboxBackend(namespace="test")
    b._core_api = MockCoreApi()
    b._new_exec_api = MockCoreApi
    b._stream = MockStream(MockStreamResp(stdout="hello\n", exit_code=0))
    return b


@pytest.mark.asyncio
async def test_create_container(backend):
    pod_name = await backend.create_container("test-session")
    assert pod_name == "sandbox-test-session"
    assert len(backend._core_api.created_pods) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
async def test_a_pod_that_ended_does_not_hold_its_sessions_name(backend, phase):
    """A sandbox pod never restarts, and its name is its session's. Once it has
    ended (its node rebooted under it), the session's next pod takes its place
    rather than waiting on a pod that will never run again."""
    backend._core_api._pods["sandbox-ended"] = MockPod("sandbox-ended", phase=phase, ready=False)

    pod_name = await backend.create_container("ended")

    assert pod_name == "sandbox-ended"
    assert backend._core_api.deleted_pods == ["sandbox-ended"]
    assert backend._core_api.created_pods == ["sandbox-ended"]
    assert await backend.container_exists("sandbox-ended")


@pytest.mark.asyncio
async def test_a_live_pod_holding_the_name_is_reused(backend):
    """Positive control: two creates for one session converge on one pod."""
    await backend.create_container("twice")

    await backend.create_container("twice")

    assert backend._core_api.created_pods == ["sandbox-twice"]
    assert backend._core_api.deleted_pods == []


@pytest.mark.asyncio
async def test_a_pod_being_deleted_serves_no_session(backend):
    """It stays ``Running`` for its whole grace period: the session neither
    finds it nor reuses it, and its next pod waits for the name."""
    backend._core_api._pods["sandbox-going"] = MockPod("sandbox-going", deleting=True)

    assert not await backend.container_exists("sandbox-going")
    assert await backend.find_container("going") is None

    assert await backend.create_container("going") == "sandbox-going"
    assert backend._core_api.created_pods == ["sandbox-going"]
    assert await backend.container_exists("sandbox-going")


@pytest.mark.asyncio
async def test_callers_waiting_for_one_name_converge_on_one_pod(backend):
    """Two agents of one session replace the pod that is going: whoever comes
    second, with the old pod in hand, leaves the new one alone."""
    old = MockPod("sandbox-going", deleting=True)
    backend._core_api._pods["sandbox-going"] = old
    await backend.create_container("going")
    new = backend._core_api._pods["sandbox-going"]

    await asyncio.wait_for(backend._delete_and_wait(old), timeout=5)
    await backend.create_container("going")

    assert backend._core_api._pods["sandbox-going"] is new
    assert backend._core_api.created_pods == ["sandbox-going"]


@pytest.mark.asyncio
async def test_a_name_taken_while_it_was_awaited_is_not_an_error(backend, monkeypatch):
    """Another caller creates the session's pod between the old one's end and
    this caller's own creation."""
    api = backend._core_api
    api._pods["sandbox-going"] = MockPod("sandbox-going", deleting=True)
    delete_and_wait = backend._delete_and_wait

    async def beaten_to_it(pod):
        await delete_and_wait(pod)
        api._pods["sandbox-going"] = MockPod("sandbox-going")

    monkeypatch.setattr(backend, "_delete_and_wait", beaten_to_it)

    assert await backend.create_container("going") == "sandbox-going"
    assert api.created_pods == []


@pytest.mark.asyncio
async def test_a_pod_on_a_dead_node_does_not_hold_its_sessions_name(backend):
    api = backend._core_api
    api._pods["sandbox-dead"] = MockPod("sandbox-dead", deleting=True)
    api.on_a_dead_node.add("sandbox-dead")

    await asyncio.wait_for(backend.create_container("dead"), timeout=5)

    assert api.created_pods == ["sandbox-dead"]


@pytest.mark.asyncio
async def test_a_pod_deleted_before_it_was_ready_is_not_handed_over(backend):
    backend._core_api._pods["sandbox-going"] = MockPod("sandbox-going", deleting=True)
    with pytest.raises(RuntimeError, match="being deleted"):
        await backend._wait_for_pod_ready("sandbox-going")


@pytest.mark.asyncio
async def test_orphaned_processes_have_a_parent_that_reaps_them(backend):
    """The container's own process reaps them, as PID 1: nothing shares or takes
    that place, or a command could kill the process the container ends with."""
    await backend.create_container("reaped")

    (pod,) = backend._core_api.created_specs
    assert pod.spec.containers[0].command == KEEP_ALIVE
    assert not pod.spec.share_process_namespace


def _sys_mounts(pod):
    container = pod.spec.containers[0]
    return [m for m in container.volume_mounts or [] if m.mount_path == "/sys"]


@pytest.mark.asyncio
async def test_a_sandbox_does_not_see_the_hosts_sysfs(backend):
    """A command reading the host's /sys can freeze the board under it (a
    Rockchip RK3588 did, three times): /sys is an empty read-only tmpfs."""
    await backend.create_container("hidden")

    (pod,) = backend._core_api.created_specs
    (mount,) = _sys_mounts(pod)
    assert mount.read_only is True
    (volume,) = [v for v in pod.spec.volumes if v.name == mount.name]
    assert volume.empty_dir.medium == "Memory"


@pytest.mark.asyncio
async def test_the_hosts_sysfs_can_be_left_visible():
    backend = KubernetesSandboxBackend(namespace="test", hide_host_sysfs=False)
    backend._core_api = MockCoreApi()

    await backend.create_container("visible")

    (pod,) = backend._core_api.created_specs
    assert _sys_mounts(pod) == []
    assert not pod.spec.volumes


@pytest.mark.asyncio
async def test_create_container_with_labels(backend):
    pod_name = await backend.create_container("sess1", labels={"app.type": "sandbox"})
    assert pod_name.startswith("sandbox-")


@pytest.mark.asyncio
async def test_exec_command(backend):
    result = await backend.exec_command("sandbox-test", ["rtk", "ls"])
    assert result.exit_code == 0
    assert result.stdout == "hello\n"


@pytest.mark.asyncio
async def test_each_command_has_a_client_of_its_own(backend):
    """``stream`` swaps its client's transport while it connects: two commands
    that overlap on one client could leave it broken for good."""
    await backend.exec_command("sandbox-test", ["ls"])
    await backend.exec_command("sandbox-test", ["ls"])
    first, second = backend._stream.apis
    assert len({id(first), id(second), id(backend._core_api)}) == 3


@pytest.mark.asyncio
async def test_exec_command_without_env_opens_no_stdin(backend):
    await backend.exec_command("sandbox-test", ["rtk", "ls"])
    assert backend._stream.kwargs["stdin"] is False
    assert backend._stream._result.stdin_written == []
    assert backend._stream.kwargs["command"] == ["sh", "-c", "cd /workspace && exec rtk ls"]


@pytest.mark.asyncio
async def test_exec_command_env_travels_on_stdin_not_in_the_request(backend):
    """The exec request (logged by the API server, visible in ``ps``) carries
    only the wrapper; the values go through stdin."""
    secret = "tok'en $HOME"
    await backend.exec_command(
        "sandbox-test", ["sh", "-c", "gh auth status"], env={"TOKEN": secret, "EMPTY": ""}
    )

    command = " ".join(backend._stream.kwargs["command"])
    assert "tok" not in command
    assert backend._stream.kwargs["stdin"] is True
    (line,) = backend._stream._result.stdin_written
    assert line.endswith("\n") and "\n" not in line[:-1]
    assert base64.b64decode(line).decode().splitlines() == [
        f"export TOKEN={shlex.quote(secret)}",
        "export EMPTY=''",
    ]
    assert command.endswith("exec sh -c 'gh auth status' </dev/null")


@pytest.mark.asyncio
async def test_exec_command_refuses_an_invalid_env_name(backend):
    with pytest.raises(ValueError):
        await backend.exec_command("sandbox-test", ["ls"], env={"BAD-NAME": "x"})


@pytest.mark.asyncio
async def test_exec_command_failure(backend):
    backend._stream = MockStream(MockStreamResp(stderr="error", exit_code=1))
    result = await backend.exec_command("sandbox-test", ["rtk", "read", "/bad"])
    assert result.exit_code == 1
    assert result.stderr == "error"


@pytest.mark.asyncio
async def test_a_command_that_did_not_start_says_so_in_full(backend):
    backend._stream = MockStream(MockStreamResp(status=_internal_error(NO_PROCESS_SLOT)))
    with pytest.raises(ExecNotStartedError) as raised:
        await backend.exec_command("sandbox-test", ["echo", "hello"])
    assert NO_PROCESS_SLOT in str(raised.value)


@pytest.mark.asyncio
async def test_an_unreachable_node_is_not_a_command_that_did_not_start(backend):
    """Same channel, same ``InternalError``: only the runtime's own words say
    that the pod refused the command."""
    backend._stream = MockStream(MockStreamResp(status=_internal_error(NODE_UNREACHABLE)))
    with pytest.raises(RuntimeError) as raised:
        await backend.exec_command("sandbox-test", ["echo", "hello"])
    assert not isinstance(raised.value, ExecNotStartedError)
    assert NODE_UNREACHABLE in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error", "said"),
    [
        ("", ConnectionError, "before the command's status"),
        ("not a status", RuntimeError, "not a status"),
    ],
)
async def test_an_exec_without_a_readable_status_is_an_error(backend, status, error, said):
    backend._stream = MockStream(MockStreamResp(status=status))
    with pytest.raises(error, match=said):
        await backend.exec_command("sandbox-test", ["echo", "hello"])


@pytest.mark.asyncio
async def test_container_exists(backend):
    await backend.create_container("exists-test")
    assert await backend.container_exists("sandbox-exists-test")
    assert not await backend.container_exists("nonexistent")


@pytest.mark.asyncio
async def test_find_container(backend):
    await backend.create_container("find-test")
    found = await backend.find_container("find-test")
    assert found == "sandbox-find-test"


@pytest.mark.asyncio
async def test_find_container_not_found(backend):
    found = await backend.find_container("missing")
    assert found is None


@pytest.mark.asyncio
async def test_delete_container(backend):
    await backend.create_container("delete-test")
    await backend.delete_container("sandbox-delete-test")
    assert "sandbox-delete-test" in backend._core_api.deleted_pods


@pytest.mark.asyncio
async def test_a_deletion_reports_what_it_could_not_remove(backend):
    await backend.create_container("delete-test")
    backend._core_api.deletion_error = Exception("(404) Reason: Not Found")
    await backend.delete_container("sandbox-delete-test")

    backend._core_api.deletion_error = Exception("502 Bad Gateway")
    with pytest.raises(Exception, match="502 Bad Gateway"):
        await backend.delete_container("sandbox-delete-test")


@pytest.mark.asyncio
async def test_list_containers_reports_every_managed_pod(backend):
    """The inventory verb: every pod, its labels, its phase, lower-cased."""
    await backend.create_container("inv-a", labels={"app.tenant_id": "t1"})
    await backend.create_container("inv-b", labels={"app.tenant_id": "t2"})

    infos = await backend.list_containers({"app.tenant_id": "t1"})

    # The mock ignores the selector, so the assertion is on the projection.
    names = {info.container_id for info in infos}
    assert {"sandbox-inv-a", "sandbox-inv-b"} <= names
    assert all(info.status == "running" for info in infos)
    assert all(info.session_id is None or isinstance(info.session_id, str) for info in infos)


def test_list_containers_builds_a_sanitized_selector(monkeypatch):
    """Filter keys and values go through the label sanitizer create used."""
    recorded = {}

    class _Api:
        def list_namespaced_pod(self, namespace, label_selector=""):
            recorded["selector"] = label_selector
            return MockPodList([])

    backend = KubernetesSandboxBackend(namespace="ns")
    backend._core_api = _Api()
    backend._stream = MockStream()
    import asyncio

    asyncio.run(backend.list_containers({"app.user_id": "user:1"}))
    assert recorded["selector"] == "managed-by=roomkit-sandbox,app.user_id=user-1"
