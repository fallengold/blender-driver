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

`scripts/build-container` takes the maintained component references from
`BLENDER_DRIVER_BASE_IMAGE` and `BLENDER_DRIVER_UV_IMAGE`. The repository does
not pin or silently select versions for those independently maintained inputs.

Acceptance requires:

- `/health` reaches `running`;
- the Blender Runtime Bridge responds;
- the XTEST startup probe changes and restores the viewport;
- execute, scene, render, probe, Desktop, and stop operations work;
- `document` recovery rolls back a catchable execution failure;
- process failure remains visible and owned processes are cleaned up.

Run the repository tests and one real smoke in the target image before rollout.
