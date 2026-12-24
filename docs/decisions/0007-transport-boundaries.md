# ADR 0007: Separate MCP and runtime transport boundaries

Status: amended by ADR 0022

Blender Driver exposes a role-neutral HTTP Service Endpoint, while the Blender
Runtime exposes a private HTTP Runtime Bridge on loopback that marshals commands onto
Blender's main thread. Agent-facing MCP presentation now belongs to the consuming
Pipeline. The process and main-thread boundary remains: running protocol adapters or
service orchestration inside Blender would couple their lifecycle to Blender's Python
and UI loop, while ordinary HTTP provides sufficient framing, health, status, and
request correlation for the private bridge.
