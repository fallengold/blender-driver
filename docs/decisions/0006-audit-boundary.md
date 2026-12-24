# ADR 0006: Environment audit excludes agent reasoning

Status: accepted

The Environment's Audit Stream records only lifecycle events, tool interactions, process outcomes, and artifacts that the Environment directly observes. Agent messages, exposed reasoning summaries, token data, and framework events belong to a separate Rollout Transcript produced by the agent orchestrator and correlated through stable identifiers. We reject ingesting framework transcripts into the Gateway because it would couple the Environment to Codex, Hermes, or other framework-specific event formats and still could not provide unavailable hidden reasoning.

The local JSONL writer uses append operations, but a Workspace-visible stream
is not tamper-evident against arbitrary Blender Python running as the same OS
principal. Hashes provide consistency evidence for cooperative Rollouts, not
adversarial integrity. A deployment requiring trusted evaluation evidence must
stream Audit and submission artifacts to an external, Rollout-inaccessible
Gateway or immutable store.
