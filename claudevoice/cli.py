"""CLI: start (foreground) / status / stop / doctor.

`start` runs the call in the FOREGROUND — the caller backgrounds it. The plugin command
uses one background Bash tool call, so the daemon inherits THIS session's environment
(socket, token, session id, pid), which is the ownership proof. No cd, no subshell, no
wrapper script.

`status`/`stop` only read or write the state directory. `stop` reaches every call on the
machine, not just this session's: a daemon outlives the Claude session that started it.
`doctor` checks config, session env and audio devices without opening any connection or
device.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from claudevoice import __version__, config, relay
from claudevoice.state import atomic_write, private_dir

LIVE_PHASES = ("starting", "connecting", "running", "exiting")
STOP_GRACE_S = 6.0     # a daemon that got the request says goodbye and writes its own end
STOP_TERM_S = 4.0      # SIGTERM → the same graceful path
STOP_KILL_S = 2.0      # SIGKILL → gone


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claudevoice",
        description="Voice-call this Claude Code session via Aliyun Qwen-Omni-Realtime.")
    parser.add_argument("--version", action="version", version=f"claudevoice {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("start", help="start a voice call attached to this session (foreground)")
    sub.add_parser("status", help="print this session's call status as JSON")
    sub.add_parser("stop", help="hang up every voice call on this machine")
    sub.add_parser("doctor", help="check config, session env and audio devices; open nothing")
    return parser


def _session_id() -> str:
    return os.environ.get(relay.SESSION_ENV, "")


def _session_dir() -> Path:
    return config.state_root() / _session_id()


def _read_status() -> dict | None:
    return _read_status_in(_session_dir())


def _read_status_in(directory: Path) -> dict | None:
    try:
        data = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _alive(pid: object) -> bool:
    """Whether `pid` is a live process. A zombie counts as gone: it holds no locks and
    cannot be signalled into anything."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True                     # exists but is not ours to signal
    try:
        stat = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(stat) and not stat.startswith("Z")


def _is_daemon(pid: int) -> bool:
    """status.json's pid must still be a claudevoice process: pids get reused, and a stop
    must never signal a stranger."""
    try:
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "claudevoice" in command


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def _wait_gone(pids: set[int], timeout: float) -> set[int]:
    """The subset of `pids` still alive after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    left = {pid for pid in pids if _alive(pid)}
    while left and time.monotonic() < deadline:
        time.sleep(0.2)
        left = {pid for pid in left if _alive(pid)}
    return left


def _write_control(directory: Path, reason: str = "cli") -> None:
    atomic_write(directory / "control.json",
                 json.dumps({"command": "stop", "at": time.time(), "reason": reason}) + "\n")


def _mark_ended(directory: Path, status: dict, reason: str) -> None:
    now = time.time()
    status.update(phase="ended", at=now, ended={"reason": reason, "ended_at": now})
    atomic_write(directory / "status.json", json.dumps(status, ensure_ascii=False))


def _other_calls() -> list[dict]:
    """Live calls whose state lives under another session's directory — a daemon outlives
    the Claude session that started it."""
    here = _session_id()
    found = []
    try:
        directories = sorted(p for p in config.state_root().iterdir() if p.is_dir())
    except OSError:
        return found
    for directory in directories:
        if directory.name == here:
            continue
        status = _read_status_in(directory)
        if not status or status.get("phase") not in LIVE_PHASES:
            continue
        pid = status.get("pid")
        if _alive(pid) and _is_daemon(pid):
            found.append({"session": directory.name, "phase": status["phase"], "pid": pid})
    return found


def cmd_status() -> int:
    if not _session_id():
        print(json.dumps({"phase": "absent", "error": "session_env_missing",
                          "other_calls": _other_calls()}, ensure_ascii=False))
        return 1
    data = _read_status()
    if data is None:
        print(json.dumps({"phase": "absent", "other_calls": _other_calls()},
                         ensure_ascii=False))
        return 1
    data["other_calls"] = _other_calls()
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_stop() -> int:
    """Stop every call on this machine, not just this session's.

    The polite request goes first (control.json). A daemon that never reads it — it is
    still coming up, or it is wedged — is signalled, then killed. A record left by a daemon
    that died without ending is closed, so nothing keeps reporting a call that is not there.
    """
    here = _session_dir() if _session_id() else None
    try:
        directories = sorted(p for p in config.state_root().iterdir() if p.is_dir())
    except OSError:
        directories = []
    live: list[tuple[Path, dict, int]] = []
    cleaned: list[str] = []
    asked_start = False
    for directory in directories:
        status = _read_status_in(directory)
        if status is None:
            if directory == here:
                # No status yet: a call may still be coming up (resolving the package,
                # waiting for a lock). Leave the request where the daemon will read it
                # the moment it starts — it is stamped, so a later call sees it as history.
                _write_control(directory)
                asked_start = True
            continue
        pid = status.get("pid")
        if _alive(pid) and _is_daemon(pid):
            _write_control(directory)
            live.append((directory, status, pid))
        elif status.get("phase") in LIVE_PHASES:
            _mark_ended(directory, status, "stale")
            cleaned.append(directory.name)

    survivors = _wait_gone({pid for _, _, pid in live}, STOP_GRACE_S)
    termed = set(survivors)
    for pid in termed:
        _signal(pid, signal.SIGTERM)
    survivors = _wait_gone(termed, STOP_TERM_S)
    for pid in survivors:
        _signal(pid, signal.SIGKILL)
    _wait_gone(survivors, STOP_KILL_S)

    stopped = []
    for directory, status, pid in live:
        how = "kill" if pid in survivors else "term" if pid in termed else "control"
        current = _read_status_in(directory) or status
        if how != "control" and current.get("phase") in LIVE_PHASES:
            _mark_ended(directory, current, how)     # it did not get to write its own end
        stopped.append({"session": directory.name, "pid": pid, "how": how})

    result = {"requested": "stop", "stopped": stopped, "cleaned": cleaned,
              "pending_start": asked_start,
              "absent": not (stopped or cleaned or asked_start)}
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["absent"] else 0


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


def _requested_at(now: float) -> float:
    """When the caller asked for this call. The spawner stamps CLAUDEVOICE_STARTED_AT so a
    stop issued while the package was still resolving is not mistaken for history."""
    try:
        stamped = float(os.environ.get("CLAUDEVOICE_STARTED_AT", ""))
    except ValueError:
        return now
    return min(stamped, now) if stamped > 0 else now


def _missing_device() -> str | None:
    """A configured input/output device that is not there right now. The call would fail
    seconds later with a bare PortAudio error, so say which device before opening anything."""
    try:
        import sounddevice as sd
    except Exception:                      # the audio backend itself: doctor reports it
        return None
    for kind, selector, label in (("input", config.input_device(), "麦克风"),
                                  ("output", config.output_device(), "扬声器")):
        if not selector:
            continue
        try:
            sd.query_devices(selector, kind=kind)
        except Exception:
            name = f"CLAUDEVOICE_{kind.upper()}_DEVICE"
            return (f"找不到{label}设备 {selector!r}（没连接？）。把 {name} 改成 "
                    "claudevoice doctor 列出的设备名，或留空用系统默认。")
    return None


def cmd_start() -> int:
    from claudevoice.audio import AudioLock, Capture, PlaybackSink
    from claudevoice.daemon import VoiceDaemon
    from claudevoice.qwen import QwenRealtimeSession

    requested_at = _requested_at(time.time())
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
    device_error = _missing_device()
    if device_error:
        print(device_error, file=sys.stderr)
        return 1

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
            rollover_minutes=float(config.cfg("CLAUDEVOICE_ROLLOVER_MINUTES", "110")),
            started_at=requested_at)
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
    try:
        return handlers[args.command]()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())