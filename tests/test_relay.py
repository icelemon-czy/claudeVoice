"""Relay invariants, on real AF_UNIX socketpairs (genuine peer pids):
auth before frame, peer-pid refusal sends zero token bytes, priority only for interrupts,
write-started is never replayed, identity loss refuses the post.
"""
import json
import os
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from claudevoice import relay


def _drain_server(server_sock):
    """Read everything the peer sends until EOF, then close. Returns (thread, out_list)."""
    out = []

    def run():
        data = b""
        try:
            while True:
                chunk = server_sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
        out.append(data)
        server_sock.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _lines(data):
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]


# ---------------------------------------------------------------- frame / tag shapes

def test_mint_tag_format():
    tag = relay.mint_tag()
    assert relay.TAG_RE.fullmatch(tag)
    assert tag != relay.mint_tag()


def test_frame_fields():
    body = json.loads(relay.frame("你好 ⟨v#0123456789abcdef⟩", "sid-1", "now"))
    assert body == {"type": "user",
                    "message": {"role": "user", "content": "你好 ⟨v#0123456789abcdef⟩"},
                    "session_id": "sid-1", "priority": "now"}
    plain = json.loads(relay.frame("hi"))
    assert "priority" not in plain and "session_id" not in plain


def test_auth_line_shape():
    assert json.loads(relay.auth_line("tok")) == {"type": "auth", "token": "tok"}


# ---------------------------------------------------------------- post_frame on a socketpair

def test_auth_precedes_frame_and_eof_drain():
    client, server = socket.socketpair()
    thread, out = _drain_server(server)
    report = relay.post_frame("/unused", "secret-token", "干活 ⟨v#0123456789abcdef⟩",
                              expected_pid=os.getpid(), session_id="sid-1",
                              connect=lambda path, timeout: client)
    thread.join(2)
    assert report["state"] == relay.STATE_POSTED
    assert report["frame_written"] and report["auth_written"] and report["drained"]
    records = _lines(out[0])
    assert records[0] == {"type": "auth", "token": "secret-token"}
    assert records[1]["message"]["content"] == "干活 ⟨v#0123456789abcdef⟩"
    assert records[1]["session_id"] == "sid-1"
    assert "priority" not in records[1]


def test_priority_now_rides_the_frame():
    client, server = socket.socketpair()
    thread, out = _drain_server(server)
    relay.post_frame("/unused", "tok", "停下 ⟨v#0123456789abcdef⟩",
                     expected_pid=os.getpid(), priority="now",
                     connect=lambda path, timeout: client)
    thread.join(2)
    assert _lines(out[0])[1]["priority"] == "now"


def test_peer_pid_mismatch_sends_zero_bytes():
    client, server = socket.socketpair()
    thread, out = _drain_server(server)
    report = relay.post_frame("/unused", "secret-token", "text",
                              expected_pid=os.getpid() + 1,   # not the peer
                              connect=lambda path, timeout: client)
    thread.join(2)
    assert out[0] == b""                       # not one byte — especially no token
    assert report["state"] == relay.STATE_NOT_SENT
    assert report["error"] == "relay_peer_pid_mismatch"
    assert not report["auth_written"] and not report["frame_started"]


def test_connect_failure_is_not_sent():
    def refuse(path, timeout):
        raise ConnectionRefusedError("no listener")
    report = relay.post_frame("/unused", "tok", "text", expected_pid=os.getpid(),
                              connect=refuse)
    assert report["state"] == relay.STATE_NOT_SENT
    assert not report["frame_started"]
    assert "ConnectionRefusedError" in report["error"]


class _FailSecondSend:
    """Delegates everything; the SECOND sendall (the user frame) raises mid-write."""

    def __init__(self, sock):
        self._sock = sock
        self._calls = 0

    def getsockopt(self, *a):
        return self._sock.getsockopt(*a)

    def sendall(self, data):
        self._calls += 1
        if self._calls == 2:
            raise OSError("boom mid-write")
        return self._sock.sendall(data)

    def shutdown(self, how):
        return self._sock.shutdown(how)

    def recv(self, n):
        return self._sock.recv(n)

    def close(self):
        return self._sock.close()


def test_write_started_is_post_unknown_never_not_sent():
    client, server = socket.socketpair()
    thread, out = _drain_server(server)
    report = relay.post_frame("/unused", "tok", "text", expected_pid=os.getpid(),
                              connect=lambda path, timeout: _FailSecondSend(client))
    thread.join(2)
    assert report["frame_started"] and not report["frame_written"]
    assert report["state"] == relay.STATE_POST_UNKNOWN   # owed forever, never replayed


# ---------------------------------------------------------------- binding & identity

def _write_registry(home, pid, session_id, socket_path):
    sessions = home / ".claude" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "sessionId": session_id, "messagingSocketPath": str(socket_path)}),
        encoding="utf-8")


def test_resolve_binding_missing_env(monkeypatch):
    for name in (relay.SOCKET_ENV, relay.TOKEN_ENV, relay.SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    binding, error = relay.resolve_binding()
    assert binding is None and error == "session_env_missing"


def test_resolve_binding_from_env(monkeypatch, tmp_path):
    sock_path = tmp_path / "12345.sock"
    sock_path.touch()
    monkeypatch.setenv(relay.SOCKET_ENV, str(sock_path))
    monkeypatch.setenv(relay.TOKEN_ENV, "tok")
    monkeypatch.setenv(relay.SESSION_ENV, "sid-1")
    monkeypatch.setenv(relay.PID_ENV, "12345")
    binding, error = relay.resolve_binding()
    assert error == ""
    assert binding.socket_path == str(sock_path)
    assert binding.expected_pid == 12345
    assert binding.session_id == "sid-1"
    assert "tok" not in repr(binding)          # the token never reaches a repr


def test_resolve_binding_socket_fallback_via_registry(monkeypatch, tmp_path):
    home = tmp_path / "home"
    real_sock = tmp_path / "real.sock"
    real_sock.touch()
    _write_registry(home, 4242, "sid-1", real_sock)
    monkeypatch.setattr(relay.Path, "home", lambda: home)
    monkeypatch.setenv(relay.SOCKET_ENV, str(tmp_path / "missing.sock"))
    monkeypatch.setenv(relay.TOKEN_ENV, "tok")
    monkeypatch.setenv(relay.SESSION_ENV, "sid-1")
    monkeypatch.setenv(relay.PID_ENV, "4242")
    binding, error = relay.resolve_binding()
    assert error == "" and binding.socket_path == str(real_sock)


def test_check_identity_rules(tmp_path):
    sock = tmp_path / "s.sock"
    sock.touch()
    binding = relay.Binding(socket_path=str(sock), session_id="sid-1",
                            expected_pid=777, token="tok")
    assert relay.check_identity(binding, home=tmp_path) == "registry_missing"
    _write_registry(tmp_path, 777, "sid-1", sock)
    assert relay.check_identity(binding, home=tmp_path) is None
    _write_registry(tmp_path, 777, "other-session", sock)
    assert relay.check_identity(binding, home=tmp_path) == "registry_session_mismatch"
    _write_registry(tmp_path, 777, "sid-1", tmp_path / "elsewhere.sock")
    assert relay.check_identity(binding, home=tmp_path) == "registry_socket_mismatch"


# ---------------------------------------------------------------- SocketBackend end-to-end

def test_backend_post_over_real_listener(monkeypatch, tmp_path):
    home = tmp_path / "home"
    # macOS sun_path is 104 bytes; pytest's tmp_path is too deep for a real bind.
    short_dir = tempfile.mkdtemp(prefix="cvr-")
    sock_path = Path(short_dir) / f"{os.getpid()}.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)
    out = []

    def accept_and_drain():
        conn, _ = server.accept()
        data = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
        out.append(data)
        conn.close()

    thread = threading.Thread(target=accept_and_drain, daemon=True)
    thread.start()
    _write_registry(home, os.getpid(), "sid-live", sock_path)
    monkeypatch.setattr(relay.Path, "home", lambda: home)
    monkeypatch.setenv(relay.SOCKET_ENV, str(sock_path))
    monkeypatch.setenv(relay.TOKEN_ENV, "tok")
    monkeypatch.setenv(relay.SESSION_ENV, "sid-live")
    monkeypatch.setenv(relay.PID_ENV, str(os.getpid()))

    backend = relay.SocketBackend()
    assert backend.bind() is None
    tag = relay.mint_tag()
    report = backend.post("帮我看看目录", tag)
    thread.join(2)
    assert report["state"] == relay.STATE_POSTED and report["drained"]
    records = _lines(out[0])
    assert records[0]["type"] == "auth"
    assert records[1]["message"]["content"] == f"帮我看看目录 {tag}"
    assert records[1]["session_id"] == "sid-live"
    server.close()
    sock_path.unlink(missing_ok=True)
    os.rmdir(short_dir)


def test_backend_refuses_after_identity_loss(monkeypatch, tmp_path):
    home = tmp_path / "home"
    sock_path = tmp_path / f"{os.getpid()}.sock"
    sock_path.touch()
    _write_registry(home, os.getpid(), "sid-live", sock_path)
    monkeypatch.setattr(relay.Path, "home", lambda: home)
    monkeypatch.setenv(relay.SOCKET_ENV, str(sock_path))
    monkeypatch.setenv(relay.TOKEN_ENV, "tok")
    monkeypatch.setenv(relay.SESSION_ENV, "sid-live")
    monkeypatch.setenv(relay.PID_ENV, str(os.getpid()))
    backend = relay.SocketBackend()
    assert backend.bind() is None
    _write_registry(home, os.getpid(), "a-different-session", sock_path)
    report = backend.post("text", relay.mint_tag())
    assert report["state"] == relay.STATE_NOT_SENT
    assert report["error"] == "registry_session_mismatch"
    assert not report["frame_started"]


def test_backend_unbound_refuses():
    backend = relay.SocketBackend()
    report = backend.post("text", relay.mint_tag())
    assert report["state"] == relay.STATE_NOT_SENT
    assert report["error"] == "not_bound"