"""Daemon lifecycle on fakes: greeting, dispatch→ack→result, attribution rules, interrupt
supersede, barge-in, the create-gate, reconnect with recap and mic-backlog order, barren
guard, idle, control stop, and the shutdown sequence.
"""
import asyncio
import base64
import json
import os
import signal
import time

import pytest

from claudevoice import qwen, state
from claudevoice.audio import PlaybackSink
from claudevoice.daemon import VoiceDaemon
from tests.fakes import FakePoster, FakeStream, LiveFakeSocket


async def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


def _harness(tmp_path, *, poster=None, idle_minutes=0.0, rollover_minutes=0.0, started_at=None):
    sockets: list[LiveFakeSocket] = []
    streams: list[FakeStream] = []

    def factory():
        sock = LiveFakeSocket()
        sockets.append(sock)

        async def connect(uri, headers):
            return sock

        return qwen.QwenRealtimeSession(uri="wss://test", api_key="k", connect=connect)

    def stream_factory():
        stream = FakeStream()
        streams.append(stream)
        return stream

    sink = PlaybackSink(rate=24000, factory=stream_factory)
    daemon = VoiceDaemon(
        session_id="sid-test", state_dir=tmp_path / "sid-test",
        backend=poster if poster is not None else FakePoster(),
        session_factory=factory, sink=sink, capture=None, cwd="/w",
        idle_minutes=idle_minutes, rollover_minutes=rollover_minutes,
        heartbeat_s=3600.0, poll_s=0.02, reconnect_backoff=(0.01, 0.01, 0.01),
        farewell_bound_s=0.2, leg_open_bound_s=2.0, started_at=started_at)
    return daemon, sockets, streams


def _ready(sock):
    sock.feed({"type": "session.created", "session": {}})
    sock.feed({"type": "session.updated", "session": {}})


def _user_turn(sock, iid="i1", rid="r1", call_id="c1", text="修 bug", interrupt=False):
    sock.feed({"type": "input_audio_buffer.committed", "item_id": iid})
    sock.feed({"type": "response.created", "response": {"id": rid}})
    sock.feed({"type": "response.function_call_arguments.done", "response_id": rid,
               "call_id": call_id, "name": "relay", "item_id": "fc-" + call_id,
               "arguments": json.dumps({"text": text, "interrupt": interrupt})})
    sock.feed({"type": "conversation.item.input_audio_transcription.completed",
               "item_id": iid, "transcript": text})
    sock.feed({"type": "response.done", "response": {"id": rid, "status": "completed"}})


def _creates(sock):
    return [f for f in sock.sent if f.get("type") == "response.create"]


def _items(sock):
    return [f["item"] for f in sock.sent if f.get("type") == "conversation.item.create"]


def _outputs(sock):
    return [i for i in _items(sock) if i.get("type") == "function_call_output"]


async def _start(daemon, sockets):
    task = asyncio.create_task(daemon.run())
    assert await _wait(lambda: len(sockets) >= 1), "first leg never opened"
    _ready(sockets[0])
    assert await _wait(lambda: daemon.status.data["phase"] == "running"), "never reached running"
    return task


async def _finish(daemon, task, reason="test"):
    daemon.request_stop(reason)
    result = await asyncio.wait_for(task, 5.0)
    assert result == reason
    assert daemon.status.data["phase"] == "ended"
    assert daemon.status.data["ended"]["reason"] == reason


# ---------------------------------------------------------------- greeting & full round trip

async def test_greeting_and_dispatch_ack_result(tmp_path):
    poster = FakePoster()
    daemon, sockets, streams = _harness(tmp_path, poster=poster)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    greeting = [i for i in _items(sock) if "[语音] 已就绪" in json.dumps(i, ensure_ascii=False)]
    assert greeting and greeting[0]["role"] == "user"   # Token Plan endpoint: create needs a user message
    assert len(_creates(sock)) == 1                  # greeting create
    assert streams[0].written                        # connect cue played

    _user_turn(sock)
    assert await _wait(lambda: len(poster.posts) == 1)
    text, tag, priority = poster.posts[0]
    assert text == "修 bug" and priority == "" and tag.startswith("⟨v#")
    assert await _wait(lambda: daemon.status.data["pending"] == 1)
    ack = _outputs(sock)[-1]
    assert json.loads(ack["output"])["accepted"] is True
    assert len(_creates(sock)) == 2                  # ack create

    # the Stop hook's inbox entry answers this request
    entry = {"at": time.time(), "text": "修好了，测试通过", "tags": [tag], "scan_ok": True}
    with open(daemon.state_dir / "inbox.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    assert await _wait(lambda: daemon.status.data["pending"] == 0)
    injected = [i for i in _items(sock) if i.get("role") == "user"]
    assert any(tag in json.dumps(i, ensure_ascii=False) and "修好了" in json.dumps(i, ensure_ascii=False)
               for i in injected)
    assert len(_creates(sock)) == 3                  # result create (spoken)
    await _finish(daemon, task)


async def test_typed_turn_result_stays_silent(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    _user_turn(sock)
    assert await _wait(lambda: daemon.status.data["pending"] == 1)
    before = len(_creates(sock))
    entry = {"at": time.time(), "text": "打字回合的结果", "tags": [], "scan_ok": True}
    with open(daemon.state_dir / "inbox.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
    assert await _wait(lambda: any("打字回合的结果" in json.dumps(i, ensure_ascii=False)
                                   for i in _items(sock)))
    assert len(_creates(sock)) == before             # context only, never spoken
    assert daemon.status.data["pending"] == 1        # request still pending
    await _finish(daemon, task)


async def test_scan_failure_fifo_fallback(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    _user_turn(sock)
    assert await _wait(lambda: daemon.status.data["pending"] == 1)
    before = len(_creates(sock))
    entry = {"at": time.time(), "text": "扫描失败的结果", "tags": [], "scan_ok": False}
    with open(daemon.state_dir / "inbox.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
    assert await _wait(lambda: daemon.status.data["pending"] == 0)   # FIFO popped the one
    assert len(_creates(sock)) == before + 1
    await _finish(daemon, task)


async def test_interrupt_supersedes_older_pending(tmp_path):
    poster = FakePoster()
    daemon, sockets, _ = _harness(tmp_path, poster=poster)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    _user_turn(sock, "i1", "r1", "c1", "第一个活")
    assert await _wait(lambda: len(poster.posts) == 1)
    tag1 = poster.posts[0][1]
    sock.feed({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
    _user_turn(sock, "i2", "r2", "c2", "停下，改做这个", interrupt=True)
    assert await _wait(lambda: len(poster.posts) == 2)
    tag2 = poster.posts[1][1]
    assert poster.posts[1][2] == "now"
    assert await _wait(lambda: daemon.status.data["pending"] == 1)
    assert tag2 in daemon._pending and tag1 not in daemon._pending
    # the superseded request's result arrives → silent context
    before = len(_creates(sock))
    entry = {"at": time.time(), "text": "第一个活的结果", "tags": [tag1], "scan_ok": True}
    with open(daemon.state_dir / "inbox.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    assert await _wait(lambda: any("第一个活的结果" in json.dumps(i, ensure_ascii=False)
                                   for i in _items(sock)))
    assert len(_creates(sock)) == before
    await _finish(daemon, task)


# ---------------------------------------------------------------- barge-in & create gate

async def test_barge_in_poisons_and_late_deltas_dropped(tmp_path):
    daemon, sockets, streams = _harness(tmp_path)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    pcm = b"\x01\x02" * 240
    sock.feed({"type": "response.created", "response": {"id": "r1"}})
    sock.feed({"type": "response.audio.delta", "response_id": "r1", "item_id": "a1",
               "delta": base64.b64encode(pcm).decode()})
    assert await _wait(lambda: len(streams[0].written) >= 2)   # cue + r1
    count = len(streams[0].written)
    sock.feed({"type": "input_audio_buffer.speech_started", "item_id": "i2"})
    assert await _wait(lambda: streams[0].aborts >= 1)
    sock.feed({"type": "response.audio.delta", "response_id": "r1", "item_id": "a1",
               "delta": base64.b64encode(pcm).decode()})      # late delta of cancelled r1
    sock.feed({"type": "response.audio.delta", "response_id": "r2", "item_id": "a2",
               "delta": base64.b64encode(pcm).decode()})      # new response unaffected
    assert await _wait(lambda: len(streams[0].written) == count + 1)
    assert streams[0].active                                  # abort followed by start
    await _finish(daemon, task)


async def test_create_gate_defers_until_response_done(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = await _start(daemon, sockets)
    sock = sockets[0]
    greeting_creates = len(_creates(sock))
    # a response is in flight (no done yet) when the dispatch ack wants a create
    sock.feed({"type": "input_audio_buffer.committed", "item_id": "i1"})
    sock.feed({"type": "response.created", "response": {"id": "r1"}})
    sock.feed({"type": "response.function_call_arguments.done", "response_id": "r1",
               "call_id": "c1", "name": "relay",
               "arguments": json.dumps({"text": "干活", "interrupt": False})})
    sock.feed({"type": "conversation.item.input_audio_transcription.completed",
               "item_id": "i1", "transcript": "干活"})
    assert await _wait(lambda: len(_outputs(sock)) >= 1)
    await asyncio.sleep(0.05)
    assert len(_creates(sock)) == greeting_creates            # queued, not sent
    sock.feed({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
    assert await _wait(lambda: len(_creates(sock)) == greeting_creates + 1)
    await _finish(daemon, task)


# ---------------------------------------------------------------- post failures

async def test_post_not_sent_ack_and_no_pending(tmp_path):
    poster = FakePoster([{"state": "not_sent", "frame_started": False, "error": "relay_peer_pid_mismatch"}])
    daemon, sockets, _ = _harness(tmp_path, poster=poster)
    task = await _start(daemon, sockets)
    _user_turn(sockets[0])
    assert await _wait(lambda: len(_outputs(sockets[0])) >= 1)
    ack = json.loads(_outputs(sockets[0])[-1]["output"])
    assert ack["accepted"] is False and "没送出去" in ack["error"]
    assert daemon.status.data["pending"] == 0
    await _finish(daemon, task)


async def test_post_unknown_keeps_pending_uncertain(tmp_path):
    poster = FakePoster([{"state": "post_unknown", "frame_started": True, "frame_written": False}])
    daemon, sockets, _ = _harness(tmp_path, poster=poster)
    task = await _start(daemon, sockets)
    _user_turn(sockets[0])
    assert await _wait(lambda: daemon.status.data["pending"] == 1)
    ack = json.loads(_outputs(sockets[0])[-1]["output"])
    assert ack["accepted"] is True and ack.get("uncertain") is True
    assert len(poster.posts) == 1                    # never replayed
    await _finish(daemon, task)


# ---------------------------------------------------------------- reconnect / barren / idle / control

async def test_reconnect_recap_and_mic_backlog_order(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = await _start(daemon, sockets)
    # hold mic blocks during the gap
    daemon._session_open = False
    for marker in (b"\x01", b"\x02", b"\x03"):
        daemon._mic_queue.put_nowait(marker * 320)
    sockets[0].end()                                 # leg dies
    assert await _wait(lambda: len(sockets) >= 2)
    _ready(sockets[1])
    assert await _wait(lambda: daemon.status.data["phase"] == "running"
                       and not daemon.status.data["reconnecting"])
    assert any("[语音] 连接刚刷新" in json.dumps(i, ensure_ascii=False) for i in _items(sockets[1]))
    assert await _wait(lambda: sum(1 for f in sockets[1].sent
                                   if f.get("type") == "input_audio_buffer.append") == 3)
    appends = [base64.b64decode(f["audio"]) for f in sockets[1].sent
               if f.get("type") == "input_audio_buffer.append"]
    assert appends == [b"\x01" * 320, b"\x02" * 320, b"\x03" * 320]   # in order
    await _finish(daemon, task)


async def test_barren_legs_end_provider_lost(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = asyncio.create_task(daemon.run())
    seen = 0
    for _ in range(3):                               # first leg + 2 reconnects, all barren
        assert await _wait(lambda: len(sockets) > seen)
        seen = len(sockets)
        _ready(sockets[-1])
        sockets[-1].end()                            # dies immediately, no activity
    result = await asyncio.wait_for(task, 5.0)
    assert result == "provider_lost"


async def test_idle_timeout_ends_call(tmp_path):
    daemon, sockets, _ = _harness(tmp_path, idle_minutes=0.001)   # 60 ms window
    task = await _start(daemon, sockets)
    result = await asyncio.wait_for(task, 5.0)
    assert result == "idle"
    assert daemon.status.data["ended"]["reason"] == "idle"


async def test_control_stop_via_file(tmp_path):
    daemon, sockets, _ = _harness(tmp_path)
    task = await _start(daemon, sockets)
    state.atomic_write(daemon.state_dir / "control.json",
                       json.dumps({"command": "stop", "at": time.time(), "reason": "cli"}))
    result = await asyncio.wait_for(task, 5.0)
    assert result == "cli"


async def test_stop_issued_while_starting_is_honoured(tmp_path):
    # the operator hung up after the call was asked for but before the daemon existed
    directory = state.private_dir(tmp_path / "sid-test")
    state.atomic_write(directory / "control.json",
                       json.dumps({"command": "stop", "at": time.time(), "reason": "ui"}))
    daemon, sockets, _ = _harness(tmp_path, started_at=time.time() - 1.0)
    result = await asyncio.wait_for(daemon.run(), 5.0)
    assert result == "ui"
    assert sockets == []                               # never opened the paid leg
    assert daemon.status.data["phase"] == "ended"


async def test_stale_stop_does_not_tear_down_a_new_call(tmp_path):
    directory = state.private_dir(tmp_path / "sid-test")
    state.atomic_write(directory / "control.json",
                       json.dumps({"command": "stop", "at": time.time() - 3600}))
    daemon, sockets, _ = _harness(tmp_path, started_at=time.time())
    task = await _start(daemon, sockets)
    assert daemon.status.data["phase"] == "running"
    await _finish(daemon, task)


async def test_sigterm_ends_the_call_gracefully(tmp_path):
    daemon, sockets, streams = _harness(tmp_path)
    task = await _start(daemon, sockets)
    os.kill(os.getpid(), signal.SIGTERM)
    result = await asyncio.wait_for(task, 5.0)
    assert result == "signal"
    assert daemon.status.data["phase"] == "ended"
    assert streams[0].closed


async def test_mic_that_will_not_open_ends_the_call_before_the_paid_leg(tmp_path, capsys):
    daemon, sockets, _ = _harness(tmp_path)

    class NoMic:
        def start(self):
            raise RuntimeError("no input device")

        def close(self):
            pass

    daemon.capture = NoMic()
    result = await asyncio.wait_for(daemon.run(), 5.0)
    assert result == "mic_unavailable"
    assert sockets == []                               # never opened the paid leg
    assert daemon.status.data["phase"] == "ended"
    assert "cannot open the microphone" in capsys.readouterr().err


async def test_shutdown_plays_falling_cue_and_closes(tmp_path):
    daemon, sockets, streams = _harness(tmp_path)
    task = await _start(daemon, sockets)
    await _finish(daemon, task)
    assert streams[0].closed
    assert sockets[0].closed
    assert len(streams[0].written) >= 2              # connect cue + farewell/cue activity