"""End-to-end tests of the Docker and Kubernetes backends on real containers.

What they hold (who reaps an orphan, what a full container answers) belongs to
the container runtime, so no mock can show it. Each backend runs only when
asked for::

    SANDBOX_E2E_DOCKER=1 uv run --extra docker pytest tests/test_containers_e2e.py
    SANDBOX_E2E_K8S_NAMESPACE=sandbox-e2e uv run pytest tests/test_containers_e2e.py

Kubernetes uses the current kubeconfig context and creates its pods in the
namespace given. The kubelet must bound a pod's processes (``podPidsLimit``,
at most 1000), or the test that fills a pod skips. ``SANDBOX_E2E_IMAGE`` names
another image.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from uuid import uuid4

import pytest

from roomkit_sandbox import DEFAULT_IMAGE, ContainerSandboxExecutor, ExecNotStartedError
from roomkit_sandbox._health import _runs_a_command
from roomkit_sandbox.docker_backend import DockerSandboxBackend
from roomkit_sandbox.k8s_backend import KubernetesSandboxBackend

DOCKER = os.environ.get("SANDBOX_E2E_DOCKER", "")
NAMESPACE = os.environ.get("SANDBOX_E2E_K8S_NAMESPACE", "")
IMAGE = os.environ.get("SANDBOX_E2E_IMAGE", DEFAULT_IMAGE)

# Every commit leaves a detached `git maintenance` behind: an orphan.
GIT_WORK = """
git init -q work && cd work
git config user.email a@example.org && git config user.name a && git config gc.auto 1
for i in $(seq 1 300); do
    git commit -q --allow-empty -m $i || exit 1
    git maintenance run --auto --quiet --detach || exit 1
done
"""
COUNT_ZOMBIES = "cat /proc/[0-9]*/status 2>/dev/null | grep -c '^State:.Z' || true"
# The shell that fills the container ends, which gives one slot back: the runtime
# then refuses every command.
LEAVE_ORPHANS = "for i in $(seq 1 1000); do sleep 300 >/dev/null 2>&1 & done"
# A process that takes back every slot: the runtime starts a command, which cannot
# fork.
HOLD_EVERY_SLOT = """exec python3 -c '
import subprocess, time
held = []
while True:
    try:
        held.append(subprocess.Popen(["sleep", "300"]))
    except OSError:
        time.sleep(0.05)
'"""


@pytest.fixture(
    params=[
        pytest.param(
            "docker", marks=pytest.mark.skipif(not DOCKER, reason="needs SANDBOX_E2E_DOCKER")
        ),
        pytest.param(
            "kubernetes",
            marks=pytest.mark.skipif(not NAMESPACE, reason="needs SANDBOX_E2E_K8S_NAMESPACE"),
        ),
    ]
)
def backend(request):
    if request.param == "docker":
        return DockerSandboxBackend(image=IMAGE)
    return KubernetesSandboxBackend(image=IMAGE, namespace=NAMESPACE)


@pytest.fixture
async def sandbox(backend):
    """An executor on a session of its own, whose container goes with the test."""
    executor = ContainerSandboxExecutor(
        backend=backend, session_id=f"e2e-{uuid4().hex[:12]}", timeout=5
    )
    yield executor
    found = await backend.find_container(executor._session_id)
    if found is not None:
        await backend.delete_container(found)


async def _bash(sandbox, command, timeout=60):
    return await sandbox.execute("bash", {"command": command, "timeout": timeout})


async def test_git_work_leaves_no_zombie(sandbox):
    worked = await _bash(sandbox, GIT_WORK, timeout=300)
    assert worked.success, worked.error

    assert (await _bash(sandbox, COUNT_ZOMBIES)).output.strip() == "0"


@pytest.mark.parametrize(
    "kill", ["pkill tail; pkill sleep", "kill -9 -1", "kill -TERM -1", "kill 1", "kill -INT 1"]
)
async def test_a_command_cannot_end_its_own_sandbox(sandbox, kill):
    assert (await _bash(sandbox, "echo kept > file")).success

    await _bash(sandbox, kill)

    assert (await _bash(sandbox, "cat file")).output == "kept\n"


async def test_parallel_commands_leave_the_backend_working(sandbox):
    for _ in range(20):
        results = await asyncio.gather(*(_bash(sandbox, f"echo {n}") for n in range(4)))
        assert [r.output for r in results] == ["0\n", "1\n", "2\n", "3\n"]


async def test_a_command_that_does_not_exist_costs_nothing(sandbox, backend):
    assert (await _bash(sandbox, "echo kept > file")).success
    container_id = await backend.find_container(sandbox._session_id)

    # With no working directory, neither backend puts a shell around it.
    with pytest.raises(ExecNotStartedError, match="nosuchbinary"):
        await backend.exec_command(container_id, ["nosuchbinary"], workdir="")

    assert not await sandbox._discard_if_stuck(container_id)
    assert (await _bash(sandbox, "cat file")).output == "kept\n"


async def _bounded(sandbox, backend):
    """The sandbox's container, with a file in it and a limit on its processes."""
    assert (await _bash(sandbox, "echo mine > file")).success
    container_id = await backend.find_container(sandbox._session_id)
    if isinstance(backend, DockerSandboxBackend):  # it sets no limit of its own
        subprocess.run(["docker", "update", "--pids-limit=100", container_id], check=True)
    return container_id


async def _wait_until_full(backend, container_id):
    for _ in range(40):
        if not await _runs_a_command(backend, container_id):
            return
        await asyncio.sleep(0.5)
    pytest.skip("this cluster does not bound a pod's processes")


@pytest.mark.parametrize(
    "fill",
    [LEAVE_ORPHANS, f"({HOLD_EVERY_SLOT}) >/dev/null 2>&1 &"],
    ids=["no-command-starts", "no-command-forks"],
)
async def test_a_full_sandbox_is_replaced(sandbox, backend, fill):
    container_id = await _bounded(sandbox, backend)
    await backend.exec_command(container_id, ["sh", "-c", fill], timeout=60)
    await _wait_until_full(backend, container_id)

    # Through a tool RoomKit bounds to 30 s.
    refused = await asyncio.wait_for(sandbox.execute("ls", {"path": "/"}), timeout=30)
    assert not refused.success
    assert "new, empty sandbox" in refused.error
    assert "Resource temporarily unavailable" in refused.error

    assert (await _bash(sandbox, "echo hello")).output == "hello\n"
    assert not (await _bash(sandbox, "cat file")).success


async def test_a_long_command_that_takes_every_slot_keeps_its_sandbox(sandbox, backend):
    container_id = await _bounded(sandbox, backend)
    long = asyncio.create_task(_bash(sandbox, HOLD_EVERY_SLOT, timeout=60))
    await _wait_until_full(backend, container_id)

    assert not (await sandbox.execute("ls", {"path": "/"})).success

    assert not long.done()
    without_a_fork = ["sh", "-c", "read line < file; echo $line"]
    assert (await backend.exec_command(container_id, without_a_fork)).stdout == "mine\n"
    long.cancel()
