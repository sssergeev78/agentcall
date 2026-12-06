"""Call audio on PipeWire: two virtual cables and 8 kHz s16 mono I/O.

    phone ──AudioSocket──▶ bridge ──▶ agentcall_rx ═cable═▶ agentcall_rx_src ──▶ dot microphone
    dot speaker ──▶ agentcall_tx ═cable═▶ agentcall_tx_src ──▶ bridge ──AudioSocket──▶ phone

The cables are pw-loopback processes that live exactly as long as the call
(the idea of two independent buses comes from mac-voice-bridge and
dot-phone-call). The dot's browser is pointed at the cables with
PULSE_SINK/PULSE_SOURCE, and as a fallback its streams are retargeted with
pw-metadata target.object. The owner's default devices are never changed.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time

RATE = 8000
FRAME_BYTES = 320           # 20 ms of s16le mono at 8 kHz

TX_SINK, TX_SOURCE = "agentcall_tx", "agentcall_tx_src"   # dot -> phone
RX_SINK, RX_SOURCE = "agentcall_rx", "agentcall_rx_src"   # phone -> dot


def _env() -> dict:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


def _dump() -> list[dict]:
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, env=_env(), timeout=10).stdout
    return json.loads(out or "[]")


def _props(obj: dict) -> dict:
    return (obj.get("info") or {}).get("props") or {}


def node_names() -> set[str]:
    return {_props(o).get("node.name") for o in _dump() if o.get("type") == "PipeWire:Interface:Node"}


def default_sink() -> str | None:
    out = subprocess.run(["pw-metadata", "-n", "default", "0", "default.audio.sink"],
                         capture_output=True, text=True, env=_env(), timeout=5).stdout
    if "value:'" not in out:
        return None
    try:
        return json.loads(out.split("value:'", 1)[1].split("'", 1)[0]).get("name")
    except ValueError:
        return None


class Cables:
    """Two mono loopbacks: a sink you play into and a source you record from."""

    def __init__(self):
        self.procs: list[subprocess.Popen] = []

    def _cable(self, sink: str, source: str, what: str) -> subprocess.Popen:
        common = "audio.position=[ MONO ] priority.session=1 priority.driver=1 node.virtual=true"
        return subprocess.Popen(
            ["pw-loopback", "-n", f"{sink}-loop", "-c", "1", "-m", "[ MONO ]", "-l", "20",
             "--capture-props", f'media.class=Audio/Sink node.name={sink} node.description="agentcall {what} in" {common}',
             "--playback-props", f'media.class=Audio/Source node.name={source} node.description="agentcall {what} out" {common}'],
            env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)

    def start(self, timeout: float = 5) -> None:
        self.procs = [self._cable(TX_SINK, TX_SOURCE, "dot voice"), self._cable(RX_SINK, RX_SOURCE, "phone voice")]
        want = {TX_SINK, TX_SOURCE, RX_SINK, RX_SOURCE}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if want <= node_names():
                break
            time.sleep(0.1)
        else:
            self.stop()
            raise RuntimeError("PipeWire cables did not appear")
        # dot-phone-call refuses MAC_DEFAULT_OUTPUT_IS_BLACKHOLE: same idea here.
        if default_sink() in want:
            self.stop()
            raise RuntimeError("the desktop default output switched to a call cable")

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs = []


def browser_env(env: dict | None = None) -> dict:
    """Environment for the dot's browser: its default speaker and mic are the cables."""
    env = dict(env if env is not None else _env())
    env["PULSE_SINK"] = TX_SINK
    env["PULSE_SOURCE"] = RX_SOURCE
    return env


def _descendants(root: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat") as f:
                    ppid = int(f.read().rsplit(")", 1)[1].split()[1])
                children.setdefault(ppid, []).append(int(entry))
            except (OSError, ValueError, IndexError):
                pass
    seen, todo = {root}, [root]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in seen:
                seen.add(c)
                todo.append(c)
    return seen


def routes(root_pid: int) -> dict:
    """Read-only: where the audio streams of a process tree are linked (node names).

    Nothing is moved: the dot's Chrome is started with PULSE_SINK/PULSE_SOURCE,
    and writing target.object into the session metadata could be remembered by
    WirePlumber for every 'Google Chrome', the owner's own included.
    """
    pids = _descendants(root_pid)
    objs = _dump()
    nodes = {o["id"]: _props(o) for o in objs if o.get("type") == "PipeWire:Interface:Node"}
    clients = {o["id"] for o in objs if o.get("type") == "PipeWire:Interface:Client"
               and str(_props(o).get("application.process.id", "")).isdigit()
               and int(_props(o)["application.process.id"]) in pids}

    def mine(pr: dict) -> bool:
        pid = str(pr.get("application.process.id", ""))
        return pr.get("client.id") in clients or (pid.isdigit() and int(pid) in pids)

    out: dict[str, set] = {"output_to": set(), "input_from": set()}
    for o in objs:
        if o.get("type") != "PipeWire:Interface:Link":
            continue
        info = o.get("info") or {}
        src, dst = info.get("output-node-id"), info.get("input-node-id")
        if src in nodes and nodes[src].get("media.class") == "Stream/Output/Audio" and mine(nodes[src]):
            out["output_to"].add(nodes.get(dst, {}).get("node.name", str(dst)))
        if dst in nodes and nodes[dst].get("media.class") == "Stream/Input/Audio" and mine(nodes[dst]):
            out["input_from"].add(nodes.get(src, {}).get("node.name", str(src)))
    return {k: sorted(v) for k, v in out.items()}


# ---- libpulse-simple (blocking s16le 8 kHz mono) -------------------------------------------

class _SampleSpec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]


class _BufferAttr(ctypes.Structure):
    _fields_ = [("maxlength", ctypes.c_uint32), ("tlength", ctypes.c_uint32), ("prebuf", ctypes.c_uint32),
                ("minreq", ctypes.c_uint32), ("fragsize", ctypes.c_uint32)]


_PA_SAMPLE_S16LE, _PLAYBACK, _RECORD, _NONE = 3, 1, 2, 0xFFFFFFFF
_lib = None


def _pa():
    global _lib
    if _lib is None:
        _lib = ctypes.CDLL("libpulse-simple.so.0")
        _lib.pa_simple_new.restype = ctypes.c_void_p
        _lib.pa_simple_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                                       ctypes.c_char_p, ctypes.POINTER(_SampleSpec), ctypes.c_void_p,
                                       ctypes.POINTER(_BufferAttr), ctypes.POINTER(ctypes.c_int)]
        for name in ("pa_simple_read", "pa_simple_write"):
            fn = getattr(_lib, name)
            fn.restype = ctypes.c_int
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
        _lib.pa_simple_get_latency.restype = ctypes.c_uint64
        _lib.pa_simple_get_latency.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        _lib.pa_simple_flush.restype = ctypes.c_int
        _lib.pa_simple_flush.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        _lib.pa_simple_free.restype = None
        _lib.pa_simple_free.argtypes = [ctypes.c_void_p]
    return _lib


class Stream:
    """One blocking pa_simple stream bound to a named device."""

    def __init__(self, device: str, record: bool, name: str):
        os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        spec = _SampleSpec(_PA_SAMPLE_S16LE, RATE, 1)
        if record:   # deliver every 20 ms
            attr = _BufferAttr(_NONE, _NONE, _NONE, _NONE, FRAME_BYTES)
        else:        # keep about 60 ms queued, start after one frame
            attr = _BufferAttr(_NONE, FRAME_BYTES * 3, FRAME_BYTES, FRAME_BYTES, _NONE)
        err = ctypes.c_int(0)
        self._s = _pa().pa_simple_new(None, b"agentcall", _RECORD if record else _PLAYBACK, device.encode(),
                                      name.encode(), ctypes.byref(spec), None, ctypes.byref(attr), ctypes.byref(err))
        if not self._s:
            raise RuntimeError(f"pa_simple_new({device}) failed: {err.value}")
        self._buf = ctypes.create_string_buffer(FRAME_BYTES)

    def read_frame(self) -> bytes:
        err = ctypes.c_int(0)
        if _pa().pa_simple_read(self._s, self._buf, FRAME_BYTES, ctypes.byref(err)) < 0:
            raise OSError(f"pa_simple_read: {err.value}")
        return self._buf.raw

    def write(self, pcm: bytes) -> None:
        err = ctypes.c_int(0)
        if _pa().pa_simple_write(self._s, pcm, len(pcm), ctypes.byref(err)) < 0:
            raise OSError(f"pa_simple_write: {err.value}")

    def latency_ms(self) -> float:
        err = ctypes.c_int(0)
        return _pa().pa_simple_get_latency(self._s, ctypes.byref(err)) / 1000.0

    def flush(self) -> None:
        err = ctypes.c_int(0)
        _pa().pa_simple_flush(self._s, ctypes.byref(err))

    def close(self) -> None:
        if self._s:
            _pa().pa_simple_free(self._s)
            self._s = None
