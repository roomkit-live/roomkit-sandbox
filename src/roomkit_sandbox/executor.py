"""Container-based SandboxExecutor implementation.

Runs sandbox commands inside lightweight Docker containers using RTK
(https://github.com/rtk-ai/rtk) for token-optimized output.

Supports two modes:

1. **Standalone** — uses the built-in :class:`DockerSandboxBackend`::

       sandbox = ContainerSandboxExecutor(
           image="ghcr.io/roomkit-live/sandbox:latest",
       )

2. **With external backend** — pass any object implementing
   ``create_container``, ``exec_command``, ``container_exists``,
   ``find_container`` and ``delete_container``.  ``exec_command`` must
   return an object with ``exit_code``, ``stdout``, and ``stderr``
   attributes (see :class:`~roomkit_sandbox.ExecResult`)::

       sandbox = ContainerSandboxExecutor(backend=my_backend)
"""

from __future__ import annotations

import asyncio
import logging
import shlex
from typing import Any, Protocol, runtime_checkable

from roomkit.sandbox import SandboxExecutor, SandboxResult
from roomkit.sandbox.tools import SANDBOX_TOOL_SCHEMAS

from roomkit_sandbox._health import command_running, is_stuck
from roomkit_sandbox._shared import DEFAULT_IMAGE, ContainerInfo, ExecNotStartedError, ExecResult
from roomkit_sandbox.commands import CommandBuilder, RtkCommandBuilder

logger = logging.getLogger("roomkit_sandbox")

#: Exit code of a command the runtime could not start (the shell's convention
#: for a command it found and could not run).
_NOT_STARTED_EXIT_CODE = 126

_DISCARDED = (
    "The sandbox could no longer run any command, so it was discarded with everything in "
    "it: files, clones, installed packages. The next command gets a new, empty sandbox. "
    "Cause: "
)


@runtime_checkable
class ContainerBackendProtocol(Protocol):
    """Minimal interface for container backends.

    ``exec_command`` must return an object with ``exit_code: int``,
    ``stdout: str``, and ``stderr: str`` attributes. It may raise
    :class:`~roomkit_sandbox.ExecNotStartedError` when the container could not
    start the command, or set ``out_of_processes`` on its result when the
    command could not start one of its own: the executor then checks whether
    the container still runs anything, and deletes it when it does not.

    ``delete_container`` raises when the container may still be there. One that
    is already gone is not an error.

    ``list_containers`` is the inventory verb: every container this backend
    manages, narrowed by an exact-match label filter. The executor itself
    never calls it — it is for the integrator that has to show or tear down
    what the executor created (a member's containers, a whole tenant's).
    """

    async def create_container(
        self,
        session_id: str,
        labels: dict[str, str] | None = ...,
        env: dict[str, str] | None = ...,
    ) -> str: ...

    async def exec_command(
        self,
        container_id: str,
        cmd: list[str],
        workdir: str = ...,
        env: dict[str, str] | None = ...,
        timeout: int = ...,
    ) -> ExecResult: ...

    async def container_exists(self, container_id: str) -> bool: ...

    async def find_container(self, session_id: str) -> str | None: ...

    async def delete_container(self, container_id: str) -> None: ...

    async def list_containers(self, labels: dict[str, str] | None = ...) -> list[ContainerInfo]: ...


class ContainerSandboxExecutor(SandboxExecutor):
    """Runs sandbox commands via RTK in lightweight Docker containers.

    Args:
        backend: Container backend (Docker, Kubernetes, or any compatible
            implementation).  If ``None``, creates a built-in
            :class:`~roomkit_sandbox.docker_backend.DockerSandboxBackend`.
        image: Docker image for sandbox containers (only used with
            built-in backend).
        session_id: Identifier for container reuse across calls.
            Containers are discovered by label on startup.
        workdir: Working directory inside the container.
        timeout: Default command timeout in seconds.
        setup_commands: Shell commands to run on first container creation
            (e.g. ``["git clone ... /workspace/repo"]``).
        labels: Extra labels for container creation.
        env: Extra environment variables for container creation. Read once,
            when the container is created; per-command values go to
            :meth:`execute`'s ``env``.
    """

    def __init__(
        self,
        backend: Any | None = None,
        image: str = DEFAULT_IMAGE,
        session_id: str | None = None,
        workdir: str = "/workspace",
        timeout: int = 30,
        setup_commands: list[str] | None = None,
        labels: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        command_builder: CommandBuilder | None = None,
    ) -> None:
        self._workdir = workdir
        self._timeout = timeout
        self._setup_commands = setup_commands or []
        self._labels = labels or {}
        self._env = env or {}
        self._session_id = session_id or "roomkit-sandbox"
        self._container_id: str | None = None
        self._lock = asyncio.Lock()
        self._command_builder = command_builder or RtkCommandBuilder()

        if backend is not None:
            self._backend = backend
        else:
            from roomkit_sandbox.docker_backend import DockerSandboxBackend

            self._backend = DockerSandboxBackend(image=image)

    async def _ensure_container(self) -> str:
        """Get or create a sandbox container, returning its ID."""
        async with self._lock:
            # Fast path: cached container still running
            if self._container_id is not None:
                if await self._backend.container_exists(self._container_id):
                    return self._container_id
                self._container_id = None

            # Discovery: find existing container by session label
            found = await self._backend.find_container(self._session_id)
            if found is not None:
                self._container_id = found
                logger.info("Reusing sandbox container %s", found[:12])
                return found

            # Create new container
            container_id = await self._backend.create_container(
                session_id=self._session_id,
                labels=self._labels,
                env=self._env,
            )
            self._container_id = container_id
            await self._run_setup(container_id)
            return container_id

    async def _run_setup(self, container_id: str) -> None:
        """Run the setup commands (e.g. a git clone) in a new container."""
        for cmd_str in self._setup_commands:
            logger.info("Running setup: %s", cmd_str[:80])
            try:
                result = await self._backend.exec_command(
                    container_id,
                    shlex.split(cmd_str),
                    workdir=self._workdir,
                    timeout=self._timeout,
                )
            except ExecNotStartedError as exc:
                logger.warning("Setup command did not start: %s", exc)
                continue
            if result.exit_code != 0:
                logger.warning(
                    "Setup command failed (exit %d): %s",
                    result.exit_code,
                    result.stderr[:200],
                )

    async def _discard_if_stuck(self, container_id: str) -> bool:
        """Delete the container if it no longer runs anything; whether it did.

        A container whose check fails is kept: one that cannot be reached is
        not known to be stuck.
        """
        async with self._lock:
            if self._container_id != container_id:
                return False  # a concurrent call already let go of it
            try:
                if not await is_stuck(self._backend, container_id):
                    return False
                logger.error("Sandbox %s runs no command any more, discarding it", container_id)
                await self._backend.delete_container(container_id)
            except Exception:
                logger.warning("Sandbox %s is kept", container_id, exc_info=True)
                return False
            self._container_id = None
            return True

    async def _starved(self, container_id: str, answer: SandboxResult) -> SandboxResult:
        """``answer``, from a command its container had no process for, with the
        news that the container is gone when it had to be discarded."""
        if not await self._discard_if_stuck(container_id):
            return answer
        return answer.model_copy(update={"error": f"{_DISCARDED}{answer.error}"})

    async def execute(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        *,
        env: dict[str, str] | None = None,
    ) -> SandboxResult:
        """Run a sandbox command in the container.

        ``env`` is set for this command only, on top of the container's own
        environment. It is how a value that changes over the container's
        life (a credential rotated or revoked) reaches the command: ``env``
        at construction is only read when the container is created, and a
        container found again by its session label keeps what it was
        created with.
        """
        container_id = await self._ensure_container()
        args = arguments or {}
        cmd = self._command_builder.build(command, args)

        # Per-call timeout override (e.g. sandbox_bash timeout parameter)
        timeout = args.get("timeout", self._timeout)
        if not isinstance(timeout, int) or timeout <= 0:
            timeout = self._timeout

        try:
            with command_running(container_id):
                result = await self._backend.exec_command(
                    container_id,
                    cmd,
                    workdir=self._workdir,
                    env=env,
                    timeout=timeout,
                )
        except TimeoutError:
            return SandboxResult(
                exit_code=124,
                error=f"Command timed out after {timeout}s",
            )
        except ExecNotStartedError as exc:
            return await self._starved(
                container_id, SandboxResult(exit_code=_NOT_STARTED_EXIT_CODE, error=str(exc))
            )
        except Exception as exc:
            logger.exception("Sandbox command failed: %s", command)
            return SandboxResult(exit_code=1, error=str(exc))

        answer = SandboxResult(
            exit_code=result.exit_code, output=result.stdout, error=result.stderr
        )
        # A backend of the integrator's own may return its own kind of result.
        if getattr(result, "out_of_processes", False):
            return await self._starved(container_id, answer)
        return answer

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Return the full RTK tool catalog."""
        return list(SANDBOX_TOOL_SCHEMAS)

    async def close(self) -> None:
        """Release container reference (does not destroy for reuse)."""
        self._container_id = None
