"""VoiceDaemon — assembly and lifecycle. The only module that chooses concrete parts.

Wires: qwen leg ↔ strategy ↔ socket backend ↔ inbox; mic/speaker; status heartbeat;
control watching; idle timeout; reconnect/rollover; the response.create gate.

Lifecycle: start → locks → bind → audio → first leg → greeting → running; a leg that ends
unexpectedly (or the rollover timer at a quiet moment) reconnects ≤3 times with a recap;
stop/idle/barren → farewell → cue → locks released → ended.

The create-gate: `response.create` is sent only while no response is in flight; further
creates queue and flush one per `response.done`. Qwen's create-during-active behavior is
unverified, so we assume the worst and never race the server VAD's auto-create.

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/app/daemon.py (lifecycle patterns).
"""
from __future__ import annotations

import asyncio
import collections
import json
import signal
import sys
import time

from claudevoice import config, prompts, qwen, strategy
from claudevoice.audio import CUE_START_RID, CUE_STOP_RID, PlaybackSink, cue_pcm
from claudevoice.state import (ControlReader, InboxReader, Status, atomic_write, control_cutoff,
                               private_dir)

RECONNECT_BACKOFF_S = (1.0, 2.0, 4.0)
BARREN_LEG_S = 30.0
BARREN_LIMIT = 3
FAREWELL_BOUND_S = 8.0
LEG_OPEN_BOUND_S = 20.0
MIC_BACKLOG_BLOCKS = 1500          # ~30 s at 20 ms blocks
RECAP_TURNS = 20


class VoiceDaemon:
    def __init__(self, *, session_id: str, state_dir, backend, session_factory,
                 sink: PlaybackSink, capture=None, cwd: str = "",
                 idle_minutes: float = 10.0, rollover_minutes: float = 110.0,
                 heartbeat_s: float = 10.0, poll_s: float = 0.5,
                 reconnect_backoff=RECONNECT_BACKOFF_S, farewell_bound_s=FAREWELL_BOUND_S,
                 leg_open_bound_s=LEG_OPEN_BOUND_S, started_at: float | None = None) -> None:
        self.session_id = session_id
        self.state_dir = private_dir(state_dir)
        self.backend = backend
        self._session_factory = session_factory
        self.sink = sink
        self.capture = capture
        self.cwd = cwd
        self._idle_minutes = idle_minutes
        self._rollover_minutes = rollover_minutes
        self._heartbeat_s = heartbeat_s
        self._poll_s = poll_s
        self._backoff = tuple(reconnect_backoff)
        self._farewell_bound_s = farewell_bound_s
        self._leg_open_bound_s = leg_open_bound_s

        self.status = Status(self.state_dir, session_id=session_id, cwd=cwd,
                             model=config.cfg("QWEN_REALTIME_MODEL", config.DEFAULT_MODEL),
                             voice=config.cfg("QWEN_VOICE", config.DEFAULT_VOICE))
        self.strategy = strategy.Strategy()
        self._session: qwen.QwenRealtimeSession | None = None
        self._events = None
        self._session_open = False

        # request attribution
        self._pending: dict[str, dict] = {}          # tag → {text, item_id, at}
        self._relay_count = 0
        self._heard_count = 0
        self._conv_log: collections.deque = collections.deque(maxlen=RECAP_TURNS)
        self._spoken: dict[str, str] = {}

        # lifecycle signals
        self._stop_reason: str | None = None
        self._stop_event = asyncio.Event()
        self._rollover_event = asyncio.Event()
        self._stirred = asyncio.Event()
        self._reconnect_lock = asyncio.Lock()
        self._in_flight = False
        self._pending_create = False
        self._create_queue: collections.deque = collections.deque()
        self._mic_queue: asyncio.Queue = asyncio.Queue()
        self._backlog: collections.deque = collections.deque(maxlen=MIC_BACKLOG_BLOCKS)
        self._tasks: list[asyncio.Task] = []
        self._leg_started = 0.0
        self._leg_activity = False
        self._barren_count = 0
        self._first_leg = True
        self._shutting_down = False
        self._loop: asyncio.AbstractEventLoop | None = None

        # A stop written after this call was asked for is ours even if it is already on
        # disk: the operator can hang up while the call is still coming up.
        self._control = ControlReader(self.state_dir / "control.json",
                                      since=control_cutoff(self.state_dir, started_at))
        self._inbox = InboxReader(self.state_dir / "inbox.jsonl")
        (self.state_dir / "inbox.jsonl").write_bytes(b"")   # the daemon owns this file

    # ------------------------------------------------------------------ config

    def _session_config(self) -> qwen.SessionConfig:
        return qwen.SessionConfig(
            instructions=prompts.PERSONA,
            voice=config.cfg("QWEN_VOICE", config.DEFAULT_VOICE),
            tools=prompts.RELAY_TOOLS,
            model=config.cfg("QWEN_REALTIME_MODEL", config.DEFAULT_MODEL),
            input_rate=config.input_rate(),
            output_rate=config.output_rate(),
            vad=config.vad_type(),
            legacy_audio_fields=config.cfg("QWEN_LEGACY_AUDIO_FIELDS") == "1",
            speech_rate=config.speech_rate())

    def _log(self, message: str) -> None:
        print(config.redact_text(message), flush=True)

    # ------------------------------------------------------------------ legs

    async def _open_leg(self, *, recap: bool) -> bool:
        """Open one provider leg and wait for session.updated. Returns False on failure."""
        try:
            session = self._session_factory()
            await session.start(self._session_config())
            events = session.events()
            deadline = time.monotonic() + self._leg_open_bound_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("session.updated not received")
                event = await asyncio.wait_for(events.__anext__(), remaining)
                if event.kind == "session_ready" and event.raw.get("type") == "session.updated":
                    break
                if event.kind == "error":
                    raise RuntimeError(f"session.update rejected: {json.dumps(event.raw, ensure_ascii=False)[:300]}")
            self._session = session
            self._events = events
            self.strategy.reset()
            self._in_flight = False
            self._pending_create = False
            self._create_queue.clear()
            self._spoken.clear()
            self._session_open = True
            self._leg_started = time.monotonic()
            self._leg_activity = False
            if recap:
                await self._inject_recap()
            return True
        except Exception as exc:
            self._log(f"leg open failed: {type(exc).__name__}: {exc}")
            return False

    async def _inject_recap(self) -> None:
        lines = [f"{role}: {text[:200]}" for role, text in self._conv_log]
        pending_texts = "; ".join(p["text"][:100] for p in self._pending.values()) or "无"
        text = ("[语音] 连接刚刷新，后台会话没变。刚才的对话:\n" + "\n".join(lines)
                + "\n还在跑的请求: " + pending_texts
                + "。结果会以[后台]回来，别复述，接着聊。")
        await self._session.add_item({"type": "message", "role": "user",
                                      "content": [{"type": "input_text", "text": text}]})

    async def _reconnect(self) -> bool:
        async with self._reconnect_lock:
            self._session_open = False
            self.status.publish(reconnecting=True)
            if self._session is not None:
                await self._session.close()
            for delay in self._backoff:
                if self._stop_reason:
                    return False
                try:
                    await asyncio.wait_for(self._stop_event.wait(), delay)
                    return False                     # stop requested during backoff
                except asyncio.TimeoutError:
                    pass
                if await self._open_leg(recap=True):
                    self.status.publish(reconnecting=False, phase="running")
                    self._mic_queue.put_nowait(None)   # flush held mic blocks in order
                    return True
            return False

    # ------------------------------------------------------------------ create gate

    async def _request_create(self, instructions: str | None = None) -> None:
        if self._in_flight:
            self._create_queue.append(instructions)
            return
        await self._create(instructions)

    async def _create(self, instructions: str | None = None) -> None:
        self._in_flight = True
        self._pending_create = True
        try:
            await self._session.create_response(instructions=instructions)
        except Exception:
            self._in_flight = False
            self._pending_create = False

    async def _flush_create(self) -> None:
        self._in_flight = False
        self._pending_create = False
        if self._create_queue and self._session_open and not self._stop_reason:
            await self._create(self._create_queue.popleft())

    # ------------------------------------------------------------------ decisions

    async def _execute(self, decision) -> None:
        if isinstance(decision, strategy.Dispatch):
            await self._execute_dispatch(decision)
        elif isinstance(decision, strategy.Refuse):
            await self._session.call_output(decision.call_id,
                                            {"accepted": False, "error": decision.words})
            if decision.speak:
                await self._request_create()
        elif isinstance(decision, strategy.AskRepeat):
            await self._session.call_output(
                decision.call_id, {"accepted": False,
                                   "error": "这句话没听清（转写失败）。请让对方再说一遍。"})
            await self._request_create()
        elif isinstance(decision, strategy.BargeIn):
            ids = [rid for rid in decision.response_ids if not self.sink.reached_end(rid)]
            if ids:
                self.sink.cancel_many(ids)

    async def _execute_dispatch(self, d: strategy.Dispatch) -> None:
        report = await asyncio.to_thread(
            self.backend.post, d.text, d.tag, "now" if d.interrupt else "")
        state = report.get("state", "not_sent")
        if state == "posted":
            if d.interrupt:
                self._pending.clear()                # the correction supersedes older requests
            self._pending[d.tag] = {"text": d.text, "item_id": d.item_id, "at": time.time()}
            self._relay_count += 1
            ack = {"accepted": True,
                   "note": "已转交后台，正在等结果；不要再调用 relay，结果会以[后台]消息回来。"}
        elif state == "post_unknown":
            if d.interrupt:
                self._pending.clear()
            self._pending[d.tag] = {"text": d.text, "item_id": d.item_id, "at": time.time()}
            ack = {"accepted": True, "uncertain": True,
                   "note": "发送已开始但不确定是否送达。不要重发；告诉对方可能没送到。"}
        else:
            ack = {"accepted": False,
                   "error": f"没送出去（{report.get('error', 'unknown')}）。告诉对方这次没送到，别重复调用。"}
        self._conv_log.append(("user", d.transcript or d.text))
        await self._session.call_output(d.call_id, ack)
        await self._request_create()
        self.status.publish(pending=len(self._pending), relay_count=self._relay_count)
        self._stirred.set()

    # ------------------------------------------------------------------ inbox

    def _attribute(self, entry: dict) -> tuple[bool, list]:
        tags = entry.get("tags") or []
        matched = [t for t in tags if t in self._pending]
        if matched:
            return True, matched
        if entry.get("scan_ok"):
            return False, []                         # a typed turn: context only
        if len(self._pending) == 1:                  # scan failed: FIFO fallback
            return True, [next(iter(self._pending))]
        return False, []

    async def _on_inbox_entry(self, entry: dict) -> None:
        text = str(entry.get("text") or "")
        if not text.strip():
            return
        speak, matched = self._attribute(entry)
        if speak:
            for tag in matched:
                self._pending.pop(tag, None)
            label = f"请求 {matched[0]} 的结果: "
        else:
            label = ""
        self._conv_log.append(("backend", text))
        await self._session.add_item(
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": f"[后台] {label}{text}"}]})
        if speak:
            await self._request_create()
        self.status.publish(pending=len(self._pending))
        self._stirred.set()

    # ------------------------------------------------------------------ event handling

    async def _handle_event(self, event) -> None:
        kind = event.kind
        if kind == "audio_delta":
            self.sink.play(event.raw["response_id"], event.raw["item_id"], event.raw["pcm"])
            self._leg_activity = True
            self._stirred.set()
        elif kind == "audio_transcript_delta":
            rid = event.raw.get("response_id") or ""
            self._spoken[rid] = self._spoken.get(rid, "") + (event.raw.get("delta") or "")
        elif kind == "speech_started":
            self._leg_activity = True
            self._stirred.set()
        elif kind == "input_transcript":
            if event.raw.get("ok"):
                self._heard_count += 1
                self._conv_log.append(("user", event.raw.get("text") or ""))
                self.status.publish(heard_count=self._heard_count)
            self._leg_activity = True
            self._stirred.set()
        elif kind == "response_created":
            self._in_flight = True
            self._pending_create = False
        elif kind == "response_done":
            rid = event.raw.get("response_id")
            self.sink.note_response_done(rid)
            spoken = self._spoken.pop(rid, "")
            if spoken.strip():
                self._conv_log.append(("assistant", spoken))
            await self._flush_create()
        elif kind == "error":
            message = json.dumps(event.raw, ensure_ascii=False)
            self._log(f"provider error: {message[:300]}")
            if self._pending_create:                 # our create was refused; unstick the gate
                await self._flush_create()
        for decision in self.strategy.handle(event):
            await self._execute(decision)

    async def _consume_leg(self) -> None:
        try:
            async for event in self._events:
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log(f"leg ended: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ background tasks

    async def _flush_backlog(self) -> None:
        while self._backlog:
            await self._session.send_audio(self._backlog[0])
            self._backlog.popleft()              # popped only after a successful send

    async def _mic_loop(self) -> None:
        while True:
            pcm = await self._mic_queue.get()
            if pcm is None:                      # flush sentinel (posted after a reconnect)
                if self._session_open and self._session is not None:
                    try:
                        await self._flush_backlog()
                    except Exception:
                        self._session_open = False
                continue
            if not self._session_open or self._session is None:
                self._backlog.append(pcm)
                continue
            try:
                await self._flush_backlog()
                await self._session.send_audio(pcm)
            except Exception:
                self._backlog.append(pcm)
                self._session_open = False

    def _on_mic_pcm(self, pcm: bytes) -> None:
        # Called from the PortAudio thread: use the loop captured in run(), not
        # get_running_loop() (thread-local — there is no running loop in that thread).
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._mic_queue.put_nowait, pcm)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._poll_s)
            record = self._control.poll()
            if record and record.get("command") == "stop":
                self.request_stop(str(record.get("reason") or "control"))
            if self._session_open:
                for entry in self._inbox.poll():
                    await self._on_inbox_entry(entry)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_s)
            self.status.heartbeat()

    async def _idle_loop(self) -> None:
        if self._idle_minutes <= 0:
            return
        window = self._idle_minutes * 60
        grace_used = False
        while True:
            self._stirred.clear()
            try:
                await asyncio.wait_for(self._stirred.wait(), window)
                grace_used = False
                continue
            except asyncio.TimeoutError:
                pass
            busy = self._in_flight or bool(self._pending) or not self.sink.quiet()
            if busy and not grace_used:
                grace_used = True                    # one grace window, then end anyway
                continue
            self.request_stop("idle")
            return

    async def _rollover_loop(self) -> None:
        if self._rollover_minutes <= 0:
            return
        await asyncio.sleep(self._rollover_minutes * 60)
        while not self._stop_reason:
            quiet = (not self._in_flight and not self._create_queue
                     and self.sink.quiet() and self._session_open)
            if quiet:
                self._rollover_event.set()
                return
            await asyncio.sleep(1.0)

    # ------------------------------------------------------------------ run / shutdown

    def request_stop(self, reason: str) -> None:
        if self._stop_reason is None:
            self._stop_reason = reason
            self._stop_event.set()

    async def run(self) -> str:
        """Run the call to its end. Returns the end reason."""
        self._loop = asyncio.get_running_loop()
        # SIGTERM/SIGINT end the call the same way a control stop does: farewell, cue,
        # status written. Without this a kill left the record saying "running" for ever.
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self._loop.add_signal_handler(sig, self.request_stop, "signal")
            except (NotImplementedError, RuntimeError):
                pass                        # not the main thread / unsupported platform
        self.status.publish(phase="connecting")
        pending = self._control.poll()      # hung up while coming up? then open nothing
        if pending and pending.get("command") == "stop":
            self.request_stop(str(pending.get("reason") or "control"))
        if self.capture is not None and not self._stop_reason:
            try:
                self.capture.start()
            except Exception as exc:
                # No mic (lid closed, permission refused): say so and end, instead of a
                # traceback out of run() after the paid leg would have been opened.
                print(f"cannot open the microphone: {exc} (run: claudevoice doctor)",
                      file=sys.stderr, flush=True)
                self.request_stop("mic_unavailable")
        for name, coro in (("mic", self._mic_loop()), ("poll", self._poll_loop()),
                           ("heartbeat", self._heartbeat_loop()), ("idle", self._idle_loop()),
                           ("rollover", self._rollover_loop())):
            self._tasks.append(asyncio.create_task(coro, name=name))
        try:
            if self._stop_reason:
                pass
            elif not await self._open_leg(recap=False):
                self._stop_reason = self._stop_reason or "provider_unreachable"
            else:
                self.sink.play(CUE_START_RID, "cue", cue_pcm(config.output_rate(), rising=True))
                # Injected items use role:user with [语音]/[后台] prefixes: the Token Plan
                # endpoint refuses response.create until a user message exists (measured),
                # and the persona treats prefixed messages as system/backend, not operator.
                await self._session.add_item(
                    {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "[语音] 已就绪"}]})
                await self._request_create()
                self.status.publish(phase="running", relay="live")
            while not self._stop_reason:
                self._first_leg = False
                leg = asyncio.create_task(self._consume_leg(), name="leg")
                stop_wait = asyncio.create_task(self._stop_event.wait())
                roll_wait = asyncio.create_task(self._rollover_event.wait())
                done, _pending = await asyncio.wait(
                    {leg, stop_wait, roll_wait}, return_when=asyncio.FIRST_COMPLETED)
                for task in (stop_wait, roll_wait):
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                if leg in done:
                    await leg                        # surface nothing; errors logged inside
                    self._session_open = False
                    if self._stop_reason:
                        break
                    duration = time.monotonic() - self._leg_started
                    if duration < BARREN_LEG_S and not self._leg_activity:
                        self._barren_count += 1
                    else:
                        self._barren_count = 0
                    if self._barren_count >= BARREN_LIMIT:
                        self._stop_reason = "provider_lost"
                        break
                    if not await self._reconnect():
                        self._stop_reason = self._stop_reason or "provider_lost"
                        break
                else:
                    leg.cancel()
                    try:
                        await leg
                    except (asyncio.CancelledError, Exception):
                        pass
                    self._session_open = False
                    if self._stop_reason:
                        break
                    self._rollover_event.clear()
                    if not await self._reconnect():
                        self._stop_reason = self._stop_reason or "provider_lost"
                        break
        finally:
            await self._shutdown()
        return self._stop_reason or "ended"

    async def _shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        reason = self._stop_reason or "ended"
        self.status.publish(phase="exiting")
        if self.capture is not None:
            self.capture.close()
        # farewell: one bounded chance to say goodbye
        if self._session is not None and self._session_open:
            try:
                await self._session.add_item(
                    {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": f"[语音] 要关了:{reason}"}]})
                await self._session.create_response()
                deadline = time.monotonic() + self._farewell_bound_s
                while time.monotonic() < deadline and not self.sink.quiet():
                    await asyncio.sleep(0.1)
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
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not self.sink.quiet():
                await asyncio.sleep(0.05)
        except Exception:
            pass
        self.sink.close()
        self.status.end(reason)
        self._log(f"call ended: {reason}")