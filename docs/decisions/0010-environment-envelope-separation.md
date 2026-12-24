# ADR 0010: Environments are independent of execution envelopes

Status: accepted

An Environment is a disposable task execution unit, while its Execution Envelope is the host, container, sandbox, or virtual machine in which it runs. A dedicated Envelope may exit with its Environment, but a reusable Envelope may sequentially create new Environments by invoking the same driver entrypoint after each prior Environment has terminated; it never restarts the old Environment. Sequential reuse across untrusted Rollouts is valid only when the Envelope provides a Reset Boundary for processes and writable system state. Otherwise reuse is explicitly trusted, even if Blender restarts with factory settings.
