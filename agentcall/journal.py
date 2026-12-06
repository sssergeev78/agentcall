"""One JSON line per call in ~/.local/state/agentcall/calls.jsonl, and the few call rules.

Rules (owner's, kept deliberately small): no automatic redial; an initiative
call respects quiet hours and a daily count; after an unanswered call, wait
before another initiative call. A call the owner asked for skips all of them.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agentcall"
LOG = STATE / "calls.jsonl"


def append(record: dict) -> None:
    """Append-only: an 'intent' line before dialing, a 'final' line after; lines are never rewritten."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def recent(hours: float = 24) -> list[dict]:
    if not LOG.exists():
        return []
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    out = []
    for line in LOG.read_text().splitlines():
        try:
            r = json.loads(line)
            if dt.datetime.fromisoformat(r["started"]) >= cutoff:
                out.append(r)
        except (ValueError, KeyError):
            pass
    return out


def local_timezone() -> str:
    """This machine's IANA time zone name (TZ, /etc/timezone, the /etc/localtime link), else UTC."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            candidates.append(link.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        if name:
            try:
                ZoneInfo(name)
                return name
            except (ValueError, KeyError, OSError):
                continue
    return "UTC"


def initiative_refusal(rules: dict, now: dt.datetime | None = None) -> str | None:
    """Why an initiative call may not start now, or None."""
    tz = ZoneInfo(rules.get("timezone") or local_timezone())
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    quiet = rules.get("quiet_hours")            # e.g. ["22:00", "08:00"]; null disables
    if quiet:
        start, end = (dt.time.fromisoformat(t) for t in quiet)
        t = now.time()
        if (start <= t or t < end) if start > end else (start <= t < end):
            return f"quiet hours {quiet[0]}-{quiet[1]}"
    lines = [r for r in recent(24) if r.get("initiative")]
    # Count dials, not attempts: an intent line (even without its final) or an old line without phases.
    dialed = {r["id"] for r in lines if "id" in r and r.get("phase", "intent") == "intent"}
    limit = rules.get("initiative_per_day", 3)
    if limit is not None and len(dialed) >= limit:
        return f"{limit} initiative calls in the last 24 h"
    finals = [r for r in lines if r.get("phase", "final") == "final" and r.get("dialed", True)]
    cooldown = rules.get("cooldown_minutes_after_missed", 10)
    if finals and cooldown:
        last = finals[-1]
        if last.get("result") != "answered":
            ago = now - dt.datetime.fromisoformat(last["started"]).astimezone(tz)
            if ago < dt.timedelta(minutes=cooldown):
                return f"last call was not answered {int(ago.total_seconds() // 60)} min ago"
    return None
