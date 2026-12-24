"""The optional login check, entirely offline: no Chrome, no SIP and no real user units."""
import threading
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

from agentcall import service
from agentcall import __main__ as cli


class LoginCheck(unittest.TestCase):
    def fake(self, reason="signed_out", ok=False, written=True):
        svc = object.__new__(service.Service)
        svc.lock = threading.Lock()
        svc.call = None
        svc.testing = False
        svc.login_until = None
        svc.page = {"page": False, "active": False}
        svc.health = {"ok": ok, "reason": reason}
        svc._health_written = written
        svc._health_reason = mock.Mock(return_value=reason)
        svc.login = mock.Mock(return_value={"ok": True, "login": "manual window"})
        return svc

    def test_only_confirmed_login_problems_open_manual_window(self):
        for reason in ("signed_out", "browser_check"):
            with self.subTest(reason=reason):
                svc = self.fake(reason)
                with mock.patch.object(service, "desktop_env", return_value={"DISPLAY": ":1"}):
                    self.assertIn("login", svc.login_if_needed())
                svc.login.assert_called_once_with()

    def test_healthy_unknown_and_other_failures_skip(self):
        for reason, ok, written in ((None, True, True), (None, None, False),
                                    ("browser_check", False, False),
                                    ("browser_check", True, True),
                                    ("not_registered", False, True),
                                    ("dot_not_ready", False, True)):
            with self.subTest(reason=reason, ok=ok, written=written):
                svc = self.fake(reason, ok, written)
                self.assertIn("skipped", svc.login_if_needed())
                svc.login.assert_not_called()

    def test_busy_or_existing_sign_in_never_open(self):
        for prop, value in (("call", object()), ("testing", True), ("login_until", 1.0),
                            ("page", {"active": True})):
            with self.subTest(prop=prop):
                svc = self.fake()
                setattr(svc, prop, value)
                self.assertEqual(svc.login_if_needed()["skipped"], "busy")
                svc.login.assert_not_called()

    def test_changed_state_and_headless_skip(self):
        svc = self.fake()
        svc._health_reason.return_value = None
        self.assertEqual(svc.login_if_needed()["skipped"], "sign-in state changed")
        svc.login.assert_not_called()
        svc = self.fake()
        with mock.patch.object(service, "desktop_env", return_value={}):
            self.assertEqual(svc.login_if_needed()["skipped"], "no graphical session")
        svc.login.assert_not_called()

    def test_cli_to_local_socket_uses_conditional_handler(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.sock"
            stop = threading.Event()
            svc = mock.Mock()
            svc.login_if_needed.return_value = {"ok": True, "skipped": "busy"}
            thread = threading.Thread(target=service.serve, args=(svc, path, stop))
            thread.start()
            try:
                for _ in range(100):
                    if path.exists():
                        break
                    time.sleep(.01)
                self.assertTrue(path.exists())
                with mock.patch.object(cli, "SOCKET", path):
                    self.assertEqual(cli.main(["login-if-needed"]), 0)
                svc.login_if_needed.assert_called_once_with()
                svc.login.assert_not_called()
            finally:
                stop.set()
                thread.join(2)
                self.assertFalse(thread.is_alive())

    def test_cli_submits_only_conditional_login(self):
        with mock.patch.object(cli, "ask", return_value={"ok": True, "skipped": "busy"}) as ask:
            self.assertEqual(cli.main(["login-if-needed"]), 0)
        ask.assert_called_once_with({"cmd": "login-if-needed"}, timeout=70)


if __name__ == "__main__":
    unittest.main()
