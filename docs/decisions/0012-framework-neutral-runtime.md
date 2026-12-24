# ADR 0012: Framework-neutral runtime boundary

Status: amended by ADR 0022

Blender Driver exposes a role-neutral Service Endpoint, Environment lifecycle,
Workspace operations, document recovery, rendering, Desktop XTEST, and an Audit
Stream. Agent roles, MCP presentation, submission, evaluation, benchmarks, model
adapters, prompts, rubrics, score calculation, and Rollout transcripts remain in the
consuming framework. This keeps the service reusable across agent runtimes and
deterministic callers without embedding their policy.
