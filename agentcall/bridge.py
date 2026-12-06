"""Carry one call's audio between the phone (AudioSocket) and the dot (cables).

Dot -> phone streams from the moment Asterisk connects, silence included, so
RTP leaves the host at once on answer and the provider latches through NAT (the 8
answered calls of 24-28 Nov all streamed continuously; see the audit).
After answer a soft two-tone chime plays until the dot's first sound, so the owner
never answers into silence while her voice session starts.

Phone -> dot is opened only once its voice call is connected: it should not
hear ringback or the chime era. Backlog is trimmed by dropping quiet frames
(dropping a whole queue lost seconds of caller speech in dot-phone-call).
No audio is ever written to disk.
"""
from __future__ import annotations

import collections
import math
import struct
import threading
import time

from . import audiosocket, pulse

FRAME = audiosocket.FRAME_BYTES
DOT_ACTIVE = 184          # -45 dBFS: someone is speaking
QUIET = 328               # -40 dBFS: a frame that may be dropped when the queue is long
PREBUFFER_FRAMES = 3      # 60 ms cushion toward the dot (dot-phone-call's SampleQueue)
TRIM_ABOVE_FRAMES = 5     # above 100 ms queued, quiet frames are dropped
MAX_QUEUE_FRAMES = 25     # 500 ms hard bound


def _chime() -> list[bytes]:
    """523 Hz then 659 Hz, 150 ms each, 10 ms raised-cosine edges, -24 dBFS, every 1.5 s."""
    rate, amp = audiosocket.RATE, 32767 * 10 ** (-24 / 20)
    samples: list[int] = []
    for f in (523.25, 659.25):
        n, edge = int(0.15 * rate), int(0.01 * rate)
        for i in range(n):
            w = 1.0
            if i < edge:
                w = 0.5 - 0.5 * math.cos(math.pi * i / edge)
            elif i >= n - edge:
                w = 0.5 - 0.5 * math.cos(math.pi * (n - 1 - i) / edge)
            samples.append(int(amp * w * math.sin(2 * math.pi * f * i / rate)))
    samples += [0] * (int(1.5 * rate) - len(samples))
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    return [pcm[i:i + FRAME] for i in range(0, len(pcm), FRAME)]


CHIME = _chime()


class Leveler:
    """Dot -> phone loudness. The dot's voice peaks near half scale (here 0.51; dot-phone-call saw 0.36-0.51)
    and the owner found it a bit quiet. Raise speech toward a steady level, never above +12 dB, never louder
    than it already is in the loud parts, with a soft limiter so peaks do not clip."""

    def __init__(self, target_dbfs: float = -18.0, max_gain_db: float = 12.0, gate_dbfs: float = -50.0):
        self.target = 32767 * 10 ** (target_dbfs / 20)
        self.max_gain = 10 ** (max_gain_db / 20)
        self.gate = 32767 * 10 ** (gate_dbfs / 20)
        self.gain = 1.0

    def process(self, pcm: bytes) -> bytes:
        n = len(pcm) // 2
        if not n:
            return pcm
        x = struct.unpack(f"<{n}h", pcm)
        rms = math.sqrt(sum(v * v for v in x) / n)
        if rms > self.gate:                       # speech: move toward the target; below the gate hold the gain
            want = min(self.max_gain, max(1.0, self.target / rms))
            self.gain = want if want < self.gain else self.gain + (want - self.gain) * 0.05   # fast down, slow up
        g, knee, top = self.gain, 0.8 * 32767, 32767 * 0.98
        out = []
        for v in x:
            y = v * g
            a = abs(y)
            if a > knee:                          # soft limiter above the knee
                y = math.copysign(knee + (top - knee) * math.tanh((a - knee) / (top - knee)), y)
            out.append(int(y))
        return struct.pack(f"<{n}h", *out)


def peak(pcm: bytes) -> int:
    return max(map(abs, struct.unpack(f"<{len(pcm) // 2}h", pcm))) if len(pcm) >= 2 else 0


class Bridge:
    def __init__(self, conn: audiosocket.Connection):
        self.conn = conn
        self.ended = threading.Event()
        self.reason = ""
        self.rx_open = threading.Event()        # phone -> dot flows after this
        self.first_dot_audio = threading.Event()
        self.leveler = Leveler()
        self._chime_on = False
        self._chime_until: float | None = None
        self.stats = {"tx_frames": 0, "rx_frames": 0, "rx_dropped_before_open": 0, "rx_trimmed": 0,
                      "rx_overflow": 0, "rx_queue_max": 0, "dot_active_frames": 0, "phone_active_frames": 0,
                      "dot_peak": 0, "phone_peak": 0, "chime_frames": 0}

    # -- control ------------------------------------------------------------------------
    def chime(self) -> None:
        self._chime_on = True

    def open_rx(self, chime_grace_s: float = 3) -> None:
        """The dot is connected: let the owner's voice through; the chime ends at its first sound or after the grace."""
        self._chime_until = time.monotonic() + chime_grace_s
        self.rx_open.set()

    def _end(self, reason: str) -> None:
        if not self.ended.is_set():
            self.reason = reason
            self.ended.set()

    # -- dot -> phone ---------------------------------------------------------------------
    def _dot_to_phone(self) -> None:
        try:
            src = pulse.Stream(pulse.TX_SOURCE, record=True, name="dot to phone")
        except Exception as e:
            return self._end(f"tx_open_failed:{e}")
        st, loud, i = self.stats, 0, 0
        try:
            while not self.ended.is_set():
                frame = src.read_frame()
                p = peak(frame)
                if p > DOT_ACTIVE:
                    st["dot_active_frames"] += 1
                    st["dot_peak"] = max(st["dot_peak"], p)
                    loud += 1
                    if loud >= 2:
                        self.first_dot_audio.set()
                else:
                    loud = 0
                if self._chime_on:
                    if self.first_dot_audio.is_set() or (self._chime_until and time.monotonic() > self._chime_until):
                        self._chime_on = False
                    else:
                        frame = CHIME[i % len(CHIME)]
                        i += 1
                        st["chime_frames"] += 1
                if not self._chime_on:
                    frame = self.leveler.process(frame)
                if not self.conn.send_audio(frame):
                    return self._end("phone_socket_closed")
                st["tx_frames"] += 1
        except OSError as e:
            self._end(f"tx_error:{e}")
        finally:
            src.close()

    # -- phone -> dot ---------------------------------------------------------------------
    # The socket is drained at once into a bounded queue; a writer feeds Pulse at real time.
    # Trimming acts on that queue (the backlog would otherwise hide in the kernel socket buffer).
    def _phone_to_dot(self) -> None:
        try:
            sink = pulse.Stream(pulse.RX_SINK, record=False, name="phone to dot")
        except Exception as e:
            return self._end(f"rx_open_failed:{e}")
        st, q, cv = self.stats, collections.deque(), threading.Condition()

        def writer():
            primed = False
            try:
                while not self.ended.is_set():
                    with cv:
                        cv.wait_for(lambda: self.ended.is_set() or len(q) >= (1 if primed else PREBUFFER_FRAMES),
                                    timeout=0.2)
                        if self.ended.is_set():
                            return
                        if not q:
                            primed = False          # underrun: build a small cushion again
                            continue
                        primed = True
                        while len(q) > TRIM_ABOVE_FRAMES and peak(q[0]) < QUIET:
                            q.popleft()
                            st["rx_trimmed"] += 1
                        frame = q.popleft()
                        st["rx_queue_max"] = max(st["rx_queue_max"], len(q) + 1)
                    sink.write(frame)               # blocks ~20 ms per frame: the real-time pace
            except OSError as e:
                self._end(f"rx_error:{e}")

        w = threading.Thread(target=writer, daemon=True)
        w.start()
        try:
            for kind, payload in self.conn.read_frames():
                if self.ended.is_set():
                    return
                if kind == audiosocket.KIND_AUDIO and payload:
                    if not self.rx_open.is_set():
                        st["rx_dropped_before_open"] += 1
                        continue
                    st["rx_frames"] += 1
                    p = peak(payload)
                    if p > DOT_ACTIVE:
                        st["phone_active_frames"] += 1
                        st["phone_peak"] = max(st["phone_peak"], p)
                    with cv:
                        if len(q) >= TRIM_ABOVE_FRAMES and p < QUIET:
                            st["rx_trimmed"] += 1       # a backlog of silence never builds up
                            continue
                        q.append(payload)
                        if len(q) > MAX_QUEUE_FRAMES:   # hard bound: lose the oldest, never grow
                            q.popleft()
                            st["rx_overflow"] += 1
                        cv.notify()
                elif kind == audiosocket.KIND_HANGUP:
                    return self._end("phone_hangup")
                elif kind == audiosocket.KIND_ERROR:
                    return self._end("asterisk_error")
            self._end("phone_socket_closed")
        finally:
            self._end(self.reason or "rx_closed")
            with cv:
                cv.notify_all()
            w.join(1)
            sink.close()

    def start(self) -> None:
        for fn in (self._dot_to_phone, self._phone_to_dot):
            threading.Thread(target=fn, daemon=True).start()

    def stop(self, reason: str) -> None:
        self._end(reason)
        self.conn.hangup()
