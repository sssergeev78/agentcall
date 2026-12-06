"""The whole call service against a real Asterisk 20.6, with the phone, the dot and PipeWire faked.

Phone = Local/echo (answers, echoes) or Local/noanswer (rings, never answers).
Dot = a state machine with the same answers as the real page contract.
PipeWire = in-memory streams (the cables are tested on a real host).
"""
import functools
import json
import math
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentcall import asterisk, journal, pulse, service

# A system Asterisk ("/") or one unpacked by ./install.sh (~/.local/share/agentcall/asterisk-root).
ASTERISK_ROOT = Path(os.environ.get("AGENTCALL_TEST_ASTERISK_ROOT", "/"))

PHONES = """
[agentcall-test]
exten => echo,1,Answer()
 same => n,Echo()
exten => noanswer,1,Ringing()
 same => n,Wait(30)
; A caller number with the PBX prefix, as the provider sends it. Set here because a CallerID given to
; Originate is "shrunk" by Asterisk (the hyphen is dropped), which SIP caller numbers are not.
exten => prefixed,1,Set(CALLERID(num)=123456-101)
 same => n,Goto(agentcall-in,s,1)
"""


class FakeStream:
    played: list = []
    loud = False            # the dot speaks only once its voice call is connected

    def __init__(self, device, record, name):
        self.record, self.n = record, 0

    def read_frame(self):
        time.sleep(0.02)
        self.n += 1
        if not FakeStream.loud:
            return bytes(320)
        return b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 1000 * (self.n * 160 + i) / 8000)))
                        for i in range(160))

    def write(self, pcm):
        FakeStream.played.append(pcm)

    def latency_ms(self):
        return 40.0

    def flush(self):
        pass

    def close(self):
        pass


class FakeDot:
    pid = None

    def __init__(self):
        self.active, self.starts, self.ends = False, 0, 0

    def warm(self, timeout=15):
        return {"page": True, "ready": not self.active, "active": self.active}

    def audio_fallback(self):
        return False

    def close_login(self):
        pass

    def state(self, timeout=15):
        return {"page": True, "ready": not self.active, "active": self.active, "connected": self.active}

    def start_voice(self, timeout=35):
        if self.active:
            return "already_active"
        self.starts += 1
        time.sleep(0.5)
        self.active = FakeStream.loud = True
        return "connected"

    def end_voice(self, timeout=3):
        self.ends += 1
        self.active = FakeStream.loud = False
        return True

    def inspect(self):
        return {"buttons": []}

    def close(self):
        pass


@unittest.skipUnless((ASTERISK_ROOT / "usr/sbin/asterisk").exists()
                     and (asterisk.libdir(ASTERISK_ROOT) / "asterisk/modules/chan_audiosocket.so").exists(),
                     "no system Asterisk")
class ServiceOffline(unittest.TestCase):
    def make(self, phone, ring=10, peers="100"):
        tmp = tempfile.TemporaryDirectory(prefix="agentcall-svc-")
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        creds = d / "creds.json"
        creds.write_text(json.dumps({"login": "000-103", "password": "not-a-secret", "peer_extension": peers,
                                     "server": "127.0.0.1", "port": 9}))
        for target, attr in ((journal, "STATE"), (service, "STATE")):
            p = mock.patch.object(target, attr, d)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(journal, "LOG", d / "calls.jsonl"),
                  mock.patch.object(pulse, "Stream", FakeStream),
                  mock.patch.object(pulse, "routes", lambda pid: {}),
                  mock.patch.object(asterisk.PBX, "registered", lambda self: True),   # no Zadarma offline
                  mock.patch.object(asterisk, "PBX", functools.partial(asterisk.PBX, dial=f"Local/{phone}@agentcall-test",
                                                                      extra_dialplan=PHONES))):
            p.start()
            self.addCleanup(p.stop)
        cfg = service.load_config()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            inbound_port = s.getsockname()[1]
        cfg.update(credentials=str(creds), asterisk_root=str(ASTERISK_ROOT), ring_seconds=ring, max_minutes=1, inbound_port=inbound_port)
        cfg["rules"]["quiet_hours"] = None          # the rules have their own tests; these must pass at any hour
        cfg["nat_public_media"] = False             # no STUN from the test box
        svc = service.Service(cfg)
        svc.cables = mock.Mock()
        svc.dot = FakeDot()
        svc.start()
        self.addCleanup(svc.stop)
        FakeStream.played, FakeStream.loud = [], False
        return svc

    def wait_state(self, svc, want, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if svc.status()["state"] == want:
                return True
            time.sleep(0.1)
        return False

    def test_answered_call_then_end(self):
        svc = self.make("echo")
        r = svc.request_call("an important letter", initiative=False)
        self.assertTrue(r["ok"] and r["state"] == "dialing", r)
        self.assertTrue(self.wait_state(svc, "talking"), svc.status())
        again = svc.request_call("once more", initiative=False)
        self.assertTrue(again.get("already"), again)            # never a second dial
        time.sleep(1.5)
        svc.end()
        self.assertTrue(self.wait_state(svc, "idle"))
        last = svc.status()["last_call"]
        self.assertEqual((last["result"], last["end"]), ("answered", "ended_by_request"), last)
        self.assertGreater(last["audio"]["rx_frames"], 20)       # our tone came back through Echo()
        self.assertGreater(last["audio"]["tx_frames"], 20)
        self.assertIn("dot_connect_s", last)
        self.assertTrue(last["phone_hung_up"] and last["dot_hung_up"], last)
        self.assertEqual(svc.dot.starts, 1)
        self.assertEqual([r["phase"] for r in journal.recent()], ["intent", "final"])

    def test_dot_hangs_up_ends_phone(self):
        svc = self.make("echo")
        svc.request_call("", initiative=False)
        self.assertTrue(self.wait_state(svc, "talking"))
        time.sleep(1)
        svc.dot.active = False                                   # the dot ended its side
        self.assertTrue(self.wait_state(svc, "idle"))
        self.assertEqual(svc.status()["last_call"]["end"], "dot_hung_up")
        self.assertNotIn("AudioSocket", svc.pbx.ami.command("core show channels concise"))

    def test_no_answer_hangs_up_dot_and_never_redials(self):
        svc = self.make("noanswer", ring=3)
        svc.request_call("", initiative=True)
        self.assertTrue(self.wait_state(svc, "idle", timeout=30))
        last = svc.status()["last_call"]
        self.assertEqual(last["result"], "no_answer", last)
        self.assertEqual(svc.dot.starts, 0)                       # the dot's voice starts only on answer
        self.assertFalse(svc.dot.active)
        r = svc.request_call("", initiative=True)                 # cooldown after a missed initiative call
        self.assertFalse(r["ok"])
        self.assertIn("not answered", r["refused"])

    def test_dot_fails_to_connect_hangs_up_phone(self):
        svc = self.make("echo")
        svc.dot.start_voice = lambda timeout=35: time.sleep(1) or "connect_timeout"
        svc.request_call("", initiative=False)
        self.assertTrue(self.wait_state(svc, "idle", timeout=30))
        last = svc.status()["last_call"]
        self.assertEqual((last["result"], last["voice"]), ("dot_voice_failed", ["connect_timeout"]), last)
        self.assertTrue(last["phone_hung_up"], last)
        self.assertGreater(last["audio"]["chime_frames"], 0)       # the owner heard the chime, not silence

    def test_client_gone_before_reply_still_one_call(self):
        svc = self.make("echo")
        path, stop = Path(tempfile.mkdtemp(prefix="agentcall-sock-")) / "ctl.sock", threading.Event()
        self.addCleanup(shutil.rmtree, path.parent, True)
        th = threading.Thread(target=service.serve, kwargs=dict(svc=svc, path=path, stop=stop), daemon=True)
        th.start()
        self.addCleanup(lambda: (stop.set(), th.join(3)))
        for _ in range(50):
            if path.exists():
                break
            time.sleep(0.05)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:   # ask for a call and leave at once
            s.connect(str(path))
            s.sendall(b'{"cmd": "call", "reason": "x"}\n')
        self.assertTrue(self.wait_state(svc, "talking"), svc.status())
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:   # the service still answers
            s.connect(str(path))
            s.sendall(b'{"cmd": "status"}\n')
            self.assertEqual(json.loads(s.makefile().readline())["state"], "talking")
        svc.end()
        self.assertTrue(self.wait_state(svc, "idle"))
        self.assertEqual([r["phase"] for r in journal.recent()], ["intent", "final"])

    def owner_dials_dot(self, svc, caller):
        """Like the owner dialing 103 from the Zadarma app: the inbound context runs, Echo() plays the phone."""
        svc.pbx.ami.action("Originate", Channel="Local/103@agentcall-in", Application="Echo",
                           CallerID=f"Owner <{caller}>", Async="true")

    def test_owner_calls_dot(self):
        svc = self.make("echo")
        self.owner_dials_dot(svc, "100")
        self.assertTrue(self.wait_state(svc, "talking"), svc.status())
        self.assertEqual(svc.call.direction, "in")
        time.sleep(1)
        svc.end()
        self.assertTrue(self.wait_state(svc, "idle"))
        last = svc.status()["last_call"]
        self.assertEqual((last["direction"], last["result"], last["end"]), ("in", "answered", "ended_by_request"), last)
        self.assertGreater(last["audio"]["rx_frames"], 20)
        self.assertTrue(last["phone_hung_up"] and last["dot_hung_up"], last)
        self.assertEqual(svc.dot.starts, 1)

    def second_device(self, caller):
        svc = self.make("echo", peers=["100", "101"])
        self.owner_dials_dot(svc, caller)
        return svc

    def test_second_owner_device_calls_the_dot(self):
        """A headset or desk phone as a second owner extension is answered like the first."""
        svc = self.second_device("101")
        self.assertTrue(self.wait_state(svc, "talking"), svc.status())
        svc.end()
        self.assertTrue(self.wait_state(svc, "idle"))

    def test_second_owner_device_with_pbx_prefix(self):
        svc = self.make("echo", peers=["100", "101"])
        svc.pbx.ami.action("Originate", Channel="Local/prefixed@agentcall-test", Application="Echo", Async="true")
        self.assertTrue(self.wait_state(svc, "talking"), svc.status())
        svc.end()
        self.assertTrue(self.wait_state(svc, "idle"))

    def test_third_number_is_still_a_stranger(self):
        svc = self.second_device("102")
        time.sleep(3)
        self.assertEqual(svc.status()["state"], "idle")
        self.assertEqual(svc.dot.starts, 0)

    def test_stranger_is_not_answered(self):
        svc = self.make("echo")
        self.owner_dials_dot(svc, "555")
        time.sleep(3)
        self.assertEqual(svc.status()["state"], "idle")
        self.assertNotIn("last_call", svc.status())
        self.assertEqual(svc.dot.starts, 0)

    def test_owner_calls_without_dot_driver_hears_chime_then_hangup(self):
        from agentcall.dot import NoDot
        svc = self.make("echo")
        svc.dot = NoDot()
        self.owner_dials_dot(svc, "100")
        deadline = time.monotonic() + 20
        while "last_call" not in svc.status() and time.monotonic() < deadline:
            time.sleep(0.2)
        last = svc.status()["last_call"]
        self.assertEqual((last["direction"], last["result"]), ("in", "dot_not_ready"), last)
        self.assertGreater(last["audio"]["chime_frames"], 50)        # ~3 s of chime reached the phone side
        self.assertTrue(last["phone_hung_up"], last)


if __name__ == "__main__":
    unittest.main()
