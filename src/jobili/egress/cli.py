from __future__ import annotations

import argparse
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from jobili.config import Settings

CommandRunner = Callable[[tuple[str, ...]], int]
Sleeper = Callable[[float], None]


def _run_command(argv: tuple[str, ...]) -> int:
    return subprocess.run(argv, check=False).returncode


def _next_warp_config(warp_dir: Path) -> Path:
    index = 1
    while True:
        candidate = warp_dir / f"warp-{index:02d}.json"
        if not candidate.exists():
            return candidate
        index += 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jobili-egress")
    commands = parser.add_subparsers(dest="command", required=True)
    warp = commands.add_parser("warp")
    warp_commands = warp.add_subparsers(dest="warp_command", required=True)
    register = warp_commands.add_parser("register")
    register.add_argument(
        "--accept-cloudflare-tos",
        action="store_true",
        help="explicitly accept Cloudflare Terms of Service for usque registration",
    )
    provision = warp_commands.add_parser("provision")
    provision.add_argument("--count", type=int, required=True)
    provision.add_argument("--interval-seconds", type=float, default=5.0)
    provision.add_argument(
        "--accept-cloudflare-tos",
        action="store_true",
        help="explicitly accept Cloudflare Terms of Service for usque registration",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    configuration: Settings | None = None,
    runner: CommandRunner = _run_command,
    sleeper: Sleeper = time.sleep,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configured = configuration or Settings()

    if args.command == "warp" and args.warp_command in {"register", "provision"}:
        if not args.accept_cloudflare_tos:
            parser.error("warp registration requires --accept-cloudflare-tos")
        warp_dir = configured.jobili_egress_state_dir / "warp"
        warp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        warp_dir.chmod(0o700)
        requested_count = 1 if args.warp_command == "register" else args.count
        if requested_count < 1:
            parser.error("warp provisioning count must be at least 1")
        interval_seconds = 0.0 if args.warp_command == "register" else args.interval_seconds
        if interval_seconds < 0:
            parser.error("warp provisioning interval must not be negative")
        destinations = (
            (_next_warp_config(warp_dir),)
            if args.warp_command == "register"
            else tuple(
                warp_dir / f"warp-{index:02d}.json"
                for index in range(1, requested_count + 1)
                if not (warp_dir / f"warp-{index:02d}.json").exists()
            )
        )
        for registration_index, destination in enumerate(destinations):
            command = (
                configured.jobili_warp_binary,
                "--config",
                str(destination),
                "register",
                "--accept-tos",
            )
            return_code = runner(command)
            if return_code != 0:
                return return_code
            if not destination.is_file():
                parser.error("usque registration completed without creating the requested config")
            destination.chmod(0o600)
            print(destination)
            if registration_index + 1 < len(destinations) and interval_seconds:
                sleeper(interval_seconds)
        return 0

    parser.error("unsupported egress command")
