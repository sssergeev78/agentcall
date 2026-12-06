import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentcall import asterisk, audiosocket, journal


class AudioSocketCodec(unittest.TestCase):
    def test_roundtrip_split_frames(self):
        data = audiosocket.encode(audiosocket.KIND_UUID, bytes(range(16))) + audiosocket.encode(0x10, b"\x01\x02" * 160)
        d = audiosocket.Decoder()
        frames = d.feed(data[:7]) + d.feed(data[7:200]) + d.feed(data[200:])
        self.assertEqual([k for k, _ in frames], [audiosocket.KIND_UUID, audiosocket.KIND_AUDIO])
        self.assertEqual(len(frames[1][1]), 320)


class ProvenConfig(unittest.TestCase):
    """The parts that made the 8 answered calls of 24-28 Nov must stay as they were."""
    def test_pjsip_and_dialplan(self):
        t = asterisk.Trunk("000-103", "pw", "100")
        pj = asterisk.pjsip_conf(t, "10.0.0.10")
        for line in ("method=tlsv1_2", "media_encryption=sdes", "media_encryption_optimistic=no", "allow=ulaw",
                     "rtp_symmetric=yes", "force_rport=yes", "media_address=10.0.0.10", "expiration=120",
                     "server_uri=sip:pbx.zadarma.com:5061", "context=agentcall-in", "auth_rejection_permanent=yes",
                     "type=identify", "match=pbx.zadarma.com", "match=185.45.152.0/24"):
            self.assertIn(line, pj)
        self.assertNotIn("external_media_address", pj)                   # no public address: no NAT lines
        pj_nat = asterisk.pjsip_conf(t, "10.0.0.10", public_ip="203.0.113.7")
        for line in ("external_media_address=203.0.113.7", "local_net=192.168.0.0/16"):
            self.assertIn(line, pj_nat)
        self.assertNotIn("external_signaling_address", pj_nat)            # signaling untouched
        dp = asterisk.extensions_conf("100", 55, 1855)
        self.assertNotIn("AudioSocket(", dp)                       # no service port: nothing inbound is answered
        dp_in = asterisk.extensions_conf("100", 55, 1855, inbound_port=9103)
        self.assertIn('=~ "^(([0-9]+-)?100)$"', dp_in)               # only the owner's extension, one whole group
        self.assertIn(f"AudioSocket({asterisk.INBOUND_UUID},127.0.0.1:9103)", dp_in)
        self.assertIn("Dial(PJSIP/100@trunk,55,ib(agentcall-cap^s^1))", dp)
        self.assertIn("Set(CONNECTEDLINE(pres)=unavailable)", dp)
        self.assertIn("Set(TIMEOUT(absolute)=1855)", dp)

    def test_several_owner_devices(self):
        dp = asterisk.extensions_conf(("100", "101"), 55, 1855, inbound_port=9103)
        self.assertIn("Dial(PJSIP/100@trunk&PJSIP/101@trunk,55,ib(agentcall-cap^s^1))", dp)   # all ring at once
        self.assertIn('=~ "^(([0-9]+-)?(100|101))$"', dp)
        t = asterisk.Trunk("x", "y", "100", more_peers=("101", "100"))
        self.assertEqual(t.peers(), ("100", "101"))

    def test_other_provider(self):
        """Any SIP provider: plain UDP without SRTP, its own source networks; no TLS lines, no Zadarma networks."""
        t = asterisk.Trunk("node", "pw", "200", server="sip.example.net", port=5060, transport="udp",
                           media_encryption="no", networks=("198.51.100.0/24",))
        pj = asterisk.pjsip_conf(t, "10.0.0.2")
        for line in ("protocol=udp", "media_encryption=no", "server_uri=sip:sip.example.net:5060",
                     "match=sip.example.net", "match=198.51.100.0/24"):
            self.assertIn(line, pj)
        for line in ("method=tlsv1_2", "ca_list_file", "media_encryption=sdes", "185.45.152.0/24"):
            self.assertNotIn(line, pj)
        self.assertEqual(asterisk.Trunk("a", "b", "1", server="sip.example.net").source_networks(), ())
        with self.assertRaises(ValueError):
            asterisk.Trunk("a", "b", "1", transport="ws")
        with self.assertRaises(ValueError):
            asterisk.Trunk("a", "b", "1", media_encryption="dtls")

    def test_libdir_multiarch(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "usr/lib/aarch64-linux-gnu/asterisk/modules").mkdir(parents=True)
            self.assertEqual(asterisk.libdir(root), root / "usr/lib/aarch64-linux-gnu")
            self.assertIn(str(root / "usr/lib/aarch64-linux-gnu"), asterisk.library_path(root))
            self.assertIn("astmoddir => " + str(root / "usr/lib/aarch64-linux-gnu/asterisk/modules"),
                          asterisk.asterisk_conf(root / "run", root))

    def test_local_timezone(self):
        with mock.patch.dict(os.environ, {"TZ": "Europe/Helsinki"}):
            self.assertEqual(journal.local_timezone(), "Europe/Helsinki")
        with mock.patch.dict(os.environ, {"TZ": "Not/AZone"}):
            self.assertTrue(journal.local_timezone())          # falls through to the system's, else UTC

    def test_modules_cover_dialplan(self):
        mods = set(asterisk.MODULES)
        for m in ("chan_audiosocket", "chan_pjsip", "res_srtp", "func_callerid", "func_timeout", "app_dial",
                  "res_pjsip_outbound_registration", "pbx_config", "app_audiosocket",
                  "app_stack"):   # Dial(...,b(agentcall-cap^s^1)) is a Gosub; without app_stack it is silently skipped
            self.assertIn(m, mods)
        # type=identify does nothing without its module: inbound INVITEs failed 'No matching endpoint found'
        if "type=identify" in asterisk.pjsip_conf(asterisk.Trunk("x", "y", "100"), "127.0.0.1"):
            self.assertIn("res_pjsip_endpoint_identifier_ip", mods)


class Rules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(journal, "LOG", Path(self.tmp.name) / "calls.jsonl")
        self.p.start()
        mock.patch.object(journal, "STATE", Path(self.tmp.name)).start()
        self.rules = {"timezone": "Europe/Helsinki", "quiet_hours": ["22:00", "08:00"],
                      "initiative_per_day": 3, "cooldown_minutes_after_missed": 10}

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def at(self, hh, mm=0):
        return dt.datetime(2026, 12, 5, hh, mm, tzinfo=dt.timezone(dt.timedelta(hours=2)))

    def test_quiet_hours(self):
        self.assertIn("quiet", journal.initiative_refusal(self.rules, self.at(23)))
        self.assertIn("quiet", journal.initiative_refusal(self.rules, self.at(7, 59)))
        self.assertIsNone(journal.initiative_refusal(self.rules, self.at(8)))
        self.assertIsNone(journal.initiative_refusal({**self.rules, "quiet_hours": None}, self.at(3)))

    def call(self, i, minutes_ago, result=None, dialed=True, now=None):
        started = (now - dt.timedelta(minutes=minutes_ago)).isoformat()
        if dialed:
            journal.append({"id": f"c{i}", "phase": "intent", "started": started, "initiative": True})
        if result:
            journal.append({"id": f"c{i}", "phase": "final", "dialed": dialed, "started": started,
                            "initiative": True, "result": result})

    def test_cooldown_and_cap(self):
        now = dt.datetime.now(dt.timezone.utc).replace(hour=12)
        self.call(1, 5, "no_answer", now=now)
        self.assertIn("not answered", journal.initiative_refusal(self.rules, now))
        self.call(2, 4, "answered", now=now)
        self.assertIsNone(journal.initiative_refusal(self.rules, now))
        self.call(3, 3, None, now=now)                     # dialed, outcome unknown: still counts
        self.assertIn("3 initiative", journal.initiative_refusal(self.rules, now))

    def test_attempt_that_never_dialed_does_not_count(self):
        now = dt.datetime.now(dt.timezone.utc).replace(hour=12)
        for i in range(3):
            self.call(i, 2, "dot_not_ready", dialed=False, now=now)
        self.assertIsNone(journal.initiative_refusal(self.rules, now))


class Chime(unittest.TestCase):
    def test_soft_and_framed(self):
        from agentcall import bridge
        self.assertEqual(len(bridge.CHIME), 75)                      # 1.5 s of 20 ms frames
        self.assertTrue(all(len(f) == 320 for f in bridge.CHIME))
        peak = max(bridge.peak(f) for f in bridge.CHIME)
        self.assertTrue(1800 < peak < 2100, peak)                    # about -24 dBFS
        self.assertEqual(bridge.peak(bridge.CHIME[-1]), 0)           # silence between chimes

class RxQueue(unittest.TestCase):
    """A network burst must not become permanent delay toward the dot: the backlog is trimmed in our queue."""

    def test_burst_is_trimmed_not_kept(self):
        import struct as _s, threading as _t, time as _time
        from agentcall import audiosocket, bridge, pulse

        class Sink:
            written = 0
            def __init__(self, *a, **k): pass
            def write(self, pcm): _time.sleep(0.02); Sink.written += 1
            def read_frame(self): _time.sleep(0.02); return bytes(320)
            def close(self): pass

        quiet, loud = bytes(320), _s.pack("<160h", *([4000] * 160))
        frames = [loud] * 50 + [quiet] * 40 + [loud] * 20       # 1 s talk, then a burst of 0.8 s silence + speech

        class Conn:
            closed = _t.Event()
            def read_frames(self):
                for i, f in enumerate(frames):
                    if i < 50:
                        _time.sleep(0.02)                         # steady at first, then everything at once
                    yield audiosocket.KIND_AUDIO, f
                _time.sleep(1.5)
                yield audiosocket.KIND_HANGUP, b""
            def send_audio(self, pcm): return True
            def hangup(self): pass

        with mock.patch.object(pulse, "Stream", Sink):
            b = bridge.Bridge(Conn())
            b.open_rx()
            b.start()
            self.assertTrue(b.ended.wait(10))
        st = b.stats
        self.assertGreater(st["rx_trimmed"], 20, st)               # the silence in the burst was dropped
        self.assertLessEqual(st["rx_queue_max"], bridge.MAX_QUEUE_FRAMES)
        self.assertEqual(st["rx_overflow"], 0, st)                 # speech was not lost


class Loudness(unittest.TestCase):
    def tone(self, amp):
        import math as _m, struct as _s
        return _s.pack("<160h", *[int(amp * _m.sin(2 * _m.pi * 400 * i / 8000)) for i in range(160)])

    def rms(self, pcm):
        import math as _m, struct as _s
        x = _s.unpack(f"<{len(pcm)//2}h", pcm)
        return _m.sqrt(sum(v * v for v in x) / len(x))

    def test_quiet_speech_is_raised_and_peaks_never_clip(self):
        from agentcall import bridge
        lv = bridge.Leveler()
        quiet = self.tone(2000)                              # ~ -24 dBFS rms
        for _ in range(100):                                 # 2 s of speech
            out = lv.process(quiet)
        self.assertGreater(self.rms(out), self.rms(quiet) * 1.8)     # clearly louder (about +6 dB)
        loud = self.tone(32000)
        out = lv.process(loud)
        self.assertLessEqual(bridge.peak(out), 32767)       # limited, not wrapped
        self.assertLess(lv.gain, 1.01)                       # loud speech gets no boost

    def test_silence_is_not_amplified_into_noise(self):
        from agentcall import bridge
        lv = bridge.Leveler()
        hiss = self.tone(30)                                 # below the gate
        for _ in range(50):
            out = lv.process(hiss)
        self.assertLessEqual(bridge.peak(out), 31)


class SignInWindow(unittest.TestCase):
    def test_waits_for_a_fresh_cookie(self):
        import sqlite3 as _sq, time as _t
        from agentcall import dot
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prof = Path(tmp.name)
        (prof / "Default").mkdir()
        db = _sq.connect(prof / "Default/Cookies")
        db.execute("create table cookies (host_key text, name text, creation_utc integer, value text)")
        old = int((_t.time() - 3600 + 11644473600) * 1_000_000)
        db.execute("insert into cookies values ('.chatgpt.com','__Secure-next-auth.session-token',?, 'x')", (old,))
        db.commit()
        d = dot.Dot("https://chatgpt.com/dots/home", "/bin/true", prof, {}, prof)
        self.assertTrue(d.signed_in())                       # signed in long ago
        since = _t.time() - 5
        self.assertFalse(d.signed_in(since=since))           # nothing fresh yet: keep the window open
        fresh = int((_t.time() + 11644473600) * 1_000_000)
        db.execute("insert into cookies values ('.chatgpt.com','cf_clearance',?, 'y')", (fresh,))
        db.commit()
        self.assertFalse(d.signed_in(since=since))           # Cloudflare passed, the owner is still typing their code
        db.execute("insert into cookies values ('.chatgpt.com','__Secure-next-auth.session-token.0',?, 'z')", (fresh,))
        db.commit(); db.close()
        self.assertTrue(d.signed_in(since=since))            # now he is signed in


if __name__ == "__main__":
    unittest.main()
