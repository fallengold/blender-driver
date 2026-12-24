# ADR 0020: Checkpoints mirror relative resource roots

Status: amended by ADR 0022; resource mirrors retained; restored paths detached from mirrors

## Context

Portable Blender documents should keep external resources under their Workspace
and store paths with Blender's `//` form. Document recovery writes a private
`copy=True` checkpoint to tmpfs. If that checkpoint is later opened, Blender
resolves unchanged `//` strings from the checkpoint directory instead of the
retained document directory. The first recovery implementation therefore
rejected every document containing an unpacked relative path, breaking valid scenes
that this made cache portability and rollback mutually exclusive: after fixing
a Geometry Nodes cache path to `//cache/...`, every later transactional code
call was rejected before execution.

## Decision

Before saving a checkpoint, the Runtime enumerates unpacked relative paths owned
by the main document, excluding internals of linked libraries, and maps each
safe top-level path component into the private checkpoint
directory with a symbolic link to the component's current resolved source. The
checkpoint keeps the original `//` RNA string; if it becomes active after a
restore, the link preserves the resource's pre-checkpoint real path. Both fixed
checkpoint slots share the mapping because an active restored document resolves
through that same mapping until an explicit Save As changes its base.

Blender `//` remains Document-relative; it is never redefined as relative to the
Workspace Root or process working directory. Mirrors cover only paths already
owned by Blender Main and visible through `bpy.utils.blend_paths()`. They do not
cover a `//...` string constructed transiently inside user Python. Code receives
the fixed `WORKSPACE_ROOT` and containment-checking `workspace_path()` symbols
for operational inputs, intermediate files, Append sources, and explicit Save
As targets. A Producer uses `//` only for a retained external dependency whose
base is an already-saved Workspace document.

Blender Point Cache also has an implicit filename-scoped resource that
`bpy.utils.blend_paths()` does not enumerate: a document `scene.blend` may read
`blendcache_scene/`. Before writing each fixed checkpoint slot, the Runtime maps
`blendcache_execute-0` or `blendcache_execute-1` to the current document's
existing implicit cache directory. When an active checkpoint reports its own
not-yet-created implicit cache path, enumeration ignores that self-reference;
the explicit slot mirror remains authoritative.

The two `blendcache_execute-*` roots are reserved from general relative-resource
mapping. An inactive slot may refresh or remove a stale symlink even while the
other checkpoint is active. If Blender has already materialized an actual cache
directory for an active checkpoint, the alternate slot may link to that owned
top-level directory; when the materialized root is itself the next target, no
rewrite is needed. Other paths resolving inside checkpoint storage remain
rejected.

The Runtime fails before user code starts when a relative path contains an empty
interior, current, or absolute-style segment; conflicts with checkpoint
filenames or existing private state; resolves inside checkpoint storage; or maps
one root name to inconsistent sources. Parent traversal is accepted without a
mirror only when both document bases resolve the unchanged string to the same
external target. Otherwise, an ordinary parent-relative dependency selects
Blender native `relative_remap=True` for that `copy=True` checkpoint: only the
saved copy is remapped to retain the same resolved resource targets. The live
document keeps its paths. Child-root mirrors and implicit Point Cache handling
remain unchanged; no parent mirror is created outside private storage. The Runtime never
copies, packs, rewrites, or rolls back the external resource. The checkpoint root
remains private and outside the Workspace, and normal Environment cleanup removes
the links with the checkpoint scope.

## Consequences

Portable `//` assets and caches can coexist with Producer error rollback and
Scorer isolation without increasing `.blend` checkpoint size. The symlinks make
the existing trust boundary explicit: arbitrary Blender code runs as the
Environment user and document recovery does not isolate or restore external
files. Resource targets, rather than identical relative strings after rollback,
are preserved. Checkpoints without parent dependencies keep
`relative_remap=False`. Recovery still detaches restored local dependencies from
private mirrors before submission; it does not copy external files or make
filename-scoped simulation caches portable across a later Save As.

The Runtime does not mirror fixed Workspace directories such as `work/` into
checkpoint storage merely to make transient `//work/...` strings succeed. Such
a mirror would give checkpoint execution semantics that differ from the final
document after Save As, hiding non-portable path errors. Operational paths use
`workspace_path()`; document dependencies use `//` and the existing mirror.


## Restored document resource ownership

Mirrors preserve resource lookup while loading a checkpoint, but unchanged `//`
strings must not escape into a retained Save As. After a successful checkpoint
load, the Runtime uses Blender's native `BlendData.file_path_foreach` visitor to
resolve writable, main-document relative resource paths through the mirrors to
their real absolute targets. Absolute paths are unchanged. Linked data-blocks
remain relative to their owning library; the local Library path is resolved by
the visitor. Native traversal handles nested resource paths and external fonts
without assigning their read-only RNA `filepath` properties. Blender's default
visitor flags skip packed data and weak references; built-in fonts are not
external paths. Read-only implicit cache paths are left to the existing cache
mirror lifecycle. A path normalization error makes restoration fail rather than
returning a document with uncertain resource references.

This changes a restored resource's path representation, not its target. A later
Save As can use Blender's normal relative remapping without retaining a private
checkpoint dependency. It does not pack external resources or make ordinary
filename-scoped Point Cache bakes portable across arbitrary Save As names. Such
cache delivery remains separate from preserving external asset references.
