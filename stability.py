"""Pick the ElevenLabs voice stability for each spoken sentence.

One `choice` question per sentence to the OpenAI Decisions API, through
router.py's helpers (same key file, request format and failure handling): how
expressive should this sentence sound? Lower stability is a wider emotional
range on Eleven v4. Any failure (no key, HTTP error, timeout, refusal, odd
answer) or a low-confidence answer gives DEFAULT. Every decision is logged to
~/.monika/routing.jsonl with kind "voice_stability".

voice_stability_mode: "off" (default: never called), "shadow" (ask and log,
speak with DEFAULT) or "on".

Voice expressiveness is a runtime setting (GET/POST /settings, kept in
~/.monika/voice.json): "default" is the behaviour above, untouched; "low" maps
the same choices into LOW_LEVELS (0.8 to 0.9) and falls back to LOW_DEFAULT
(0.85), so every sentence is flatter, including in shadow/off mode and in
whole-clip speech (generate_voice). low=True (a /prompt with low_emotion) does
the same for one streamed reply, whatever the setting.
"""

import json
from pathlib import Path

import router

DEFAULT = 0.7
LEVELS = {
    "very_expressive": 0.55,
    "expressive": 0.6,
    "neutral": DEFAULT,
    "calm": 0.8,
    "very_calm": 0.85,
}
CHOICES = [
    {"value": "very_expressive", "description": "Excited or thrilled: big news, celebration, "
                                                "a surprise."},
    {"value": "expressive", "description": "Upbeat, warm or playful: good news, a joke, "
                                           "enthusiasm, an alert that needs attention."},
    {"value": "neutral", "description": "Plain information: facts, answers, confirmations, "
                                        "instructions."},
    {"value": "calm", "description": "Gentle, serious or sympathetic: bad news, an apology, "
                                     "something sad."},
    {"value": "very_calm", "description": "Quiet and soothing: winding down, goodnight, "
                                          "a sleepy or hushed moment."},
]
MAX_TEXT = 600

EXPRESSIVENESS = ("default", "low")
LOW_DEFAULT = 0.85
LOW_LEVELS = {
    "very_expressive": 0.8,
    "expressive": 0.82,
    "neutral": LOW_DEFAULT,
    "calm": 0.88,
    "very_calm": 0.9,
}
PREFS_PATH = Path.home() / ".monika" / "voice.json"
_cached = None  # (path, value), so a sentence costs no file read


def expressiveness() -> str:
    """The voice expressiveness setting: "default" or "low". Never raises."""
    global _cached
    if _cached is None or _cached[0] != PREFS_PATH:
        try:
            value = json.loads(PREFS_PATH.read_text()).get("expressiveness")
        except (OSError, ValueError, AttributeError):
            value = None
        _cached = (PREFS_PATH, value if value in EXPRESSIVENESS else "default")
    return _cached[1]


def set_expressiveness(value: str) -> None:
    """Save the setting; raises ValueError for an unknown value, OSError on write."""
    global _cached
    if value not in EXPRESSIVENESS:
        raise ValueError(f"expressiveness must be one of {', '.join(EXPRESSIVENESS)}")
    PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PREFS_PATH.write_text(json.dumps({"expressiveness": value}))
    _cached = (PREFS_PATH, value)


def fallback(low=False):
    """The stability to use when none was chosen: None (the voice's own) by default."""
    return LOW_DEFAULT if low or expressiveness() == "low" else None


def _table(low=False):
    return (LOW_LEVELS, LOW_DEFAULT) if low or expressiveness() == "low" else (LEVELS, DEFAULT)


def mode(settings) -> str:
    value = settings.get("voice_stability_mode", "off")
    return value if value in ("off", "shadow", "on") else "off"


def _body(text, previous):
    evidence = f"Sentence to be spoken:\n{text[:MAX_TEXT]}"
    if previous:
        evidence += f"\n\nThe sentence spoken just before it, for context only:\n{previous[:MAX_TEXT]}"
    return {
        "model": router.MODEL,
        "input": evidence,
        "questions": [{
            "type": "choice",
            "name": "stability",
            "instructions": ("A home assistant is about to say this sentence aloud. Pick the "
                             "tone of voice it should be read in. Most sentences are neutral; "
                             "only pick another when the words clearly call for it."),
            "choices": CHOICES,
        }],
    }


async def choose(settings, text, previous=None, low=False) -> float:
    """The stability to speak `text` with. Never raises; logs the decision."""
    current = mode(settings)
    levels, default = _table(low)
    if current == "off":
        return default
    timeout = settings.get("voice_stability_timeout_ms", 800) / 1000
    decision = await router.ask(_body(text or "", previous or ""), tuple(LEVELS), timeout)
    if decision.tier is not None and decision.confidence < settings.get("router_threshold", 0.6):
        decision.tier, decision.outcome = "neutral", "low_confidence"
    picked = levels[decision.tier] if decision.tier else default
    actual = picked if current == "on" else default
    router.record(settings, "voice_stability", decision, picked, actual, run_mode=current)
    return actual
