# Development Environment

## Dependency setup

```bash
uv python install 3.11
uv lock --refresh
uv sync --all-groups --refresh
```

All Python dependencies live in `.venv`. If your host environment injects
conflicting Python or library variables, you can optionally run commands inside
`./scripts/dev-shell` (for example, `./scripts/dev-shell -c "uv run pytest"`).

## Validation

```bash
uv run python --version
uv run ruff check .
uv run pytest
uv run pytest --cov --cov-report=term-missing
```

See [BUILD.md](BUILD.md) for container builds, GPU/CPU configuration, and image
acceptance, and [OPERATIONS.md](OPERATIONS.md) for day-to-day lifecycle
operations.

Changes to lifecycle, transport, Desktop input, Blender runtime execution, or
container construction additionally require a real Environment smoke test
against a running Blender/Xvfb instance.
