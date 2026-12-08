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
TAKE_EVERY_PROCESS_SLOT = "for i in $(seq 1 1000); do sleep 300 >/dev/null 2>&1 & done"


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


async def test_a_full_sandbox_is_replaced(sandbox, backend):
    assert (await _bash(sandbox, "echo lost > file")).success
    if isinstance(backend, DockerSandboxBackend):  # it sets no limit of its own
        container_id = await backend.find_container(sandbox._session_id)
        subprocess.run(["docker", "update", "--pids-limit=100", container_id], check=True)
    filled = await _bash(sandbox, TAKE_EVERY_PROCESS_SLOT)
    if filled.success:
        pytest.skip("this cluster does not bound a pod's processes")

    refused = await _bash(sandbox, "echo hello")
    assert refused.exit_code == 126
    assert "new, empty sandbox" in refused.error
    assert "Resource temporarily unavailable" in refused.error

    assert (await _bash(sandbox, "echo hello")).output == "hello\n"
    assert not (await _bash(sandbox, "cat file")).success
