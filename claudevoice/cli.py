"""CLI: start (foreground) / status / stop / doctor.

`start` runs the call in the FOREGROUND — the caller backgrounds it. The plugin command
uses one background Bash tool call, so the daemon inherits THIS session's environment
(socket, token, session id, pid), which is the ownership proof. No cd, no subshell, no
wrapper script.

`status`/`stop` only read or write the state directory. `doctor` checks config, session
env and audio devices without opening any connection or device.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sys
import time
from pathlib import Path

from claudevoice import __version__, config, relay
from claudevoice.state import atomic_write, private_dir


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


def _session_id() -> str:
    return os.environ.get(relay.SESSION_ENV, "")


def _session_dir() -> Path:
    return config.state_root() / _session_id()


def _read_status() -> dict | None:
    try:
        data = json.loads((_session_dir() / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def cmd_status() -> int:
    if not _session_id():
        print(json.dumps({"phase": "absent", "error": "session_env_missing"}))
        return 1
    data = _read_status()
    if data is None:
        print(json.dumps({"phase": "absent"}))
        return 1
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_stop() -> int:
    if not _session_id() or _read_status() is None:
        print(json.dumps({"phase": "absent"}))
        return 1
    atomic_write(_session_dir() / "control.json",
                 json.dumps({"command": "stop", "at": time.time(), "reason": "cli"}) + "\n")
    print(json.dumps({"requested": "stop"}))
    return 0


def cmd_doctor() -> int:
    report: dict = {"ok": True}
    missing = config.missing_credentials()
    report["config"] = {
        "missing": missing,
        "settings": config.snapshot(("QWEN_REALTIME_MODEL", "QWEN_VOICE", "QWEN_VAD",
                                     "QWEN_REGION", "QWEN_INPUT_RATE", "QWEN_OUTPUT_RATE")),
    }
    if missing:
        report["ok"] = False
    try:
        report["config"]["uri"] = config.realtime_uri()
    except config.ConfigError as exc:
        report["config"]["uri_error"] = str(exc)
        report["ok"] = False

    socket_path = os.environ.get(relay.SOCKET_ENV, "")
    binding, bind_error = relay.resolve_binding()
    identity = relay.check_identity(binding) if binding else bind_error
    report["session"] = {
        "session_env": bool(_session_id()),
        "socket_env": bool(socket_path),
        "token_env": bool(os.environ.get(relay.TOKEN_ENV)),
        "pid_env": bool(os.environ.get(relay.PID_ENV)),
        "socket_exists": bool(socket_path and os.path.exists(socket_path)),
        "bind": bind_error or "ok",
        "identity": identity or "ok",
    }
    if bind_error or identity:
        report["ok"] = False

    try:
        import sounddevice as sd
        devices = sd.query_devices()
        report["audio"] = {
            "input_devices": sum(1 for d in devices if d["max_input_channels"] > 0),
            "output_devices": sum(1 for d in devices if d["max_output_channels"] > 0),
        }
        for kind, selector in (("input", config.input_device()),
                               ("output", config.output_device())):
            try:
                resolved = sd.query_devices(selector or None, kind=kind)
                report["audio"][f"{kind}_selected"] = selector or "(system default)"
                report["audio"][f"{kind}_resolved"] = resolved["name"]
                if "find my" in resolved["name"].lower():
                    report["audio"][f"{kind}_warning"] = (
                        "phantom 'Find My' device opens but delivers silence — "
                        "set CLAUDEVOICE_INPUT_DEVICE / CLAUDEVOICE_OUTPUT_DEVICE")
                    report["ok"] = False
            except Exception as exc:
                report["audio"][f"{kind}_error"] = f"{type(exc).__name__}: {exc}"
                report["ok"] = False
        if not report["audio"]["input_devices"] or not report["audio"]["output_devices"]:
            report["ok"] = False
    except Exception as exc:
        report["audio"] = {"error": f"{type(exc).__name__}: {exc}"}
        report["ok"] = False

    try:
        root = config.state_root()
        private_dir(root)
        report["state"] = {"root": str(root), "writable": os.access(root, os.W_OK)}
    except Exception as exc:
        report["state"] = {"error": str(exc)}
        report["ok"] = False
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_start() -> int:
    from claudevoice.audio import AudioLock, Capture, PlaybackSink
    from claudevoice.daemon import VoiceDaemon
    from claudevoice.qwen import QwenRealtimeSession

    session_id = _session_id()
    if not session_id:
        print("start must run inside a Claude Code session's Bash tool "
              "(CLAUDE_CODE_SESSION_ID missing)", file=sys.stderr)
        return 1
    missing = config.missing_credentials()
    if missing:
        print(f"missing settings: {', '.join(missing)} — fill ~/.config/claudevoice/.env",
              file=sys.stderr)
        return 2

    state_dir = private_dir(config.state_root() / session_id)
    instance_fd = os.open(state_dir / "instance.lock", os.O_CREAT | os.O_RDWR, 0o600)
    audio_lock = AudioLock(config.state_root() / "audio.lock")
    try:
        try:
            fcntl.flock(instance_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("a call is already running for this session", file=sys.stderr)
            return 3
        if not audio_lock.acquire(bound_s=10.0):
            print("audio busy: another voice call holds this machine's audio lock",
                  file=sys.stderr)
            return 3

        backend = relay.SocketBackend()
        bind_error = backend.bind()
        if bind_error:
            print(f"relay bind failed: {bind_error}", file=sys.stderr)
            return 1

        sink = PlaybackSink(rate=config.output_rate(), device=config.output_device() or None)
        time.sleep(0.3)                              # let the writer thread open the device
        if sink.dead:
            print(f"cannot open the speaker device: {sink.open_error} "
                  "(run: claudevoice doctor)", file=sys.stderr)
            sink.close()
            return 1

        uri = config.realtime_uri()
        api_key = config.cfg("DASHSCOPE_API_KEY")

        def session_factory():
            return QwenRealtimeSession(uri=uri, api_key=api_key)

        daemon = VoiceDaemon(
            session_id=session_id, state_dir=state_dir, backend=backend,
            session_factory=session_factory, sink=sink, cwd=os.getcwd(),
            idle_minutes=float(config.cfg("CLAUDEVOICE_IDLE_MINUTES", "10")),
            rollover_minutes=float(config.cfg("CLAUDEVOICE_ROLLOVER_MINUTES", "110")))
        daemon.capture = Capture(rate=config.input_rate(), on_audio=daemon._on_mic_pcm,
                                 device=config.input_device() or None)
        try:
            asyncio.run(daemon.run())
        except KeyboardInterrupt:
            pass
        return 0
    finally:
        audio_lock.release()
        try:
            fcntl.flock(instance_fd, fcntl.LOCK_UN)
        finally:
            os.close(instance_fd)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    config.load_env_file()
    handlers = {"start": cmd_start, "status": cmd_status, "stop": cmd_stop,
                "doctor": cmd_doctor}
    return handlers[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())