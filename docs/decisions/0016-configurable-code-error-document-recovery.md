# ADR 0016: Code errors use configurable Blender document recovery

Status: amended by ADR 0022; recovery mechanism retained

## Context

Arbitrary Blender Python can mutate the current Blender Main before raising.
Reporting the exception while leaving those partial mutations in place makes
subsequent observations harder to interpret and asks every caller to repair
an unknown state. Environment-, Rollout-, segment-, and Workspace-level restore
semantics remain outside the Driver. Full process rollback is neither provided
by Blender nor compatible with the small disposable-Environment model.

Blender can, however, serialize its current Main to a `.blend` file and reload
it inside the same process. Measurements in the tmpfs checkpoint research show
that an uncompressed memory-backed file is materially faster than the tested
NVMe-backed filesystem and that its memory is charged to the container cgroup.

## Decision

Each Environment selects one immutable `code_error_recovery` policy:

- `document`, the default, snapshots declared mutating code and restores the
  snapshot after a catchable execution error.
- `none` preserves the prior low-overhead behavior and reports that partial
  mutations may remain.

The service selects this policy at startup. The CLI exposes
`--code-error-recovery document|none` and `--checkpoint-root PATH`. Host execution
defaults to `/dev/shm/blender-driver-checkpoints`. The reference container
mounts a dedicated, capacity-limited tmpfs when document recovery is enabled.

For code execution under document recovery, the Runtime compiles first, then writes one
uncompressed `copy=True` checkpoint immediately before `exec`:

1. A compile error creates no checkpoint and has `scene_effect=none`.
2. Success deletes the transient checkpoint, increments scene revision, and
   reports `scene_effect=committed`.
3. A catchable execution error reloads the checkpoint, preserves the prior
   scene revision, clears Runtime observation/input bookkeeping, and reports
   `scene_effect=rolled_back` with the original traceback.
4. With policy `none`, a failed declared mutation increments revision and
   reports `scene_effect=partial_possible`.
5. A checkpoint write failure prevents user code from starting and remains a
   recoverable Command Failure. A checkpoint restore failure is a Runtime
   Failure because document consistency can no longer be guaranteed.

Two fixed file slots avoid replacing the checkpoint that is currently loaded
after a rollback. At most one active rollback document and one in-flight
snapshot exist. The private per-Environment directory is outside the Workspace,
uses mode `0700`, and is removed at Environment termination.
The checkpoint directory is the configured root plus the Environment ID. Startup
reconciles an abandoned directory only for that same Environment ID.

Blender 5.2 does not remap `//` dependencies for a `copy=True` save in a way
that survives opening the copy from tmpfs, and `bpy.data.filepath` is read-only.
This ADR originally required rejection of every unpacked relative dependency.
[ADR 0020](0020-checkpoint-relative-resource-mirrors.md) supersedes that narrow
behavior with private resource-root mirrors while retaining fail-closed checks
for unsafe or conflicting relative paths. The Runtime
also snapshots, suppresses, and restores Blender application handler lists
around internal save and load operators; handlers added by failed code are
removed with the failed execution. Cleanup errors are secondary to execution
outcome and are reported as `cleanup_pending` rather than changing a committed
call into an ambiguous Command Failure.

## Scope

Reloading a Blender Main restores serialized objects, meshes, collections,
cameras, lights, scenes, animation data, modifiers, constraints, materials,
node graphs, render settings, and saved UI/workspace layout. It does not undo
external filesystem or network effects, subprocesses, imported module state,
preferences, drivers outside the file, native crashes, OOM, or hangs. ADR 0019
later removed the dishonest-`mutates_scene=false` gap by restoring successful
Producer calls with that declaration. Undo history, modal operators, and cached
RNA references must not be assumed to survive. After rollback,
`bpy.data.filepath` names the private checkpoint until a later Save As.
The result exposes this condition as `active_file_is_checkpoint`; ordinary Save
while it is true is ephemeral and is not a retained Workspace deliverable.

This is cooperative recovery, not an adversarial isolation boundary: executed
code runs as the same OS user and can discover or damage its checkpoint.

## Consequences

The common successful path pays one Blender serialization per declared
mutating call. Tmpfs reduces storage latency but consumes cgroup-accounted host
memory. The normal path needs one uncompressed document; after a rollback, the
next mutating call can temporarily require two. Operators must therefore size
both the checkpoint mount and Environment memory limit for approximately twice
the largest expected `.blend`, plus normal process headroom. Packed images and
large geometry can make snapshots expensive; those workloads may select `none`
explicitly.

The Environment remains disposable. There is no automatic Blender restart,
Workspace restoration, replay, or migration. A Runtime Failure still terminally
fails and cleans up the Environment.
