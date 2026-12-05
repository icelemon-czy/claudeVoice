"""SocketBackend — the one transport that hands the operator's words to Claude Code.

A transport, not a decision-maker: it connects, proves who is on the other end, writes one
frame, and reports exactly how far it got. It decides nothing about what the words mean.

Four properties, each the answer to a specific way a relay can hurt someone:

**The peer is proven before the auth line.** A socket path can be replaced. On darwin the peer
pid is read off the connected socket and compared to the pid we bound; a mismatch refuses
BEFORE the token is written, so a stranger never receives our credentials.

**`priority` rides the frame.** The receiver treats an omitted field as `next` — deliver after
the current turn. `now` makes the receiver abort the running turn. The relay carries the field;
it never decides it.

**How far the write got is the release rule.** A write that began stays owed forever and is
never replayed: the receiver may have acted on it already, and a relayed sentence is as
un-retractable as a keystroke. `not_sent` is true only when no byte of the user frame left.

**One writer.** A threading.Lock serializes posts (the daemon calls post via asyncio.to_thread);
the operator's sentences reach the socket in the order they were dispatched.

Ownership here is env inheritance: the daemon was started by THIS session's Bash tool, so it
holds this session's socket/token/session-id. The registry cross-check (per post) catches a
`/clear` or `/resume` that re-pointed the pid at another conversation.

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/backend/claude_code/relay.py.
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SOCKET_ENV = "CLAUDE_CODE_MESSAGING_SOCKET"
TOKEN_ENV = "CLAUDE_CODE_MESSAGING_TOKEN"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
PID_ENV = "CLAUDE_PID"

# macOS: getsockopt(SOL_LOCAL, LOCAL_PEERPID) on a connected AF_UNIX socket.
_SOL_LOCAL = 0
_LOCAL_PEERPID = 0x002

TAG_RE = re.compile(r"⟨v#([0-9a-f]{16})⟩")

# Transport states. Nothing here means "accepted" — semantic delivery is the inbox's job.
STATE_NOT_SENT = "not_sent"        # proven: no byte of the user frame was written
STATE_POSTED = "posted"            # the whole frame was written
STATE_POST_UNKNOWN = "post_unknown"  # the write began; its outcome is unknown; NEVER replay


def mint_tag() -> str:
    return f"⟨v#{uuid.uuid4().hex[:16]}⟩"


def auth_line(token: str) -> bytes:
    return (json.dumps({"type": "auth", "token": token}) + "\n").encode("utf-8")


def frame(text: str, session_id: str = "", priority: str = "") -> bytes:
    """The user frame. `text` is the full content (the backend appends the tag before calling).
    `session_id` closes the window where a /resume under the same pid switched conversations.
    `priority` is sent only when non-empty ("now"); omitted means queue behind the current turn.
    """
    body: dict = {"type": "user", "message": {"role": "user", "content": text}}
    if session_id:
        body["session_id"] = str(session_id)
    if priority:
        body["priority"] = str(priority)
    return (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")


def peer_pid_of(sock: socket.socket) -> int | None:
    """The pid at the other end of a connected AF_UNIX socket, or None when unreadable."""
    try:
        return int(struct.unpack("i", sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4))[0])
    except (OSError, struct.error):
        return None


def session_registry(pid: int, *, home: Path | str | None = None) -> dict | None:
    """The registry record for `pid`, or None when there is none we can read."""
    path = Path(home or Path.home()) / ".claude" / "sessions" / f"{int(pid)}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class Binding:
    socket_path: str
    session_id: str
    expected_pid: int
    token: str = field(repr=False)   # never in a repr, log or status file


def _pid_from_socket_name(socket_path: str) -> int | None:
    m = re.search(r"(\d+)\.sock$", os.path.basename(socket_path))
    return int(m.group(1)) if m else None


def _expected_pid(socket_path: str, session_id: str) -> int | None:
    """CLAUDE_PID first; then a registry scan by sessionId; then the socket file name."""
    raw = os.environ.get(PID_ENV, "")
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    sessions = Path.home() / ".claude" / "sessions"
    try:
        for path in sessions.glob("*.json"):
            reg = session_registry(int(path.stem)) if path.stem.isdigit() else None
            if reg and str(reg.get("sessionId") or "") == session_id:
                pid = reg.get("pid")
                if isinstance(pid, int) and pid > 0:
                    return pid
    except OSError:
        pass
    return _pid_from_socket_name(socket_path)


def resolve_binding() -> tuple[Binding | None, str]:
    """Bind to the session that started us, from the environment it handed down."""
    socket_path = os.environ.get(SOCKET_ENV, "")
    token = os.environ.get(TOKEN_ENV, "")
    session_id = os.environ.get(SESSION_ENV, "")
    if not session_id:
        return None, "session_env_missing"
    if not socket_path:
        return None, "relay_socket_missing"
    if not token:
        return None, "relay_token_missing"
    pid = _expected_pid(socket_path, session_id)
    if pid is None:
        return None, "relay_owner_unknown"
    # The env path may be normalized differently from the registry's; prefer whichever exists.
    if not os.path.exists(socket_path):
        reg = session_registry(pid)
        reg_socket = str((reg or {}).get("messagingSocketPath") or "")
        if reg_socket and os.path.exists(reg_socket):
            socket_path = reg_socket
        else:
            return None, "relay_socket_missing"
    return Binding(socket_path=socket_path, session_id=session_id,
                   expected_pid=pid, token=token), ""


def check_identity(binding: Binding, *, home: Path | str | None = None) -> str | None:
    """Does the live registry still describe the bound identity? None when it does.
    NEVER retargets: a registry now naming another session is a reason to stop."""
    reg = session_registry(binding.expected_pid, home=home)
    if reg is None:
        return "registry_missing"
    if str(reg.get("sessionId") or "") != binding.session_id:
        return "registry_session_mismatch"
    reg_socket = str(reg.get("messagingSocketPath") or "")
    if reg_socket and os.path.realpath(reg_socket) != os.path.realpath(binding.socket_path):
        return "registry_socket_mismatch"
    return None


def post_frame(socket_path: str, token: str, text: str, *, expected_pid: int,
               session_id: str = "", priority: str = "", timeout: float = 3.0,
               connect: Callable[[str, float], socket.socket] | None = None) -> dict:
    """One post, synchronous. Returns a transport report; the caller decides what it means.

    The report's `state` is the release rule: `not_sent` may be retried by a human; `posted`
    and `post_unknown` are owed forever and never replayed by code.
    """
    report = {"connected": False, "peer_pid": None, "auth_written": False,
              "frame_started": False, "frame_written": False, "drained": False,
              "state": STATE_NOT_SENT, "error": ""}
    sock: socket.socket | None = None
    try:
        if connect is not None:
            sock = connect(socket_path, timeout)
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(socket_path)
        report["connected"] = True
        pid = peer_pid_of(sock)
        report["peer_pid"] = pid
        if pid is None or pid != int(expected_pid):
            report["error"] = "relay_peer_pid_mismatch"
            return report                      # BEFORE any token byte
        sock.sendall(auth_line(token))
        report["auth_written"] = True
        report["frame_started"] = True         # sendall may partially write before failing
        sock.sendall(frame(text, session_id, priority))
        report["frame_written"] = True
        report["state"] = STATE_POSTED
        try:
            sock.shutdown(socket.SHUT_WR)
            while sock.recv(65536):
                pass
            report["drained"] = True
        except OSError:
            pass                               # drained is reported, never required
        return report
    except OSError as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        if report["frame_started"]:
            report["state"] = STATE_POST_UNKNOWN
        return report
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class SocketBackend:
    """The Backend protocol implementation for the Code tab: post(text, tag, priority) -> report.
    Phase 2 swaps this for a QueueBackend without touching audio/qwen/strategy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.binding: Binding | None = None
        self.bind_error: str = ""

    def bind(self) -> str | None:
        binding, error = resolve_binding()
        if binding is None:
            self.bind_error = error
            return error
        mismatch = check_identity(binding)
        if mismatch:
            self.bind_error = mismatch
            return mismatch
        self.binding = binding
        self.bind_error = ""
        return None

    def post(self, text: str, tag: str, priority: str = "") -> dict:
        """One serialized post. Identity is re-checked per post; a lost owner refuses the send."""
        with self._lock:
            binding = self.binding
            if binding is None:
                return {"state": STATE_NOT_SENT, "error": self.bind_error or "not_bound",
                        "frame_started": False, "frame_written": False}
            mismatch = check_identity(binding)
            if mismatch:
                return {"state": STATE_NOT_SENT, "error": mismatch,
                        "frame_started": False, "frame_written": False}
            return post_frame(binding.socket_path, binding.token, f"{text} {tag}",
                              expected_pid=binding.expected_pid,
                              session_id=binding.session_id, priority=priority)