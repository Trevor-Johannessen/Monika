"""One amber sweep on the room's LED strip per running background job.

led-server draws effects on one layer over each other rather than adding them,
so two full-strip scanners would just hide one another. Instead the strip is
split into one slice per job, each with its own scanner in the familiar
"working" style (the same look as POST /v1/status {"state": "working"}), and
every other slice mirrored so neighbouring sweeps are easy to tell apart.

Slot 1 uses the status key `agent-status`, so it replaces (and is cleared like)
the agent's own working status; further slots are `agent-status-2`, `-3`, ...
"""
import re

import requests

KEY = "agent-status"
LAYER = "ambient"
# led-server's STATUS_STYLES["working"], so a job looks like it always has.
WORKING = {"pattern": "scanner", "colors": ["#FFB000"], "speed": 45,
           "intensity": 30, "brightness": 55}
_SLOT = re.compile(rf"^{KEY}(?:-(\d+))?$")


def key(slot: int) -> str:
    return KEY if slot == 1 else f"{KEY}-{slot}"


def show(url: str, jobs: int, timeout: float = 2.0):
    """Draw `jobs` sweeps (none = clear them). Raises on HTTP trouble."""
    url = url.rstrip("/")
    for i in range(jobs):
        # The last slice runs to the end, so rounding never leaves a gap.
        segment = {"start_pct": 100.0 * i / jobs}
        if i < jobs - 1:
            segment["length_pct"] = 100.0 / jobs
        requests.post(f"{url}/v1/effects", timeout=timeout, json={
            **WORKING, "layer": LAYER, "key": key(i + 1), "replace": False,
            "reverse": i % 2 == 1, "segment": segment,
        }).raise_for_status()
    # Drop the sweeps of jobs that have finished.
    state = requests.get(f"{url}/v1/state", timeout=timeout)
    state.raise_for_status()
    for effect in state.json().get("effects", []):
        m = _SLOT.match(effect.get("key") or "")
        if m and effect.get("layer") == LAYER and int(m.group(1) or 1) > jobs:
            requests.delete(f"{url}/v1/effects/{effect['id']}", timeout=timeout)
