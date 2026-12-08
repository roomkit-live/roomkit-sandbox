"""Shared types and constants for roomkit-sandbox."""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_IMAGE = "ghcr.io/roomkit-live/sandbox:latest"

#: What a sandbox container runs: a shell that does nothing but reap the
#: processes commands leave behind, which would otherwise stay as zombies until
#: the container has no process slot left. It has to be PID 1 itself, not a child
#: of an init: the kernel shields PID 1 from the signals sent inside the
#: container, so a command that kills everything it can (``kill -9 -1``) does not
#: end the sandbox and lose its files. The traps cover the signals a shell
#: handles on its own.
KEEP_ALIVE = ["sh", "-c", 'trap "" INT TERM HUP; while :; do sleep 2000000 & wait; done']

#: What containerd writes when the OCI runtime (runc, crun...) could not start a
#: process in a container, under Docker and under Kubernetes alike. Nothing else
#: tells that failure from a node that cannot be reached: the Kubernetes API
#: reports both as an ``InternalError``.
OCI_EXEC_FAILED = "OCI runtime exec failed"


class ExecNotStartedError(RuntimeError):
    """The container's runtime could not start the command: it never ran.

    The command may be at fault (no such executable) or the container (no
    process slot left). A backend raises it from ``exec_command`` only on the
    runtime's own refusal, never because the runtime could not be reached:
    :class:`~roomkit_sandbox.ContainerSandboxExecutor` discards a container
    that keeps answering this way.
    """


@dataclass
class ExecResult:
    """Result of executing a command in a container.

    Any external container backend passed to
    :class:`~roomkit_sandbox.ContainerSandboxExecutor` must return
    objects with the first three attributes from ``exec_command``.

    ``out_of_processes`` says that the command ran, and failed for want of a
    process in a container that may have none left to give.
    """

    exit_code: int
    stdout: str
    stderr: str
    out_of_processes: bool = False


#: What a program says when ``fork`` answers ``EAGAIN``, at the container's process
#: limit: the error's own text nearly everywhere, two words in ``dash``.
_NO_PROCESS = re.compile(r"resource temporarily unavailable|cannot fork", re.IGNORECASE)


def container_result(exit_code: int, stdout: str, stderr: str) -> ExecResult:
    """The result of a command that ran in a container with a process limit."""
    starved = exit_code != 0 and any(_NO_PROCESS.search(text) for text in (stderr, stdout))
    return ExecResult(exit_code, stdout, stderr, out_of_processes=starved)


@dataclass
class ContainerInfo:
    """One container a backend manages, as ``list_containers`` reports it.

    ``container_id`` is what the other backend verbs take (a Docker id, a pod
    name); ``session_id`` is the executor's reuse key when the backend recorded
    it; ``labels`` are the backend's own markers merged with the caller's;
    ``status`` is the backend's lifecycle word, lower-cased (``running``,
    ``exited``, ``pending``…); ``created_at`` is ISO-8601 when known.
    """

    container_id: str
    session_id: str | None
    labels: dict[str, str]
    status: str
    created_at: str | None = None
