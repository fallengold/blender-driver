# ADR 0018: Environment-owned animation render jobs

Status: amended by ADR 0022

The Blender Service Endpoint exposes one generic `render-animation` operation with
`start`, `status`, and `cancel` operations. One Environment owns at most one
queued or running job. The Driver renders each timeline frame through a
separate private Runtime command, stores a PNG sequence, manifest, and frame
inventory under the Workspace, evaluates frames
monotonically, restores the prior timeline frame once, and keeps the
shared Blender command lock for sequence consistency. A `finalizing` state keeps
the job active until restoration, terminal persistence, and Audit finish. Start returns before the
sequence completes; status and frame-boundary cancellation remain available
without acquiring that lock.

This is lifecycle infrastructure rather than a domain-specific animation API.
Manually chunked execute-code renders run close to command deadlines, can
terminally fail Blender on long sequences, and lack Driver-owned artifact
inventories. An Environment-owned job provides bounded, cancellable rendering
that direct `bpy` execution cannot provide equally well.

We reject a generic arbitrary-code job queue, persisted scheduler, direct MP4
encoding, multi-job concurrency, automatic resume, and scene mutation during a
sequence. Those add orchestration or media policy without current evidence.
Cancellation is cooperative between frames because Blender's current
main-thread render call is not safely preemptible. Runtime loss remains an
Environment failure; an ordinary per-frame command error fails the job while
retaining completed frames and a terminal manifest.

The Environment rejects ranges whose evaluated resolution, estimated total,
actual total, single-frame size, or available filesystem capacity exceed its
fixed safety bounds. Admission derives a per-job pixel ceiling from all three
resolution, total-estimate, and capacity bounds; the private Runtime enforces it
after every frame evaluation and before rendering. This protects one
Environment from an accidentally unbounded legal request without turning the
Driver into a scheduler. Other Blender operations are rejected while a job is
active. Cancel requires a job ID so retries cannot target a later job.
