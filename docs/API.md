# Blender Driver Service API

Blender Driver exposes a role-neutral HTTP service. No endpoint requires or accepts
an agent role or Bearer credential. MCP presentation belongs to the consuming
Pipeline Provider.

The connection manifest contains:

```json
{
  "schema": "blender-driver-connection/v2",
  "environment_id": "env-example",
  "state": "running",
  "failure": null,
  "service_url": "http://127.0.0.1:8123",
  "workspace": "/absolute/workspace",
  "desktop_input_backend": "x11_xtest",
  "code_error_recovery": "document"
}
```

Endpoint URLs are derived from `service_url`; for example, health is
`<service_url>/health` and Desktop is `<service_url>/desktop`.

## Lifecycle

States are `starting`, `running`, `stopping`, `stopped`, and `failed`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service and process state. |
| `POST` | `/stop` | Idempotently request shutdown. |

`POST /stop` accepts optional `{"reason":"..."}`. Submission and evaluation are not
service lifecycle states.

## Blender Operations

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/scene` | Current structured scene information. |
| `POST` | `/execute` | Execute inline or Workspace Python. |
| `POST` | `/render` | Render one image. |
| `POST` | `/render-animation` | Start, inspect, or cancel one frame sequence. |
| `POST` | `/probe` | Probe an earlier render. |
| `GET` | `/application-screenshot` | Capture the Blender application window. |

`POST /execute` accepts:

```json
{
  "code": "print('hello')",
  "file_path": null,
  "restore_after_execution": false,
  "namespace_id": null
}
```

Exactly one of `code` or `file_path` is required. With document recovery enabled, a
catchable execution error restores the pre-call checkpoint. Setting
`restore_after_execution=true` also restores after success and cannot be combined
with a persistent namespace.

`POST /render` accepts optional `format: "png" | "jpeg"` (default `"png"`).
JPEG previews use RGB at quality 92 and do not preserve transparency; use PNG when
alpha is required. The original scene image settings are restored after rendering.
Artifact suffixes and the response Content-Type match the requested encoding.
Animation and application screenshots retain their existing formats.

Image operations return image bytes. `X-Blender-Metadata` is the sole operation
metadata header and contains the corresponding role-neutral JSON document. Artifacts
expose paths, byte counts, operation IDs, and scene revisions in that document; no
content digest is maintained.

## Desktop

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/desktop/capabilities` | XTEST action schema and limits. |
| `GET` | `/desktop/screenshot` | Current PID-owned X11 window and coordinate headers. |
| `POST` | `/desktop/action` | One bounded serial XTEST action batch. |

Desktop input is available only through managed Xvfb and XTEST. Coordinate actions
are validated against the latest observed top-left frame. Partial delivery,
cancellation, input release, stale frames, and scene revision remain observable.
Desktop screenshot responses expose only the coordinate frame headers documented by
`GET /desktop/capabilities`; artifact paths remain internal service and Audit facts.

## Errors

Known request and Workspace errors return 400. Service-state and active-render
conflicts return 409. Known Blender Runtime transport failures return 502. Unexpected
internal exceptions are not converted into fabricated service results.
