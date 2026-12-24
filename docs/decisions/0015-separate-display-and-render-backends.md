# ADR 0015: Separate display graphics from render compute

Status: accepted

The Environment treats Blender's display graphics backend and a render
engine's compute device as independent choices. The Supervisor explicitly
starts Blender with `--gpu-backend opengl`. Managed Xvfb therefore retains the
most compatible display path for Desktop observation; Vulkan is not the
default and is not exposed as an Environment option until a representative
X11/Xvfb matrix demonstrates reliable startup, drawing, screenshots, modal
windows, and termination.

Vulkan remains a possible future display optimization, not a Cycles GPU
rendering switch. Any experiment must select a device explicitly and use
`--gpu-device-no-fallback`, so a missing or unusable Vulkan device fails instead
of silently changing the measured backend.

CUDA and OptiX selection remains scene/Producer policy through Blender's Cycles
preferences and `scene.cycles.device`. Merely exposing an NVIDIA device to the
Execution Envelope does not select it. Conversely, an Xvfb display or a
software display path does not imply that Cycles compute falls back to CPU.

In headless Xvfb testing, CUDA and OptiX both completed Cycles path tracing
reliably while forced Vulkan startup hit format errors or timeouts across GPU
and software devices. OpenGL under Xvfb therefore remains the default for
deterministic Desktop behavior.
