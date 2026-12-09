# Changelog

All notable changes to **roomkit-sandbox** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] — 2026-12-09

### Added

- `ExecNotStartedError`, which `exec_command` of the Docker and Kubernetes
  backends raises when the container's runtime could not start the command. The
  Docker backend used to return the runtime's message as the command's output,
  with exit code 126 to 128; the executor now always answers 126.
- `ExecResult.out_of_processes`, set when a command ran and could not start a
  process of its own. A custom backend can use both to get the same replacement
  of a stuck container.

### Changed

- **`delete_container` raises when the container may still be there**, on Docker
  and Kubernetes. It logged the error and returned, as if the container was gone.
  One that is already gone is still not an error. The executor now calls it, so a
  custom backend has to implement it.

### Fixed

- **No more zombies filling a sandbox, on Docker and Kubernetes.** The process a
  container starts with (`tail`) became the parent of every process a command
  left behind, and never reaped one. Git leaves some at each fetch or commit,
  so a Kubernetes pod whose kubelet bounds its processes (`podPidsLimit`) ran
  out of slots after a few hundred git operations, and no command started in it
  again. Both backends now start the container with a shell that reaps them.
  The image is unchanged, but the Docker backend no longer runs its `CMD`, as
  the Kubernetes backend already did not. A pod is also deleted in a few seconds
  instead of thirty. Containers created before the upgrade keep the old
  behaviour.
- **A sandbox that no longer runs any command is replaced.** It stayed
  `Running`, so every later command of its session went to it and failed. When
  a container has no process left for a command, the executor now tries a trivial
  one for up to 15 seconds. If none runs, it deletes the container and says so in
  the result: the files in it are gone and the next command gets a new one. A
  command that does not exist, a node out of reach, or a sandbox filled by a
  command still running in the same process never costs a container.
- **Kubernetes backend: commands that run in parallel no longer break it.** They
  shared one API client, whose transport the Kubernetes library swaps while it
  connects. Two commands overlapping at the wrong moment left it broken, and
  every later call of that backend failed with `Handshake status 200 OK` until
  the process restarted. The end of a command's output could also be lost.
- **Kubernetes backend: a command that did not start says why.** The result was
  `invalid literal for int() with base 10: '…'`; it is now the runtime's
  message. A connection cut before the command's status is an error that says so.
- **Kubernetes backend: a pod being deleted is no longer reused.** It stays
  `Running` while it terminates, so a command sent in that window went to a pod
  about to vanish. The session's next pod now takes the name at once, even when
  the old pod's node is down and cannot confirm its end, and callers waiting for
  the same name end up on the same pod.

## [0.6.0] — 2026-11-17

### Changed

- **Kubernetes backend: a sandbox no longer sees the node's `/sys`.** Pods
  mount an empty read-only tmpfs over `/sys`, so a command never reads the
  node's device attributes. Reading some of them hard-freezes some boards: a
  Rockchip RK3588 froze three times under an agent searching the whole
  filesystem, taking every pod on it down. Tools that read hardware details
  from `/sys` (`lscpu`) or cgroup limits from `/sys/fs/cgroup` no longer find
  them. `KubernetesSandboxBackend(hide_host_sysfs=False)` keeps the previous
  behaviour. The Docker backend is unchanged.

### Fixed

- **Kubernetes backend: a pod that ended no longer blocks its session.** A
  sandbox pod never restarts, so once its node rebooted under it, it stayed
  `Failed`, and `create_container` reused it on `AlreadyExists`, then failed
  every later command of the session (`Pod … is in Failed state`) until
  someone deleted it by hand. An ended pod (`Failed`, `Succeeded`) holding the
  session's name is now deleted and replaced.

## [0.5.0] — 2026-10-10

### Changed

- **smolBSD backend: out of experimental.** `SmolBSDSandboxBackend` keeps its
  name and import path, but runs its VMs differently:
  - Commands go over a VirtIO console socket to a runner baked into a new
    `roomkit-sandbox` guest image (`smolbsd/`, built with `smolbsd/build.sh`),
    instead of SSH on a forwarded port. That port came from
    `hash(session_id) % 100`: two sessions could get the same one, and the
    second one's commands then ran in the first one's VM; `delete_container`
    killed whatever process held the port (`fuser -k`).
  - With network access, VMs go through passt when it is installed (QEMU 10.1
    or later): they reach the internet but not the services listening on the
    host's loopback interface. Without passt they keep QEMU user-mode
    networking, which exposes those through `10.0.2.2`, as the SSH backend
    did, and the backend logs a warning.
  - VMs boot the shared image in snapshot mode. Sessions used to boot the same
    image read-write (`-s`), so two of them could corrupt its filesystem.
  - VMs run detached and are found again after a roomkit restart, from state
    kept under `state_dir`. They used to be tracked in memory only.
  - Each session gets a workspace disk mounted on `/workspace`, which outlives
    its VM until `delete_container`.
  - The environment given at creation reaches every command. Each variable
    used to be exported in an SSH session of its own, and was lost.
  - A timeout kills the command's process tree in the VM and returns 124; a VM
    whose runner stops answering is stopped. The SSH client used to be left
    running, and the command with it.
  - Constructor: `service` defaults to `roomkit-sandbox` and `memory` to 512 MB
    (was 256); new `image_tag`, `network`, `workspace_gb`, `state_dir` and
    `boot_timeout`; `ssh_base_port` and the unused `workdir` are gone.
    `exec_command`'s default `workdir` is `/workspace`, as on the other backends.

## [0.4.0] — 2026-09-24

### Added

- **`ContainerSandboxExecutor.execute(..., env=)`**: environment variables set
  for one command only, passed through to the backend's `exec_command`. The
  constructor's `env` is read once, when the container is created, and a
  container found again by its session label keeps what it was created with;
  a value that changes over the container's life (a credential rotated or
  revoked) had no way to reach it. `env` is keyword-only, so the
  `SandboxExecutor.execute(command, arguments)` contract is unchanged.

- **`list_containers(labels)` on every backend** (Docker, Kubernetes, smolBSD)
  and on `ContainerBackendProtocol`, returning `ContainerInfo` rows
  (`container_id`, `session_id`, `labels`, `status`, `created_at`). The
  executor never needed an inventory, but the integrator that has to show a
  member's containers or tear down a whole tenant's did, and until now had to
  reach for the raw Docker/Kubernetes client with the backend's own labels.
  The filter is an exact-match AND on top of the backend's marker
  (`roomkit.sandbox=true` / `managed-by=roomkit-sandbox`); stopped and
  pending containers are included so they can be deleted.

### Changed

- **Kubernetes: `exec_command(env=)` sends the values over the exec's stdin.**
  They used to be spelled into the command as `export K='v' && …`, which puts
  them in the exec request (the API server's request log when audit logging
  records exec) and on the wrapping shell's command line (`ps`). The request
  now carries a fixed wrapper that reads one base64 line from stdin, exports
  it, and `exec`s the command with stdin from `/dev/null`. Commands also run
  through `exec` when no env is given.

## [0.3.1] — 2026-07-03

### Fixed

- **`sandbox_bash` now returns the command's real stdout.** The default
  `RtkCommandBuilder.build_bash` wrapped every command in `rtk err`, which on
  success printed only a `[ok]` line and dropped stdout. For read commands
  (`ls`, `cat`, `find`, `git log`) stdout *is* the payload, so agents got
  nothing back and looped re-running variations to coax out output that never
  came (observed: a repo review that ran `ls` dozens of times). Bash now runs
  the command plainly (`sh -c`); the executor already splits
  stdout/stderr/exit-code, so failures still surface their message. The
  structured tools (`sandbox_read`/`ls`/`grep`/`git`) keep their RTK
  token-optimization — only the general-purpose bash terminal changed.

## [0.3.0] — 2026-06-25

### Added

- **`uv` preinstalled in the sandbox image.** Agents get Astral's fast
  Python package/venv manager for `uv venv`, `uv pip install`, `uv run`,
  and `uvx` inside the sandbox. Copied from the official
  `ghcr.io/astral-sh/uv` image, pinned by version + digest. A ready-to-use
  virtualenv at `/opt/venv` is active by default (`VIRTUAL_ENV` + `PATH`), so
  `uv pip install <pkg>` works without a per-session `uv venv` and stays off
  the externally-managed (PEP 668) system Python.

### Changed

- **Bumped RTK 0.34.2 → 0.42.4** in the sandbox image (both arches);
  per-arch checksums updated accordingly.

### Fixed

- **`sandbox_bash` surfaces real errors now.** `build_bash` mapped to
  `rtk summary`, which can collapse a failed command to a bare
  "[error] N errors" count with no message — leaving the agent unable to
  self-correct (observed: `uv pip install` → "No virtual environment found"
  was hidden). It now uses `rtk err`, which reports the actual
  errors/warnings verbatim on failure (and a short "[ok]" on success).

## [0.2.4] — 2026-05-28

### Added

- **GitHub CLI (`gh`) preinstalled in the sandbox image.** Agents can
  now run `gh` directly inside sandboxes for issues, PRs, releases,
  and API calls without bundling the binary at runtime. Installed
  from `community/github-cli` on the Alpine base (amd64) and from
  the official `cli.github.com` apt repo on the Debian Trixie base
  (arm64).

### Changed

- **Multi-arch image build (`linux/amd64` + `linux/arm64`).** The
  Dockerfile now uses two staged bases — Alpine 3.21 for amd64 and
  Debian Trixie slim for arm64 — selected via `TARGETARCH`. The arm64
  base ships glibc because the upstream RTK `aarch64` binary is built
  against `aarch64-unknown-linux-gnu`. RTK checksums are now declared
  per architecture (`RTK_SHA256_AMD64`, `RTK_SHA256_ARM64`).

## [0.2.3] — 2026-05-22

### Fixed

- **`KubernetesSandboxBackend`: 401 Unauthorized on every K8s API call
  in-cluster.** The `kubernetes` Python client v36 (and earlier) has an
  identifier mismatch: `load_incluster_config()` writes the
  ServiceAccount token to `Configuration.api_key["authorization"]`
  (legacy), but the generated API methods authenticate via
  `auth_settings=["BearerToken"]` and look up
  `api_key["BearerToken"]`. The lookup misses → no `Authorization`
  header is sent → the API server returns 401, even with a perfectly
  valid token. Verified live: raw `curl` with the same projected
  token returned HTTP 200, the python client returned 401.

  Wired a `refresh_api_key_hook` that re-reads the token from
  `/var/run/secrets/kubernetes.io/serviceaccount/token` on every call
  and writes it under `BearerToken` (with the `Bearer` prefix). The
  hook also covers projected SA token rotation (~1h via
  `BoundServiceAccountTokenVolume`) since it re-reads on each call.
  Seeded once at startup so the very first call doesn't depend on the
  hook firing. Drop this block once `kubernetes-client` ships the fix
  in a release (currently on master, unreleased as of v36.0.0).

## [0.2.2] — 2026-04-02

### Fixed

- **K8s label value sanitization.** Session IDs containing colons
  (e.g. `sandbox:user-id`) caused 422 Unprocessable Entity errors from
  the Kubernetes API when creating sandbox pods, because `:` is not
  valid in K8s label values.

### Changed

- New `_k8s_label_value()` helper that replaces invalid characters with
  dashes; applied to pod labels in `create_container()` and label
  selectors in `find_container()`.

## [0.2.1] — 2026-04-02

### Fixed

- **`_build_edit` rewritten to use `awk`.** The sandbox container has
  no Python; `python3 -c` calls were silently failing.
- **SmolBSD env setup**: fixed broken single-quote nesting that garbled
  environment variables.
- **SmolBSD `exec_command`**: removed duplicate error handling; timeout
  / exception handling is now consistent across all three backends.
- **`_build_delete`** now emits a clear error message on failure
  instead of failing silently.
- **`_k8s_label`** sanitizes all invalid characters and truncates to
  63 chars (K8s limit).

### Security

- Added env-key validation (`_ENV_KEY_RE`) to K8s and SmolBSD backends
  — prevents shell injection via malformed environment variable names.

### Changed

- Extracted `ExecResult` and `DEFAULT_IMAGE` into `_shared.py` —
  eliminated 3× duplication.
- Renamed `backend.py` → `docker_backend.py` for clarity.
- Removed redundant `_exec_api` from K8s backend (identical duplicate
  of `_core_api`).
- Standardised on `asyncio.to_thread` across all backends (was mixed
  with `run_in_executor`).
- Added `delete_container` to `ContainerBackendProtocol`.
- Typed `_BUILDERS` dict and Protocol `exec_command` return with
  proper signatures.

### Tests

- 51 tests passing (up from 36).
- Added edge-case tests for write/edit/delete builders (special chars,
  quotes, newlines, spaces).

## [0.2.0] — 2026-04-02

### Added

- **`KubernetesSandboxBackend`** — production-ready K8s backend for
  sandbox execution.
  - Lightweight pods: 512 MiB RAM, 1 CPU (vs 4 GiB for Claude Code
    containers).
  - K8s exec stream API for command execution.
  - Label-based pod discovery and session caching.
  - Non-root execution (UID 1000), configurable namespace /
    service-account / pull-secret.

### Install

```bash
pip install roomkit-sandbox[docker]       # Docker only
pip install roomkit-sandbox[kubernetes]   # Kubernetes only
pip install roomkit-sandbox[docker,kubernetes]
```

## [0.1.0] — 2026-04-01

Initial release. Container-based sandbox executor for RoomKit — gives
AI agents sandboxed command execution via [RTK](https://github.com/rtk-ai/rtk).

### Added

- **`ContainerSandboxExecutor`** — manages container lifecycle,
  routes tool calls to RTK commands, supports setup commands for
  repo cloning.
- **7 sandbox tools**: `sandbox_read`, `sandbox_ls`, `sandbox_grep`,
  `sandbox_find`, `sandbox_git`, `sandbox_diff`, `sandbox_bash`.
- **RTK command builder** — maps tool arguments to `rtk` CLI flags
  with token-optimised output (60-90% fewer tokens).
- **`DockerSandboxBackend`** — standalone Docker adapter with
  label-based container discovery and reuse.
- **Per-call timeout** — `sandbox_bash` supports custom timeout via
  tool arguments.
- **Race-safe** — `asyncio.Lock` on container creation,
  `threading.Lock` on Docker client init.

### Docker image

```bash
docker pull ghcr.io/roomkit-live/sandbox:latest
```

Alpine 3.21 + RTK 0.34.2 + git + bash + curl + jq — **37 MB**.

### Requirements

- Python 3.12+
- `roomkit >= 0.7.0a8` (with `SandboxExecutor` ABC)
- `docker >= 7.0` (optional, for standalone use)

[Unreleased]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.2.4...v0.3.0
[0.2.4]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/roomkit-live/roomkit-sandbox/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/roomkit-live/roomkit-sandbox/releases/tag/v0.1.0
