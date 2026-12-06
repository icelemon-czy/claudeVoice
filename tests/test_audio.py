"""Audio invariants: poison-set interruption (no audio after cancel), abort-then-restart
(the dead-writer lesson), reopen on failed restart, in-flight write ordering, rendered
counting, following the Mac's default devices, the machine lock, and earcon shapes.
"""
import struct
import sys
import threading
import time
import types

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


def _until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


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


# ---------------------------------------------------------------- following the Mac's default

class Vanished(FakeStream):
    """The device was unplugged: every write fails."""

    def write(self, pcm: bytes) -> None:
        raise RuntimeError("device removed")


class FakeSd:
    """A stand-in for the sounddevice module: named devices, a system default the test
    moves (index 0 = input, 1 = output), and streams that record their life."""

    NAMES = ["MacBook Pro Microphone", "AirPods", "MacBook Pro Speakers", "AirPods"]

    def __init__(self):
        self.default = types.SimpleNamespace(device=(0, 2))   # built-in mic, built-in speakers
        self.opened_in: list = []
        self.opened_out: list = []
        self.attempts_in = 0
        self.fail_inputs = 0            # how many of the next input opens raise
        self.next_out = None            # class of the next output stream, once

    def query_devices(self, index):
        return {"name": self.NAMES[index]}

    def RawInputStream(self, **kwargs):
        self.attempts_in += 1
        if self.fail_inputs:
            self.fail_inputs -= 1
            raise RuntimeError("device unavailable")
        stream = FakeInputStream(kwargs["callback"])
        stream.kwargs = kwargs
        self.opened_in.append(stream)
        return stream

    def RawOutputStream(self, **kwargs):
        cls, self.next_out = self.next_out or FakeStream, None
        stream = cls()
        stream.kwargs = kwargs
        self.opened_out.append(stream)
        return stream

    def airpods(self):
        self.default.device = (1, 3)


def test_system_default_names_the_device_and_survives_no_backend(monkeypatch):
    fake = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    assert audio.system_default("input") == "MacBook Pro Microphone"
    assert audio.system_default("output") == "MacBook Pro Speakers"
    fake.default.device = (-1, -1)                      # nothing to record through
    assert audio.system_default("input") == ""
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    assert audio.system_default("output") == ""


def test_capture_starts_on_the_mac_default_and_follows_it(monkeypatch):
    fake = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    got = []
    cap = audio.Capture(rate=16000, on_audio=got.append, follow_s=0.01)
    cap.start()
    assert len(fake.opened_in) == 1
    assert fake.opened_in[0].kwargs["device"] is None   # nothing pinned: the Mac's choice
    assert fake.opened_in[0].started
    assert cap._opened_on == "MacBook Pro Microphone"

    fake.airpods()                                       # AirPods connect
    assert _until(lambda: len(fake.opened_in) == 2)
    assert fake.opened_in[0].closed                      # the built-in mic was let go
    assert fake.opened_in[1].started
    assert cap._opened_on == "AirPods"
    cap._stream.callback(b"\x07", 1, None, None)         # the new mic feeds the call
    assert got == [b"\x07"]

    cap.close()
    assert fake.opened_in[1].closed
    fake.default.device = (0, 2)                         # AirPods disconnect: nobody is watching
    time.sleep(0.05)
    assert len(fake.opened_in) == 2


def test_capture_retries_until_the_new_default_opens(monkeypatch):
    fake = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    cap = audio.Capture(rate=16000, on_audio=lambda pcm: None, follow_s=0.01)
    cap.start()
    fake.fail_inputs = 2                                  # the Mac is mid-switch
    fake.airpods()
    assert _until(lambda: cap._stream is not None and cap._opened_on == "AirPods")
    assert fake.attempts_in == 4                          # first open + 2 refused + 1 good
    cap.close()


def test_sink_starts_on_the_mac_default_and_follows_it(monkeypatch):
    fake = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    sink = audio.PlaybackSink(rate=24000, follow_s=0.01)
    assert _until(lambda: len(fake.opened_out) == 1 and sink._stream is fake.opened_out[0])
    assert fake.opened_out[0].kwargs["device"] is None
    sink.play("r1", "a1", _pcm(480))
    assert _wait_quiet(sink)
    assert fake.opened_out[0].written == [_pcm(480)]

    fake.airpods()                                        # AirPods connect
    assert _until(lambda: len(fake.opened_out) == 2 and sink._stream is fake.opened_out[1])
    assert fake.opened_out[0].closed
    assert fake.opened_out[1].active
    sink.play("r2", "a2", _pcm(480))
    assert _wait_quiet(sink)
    assert fake.opened_out[1].written == [_pcm(480)]
    assert not sink.dead
    sink.close()
    assert fake.opened_out[1].closed
    fake.default.device = (0, 2)
    time.sleep(0.05)
    assert len(fake.opened_out) == 2


def test_sink_follows_when_the_device_goes_away_under_a_write(monkeypatch):
    fake = FakeSd()
    fake.next_out = Vanished                               # the device this call starts on
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    sink = audio.PlaybackSink(rate=24000, follow_s=60.0)   # only the failed write can move it
    assert _until(lambda: len(fake.opened_out) == 1 and sink._stream is fake.opened_out[0])
    fake.airpods()                                        # unplugged: the Mac moves the default
    sink.play("r1", "a1", _pcm(480))                      # the write fails → follow at once
    assert _until(lambda: len(fake.opened_out) == 2 and sink._stream is fake.opened_out[1])
    assert fake.opened_out[0].closed
    assert not sink.dead
    sink.play("r2", "a2", _pcm(480))
    assert _wait_quiet(sink)
    assert fake.opened_out[1].written == [_pcm(480)]
    sink.close()


def test_pinned_devices_are_not_followed(monkeypatch):
    fake = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    cap = audio.Capture(rate=16000, on_audio=lambda pcm: None, device="AirPods", follow_s=0.01)
    cap.start()
    sink = audio.PlaybackSink(rate=24000, device="DELL U2723QX", follow_s=0.01)
    assert _until(lambda: len(fake.opened_out) == 1)
    assert fake.opened_in[0].kwargs["device"] == "AirPods"
    assert fake.opened_out[0].kwargs["device"] == "DELL U2723QX"
    fake.airpods()
    time.sleep(0.05)
    assert len(fake.opened_in) == 1 and len(fake.opened_out) == 1
    cap.close()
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