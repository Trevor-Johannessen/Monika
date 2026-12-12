"""Mute: keep Monika quiet in the room, for a while or until turned off.

Three modes. "off" is normal. "text": nothing is spoken in the room; replies
to room turns, background-job announcements and say-tool lines (so timers too)
are posted to Discord instead. "full": nothing is spoken and nothing is sent.
Turns still run and are still logged either way.

Mute only covers the room. A turn from a source with a notify URL (Discord,
including its voice channel) is answered there as usual.

A turn that starts unmuted is spoken to the end, so "mute yourself" still gets
a short spoken confirmation. A turn that starts muted stays quiet until mute is
turned off, so the "unmuted" confirmation is heard.

Set by the set_mute tool (voice) and POST /settings (the home screen), kept
in ~/.monika/mute.json with its expiry time so a restart keeps it.
"""

import json
import time
from pathlib import Path

import requests

MODES = ("off", "text", "full")
STATE_PATH = Path.home() / ".monika" / "mute.json"
_cached = None  # (path, mode, until), so a sentence or status poll costs no file read


def _load():
    global _cached
    if _cached is None or _cached[0] != STATE_PATH:
        try:
            data = json.loads(STATE_PATH.read_text())
            mode, until = data.get("mode"), data.get("until")
        except (OSError, ValueError, AttributeError):
            mode, until = "off", None
        if mode not in MODES or not isinstance(until, (int, float, type(None))):
            mode, until = "off", None
        _cached = (STATE_PATH, mode, until)
    return _cached[1], _cached[2]


def state() -> dict:
    """{"mode", "until" (epoch seconds or None), "remaining_s"}. Never raises."""
    mode, until = _load()
    if mode == "off" or (until is not None and until <= time.time()):
        return {"mode": "off", "until": None, "remaining_s": None}
    return {"mode": mode, "until": until,
            "remaining_s": None if until is None else round(until - time.time())}


def mode() -> str:
    return state()["mode"]


def set_mode(value: str, minutes=None) -> dict:
    """Mute ("text"/"full") for `minutes`, or until turned off when None; "off"
    unmutes. Raises ValueError for a bad value, OSError on write."""
    global _cached
    if value not in MODES:
        raise ValueError(f"mute must be one of {', '.join(MODES)}")
    if minutes is not None and (isinstance(minutes, bool)
                                or not isinstance(minutes, (int, float)) or minutes <= 0):
        raise ValueError("minutes must be a positive number")
    until = time.time() + minutes * 60 if minutes and value != "off" else None
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps({"mode": value, "until": until}))
    _cached = (STATE_PATH, value, until)
    return state()


def applies(settings, source) -> bool:
    """Whether a turn from `source` is a room turn, the only kind mute covers."""
    return not (source and settings.get("notify_urls", {}).get(source))


def post_text(settings, text: str) -> None:
    """Text mute: send what would have been said to Discord. Blocking; never
    raises. Goes to mute_discord_reply_to, or discord-server's default
    channel (#monika) when that is null."""
    url = settings.get("notify_urls", {}).get("discord")
    if not url or not (text or "").strip():
        return
    try:
        _post(url, {"text": text, "reply_to": settings.get("mute_discord_reply_to")})
    except Exception as exc:
        print(f"Could not post the muted reply to Discord: {exc!r}")


def _post(url, body):
    requests.post(url, json=body, timeout=30)
