"""Real Asterisk 20.6, no network: AMI login, AudioSocket originate, DialEnd, audio both ways, hangup.

The phone is replaced by Local/echo (Answer + Echo); everything else is the
production config and code path.
"""
import math
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from agentcall import asterisk, audiosocket

# A system Asterisk ("/") or one unpacked by ./install.sh (~/.local/share/agentcall/asterisk-root).
ASTERISK_ROOT = Path(os.environ.get("AGENTCALL_TEST_ASTERISK_ROOT", "/"))


def tone(n=0, hz=1000):
    return b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * (n * 160 + i) / 8000))) for i in range(160))


@unittest.skipUnless((ASTERISK_ROOT / "usr/sbin/asterisk").exists()
                     and (asterisk.libdir(ASTERISK_ROOT) / "asterisk/modules/chan_audiosocket.so").exists(),
                     "no system Asterisk")
class AsteriskLoopTest(unittest.TestCase):
    def test_call_through_echo(self):
        tmp = tempfile.TemporaryDirectory(prefix="agentcall-test-")
        trunk = asterisk.Trunk(login="000-103", password="not-a-secret", peer_extension="100",
                               server="127.0.0.1", port=9)
        echo = "\n[agentcall-test]\nexten => echo,1,Answer()\n same => n,Echo()\n"
        pbx = asterisk.PBX(ASTERISK_ROOT, Path(tmp.name), trunk, ring_seconds=10, max_seconds=30,
                           dial="Local/echo@agentcall-test", extra_dialplan=echo)
        try:
            pbx.start()
            self.assertFalse(pbx.registered())
            server = audiosocket.Server()
            call_id = str(uuid.uuid4())
            pbx.originate(server.port, call_id)
            conn = server.accept(timeout=10)
            self.assertIsNotNone(conn, "AudioSocket did not connect")
            got, stop = [], threading.Event()

            def send():
                n = 0
                while not stop.is_set() and conn.send_audio(tone(n)):
                    n += 1
                    time.sleep(0.02)
            threading.Thread(target=send, daemon=True).start()

            def recv():
                for kind, payload in conn.read_frames():
                    if kind == audiosocket.KIND_AUDIO:
                        got.append(payload)
            rt = threading.Thread(target=recv, daemon=True)
            rt.start()
            self.assertEqual(pbx.wait_answer(call_id, timeout=15), "answered")
            time.sleep(1.5)
            self.assertEqual(conn.call_uuid, call_id)
            loud = [f for f in got if max(abs(v) for v in struct.unpack(f"<{len(f)//2}h", f)) > 2000]
            self.assertGreater(len(loud), 20, f"echo frames {len(got)}, loud {len(loud)}")
            pbx.hangup_call(call_id)
            rt.join(timeout=5)
            self.assertFalse(rt.is_alive(), "call did not end after hangup")
            stop.set()
            conn.hangup()
            server.close()
            self.assertNotIn(call_id, pbx.ami.command("core show channels concise"))
        finally:
            pbx.stop()
            tmp.cleanup()
        self.assertIsNotNone(pbx.proc.poll(), "asterisk still running")


if __name__ == "__main__":
    unittest.main()
