"""Qwen wire invariants: map_event purity on documented server shapes, the session body
(nested tools/audio, no tool_choice ever), and the send verbs. Fixture shapes are from the
official Aliyun client-events / server-events docs.
"""
import base64
import json

import pytest

from claudevoice import qwen
from tests.fakes import FakeSocket

RELAY_TOOL = {"type": "function", "function": {
    "name": "relay", "description": "交活", "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string"}, "interrupt": {"type": "boolean"}},
        "required": ["text", "interrupt"]}}}


def _config(**kw):
    base = dict(instructions="你是语音搭档", voice="Tina", tools=[RELAY_TOOL])
    base.update(kw)
    return qwen.SessionConfig(**base)


def _keys_deep(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys_deep(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys_deep(value)


# ---------------------------------------------------------------- map_event

def test_session_ready():
    for kind in ("session.created", "session.updated"):
        events = qwen.map_event({"type": kind, "session": {}})
        assert [e.kind for e in events] == ["session_ready"]


def test_vad_and_committed_keep_item_id():
    assert qwen.map_event({"type": "input_audio_buffer.speech_started",
                           "item_id": "i1", "audio_start_ms": 100})[0].kind == "speech_started"
    assert qwen.map_event({"type": "input_audio_buffer.speech_stopped",
                           "item_id": "i1"})[0].kind == "speech_stopped"
    event = qwen.map_event({"type": "input_audio_buffer.committed", "item_id": "i1"})[0]
    assert event.kind == "committed" and event.raw["item_id"] == "i1"


def test_input_transcript_completed_blank_failed():
    ok = qwen.map_event({"type": "conversation.item.input_audio_transcription.completed",
                         "item_id": "i1", "transcript": "喂，你好。"})[0]
    assert ok.kind == "input_transcript" and ok.raw["ok"] is True
    assert ok.raw["text"] == "喂，你好。"
    blank = qwen.map_event({"type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "i1", "transcript": "   "})[0]
    assert blank.raw["ok"] is False
    failed = qwen.map_event({"type": "conversation.item.input_audio_transcription.failed",
                             "item_id": "i1", "error": {"code": "x"}})[0]
    assert failed.raw["ok"] is False and failed.raw["text"] == ""


def test_call_parsed_from_arguments_done():
    raw = {"type": "response.function_call_arguments.done",
           "response_id": "resp_1", "item_id": "item_fc", "output_index": 0,
           "call_id": "call_1", "name": "relay",
           "arguments": ' {"text": "修 bug", "interrupt": false}'}
    event = qwen.map_event(raw)[0]
    assert event.kind == "call"
    assert event.raw["call_id"] == "call_1" and event.raw["name"] == "relay"
    assert event.raw["arguments"] == {"text": "修 bug", "interrupt": False}
    assert event.raw["response_id"] == "resp_1"


def test_malformed_arguments_never_coerced():
    for blob in (None, "", "   ", "not json", "[1,2]", '"str"', 42):
        assert qwen.parse_arguments(blob) is None
    assert qwen.parse_arguments('{"a":1}') == {"a": 1}
    raw = {"type": "response.function_call_arguments.done", "call_id": "c",
           "name": "relay", "arguments": "broken{"}
    assert qwen.map_event(raw)[0].raw["arguments"] is None


def test_audio_delta_decodes_base64():
    pcm = b"\x01\x02\x03\x04"
    event = qwen.map_event({"type": "response.audio.delta", "response_id": "r1",
                            "item_id": "a1", "delta": base64.b64encode(pcm).decode()})[0]
    assert event.kind == "audio_delta" and event.raw["pcm"] == pcm
    assert event.raw["response_id"] == "r1" and event.raw["item_id"] == "a1"
    assert qwen.map_event({"type": "response.audio.delta", "delta": "!!!not-base64!!!"}) == []


def test_response_done_and_error_and_other():
    done = qwen.map_event({"type": "response.done",
                           "response": {"id": "r1", "status": "completed"}})[0]
    assert done.kind == "response_done" and done.raw["status"] == "completed"
    assert qwen.map_event({"type": "error", "error": {"message": "m"}})[0].kind == "error"
    assert qwen.map_event({"type": "response.output_item.done",
                           "item": {"type": "function_call"}})[0].kind == "other"


# ---------------------------------------------------------------- session body

def test_session_body_shape():
    body = qwen.session_body(_config(input_rate=16000, output_rate=24000))
    assert body["modalities"] == ["text", "audio"]
    assert body["voice"] == "Tina"
    assert body["audio"]["input"]["format"] == {"type": "pcm", "sample_rate": 16000}
    assert body["audio"]["output"]["format"] == {"type": "pcm", "sample_rate": 24000}
    assert body["turn_detection"]["type"] == "semantic_vad"
    assert body["input_audio_transcription"] == {"model": "qwen3-asr-flash-realtime"}
    assert body["tools"] == [RELAY_TOOL]           # nested shape preserved untouched


def test_session_body_never_forbidden_fields():
    body = qwen.session_body(_config())
    keys = set(_keys_deep(body))
    assert not keys & {"tool_choice", "parallel_tool_calls", "enable_search"}
    assert "input_audio_format" not in body        # nested by default


def test_session_body_legacy_flag():
    body = qwen.session_body(_config(legacy_audio_fields=True))
    assert body["input_audio_format"] == "pcm16"
    assert body["output_audio_format"] == "pcm16"
    assert "audio" not in body


def test_session_body_vad_ec():
    body = qwen.session_body(_config(vad="semantic_vad_ec", vad_silence_ms=600))
    assert body["turn_detection"] == {"type": "semantic_vad_ec", "threshold": 0.5,
                                      "silence_duration_ms": 600}


def test_family_of():
    assert qwen.family_of("qwen-audio-3.0-realtime-plus") == "audio"
    assert qwen.family_of("qwen-audio-3.1-realtime-flash") == "audio"
    assert qwen.family_of("qwen3.8-omni-flash-realtime") == "omni"
    assert qwen.family_of("") == "omni"


def test_session_body_audio_family():
    body = qwen.session_body(_config(model="qwen-audio-3.0-realtime-plus",
                                     vad="server_vad", voice="longanqian"))
    assert body["input_audio_format"] == "pcm"
    assert body["output_audio_format"] == "pcm"
    assert "audio" not in body                       # no nested omni fields
    assert "input_audio_transcription" not in body   # transcription on by default, no model field
    assert body["voice"] == "longanqian"
    assert body["tools"] == [RELAY_TOOL]             # nested tools shape unchanged
    assert body["turn_detection"]["type"] == "server_vad"
    assert not set(_keys_deep(body)) & {"tool_choice", "parallel_tool_calls", "enable_search"}


def test_session_body_audio_family_smart_turn():
    body = qwen.session_body(_config(model="qwen-audio-3.1-realtime-plus", vad="smart_turn_v2"))
    assert body["turn_detection"]["type"] == "smart_turn_v2"
    assert body["input_audio_format"] == "pcm"


def test_session_body_speech_rate_audio_only():
    body = qwen.session_body(_config(model="qwen-audio-3.0-realtime-plus", speech_rate=1.3))
    assert body["speech_rate"] == 1.3
    omni = qwen.session_body(_config(model="qwen3.8-omni-flash-realtime", speech_rate=1.3))
    assert "speech_rate" not in omni          # audio-family-only field


def test_speech_rate_config_clamped(monkeypatch):
    from claudevoice import config
    monkeypatch.setenv("QWEN_SPEECH_RATE", "5.0")
    assert config.speech_rate() == 2.0
    monkeypatch.setenv("QWEN_SPEECH_RATE", "0.1")
    assert config.speech_rate() == 0.5
    monkeypatch.setenv("QWEN_SPEECH_RATE", "bogus")
    assert config.speech_rate() == 1.0


# ---------------------------------------------------------------- session verbs

async def _started_session(inbound=None):
    sock = FakeSocket(inbound)
    seen = {}

    async def connect(uri, headers):
        seen["uri"] = uri
        seen["headers"] = headers
        return sock

    session = qwen.QwenRealtimeSession(uri="wss://ws.cn-beijing.maas.aliyuncs.com/x?model=m",
                                       api_key="sk-test", connect=connect)
    await session.start(_config())
    return session, sock, seen


async def test_start_sends_session_update_with_bearer():
    session, sock, seen = await _started_session()
    assert seen["headers"] == {"Authorization": "Bearer sk-test"}
    assert sock.kinds() == ["session.update"]
    assert sock.sent[0]["session"]["tools"] == [RELAY_TOOL]
    await session.close()
    assert sock.closed


async def test_send_audio_roundtrip():
    session, sock, _ = await _started_session()
    pcm = bytes(range(64))
    await session.send_audio(pcm)
    frame = sock.sent[-1]
    assert frame["type"] == "input_audio_buffer.append"
    assert base64.b64decode(frame["audio"]) == pcm


async def test_call_output_shape():
    session, sock, _ = await _started_session()
    await session.call_output("call_1", {"accepted": True, "note": "已转交"})
    item = sock.sent[-1]["item"]
    assert sock.sent[-1]["type"] == "conversation.item.create"
    assert item["type"] == "function_call_output" and item["call_id"] == "call_1"
    assert json.loads(item["output"]) == {"accepted": True, "note": "已转交"}
    await session.call_output("call_2", "plain string")
    assert sock.sent[-1]["item"]["output"] == "plain string"


async def test_create_and_cancel_verbs():
    session, sock, _ = await _started_session()
    await session.create_response()
    assert sock.sent[-1]["type"] == "response.create"
    await session.create_response(instructions="只说一个字")
    assert sock.sent[-1]["response"]["instructions"] == "只说一个字"
    await session.cancel_response()
    assert sock.sent[-1]["type"] == "response.cancel"
    assert "truncate" not in " ".join(sock.kinds())


async def test_add_item_passthrough():
    session, sock, _ = await _started_session()
    item = {"type": "message", "role": "system",
            "content": [{"type": "input_text", "text": "[后台] 结果"}]}
    await session.add_item(item)
    assert sock.sent[-1] == {"type": "conversation.item.create", "item": item}


async def test_events_maps_in_order_and_skips_junk():
    inbound = [
        {"type": "session.created", "session": {}},
        "not json at all",
        {"type": "input_audio_buffer.committed", "item_id": "i1"},
        {"type": "response.function_call_arguments.done", "call_id": "c1",
         "name": "relay", "arguments": '{"text":"t","interrupt":true}'},
        {"type": "response.done", "response": {"id": "r1", "status": "completed"}},
    ]
    session, sock, _ = await _started_session(inbound)
    kinds = [event.kind async for event in session.events()]
    assert kinds == ["session_ready", "committed", "call", "response_done"]


async def test_send_after_close_raises():
    session, sock, _ = await _started_session()
    await session.close()
    with pytest.raises(ConnectionError):
        await session.send_audio(b"\x00\x00")