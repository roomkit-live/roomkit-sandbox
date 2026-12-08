"""One exec in a sandbox pod: what is sent, and what comes back.

The request carries a fixed wrapper around the command, its environment
travels on stdin, and the output and the final status come back on the
channels of the websocket the Kubernetes client opened.
"""

from __future__ import annotations

import base64
import re
import shlex
from typing import Any

from roomkit_sandbox._shared import ExecResult

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def env_payload(env: dict[str, str]) -> str:
    """``env`` as the one stdin line :func:`wrap_command` reads: shell
    ``export`` statements, base64-encoded so the line holds no newline."""
    lines = []
    for key, value in env.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        lines.append(f"export {key}={shlex.quote(value)}")
    return base64.b64encode("\n".join(lines).encode()).decode() + "\n"


def wrap_command(cmd: list[str], workdir: str, *, reads_env: bool) -> list[str]:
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


def run_to_end(resp: Any, payload: str | None) -> ExecResult:
    """Send ``payload`` on the exec's stdin and read the exec until it closes."""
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
