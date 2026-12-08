"""Tests for DockerSandboxBackend using a fake Docker client."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from roomkit_sandbox.docker_backend import DockerSandboxBackend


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
    """``tail`` as PID 1 reaps nothing: every orphan would stay a zombie."""
    await backend.create_container("reaped")
    assert containers.run_kwargs["init"] is True
