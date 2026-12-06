"""agentcall doctor: what this machine still needs to be a node, each item with its fix.

Offline except for asking the running service its status, and for starting Xvfb for a moment on a
free display. Never prints a secret or the dot's address: the trunk file is checked for presence,
permissions and filled-in keys only.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from . import asterisk, xvfb
from .dot import CHROME_CANDIDATES

PLACEHOLDER = "CHANGE_ME"
KNOWN_LABEL_LANGUAGES = ("en", "ru")          # built-in labels; others: README, "Other languages"
PIPEWIRE_TOOLS = ("pw-loopback", "pw-dump", "pw-metadata")
AGENT_CALL = Path(__file__).resolve().parent.parent / "scripts/agent-call"


class Report:
    def __init__(self):
        self.checks: list[dict] = []

    def add(self, name: str, ok: bool, detail: str = "", fix: str = "", warn: bool = False) -> bool:
        item = {"check": name, "ok": bool(ok)}
        if detail:
            item["detail"] = detail
        if not ok:
            item["level"] = "warning" if warn else "error"
            if fix:
                item["fix"] = fix
        self.checks.append(item)
        return bool(ok)

    def result(self) -> dict:
        errors = [c["check"] for c in self.checks if not c["ok"] and c["level"] == "error"]
        warnings = [c["check"] for c in self.checks if not c["ok"] and c["level"] == "warning"]
        return {"ok": not errors, "errors": errors, "warnings": warnings, "checks": self.checks}


def has_systemctl() -> bool:
    return shutil.which("systemctl") is not None


def has_user_systemd() -> bool:
    """systemctl exists and this user's systemd answers (not so in containers and some WSL setups)."""
    if not has_systemctl():
        return False
    try:
        return subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def missing_libraries(binary: Path, library_path: str) -> list[str]:
    """Shared libraries ldd cannot resolve for this file with this LD_LIBRARY_PATH."""
    env = dict(os.environ)
    if library_path:
        env["LD_LIBRARY_PATH"] = library_path
    try:
        out = subprocess.run(["ldd", str(binary)], capture_output=True, text=True, timeout=20, env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return sorted({ln.split("=>")[0].strip() for ln in out.splitlines() if "not found" in ln})


def asterisk_missing_libraries(root: Path) -> list[str]:
    binary = root / "usr/sbin/asterisk"
    if not binary.exists():
        return []
    path = asterisk.library_path(root)
    mods = asterisk.libdir(root) / "asterisk/modules"
    found = set(missing_libraries(binary, path))
    for m in asterisk.MODULES:
        if (mods / f"{m}.so").exists():
            found.update(missing_libraries(mods / f"{m}.so", path))
    return sorted(found)


def xvfb_missing_libraries(binary: str) -> list[str]:
    root = xvfb.unpacked_root(binary)
    return missing_libraries(Path(binary), asterisk.library_path(root) if root else "")


def check_trunk(r: Report, path: str) -> asterisk.Trunk | None:
    p = Path(path)
    if not r.add("trunk file", p.exists(), str(p),
                 f"run ./install.sh (writes a template), then fill in {p} (README, 'SIP provider')"):
        return None
    mode = stat.S_IMODE(p.stat().st_mode)
    r.add("trunk file private", not mode & 0o077, f"mode {oct(mode)}", f"chmod 600 {p}")
    try:
        d = json.loads(p.read_text())
    except ValueError as e:
        r.add("trunk file is JSON", False, f"{type(e).__name__} at line {getattr(e, 'lineno', '?')}", f"fix the JSON in {p}")
        return None
    if not r.add("trunk file is JSON", isinstance(d, dict), "" if isinstance(d, dict) else "not an object",
                 f"{p} must hold one JSON object (see trunk.example.json)"):
        return None
    unfilled = [k for k in ("login", "password", "peer_extension")
                if d.get(k) is None or not str(d.get(k)).strip() or PLACEHOLDER in str(d.get(k))]
    if not r.add("trunk filled in", not unfilled, unfilled and f"not set: {', '.join(unfilled)}",
                 f"put this node's SIP login and password and the phone's extension into {p}"):
        return None
    try:
        from .service import load_trunk
        t = load_trunk(path)
    except (ValueError, KeyError, TypeError) as e:
        r.add("trunk settings", False, str(e), f"README, 'SIP provider', lists the keys of {p}")
        return None
    r.add("trunk settings", True, f"{t.transport} to {t.server}:{t.port}, media {t.media_encryption}, "
                                  f"{len(t.peers())} owner extension(s)")
    if t.transport != "tls" and t.port == 5061:
        r.add("trunk port", False, f"{t.transport} with port 5061", "5061 is the TLS port; plain SIP is usually 5060",
              warn=True)
    if t.transport == "tls":
        r.add("CA bundle", Path(asterisk.CA_BUNDLE).exists(), asterisk.CA_BUNDLE,
              "install the ca-certificates package (Debian/Ubuntu path expected)")
    return t


def check_asterisk(r: Report, root: str) -> None:
    pkg = Path(root)
    binary = pkg / "usr/sbin/asterisk"
    if not r.add("asterisk", binary.exists(), str(binary),
                 "run ./install.sh (unpacks Asterisk under ~/.local/share/agentcall), "
                 "or ./install.sh --system, or set asterisk_root to the root of an Asterisk 20 install"):
        return
    mods = asterisk.libdir(pkg) / "asterisk/modules"
    absent = [m for m in asterisk.MODULES if not (mods / f"{m}.so").exists()]
    r.add("asterisk modules", not absent, f"{len(asterisk.MODULES) - len(absent)}/{len(asterisk.MODULES)} in {mods}"
          + (f"; missing: {', '.join(absent)}" if absent else ""),
          "Asterisk 20 with res_pjsip, res_srtp and chan_audiosocket is needed (Ubuntu 24.04: asterisk-modules)")
    unresolved = asterisk_missing_libraries(pkg)
    r.add("asterisk libraries", not unresolved, ", ".join(unresolved) or "all resolved",
          "re-run ./install.sh: it unpacks the missing dependency packages next to Asterisk")
    if pkg == Path("/") and has_systemctl():
        active = subprocess.run(["systemctl", "is-active", "--quiet", "asterisk"], capture_output=True).returncode == 0
        r.add("no system asterisk daemon", not active, "asterisk.service is running" if active else "",
              "agentcall runs its own Asterisk; the distribution's daemon may hold SIP ports: "
              "sudo systemctl disable --now asterisk", warn=True)


def check_chrome(r: Report, cfg: dict) -> None:
    chrome = cfg.get("chrome") or ""
    found = bool(chrome) and os.access(chrome, os.X_OK)
    if not r.add("chrome", found, chrome if found else f"not found (looked for {', '.join(CHROME_CANDIDATES)})",
                 "install Google Chrome (the .deb from google.com/chrome) or Chromium, or set \"chrome\" in the config"):
        return
    try:
        ver = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        ver = ""
        r.add("chrome version", False, type(e).__name__, "run the chrome binary by hand to see why it fails", warn=True)
    if ver:
        r.add("chrome version", True, ver)
    if chrome.startswith("/snap/"):
        r.add("chrome not a snap", False, chrome, "a snap Chromium is untested here; prefer the Google Chrome .deb", warn=True)


def check_dot(r: Report, cfg: dict) -> None:
    url = cfg.get("dot_url") or ""
    path = url.split("chatgpt.com", 1)[-1].rstrip("/")
    home = path == "/dots/home"
    looks = path.startswith("/dots/") and path != "/dots"
    r.add("dot url", looks,                                                   # never the address itself
          ("dots/home: opens your dot when the account has one" if home else "a dot's own address") if looks
          else "not a chatgpt.com/dots address",
          "open your dot in ChatGPT and copy its address (https://chatgpt.com/dots/...) into \"dot_url\"", warn=True)
    lang = (cfg.get("ui_language") or "en").replace("-", "_").split("_")[0].lower()
    custom = bool(cfg.get("labels"))
    r.add("call button labels", lang in KNOWN_LABEL_LANGUAGES or custom,
          f"ui_language {cfg.get('ui_language')!r}" + (", own labels set" if custom else f", built in: {', '.join(KNOWN_LABEL_LANGUAGES)}"),
          "after signing in run `agent-call inspect`, find the call button's label and put it into \"labels\" "
          "(README, 'Other languages')", warn=True)


def check_display(r: Report, cfg: dict) -> None:
    if not cfg.get("virtual_display"):
        return
    binary = cfg.get("xvfb") or ""
    if not r.add("xvfb", Path(binary).exists(), binary, "run ./install.sh, or ./install.sh --system, or set \"xvfb\""):
        return
    absent = xvfb_missing_libraries(binary)
    r.add("xvfb libraries", not absent, ", ".join(absent) or "all resolved", "re-run ./install.sh, or ./install.sh --system")
    r.add("xkbcomp", os.access(xvfb.XKBCOMP, os.X_OK), xvfb.XKBCOMP,
          "Xvfb runs exactly /usr/bin/xkbcomp: sudo apt-get install x11-xkb-utils (desktop systems have it)")
    root = xvfb.unpacked_root(binary)
    data = xvfb.SYSTEM_XKB.is_dir() or bool(root and (root / "usr/share/X11/xkb").is_dir())
    r.add("xkb data", data, str(xvfb.SYSTEM_XKB), "sudo apt-get install xkb-data, or re-run ./install.sh")
    ok, detail = xvfb.probe(binary)
    r.add("xvfb starts", ok, detail, "see the detail; the items above name the usual causes")


def check_audio(r: Report) -> None:
    absent = [t for t in PIPEWIRE_TOOLS if not shutil.which(t)]
    r.add("pipewire tools", not absent, absent and f"missing: {', '.join(absent)}",
          "sudo apt-get install pipewire-bin pipewire-pulse wireplumber (PipeWire 1.0 or later)")
    try:
        ctypes.CDLL("libpulse-simple.so.0")
        ok = True
    except OSError:
        ok = False
    r.add("libpulse-simple", ok, "", "sudo apt-get install libpulse0")
    if not absent:
        try:
            run = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10)
            alive = run.returncode == 0 and run.stdout.lstrip().startswith("[")
        except (OSError, subprocess.TimeoutExpired):
            alive = False
        r.add("pipewire running", alive, "" if alive else "no PipeWire for this user",
              "run inside the user's session, or: systemctl --user enable --now pipewire pipewire-pulse wireplumber; "
              "on a headless server also: loginctl enable-linger $USER", warn=True)


def check_service(r: Report, unit: Path, sock: Path) -> None:
    if has_user_systemd():
        r.add("systemd unit", unit.exists() and not unit.is_symlink(), str(unit), "run ./install.sh", warn=True)
        start_fix = "systemctl --user start agentcall; journalctl --user -u agentcall"
    else:
        start_fix = f"no user systemd here: run {AGENT_CALL} serve in the background (or under your init system)"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(str(sock))
            s.sendall(b'{"cmd": "status"}\n')
            st = json.loads(s.makefile().readline() or "{}")
    except (OSError, ValueError):
        r.add("service running", False, "", start_fix, warn=True)
        return
    r.add("service running", True)
    r.add("sip registered", bool(st.get("registered")), "",
          "check login, password, server and transport in the trunk file; ~/.local/state/agentcall/asterisk/asterisk.out",
          warn=True)
    dot = st.get("dot") or {}
    shown = {k: dot[k] for k in ("page", "ready", "challenge", "signing_in") if k in dot}   # never the dot's address
    r.add("dot ready", bool(dot.get("ready")), json.dumps(shown),
          "agent-call login, sign in to ChatGPT in the window that opens, then agent-call inspect", warn=True)


def run(cfg: dict | None = None, with_service: bool = True) -> dict:
    from .service import CONFIG, SOCKET, load_config
    r = Report()
    r.add("python", sys.version_info >= (3, 12), sys.version.split()[0], "Python 3.12 or later is needed")
    try:
        cfg = cfg or load_config()
    except (ValueError, TypeError, OSError) as e:
        r.add("config", False, f"{CONFIG}: {type(e).__name__}: {e}", f"fix or remove {CONFIG}, then ./install.sh")
        return r.result()
    r.add("config", CONFIG.exists(), str(CONFIG), "run ./install.sh (writes it from config.example.json)", warn=True)
    tz = cfg.get("rules", {}).get("timezone")
    try:
        ZoneInfo(tz)
        r.add("time zone", True, tz)
    except (ValueError, KeyError, TypeError, OSError):
        r.add("time zone", False, str(tz), "set rules.timezone to an IANA name such as Europe/Berlin")
    check_trunk(r, cfg["credentials"])
    check_asterisk(r, cfg["asterisk_root"])
    if cfg.get("dot_driver") == "chrome":
        check_chrome(r, cfg)
        check_dot(r, cfg)
        check_display(r, cfg)
    else:
        r.add("dot driver", False, f"dot_driver {cfg.get('dot_driver')!r}: calls connect, but no dot speaks",
              "set \"dot_driver\": \"chrome\" in the config", warn=True)
    check_audio(r)
    if with_service:
        unit = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user/agentcall.service"
        check_service(r, unit, SOCKET)
    return r.result()
