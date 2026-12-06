"""Asterisk AudioSocket wire protocol (app_audiosocket).

Every frame is: kind (1 byte), payload length (2 bytes, big endian), payload.
Kinds: 0x00 hangup, 0x01 call UUID (16 bytes), 0x03 DTMF digit,
0x10 audio (signed 16-bit little-endian, 8 kHz, mono), 0xff error.
https://docs.asterisk.org/Configuration/Channel-Drivers/AudioSocket/
"""
from __future__ import annotations

import socket
import struct
import threading
import uuid

KIND_HANGUP = 0x00
KIND_UUID = 0x01
KIND_DTMF = 0x03
KIND_AUDIO = 0x10
KIND_ERROR = 0xFF

RATE = 8000
FRAME_BYTES = 320  # 20 ms of 8 kHz s16le mono


def encode(kind: int, payload: bytes = b"") -> bytes:
    return struct.pack(">BH", kind, len(payload)) + payload


class Decoder:
    """Incremental frame decoder."""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf += data
        frames = []
        while len(self._buf) >= 3:
            kind, size = struct.unpack_from(">BH", self._buf)
            if len(self._buf) < 3 + size:
                break
            frames.append((kind, bytes(self._buf[3:3 + size])))
            del self._buf[:3 + size]
        return frames


class Connection:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.call_uuid: str | None = None
        self.closed = threading.Event()
        self._decoder = Decoder()
        self._send_lock = threading.Lock()

    def read_frames(self):
        """Yield (kind, payload) until the call ends. Sets self.call_uuid."""
        try:
            while not self.closed.is_set():
                data = self.sock.recv(4096)
                if not data:
                    return
                for kind, payload in self._decoder.feed(data):
                    if kind == KIND_UUID and len(payload) == 16:
                        self.call_uuid = str(uuid.UUID(bytes=payload))
                    elif kind in (KIND_HANGUP, KIND_ERROR):
                        yield kind, payload
                        return
                    yield kind, payload
        except OSError:
            return
        finally:
            self.closed.set()

    def send_audio(self, pcm: bytes) -> bool:
        if self.closed.is_set():
            return False
        try:
            with self._send_lock:
                self.sock.sendall(encode(KIND_AUDIO, pcm))
            return True
        except OSError:
            self.closed.set()
            return False

    def hangup(self) -> None:
        if not self.closed.is_set():
            try:
                with self._send_lock:
                    self.sock.sendall(encode(KIND_HANGUP))
            except OSError:
                pass
        self.closed.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Server:
    """Listens on 127.0.0.1 for the single AudioSocket connection of one call."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]

    def accept(self, timeout: float) -> Connection | None:
        self._sock.settimeout(timeout)
        try:
            conn, _ = self._sock.accept()
        except (socket.timeout, OSError):
            return None
        conn.settimeout(None)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return Connection(conn)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
