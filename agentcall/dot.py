"""The dot's own voice: a dedicated Chrome profile with a warm chatgpt.com/dots tab.

The page contract is copied from devhims/dot-phone-call (MIT),
chrome-extension/content.js: exact aria-labels 'Start call', 'Hang up' and
'Move call controls'; visible = getClientRects().length > 0; connected =
'Hang up' visible AND the call widget shows a running mm:ss timer. Buttons
are found in the DOM by label, never on screen. Chrome runs with an English
locale so the labels match; other label sets can be added in the config.

One warm tab is kept between calls (every failed nightly call in
dot-phone-call's VALIDATION.md started in a fresh tab).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .cdp import CDPError, Chrome

# Exact labels seen in working projects: dot-phone-call ('Start call', 'Hang up', 'Move call controls')
# and dots-bridge-kit ('Call your dot', 'End call', 'End voice call').
# ru labels: read from a Russian dot page with `agent-call discover` on 2026-12-05.
DEFAULT_LABELS = {"start": ["Start call", "Call your dot", "Начать звонок"],
                  "hangup": ["Hang up", "End call", "End voice call", "Повесьте трубку"],
                  "widget": ["Move call controls", "Переместить элементы управления вызовом"]}

_FIND = r"""
const L = %s;
const visible = e => !!e && e.getClientRects().length > 0;
const find = names => [...document.querySelectorAll('button[aria-label], [role="button"][aria-label]')]
  .find(e => names.includes(e.getAttribute('aria-label')) && visible(e));
"""

STATE_JS = r"""(() => {%s
  // Cloudflare's interstitial keeps the dot URL but shows "Just a moment..." instead of the app.
  if (/^just a moment/i.test(document.title || '')) return {page: false, challenge: true, url: location.href};
  if (!location.pathname.startsWith('/dots/')) return {page: false, url: location.href};
  const start = find(L.start), hangup = find(L.hangup), move = find(L.widget);
  return {page: true, url: location.href, ready: !!start && !start.disabled, active: !!hangup,
          connected: !!hangup && !!move && /(?:^|\D)\d{1,3}\s*:\s*[0-5]\d(?!\d)/.test(move.textContent || '')};
})()"""

CLICK_JS = r"""(() => {%s
  const b = find(L[%s]);
  if (!b || b.disabled) return false;
  b.scrollIntoView({block: 'center'});
  b.click();
  return true;
})()"""

INSPECT_JS = r"""(() => {
  const vis = e => e.getClientRects().length > 0;
  return {
    title: document.title,
    headings: [...document.querySelectorAll('h1, h2, h3')].filter(vis).map(e => e.textContent.trim().slice(0, 60)).slice(0, 6),
    inputs: [...document.querySelectorAll('input, textarea, [contenteditable="true"]')].filter(vis)
      .map(e => e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.tagName).slice(0, 6),
    buttons: [...document.querySelectorAll('button, [role="button"]')].filter(vis)
      .map(e => ({label: e.getAttribute('aria-label'), text: (e.textContent || '').trim().slice(0, 40), disabled: !!e.disabled}))
      .filter(e => e.label || e.text),
  };
})()"""

CHROME_FLAGS = [
    "--no-first-run", "--no-default-browser-check",
    "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows", "--autoplay-policy=no-user-gesture-required",
    "--disable-features=Translate,MediaRouter,CalculateNativeWinOcclusion",
    "--disable-gpu",   # no GPU on the home server: software GL spun one core at 100% on an idle tab
    # Cookies must not depend on the desktop keyring: after a reboot the service starts before the GNOME
    # session, the keyring is not there, and the sign-in was lost (2026-12-06). Same store for both windows.
    "--password-store=basic",
    # Chrome's translator ignored --disable-features=Translate and sent the dot's page to Google (2026-12-05);
    # its rewriting of the page also breaks React apps. Its hosts do not resolve for this Chrome.
    "--host-resolver-rules=MAP translate.googleapis.com ~NOTFOUND, MAP translate-pa.googleapis.com ~NOTFOUND",
    "--class=agentcall-dot", "--window-size=1100,900",
]


CHROME_CANDIDATES = ("/opt/google/chrome/chrome", "google-chrome-stable", "google-chrome", "chromium", "chromium-browser")


def find_chrome() -> str | None:
    """The real Chrome binary (not a wrapper script when it can be found), else the first Chromium on PATH."""
    for name in CHROME_CANDIDATES:
        path = name if os.path.isabs(name) else shutil.which(name)
        if path and os.path.exists(path):
            real = os.path.realpath(path)
            sibling = os.path.join(os.path.dirname(real), "chrome")    # /usr/bin/google-chrome -> /opt/google/chrome/chrome
            return sibling if os.path.basename(real) != "chrome" and os.access(sibling, os.X_OK) else path
    return None


# Language code -> the usual country, where it is not simply the code in capitals (de -> de_DE).
_LOCALE_COUNTRY = {"en": "US", "uk": "UA", "ja": "JP", "zh": "CN", "pt": "BR", "ko": "KR", "cs": "CZ", "sv": "SE",
                   "da": "DK", "el": "GR", "he": "IL", "hi": "IN", "vi": "VN", "ar": "EG", "fa": "IR", "ka": "GE",
                   "kk": "KZ", "be": "BY", "et": "EE", "sl": "SI", "nb": "NO", "ms": "MY", "sq": "AL", "hy": "AM"}


def chrome_locale(code: str) -> tuple[str, str]:
    """('ru_RU:ru', 'ru_RU.UTF-8') for 'ru'; a full locale such as 'pt_PT' is kept as given."""
    code = (code or "en").split(".")[0].replace("-", "_")          # pt-BR (as ChatGPT names it) -> pt_BR
    if "_" in code:
        lang, country = code.split("_", 1)
        lang = lang.lower()
        full = f"{lang}_{country.upper()}"
    else:
        lang = code.lower()
        full = f"{lang}_{_LOCALE_COUNTRY.get(lang, lang.upper())}"
    return f"{full}:{lang}", f"{full}.UTF-8"


def desktop_env() -> dict:
    """DISPLAY/XAUTHORITY/WAYLAND/DBUS of the logged-in GNOME session, if ours lacks them."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    wanted = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
    if all(k in env for k in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS")):
        return env
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if Path(f"/proc/{pid}/comm").read_text().strip() != "gnome-shell" or os.stat(f"/proc/{pid}").st_uid != os.getuid():
                continue
            for item in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                k, _, v = item.decode(errors="replace").partition("=")
                if k in wanted and k not in env:
                    env[k] = v
            break
        except OSError:
            continue
    return env


class Dot:
    def __init__(self, url: str, chrome: str, profile: Path, env, log_dir: Path, labels: dict | None = None,
                 display: str | None = None, ui_language: str = "en"):
        self.url = url
        self.origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        self.chrome_bin = chrome
        self.profile = profile
        self.env_factory = env if callable(env) else (lambda: dict(env))   # recomputed at every launch
        self.display = display              # e.g. ":77", an invisible X server; None = the owner's desktop
        self.ui_language = ui_language      # match the ChatGPT account's language, or Chrome offers to translate
        self.login_proc: subprocess.Popen | None = None
        self._log_mark = 0
        self.log_dir = log_dir
        self.labels = json.dumps({**DEFAULT_LABELS, **(labels or {})})
        self.chrome: Chrome | None = None
        self.session: str | None = None
        self.target: str | None = None

    # -- browser and tab --------------------------------------------------------------
    @property
    def pid(self) -> int | None:
        return self.chrome.proc.pid if self.chrome and not self.chrome.closed.is_set() else None

    def _env(self, visible: bool = False) -> dict:
        """Chrome's environment. The automated tab runs on the invisible display when one is configured;
        only the one-time sign-in window (visible=True) uses the owner's desktop."""
        env = self.env_factory()
        if self.display and not visible:
            env = {k: v for k, v in env.items() if k not in ("XAUTHORITY", "WAYLAND_DISPLAY")}
            env["DISPLAY"] = self.display
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY") or any(f.startswith("--headless") for f in CHROME_FLAGS)):
            raise CDPError("no desktop session for the dot's window")
        # On Linux Chrome ignores --lang: its UI and Accept-Language follow LANGUAGE/LANG. They must match the
        # account's language: a Russian page in an English Chrome got machine-translated mid-call.
        language, lang = chrome_locale(self.ui_language)
        return {**env, "LANGUAGE": language, "LANG": lang}

    @property
    def log_path(self) -> Path:
        return self.log_dir / "chrome.log"

    def _no_translate(self) -> None:
        """Chrome's built-in translator sent a Russian dot page to translate-pa.googleapis.com on 2026-12-05,
        although --disable-features=Translate was set. Turn it off in the profile itself."""
        p = self.profile / "Default" / "Preferences"
        try:
            prefs = json.loads(p.read_text()) if p.exists() else {}
        except ValueError:
            return
        if prefs.get("translate", {}).get("enabled") is False:
            return
        prefs.setdefault("translate", {})["enabled"] = False
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        p.write_text(json.dumps(prefs))

    def _launch(self) -> None:
        if self.login_proc and self.login_proc.poll() is None:
            raise CDPError("sign-in window is open")
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._no_translate()
        env = self._env()
        self._log_mark = self.log_path.stat().st_size if self.log_path.exists() else 0
        self.chrome = Chrome(self.chrome_bin, [f"--user-data-dir={self.profile}", *CHROME_FLAGS],
                             env, str(self.log_path))
        self.chrome.send("Browser.getVersion", timeout=30)
        self.session = self.target = None
        try:   # the microphone only: grantPermissions would deny every other permission of the site
            self.chrome.send("Browser.setPermission", {"origin": self.origin, "permission": {"name": "microphone"},
                                                       "setting": "granted"})
        except CDPError:
            pass

    def audio_fallback(self) -> bool:
        """Chrome gave up on PulseAudio and went to ALSA: it could reach the real mic and speakers."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self._log_mark)
                return b"Falling back to ALSA" in f.read()
        except OSError:
            return False

    # -- one-time sign-in, without automation ---------------------------------------------
    def signed_in(self, since: float | None = None) -> bool:
        """A chatgpt.com session cookie exists; with `since` (unix time), one created after it. A Cloudflare pass
        alone is not a sign-in: the window once closed while the owner was still typing their code.
        Names and times only; values are never read."""
        query = ("select count(*) from cookies where host_key like '%chatgpt.com' and "
                 "name like '__Secure-next-auth.session-token%'")
        if since:
            query += f" and creation_utc > {int((since + 11644473600) * 1_000_000)}"   # Chrome time: µs since 1601
        for p in (self.profile / "Default/Cookies", self.profile / "Default/Network/Cookies"):
            if not p.exists():
                continue
            with tempfile.TemporaryDirectory() as tmp:
                shutil.copy(p, Path(tmp) / "c")
                db = sqlite3.connect(Path(tmp) / "c")
                try:
                    n = db.execute(query).fetchone()[0]
                finally:
                    db.close()
                if n:
                    return True
        return False

    def open_login(self) -> None:
        """Close the automated window and open the same profile as a plain Chrome window for the owner to sign in.
        Sign-in pages may refuse a browser under automation (navigator.webdriver)."""
        self.close()
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._no_translate()
        with open(self.log_path, "ab") as log:
            self.login_proc = subprocess.Popen(
                [self.chrome_bin, f"--user-data-dir={self.profile}", *CHROME_FLAGS, self.url],
                env=self._env(visible=True), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)

    def close_login(self) -> None:
        p, self.login_proc = self.login_proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)

    def _attach(self) -> None:
        targets = self.chrome.send("Target.getTargets")["targetInfos"]
        pages = [t for t in targets if t["type"] == "page"]
        mine = [t for t in pages if t["url"].startswith(self.origin + "/dots/")]
        if mine:
            self.target = mine[0]["targetId"]
        elif pages:
            self.target = pages[0]["targetId"]
        else:
            self.target = self.chrome.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session = self.chrome.send("Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
        if not (mine and mine[0]["url"].startswith(self.url.split("#")[0].rstrip("/"))):
            self.chrome.send("Page.navigate", {"url": self.url}, self.session)

    def warm(self, timeout: float = 15) -> dict:
        """Make sure Chrome runs and the dot tab is loaded. Returns the page state."""
        if self.pid is None:
            self._launch()
        if self.session is None:
            self._attach()
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            try:
                last = self.state()
            except CDPError as e:
                if "target" in str(e).lower() or "session" in str(e).lower():
                    self.session = None
                    self._attach()
                last = {"error": str(e)}
            if last.get("page") and (last.get("ready") or last.get("active")):
                return last
            time.sleep(0.5)
        return last

    # -- the page contract --------------------------------------------------------------
    def state(self, timeout: float = 15) -> dict:
        return self.chrome.evaluate(self.session, STATE_JS % (_FIND % self.labels), timeout=timeout) or {}

    def inspect(self) -> dict:
        return self.chrome.evaluate(self.session, INSPECT_JS) or {}

    def _click(self, which: str) -> bool:
        return bool(self.chrome.evaluate(self.session, CLICK_JS % (_FIND % self.labels, json.dumps(which)), gesture=True))

    def start_voice(self, timeout: float = 35) -> str:
        """Press 'Start call' and wait for 'Hang up' (startup race rule from dot-phone-call)."""
        s = self.state()
        if s.get("active"):
            return "already_active"
        if not s.get("ready"):
            return "start_unavailable"
        if not self._click("start"):
            return "start_unavailable"
        deadline = time.monotonic() + timeout
        seen_active = False
        while time.monotonic() < deadline:
            s = self.state()
            if s.get("connected"):
                return "connected"
            if s.get("active"):
                seen_active = True
            elif seen_active:
                return "ended_before_connect"
            time.sleep(0.25)
        return "connect_timeout"

    def end_voice(self, timeout: float = 3) -> bool:
        try:
            if not self.state().get("active"):
                return True
            self._click("hangup")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not self.state().get("active"):
                    return True
                time.sleep(0.25)
        except CDPError:
            pass
        return False

    # -- one-off: learn the call controls' labels of this account's language -----------------
    _LABELS_JS = r"""(() => [...document.querySelectorAll('[aria-label]')].filter(e => e.getClientRects().length > 0)
      .map(e => ({label: e.getAttribute('aria-label'), timer: /(?:^|\D)\d{1,3}\s*:\s*[0-5]\d(?!\d)/.test(e.textContent || ''),
                  button: e.matches('button,[role="button"]')})))()"""
    _PRESS_JS = r"""((l) => { const b = [...document.querySelectorAll('[aria-label]')]
      .find(e => e.getAttribute('aria-label') === l && e.getClientRects().length > 0); if (!b) return false; b.click(); return true; })(%s)"""

    def discover_call(self, wait: float = 12) -> dict:
        """Press start once, record which labelled controls appear (hang-up, call widget with a timer), hang up."""
        before = {x["label"] for x in self.chrome.evaluate(self.session, self._LABELS_JS) or []}
        if not self._click("start"):
            return {"ok": False, "error": "start control not found", "labels_now": sorted(before)[:80]}
        appeared, timers, deadline = {}, set(), time.monotonic() + wait
        while time.monotonic() < deadline:
            for x in self.chrome.evaluate(self.session, self._LABELS_JS) or []:
                if x["label"] not in before:
                    appeared[x["label"]] = x["button"]
                if x["timer"]:
                    timers.add(x["label"])
            time.sleep(0.5)
        words = ("повес", "заверш", "полож", "отбой", "сброс", "hang", "end")
        hang = [l for l, is_button in appeared.items() if is_button and any(w in l.lower() for w in words)]
        pressed = bool(hang) and bool(self.chrome.evaluate(self.session, self._PRESS_JS % json.dumps(hang[0]), gesture=True))
        time.sleep(2)
        after = {x["label"] for x in self.chrome.evaluate(self.session, self._LABELS_JS) or []}
        return {"ok": True, "appeared": appeared, "timer_controls": sorted(timers), "hangup_guess": hang,
                "pressed_hangup": pressed, "start_back": any(l in after for l in json.loads(self.labels)["start"])}

    def close(self) -> None:
        if self.chrome:
            self.chrome.close()
            self.chrome = None
        self.session = self.target = None


class NoDot:
    """No voice driver configured: every call ends 'dot_not_ready' after the phone side was proven.
    Lets the SIP legs (registration, inbound admission, chime) be tested without any browser."""
    chrome = None
    pid = None
    login_proc = None

    def warm(self, timeout: float = 15) -> dict:
        return {"page": False, "ready": False, "active": False, "driver": "none"}

    def state(self, timeout: float = 15) -> dict:
        return self.warm()

    def start_voice(self, timeout: float = 35) -> str:
        return "start_unavailable"

    def end_voice(self, timeout: float = 3) -> bool:
        return True

    def inspect(self) -> dict:
        return {"driver": "none"}

    def audio_fallback(self) -> bool:
        return False

    def signed_in(self) -> bool:
        return False

    def open_login(self) -> None:
        raise RuntimeError("no dot driver to sign in to")

    def close_login(self) -> None:
        pass

    def close(self) -> None:
        pass
