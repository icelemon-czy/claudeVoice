"""The call's state directory: atomic status, control commands, and the result inbox.

Layout: `<state_root>/<session_id>/` (0700) holding
- `status.json`  — the daemon's heartbeat record. Counts only: NO text previews, NO socket
  path, NO token. Atomic mkstemp+replace so a reader never sees a half-written file.
- `control.json` — `{"command":"stop","at":...}` written atomically by the CLI / SessionEnd
  hook; the daemon polls and de-duplicates by `at`. Content present AT STARTUP is history,
  unless it was written after this call was asked for (`control_cutoff`).
- `inbox.jsonl`  — one JSON line per finished Claude turn, appended by the Stop hook; the
  daemon reads by byte offset, buffering a partial trailing line.
- `instance.lock`— flock, one daemon per session (locking lives in daemon.py).

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/app/daemon.py (Status/ControlWatcher).
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from pathlib import Path


def private_dir(path: str | Path) -> Path:
    """Create a directory (and parents) and make the leaf 0700."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def atomic_write(path: str | Path, data: str | bytes) -> None:
    """mkstemp in the same directory + os.replace: readers see old or new, never partial."""
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        os.write(fd, data)
        os.close(fd)
        os.replace(tmp, path)          # mkstemp files are 0600 already
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Status:
    """The heartbeat record. `publish` updates fields and rewrites atomically; every publish
    refreshes `at` so a reader can tell a live call from a dead writer's leftover."""

    def __init__(self, directory: str | Path, *, session_id: str, cwd: str = "",
                 model: str = "", voice: str = "") -> None:
        self.directory = Path(directory)
        now = time.time()
        self.data: dict = {
            "instance": uuid.uuid4().hex[:12],
            "pid": os.getpid(),
            "phase": "starting",
            "started_at": now,
            "at": now,
            "session": {"id": session_id, "cwd": cwd},
            "relay": "",
            "relay_count": 0,
            "pending": 0,
            "heard_count": 0,
            "reconnecting": False,
            "ended": None,
            "model": model,
            "voice": voice,
        }

    @property
    def instance(self) -> str:
        return self.data["instance"]

    def publish(self, **changes) -> None:
        self.data.update(changes)
        self.data["at"] = time.time()
        atomic_write(self.directory / "status.json",
                     json.dumps(self.data, ensure_ascii=False))

    def heartbeat(self) -> None:
        self.publish()

    def end(self, reason: str) -> None:
        self.publish(phase="ended", ended={"reason": reason, "ended_at": time.time()})


class ControlReader:
    """Polls control.json; a command is new when its `at` differs from the last seen one.
    Content present at construction is adopted as history — a stale stop must not tear down
    a fresh daemon (the reference's measured bug).

    `since` names the moment this call was asked for. A record written at or after it was
    aimed at THIS call — the operator hung up while it was still coming up — so the first
    poll delivers it instead of swallowing it."""

    def __init__(self, path: str | Path, *, since: float | None = None) -> None:
        self.path = Path(path)
        self._seen_at = self._read_at()
        if since is not None and self._seen_at is not None and self._seen_at >= since:
            self._seen_at = None

    def _read(self) -> dict | None:
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def _read_at(self):
        record = self._read()
        return (record or {}).get("at")

    def poll(self) -> dict | None:
        record = self._read()
        if record is None:
            return None
        at = record.get("at")
        if at is None or at == self._seen_at:
            return None
        self._seen_at = at
        return record


def control_cutoff(directory: str | Path, started_at: float | None) -> float:
    """When this call's own control records begin: pass it to `ControlReader(since=...)`.

    A stop older than the cutoff was left by an earlier call (history); one written at or
    after it was meant for this call. `started_at` is when the call was asked for — the
    spawner stamps it, because a stop can arrive while the package is still resolving and
    the daemon does not exist yet. The cutoff never goes before the previous call's last
    heartbeat or end: those records belong to that call."""
    floor = time.time() if started_at is None else started_at
    try:
        previous = json.loads((Path(directory) / "status.json").read_text(encoding="utf-8"))
        ended = previous.get("ended") or {}
        last = max(float(previous.get("at") or 0.0), float(ended.get("ended_at") or 0.0))
    except (OSError, ValueError, TypeError, AttributeError):
        last = 0.0
    return max(floor, last)


class InboxReader:
    """Byte-offset reader for inbox.jsonl. Only complete newline-terminated lines are
    returned; a partial trailing line is buffered until the hook's write finishes.
    A shrink (truncate/replace) resets the cursor."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._offset = 0
        self._partial = b""

    def poll(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self._offset:
            self._offset = 0
            self._partial = b""
        if size == self._offset:
            return []
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except OSError:
            return []
        self._offset += len(data)
        lines = (self._partial + data).split(b"\n")
        self._partial = lines.pop()
        entries = []
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                entries.append(record)
        return entries