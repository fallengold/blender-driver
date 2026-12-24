# Environment Builds

Blender Driver requires Blender, Xvfb with XTEST, the locked Python dependencies,
and writable Workspace, runtime, and checkpoint locations.

The service starts Blender from factory state on a managed Xvfb display. Cycles
device selection remains Blender scene/runtime configuration and is independent from
the X11 display backend.

Build inputs remain independently maintained inputs; do not copy source trees or
manufacture build-specific versions. A produced image may receive an identity from
its registry when a distribution consumer needs it. Driver maintains no separate
input or image digest protocol.

`Dockerfile` defines the default base inputs (`BASE_IMAGE=ubuntu:24.04` and
`UV_IMAGE=ghcr.io/astral-sh/uv:0.9.26`), so `docker build -t blender-driver:latest .`
works with no extra `--build-arg` flags. `scripts/build-container` leaves those
defaults owned by `Dockerfile` and only forwards `--build-arg BASE_IMAGE=...` or
`--build-arg UV_IMAGE=...` when `BLENDER_DRIVER_BASE_IMAGE` or
`BLENDER_DRIVER_UV_IMAGE` is set to a non-empty override.

Acceptance requires:

- `/health` reaches `running`;
- the Blender Runtime Bridge responds;
- the XTEST startup probe changes and restores the viewport;
- execute, scene, render, probe, Desktop, and stop operations work;
- `document` recovery rolls back a catchable execution failure;
- process failure remains visible and owned processes are cleaned up.

Run the repository tests and one real smoke in the target image before rollout.
