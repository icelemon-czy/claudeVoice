"""Strategy invariants: the claim-join (dispatch needs exactly one claimed item + usable
transcript), the structural re-call guards, both transcript orderings, barge-in candidates,
and reset. No timers anywhere — the transcript event always terminates the wait.
"""
from claudevoice import qwen, strategy


def _ev(kind, **raw):
    return qwen.Event(kind, raw)


def _call(rid="r1", call_id="c1", text="修 bug", interrupt=False, name="relay"):
    return _ev("call", call_id=call_id, name=name, response_id=rid,
               arguments={"text": text, "interrupt": interrupt})


def _committed(iid="i1"):
    return _ev("committed", item_id=iid)


def _created(rid="r1"):
    return _ev("response_created", response_id=rid)


def _transcript(iid="i1", text="修一下那个 bug", ok=True):
    return _ev("input_transcript", item_id=iid, text=text, ok=ok)


def _user_turn(s, iid="i1", rid="r1"):
    assert s.handle(_committed(iid)) == []
    assert s.handle(_created(rid)) == []


# ---------------------------------------------------------------- happy paths, both orderings

def test_call_then_transcript_dispatches():
    s = strategy.Strategy()
    _user_turn(s)
    assert s.handle(_call()) == []                     # transcript not yet → wait
    decisions = s.handle(_transcript())
    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, strategy.Dispatch)
    assert d.text == "修 bug" and d.interrupt is False
    assert d.transcript == "修一下那个 bug"             # evidence travels, unedited
    assert d.item_id == "i1" and d.call_id == "c1"
    assert d.tag.startswith("⟨v#") and d.tag.endswith("⟩")


def test_transcript_then_call_dispatches_immediately():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript())
    decisions = s.handle(_call(interrupt=True))
    assert len(decisions) == 1 and decisions[0].interrupt is True


def test_dispatch_tag_shape_and_uniqueness():
    s = strategy.Strategy()
    _user_turn(s, "i1", "r1")
    s.handle(_transcript("i1"))
    d1 = s.handle(_call(call_id="c1"))[0]
    _user_turn(s, "i2", "r2")
    s.handle(_transcript("i2"))
    d2 = s.handle(_call(rid="r2", call_id="c2"))[0]
    assert d1.tag != d2.tag
    assert len(d1.tag) == len("⟨v#") + 16 + len("⟩")


# ---------------------------------------------------------------- structural guards

def test_ack_response_recall_refused_no_input_silently():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript())
    s.handle(_call())                                  # the real dispatch
    assert s.handle(_created("r2")) == []              # ack response claims NOTHING
    decisions = s.handle(_call(rid="r2", call_id="c2"))
    assert len(decisions) == 1
    r = decisions[0]
    assert isinstance(r, strategy.Refuse)
    assert r.reason == "no_input" and r.speak is False


def test_two_unclaimed_items_refused_ambiguous():
    s = strategy.Strategy()
    s.handle(_committed("i1"))
    s.handle(_committed("i2"))
    s.handle(_created("r1"))
    decisions = s.handle(_call())
    assert decisions[0].reason == "ambiguous"


def test_second_call_same_item_refused_duplicate():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript())
    assert isinstance(s.handle(_call(call_id="c1"))[0], strategy.Dispatch)
    decisions = s.handle(_call(call_id="c2"))          # same response, same claimed item
    assert decisions[0].reason == "duplicate" and decisions[0].speak is False


def test_duplicate_transcript_delivery_no_double_dispatch():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_call())                                  # waiting
    assert len(s.handle(_transcript())) == 1
    assert s.handle(_transcript()) == []               # waiting already popped


def test_blank_transcript_asks_repeat():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_call())
    decisions = s.handle(_transcript(text="   ", ok=False))
    assert isinstance(decisions[0], strategy.AskRepeat)


def test_failed_transcript_asks_repeat():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript(ok=False))
    decisions = s.handle(_call())
    assert isinstance(decisions[0], strategy.AskRepeat)


def test_malformed_arguments_refused_not_coerced():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript())
    for args in (None, {}, {"text": "", "interrupt": False},
                 {"text": "x", "interrupt": "yes"}, {"text": 5, "interrupt": True}):
        decisions = s.handle(_ev("call", call_id="c", name="relay",
                                 response_id="r1", arguments=args))
        assert decisions[0].reason == "malformed"


def test_unknown_tool_refused():
    s = strategy.Strategy()
    _user_turn(s)
    decisions = s.handle(_call(name="weather"))
    assert decisions[0].reason == "unknown_tool"


def test_call_on_unknown_response_refused_no_input():
    s = strategy.Strategy()
    decisions = s.handle(_call(rid="never-created"))
    assert decisions[0].reason == "no_input"


# ---------------------------------------------------------------- barge-in & reset

def test_barge_in_candidates():
    s = strategy.Strategy()
    _user_turn(s, "i1", "r1")
    s.handle(_ev("audio_delta", response_id="r1", item_id="a1", pcm=b"\x00\x00"))
    decisions = s.handle(_ev("speech_started"))
    assert isinstance(decisions[0], strategy.BargeIn)
    assert decisions[0].response_ids == ["r1"]


def test_barge_in_includes_lagging_audible_response():
    s = strategy.Strategy()
    _user_turn(s, "i1", "r1")
    s.handle(_ev("audio_delta", response_id="r1", item_id="a1", pcm=b"\x00\x00"))
    s.handle(_ev("response_done", response_id="r1"))   # wire done, playback may lag
    s.handle(_committed("i2"))
    s.handle(_created("r2"))
    decisions = s.handle(_ev("speech_started"))
    assert set(decisions[0].response_ids) == {"r2", "r1"}   # daemon filters by reached_end


def test_barge_in_nothing_playing():
    s = strategy.Strategy()
    assert s.handle(_ev("speech_started")) == []


def test_reset_clears_join_state():
    s = strategy.Strategy()
    _user_turn(s)
    s.handle(_transcript())
    s.handle(_call())
    s.reset()
    # old ids are dead: a call referencing them finds no response → no_input
    assert s.handle(_call())[0].reason == "no_input"
    # and a fresh turn works
    _user_turn(s, "i9", "r9")
    s.handle(_transcript("i9"))
    assert isinstance(s.handle(_call(rid="r9", call_id="c9"))[0], strategy.Dispatch)