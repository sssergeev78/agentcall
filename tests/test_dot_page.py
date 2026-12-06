"""The dot page contract against a local fixture in a real Chromium (no network, no account)."""
import functools
import http.server
import os
import tempfile
import threading
import unittest
from pathlib import Path

from agentcall.dot import find_chrome
from agentcall import dot

CHROME = os.environ.get("AGENTCALL_TEST_CHROME") or find_chrome() or ""
FIXTURE = Path(__file__).parent / "fixture"


@unittest.skipUnless(os.path.exists(CHROME), "no Chromium for the page test")
class DotPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        handler = functools.partial(Quiet, directory=str(FIXTURE))
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        dot.CHROME_FLAGS = dot.CHROME_FLAGS + ["--headless=new", "--no-sandbox", "--use-fake-device-for-media-stream"]
        url = f"http://127.0.0.1:{cls.httpd.server_port}/dots/dot.html"
        cls.d = dot.Dot(url, CHROME, Path(cls.tmp.name) / "profile", dict(os.environ), Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls.d.close()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def test_call_cycle(self):
        s = self.d.warm(timeout=20)
        self.assertTrue(s.get("page") and s.get("ready"), s)
        self.assertFalse(s.get("active"))
        self.assertEqual(self.d.start_voice(timeout=10), "connected")
        s = self.d.state()
        self.assertTrue(s["active"] and s["connected"], s)
        self.assertEqual(self.d.start_voice(), "already_active")   # never a second click
        labels = {b["label"] for b in self.d.inspect()["buttons"]}
        self.assertIn("Hang up", labels)
        self.assertTrue(self.d.end_voice())
        s = self.d.state()
        self.assertTrue(s["ready"] and not s["active"], s)
        self.assertIsNotNone(self.d.pid)

    def test_launch_with_high_fd_numbers(self):
        """A service that has run for hours gets pipe fds >= 10; Chrome must still start (dash failed here)."""
        held = [os.open(os.devnull, os.O_RDONLY) for _ in range(20)]
        try:
            d = dot.Dot(self.d.url, CHROME, Path(self.tmp.name) / "profile2", dict(os.environ), Path(self.tmp.name))
            try:
                s = d.warm(timeout=20)
                self.assertTrue(s.get("page") and s.get("ready"), s)
            finally:
                d.close()
        finally:
            for fd in held:
                os.close(fd)

    def test_discover_learns_controls(self):
        d = self.d
        d.warm(timeout=20)
        if d.state().get("active"):
            d.end_voice()
        r = d.discover_call(wait=2.5)
        self.assertTrue(r["ok"], r)
        self.assertIn("Hang up", r["appeared"])
        self.assertIn("Move call controls", r["timer_controls"])
        self.assertEqual(r["hangup_guess"], ["Hang up"])
        self.assertTrue(r["pressed_hangup"] and r["start_back"], r)

    def test_cloudflare_interstitial_is_named(self):
        self.d.warm(timeout=20)
        self.d.chrome.evaluate(self.d.session, "document.title = 'Just a moment...'")
        s = self.d.state()
        self.assertTrue(s.get("challenge") and not s.get("ready"), s)
        self.d.chrome.evaluate(self.d.session, "document.title = 'fake dot'")


if __name__ == "__main__":
    unittest.main()
