"""Chrome DevTools Protocol over --remote-debugging-pipe (no TCP port).

Chrome reads commands on fd 3 and writes replies/events on fd 4; every
message is one JSON object terminated by a NUL byte.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading


class CDPError(RuntimeError):
    pass


class Chrome:
    def __init__(self, binary: str, args: list[str], env: dict, log_path: str):
        cmd_r, cmd_w = os.pipe()      # we write -> Chrome fd 3
        ev_r, ev_w = os.pipe()        # Chrome fd 4 -> we read
        log = open(log_path, "ab")
        # The shell only moves the two pipe ends to fd 3/4 and execs Chrome. bash, not sh: dash accepts
        # only one-digit fds in redirections, and a long-running service gets pipe fds of 10 and more.
        self.proc = subprocess.Popen(
            ["/bin/bash", "-c", 'exec "$0" "$@" 3<&"$CDP_R" 4>&"$CDP_W"', binary, "--remote-debugging-pipe", *args],
            env=dict(env, CDP_R=str(cmd_r), CDP_W=str(ev_w)), pass_fds=(cmd_r, ev_w),
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        os.close(cmd_r)
        os.close(ev_w)
        log.close()
        self._w = os.fdopen(cmd_w, "wb", buffering=0)
        self._r = os.fdopen(ev_r, "rb", buffering=0)
        self._lock = threading.Lock()
        self._n = 0
        self._waiting: dict[int, queue.Queue] = {}
        self.events: queue.Queue = queue.Queue()
        self.closed = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        buf = b""
        try:
            while True:
                chunk = self._r.read(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\0" in buf:
                    raw, buf = buf.split(b"\0", 1)
                    msg = json.loads(raw)
                    q = self._waiting.pop(msg.get("id"), None) if "id" in msg else None
                    if q:
                        q.put(msg)
                    elif self.events.qsize() < 1000:      # nobody reads events today; keep them bounded
                        self.events.put(msg)
        except (OSError, ValueError):
            pass
        self.closed.set()
        for q in list(self._waiting.values()):
            q.put({"error": {"message": "chrome closed"}})

    def send(self, method: str, params: dict | None = None, session: str | None = None, timeout: float = 15) -> dict:
        if self.closed.is_set():
            raise CDPError("chrome is not running")
        with self._lock:
            self._n += 1
            mid = self._n
            q: queue.Queue = queue.Queue()
            self._waiting[mid] = q
            msg = {"id": mid, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            self._w.write(json.dumps(msg).encode() + b"\0")
        try:
            reply = q.get(timeout=timeout)
        except queue.Empty:
            self._waiting.pop(mid, None)
            raise CDPError(f"{method}: timeout")
        if "error" in reply:
            raise CDPError(f"{method}: {reply['error'].get('message')}")
        return reply.get("result", {})

    def evaluate(self, session: str, expression: str, gesture: bool = False, timeout: float = 15):
        r = self.send("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                           "awaitPromise": True, "userGesture": gesture}, session, timeout)
        if "exceptionDetails" in r:
            raise CDPError(f"page error: {r['exceptionDetails'].get('text')}")
        return r.get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.send("Browser.close", timeout=5)
        except CDPError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        for f in (self._w, self._r):
            try:
                f.close()
            except OSError:
                pass
