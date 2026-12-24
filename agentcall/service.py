"""The resident call service: keeps the dot tab, the cables and 103 ready; places one call at a time.

Control: a Unix socket with one JSON request per connection, answered at
once (a dot's remote tool returns after about 3 s, so nothing here blocks).

Call order (one idempotent finish for every ending, after dot-phone-call):
  originate 103 -> 100  |  press 'Start call' at the same time
  phone answers         -> audio flows both ways (the dot's side streams from the start)
  phone hangs up / the dot's call ends / time limit -> hang up phone, hang up the dot, log one line
Never redials.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import re
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import asterisk, audiosocket, journal, pulse, xvfb
from .bridge import Bridge, peak as bridge_peak
from .dot import CHROME_CANDIDATES, Dot, NoDot, desktop_env, find_chrome

HOME = Path.home()
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "agentcall/config.json"
STATE = journal.STATE
SOCKET = STATE / "ctl.sock"

DEFAULTS = {
    "dot_url": "https://chatgpt.com/dots/home",
    "credentials": "~/.config/agentcall/trunk.json",   # the SIP extension of this node, mode 0600
    "asterisk_root": "~/.local/share/agentcall/asterisk-root",   # "/" for a system-wide Asterisk
    "chrome": None,                # None: Google Chrome or Chromium found on this machine
    "profile": "~/.local/share/agentcall/chrome-profile",
    "dot_driver": "none",          # "chrome" (dedicated Chrome over CDP) or "none" until a non-browser driver exists
    "inbound_port": 9103,          # local AudioSocket port for calls the owner makes to the dot
    "nat_public_media": True,      # announce the STUN-learned public address for media in SDP
    "sip_debug": False,            # log SIP messages to asterisk.out (diagnosis only)
    "ui_language": "en",           # Chrome UI language; set it to the ChatGPT account's language ("ru", "de", ...)
    "virtual_display": None,       # e.g. ":77": the dot's Chrome lives on an invisible X server, never on screen
    "xvfb": "~/.local/share/agentcall/xvfb/root/usr/bin/Xvfb",
    "ring_seconds": 55,
    "max_minutes": 30,
    "labels": {},
    "rules": {"timezone": None, "quiet_hours": ["22:00", "08:00"],     # timezone None: this machine's
              "initiative_per_day": 4, "cooldown_minutes_after_missed": 10},
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if CONFIG.exists():
        user = json.loads(CONFIG.read_text())
        if not isinstance(user, dict):
            raise ValueError(f"{CONFIG} must hold a JSON object")
        cfg.update({k: v for k, v in user.items() if k != "rules"})
        rules = user.get("rules") or {}
        if not isinstance(rules, dict):
            raise ValueError(f"{CONFIG}: rules must be an object")
        cfg["rules"].update(rules)
    for k in ("credentials", "asterisk_root", "profile", "xvfb"):
        if not isinstance(cfg[k], str) or not cfg[k]:
            raise ValueError(f"{CONFIG}: {k} must be a path")
        cfg[k] = str(Path(cfg[k]).expanduser())
    if cfg.get("chrome") is not None and not isinstance(cfg["chrome"], str):
        raise ValueError(f"{CONFIG}: chrome must be a path or null")
    cfg["chrome"] = str(Path(cfg["chrome"]).expanduser()) if cfg.get("chrome") else (find_chrome() or CHROME_CANDIDATES[0])
    cfg["rules"]["timezone"] = cfg["rules"].get("timezone") or journal.local_timezone()
    return cfg


def load_trunk(path: str) -> asterisk.Trunk:
    """The trunk file, checked: a wrong type is a clear error here, not a strange Asterisk configuration."""
    d = json.loads(Path(path).read_text())
    if not isinstance(d, dict):
        raise ValueError("the trunk file must hold a JSON object")
    for k in ("login", "password"):
        if not isinstance(d.get(k), (str, int)) or isinstance(d.get(k), bool) or not str(d[k]).strip():
            raise ValueError(f"trunk file: {k} is missing")
    raw_peers = d.get("peer_extension")
    peers = raw_peers if isinstance(raw_peers, list) else [raw_peers]
    if not peers or any(isinstance(p, bool) or not isinstance(p, (str, int)) or not re.fullmatch(r"[0-9A-Za-z*#+]+", str(p))
                        for p in peers):
        raise ValueError("trunk file: peer_extension must be the owner's extension, e.g. \"100\", "
                         "or a list of them, e.g. [\"100\", \"101\"]")
    peers = [str(p) for p in peers]
    networks = d.get("networks") or []
    if not isinstance(networks, list) or not all(isinstance(n, str) for n in networks):
        raise ValueError("trunk file: networks must be a list of addresses such as \"198.51.100.0/24\"")
    for n in networks:
        ipaddress.ip_network(n, strict=False)          # ValueError names the bad one
    transport = d.get("transport", "tls")
    port = d.get("port") or asterisk.default_port(transport)
    if isinstance(port, bool) or not isinstance(port, int) and not (isinstance(port, str) and port.isdigit()):
        raise ValueError("trunk file: port must be a number")
    server = d.get("server", "pbx.zadarma.com")
    if not isinstance(server, str) or not server.strip():
        raise ValueError("trunk file: server must be a host name")
    return asterisk.Trunk(login=str(d["login"]), password=str(d["password"]), peer_extension=peers[0],
                          more_peers=tuple(peers[1:]),
                          server=server.strip(), port=int(port), transport=transport,
                          media_encryption=media_encryption(d.get("media_encryption", "sdes")), networks=tuple(networks))


# Older trunk files (2026-11) wrote these; they mean the same two settings.
MEDIA_ALIASES = {"sdes": "sdes", "srtp": "sdes", "srtp-mand": "sdes", "mandatory": "sdes",
                 "no": "no", "none": "no", "off": "no", "rtp": "no"}


def media_encryption(value) -> str:
    v = MEDIA_ALIASES.get(str(value).strip().lower())
    if v is None:
        raise ValueError(f"trunk file: media_encryption must be one of {sorted(MEDIA_ALIASES)}, not {value!r}")
    return v


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Call:
    def __init__(self, reason: str, initiative: bool):
        self.id = str(uuid.uuid4())
        self.reason = reason
        self.initiative = initiative
        self.started = _now()
        self.state = "preparing"
        self.result = ""
        self.detail: dict = {}
        self.dialed = False                # an outbound dial happened (counts toward the dot's limits)
        self.direction = "out"
        self.leg_uuid = self.id            # the UUID Asterisk knows this call's channels by
        self.phone_leg = False             # a phone channel exists that finish() must hang up
        self.finished = threading.Event()
        self.end_requested = threading.Event()


# Self-test pages (no phone): run in a second chatgpt.com tab, so the dot tab is never touched.
_TONE_OUT_JS = r"""(() => { const c = new AudioContext(), o = c.createOscillator(), g = c.createGain();
  o.frequency.value = 997; g.gain.value = 0.3; o.connect(g).connect(c.destination); o.start();
  setTimeout(() => { o.stop(); c.close(); }, 1800); return c.state; })()"""
_MIC_IN_JS = r"""(async () => {
  const s = await navigator.mediaDevices.getUserMedia(
      {audio: {echoCancellation: false, noiseSuppression: false, autoGainControl: false}});
  const c = new AudioContext(), a = c.createAnalyser(); a.fftSize = 2048;
  c.createMediaStreamSource(s).connect(a);
  const buf = new Float32Array(a.fftSize); let peak = 0; const t0 = performance.now();
  while (performance.now() - t0 < 1500) {
    await new Promise(r => setTimeout(r, 50));
    a.getFloatTimeDomainData(buf);
    for (const v of buf) peak = Math.max(peak, Math.abs(v));
  }
  const label = (s.getAudioTracks()[0] || {}).label || '';
  s.getTracks().forEach(t => t.stop()); c.close();
  return {peak: Math.round(peak * 1000) / 1000, label};
})()"""


def _routes_ok(r: dict, require_input: bool = True) -> bool:
    """Chrome plays only into agentcall_tx and records only from agentcall_rx_src."""
    out, inp = set(r.get("output_to", [])), set(r.get("input_from", []))
    if out - {pulse.TX_SINK} or inp - {pulse.RX_SOURCE}:
        return False
    return bool(inp) or not require_input


class Service:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cables = pulse.Cables()
        self.dot = (Dot(cfg["dot_url"], cfg["chrome"], Path(cfg["profile"]), lambda: pulse.browser_env(desktop_env()),
                        STATE, cfg.get("labels"), display=cfg.get("virtual_display"), ui_language=cfg.get("ui_language", "en"))
                    if cfg.get("dot_driver") == "chrome" else NoDot())
        self.xvfb: subprocess.Popen | None = None
        self.inbound_port = int(cfg.get("inbound_port", 9103))
        self._stopping = threading.Event()
        self.pbx: asterisk.PBX | None = None
        self.call: Call | None = None
        self.last: dict | None = None
        self.lock = threading.Lock()
        self.notes: list[str] = []
        self.page: dict = {}                # last dot page state seen while idle
        self.registered = False             # cached: no AMI round trip on the request path
        self.login_until: float | None = None
        self.testing = False                # selftest owns the cables; no call meanwhile
        self._load_health()

    # -- lifecycle ----------------------------------------------------------------------
    def _start_pbx(self) -> None:
        self._pbx_tried = time.monotonic()
        if self.pbx:
            self.pbx.stop()
        self.pbx = asterisk.PBX(Path(self.cfg["asterisk_root"]), STATE / "asterisk", load_trunk(self.cfg["credentials"]),
                                int(self.cfg["ring_seconds"]), int(self.cfg["max_minutes"]) * 60 + int(self.cfg["ring_seconds"]),
                                inbound_port=self.inbound_port, sip_debug=bool(self.cfg.get("sip_debug")),
                                public_ip=asterisk.stun_public_ip() if self.cfg.get("nat_public_media", True) else None)
        self.pbx.start()
        self.registered = self.pbx.wait_registered()
        if not self.registered:
            self.notes.append(f"{_now()} SIP extension not registered")

    def start(self) -> None:
        # Each step may fail on its own; the service keeps serving and says why in `status`.
        for step in (self._start_display,
                     self.cables.start,                    # cables first: Chrome binds its devices at launch
                     lambda: setattr(self, "page", self.dot.warm(timeout=30)),
                     self._start_pbx):
            try:
                step()
            except Exception as e:
                self.notes.append(f"{_now()} start: {type(e).__name__}: {e}")
        self._update_health()
        threading.Thread(target=self._housekeeping, daemon=True).start()
        threading.Thread(target=self._inbound_loop, daemon=True).start()

    def _start_display(self) -> None:
        """An invisible X server for the dot's Chrome (a system Xvfb, or one the installer unpacked)."""
        disp = self.cfg.get("virtual_display")
        if not disp or self.cfg.get("dot_driver") != "chrome":
            return
        if self.xvfb and self.xvfb.poll() is None:
            return
        log = open(STATE / "xvfb.log", "ab")
        self.xvfb = xvfb.start(self.cfg["xvfb"], disp, log)     # unpacked libraries and keyboard data included
        log.close()
        if not xvfb.wait(self.xvfb, disp, timeout=5):
            raise RuntimeError(f"virtual display {disp} did not start; see {STATE / 'xvfb.log'}")

    def stop(self) -> None:
        self._stopping.set()
        self.end()
        if self.call:
            self.call.finished.wait(10)
        if self.pbx:
            self.pbx.stop()
        self.dot.close_login()
        self.dot.close()
        self.cables.stop()
        if self.xvfb and self.xvfb.poll() is None:
            self.xvfb.terminate()
            try:
                self.xvfb.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.xvfb.kill()

    def _housekeeping(self) -> None:
        while True:
            time.sleep(60)
            if self.call:
                continue
            try:
                if self.pbx:
                    self.registered = self.pbx.registered()
                if self.login_until is not None:
                    self._check_login()
                    continue
                try:
                    self._start_display()          # no-op while Xvfb runs; brings it back if it died
                    self.page = self.dot.warm(timeout=15)
                except Exception as e:             # Chrome or the display cannot run: that is an outage too
                    self.page = {"error": f"{type(e).__name__}: {e}"[:200]}
                    self.notes = (self.notes + [f"{_now()} housekeeping: {e}"])[-5:]
                # A failed REGISTER (or a PBX that never started) is retried at most every 10 minutes.
                if (self.pbx is None or not self.pbx.registered()) and \
                        time.monotonic() - getattr(self, "_pbx_tried", 0) > 600:
                    self._start_pbx()
            except Exception as e:          # keep serving; report in status
                self.notes = (self.notes + [f"{_now()} housekeeping: {e}"])[-5:]
            finally:
                if not self.call:
                    self._update_health()

    # -- health: can a call happen right now? ------------------------------------------------
    HEALTH_FIX = {
        "no_dot_driver": "set \"dot_driver\": \"chrome\" in the config, then systemctl --user restart agentcall",
        "audio_not_isolated": "Chrome started before PipeWire: systemctl --user restart agentcall, then agent-call selftest",
        "dot_call_stuck": "the dot's tab is still in a call: agent-call end; if it stays, systemctl --user restart agentcall",
        "signing_in": "finish signing in to ChatGPT in the window on the node's screen",
        "signed_out": "run agent-call login on the node and sign in to ChatGPT",
        "browser_check": "run agent-call login on the node and pass ChatGPT's browser check by hand",
        "dot_not_ready": "run agent-call inspect and agent-call doctor on the node; if the page looks wrong, agent-call login",
        "not_registered": "the SIP extension is not registered: check the trunk file and the provider, then agent-call doctor "
                          "(a fixed trunk file is picked up within 10 minutes, or at once with systemctl --user restart agentcall)",
    }

    def _health_reason(self) -> str | None:
        """Why a call could not happen now, or None. Checked between calls, once a minute."""
        if self.login_until is not None:
            return "signing_in"
        if isinstance(self.dot, NoDot):
            return "no_dot_driver"
        if not self.registered:
            return "not_registered"
        page = self.page or {}
        if page.get("challenge"):
            return "browser_check"
        try:
            if self.dot.audio_fallback():
                return "audio_not_isolated"        # every call would end dot_audio_not_isolated
        except Exception:
            pass
        if page.get("page") and page.get("active"):
            return "dot_call_stuck"                # between calls: a call would be refused (not ready)
        if page.get("page") and page.get("ready"):
            return None
        try:
            if isinstance(self.dot, Dot) and not self.dot.signed_in():
                return "signed_out"
        except Exception:
            pass
        return "dot_not_ready"

    def _load_health(self) -> None:
        """Unknown until the first check, unless the last run left a problem: then it keeps its `since`
        across a restart (one message to the owner, not two)."""
        self.health: dict = {"ok": None, "since": _now()}
        self._bad_reason: str | None = None
        self._bad_count = 0
        self._health_written = False
        try:
            last = json.loads((STATE / "health.json").read_text())
            if isinstance(last, dict) and last.get("reason") in self.HEALTH_FIX:
                self.health = {k: last[k] for k in ("ok", "since", "reason", "fix") if k in last}
                self._bad_reason, self._bad_count = last["reason"], 1
        except (OSError, ValueError):
            pass

    def _update_health(self) -> None:
        """health = {ok, since[, reason, fix]}; ok is None until the first check of a run. Going from ok to a
        problem takes two checks in a row (a page reload is not an outage); recovery, a change between two problems
        and a sign-in in progress count at once. Each change is a note; health.json is written at every change and
        after the first check of a run, and read back at start so an ongoing problem keeps its `since`."""
        if self.call:
            return                                  # a call owns the tab; its outcome is in last_call
        reason = self._health_reason()
        if reason and reason != "signing_in" and self.health.get("ok") is not False:
            self._bad_count = self._bad_count + 1 if reason == self._bad_reason else 1
            self._bad_reason = reason
            if self._bad_count < 2:
                return
        elif not reason:
            self._bad_reason, self._bad_count = None, 0
        same = reason == self.health.get("reason") and self.health.get("ok") is not None
        if not same:
            new = {"ok": reason is None, "since": _now()}
            if reason:
                new.update(reason=reason, fix=self.HEALTH_FIX[reason])
            self.health = new                       # one assignment: status never sees half a verdict
            self.notes = (self.notes + [f"{_now()} health: {reason or 'ok'}"])[-5:]
        if not same or not self._health_written:
            try:
                (STATE / "health.json").write_text(json.dumps(self.health) + "\n")
                self._health_written = True
            except OSError:
                pass

    # -- one-time sign-in ------------------------------------------------------------------
    def login(self) -> dict:
        """Open a plain (not automated) window of the dot's profile for the owner to sign in.
        When a chatgpt.com session cookie appears, or after 2 h, it is closed and the automated tab returns."""
        if self.call:
            return {"ok": False, "error": "a call is in progress"}
        self.dot.open_login()
        self.login_started = time.time()
        self.login_until = time.monotonic() + 7200
        self.page = {"signing_in": True}
        return {"ok": True, "login": "window open on this computer's screen; it closes by itself after a fresh sign-in, "
                                     "or close it yourself when the dot's page is shown"}

    def login_if_needed(self) -> dict:
        """Opt-in graphical-login check; never signs in or clicks a challenge for the owner.

        Serialize with incoming/outgoing call admission and self-test. Old persisted health by
        itself, a transient page reload, or any unrelated outage is not a reason to open Chrome.
        """
        with self.lock:
            if self.call or self.testing or self.login_until is not None or self.page.get("active"):
                return {"ok": True, "skipped": "busy"}
            reason = self.health.get("reason")
            if (not self._health_written or self.health.get("ok") is not False
                    or reason not in ("signed_out", "browser_check")):
                return {"ok": True, "skipped": "no confirmed sign-in problem"}
            if self._health_reason() != reason:
                return {"ok": True, "skipped": "sign-in state changed"}
            env = desktop_env()
            if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
                return {"ok": True, "skipped": "no graphical session"}
            return self.login()

    def _check_login(self) -> None:
        done = self.dot.signed_in(since=getattr(self, "login_started", None))   # fresh sign-in or Cloudflare pass
        if done or time.monotonic() > self.login_until or (self.dot.login_proc and self.dot.login_proc.poll() is not None):
            time.sleep(20 if done else 0)          # let the page settle and Chrome flush its cookies
            self.dot.close_login()
            self.login_until = None
            self.notes.append(f"{_now()} sign-in window closed ({'signed in' if done else 'not signed in'})")
            self.page = self.dot.warm(timeout=30)

    # -- requests -----------------------------------------------------------------------
    def status(self) -> dict:
        c = self.call
        s = {"state": c.state if c else ("signing_in" if self.login_until else "idle"), "registered": self.registered,
             "health": self.health,
             "dot": {k: self.page.get(k) for k in ("page", "ready", "active", "url", "signing_in", "challenge") if k in self.page}}
        if c:
            s.update(call_id=c.id, since=c.started)
        if self.last:
            s["last_call"] = self.last
        if self.notes:
            s["notes"] = self.notes[-3:]
        return s

    def request_call(self, reason: str, initiative: bool) -> dict:
        with self.lock:
            if self.call:                  # idempotent: never a second dial
                return {"ok": True, "already": True, **self.status()}
            if self.login_until is not None:
                return {"ok": False, "refused": "the owner is signing in to ChatGPT on this computer"}
            if self.testing:
                return {"ok": False, "refused": "audio self-test running, try again in 15 s"}
            if initiative:
                why = journal.initiative_refusal(self.cfg["rules"])
                if why:
                    return {"ok": False, "refused": why}
            self.call = Call(reason, initiative)
        threading.Thread(target=self._run, args=(self.call,), daemon=True).start()
        return {"ok": True, "call_id": self.call.id, "state": "dialing"}

    def end(self) -> dict:
        if self.call:
            self.call.end_requested.set()
            return {"ok": True, "ending": self.call.id}
        return {"ok": True, "idle": True}

    def inspect(self) -> dict:
        if self.login_until is not None:
            return {"signing_in": True}
        self.dot.warm(timeout=15)
        return {"state": self.dot.state(), **self.dot.inspect()}

    def discover(self) -> dict:
        with self.lock:
            if self.call or self.login_until is not None or self.testing:
                return {"ok": False, "error": "busy"}
            self.testing = True
        try:
            self.dot.warm(timeout=15)
            return self.dot.discover_call()
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            self.testing = False

    def selftest(self) -> dict:
        """No phone, no network beyond the page: Chrome's speaker must reach the phone side,
        and the phone side must reach Chrome's microphone."""
        with self.lock:
            if self.call or self.login_until is not None or self.testing:
                return {"ok": False, "error": "busy (call, sign-in or another self-test)"}
            self.testing = True
        try:
            return self._selftest()
        finally:
            self.testing = False

    def _selftest(self) -> dict:
        self.dot.warm(timeout=15)
        ch, out = self.dot.chrome, {}
        if ch is None:
            return {"ok": False, "error": f"no browser-based dot driver ({self.cfg.get('dot_driver')})"}
        tid = ch.send("Target.createTarget", {"url": self.dot.origin + "/robots.txt", "background": True})["targetId"]
        try:
            sid = ch.send("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
            time.sleep(2)
            rec = pulse.Stream(pulse.TX_SOURCE, record=True, name="selftest dot side")
            try:
                t_idle = time.monotonic()               # nothing plays yet: frames must still come at 50/s
                for _ in range(50):
                    rec.read_frame()
                out["tx_idle_seconds_per_50_frames"] = round(time.monotonic() - t_idle, 2)
                ch.evaluate(sid, _TONE_OUT_JS)
                peaks = [bridge_peak(rec.read_frame()) for _ in range(40)]
                out["routes_while_playing"] = pulse.routes(self.dot.pid)
                peaks += [bridge_peak(rec.read_frame()) for _ in range(60)]
            finally:
                rec.close()
            out["speaker_to_phone_peak"] = max(peaks)
            play = pulse.Stream(pulse.RX_SINK, record=False, name="selftest phone side")
            stop, res = threading.Event(), {}

            def feed():
                tone = b"".join(int(6000 * math.sin(2 * math.pi * 1250 * i / 8000)).to_bytes(2, "little", signed=True)
                                for i in range(160))
                while not stop.is_set():
                    play.write(tone)
            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()
            try:
                mic = threading.Thread(target=lambda: res.update(r=ch.evaluate(sid, _MIC_IN_JS, timeout=12)), daemon=True)
                mic.start()
                time.sleep(1.0)
                out["routes_while_listening"] = pulse.routes(self.dot.pid)
                mic.join(12)
            finally:
                stop.set()
                feeder.join(2)
                play.close()
            out["phone_to_mic"] = res.get("r")
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        finally:
            try:
                ch.send("Target.closeTarget", {"targetId": tid})
            except Exception:
                pass
        out["alsa_fallback"] = self.dot.audio_fallback()
        out["ok"] = (out.get("speaker_to_phone_peak", 0) > 1000 and (out.get("phone_to_mic") or {}).get("peak", 0) > 0.05
                     and not out["alsa_fallback"] and _routes_ok(out.get("routes_while_listening", {})))
        return out

    # -- one call -----------------------------------------------------------------------
    def _run(self, call: Call) -> None:
        server, conn, bridge = None, None, None
        t0 = time.monotonic()
        try:
            page = self.dot.warm(timeout=15)
            if page.get("challenge"):
                return self._finish(call, "dot_blocked_by_cloudflare", page=page)
            if not page.get("ready") or page.get("active"):
                return self._finish(call, "dot_not_ready", page=page)
            if self.dot.audio_fallback():          # Chrome on ALSA could reach the room's mic and speakers
                return self._finish(call, "dot_audio_not_isolated")
            if not (self.pbx and self.pbx.registered()):
                self._start_pbx()
                if not self.pbx.registered():
                    return self._finish(call, "not_registered")
            server = audiosocket.Server()
            journal.append({"id": call.id, "phase": "intent", "started": call.started,
                            "initiative": call.initiative, "reason": call.reason[:200]})
            call.dialed = call.phone_leg = True
            call.state = "dialing"
            self.pbx.originate(server.port, call.id)
            conn = server.accept(timeout=15)
            if conn is None:
                return self._finish(call, "audiosocket_not_connected")
            bridge = Bridge(conn)
            bridge.start()                 # the dot's side streams from now on, silence included
            call.state = "ringing"
            answer = self.pbx.wait_answer(call.id, timeout=int(self.cfg["ring_seconds"]) + 15)
            if answer != "answered":
                return self._finish(call, answer, bridge=bridge)
            return self._talk(call, bridge, t0)
        except Exception as e:
            return self._finish(call, f"error:{type(e).__name__}:{e}", bridge=bridge)
        finally:
            if bridge and not bridge.ended.is_set():
                bridge.stop("finish")
            elif conn:
                conn.hangup()
            if server:
                server.close()
            if not call.finished.is_set():
                self._finish(call, "aborted")

    def _talk(self, call: Call, bridge: Bridge, t0: float) -> None:
        """The phone leg is up: start the dot's voice, let audio through, watch both sides until one ends.
        Shared by both directions (the dot calls the owner, the owner calls the dot)."""
        # Answered. The dot's voice starts now (never while ringing: no empty sessions, no lost greeting);
        # a chime fills the 2-20 s it takes.
        t_answer = time.monotonic()
        call.state = "connecting_dot"
        call.detail["answered_after_s"] = round(t_answer - t0, 1)
        bridge.chime()
        voice = [self.dot.start_voice()]
        if voice[-1] == "ended_before_connect" and self.dot.state().get("ready"):
            voice.append(self.dot.start_voice())       # one re-press, only when nothing is left running
        call.detail["voice"] = voice
        if voice[-1] not in ("connected", "already_active"):
            return self._finish(call, "dot_voice_failed", bridge=bridge)
        call.detail["dot_connect_s"] = round(time.monotonic() - t_answer, 1)
        bridge.open_rx()
        call.state = "talking"
        # Privacy gate: the dot's tab may hear only the phone and speak only to the phone.
        routes = {}
        for _ in range(6):
            routes = pulse.routes(self.dot.pid) if self.dot.pid else {}
            if routes.get("input_from"):
                break
            time.sleep(0.5)
        call.detail["routes"] = routes
        if not _routes_ok(routes, require_input=False):
            return self._finish(call, "dot_audio_not_isolated", bridge=bridge)
        if bridge.first_dot_audio.wait(12):
            call.detail["dot_first_audio_s"] = round(time.monotonic() - t_answer, 1)
        limit = time.monotonic() + int(self.cfg["max_minutes"]) * 60
        gone, cdp_errors = 0, 0
        while True:
            if bridge.ended.wait(1):
                return self._finish(call, bridge.reason or "phone_hangup", bridge=bridge)
            if call.end_requested.is_set():
                return self._finish(call, "ended_by_request", bridge=bridge)
            if time.monotonic() > limit:
                return self._finish(call, "time_limit", bridge=bridge)
            try:
                active = self.dot.state(timeout=2).get("active")
                cdp_errors = 0
            except Exception:                  # one slow page read must not end the call
                cdp_errors += 1
                if cdp_errors >= 5:
                    return self._finish(call, "dot_page_lost", bridge=bridge)
                continue
            gone = 0 if active else gone + 1
            if gone >= 2:
                return self._finish(call, "dot_hung_up", bridge=bridge)

    # -- the owner calls the dot-----------------------------------------------------------
    def _inbound_loop(self) -> None:
        """Asterisk hands every admitted inbound call (owner's extension only) to this port."""
        server = audiosocket.Server(port=self.inbound_port)
        while not self._stopping.is_set():
            conn = server.accept(timeout=1)
            if conn is None:
                continue
            threading.Thread(target=self._inbound, args=(conn,), daemon=True).start()
        server.close()

    def _inbound(self, conn: audiosocket.Connection) -> None:
        with self.lock:
            busy = self.call or self.login_until is not None or self.testing
            if not busy:
                call = self.call = Call("the owner called the dot", initiative=False)
        if busy:
            conn.hangup()
            return
        call.direction, call.leg_uuid, call.phone_leg = "in", asterisk.INBOUND_UUID, True
        bridge, t0 = None, time.monotonic()
        try:
            bridge = Bridge(conn)
            bridge.start()                 # streams at once (RTP latches), chime until the dot speaks
            page = self.dot.warm(timeout=15)
            if not page.get("ready") or page.get("active"):
                bridge.chime()
                time.sleep(3)              # a few chimes, then a clean hang-up
                return self._finish(call, "dot_blocked_by_cloudflare" if page.get("challenge") else "dot_not_ready",
                                    bridge=bridge, page=page)
            if self.dot.audio_fallback():
                return self._finish(call, "dot_audio_not_isolated", bridge=bridge)
            return self._talk(call, bridge, t0)
        except Exception as e:
            return self._finish(call, f"error:{type(e).__name__}:{e}", bridge=bridge)
        finally:
            if not call.finished.is_set():
                self._finish(call, "aborted", bridge=bridge)

    def _finish(self, call: Call, result: str, bridge: Bridge | None = None, **detail) -> None:
        """Hang up the phone first, then the dot, then log once."""
        if call.finished.is_set():
            return
        if bridge and not bridge.ended.is_set():
            bridge.stop(result)
        if self.pbx and call.phone_leg:
            self.pbx.hangup_call(call.leg_uuid)
            deadline = time.monotonic() + 5
            while self.pbx.channel_count(call.leg_uuid) > 0 and time.monotonic() < deadline:
                time.sleep(0.25)
            call.detail["phone_hung_up"] = self.pbx.channel_count(call.leg_uuid) == 0
        call.detail["dot_hung_up"] = self.dot.end_voice()
        call.detail.update(detail)
        if bridge:
            call.detail["audio"] = dict(bridge.stats)
        rec = {"id": call.id, "phase": "final", "dialed": call.dialed, "direction": call.direction,
               "started": call.started, "ended": _now(), "initiative": call.initiative,
               "reason": call.reason[:200], "result": "answered" if call.state == "talking" else result,
               "end": result, **{k: v for k, v in call.detail.items() if k not in ("page",)}}
        journal.append(rec)
        self.last = rec
        call.state = "done"
        call.finished.set()
        self.call = None


def serve(svc: "Service | None" = None, path: Path = SOCKET, stop: threading.Event | None = None) -> None:
    owned = svc is None
    if owned:
        # systemd stops us with SIGTERM: unwind through `finally` so 103 is unregistered and Chrome closed.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        svc = Service(load_config())
        svc.start()
    if path.exists():
        path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    os.chmod(path, 0o600)
    srv.listen(8)
    srv.settimeout(0.5)
    commands = {"call": lambda r: svc.request_call(str(r.get("reason", "")), bool(r.get("initiative"))),
                "end": lambda r: svc.end(), "inspect": lambda r: svc.inspect(), "selftest": lambda r: svc.selftest(),
                "login": lambda r: svc.login(), "login-if-needed": lambda r: svc.login_if_needed(),
                "discover": lambda r: svc.discover(),
                "status": lambda r: svc.status()}

    def handle(c: socket.socket) -> None:
        # One thread per client; a client that hangs up early can never take the service down.
        with c:
            try:
                req = json.loads(c.makefile().readline() or "{}")
                rep = commands.get(req.get("cmd"), commands["status"])(req)
            except Exception as e:
                rep = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            try:
                c.sendall((json.dumps(rep, ensure_ascii=False) + "\n").encode())
            except OSError:
                pass

    try:
        while not (stop and stop.is_set()):
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            c.settimeout(None)
            threading.Thread(target=handle, args=(c,), daemon=True).start()
    finally:
        srv.close()
        if owned:
            svc.stop()
