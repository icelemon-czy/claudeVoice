"""CLI stop/status: a stop reaches every call on the machine, kills a daemon that will not
go, closes a dead daemon's record, and never signals a pid that is not a daemon."""
import json
import signal
import subprocess
import sys
import time

import pytest

from claudevoice import cli, state

# A stand-in daemon. Its command line says "claudevoice start", so the identity check
# accepts it, and it behaves in one of three ways.
FAKE = r"""
import os, signal, sys, time
mode, control = sys.argv[1], sys.argv[2]
if mode == "wedged":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
while mode != "control" or not os.path.exists(control):
    time.sleep(0.02)
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDEVOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-here")
    monkeypatch.setattr(cli, "STOP_GRACE_S", 0.4)
    monkeypatch.setattr(cli, "STOP_TERM_S", 0.4)
    monkeypatch.setattr(cli, "STOP_KILL_S", 0.4)
    return state.private_dir(tmp_path / "state")


def _call(root, session, mode):
    """A session directory whose status.json points at a live fake daemon."""
    directory = state.private_dir(root / session)
    proc = subprocess.Popen(
        [sys.executable, "-c", FAKE, mode, str(directory / "control.json"),
         "claudevoice", "start"],
        stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    now = time.time()
    state.atomic_write(directory / "status.json", json.dumps(
        {"pid": proc.pid, "phase": "running", "started_at": now, "at": now, "ended": None}))
    return directory, proc


def _status(directory, pid, phase="running"):
    directory.mkdir(parents=True, exist_ok=True)
    now = time.time()
    state.atomic_write(directory / "status.json", json.dumps(
        {"pid": pid, "phase": phase, "started_at": now, "at": now, "ended": None}))
    return directory


def _reap(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait()


# ---------------------------------------------------------------- stop

def test_stop_asks_a_daemon_that_reads_control(root, capsys):
    directory, proc = _call(root, "other-session", "control")
    try:
        assert cli.main(["stop"]) == 0
        assert proc.wait(5) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["stopped"] == [{"session": "other-session", "pid": proc.pid,
                                   "how": "control"}]
        assert json.loads((directory / "control.json").read_text())["command"] == "stop"
    finally:
        _reap(proc)


def test_stop_signals_a_daemon_that_never_reads_control(root, capsys):
    directory, proc = _call(root, "other-session", "term")
    try:
        assert cli.main(["stop"]) == 0
        assert proc.wait(5) == -signal.SIGTERM
        out = json.loads(capsys.readouterr().out)
        assert out["stopped"][0]["how"] == "term"
        status = json.loads((directory / "status.json").read_text())
        assert status["phase"] == "ended" and status["ended"]["reason"] == "term"
    finally:
        _reap(proc)


def test_stop_kills_a_wedged_daemon(root, capsys):
    directory, proc = _call(root, "other-session", "wedged")
    try:
        assert cli.main(["stop"]) == 0
        assert proc.wait(5) == -signal.SIGKILL
        out = json.loads(capsys.readouterr().out)
        assert out["stopped"][0]["how"] == "kill"
        status = json.loads((directory / "status.json").read_text())
        assert status["phase"] == "ended" and status["ended"]["reason"] == "kill"
    finally:
        _reap(proc)


def test_stop_never_signals_a_pid_that_is_not_a_daemon(root, capsys):
    stranger = subprocess.Popen(["sleep", "30"])
    try:
        directory = _status(root / "other-session", stranger.pid)
        assert cli.main(["stop"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["stopped"] == [] and out["cleaned"] == ["other-session"]
        assert stranger.poll() is None                 # untouched
        status = json.loads((directory / "status.json").read_text())
        assert status["phase"] == "ended" and status["ended"]["reason"] == "stale"
    finally:
        _reap(stranger)


def test_stop_leaves_a_request_for_a_call_still_coming_up(root, capsys):
    state.private_dir(root / "sid-here")               # no status yet
    assert cli.main(["stop"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pending_start"] is True and out["absent"] is False
    record = json.loads((root / "sid-here" / "control.json").read_text())
    assert record["command"] == "stop"


def test_stop_reports_absent_when_nothing_is_there(root, capsys):
    assert cli.main(["stop"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["absent"] is True and out["stopped"] == [] and out["cleaned"] == []
    assert not (root / "sid-here").exists()            # nothing written for a non-call


# ---------------------------------------------------------------- status

def test_status_lists_a_call_in_another_session(root, capsys):
    _, proc = _call(root, "other-session", "term")
    try:
        assert cli.main(["status"]) == 1               # this session has no status
        out = json.loads(capsys.readouterr().out)
        assert out["phase"] == "absent"
        assert out["other_calls"] == [{"session": "other-session", "phase": "running",
                                       "pid": proc.pid}]
    finally:
        _reap(proc)


def test_status_ignores_a_record_whose_daemon_is_gone(root, capsys):
    _status(root / "other-session", 999999)
    assert cli.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["other_calls"] == []


# ---------------------------------------------------------------- start guards

def test_start_refuses_a_configured_device_that_is_not_there(root, monkeypatch, capsys):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")
    monkeypatch.setenv("QWEN_WORKSPACE_ID", "ws-test")
    monkeypatch.setenv("CLAUDEVOICE_INPUT_DEVICE", "No Such Microphone 9000")
    monkeypatch.setenv("CLAUDEVOICE_OUTPUT_DEVICE", "")
    assert cli.main(["start"]) == 1
    assert "找不到麦克风设备" in capsys.readouterr().err
    assert not (root / "sid-here").exists()            # nothing was opened or created


def test_start_guard_leaves_the_mac_default_alone(root, monkeypatch):
    # Nothing pinned: the call follows the Mac, so the guard must not look at any device
    # (this stand-in would raise on any query).
    monkeypatch.setitem(sys.modules, "sounddevice", object())
    monkeypatch.setenv("CLAUDEVOICE_INPUT_DEVICE", "")
    monkeypatch.setenv("CLAUDEVOICE_OUTPUT_DEVICE", "")
    assert cli._missing_device() is None


def test_requested_at_uses_the_spawner_stamp_and_clamps_the_future(monkeypatch):
    monkeypatch.setenv("CLAUDEVOICE_STARTED_AT", "1000.5")
    assert cli._requested_at(2000.0) == 1000.5
    monkeypatch.setenv("CLAUDEVOICE_STARTED_AT", "3000.0")
    assert cli._requested_at(2000.0) == 2000.0
    monkeypatch.setenv("CLAUDEVOICE_STARTED_AT", "junk")
    assert cli._requested_at(2000.0) == 2000.0
    monkeypatch.delenv("CLAUDEVOICE_STARTED_AT")
    assert cli._requested_at(2000.0) == 2000.0
