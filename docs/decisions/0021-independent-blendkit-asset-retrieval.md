# Keep Blendkit asset retrieval independent from Blender Harness

Status: moved to [BlenderUniverse](https://github.com/fallengold/BlenderUniverse) (`src/blender_universe/blendkit/`); historical record retained (formerly amended by ADR 0022)

Blendkit search and download live in an independent `src/blendkit` context with
three model-facing tools: bounded search, verified catalog preview, and
asynchronous download. It owns catalog candidates, preview normalization,
Download Root confinement, stable download identity, hashing, and license
manifests, but never imports assets or depends on `blender_harness`. Blender
Harness remains a generic execution runtime; an external agent may consume a
Downloaded Asset Package and import it through existing Blender code execution.
This keeps provider credentials, network policy, catalog semantics, and
third-party lifecycle outside the Blender Capability Kernel, at the cost of
requiring the orchestrator to make
the downloaded path available to the importing agent.

Model-facing responses follow a progressive-disclosure boundary. Search emits
only minimal Candidate Cards needed for selection, preview emits only normalized
image content, and download emits only task state or the ready package root.
Provider identity, license, entitlement, exact sizes, hashes, preview metadata,
and cache identity remain internal and are committed to the package manifest.
This keeps audit and verification deterministic without asking the language
model to carry or repeat low-entropy machine metadata.
