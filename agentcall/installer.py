"""agentcall install: make this machine a node. Unprivileged unless --system is given.

Default: Asterisk and Xvfb come from this system's Debian/Ubuntu archive, downloaded with
`apt-get download` and unpacked under ~/.local/share/agentcall together with the dependency
packages apt itself would install (`apt-get -s`); nothing outside $HOME is written. With --system
they are installed with sudo apt-get instead (asterisk_root "/").

Re-running is safe: an existing config or trunk file is never overwritten, unpacked packages are
reused, the systemd unit and the dot's skill are rendered again for this checkout's path, and a
running service is not restarted.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import doctor, xvfb as display
from .dot import find_chrome
from .journal import local_timezone
from .service import CONFIG, DEFAULTS, load_config

HOME = Path.home()
DATA = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "agentcall"
UNIT_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "systemd/user"
CODEX = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
CHECKOUT = Path(__file__).resolve().parent.parent
AGENT_CALL = CHECKOUT / "scripts/agent-call"

ASTERISK_PKGS = ("asterisk", "asterisk-modules", "asterisk-config")
XVFB_PKGS = ("xvfb",)
SYSTEM_PKGS = ("asterisk", "asterisk-modules", "xvfb", "xkb-data", "x11-xkb-utils", "pipewire", "pipewire-bin",
               "pipewire-pulse", "wireplumber", "libpulse0", "ca-certificates")
PLACEHOLDER = doctor.PLACEHOLDER
_INST = re.compile(r"^Inst (\S+) (\[)?")


def say(msg: str) -> None:
    print(f"agentcall: {msg}", flush=True)


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


# -- packages -------------------------------------------------------------------------------------
def parse_simulation(text: str) -> list[str]:
    """Packages `apt-get -s install` would newly install ('Inst name (...)'); upgrades ('Inst name [old] ...')
    are already on the system and are left to it."""
    names = set()
    for ln in text.splitlines():
        m = _INST.match(ln)
        if m and not m.group(2):
            names.add(m.group(1).split(":")[0])
    return sorted(names)


def plan(pkgs: tuple[str, ...]) -> list[str]:
    """What apt's own resolver would add for these packages on this system (works without root)."""
    r = _run(["apt-get", "-s", "-q", "install", "--no-install-recommends", *pkgs], env=dict(os.environ, LC_ALL="C"))
    if r.returncode:
        raise RuntimeError(f"apt-get -s install failed: {r.stderr.strip()[-300:]} "
                           "(Ubuntu: is universe enabled and the index fresh? sudo apt-get update. "
                           "Debian 12/13 have no asterisk package: README, 'Other systems')")
    return sorted(set(pkgs) | set(parse_simulation(r.stdout)))


def download(pkgs: list[str], into: Path) -> list[str]:
    """apt-get download into a directory; returns the packages that could not be fetched."""
    if not pkgs:
        return []
    if _run(["apt-get", "download", *pkgs], cwd=into).returncode == 0:
        return []
    return [p for p in pkgs if _run(["apt-get", "download", p], cwd=into).returncode]


def unpack(pkgs: tuple[str, ...], root: Path, marker: str, force: bool = False) -> Path:
    """The packages plus what apt would add, unpacked into root (no maintainer scripts run)."""
    done = root / f".agentcall-{marker}"
    if done.exists() and not force:
        say(f"{marker}: already unpacked in {root}")
        return root
    need = plan(pkgs)
    say(f"{marker}: downloading {len(need)} packages ({', '.join(need[:8])}{', ...' if len(need) > 8 else ''})")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"agentcall-{marker}-") as tmp:
        failed = download(need, Path(tmp))
        hard = [p for p in failed if p in pkgs]
        if hard:
            raise RuntimeError(f"could not download {', '.join(hard)} (is universe enabled? sudo apt-get update)")
        if failed:
            say(f"{marker}: skipped {len(failed)} without a download ({', '.join(failed[:6])}); doctor says if one is needed")
        for deb in sorted(Path(tmp).glob("*.deb")):
            r = _run(["dpkg-deb", "-x", str(deb), str(root)])
            if r.returncode:
                raise RuntimeError(f"dpkg-deb -x {deb.name}: {r.stderr.strip()[:200]}")
    done.write_text(json.dumps(need) + "\n")
    say(f"{marker}: unpacked into {root} ({du(root)})")
    return root


def du(path: Path) -> str:
    r = _run(["du", "-sh", str(path)])
    return r.stdout.split()[0] if r.returncode == 0 and r.stdout else "?"


def system_install() -> None:
    cmd = ["sudo", "apt-get", "install", "-y", "--no-install-recommends", *SYSTEM_PKGS]
    say("installing system packages: " + " ".join(cmd))
    subprocess.run(cmd, check=True)
    # agentcall runs its own Asterisk with its own configuration; the distribution's daemon is not needed.
    subprocess.run(["sudo", "systemctl", "disable", "--now", "asterisk.service"], check=False)


def system_asterisk_ok() -> bool:
    root = Path("/")
    return (root / "usr/sbin/asterisk").exists() and \
        (asterisk_libdir(root) / "asterisk/modules/chan_audiosocket.so").exists()


def asterisk_libdir(root: Path) -> Path:
    from .asterisk import libdir
    return libdir(root)


def system_asterisk_running() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", "asterisk"], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# -- files ----------------------------------------------------------------------------------------
def render(text: str, values: dict[str, str]) -> str:
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    left = re.findall(r"\{\{[A-Z_]+\}\}", text)
    if left:
        raise ValueError(f"unrendered placeholders: {sorted(set(left))}")
    return text


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def write_file(path: Path, text: str, mode: int = 0o644) -> bool:
    """Replace a generated file; never write through a symlink (an old install linked the unit into the
    checkout: writing through it would overwrite the template). Returns whether anything changed."""
    if path.exists() and not path.is_symlink() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.agentcall-tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    if path.is_symlink():
        path.unlink()
    os.replace(tmp, path)
    return True


def update_config(keys: dict) -> None:
    """Set a few keys in the owner's existing config, keeping everything else as written."""
    raw = json.loads(CONFIG.read_text())
    if all(raw.get(k) == v for k, v in keys.items()):
        return
    raw.update(keys)
    tmp = CONFIG.with_name(f".{CONFIG.name}.agentcall-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(raw, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, CONFIG)
    say(f"config updated: {', '.join(f'{k}={v}' for k, v in keys.items())}")


def language_from_env() -> str:
    lang = os.environ.get("LANG", "en").split(".")[0]
    return "en" if lang in ("", "C", "POSIX") else lang          # the whole locale: pt_PT is not pt_BR


def initial_config(args, asterisk_root: str, xvfb: str) -> dict:
    cfg = json.loads((CHECKOUT / "config.example.json").read_text())
    cfg.update(asterisk_root=asterisk_root, xvfb=xvfb, chrome=find_chrome(),        # None: looked up at each start
               ui_language=args.language or language_from_env())
    if args.dot_url:
        cfg["dot_url"] = args.dot_url
    cfg["rules"]["timezone"] = local_timezone()
    return cfg


def trunk_template() -> str:
    return (CHECKOUT / "trunk.example.json").read_text()


def unit_text() -> str:
    return render((CHECKOUT / "systemd/agentcall.service").read_text(),
                  {"CHECKOUT": str(CHECKOUT), "PYTHON": sys.executable or "/usr/bin/python3"})


def login_unit_text(name: str) -> str:
    # systemd treats percent signs as specifiers, even in quoted paths.
    def unit_path(path: Path | str) -> str:
        return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'

    return render((CHECKOUT / "systemd" / name).read_text(),
                  {"CHECKOUT": str(CHECKOUT).replace("%", "%%"), "PYTHON": unit_path(sys.executable or "/usr/bin/python3")})


def skill_values(cfg: dict) -> dict[str, str]:
    rules = cfg["rules"]
    quiet = rules.get("quiet_hours") or ["--", "--"]
    return {"AGENT_CALL": str(AGENT_CALL), "TIMEZONE": str(rules.get("timezone") or local_timezone()),
            "QUIET_FROM": quiet[0], "QUIET_TO": quiet[1],
            "PER_DAY": str(rules.get("initiative_per_day", DEFAULTS["rules"]["initiative_per_day"])),
            "COOLDOWN": str(rules.get("cooldown_minutes_after_missed", DEFAULTS["rules"]["cooldown_minutes_after_missed"]))}


def install_skill(cfg: dict, target: Path) -> None:
    src = CHECKOUT / "skills/call-owner"
    values = skill_values(cfg)
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        write_file(target / f.relative_to(src), render(f.read_text(), values))
    say(f"skill call-owner rendered into {target}")


def systemctl(*args: str) -> bool:
    """systemctl --user; False where there is no systemd (containers, chroots, WSL without systemd)."""
    if not shutil.which("systemctl"):
        return False
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# -- main -----------------------------------------------------------------------------------------
def choose_asterisk(args, existing: dict | None) -> str:
    """The Asterisk root to use; unpacks (again) when nothing usable is there or libraries are missing."""
    if args.system:
        return "/"
    ours = DATA / "asterisk-root"
    if existing and (Path(existing["asterisk_root"]) / "usr/sbin/asterisk").exists():
        root = Path(existing["asterisk_root"])
        if root == ours and doctor.asterisk_missing_libraries(root) and shutil.which("apt-get"):
            say("asterisk: libraries missing, unpacking the dependency packages again")
            unpack(ASTERISK_PKGS, ours, "asterisk", force=True)
        else:
            say(f"asterisk: kept {root}")
        return str(root)
    if system_asterisk_ok():
        say("asterisk: installed system-wide with chan_audiosocket, using it")
        if system_asterisk_running():
            say("asterisk: the distribution's asterisk daemon is running; agentcall runs its own. "
                "To free SIP ports: sudo systemctl disable --now asterisk")
        return "/"
    if shutil.which("apt-get"):
        return str(unpack(ASTERISK_PKGS, ours, "asterisk"))
    say("no apt-get: install Asterisk 20 with your package manager and set asterisk_root to \"/\" (README, 'Other systems')")
    return existing["asterisk_root"] if existing else str(Path(DEFAULTS["asterisk_root"]).expanduser())


def choose_xvfb(args, existing: dict | None) -> str:
    if args.system:
        return shutil.which("Xvfb") or "/usr/bin/Xvfb"
    ours = DATA / "xvfb/root"
    if existing and Path(existing["xvfb"]).exists():
        binary = existing["xvfb"]
        if display.unpacked_root(binary) == ours and doctor.xvfb_missing_libraries(binary) and shutil.which("apt-get"):
            say("xvfb: libraries missing, unpacking the dependency packages again")
            unpack(XVFB_PKGS, ours, "xvfb", force=True)
        else:
            say(f"xvfb: kept {binary}")
        return binary
    if shutil.which("Xvfb"):
        return shutil.which("Xvfb")
    if shutil.which("apt-get"):
        binary = str(unpack(XVFB_PKGS, ours, "xvfb") / "usr/bin/Xvfb")
        if not os.access(display.XKBCOMP, os.X_OK):
            say("xvfb: it needs /usr/bin/xkbcomp from the system: sudo apt-get install x11-xkb-utils (desktops have it)")
        return binary
    say("no apt-get: install Xvfb with your package manager and set \"xvfb\" in the config (README, 'Other systems')")
    return existing["xvfb"] if existing else str(Path(DEFAULTS["xvfb"]).expanduser())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="install.sh", description=__doc__.split("\n\n")[0])
    ap.add_argument("--system", action="store_true", help="install Asterisk, Xvfb and PipeWire with sudo apt-get")
    ap.add_argument("--dot-url", help="your dot's address, https://chatgpt.com/dots/...")
    ap.add_argument("--language", help="your ChatGPT account's language, e.g. en, ru, de, pt-BR (default: from $LANG)")
    ap.add_argument("--skill-dir", type=Path, help=f"where the dot's skill goes (default {CODEX}/skills/call-owner "
                                                     "when that ChatGPT/Codex home exists)")
    ap.add_argument("--codex-rules", action="store_true", help=f"also write {CODEX}/rules/agentcall.rules (optional)")
    ap.add_argument("--no-service", action="store_true", help="do not enable or start the systemd user service")
    ap.add_argument("--autostart-login", action="store_true",
                    help="at graphical login, open manual ChatGPT sign-in only when needed (opt-in)")
    ap.add_argument("--check", action="store_true", help="only run the doctor")
    args = ap.parse_args(argv)

    if args.check:
        rep = doctor.run()
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0 if rep["ok"] else 1
    if sys.version_info < (3, 12):
        say("Python 3.12 or later is needed")
        return 1

    # 1. Asterisk and Xvfb: what an existing config points at, and works, is kept.
    existing = load_config() if CONFIG.exists() else None
    if args.system:
        system_install()
    asterisk_root = choose_asterisk(args, existing)
    xvfb_binary = choose_xvfb(args, existing)

    # 2. config and trunk file (never overwritten; only the two paths above are corrected when they changed)
    if existing:
        update_config({"asterisk_root": asterisk_root, "xvfb": xvfb_binary}
                      if (asterisk_root, xvfb_binary) != (existing["asterisk_root"], existing["xvfb"]) else {})
        say(f"config kept: {CONFIG}")
    else:
        write_private(CONFIG, json.dumps(initial_config(args, asterisk_root, xvfb_binary), indent=1, ensure_ascii=False) + "\n")
        say(f"config written: {CONFIG}")
    cfg = load_config()
    trunk = Path(cfg["credentials"])
    if trunk.exists():
        say(f"trunk file kept: {trunk}")
    else:
        write_private(trunk, trunk_template())
        say(f"trunk file template written: {trunk} (mode 600) - put your SIP extension's login and password in it")
    trunk_ready = PLACEHOLDER not in trunk.read_text()

    # 3. systemd user unit for this checkout
    unit = UNIT_DIR / "agentcall.service"
    was_link = unit.is_symlink()
    if write_file(unit, unit_text()):
        say(f"unit written: {unit}" + (" (it was a link into the checkout)" if was_link else ""))
    if args.autostart_login:
        for name in ("agentcall-login.service", "agentcall-login.timer"):
            if write_file(UNIT_DIR / name, login_unit_text(name)):
                say(f"unit written: {UNIT_DIR / name}")
    if not systemctl("daemon-reload"):
        say(f"systemctl --user is not reachable here; start the service with: {AGENT_CALL} serve")
    else:
        if was_link and systemctl("is-enabled", "--quiet", "agentcall"):
            systemctl("reenable", "agentcall")              # the boot link pointed into the checkout too
        if args.no_service:
            say("service not enabled (--no-service)")
        elif not trunk_ready:
            say("service not started yet: fill in the trunk file, then: systemctl --user enable --now agentcall")
        elif systemctl("is-active", "--quiet", "agentcall"):
            systemctl("enable", "agentcall")
            say("service already running: left as it is (to load new code: systemctl --user restart agentcall)")
        else:
            ok = systemctl("enable", "--now", "agentcall")
            say("service enabled and started" if ok else "could not start the service: journalctl --user -u agentcall")
        if args.autostart_login and not args.no_service:
            if systemctl("enable", "agentcall-login.timer"):
                say("login check enabled for the next graphical session; no window opened now")
            else:
                say("could not enable login check: systemctl --user enable agentcall-login.timer")

    # 4. the dot's skill (and, if asked, the optional allow rule)
    target = args.skill_dir or (CODEX / "skills/call-owner" if CODEX.is_dir() else None)
    if target:
        install_skill(cfg, target)
    else:
        say(f"no {CODEX}: skill not installed; give the dot skills/call-owner/SKILL.md yourself, or use --skill-dir")
    if args.codex_rules:
        rules = CODEX / "rules/agentcall.rules"
        write_file(rules, render((CHECKOUT / "codex/agentcall.rules").read_text(), {"AGENT_CALL": str(AGENT_CALL)}))
        say(f"allow rule written: {rules}")

    # 5. what is still missing
    report = doctor.run(cfg)
    for c in report["checks"]:
        if not c["ok"]:
            say(f"{c['level']}: {c['check']}: {c.get('detail', '')} -> {c.get('fix', '')}")
    say("ready" if report["ok"] else f"{len(report['errors'])} thing(s) left before the first call (above)")
    say("next: agent-call login (sign in once), agent-call selftest, agent-call call --reason test  "
        f"[agent-call = {AGENT_CALL}]")
    return 0 if report["ok"] else 2
