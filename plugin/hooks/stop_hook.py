#!/usr/bin/env python3
"""Stop hook: append Claude's last reply to the running call's inbox.

Runs under SYSTEM python3 (3.9-compatible, stdlib only, no package import). Always exits 0
and never writes stdout — a Stop hook's stdout JSON could force the turn to continue.

Liveness gate: append only when this session's status.json shows a live call (phase
connecting/running, heartbeat fresher than 30s). A killed daemon's stale status must not
grow an inbox nobody reads.

Attribution evidence: a bounded backward scan (last 256 KB) of the transcript collects
voice tags from the last 3 human user entries, so the daemon can tell which request this
turn answers. This is a one-shot read, not transcript tailing; the triggering user message
is written at turn start, so it is present even when the assistant message lags.
"""
import json
import os
import re
import sys
import time

TAG_RE = re.compile(u"⟨v#[0-9a-f]{16}⟩")
SCAN_BYTES = 256 * 1024
MAX_TEXT = 12000
MAX_USER_ENTRIES = 3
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


def scan_tags(transcript_path):
    """(tags, scan_ok) from the last 3 human user entries in the final 256 KB."""
    if not transcript_path:
        return [], False
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as handle:
            if size > SCAN_BYTES:
                handle.seek(size - SCAN_BYTES)
            data = handle.read()
    except Exception:
        return [], False
    lines = data.decode("utf-8", errors="ignore").split("\n")
    if size > SCAN_BYTES and lines:
        lines = lines[1:]            # the first line may be a partial record
    tags = []
    found = 0
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if not isinstance(record, dict) or record.get("type") != "user":
            continue
        if record.get("isMeta") or record.get("isSidechain"):
            continue
        message = record.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            body = content
        elif isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue             # tool plumbing, never a human turn
            texts = [b.get("text") or "" for b in content
                     if isinstance(b, dict) and b.get("type") == "text"]
            if not texts:
                continue
            body = "\n".join(texts)
        else:
            continue
        found += 1
        tags.extend(TAG_RE.findall(body))
        if found >= MAX_USER_ENTRIES:
            break
    return tags, found > 0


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
    text = payload.get("last_assistant_message") or ""
    if not isinstance(text, str) or not text.strip():
        return
    tags, scan_ok = scan_tags(payload.get("transcript_path") or "")
    entry = {"at": time.time(), "text": text[:MAX_TEXT], "tags": tags, "scan_ok": scan_ok}
    path = os.path.join(state_root(), session_id, "inbox.jsonl")
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)