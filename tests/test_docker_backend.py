"""Tests for DockerSandboxBackend using a fake Docker client."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from roomkit_sandbox import ExecNotStartedError
from roomkit_sandbox._shared import KEEP_ALIVE
from roomkit_sandbox.docker_backend import DockerSandboxBackend

# As Docker 29.8 reports them: the runtime's message is the command's output.
NO_PROCESS_SLOT = (
    b"OCI runtime exec failed: exec failed: unable to start container process: error executing "
    b"setns process: exit status 1; runc init error(s): nsexec-0[1780363]: unable to spawn "
    b"stage-1: Resource temporarily unavailable\r\n"
)
NO_SUCH_EXECUTABLE = (
    b"OCI runtime exec failed: exec failed: unable to start container process: exec: "
    b'"nosuchbinary": executable file not found in $PATH\r\n'
)


class FakeContainers:
    """``client.containers``, with the answer the next exec gives."""

    def __init__(self) -> None:
        self.run_kwargs: dict = {}
        self.answer = SimpleNamespace(exit_code=0, output=(b"hello\n", None))

    def run(self, **kwargs):
        self.run_kwargs = kwargs
        return SimpleNamespace(id="c1", short_id="c1")

    def get(self, container_id):
        return SimpleNamespace(exec_run=lambda *args, **kwargs: self.answer)


@pytest.fixture
def containers():
    return FakeContainers()


@pytest.fixture
def backend(containers):
    backend = DockerSandboxBackend()
    backend._client = SimpleNamespace(containers=containers)
    return backend


async def test_orphaned_processes_have_a_parent_that_reaps_them(backend, containers):
    """The container's own process reaps them, as PID 1: an init in that place
    would leave a command free to kill the process the container ends with."""
    await backend.create_container("reaped")
    assert containers.run_kwargs["command"] == KEEP_ALIVE
    assert not containers.run_kwargs.get("init")


@pytest.mark.parametrize(
    ("exit_code", "message"), [(128, NO_PROCESS_SLOT), (127, NO_SUCH_EXECUTABLE)]
)
async def test_a_command_that_did_not_start_says_so_in_full(
    backend, containers, exit_code, message
):
    containers.answer = SimpleNamespace(exit_code=exit_code, output=(message, None))
    with pytest.raises(ExecNotStartedError) as raised:
        await backend.exec_command("c1", ["echo", "hello"])
    assert str(raised.value) == message.decode().strip()


async def test_a_shell_that_found_no_command_did_start(backend, containers):
    """Positive control: 127 is also what a shell answers."""
    containers.answer = SimpleNamespace(exit_code=127, output=(None, b"sh: nope: not found\n"))
    result = await backend.exec_command("c1", ["sh", "-c", "nope"])
    assert (result.exit_code, result.stderr) == (127, "sh: nope: not found\n")
