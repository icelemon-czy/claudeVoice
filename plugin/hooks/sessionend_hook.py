#!/usr/bin/env python3
"""SessionEnd hook: hang up the call when the session ends (/clear, logout, exit).

Runs under SYSTEM python3 (3.9-compatible, stdlib only). Always exits 0, never writes
stdout. Writes control.json atomically; the daemon's ControlReader de-duplicates by `at`.
The session_id here is the ENDING session's id — the daemon bound to it reads the stop.
"""
import json
import os
import sys
import tempfile
import time

HEARTBEAT_FRESH_S = 30.0


def state_root():
    override = os.environ.get("CLAUDEVOICE_STATE_DIR")
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".local", "state", "claudevoice")


def live_call(session_id):
    path = os.path.join(state_root(), session_id, "status.json")
    try:
        with open(path, encoding="utf-8") as handle:
            status = json.load(handle)
    except Exception:
        return None
    if not isinstance(status, dict):
        return None
    if status.get("phase") not in ("connecting", "running"):
        return None
    try:
        age = time.time() - float(status.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if age > HEARTBEAT_FRESH_S or age < -5.0:
        return None
    return status


def atomic_write(path, data):
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        os.write(fd, data)
        os.close(fd)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    session_id = payload.get("session_id") or ""
    if not session_id:
        return
    if live_call(session_id) is None:
        return
    record = {"command": "stop", "at": time.time(),
              "reason": payload.get("reason") or "session_end"}
    path = os.path.join(state_root(), session_id, "control.json")
    try:
        atomic_write(path, (json.dumps(record) + "\n").encode("utf-8"))
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)