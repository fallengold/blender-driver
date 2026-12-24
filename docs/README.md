# Documentation Map

Core contracts and active architectural decisions for Blender Driver.

## Core contracts

- [API contract](API.md): role-neutral HTTP routes and payloads.
- [Operations](OPERATIONS.md): service lifecycle, document recovery, and incident handling.
- [Build guide](BUILD.md): service and container prerequisites, reproducible builds, CPU/NVIDIA setup, acceptance, upgrades, and rollback.
- [Execution envelopes](ENVELOPES.md): host, dedicated-container, and reusable sandbox boundaries and their trust requirements.
- [Development environment](DEVELOPMENT.md): local shell setup, dependency sync, and validation commands.
- [Third-party notices](../THIRD_PARTY_NOTICES.md): redistributed or integrated dependency notices.

## Architecture decisions

Active ADRs live in [`docs/decisions/`](decisions/).

| ADR | Decision |
| --- | --- |
| [0003](decisions/0003-native-mode-trust-boundary.md) | Native mode is trusted development, not a sandbox. |
| [0006](decisions/0006-audit-boundary.md) | Audit excludes agent reasoning and framework transcripts. |
| [0007](decisions/0007-transport-boundaries.md) | Service and private Runtime Bridge transports stay separate; MCP is external. |
| [0008](decisions/0008-workspace-access-boundary.md) | Workspace ownership does not imply general Blender file tools. |
| [0010](decisions/0010-environment-envelope-separation.md) | Environment and Execution Envelope lifecycles are independent. |
| [0012](decisions/0012-framework-neutral-runtime.md) | Service contracts remain framework-neutral, amended by ADR 0022. |
| [0015](decisions/0015-separate-display-and-render-backends.md) | Display graphics and render compute are independent; managed Blender defaults to OpenGL. |
| [0016](decisions/0016-configurable-code-error-document-recovery.md) | Document recovery mechanism retained and amended by ADR 0022. |
| [0017](decisions/0017-explicit-execution-namespaces.md) | Optional explicit Execution Namespaces retain successful globals and reset after execution errors. |
| [0018](decisions/0018-environment-owned-animation-render.md) | One asynchronous animation render job owns frame sequencing, progress, manifests, and cooperative cancellation; amended by ADR 0022. |
| [0020](decisions/0020-checkpoint-relative-resource-mirrors.md) | Document checkpoints preserve explicit relative resources and implicit filename-scoped Point Caches without copying cache payloads. |
| [0021](decisions/0021-independent-blendkit-asset-retrieval.md) | Historical: Blendkit asset retrieval stayed independent from Blender Driver and has moved to [BlenderUniverse](https://github.com/fallengold/BlenderUniverse) (`src/blender_universe/blendkit/`). |
| [0022](decisions/0022-role-neutral-service-boundary.md) | Driver is a role-neutral HTTP service; MCP, roles, submission, and evaluation belong to the consuming Pipeline. |
