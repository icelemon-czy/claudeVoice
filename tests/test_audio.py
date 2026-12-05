"""Audio invariants: poison-set interruption (no audio after cancel), abort-then-restart
(the dead-writer lesson), reopen on failed restart, in-flight write ordering, rendered
counting, the machine lock, and earcon shapes.
"""
import struct
import threading
import time

import pytest

from claudevoice import audio
from tests.fakes import FakeInputStream, FakeStream, GatedStream


def _wait_quiet(sink, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sink.quiet():
            return True
        time.sleep(0.005)
    return False


def _pcm(n_frames):
    return struct.pack("<" + "h" * n_frames, *([1000] * n_frames))


# ---------------------------------------------------------------- capture

def test_capture_callback_and_lifecycle():
    got = []
    cap = audio.Capture(rate=16000, on_audio=got.append,
                        factory=lambda cb: FakeInputStream(cb))
    cap.start()
    # reach the fake the factory made
    assert cap._stream.started
    cap._stream.callback(b"\x01\x02", 1, None, None)
    assert got == [b"\x01\x02"]
    cap.close()
    assert cap._stream is None


# ---------------------------------------------------------------- sink basics

def test_play_reaches_device_and_counts_rendered():
    stream = FakeStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    pcm = _pcm(480)
    sink.play("r1", "a1", pcm)
    assert _wait_quiet(sink)
    assert stream.written == [pcm]
    assert sink.rendered_frames("r1") == 480
    sink.close()
    assert stream.closed


def test_poisoned_before_play_never_sounds():
    stream = FakeStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    sink.cancel_many(["r1"])
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    assert stream.written == []
    assert stream.aborts == 0                    # nothing rendered → no abort needed
    sink.close()


def test_late_delta_after_cancel_dropped():
    stream = FakeStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    sink.cancel_many(["r1"])
    sink.play("r1", "a1", _pcm(480))             # late delta of the cancelled response
    sink.play("r2", "a2", _pcm(480))             # other responses unaffected
    assert _wait_quiet(sink)
    assert len(stream.written) == 2              # first r1 + r2, NOT the late r1
    sink.close()


def test_cancel_aborts_and_restarts_writer_survives():
    stream = FakeStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    sink.cancel_many(["r1"])
    assert stream.aborts == 1
    assert stream.active                         # start() followed abort()
    sink.play("r2", "a2", _pcm(480))
    assert _wait_quiet(sink)
    assert len(stream.written) == 2              # writer alive after abort+restart
    assert not sink.dead
    sink.close()


def test_cancel_drops_queued_frames_and_waits_out_inflight_write():
    stream = GatedStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    a, b, c = _pcm(480), _pcm(481), _pcm(482)
    sink.play("r1", "a1", a)                     # writer picks this up, blocks on the gate
    assert stream.entered_first_write.wait(2.0)
    sink.play("r1", "a1", b)                     # queued behind the in-flight write
    sink.play("r2", "a2", c)
    canceller = threading.Thread(target=sink.cancel_many, args=(["r1"],))
    canceller.start()
    time.sleep(0.05)                             # cancel poisons + dequeues, waits on _device
    stream.gate.set()                            # in-flight write completes
    canceller.join(2.0)
    assert not canceller.is_alive()
    assert _wait_quiet(sink)
    assert stream.written == [a, c]              # b dropped from the queue; a was in flight
    assert stream.aborts == 1 and stream.active
    sink.play("r3", "a3", _pcm(480))             # writer still alive
    assert _wait_quiet(sink)
    assert len(stream.written) == 3
    sink.close()


def test_failed_restart_reopens_stream():
    streams = [FakeStream(fail_restart=True), FakeStream()]
    calls = iter(streams)
    sink = audio.PlaybackSink(rate=24000, factory=lambda: next(calls))
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    sink.cancel_many(["r1"])                     # abort ok, start raises → reopen streams[1]
    assert not sink.dead
    sink.play("r2", "a2", _pcm(480))
    assert _wait_quiet(sink)
    assert streams[1].written == [_pcm(480)]
    sink.close()


def test_reached_end_rules():
    stream = FakeStream()
    sink = audio.PlaybackSink(rate=24000, factory=lambda: stream)
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    assert not sink.reached_end("r1")            # wire hasn't said done
    sink.note_response_done("r1")
    assert sink.reached_end("r1")
    sink.play("r2", "a2", _pcm(480))
    sink.note_response_done("r2")
    sink.cancel_many(["r2"])
    assert not sink.reached_end("r2")            # poisoned never "reached end"
    sink.close()


def test_open_failure_marks_dead():
    def boom():
        raise RuntimeError("no device")
    sink = audio.PlaybackSink(rate=24000, factory=boom)
    time.sleep(0.05)
    assert sink.dead
    sink.play("r1", "a1", _pcm(480))             # dropped, no crash
    assert _wait_quiet(sink)
    sink.close()


def test_sink_device_selector_distinct_from_device_lock():
    # regression: self._device is the device LOCK; the selector must not collide with it
    sink = audio.PlaybackSink(rate=24000, factory=lambda: FakeStream(),
                              device="MacBook Pro Speakers")
    assert sink._device_selector == "MacBook Pro Speakers"
    assert isinstance(sink._device, type(threading.Lock()))
    sink.close()


# ---------------------------------------------------------------- machine lock

def test_audio_lock_excludes_second_holder(tmp_path):
    path = tmp_path / "audio.lock"
    first = audio.AudioLock(path)
    second = audio.AudioLock(path)
    assert first.acquire(bound_s=0.1)
    assert not second.acquire(bound_s=0.2, poll_s=0.05)
    first.release()
    assert second.acquire(bound_s=0.1)
    second.release()


# ---------------------------------------------------------------- earcons

def test_cue_shapes():
    rising = audio.cue_pcm(24000, rising=True)
    falling = audio.cue_pcm(24000, rising=False)
    expected = audio.block_frames(24000) * 6 * 2
    assert len(rising) == len(falling) == expected
    assert rising != falling
    samples = struct.unpack("<" + "h" * (len(rising) // 2), rising)
    assert max(abs(s) for s in samples) <= 12000
    assert max(abs(s) for s in samples) > 6000    # actually audible