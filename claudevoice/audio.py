"""Audio I/O: mic capture, a playback sink with response-keyed interruption, the machine-wide
audio lock, and connect/disconnect earcons.

The sink's two non-obvious requirements, both measured lessons from the reference:
- `stream.abort()` leaves the PortAudio stream INACTIVE — it must be followed by `start()`
  (or a reopen), else the writer thread dies on the next write;
- interruption is keyed by response id (a poison set): late deltas of a cancelled response
  never sound, and a cancel can never cut a DIFFERENT response's in-flight write. Hence two
  locks: `_lock` for bookkeeping, `_device` held across the blocking write and across
  abort/restart. No thread ever holds both at once ⇒ no deadlock.

Devices follow the Mac. With nothing pinned (device=None) PortAudio opens the system's
current default — AirPods when they are connected, the built-in mic and speakers otherwise
— and a watcher reopens the stream when that default changes during the call. A pinned
device name stays pinned and is never followed.

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/audio/io.py, voice/audio/cue.py.
"""
from __future__ import annotations

import fcntl
import math
import os
import queue
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable

BYTES_PER_FRAME = 2          # pcm16 mono
CUE_START_RID = "cue:start"
CUE_STOP_RID = "cue:stop"
FOLLOW_S = 1.0               # how often a call on the system default looks for a change


def block_frames(rate: int) -> int:
    """20 ms at the given rate — a block size, not a duration knob."""
    return rate // 50


def system_default(kind: str) -> str:
    """Name of the device the Mac uses by default for "input" or "output" right now; "" when
    it cannot be read (no backend, no default). PortAudio resolves device=None to this."""
    try:
        import sounddevice as sd
        index = int(sd.default.device[0 if kind == "input" else 1])
        if index < 0:
            return ""
        return str(sd.query_devices(index)["name"])
    except Exception:
        return ""


def note(text: str) -> None:
    """One line on stderr saying where the audio is. The call keeps going; this is for the
    record of what a call ran on and when it moved."""
    print(f"[audio] {text}", file=sys.stderr, flush=True)


def _close_stream(stream) -> None:
    if stream is None:
        return
    try:
        stream.stop()
        stream.close()
    except Exception:
        pass


def _start(stream):
    try:
        stream.start()
    except Exception:
        _close_stream(stream)           # never leave a half-opened device behind
        raise
    return stream


class Capture:
    """Mic → callback. The PortAudio thread calls on_audio(pcm); the dispatcher must be
    thread-safe (the daemon hands it loop.call_soon_threadsafe)."""

    def __init__(self, *, rate: int, on_audio: Callable[[bytes], None],
                 factory: Callable[[Callable], object] | None = None,
                 device: str | int | None = None, follow_s: float = FOLLOW_S) -> None:
        self._rate = rate
        self._on_audio = on_audio
        self._factory = factory
        self._device = device
        # Following is for the system default only: a pinned device stays pinned.
        self._follow_s = follow_s if (device is None and factory is None) else 0.0
        self._stream = None
        self._lock = threading.Lock()          # guards opening and closing the stream
        self._closing = threading.Event()
        self._watcher: threading.Thread | None = None
        self._opened_on = ""                   # the default input the live stream was opened for

    def _cb(self, indata, frames, time_info, status) -> None:
        self._on_audio(bytes(indata))

    def _open(self):
        import sounddevice as sd
        return sd.RawInputStream(
            samplerate=self._rate, channels=1, dtype="int16",
            blocksize=block_frames(self._rate), callback=self._cb,
            device=self._device)

    def start(self) -> None:
        with self._lock:
            if self._factory is not None:
                self._stream = _start(self._factory(self._cb))
                return
            default = system_default("input")   # BEFORE opening: a change during the open is
            self._stream = _start(self._open())  # seen by the next look and reopened then
            self._opened_on = default
        if self._follow_s > 0:
            note(f"麦克风: {default or '系统默认'}")
            self._watcher = threading.Thread(target=self._watch, name="mic-follow", daemon=True)
            self._watcher.start()

    def _watch(self) -> None:
        while not self._closing.wait(self._follow_s):
            try:
                self._reopen()
            except Exception:
                pass

    def _reopen(self) -> None:
        with self._lock:
            if self._closing.is_set():
                return
            if self._stream is not None and system_default("input") == self._opened_on:
                return                      # already on the Mac's current default
            old, self._stream = self._stream, None
            _close_stream(old)
            try:
                default = system_default("input")
                stream = _start(self._open())
            except Exception:
                return                      # the Mac is mid-switch; the next look tries again
            self._stream = stream
            self._opened_on = default
            note(f"麦克风已切到 {default or '系统默认'}")

    def close(self) -> None:
        self._closing.set()
        if self._watcher is not None:
            self._watcher.join(2.0)
            self._watcher = None
        with self._lock:
            _close_stream(self._stream)
            self._stream = None


class PlaybackSink:
    """Queue + one writer thread doing blocking writes. play() is thread-safe; cancel_many()
    poisons response ids, drops their queued frames, and aborts+restarts the device only when
    frames of those ids actually rendered.

    With no device pinned the sink follows the Mac: when the system default output changes,
    or the device in use goes away under a write, the stream is reopened on the new default."""

    def __init__(self, *, rate: int, factory: Callable[[], object] | None = None,
                 device: str | int | None = None, follow_s: float = FOLLOW_S) -> None:
        self._rate = rate
        self._factory = factory
        self._device_selector = device       # NOT self._device — that name is the device lock
        self._follow_s = follow_s if (device is None and factory is None) else 0.0
        self._lock = threading.Lock()          # bookkeeping
        self._device = threading.Lock()        # held across write AND across abort/restart
        self._queue: queue.Queue = queue.Queue()
        self._poisoned: set[str] = set()
        self._pending: dict[str, int] = {}
        self._rendered: dict[str, int] = {}
        self._done: set[str] = set()
        self._writing = False
        self._dead = False
        self.open_error = ""
        self._stream = None
        self._opened_on = ""                   # the default output the live stream was opened for
        self._closed = threading.Event()
        self._watcher: threading.Thread | None = None
        self._writer = threading.Thread(target=self._run, daemon=True)
        self._writer.start()

    # ------------------------------------------------------------------ device

    def _open(self):
        if self._factory is not None:
            return self._factory()
        import sounddevice as sd
        return sd.RawOutputStream(samplerate=self._rate, channels=1, dtype="int16",
                                  device=self._device_selector)

    def _run(self) -> None:
        try:
            default = system_default("output") if self._follow_s > 0 else ""
            self._stream = _start(self._open())
            self._opened_on = default
        except Exception as exc:
            self.open_error = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._dead = True
            return
        if self._follow_s > 0:
            # Only now: a sink whose first open failed has no writer left to feed.
            note(f"扬声器: {default or '系统默认'}")
            self._watcher = threading.Thread(target=self._watch, name="speaker-follow",
                                             daemon=True)
            self._watcher.start()
        while True:
            item = self._queue.get()
            if item is None:
                break
            rid, _iid, pcm = item
            with self._lock:
                if rid in self._poisoned or self._stream is None:
                    self._pending[rid] = self._pending.get(rid, 0) - 1
                    continue
                self._writing = True
            try:
                with self._device:
                    with self._lock:
                        if rid in self._poisoned:      # re-check: cancel may have won the race
                            self._pending[rid] = self._pending.get(rid, 0) - 1
                            continue
                    self._stream.write(pcm)            # blocking; cancel waits for it
                    with self._lock:
                        self._rendered[rid] = self._rendered.get(rid, 0) + len(pcm) // BYTES_PER_FRAME
                        self._pending[rid] = self._pending.get(rid, 0) - 1
            except Exception:
                with self._lock:
                    self._pending[rid] = self._pending.get(rid, 0) - 1
                    self._dead = True
                if self._follow_s > 0:
                    # The device went away under the write. Follow the Mac to the new default
                    # at once; if it is still switching, the watcher tries again.
                    self._recover()
            finally:
                with self._lock:
                    self._writing = False

    def _recover(self) -> None:
        """Reopen on the device the Mac uses now — but only if this stream is not already on
        it. The device lock is taken here, so a write in flight finishes first, and whoever
        lost the race finds nothing to do."""
        with self._device:
            if self._closed.is_set():
                return
            if (self._stream is not None and not self.dead
                    and system_default("output") == self._opened_on):
                return
            old, self._stream = self._stream, None
            _close_stream(old)
            try:
                default = system_default("output")     # BEFORE opening
                stream = _start(self._open())
            except Exception as exc:
                self.open_error = f"{type(exc).__name__}: {exc}"
                return                      # still switching: the watcher tries again
            self._stream = stream
            self._opened_on = default
            self.open_error = ""
            with self._lock:
                self._dead = False
            note(f"扬声器已切到 {default or '系统默认'}")

    def _watch(self) -> None:
        while not self._closed.wait(self._follow_s):
            try:
                self._recover()
            except Exception:
                pass

    # ------------------------------------------------------------------ public

    def play(self, rid: str, iid: str, pcm: bytes) -> None:
        with self._lock:
            if rid in self._poisoned or self._dead:
                return
            self._pending[rid] = self._pending.get(rid, 0) + 1
        self._queue.put((rid, iid, pcm))

    def cancel_many(self, ids) -> None:
        ids = {str(rid) for rid in ids}
        if not ids:
            return
        with self._lock:
            self._poisoned |= ids
            kept = []
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None and item[0] in ids:
                    self._pending[item[0]] = self._pending.get(item[0], 0) - 1
                else:
                    kept.append(item)
            for item in kept:
                self._queue.put(item)
        with self._device:                           # waits out any in-flight write first
            if self._stream is None:
                return
            with self._lock:
                # Re-read UNDER the device lock: a write that was in flight when we poisoned
                # has now rendered, and its frames sit in the device buffer — abort must see them.
                rendered_any = any(self._rendered.get(rid, 0) > 0 for rid in ids)
            if not rendered_any:
                return                               # nothing sounded; the queue drop is enough
            try:
                self._stream.abort()                 # discard the device ring buffer
                self._stream.start()                 # MANDATORY: abort leaves it inactive
            except Exception:
                try:
                    self._stream = _start(self._open())
                except Exception:
                    with self._lock:
                        self._dead = True             # the watcher reopens it when following

    def note_response_done(self, rid: str) -> None:
        with self._lock:
            self._done.add(rid)

    def reached_end(self, rid: str) -> bool:
        with self._lock:
            return (rid in self._done and self._pending.get(rid, 0) == 0
                    and self._rendered.get(rid, 0) > 0 and rid not in self._poisoned)

    def rendered_frames(self, rid: str) -> int:
        with self._lock:
            return self._rendered.get(rid, 0)

    def quiet(self) -> bool:
        with self._lock:
            return self._queue.empty() and not self._writing

    @property
    def dead(self) -> bool:
        with self._lock:
            return self._dead

    def close(self, *, join_s: float = 5.0) -> None:
        self._closed.set()
        self._queue.put(None)
        self._writer.join(join_s)
        if self._watcher is not None:
            self._watcher.join(2.0)
            self._watcher = None
        with self._device:
            old, self._stream = self._stream, None
            _close_stream(old)


class AudioLock:
    """Machine-wide flock: one voice call at a time on this Mac (two calls would fight over
    the mic and the speaker). Non-blocking with a bounded retry; holder record at offset 64."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self, *, bound_s: float = 10.0, poll_s: float = 0.2) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + bound_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(poll_s)
        try:
            os.pwrite(fd, json_holder_record(), 64)
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def json_holder_record() -> bytes:
    import json
    return (json.dumps({"pid": os.getpid(), "at": time.time()}) + "\n").encode("utf-8")


def cue_pcm(rate: int, *, rising: bool) -> bytes:
    """Two sine notes a fifth apart, ~120 ms, triangular fade, peak 12000. Pure Python.
    Rising = call connected; falling = call ended."""
    frames = block_frames(rate) * 6
    half = frames // 2
    low, high = 523.25, 783.99
    first, second = (low, high) if rising else (high, low)
    out = bytearray()
    for i in range(frames):
        freq = first if i < half else second
        pos = i if i < half else i - half
        envelope = min(1.0, pos / (half * 0.15), (half - pos) / (half * 0.15))
        sample = int(12000 * max(0.0, envelope) * math.sin(2 * math.pi * freq * i / rate))
        out += struct.pack("<h", sample)
    return bytes(out)