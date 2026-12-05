"""Test fakes. Adapted from bettercallgpt (MIT License, StoryArcade) — voice/tests/wire_fakes.py.

FakeSocket scripts the inbound wire and records every sent frame. Later steps add FakeStream
(write raises when inactive; abort sets inactive — the exact semantics that caught the
reference's dead-writer bug), FakeSink and a recording session.
"""
from __future__ import annotations

import json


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