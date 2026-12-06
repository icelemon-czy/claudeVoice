"""MCP server for the Claude Desktop CHAT tab — voice via a tool loop.

Reuses the same voice core (audio / qwen / strategy) as the Code-tab daemon, but with a
QUEUE backend instead of the messaging socket: a relay dispatch becomes a queue item that
`voice_listen` drains, and `voice_say` injects a result straight into the voice conversation
to be spoken. Claude (chat) drives the loop:

    voice_start → (user speaks) → voice_listen → Claude works → voice_say → voice_listen …

No socket, no hooks, no plugin. Run as a stdio MCP server (see mcpb/ for the desktop bundle).
With no device configured the call follows the Mac's current default (AirPods when they are
connected, the built-in mic and speakers otherwise). A closed MacBook lid hardware-disables
the built-in mic — connect AirPods / an external mic, or open the lid.
"""
from __future__ import annotations

import asyncio
import collections

from claudevoice import config, prompts, qwen, strategy
from claudevoice.audio import CUE_START_RID, CUE_STOP_RID, Capture, PlaybackSink, cue_pcm


class VoiceSession:
    """One voice call inside the MCP server's event loop. Queue backend, direct say."""

    def __init__(self, *, sink=None, capture=None, session_factory=None) -> None:
        self.requests: asyncio.Queue = asyncio.Queue()
        self.sink = sink if sink is not None else PlaybackSink(
            rate=config.output_rate(), device=config.output_device() or None)
        self.capture = capture if capture is not None else Capture(
            rate=config.input_rate(), on_audio=self._on_mic,
            device=config.input_device() or None)
        self._session_factory = session_factory or (lambda: qwen.QwenRealtimeSession(
            uri=config.realtime_uri(), api_key=config.cfg("DASHSCOPE_API_KEY")))
        self.strategy = strategy.Strategy()
        self._session: qwen.QwenRealtimeSession | None = None
        self._mic_queue: asyncio.Queue = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task] = []
        self._in_flight = False
        self._pending_create = False
        self._create_queue: collections.deque = collections.deque()
        self._heard = 0
        self._relays = 0
        self._stopped = False

    # ------------------------------------------------------------------ config / mic

    def _session_config(self) -> qwen.SessionConfig:
        return qwen.SessionConfig(
            instructions=prompts.PERSONA,
            voice=config.cfg("QWEN_VOICE", config.DEFAULT_VOICE),
            tools=prompts.RELAY_TOOLS,
            model=config.cfg("QWEN_REALTIME_MODEL", config.DEFAULT_MODEL),
            input_rate=config.input_rate(), output_rate=config.output_rate(),
            vad=config.vad_type(),
            legacy_audio_fields=config.cfg("QWEN_LEGACY_AUDIO_FIELDS") == "1",
            speech_rate=config.speech_rate())

    def _on_mic(self, pcm: bytes) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._mic_queue.put_nowait, pcm)

    async def _mic_loop(self) -> None:
        while True:
            pcm = await self._mic_queue.get()
            if self._session is not None:
                try:
                    await self._session.send_audio(pcm)
                except Exception:
                    pass

    # ------------------------------------------------------------------ create gate

    async def _request_create(self) -> None:
        if self._in_flight:
            self._create_queue.append(None)
            return
        await self._create()

    async def _create(self) -> None:
        self._in_flight = True
        self._pending_create = True
        try:
            await self._session.create_response()
        except Exception:
            self._in_flight = False
            self._pending_create = False

    async def _flush_create(self) -> None:
        self._in_flight = False
        self._pending_create = False
        if self._create_queue and not self._stopped:
            self._create_queue.popleft()
            await self._create()

    async def _inject(self, text: str, *, speak: bool) -> None:
        await self._session.add_item(
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": text}]})
        if speak:
            await self._request_create()

    # ------------------------------------------------------------------ events

    async def _handle(self, event) -> None:
        kind = event.kind
        if kind == "audio_delta":
            self.sink.play(event.raw["response_id"], event.raw["item_id"], event.raw["pcm"])
        elif kind == "input_transcript" and event.raw.get("ok"):
            self._heard += 1
        elif kind == "response_created":
            self._in_flight = True
            self._pending_create = False
        elif kind == "response_done":
            self.sink.note_response_done(event.raw.get("response_id"))
            await self._flush_create()
        elif kind == "error" and self._pending_create:
            await self._flush_create()
        for decision in self.strategy.handle(event):
            await self._execute(decision)

    async def _execute(self, decision) -> None:
        if isinstance(decision, strategy.Dispatch):
            self._relays += 1
            await self.requests.put({"text": decision.text, "tag": decision.tag,
                                     "interrupt": decision.interrupt})
            await self._session.call_output(
                decision.call_id,
                {"accepted": True, "note": "已转交，等结果；不要再调用 relay，结果会以[后台]消息回来。"})
            await self._request_create()
        elif isinstance(decision, strategy.Refuse):
            await self._session.call_output(decision.call_id,
                                            {"accepted": False, "error": decision.words})
            if decision.speak:
                await self._request_create()
        elif isinstance(decision, strategy.AskRepeat):
            await self._session.call_output(
                decision.call_id, {"accepted": False, "error": "没听清，请让对方再说一遍。"})
            await self._request_create()
        elif isinstance(decision, strategy.BargeIn):
            ids = [r for r in decision.response_ids if not self.sink.reached_end(r)]
            if ids:
                self.sink.cancel_many(ids)

    async def _event_loop(self) -> None:
        try:
            async for event in self._session.events():
                await self._handle(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    # ------------------------------------------------------------------ public

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._session = self._session_factory()
        await self._session.start(self._session_config())
        self.capture.start()
        self._tasks.append(asyncio.create_task(self._mic_loop()))
        self._tasks.append(asyncio.create_task(self._event_loop()))
        self.sink.play(CUE_START_RID, "cue", cue_pcm(config.output_rate(), rising=True))
        await self._inject("[语音] 已就绪", speak=True)

    async def listen(self, timeout: float) -> dict | None:
        try:
            return await asyncio.wait_for(self.requests.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def say(self, text: str) -> None:
        await self._inject(f"[后台] {text}", speak=True)

    def status(self) -> dict:
        return {"running": not self._stopped, "heard": self._heard,
                "relays": self._relays, "queued": self.requests.qsize()}

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.capture.close()
        try:
            await self._inject("[语音] 要关了:user", speak=True)
            await asyncio.sleep(1.5)
        except Exception:
            pass
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session is not None:
            await self._session.close()
        try:
            self.sink.play(CUE_STOP_RID, "cue", cue_pcm(config.output_rate(), rising=False))
            await asyncio.sleep(0.4)
        except Exception:
            pass
        self.sink.close()


_session: VoiceSession | None = None


def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("claudevoice")

    @mcp.tool()
    async def voice_start() -> str:
        """Start a voice call. The user speaks; chitchat is answered by voice directly,
        work requests come to you via voice_listen. Then loop: voice_listen → do the work
        → voice_say(result). Call voice_end when the user wants to hang up."""
        global _session
        if _session is not None and not _session._stopped:
            return "A voice call is already running. Use voice_listen to get requests."
        missing = config.missing_credentials()
        if missing:
            return f"Missing settings: {', '.join(missing)}. Configure ~/.config/claudevoice/.env"
        _session = VoiceSession()
        await _session.start()
        return ("Voice call started — the user can speak now. Loop: call voice_listen to get "
                "each work request, do it, then voice_say your result. voice_end to hang up.")

    @mcp.tool()
    async def voice_listen(timeout_seconds: int = 60) -> str:
        """Wait for the next voice work request from the user (long-poll). Returns the
        request text, or a note if none arrived within the timeout. After acting on a
        request, report the result with voice_say, then call voice_listen again."""
        if _session is None or _session._stopped:
            return "No active voice call. Call voice_start first."
        req = await _session.listen(max(1, min(timeout_seconds, 300)))
        if req is None:
            return "(no voice request within the timeout — call voice_listen again, or voice_end)"
        return req["text"]

    @mcp.tool()
    async def voice_say(text: str) -> str:
        """Speak a result/message to the user by voice (injected as a [后台] result).
        Use this to report what you did after acting on a voice_listen request."""
        if _session is None or _session._stopped:
            return "No active voice call."
        await _session.say(text)
        return "Spoken to the user."

    @mcp.tool()
    async def voice_status() -> str:
        """One-line status of the voice call."""
        if _session is None:
            return "no call"
        s = _session.status()
        return (f"running={s['running']} heard={s['heard']} relays={s['relays']} "
                f"queued={s['queued']}")

    @mcp.tool()
    async def voice_end() -> str:
        """Hang up the voice call."""
        global _session
        if _session is not None:
            await _session.stop()
            _session = None
        return "Voice call ended."

    return mcp


def main() -> None:
    config.load_env_file()
    build_server().run()


if __name__ == "__main__":
    main()