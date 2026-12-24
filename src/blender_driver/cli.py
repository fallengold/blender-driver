from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from . import __version__
from .supervisor import EnvironmentSupervisor, RunConfig, active_environment, request_stop


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="blender-driver")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")

    run = commands.add_parser("run", help="run one foreground Environment")
    run.add_argument("--workspace", type=Path, required=True)
    run.add_argument("--blender", type=Path, required=True)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=0)
    run.add_argument(
        "--advertise-base-url",
        default="",
        help="externally reachable base URL; defaults to the bind host and selected port",
    )
    run.add_argument("--width", type=int, default=1280)
    run.add_argument("--height", type=int, default=800)
    run.add_argument(
        "--render-policy",
        choices=("any", "cycles_only"),
        default="any",
        help="admission policy enforced by render and render_animation tools",
    )
    run.add_argument("--environment-id", default="")
    run.add_argument("--state-dir", type=Path)
    run.add_argument(
        "--code-error-recovery",
        choices=("document", "none"),
        default="document",
        help="restore the serialized Blender document after catchable mutating-code errors",
    )
    run.add_argument("--command-timeout-seconds", type=int, default=900)
    run.add_argument("--owner-fd", type=int)
    run.add_argument(
        "--no-desktop-input",
        dest="desktop_input",
        action="store_false",
        help="run the GUI under Xvfb without XTEST input or Desktop action routes",
    )
    run.add_argument(
        "--checkpoint-root",
        type=Path,
        help="private checkpoint root; defaults to tmpfs-backed /dev/shm",
    )

    status = commands.add_parser("status", help="show the active Environment")
    status.add_argument("--state-dir", type=Path)
    stop = commands.add_parser("stop", help="terminate the active Environment")
    stop.add_argument("--state-dir", type=Path)
    stop.add_argument("--reason", default="cli_requested")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        config = RunConfig(
            workspace=args.workspace,
            blender=args.blender,
            host=args.host,
            port=args.port,
            advertise_base_url=args.advertise_base_url,
            width=args.width,
            height=args.height,
            render_policy=args.render_policy,
            environment_id=args.environment_id,
            state_dir=args.state_dir,
            code_error_recovery=args.code_error_recovery,
            command_timeout_seconds=args.command_timeout_seconds,
            owner_fd=args.owner_fd,
            checkpoint_root=args.checkpoint_root,
            desktop_input=args.desktop_input,
        )
        try:
            raise SystemExit(asyncio.run(EnvironmentSupervisor(config).run()))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
    if args.command == "status":
        print(json.dumps(active_environment(args.state_dir), indent=2))
        return
    if args.command == "stop":
        print(json.dumps(request_stop(args.state_dir, args.reason), indent=2))
        return
    parser.print_help()
