# ADR 0017: Explicit execution namespaces reset after execution errors

Status: accepted

Fresh Python globals remain the default for `execute_blender_code`, but a caller
may supply an explicit `namespace_id` to reuse successful Python globals within
one Environment. This adds notebook-like working continuity without adding
IPython, a Jupyter kernel, another transport, or connection-owned hidden state.

An execution error rebuilds the failed namespace instead of retaining partial
Python mutations. A Blender document reload rebuilds every namespace because any
of them may retain RNA references to the prior Blender Main. Compile and
checkpoint-creation failures leave existing namespaces unchanged because user
code did not run. Successful committed calls retain their globals. Execution with
`restore_after_execution=true` rejects `namespace_id`
because its document reload would immediately invalidate retained RNA values.

The Driver does not claim Python object-graph rollback. Failed namespace
globals are discarded; module, external, and native side effects remain outside
the recovery boundary. Execution Namespaces are bounded Environment-owned
convenience, not Rollouts, durable artifacts, or recovery checkpoints.
