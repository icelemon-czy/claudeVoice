"""Test fakes. Adapted from bettercallgpt (MIT License, StoryArcade) — voice/tests/wire_fakes.py.

FakeSocket scripts the inbound wire and records every sent frame. FakeStream reproduces the
PortAudio semantics that caught the reference's dead-writer bug: write raises when inactive,
abort sets inactive (so a cancel that forgets start() kills the next write). LiveFakeSocket
stays open until fed None, so lifecycle tests can drive events step by step.
"""
from __future__ import annotations

import asyncio
import json
import threading


class FakeSocket:
    """A websockets-client-shaped fake: async-iterable inbound, send records, close flags."""

    def __init__(self, inbound: list | None = None) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self._inbound = [json.dumps(m, ensure_ascii=False) if isinstance(m, dict) else m
                         for m in (inbound or [])]

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for message in self._inbound:
            yield message

    def kinds(self) -> list[str]:
        return [frame.get("type", "") for frame in self.sent]


class FakeStream:
    """Output-stream fake. write raises when inactive; abort sets inactive; start reactivates.
    fail_restart: start() raises once an abort happened (forces the reopen path)."""

    def __init__(self, *, fail_restart: bool = False) -> None:
        self.active = False
        self.written: list[bytes] = []
        self.aborts = 0
        self.starts = 0
        self.closed = False
        self._fail_restart = fail_restart

    def write(self, pcm: bytes) -> None:
        if not self.active:
            raise RuntimeError("stream inactive")
        self.written.append(bytes(pcm))

    def abort(self) -> None:
        self.aborts += 1
        self.active = False

    def start(self) -> None:
        if self._fail_restart and self.aborts > 0:
            raise RuntimeError("restart failed")
        self.starts += 1
        self.active = True

    def stop(self) -> None:
        self.active = False

    def close(self) -> None:
        self.closed = True
        self.active = False


class GatedStream(FakeStream):
    """The FIRST write blocks on a gate — lets tests pile frames into the queue while a
    write is in flight, then release and observe cancel/abort ordering."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Event()
        self.entered_first_write = threading.Event()
        self._first = True

    def write(self, pcm: bytes) -> None:
        if self._first:
            self._first = False
            self.entered_first_write.set()
            self.gate.wait(3.0)
        super().write(pcm)


class FakeInputStream:
    """Input-stream fake: records start/stop/close; the test invokes the stored callback."""

    def __init__(self, callback) -> None:
        self.callback = callback
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


class LiveFakeSocket(FakeSocket):
    """Stays open until fed None (or closed). Tests feed server events step by step.
    auto_respond: a sent response.create is answered with response.created + response.done
    (distinct rids), modelling the server so the create-gate advances like it does live."""

    def __init__(self, auto_respond: bool = True) -> None:
        super().__init__([])
        self._inbound: asyncio.Queue = asyncio.Queue()
        self._auto_respond = auto_respond
        self._auto_n = 0

    async def send(self, data: str) -> None:
        frame = json.loads(data)
        self.sent.append(frame)
        if self._auto_respond and frame.get("type") == "response.create":
            self._auto_n += 1
            rid = f"auto-{self._auto_n}"
            self.feed({"type": "response.created", "response": {"id": rid}})
            self.feed({"type": "response.done", "response": {"id": rid, "status": "completed"}})

    def feed(self, message) -> None:
        self._inbound.put_nowait(
            json.dumps(message, ensure_ascii=False) if isinstance(message, dict) else message)

    def end(self) -> None:
        self._inbound.put_nowait(None)

    async def close(self) -> None:
        self.closed = True
        self._inbound.put_nowait(None)

    async def _iterate(self):
        while True:
            message = await self._inbound.get()
            if message is None:
                return
            yield message


class FakePoster:
    """Backend fake: records posts; reports are scriptable (posted / not_sent / post_unknown)."""

    def __init__(self, reports: list | None = None) -> None:
        self.posts: list[tuple] = []
        self._reports = list(reports or [])
        self.bind_error: str | None = None

    def bind(self):
        return self.bind_error

    def post(self, text: str, tag: str, priority: str = "") -> dict:
        self.posts.append((text, tag, priority))
        if self._reports:
            return self._reports.pop(0)
        return {"state": "posted", "frame_written": True, "frame_started": True,
                "auth_written": True, "drained": True, "error": ""}