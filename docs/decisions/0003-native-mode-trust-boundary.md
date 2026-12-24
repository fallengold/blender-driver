# ADR 0003: Native mode is trusted development

Status: accepted

A Native Environment provides managed lifecycle, exclusive control, reproducible startup, and auditing, but it is not a security boundary against arbitrary code executed by a Rollout. We reject application-level Python filtering as a sandbox because it cannot reliably prevent host filesystem, process, or network access. Untrusted Rollouts require a Container Environment or another operating-system isolation boundary; the Gateway and Workspace conventions do not substitute for that isolation.
