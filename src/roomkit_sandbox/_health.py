"""Whether a sandbox container can still run commands.

A container can stay up with every process slot taken, for good (processes
that never end) or for a while (a parallel build). Only the first one is
stuck, and nothing can be asked from inside: what tells them apart is time,
and whether a command is running in it.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from roomkit_sandbox._shared import ExecNotStartedError

#: How long a container has to recover before it is stuck, in seconds. Short
#: enough to settle within one tool call, which RoomKit bounds to 30 s.
_PATIENCE = 15.0
_PROBE_INTERVAL = 1.0
_PROBE_TIMEOUT = 5

#: It forks, as nearly every command does: with its last slot taken, a container
#: still starts a single process and nothing more.
_PROBE = ["sh", "-c", "sleep 0 & wait $!"]

#: The commands running in each container, for every executor of this process:
#: several can share one container.
_running: Counter[str] = Counter()


@contextmanager
def command_running(container_id: str) -> Generator[None]:
    """Count a command as running in the container, until it ends or times out."""
    _running[container_id] += 1
    try:
        yield
    finally:
        _running[container_id] -= 1
        if not _running[container_id]:
            del _running[container_id]


async def _runs_a_command(backend: Any, container_id: str) -> bool:
    """Whether the container runs a trivial command.

    From ``/``: a working directory that is gone is not a container that is stuck.
    """
    try:
        result = await backend.exec_command(
            container_id, _PROBE, workdir="/", timeout=_PROBE_TIMEOUT
        )
    except ExecNotStartedError:
        return False
    return result.exit_code == 0


async def is_stuck(backend: Any, container_id: str) -> bool:
    """Whether the container runs nothing any more, and no command explains it.

    A command still running may hold every slot, and gives them back when it
    ends. One started by another process is not seen: it only gets
    :data:`_PATIENCE`. Raises when the container cannot be reached, which says
    nothing about it.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PATIENCE
    while not await _runs_a_command(backend, container_id):
        if _running[container_id]:
            return False
        if loop.time() >= deadline:
            return True
        await asyncio.sleep(_PROBE_INTERVAL)
    return False
