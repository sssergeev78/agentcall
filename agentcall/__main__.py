"""agentcall: a ChatGPT dot calls its owner's phone in its own voice, and the owner can call the dot.

  python3 -m agentcall call [--initiative] [--reason TEXT]   start a call, returns at once
  python3 -m agentcall status                                 idle / dialing / ringing / talking, health, last call
  python3 -m agentcall end                                    hang up the current call
  python3 -m agentcall inspect                                dot page state and visible button labels
  python3 -m agentcall discover                               press the dot's call button once, record its controls
  python3 -m agentcall selftest                               audio through Chrome both ways, no phone
  python3 -m agentcall login                                  plain window on this computer's screen for the one-time sign-in
  python3 -m agentcall login-if-needed                        open manual sign-in only for a confirmed login problem
  python3 -m agentcall doctor                                 what this machine still needs, with the fix for each item
  python3 -m agentcall install [--system] ...                 set this machine up (what ./install.sh runs)
  python3 -m agentcall serve                                  the resident service (systemd user unit)
"""
from __future__ import annotations

import argparse
import json
import socket
import sys

from .service import SOCKET, serve


def ask(req: dict, timeout: float = 25) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(SOCKET))
            s.sendall((json.dumps(req) + "\n").encode())
            return json.loads(s.makefile().readline() or "{}")
    except (FileNotFoundError, ConnectionRefusedError) as e:
        return {"ok": False, "error": f"agentcall service is not running ({e})"}
    except (OSError, ValueError) as e:
        # The request may still be carried out: never repeat a `call` on this; ask `status` instead.
        return {"ok": False, "outcome": "unknown", "error": f"no reply in time ({e})", "next": "agent-call status"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentcall")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("call")
    c.add_argument("--reason", default="")
    c.add_argument("--initiative", action="store_true", help="the dot decided to call (quiet hours and daily limit apply)")
    for name in ("status", "end", "inspect", "selftest", "login", "login-if-needed", "discover", "serve", "doctor"):
        sub.add_parser(name)
    sub.add_parser("install", add_help=False)
    a, rest = p.parse_known_args(argv)
    if a.cmd == "install":
        from .installer import main as install
        return install(rest)
    if rest:
        p.error(f"unrecognized arguments: {' '.join(rest)}")
    if a.cmd == "serve":
        serve()
        return 0
    if a.cmd == "doctor":
        from .doctor import run
        rep = run()
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0 if rep["ok"] else 1
    req = {"cmd": a.cmd}
    if a.cmd == "call":
        req.update(reason=a.reason, initiative=a.initiative)
    rep = ask(req, timeout=70 if a.cmd in ("inspect", "selftest", "discover", "login-if-needed") else 5)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0 if rep.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
