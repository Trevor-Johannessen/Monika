"""Pending spoken timers, for GET /status (the homescreen shows them).

A timer is an at(1) job made by the `timer` skill: a scheduler job whose
prompt says 'Announce out loud: "<message>"'. The scheduler skill's
`schedule.py list` already knows how to read the queue on sys1, so this runs
it rather than talking to at itself.

That costs an ssh to sys1, and /status is polled every second, so the list is
refreshed in a thread at most every REFRESH_S and /status only ever reads the
last answer. Nothing here raises: a failed refresh keeps the previous list.
"""
import os
import re
import subprocess
import threading
import time
from datetime import datetime

SCHEDULE = os.path.expanduser("~/.claude/skills/scheduler/schedule.py")
REFRESH_S = 10
ANNOUNCE = re.compile(r'Announce out loud: "(.*)"\s*$')

_timers = []
_fetched = 0.0
_lock = threading.Lock()


def parse(listing):
    """`schedule.py list` lines (id, fire time, message) -> the timers among them."""
    out = []
    for line in listing.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        match = ANNOUNCE.search(parts[2])
        try:
            # at prints the time in sys1's zone, which is deploy1's (America/New_York).
            at = datetime.strptime(parts[1], "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            continue
        if match:
            out.append({"id": int(parts[0]), "at": at, "message": match.group(1)})
    return sorted(out, key=lambda t: t["at"])


def _refresh():
    global _timers
    try:
        res = subprocess.run(["python3", SCHEDULE, "list"], capture_output=True, text=True, timeout=20)
        if res.returncode == 0:
            _timers = parse(res.stdout)
    except Exception:
        pass
    finally:
        _lock.release()


def pending():
    """Timers still to fire, soonest first. Starts a refresh when the list is
    old; never waits for one."""
    global _fetched
    if time.time() - _fetched > REFRESH_S and _lock.acquire(blocking=False):
        _fetched = time.time()
        threading.Thread(target=_refresh, daemon=True).start()
    # A fired job stays in atq while its turn runs, so drop anything past due.
    now = time.time()
    return [t for t in _timers if t["at"] > now]
