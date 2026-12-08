"""Tests for ContainerSandboxExecutor."""

from __future__ import annotations

import asyncio

import pytest
from roomkit.sandbox.tools import SANDBOX_TOOL_PREFIX, SANDBOX_TOOL_SCHEMAS

from roomkit_sandbox import ContainerSandboxExecutor, ExecNotStartedError, _health
from roomkit_sandbox._shared import ExecResult


class MockBackend:
    """In-memory mock backend for testing."""

    def __init__(self) -> None:
        self.created: list[str] = []
        self.executed: list[tuple[str, list[str]]] = []
        self._containers: dict[str, bool] = {}
        self._next_result = ExecResult(exit_code=0, stdout="", stderr="")

    async def create_container(self, session_id, labels=None, env=None):
        cid = f"mock-{session_id}"
        self.created.append(cid)
        self._containers[cid] = True
        return cid

    async def exec_command(self, container_id, cmd, workdir="/workspace", env=None, timeout=30):
        self.executed.append((container_id, cmd))
        self.last_timeout = timeout
        self.last_env = env
        return self._next_result

    async def container_exists(self, container_id):
        return self._containers.get(container_id, False)

    async def find_container(self, session_id):
        cid = f"mock-{session_id}"
        if self._containers.get(cid):
            return cid
        return None

    async def delete_container(self, container_id):
        self._containers.pop(container_id, None)


@pytest.fixture
def backend():
    return MockBackend()


@pytest.fixture
def executor(backend):
    return ContainerSandboxExecutor(
        backend=backend,
        session_id="test-session",
    )


@pytest.mark.asyncio
async def test_tool_definitions(executor):
    defs = executor.tool_definitions()
    assert len(defs) == len(SANDBOX_TOOL_SCHEMAS)
    for d in defs:
        assert d["name"].startswith(SANDBOX_TOOL_PREFIX)


@pytest.mark.asyncio
async def test_execute_creates_container(executor, backend):
    result = await executor.execute("ls", {})
    assert len(backend.created) == 1
    assert result.success


@pytest.mark.asyncio
async def test_execute_reuses_container(executor, backend):
    await executor.execute("ls", {})
    await executor.execute("read", {"path": "/tmp/test"})
    # Should create only once
    assert len(backend.created) == 1
    assert len(backend.executed) == 2


@pytest.mark.asyncio
async def test_execute_routes_to_rtk(executor, backend):
    await executor.execute("grep", {"pattern": "TODO", "path": "src/"})
    _, cmd = backend.executed[-1]
    assert cmd == ["rtk", "grep", "TODO", "src/"]


@pytest.mark.asyncio
async def test_execute_git(executor, backend):
    await executor.execute("git", {"args": "diff HEAD~3"})
    _, cmd = backend.executed[-1]
    assert cmd == ["rtk", "git", "diff", "HEAD~3"]


@pytest.mark.asyncio
async def test_execute_returns_failure(executor, backend):
    backend._next_result = ExecResult(exit_code=1, stdout="", stderr="not found")
    result = await executor.execute("read", {"path": "/nonexistent"})
    assert not result.success
    assert result.exit_code == 1
    assert result.error == "not found"


@pytest.mark.asyncio
async def test_setup_commands(backend):
    executor = ContainerSandboxExecutor(
        backend=backend,
        session_id="setup-test",
        setup_commands=["git clone https://example.com/repo.git /workspace/repo"],
    )
    await executor.execute("ls", {})
    # Setup command + actual command = 2 executions
    assert len(backend.executed) == 2
    _, setup_cmd = backend.executed[0]
    assert setup_cmd == ["git", "clone", "https://example.com/repo.git", "/workspace/repo"]


@pytest.mark.asyncio
async def test_per_call_timeout(backend):
    executor = ContainerSandboxExecutor(backend=backend, session_id="timeout-test")
    await executor.execute("bash", {"command": "make test", "timeout": 120})
    assert len(backend.executed) == 1
    assert backend.last_timeout == 120


@pytest.mark.asyncio
async def test_per_call_timeout_uses_default_on_invalid(backend):
    executor = ContainerSandboxExecutor(backend=backend, session_id="timeout-test", timeout=30)
    await executor.execute("bash", {"command": "ls", "timeout": -5})
    assert backend.last_timeout == 30


@pytest.mark.asyncio
async def test_close_releases_reference(executor, backend):
    await executor.execute("ls", {})
    assert executor._container_id is not None
    await executor.close()
    assert executor._container_id is None


@pytest.mark.asyncio
async def test_per_call_env_reaches_a_reused_container(backend):
    """A value set after the container exists still reaches the command."""
    executor = ContainerSandboxExecutor(
        backend=backend, session_id="env-test", env={"TOKEN": "at-creation"}
    )
    await executor.execute("ls", {})
    assert backend.last_env is None

    await executor.execute("bash", {"command": "gh auth status"}, env={"TOKEN": "rotated"})
    assert len(backend.created) == 1
    assert backend.last_env == {"TOKEN": "rotated"}


class StuckBackend(MockBackend):
    """Containers that answer from a script: each exec takes the next answer, an
    exception to raise, a result, or ``None`` for a success. The last one repeats."""

    def __init__(self, *answers) -> None:
        super().__init__()
        self.answers = list(answers)
        self.deleted: list[str] = []
        self.refusal: Exception | None = None
        self.probe_workdirs: list[str] = []

    async def exec_command(self, container_id, cmd, **kwargs):
        result = await super().exec_command(container_id, cmd, **kwargs)
        if cmd == _health._PROBE:
            self.probe_workdirs.append(kwargs["workdir"])
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        await asyncio.sleep(0)  # concurrent execs overlap, as real ones do
        if isinstance(answer, Exception):
            raise answer
        return answer or result

    async def create_container(self, session_id, labels=None, env=None):
        if self.deleted:  # a new container starts commands
            self.answers = [None]
        return await super().create_container(session_id, labels, env)

    async def delete_container(self, container_id):
        if self.refusal is not None:
            raise self.refusal
        self.deleted.append(container_id)
        await super().delete_container(container_id)


NOT_STARTED = ExecNotStartedError("OCI runtime exec failed: Resource temporarily unavailable")
CANNOT_FORK = ExecResult(2, "", "sh: can't fork: Resource temporarily unavailable", True)


@pytest.fixture
def impatient(monkeypatch):
    """An executor builder; a container has 200 ms to recover, probed every 10 ms."""
    monkeypatch.setattr(_health, "_PATIENCE", 0.2)
    monkeypatch.setattr(_health, "_PROBE_INTERVAL", 0.01)
    return lambda backend, **kwargs: ContainerSandboxExecutor(
        backend=backend, session_id="stuck", **kwargs
    )


async def test_a_container_that_starts_no_command_is_replaced(impatient):
    backend = StuckBackend(NOT_STARTED)
    executor = impatient(backend)

    failed = await executor.execute("bash", {"command": "echo hello"})

    assert backend.deleted == ["mock-stuck"]
    assert failed.exit_code == 126
    # The agent has to know its files are gone, and why.
    assert "new, empty sandbox" in failed.error
    assert str(NOT_STARTED) in failed.error

    assert (await executor.execute("bash", {"command": "echo hello"})).success
    assert backend.created == ["mock-stuck", "mock-stuck"]


async def test_a_container_where_commands_start_but_cannot_fork_is_replaced(impatient):
    """With its last slot taken, a container still starts a process, which can
    start none of its own."""
    backend = StuckBackend(CANNOT_FORK)

    failed = await impatient(backend).execute("bash", {"command": "ls | head"})

    assert backend.deleted == ["mock-stuck"]
    assert failed.exit_code == 2
    assert "new, empty sandbox" in failed.error
    assert CANNOT_FORK.stderr in failed.error


@pytest.mark.parametrize("answer", [NOT_STARTED, CANNOT_FORK])
async def test_a_command_still_running_protects_its_container(impatient, answer):
    """It may hold every slot for longer than the container is given to recover,
    and it may be another executor's on the same session."""
    backend = StuckBackend(answer)
    executor = impatient(backend)

    with _health.command_running("mock-stuck"):
        busy = await executor.execute("ls", {})
    assert backend.deleted == []
    assert "new, empty sandbox" not in busy.error

    await executor.execute("ls", {})
    assert backend.deleted == ["mock-stuck"]


async def test_a_command_counts_as_running_until_it_ends(impatient):
    class Watching(MockBackend):
        async def exec_command(self, container_id, cmd, **kwargs):
            self.seen = _health._running[container_id]
            raise TimeoutError

    backend = Watching()
    assert (await impatient(backend).execute("ls", {})).exit_code == 124
    assert backend.seen == 1
    assert not _health._running


def test_the_check_settles_within_one_tool_call():
    """RoomKit bounds every sandbox tool but ``bash`` to 30 s by default: a longer
    check would be cancelled each time, and start over at the next call."""
    assert _health._PATIENCE + _health._PROBE_INTERVAL + _health._PROBE_TIMEOUT < 25


async def test_a_command_that_cannot_start_does_not_cost_its_container(impatient):
    """No such executable: the runtime refuses it in the same words, and the
    container starts everything else."""
    backend = StuckBackend(ExecNotStartedError("executable file not found in $PATH"), None)

    result = await impatient(backend).execute("bash", {"command": "echo hello"})

    assert backend.deleted == []
    assert (result.exit_code, result.error) == (126, "executable file not found in $PATH")
    # A working directory that is gone refuses every command started in it.
    assert backend.probe_workdirs == ["/"]


async def test_a_container_that_is_only_busy_is_kept(impatient):
    """Something held every process slot, then ended."""
    backend = StuckBackend(NOT_STARTED, NOT_STARTED, NOT_STARTED, None)

    result = await impatient(backend).execute("bash", {"command": "echo hello"})

    assert backend.deleted == []
    assert result.error == str(NOT_STARTED)


@pytest.mark.parametrize(
    "answers",
    [
        (RuntimeError("502 Bad Gateway"),),
        (NOT_STARTED, RuntimeError("502 Bad Gateway")),
        (NOT_STARTED, TimeoutError()),
    ],
    ids=["on-the-command", "on-the-check", "check-times-out"],
)
async def test_a_container_out_of_reach_is_never_deleted(impatient, answers):
    backend = StuckBackend(*answers)

    result = await impatient(backend).execute("bash", {"command": "echo hello"})

    assert backend.deleted == []
    assert result.error == str(answers[0])


async def test_concurrent_calls_discard_a_stuck_container_once(impatient):
    """The calls that failed beside the one that discarded it find it gone, and
    touch neither it nor the container that takes its place."""
    backend = StuckBackend(None, NOT_STARTED)
    executor = impatient(backend)
    await executor.execute("ls", {})

    results = await asyncio.gather(*(executor.execute("ls", {}) for _ in range(3)))

    assert backend.deleted == ["mock-stuck"]
    assert sum("new, empty sandbox" in r.error for r in results) == 1
    assert all(str(NOT_STARTED) in r.error for r in results)


async def test_a_deletion_that_failed_is_not_announced(impatient):
    backend = StuckBackend(NOT_STARTED)
    backend.refusal = RuntimeError("502 Bad Gateway")
    executor = impatient(backend)

    assert (await executor.execute("ls", {})).error == str(NOT_STARTED)

    backend.refusal = None  # the next call tries again
    assert "new, empty sandbox" in (await executor.execute("ls", {})).error


async def test_a_setup_command_that_cannot_start_does_not_stop_the_others(impatient):
    backend = StuckBackend(NOT_STARTED, None)
    executor = impatient(backend, setup_commands=["nosuchbinary", "git init"])

    assert (await executor.execute("ls", {})).success
    assert [cmd for _, cmd in backend.executed][:2] == [["nosuchbinary"], ["git", "init"]]
