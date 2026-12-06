"""health in status: why a call could not happen now, without false alarms on a page reload."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentcall import service


class FakeDot:
    def __init__(self, signed=True, alsa=False):
        self.signed, self.alsa = signed, alsa

    def signed_in(self, since=None):
        return self.signed

    def audio_fallback(self):
        return self.alsa


class FakeNoDot:
    pass


def make(page, registered=True, dot=None):
    svc = object.__new__(service.Service)
    svc.login_until, svc.registered, svc.page, svc.call, svc.last = None, registered, page, None, None
    svc.dot = dot or FakeDot()
    svc.notes = []
    svc._load_health()
    return svc


READY = {"page": True, "ready": True}
NOT_READY = {"page": True, "ready": False}


class Health(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "health.json"
        self.patches = [mock.patch.object(service, "STATE", Path(self.tmp.name)),
                        mock.patch.object(service, "Dot", FakeDot), mock.patch.object(service, "NoDot", FakeNoDot)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def twice(self, svc):
        svc._update_health()
        svc._update_health()
        return svc.health

    def test_unknown_until_checked_then_written(self):
        svc = make(READY)
        self.assertIsNone(svc.health["ok"])
        svc._update_health()
        self.assertTrue(svc.health["ok"])
        self.assertEqual(json.loads(self.file.read_text()), svc.health)

    def test_one_bad_check_is_not_an_alarm(self):
        svc = make(READY)
        svc._update_health()
        svc.page = NOT_READY
        svc._update_health()
        self.assertTrue(svc.health["ok"])                        # a page reload, perhaps
        svc._update_health()
        self.assertEqual((svc.health["ok"], svc.health["reason"]), (False, "dot_not_ready"))
        self.assertIn("fix", svc.health)
        self.assertEqual(json.loads(self.file.read_text()), svc.health)
        since = svc.health["since"]
        svc._update_health()
        self.assertEqual(svc.health["since"], since)              # same problem: same incident
        svc.page = {"page": False, "challenge": True}
        svc._update_health()
        self.assertEqual(svc.health["reason"], "browser_check")   # one problem to another: at once
        svc.page = READY
        svc._update_health()
        self.assertTrue(svc.health["ok"])                        # recovery: at once
        self.assertNotIn("reason", svc.health)

    def test_reasons(self):
        for page, registered, dot, reason in (
                ({"page": False, "challenge": True}, True, FakeDot(), "browser_check"),
                ({"page": False}, True, FakeDot(signed=False), "signed_out"),
                ({"page": False}, True, FakeDot(signed=True), "dot_not_ready"),
                ({"error": "CDPError: chrome closed"}, True, FakeDot(), "dot_not_ready"),
                ({"page": True, "ready": False, "active": True}, True, FakeDot(), "dot_call_stuck"),
                (READY, True, FakeDot(alsa=True), "audio_not_isolated"),
                (READY, False, FakeDot(), "not_registered"),
                (READY, True, FakeNoDot(), "no_dot_driver")):
            svc = make(page, registered, dot)
            self.assertEqual(self.twice(svc).get("reason"), reason, (page, registered))
            self.assertEqual(svc.health["fix"], service.Service.HEALTH_FIX[reason])
            self.file.unlink()

    def test_signing_in_counts_at_once(self):
        svc = make(READY)
        svc.login_until = 1.0
        svc._update_health()
        self.assertEqual(svc.health.get("reason"), "signing_in")

    def test_no_check_during_a_call(self):
        svc = make(NOT_READY)
        svc.call = object()
        self.twice(svc)
        self.assertIsNone(svc.health["ok"])

    def test_restart_keeps_an_ongoing_problem(self):
        """One incident, one message: the same problem after a restart keeps its since; a healthy restart clears it."""
        svc = make({"page": False}, dot=FakeDot(signed=False))
        since = self.twice(svc)["since"]
        again = make({"page": False}, dot=FakeDot(signed=False))
        self.assertEqual((again.health["ok"], again.health["since"]), (False, since))   # before any check
        again._update_health()                                     # one check confirms it
        self.assertEqual((again.health["reason"], again.health["since"]), ("signed_out", since))
        healthy = make(READY)
        healthy._update_health()
        self.assertTrue(healthy.health["ok"])
        self.assertTrue(json.loads(self.file.read_text())["ok"])    # no stale alarm left in the file

    def test_status_carries_health(self):
        svc = make(READY)
        svc._update_health()
        self.assertEqual(svc.status()["health"], svc.health)


if __name__ == "__main__":
    unittest.main()
