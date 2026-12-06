"""The invisible X display for the dot's Chrome: Xvfb from the system, or unpacked under $HOME by the installer.

An unpacked Xvfb needs its unpacked libraries on LD_LIBRARY_PATH, and keyboard data from its own root when
the system has none. Its keymap compiler is built in as /usr/bin/xkbcomp and cannot be moved: that one file
must come from the system (x11-xkb-utils; desktops have it).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from .asterisk import library_path

XKBCOMP = "/usr/bin/xkbcomp"
SYSTEM_XKB = Path("/usr/share/X11/xkb")


def unpacked_root(xvfb: str | Path) -> Path | None:
    """<root> for <root>/usr/bin/Xvfb when root is not the system itself."""
    p = Path(xvfb)
    if p.parts[-3:-1] == ("usr", "bin"):
        root = p.parents[2]
        if root != Path("/"):
            return root
    return None


def command(xvfb: str, display: str, screen: str = "1280x900x24") -> tuple[list[str], dict]:
    """argv and environment that start this Xvfb the way the service does."""
    argv = [xvfb, display, "-screen", "0", screen, "-nolisten", "tcp"]
    env = dict(os.environ)
    root = unpacked_root(xvfb)
    if root:
        env["LD_LIBRARY_PATH"] = library_path(root)
        own = root / "usr/share/X11/xkb"
        if not SYSTEM_XKB.is_dir() and own.is_dir():
            argv += ["-xkbdir", str(own)]
    return argv, env


def socket_path(display: str) -> Path:
    return Path(f"/tmp/.X11-unix/X{display.lstrip(':')}")


def start(xvfb: str, display: str, log) -> subprocess.Popen:
    argv, env = command(xvfb, display)
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def wait(proc: subprocess.Popen, display: str, timeout: float = 5) -> bool:
    sock = socket_path(display)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock.exists():
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.1)
    return sock.exists()


def free_display(first: int = 90, last: int = 99) -> str | None:
    for n in range(first, last + 1):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return f":{n}"
    return None


def probe(xvfb: str, timeout: float = 5) -> tuple[bool, str]:
    """Start this Xvfb on a free display for a moment: the only real proof that it works here."""
    display = free_display()
    if not display:
        return False, "no free display between :90 and :99"
    argv, env = command(xvfb, display, screen="320x240x24")
    try:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"
    ok = wait(proc, display, timeout)
    proc.terminate()
    try:
        out = proc.communicate(timeout=5)[0].decode(errors="replace")
    except subprocess.TimeoutExpired:
        proc.kill()
        out = proc.communicate()[0].decode(errors="replace")
    if ok:
        return True, f"started on {display}"
    lines = [ln for ln in out.splitlines() if ln.strip() and "could not be created" not in ln]
    return False, " | ".join(lines[-3:])[:300] or f"exit {proc.returncode}"
