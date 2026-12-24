# ADR 0022: Keep Blender Driver role-neutral

Status: accepted

Blender Driver is a direct service, not an agent protocol or Workflow authority.
It owns Blender/Xvfb processes, Workspace operations, Audit, document recovery,
rendering, Desktop XTEST input, cancellation, and cleanup.

Agent roles, submission, scoring, evaluation, and MCP tool presentation belong to
the external Controller and Provider adapters. The service therefore exposes one
role-neutral HTTP API, has no Producer/Reviewer/Scorer/Owner identities, and performs
no public or Runtime Bridge Bearer validation. Its lifecycle contains only starting,
running, stopping, stopped, and failed.

Document recovery remains a service mechanism. The Environment selects
`code_error_recovery=document|none` at startup. A caller may explicitly request
`restore_after_execution`; no role implies that behavior. Checkpoints use the
Environment ID directly and retain the relative-resource and implicit-cache mirrors
defined by ADR 0020.

Managed Xvfb with XTEST is the only supported Desktop input implementation. The
unvalidated Blender `Window.event_simulate` backend is removed from production code
and has been removed from this repository.

Service artifacts retain paths, sizes, revisions, and operation facts. Source,
image, animation, score, manifest, crash-report, and path-derived digests are removed
because no current content-addressing or external verification consumer requires
them. OAuth PKCE S256 and package-manager distribution hashes remain because they
belong to external protocols.

Blendkit remains an independent service context (subsequently moved to BlenderUniverse `src/blender_universe/blendkit/`). Its HTTP service, client, install,
cache, and authentication implementation remain external to Blender Driver; its MCP
presentation is owned by the consuming Pipeline Provider. Install is idempotent,
reuses a valid package before reserving or downloading, reconciles an interrupted
package for the same provider identity, and removes abandoned staging/publication
state after acquiring the Download Root lease. `clean` removes all cache and partial
state while preserving published packages.
