"""The conversation strategy: claim-join dispatch, transcript evidence, barge-in candidates.

Consumes normalized qwen Events, yields Decisions the daemon executes. No I/O, no timers,
no meaning decided here beyond the structural guards:

**Claim-join.** Every `response.created` claims all committed-but-unclaimed input items.
The operator's utterance response claims the utterance; an ack/result response claims
NOTHING — so a relay re-call on it is refused `no_input` BY CONSTRUCTION. This replaces
the reference's metadata-nonce origin correlation (unverified on Qwen) and, together with
the dispatched-set and the prompt, is the defense against re-calls where OpenAI would use
`tool_choice:"none"` (unsupported here).

**Evidence before dispatch.** A call settles only when its claimed item's input transcript
completed (non-blank). The transcript routinely lands AFTER the call; calls wait. A failed
or blank transcript is an AskRepeat, never a dispatch. The socket message is the model's
`text` (interpretation); the raw ASR travels as evidence only.

**Dispatch once per item.** A second call joined to the same item is a duplicate refusal.

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/live/strategy_function.py.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

RELAY_TOOL_NAME = "relay"


def mint_tag() -> str:
    return f"⟨v#{uuid.uuid4().hex[:16]}⟩"


@dataclass
class Dispatch:
    call_id: str
    text: str            # the model's interpretation — what the socket message carries
    interrupt: bool
    item_id: str
    transcript: str      # raw ASR, evidence only
    tag: str = field(default_factory=mint_tag)


@dataclass
class Refuse:
    call_id: str
    reason: str          # no_input | ambiguous | duplicate | malformed | unknown_tool
    words: str           # what the model is told via function_call_output
    speak: bool = True   # no_input/duplicate refusals stay silent (no response.create)


@dataclass
class AskRepeat:
    call_id: str


@dataclass
class BargeIn:
    response_ids: list   # candidates; the daemon filters by sink.reached_end


_WORDS = {
    "no_input": "这次调用没有对应的新输入（可能已经转交过了）。等 [后台] 结果，不要再调用 relay。",
    "ambiguous": "同时有多句输入，无法确定是哪一句。请让对方再说一遍。",
    "duplicate": "这句话已经转交过了，正在等 [后台] 结果。不要再调用 relay。",
    "malformed": "工具参数无法解析。按 schema 重新调用：text 是字符串（对方的原话原意），interrupt 是布尔。",
    "unknown_tool": "没有这个工具，只有 relay。",
}


class Strategy:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """A new wire leg: all ids die with the socket. The daemon keeps pending requests."""
        self._unclaimed: list[str] = []
        self._responses: dict[str, dict] = {}
        self._transcripts: dict[str, dict] = {}
        self._waiting: dict[str, list[dict]] = {}
        self._dispatched: set[str] = set()
        self._current_rid: str | None = None
        self._audible_rid: str | None = None

    # ------------------------------------------------------------------ events

    def handle(self, event) -> list:
        kind = event.kind
        raw = event.raw
        if kind == "committed":
            item_id = raw.get("item_id")
            if item_id:
                self._unclaimed.append(item_id)
            return []
        if kind == "response_created":
            rid = raw.get("response_id")
            if rid:
                self._responses[rid] = {"candidates": self._unclaimed[:], "done": False}
                self._unclaimed.clear()
                self._current_rid = rid
            return []
        if kind == "audio_delta":
            self._audible_rid = raw.get("response_id") or self._audible_rid
            return []
        if kind == "call":
            return self._on_call(raw)
        if kind == "input_transcript":
            return self._on_transcript(raw)
        if kind == "speech_started":
            return self._on_speech_started()
        if kind == "response_done":
            rid = raw.get("response_id")
            if rid in self._responses:
                self._responses[rid]["done"] = True
            if self._current_rid == rid:
                self._current_rid = None
            return []
        return []

    # ------------------------------------------------------------------ call join

    def _on_call(self, raw: dict) -> list:
        call_id = raw.get("call_id") or ""
        name = raw.get("name")
        args = raw.get("arguments")
        if name != RELAY_TOOL_NAME:
            return [Refuse(call_id, "unknown_tool", _WORDS["unknown_tool"])]
        if (not isinstance(args, dict)
                or not isinstance(args.get("text"), str) or not args["text"].strip()
                or not isinstance(args.get("interrupt"), bool)):
            return [Refuse(call_id, "malformed", _WORDS["malformed"])]
        rid = raw.get("response_id")
        response = self._responses.get(rid) or {}
        candidates = response.get("candidates") or []
        if len(candidates) == 0:
            return [Refuse(call_id, "no_input", _WORDS["no_input"], speak=False)]
        if len(candidates) > 1:
            return [Refuse(call_id, "ambiguous", _WORDS["ambiguous"])]
        item_id = candidates[0]
        if item_id in self._dispatched:
            return [Refuse(call_id, "duplicate", _WORDS["duplicate"], speak=False)]
        transcript = self._transcripts.get(item_id)
        if transcript is None:
            self._waiting.setdefault(item_id, []).append(raw)
            return []
        return self._settle(raw, item_id, transcript)

    def _on_transcript(self, raw: dict) -> list:
        item_id = raw.get("item_id")
        if not item_id:
            return []
        record = {"text": raw.get("text") or "", "ok": bool(raw.get("ok"))}
        self._transcripts[item_id] = record
        decisions = []
        for call in self._waiting.pop(item_id, []):
            decisions.extend(self._settle(call, item_id, record))
        return decisions

    def _settle(self, call: dict, item_id: str, transcript: dict) -> list:
        call_id = call.get("call_id") or ""
        if not transcript["ok"]:
            return [AskRepeat(call_id)]
        self._dispatched.add(item_id)
        args = call["arguments"]
        return [Dispatch(call_id=call_id, text=args["text"].strip(),
                         interrupt=args["interrupt"], item_id=item_id,
                         transcript=transcript["text"])]

    # ------------------------------------------------------------------ barge-in

    def _on_speech_started(self) -> list:
        ids = []
        current = self._current_rid
        if current and not (self._responses.get(current) or {}).get("done"):
            ids.append(current)
        if self._audible_rid and self._audible_rid not in ids:
            ids.append(self._audible_rid)
        return [BargeIn(ids)] if ids else []