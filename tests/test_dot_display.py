"""The dot's Chrome on an invisible X server (Xvfb), not headless and not on the owner's screen."""
import functools
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agentcall.dot import find_chrome
from agentcall import dot

CHROME = os.environ.get("AGENTCALL_TEST_CHROME") or find_chrome() or ""
FIXTURE = Path(__file__).parent / "fixture"


@unittest.skipUnless(os.path.exists(CHROME) and shutil.which("Xvfb"), "needs Chromium and Xvfb")
class DotOnVirtualDisplay(unittest.TestCase):
    def test_page_contract_on_xvfb(self):
        disp = ":91"
        xvfb = subprocess.Popen(["Xvfb", disp, "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (xvfb.terminate(), xvfb.wait(5)))
        for _ in range(50):
            if Path(f"/tmp/.X11-unix/X{disp[1:]}").exists():
                break
            time.sleep(0.1)

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(FIXTURE)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        flags = dot.CHROME_FLAGS
        dot.CHROME_FLAGS = [f for f in flags if not f.startswith("--headless")] + ["--no-sandbox",
                                                                                  "--use-fake-device-for-media-stream"]
        self.addCleanup(setattr, dot, "CHROME_FLAGS", flags)
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        d = dot.Dot(f"http://127.0.0.1:{httpd.server_port}/dots/dot.html", CHROME, Path(tmp.name) / "p",
                    {**env, "DISPLAY": ":0-not-used"}, Path(tmp.name), display=disp)
        self.addCleanup(d.close)
        s = d.warm(timeout=20)
        self.assertTrue(s.get("page") and s.get("ready"), s)
        with open(f"/proc/{d.pid}/environ", "rb") as f:
            self.assertIn(f"DISPLAY={disp}".encode(), f.read().split(b"\0"))   # the automated Chrome is on Xvfb
        self.assertEqual(d.start_voice(timeout=10), "connected")
        self.assertTrue(d.end_voice())
        self.assertEqual(d._env(visible=True)["DISPLAY"], ":0-not-used")          # sign-in goes to the real screen


if __name__ == "__main__":
    unittest.main()
