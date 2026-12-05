"""CLI entry point. Subcommands grow with the daemon: `start` runs the call in the FOREGROUND
(the caller backgrounds it — the plugin command uses a background Bash tool call, so the daemon
inherits this session's environment, which is the ownership proof). `status`/`stop` only read or
write the state directory; `doctor` checks config and devices without opening anything.
"""
from __future__ import annotations

import argparse
import sys

from claudevoice import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claudevoice",
        description="Voice-call this Claude Code session via Aliyun Qwen-Omni-Realtime.")
    parser.add_argument("--version", action="version", version=f"claudevoice {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("start", help="start a voice call attached to this session (foreground)")
    sub.add_parser("status", help="print this session's call status as JSON")
    sub.add_parser("stop", help="ask the running call to hang up")
    sub.add_parser("doctor", help="check config, session env and audio devices; open nothing")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    # Placeholder until the daemon lands (implementation step 7).
    print(f"claudevoice {args.command}: not implemented yet", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())