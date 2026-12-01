"""Pick the ElevenLabs voice stability for each spoken sentence.

One `choice` question per sentence to the OpenAI Decisions API, through
router.py's helpers (same key file, request format and failure handling): how
expressive should this sentence sound? Lower stability is a wider emotional
range on Eleven v4. Any failure (no key, HTTP error, timeout, refusal, odd
answer) or a low-confidence answer gives DEFAULT. Every decision is logged to
~/.monika/routing.jsonl with kind "voice_stability".

voice_stability_mode: "off" (default: never called), "shadow" (ask and log,
speak with DEFAULT) or "on".
"""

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


async def choose(settings, text, previous=None) -> float:
    """The stability to speak `text` with. Never raises; logs the decision."""
    current = mode(settings)
    if current == "off":
        return DEFAULT
    timeout = settings.get("voice_stability_timeout_ms", 800) / 1000
    decision = await router.ask(_body(text or "", previous or ""), tuple(LEVELS), timeout)
    if decision.tier is not None and decision.confidence < settings.get("router_threshold", 0.6):
        decision.tier, decision.outcome = "neutral", "low_confidence"
    picked = LEVELS[decision.tier] if decision.tier else DEFAULT
    actual = picked if current == "on" else DEFAULT
    router.record(settings, "voice_stability", decision, picked, actual, run_mode=current)
    return actual
