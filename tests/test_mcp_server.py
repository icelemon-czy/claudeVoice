"""MCP voice session (queue backend): dispatch → queue → voice_listen, say → inject+create,
barge-in, status, stop. Reuses the same strategy/qwen/audio as the Code-tab daemon.
"""
import json
import time

from claudevoice import qwen
from claudevoice.audio import Capture, PlaybackSink
from claudevoice.mcp_server import VoiceSession, build_server
from tests.fakes import FakeInputStream, FakeStream, LiveFakeSocket


def _items(sock):
    return [f["item"] for f in sock.sent if f.get("type") == "conversation.item.create"]


def _creates(sock):
    return [f for f in sock.sent if f.get("type") == "response.create"]


def _harness():
    sockets, streams = [], []

    def factory():
        sock = LiveFakeSocket()
        sockets.append(sock)

        async def connect(uri, headers):
            return sock

        return qwen.QwenRealtimeSession(uri="wss://test", api_key="k", connect=connect)

    def stream_factory():
        s = FakeStream()
        streams.append(s)
        return s

    sink = PlaybackSink(rate=24000, factory=stream_factory)
    capture = Capture(rate=16000, on_audio=lambda p: None,
                      factory=lambda cb: FakeInputStream(cb))
    vs = VoiceSession(sink=sink, capture=capture, session_factory=factory)
    return vs, sockets, streams


def _user_turn(sock, iid="i1", rid="r1", call_id="c1", text="修 bug", interrupt=False):
    sock.feed({"type": "input_audio_buffer.committed", "item_id": iid})
    sock.feed({"type": "response.created", "response": {"id": rid}})
    sock.feed({"type": "response.function_call_arguments.done", "response_id": rid,
               "call_id": call_id, "name": "relay",
               "arguments": json.dumps({"text": text, "interrupt": interrupt})})
    sock.feed({"type": "conversation.item.input_audio_transcription.completed",
               "item_id": iid, "transcript": text})
    sock.feed({"type": "response.done", "response": {"id": rid, "status": "completed"}})


async def _wait(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        import asyncio
        await asyncio.sleep(0.01)
    return False


async def test_greeting_and_dispatch_to_queue():
    vs, sockets, _ = _harness()
    await vs.start()
    sock = sockets[0]
    assert any("[语音] 已就绪" in json.dumps(i, ensure_ascii=False) for i in _items(sock))

    _user_turn(sock, text="帮我看看目录")
    req = await vs.listen(2.0)
    assert req is not None and req["text"] == "帮我看看目录"
    assert req["tag"].startswith("⟨v#")
    assert vs.status()["relays"] == 1
    # ack output sent
    outputs = [i for i in _items(sock) if i.get("type") == "function_call_output"]
    assert outputs and json.loads(outputs[-1]["output"])["accepted"] is True
    await vs.stop()


async def test_say_injects_and_speaks():
    vs, sockets, _ = _harness()
    await vs.start()
    sock = sockets[0]
    assert await _wait(lambda: not vs._in_flight)   # greeting response settled
    before = len(_creates(sock))
    await vs.say("修好了，测试通过")
    assert any("修好了" in json.dumps(i, ensure_ascii=False) and "[后台]" in json.dumps(i, ensure_ascii=False)
               for i in _items(sock))
    assert len(_creates(sock)) > before          # spoken
    await vs.stop()


async def test_listen_timeout_returns_none():
    vs, sockets, _ = _harness()
    await vs.start()
    assert await vs.listen(0.1) is None
    await vs.stop()


async def test_barge_in_cancels_playback():
    vs, sockets, streams = _harness()
    await vs.start()
    sock = sockets[0]
    import base64
    pcm = b"\x01\x02" * 240
    sock.feed({"type": "response.created", "response": {"id": "r1"}})
    sock.feed({"type": "response.audio.delta", "response_id": "r1", "item_id": "a1",
               "delta": base64.b64encode(pcm).decode()})
    assert await _wait(lambda: len(streams[0].written) >= 2)
    sock.feed({"type": "input_audio_buffer.speech_started", "item_id": "i2"})
    assert await _wait(lambda: streams[0].aborts >= 1)
    await vs.stop()


async def test_stop_marks_stopped():
    vs, sockets, streams = _harness()
    await vs.start()
    await vs.stop()
    assert vs._stopped
    assert streams[0].closed


def test_build_server_registers_tools():
    mcp = build_server()
    assert mcp.name == "claudevoice"