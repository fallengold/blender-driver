# Execution Envelopes

An Execution Envelope supplies processes and filesystems for one or more sequential
Blender Service Instances. Each instance owns one Blender process, Workspace, Audit
Stream, checkpoint directory, and HTTP endpoint.

The service is not an agent security boundary. Native and container deployments
differ operationally but do not change the role-neutral API.

Managed Xvfb with XTEST is required. The Envelope must provide enough memory for
Blender and document checkpoints, enough disk for Workspace artifacts, and
process-group cleanup when the service stops or fails.

Sequential reuse removes the prior instance's runtime directory, checkpoint
directory, processes, held XTEST input, and active connection record. Published
Workspace outputs may be retained by the external Controller.
