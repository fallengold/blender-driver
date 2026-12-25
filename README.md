# Blender Driver

A **Linux-only** HTTP service for controlling a single managed Blender process
through a virtual X11 display (`Xvfb`), providing direct scene operations,
document checkpoint recovery, asynchronous animation rendering, and XTEST GUI
interaction.

> **Platform support:** Native execution requires **Linux**. macOS and Windows
> are unsupported for native driver execution.
>
> On macOS and Windows, use a compatible Linux environment such as a remote
> Linux host or a Linux container with the required graphics support. A macOS
> Blender `.app` bundle cannot be mounted as `/opt/blender/blender` inside a
> Linux container.

For benchmark orchestration, agent runners, Blendkit asset retrieval, and
evaluation, see [BlenderUniverse](https://github.com/fallengold/BlenderUniverse).

## Component Ownership

| Component | Provided by |
| --- | --- |
| Python service, HTTP API, checkpoint recovery, XTEST bridge | `blender-driver` |
| `Xvfb`, X11/`XTEST`, GL/EGL/Vulkan/font system libraries | Linux host or Driver image |
| Compatible Linux Blender executable (5.2 recommended) | User installation or mounted Linux distribution |
| GPU device and host drivers (EGL/Vulkan/CUDA/OptiX) | Host system (optional; CPU rendering supported) |
| Agent roles, MCP tools, prompts, submission, and evaluation | [BlenderUniverse](https://github.com/fallengold/BlenderUniverse) |
| Blendkit asset retrieval, auth, cache, and MCP provider | [BlenderUniverse](https://github.com/fallengold/BlenderUniverse) (`src/blender_universe/blendkit/`) |

## System Requirements (Linux)

- **OS:** Linux (x86_64 recommended; relies on `Xvfb`, X11 `XTEST`/`python-xlib`,
  POSIX process groups `setsid`/`killpg`, and `/dev/shm` tmpfs checkpoints).
- **Python:** 3.11–3.13 managed via [`uv`](https://docs.astral.sh/uv/).
- **Blender:** Compatible Linux Blender binary (5.2 recommended).
- **System packages (Debian/Ubuntu):**
  `xvfb`, `libgl1`, `libegl1`, `libglvnd0`, `libvulkan1`, `libwayland-client0`,
  `libx11-6`, `libxcursor1`, `libxext6`, `libxfixes3`, `libxi6`,
  `libxinerama1`, `libxkbcommon0`, `libxrandr2`, `libxrender1`, `libxt6`,
  `libxxf86vm1`, `libice6`, `libsm6`, `libglib2.0-0`, `libdbus-1-3`,
  `libfontconfig1`, `libfreetype6`.
- **Optional GPU:** NVIDIA host drivers with EGL/Vulkan/CUDA/OptiX support and
  NVIDIA container runtime when running in Docker.

See [docs/BUILD.md](docs/BUILD.md) for container builds and GPU preflight
checks, and [docs/ENVELOPES.md](docs/ENVELOPES.md) for trust boundaries.

## Install & Run

```bash
git clone https://github.com/fallengold/blender-driver.git
cd blender-driver
uv sync --locked

uv run --no-sync blender-driver run \
  --workspace "$PWD/workspace" \
  --blender /opt/blender/blender \
  --code-error-recovery document
```

The service writes `trace/connection.json` (schema
`blender-driver-connection/v2`) with its role-neutral `service_url`, Workspace,
process IDs, display, and recovery policy. Health and Desktop routes are derived
from `service_url`. The manifest contains no credentials.

Stop the active service from another terminal in the same repository directory:

```bash
uv run --no-sync blender-driver stop
```

See [docs/API.md](docs/API.md) for the HTTP contract and
[docs/OPERATIONS.md](docs/OPERATIONS.md) for lifecycle and recovery behavior.

## Recovery

`--code-error-recovery document` preserves the two-slot Blender document
recovery mechanism. Before executable code, Blender saves a private checkpoint
(defaulting to `/dev/shm/blender-driver-checkpoints`). A catchable execution
error restores it. Calls may also explicitly set
`restore_after_execution=true` to restore after success.

## Desktop

Managed `Xvfb` with X11 `XTEST` is the only supported Desktop implementation.

## Repository Structure

| Path | Responsibility |
| --- | --- |
| `src/blender_driver/app.py` | Role-neutral HTTP routes. |
| `src/blender_driver/service.py` | Blender operations, render jobs, recovery facts, and Audit. |
| `src/blender_driver/blender_runtime.py` | Blender main-thread operations and document checkpoint recovery. |
| `src/blender_driver/desktop.py` | X11 observation and XTEST input. |
| `src/blender_driver/supervisor.py` | Blender/Xvfb process lifecycle and cleanup. |
| `src/blender_driver/workspace.py` | Workspace paths and artifact allocation. |
| `tests/` | Service, recovery, XTEST, container script, and process tests. |

Current architectural decisions are indexed in [docs/README.md](docs/README.md).
