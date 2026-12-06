"""State invariants + hook scripts under the SYSTEM python3 (proving 3.9 compatibility):
atomic status, control de-duplication and startup-history adoption, inbox offset/partial-line
handling, hook liveness gates, tag scanning, and the never-stdout/always-exit-0 contract.
"""
import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claudevoice import state

HOOKS_DIR = Path(__file__).resolve().parent.parent / "plugin" / "hooks"
SYSTEM_PYTHON = "/usr/bin/python3"


# ---------------------------------------------------------------- state module

def test_private_dir_mode(tmp_path):
    directory = state.private_dir(tmp_path / "root" / "sid")
    assert directory.is_dir()
    assert (directory.stat().st_mode & 0o777) == 0o700


def test_atomic_write_no_partial_and_mode(tmp_path):
    target = tmp_path / "status.json"
    state.atomic_write(target, json.dumps({"a": 1}))
    assert json.loads(target.read_text()) == {"a": 1}
    assert (target.stat().st_mode & 0o777) == 0o600
    state.atomic_write(target, json.dumps({"a": 2}))
    assert json.loads(target.read_text()) == {"a": 2}
    assert not list(tmp_path.glob(".tmp-*"))       # no temp leftovers


def test_status_fields_counts_only(tmp_path):
    status = state.Status(tmp_path, session_id="sid-1", cwd="/w", model="m", voice="Tina")
    status.publish(phase="running", pending=2, heard_count=5)
    data = json.loads((tmp_path / "status.json").read_text())
    assert data["phase"] == "running" and data["pending"] == 2
    assert data["session"] == {"id": "sid-1", "cwd": "/w"}
    assert data["instance"] and data["pid"] == os.getpid()
    # no text previews, no socket path, no token anywhere in the record
    assert set(data) == {"instance", "pid", "phase", "started_at", "at", "session", "relay",
                         "relay_count", "pending", "heard_count", "reconnecting", "ended",
                         "model", "voice"}
    first_at = data["at"]
    time.sleep(0.01)
    status.heartbeat()
    assert json.loads((tmp_path / "status.json").read_text())["at"] > first_at
    status.end("idle")
    ended = json.loads((tmp_path / "status.json").read_text())
    assert ended["phase"] == "ended" and ended["ended"]["reason"] == "idle"


def test_control_reader_dedupe_and_startup_history(tmp_path):
    path = tmp_path / "control.json"
    state.atomic_write(path, json.dumps({"command": "stop", "at": 100.0}))
    reader = state.ControlReader(path)             # present at startup → history
    assert reader.poll() is None
    state.atomic_write(path, json.dumps({"command": "stop", "at": 200.0}))
    record = reader.poll()
    assert record["at"] == 200.0
    assert reader.poll() is None                   # same at → not new
    state.atomic_write(path, json.dumps({"command": "stop", "at": 200.0, "reason": "x"}))
    assert reader.poll() is None


def test_control_reader_missing_file(tmp_path):
    reader = state.ControlReader(tmp_path / "absent.json")
    assert reader.poll() is None


def test_control_reader_since_delivers_a_stop_issued_after_the_call_was_asked_for(tmp_path):
    path = tmp_path / "control.json"
    state.atomic_write(path, json.dumps({"command": "stop", "at": 200.0}))
    reader = state.ControlReader(path, since=150.0)   # written after we were asked for
    assert reader.poll()["at"] == 200.0
    assert reader.poll() is None                      # delivered once


def test_control_reader_since_keeps_older_content_as_history(tmp_path):
    path = tmp_path / "control.json"
    state.atomic_write(path, json.dumps({"command": "stop", "at": 100.0}))
    reader = state.ControlReader(path, since=150.0)
    assert reader.poll() is None


def test_control_cutoff_never_goes_before_the_previous_call(tmp_path):
    state.atomic_write(tmp_path / "status.json",
                       json.dumps({"at": 500.0, "ended": {"ended_at": 520.0}}))
    assert state.control_cutoff(tmp_path, 100.0) == 520.0   # a stop at 510 was that call's
    assert state.control_cutoff(tmp_path, 600.0) == 600.0
    assert state.control_cutoff(tmp_path / "absent", 600.0) == 600.0
    state.atomic_write(tmp_path / "status.json", "not json")
    assert state.control_cutoff(tmp_path, 600.0) == 600.0


def test_inbox_reader_offset_and_partial_line(tmp_path):
    path = tmp_path / "inbox.jsonl"
    reader = state.InboxReader(path)
    assert reader.poll() == []                     # absent file
    path.write_bytes(b'{"at":1,"text":"one"}\n{"at":2,"tex')
    entries = reader.poll()
    assert entries == [{"at": 1, "text": "one"}]   # partial tail buffered
    assert reader.poll() == []
    with open(path, "ab") as handle:
        handle.write(b't":"two"}\n')
    assert reader.poll() == [{"at": 2, "text": "two"}]


def test_inbox_reader_truncate_resets(tmp_path):
    path = tmp_path / "inbox.jsonl"
    reader = state.InboxReader(path)
    path.write_bytes(b'{"at":1,"pad":"xxxxxxxx"}\n')
    reader.poll()
    path.write_bytes(b'{"at":9}\n')                # shrunk → reset
    assert reader.poll() == [{"at": 9}]


def test_inbox_reader_skips_malformed(tmp_path):
    path = tmp_path / "inbox.jsonl"
    path.write_bytes(b'not json\n{"at":1}\n\n')
    assert state.InboxReader(path).poll() == [{"at": 1}]


# ---------------------------------------------------------------- hook scripts

def _hook_env(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("CLAUDEVOICE_STATE_DIR", str(root))
    return root


def _write_status(root, sid, *, phase="running", age=0.0):
    directory = root / sid
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "status.json").write_text(json.dumps(
        {"phase": phase, "at": time.time() - age, "instance": "test"}), encoding="utf-8")
    return directory


def _run_hook(script, payload, env_root):
    env = dict(os.environ, CLAUDEVOICE_STATE_DIR=str(env_root))
    return subprocess.run([SYSTEM_PYTHON, str(HOOKS_DIR / script)],
                          input=json.dumps(payload), capture_output=True, text=True,
                          env=env, timeout=15)


def _transcript(tmp_path, records):
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                    encoding="utf-8")
    return path


TAG = "⟨v#0123456789abcdef⟩"


def test_stop_hook_appends_with_tags(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    directory = _write_status(root, "sid-1")
    transcript = _transcript(tmp_path, [
        {"type": "user", "message": {"role": "user", "content": f"修 bug {TAG}"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}],
                                          "stop_reason": "end_turn"}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "r"}]}},
        {"type": "user", "isMeta": True, "message": {"content": "meta"}},
        {"type": "user", "message": {"role": "user", "content": "typed question"}},
    ])
    result = _run_hook("stop_hook.py", {"session_id": "sid-1",
                                        "last_assistant_message": "修好了",
                                        "transcript_path": str(transcript)}, root)
    assert result.returncode == 0 and result.stdout == ""
    entries = [json.loads(line) for line in
               (directory / "inbox.jsonl").read_text().splitlines()]
    assert len(entries) == 1
    assert entries[0]["text"] == "修好了"
    assert entries[0]["tags"] == [TAG]             # tool_result/meta skipped, tagged found
    assert entries[0]["scan_ok"] is True


def test_stop_hook_typed_turn_no_tags(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    directory = _write_status(root, "sid-1")
    transcript = _transcript(tmp_path, [
        {"type": "user", "message": {"role": "user", "content": "just typing"}},
    ])
    _run_hook("stop_hook.py", {"session_id": "sid-1", "last_assistant_message": "reply",
                               "transcript_path": str(transcript)}, root)
    entry = json.loads((directory / "inbox.jsonl").read_text().strip())
    assert entry["tags"] == [] and entry["scan_ok"] is True


def test_stop_hook_gates(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    # stale heartbeat → no append
    directory = _write_status(root, "sid-stale", age=120)
    _run_hook("stop_hook.py", {"session_id": "sid-stale", "last_assistant_message": "x"}, root)
    assert not (directory / "inbox.jsonl").exists()
    # ended phase → no append
    directory = _write_status(root, "sid-ended", phase="ended")
    _run_hook("stop_hook.py", {"session_id": "sid-ended", "last_assistant_message": "x"}, root)
    assert not (directory / "inbox.jsonl").exists()
    # absent status → no append
    _run_hook("stop_hook.py", {"session_id": "sid-absent", "last_assistant_message": "x"}, root)
    assert not (root / "sid-absent").exists()
    # live but blank message → no append
    directory = _write_status(root, "sid-live")
    _run_hook("stop_hook.py", {"session_id": "sid-live", "last_assistant_message": "  "}, root)
    assert not (directory / "inbox.jsonl").exists()


def test_stop_hook_malformed_stdin_exits_zero(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    env = dict(os.environ, CLAUDEVOICE_STATE_DIR=str(root))
    result = subprocess.run([SYSTEM_PYTHON, str(HOOKS_DIR / "stop_hook.py")],
                            input="not json", capture_output=True, text=True, env=env,
                            timeout=15)
    assert result.returncode == 0 and result.stdout == ""


def test_stop_hook_unreadable_transcript_scan_fails(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    directory = _write_status(root, "sid-1")
    _run_hook("stop_hook.py", {"session_id": "sid-1", "last_assistant_message": "reply",
                               "transcript_path": str(tmp_path / "absent.jsonl")}, root)
    entry = json.loads((directory / "inbox.jsonl").read_text().strip())
    assert entry["scan_ok"] is False and entry["tags"] == []


def test_sessionend_hook_writes_stop(tmp_path, monkeypatch):
    root = _hook_env(tmp_path, monkeypatch)
    directory = _write_status(root, "sid-1")
    result = _run_hook("sessionend_hook.py", {"session_id": "sid-1", "reason": "clear"}, root)
    assert result.returncode == 0 and result.stdout == ""
    record = json.loads((directory / "control.json").read_text())
    assert record["command"] == "stop" and record["reason"] == "clear" and record["at"] > 0
    # stale call → nothing written
    directory = _write_status(root, "sid-stale", age=120)
    _run_hook("sessionend_hook.py", {"session_id": "sid-stale", "reason": "clear"}, root)
    assert not (directory / "control.json").exists()


def test_hook_scripts_are_py39_syntax():
    for name in ("stop_hook.py", "sessionend_hook.py"):
        source = (HOOKS_DIR / name).read_text(encoding="utf-8")
        ast.parse(source, feature_version=(3, 9))    # raises on 3.10+ syntax