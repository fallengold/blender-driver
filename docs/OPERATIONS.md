# Operations

## Start

Use one fresh Workspace and Environment ID per service instance:

```bash
blender-driver run \
  --workspace /absolute/workspace \
  --blender /absolute/path/to/blender \
  --environment-id env-example \
  --code-error-recovery document
```

The Supervisor starts Xvfb, Blender, the private Runtime Bridge, and the role-neutral
HTTP endpoint. It records the service URL and process facts in
`trace/connection.json`; append `/health` or `/desktop` for those routes.

## Recovery

`document` recovery creates `/dev/shm/blender-driver-checkpoints/<environment-id>`
by default. Startup removes an abandoned directory only for the same Environment ID;
other Environment directories are not touched. Shutdown removes the owned directory.

The checkpoint mechanism preserves relative-resource and implicit-cache lookup after
Blender reopens a private checkpoint. Recovery facts remain in the operation result
and Audit:

- policy;
- checkpoint bytes;
- save and restore duration;
- cleanup pending state;
- whether the Current Document is a checkpoint;
- scene and namespace effects.

Use `none` only when the caller accepts possible partial Blender mutations after a
code exception. `restore_after_execution` requires `document` recovery.

## Stop And Failure

Use `POST /stop` or `blender-driver stop`. Stop is idempotent and cancels an active
animation job before terminating owned Blender and Xvfb process groups.

A Blender/Xvfb/endpoint loss sets the service to `failed`, retains available logs and
crash reports, and performs cleanup. Unexpected internal errors remain visible. A
cleanup step may continue releasing independent resources, but its failure must be
logged rather than silently replacing the primary error.

## Desktop

XTEST on managed Xvfb is the only supported input path. Startup dismisses initial UI,
checks that the viewport responds, and only then publishes readiness. Input batches
are serialized with Blender commands and release tracked keys/buttons after failure
or cancellation.

## Workspace

```text
input/                 caller inputs
work/                  intermediate work
output/                retained outputs and animation sequences
trace/audit.jsonl      role-neutral operation facts
trace/code/             executed code copies
trace/artifacts/        image observations
trace/process/          process logs and crash reports
trace/connection.json   service URL and process facts
```

The service does not hash these files. A higher-level consumer may identify a final
artifact when it has a concrete content-addressing or distribution requirement.
