# ADR 0008: Workspace ownership without Blender file tools

Status: accepted

The Environment owns the Workspace contract, path mapping, input staging, trace storage, and output inventory, but the Blender Capability Kernel does not expose general-purpose file tools. Native and shared-mount Rollouts use their agent framework's existing filesystem capabilities; a Rollout without shared filesystem access may compose an independent Workspace Adapter later. We reject duplicating read, write, list, search, and edit operations inside Blender MCP because they broaden an unrelated public contract and repeat mature agent or filesystem-server capabilities.
