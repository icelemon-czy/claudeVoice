"""QwenRealtimeSession — the Aliyun Qwen-Omni-Realtime wire adapter.

The only provider-specific module. The protocol is OpenAI-Realtime-shaped with Aliyun's
differences, all confirmed against the official client-events / server-events docs:

- tools are NESTED (`{"type":"function","function":{...}}`), not flat;
- `tool_choice` / `parallel_tool_calls` are NOT supported — never sent;
- `conversation.item.truncate` does NOT exist — barge-in is server VAD's auto-interrupt
  plus the local playback flush; the only cancel verb is `response.cancel`;
- audio formats live in `audio.input/output.format` (legacy flat fields behind a flag);
- input transcription model is fixed to `qwen3-asr-flash-realtime`;
- function-call arguments are parsed from `response.function_call_arguments.done`
  (the documented parse point — not concatenated deltas, not output_item.done);
- after a `function_call_output` item the client MUST send `response.create` for the
  spoken continuation.

`map_event` and `session_body` are PURE functions: tests drive them with recorded shapes;
the session class only connects, sends and iterates. No meaning is decided here.
"""
from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

ASR_MODEL = "qwen3-asr-flash-realtime"


@dataclass(frozen=True)
class Event:
    kind: str
    raw: dict = field(default_factory=dict)


@dataclass
class SessionConfig:
    instructions: str
    voice: str
    tools: list[dict]
    model: str = ""
    input_rate: int = 16000
    output_rate: int = 24000
    vad: str = "semantic_vad"
    vad_threshold: float = 0.5
    vad_silence_ms: int = 800
    legacy_audio_fields: bool = False
    speech_rate: float = 1.0


def family_of(model: str) -> str:
    """Two model families share the realtime wire but differ in session fields:
    - omni (qwen3.x-omni-*-realtime): nested audio.*.format, transcription model required,
      semantic_vad / semantic_vad_ec;
    - audio (qwen-audio-*-realtime, incl. the Token Plan endpoint): flat
      input_audio_format/output_audio_format = "pcm" (16k in / 24k out fixed),
      transcription on by default (no model field), server_vad / smart_turn / smart_turn_v2.
    """
    return "audio" if model.startswith("qwen-audio") else "omni"


def parse_arguments(blob: Any) -> dict | None:
    """The model's tool arguments as a dict, or None. Malformed/absent is NEVER coerced to {} —
    a call we cannot read is a call we must refuse, not a dispatch with empty words."""
    if not isinstance(blob, str) or not blob.strip():
        return None
    try:
        value = json.loads(blob)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def session_body(config: SessionConfig) -> dict:
    """The session.update payload. Never carries tool_choice/parallel_tool_calls/enable_search."""
    body: dict = {
        "modalities": ["text", "audio"],
        "instructions": config.instructions,
        "voice": config.voice,
        "turn_detection": {
            "type": config.vad,
            "threshold": config.vad_threshold,
            "silence_duration_ms": config.vad_silence_ms,
        },
        "tools": config.tools,
    }
    if family_of(config.model) == "audio":
        # qwen-audio realtime: flat "pcm" fields (16k in / 24k out are the fixed defaults);
        # input transcription is on by default — this family has no transcription model field.
        body["input_audio_format"] = "pcm"
        body["output_audio_format"] = "pcm"
        body["speech_rate"] = config.speech_rate   # 0.5–2.0, audio family only
    else:
        body["input_audio_transcription"] = {"model": ASR_MODEL}
        if config.legacy_audio_fields:
            body["input_audio_format"] = "pcm16"
            body["output_audio_format"] = "pcm16"
        else:
            body["audio"] = {
                "input": {"format": {"type": "pcm", "sample_rate": config.input_rate}},
                "output": {"format": {"type": "pcm", "sample_rate": config.output_rate}},
            }
    return body


def map_event(raw: dict) -> list[Event]:
    """Pure: one raw server message → zero or more normalized events."""
    kind = raw.get("type") or ""
    if kind in ("session.created", "session.updated"):
        return [Event("session_ready", raw)]
    if kind == "input_audio_buffer.speech_started":
        return [Event("speech_started", raw)]
    if kind == "input_audio_buffer.speech_stopped":
        return [Event("speech_stopped", raw)]
    if kind == "input_audio_buffer.committed":
        return [Event("committed", raw)]
    if kind == "conversation.item.input_audio_transcription.completed":
        text = raw.get("transcript") or ""
        return [Event("input_transcript", {"item_id": raw.get("item_id"),
                                           "text": text, "ok": bool(text.strip())})]
    if kind == "conversation.item.input_audio_transcription.failed":
        return [Event("input_transcript", {"item_id": raw.get("item_id"),
                                           "text": "", "ok": False})]
    if kind == "conversation.item.input_audio_transcription.delta":
        return [Event("input_transcript_delta", raw)]
    if kind == "response.created":
        response = raw.get("response") or {}
        return [Event("response_created", {"response_id": response.get("id")})]
    if kind == "response.audio.delta":
        try:
            pcm = base64.b64decode(raw.get("delta") or "")
        except (ValueError, TypeError):
            return []
        return [Event("audio_delta", {"response_id": raw.get("response_id"),
                                      "item_id": raw.get("item_id"), "pcm": pcm})]
    if kind == "response.audio_transcript.delta":
        return [Event("audio_transcript_delta", raw)]
    if kind == "response.function_call_arguments.done":
        return [Event("call", {"call_id": raw.get("call_id"),
                               "name": raw.get("name"),
                               "arguments": parse_arguments(raw.get("arguments")),
                               "response_id": raw.get("response_id"),
                               "item_id": raw.get("item_id")})]
    if kind == "response.done":
        response = raw.get("response") or {}
        return [Event("response_done", {"response_id": response.get("id"),
                                        "status": response.get("status"), "raw": raw})]
    if kind == "error":
        return [Event("error", raw)]
    return [Event("other", raw)]


class QwenRealtimeSession:
    """One WebSocket leg. `connect` is injectable for tests; in production it is
    websockets.connect with the Bearer header. Sends are serialized by a lock."""

    def __init__(self, *, uri: str, api_key: str,
                 connect: Callable[..., Awaitable[Any]] | None = None,
                 open_bound_s: float = 30.0, close_bound_s: float = 5.0) -> None:
        self._uri = uri
        self._api_key = api_key
        self._connect = connect
        self._open_bound_s = open_bound_s
        self._close_bound_s = close_bound_s
        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._closed = False

    @property
    def uri(self) -> str:
        return self._uri

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self._api_key}"}

    async def start(self, config: SessionConfig) -> None:
        if self._connect is not None:
            self._ws = await asyncio.wait_for(
                self._connect(self._uri, self.headers()), self._open_bound_s)
        else:
            import websockets
            self._ws = await asyncio.wait_for(
                websockets.connect(self._uri, additional_headers=self.headers(),
                                   max_size=2**23),
                self._open_bound_s)
        await self._send({"type": "session.update", "session": session_body(config)})

    async def _send(self, obj: dict) -> None:
        if self._ws is None or self._closed:
            raise ConnectionError("session not open")
        async with self._send_lock:
            await self._ws.send(json.dumps(obj, ensure_ascii=False))

    async def send_audio(self, pcm: bytes) -> None:
        await self._send({"type": "input_audio_buffer.append",
                          "audio": base64.b64encode(pcm).decode("ascii")})

    async def add_item(self, item: dict) -> None:
        await self._send({"type": "conversation.item.create", "item": item})

    async def call_output(self, call_id: str, output: str | dict) -> None:
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        await self.add_item({"type": "function_call_output", "call_id": call_id, "output": text})

    async def create_response(self, *, instructions: str | None = None) -> None:
        response: dict = {}
        if instructions:
            response["instructions"] = instructions
        await self._send({"type": "response.create", "response": response})

    async def cancel_response(self) -> None:
        """Only for explicit stops. The server returns an error event when nothing is
        in flight — the caller tolerates it. VAD barge-in needs NO cancel (server auto)."""
        await self._send({"type": "response.cancel"})

    async def close(self) -> None:
        self._closed = True
        if self._ws is not None:
            try:
                await asyncio.wait_for(self._ws.close(), self._close_bound_s)
            except (Exception, asyncio.CancelledError):
                pass

    async def events(self) -> AsyncIterator[Event]:
        """Normalized server events until the socket ends. A decode failure skips one
        message; it never kills the leg."""
        if self._ws is None:
            return
        async for message in self._ws:
            if isinstance(message, bytes):
                continue                      # the wire is JSON text; audio is base64 inside
            try:
                raw = json.loads(message)
            except ValueError:
                continue
            if isinstance(raw, dict):
                for event in map_event(raw):
                    yield event