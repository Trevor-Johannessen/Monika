"""Route requests with the OpenAI Decisions API.

One `choice` question to gpt-6-luna. Background jobs and sub-agents get a model
tier (light, standard or heavy); main turns, which always run on one model, get
a thinking effort (low, medium, high or xhigh). Any failure (no key, HTTP
error, timeout, refusal, odd answer) returns no answer, and the caller keeps
today's behaviour; an answer below the threshold is the middle option.
Every decision is logged to ~/.monika/routing.jsonl.

router_mode: "off" (default: never called), "shadow" (ask and log, change
nothing) or "on".
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

import credentials

URL = "https://api.openai.com/v1/decisions"
MODEL = "gpt-6-luna"
KEY_FILE = "openai-decisions.key"
LOG_PATH = Path.home() / ".monika" / "routing.jsonl"

TIERS = ("light", "standard", "heavy")
DEFAULT_MODELS = {"light": "claude-haiku-5-5", "standard": "claude-sonnet-5-5",
                  "heavy": "claude-opus-5-5"}
# What the Task/Agent tool's `model` input takes.
ALIASES = {"light": "haiku", "standard": "sonnet", "heavy": "opus"}

# Sub-agent prompts can be long; the opening says what the job is.
MAX_TEXT = 4000
MAX_CONTEXT = 600

KINDS = {
    "turn": "a message the user said or typed to their home assistant",
    "background": "a job the home assistant handed to a background worker",
    "subagent": "a task the assistant handed to a sub-agent",
}

CHOICES = [
    {"value": "light", "description": "Chat, a quick lookup, a single tool call, device control "
                                      "(lights, music, timers), reading back stored facts."},
    {"value": "standard", "description": "Multi-step work, research across sources, writing or "
                                         "summarising, planning, comparing options."},
    {"value": "heavy", "description": "Writing, changing, debugging or reviewing code; system "
                                      "design; infrastructure or server changes."},
]

# Main turns: how hard to think. Never "max".
EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_EFFORT = "medium"
EFFORT_CHOICES = [
    {"value": "low", "description": "Chat, a quick lookup, a single tool call, device control "
                                    "(lights, music, timers), reading back stored facts."},
    {"value": "medium", "description": "A few steps or tools, a short explanation, a simple "
                                       "plan, or a reply that needs some care."},
    {"value": "high", "description": "Multi-step work, research across sources, writing or "
                                     "summarising, planning, comparing options."},
    {"value": "xhigh", "description": "Hard reasoning: writing, changing, debugging or reviewing "
                                      "code; system design; infrastructure or server changes."},
]


@dataclass
class Decision:
    tier: str | None          # None: fall back to today's behaviour
    outcome: str              # ok, low_confidence, no_key, timeout, error, refusal, bad_answer
    confidence: float | None = None
    latency_ms: int = 0


def mode(settings) -> str:
    value = settings.get("router_mode", "off")
    return value if value in ("off", "shadow", "on") else "off"


def models(settings) -> dict:
    return {**DEFAULT_MODELS, **(settings.get("router_models") or {})}


def _evidence(text, context, attachments):
    evidence = f"Request:\n{text[:MAX_TEXT]}"
    if context:
        evidence += f"\n\nPrevious exchange, for context only:\n{context[:MAX_CONTEXT]}"
    if attachments:
        evidence += f"\n\nAttached files: {', '.join(attachments)}"
    return evidence


def _body(text, kind, context, attachments):
    return {
        "model": MODEL,
        "input": _evidence(text, context, attachments),
        "questions": [{
            "type": "choice",
            "name": "tier",
            "instructions": (f"The request is {KINDS[kind]}. How capable a model does it need "
                             "to be handled well? Pick the lightest tier that will do it well."),
            "choices": CHOICES,
        }],
    }


def _post(key, body, timeout):
    """The HTTP call, on its own so tests can replace it. -> parsed JSON"""
    r = requests.post(URL, headers={"Authorization": f"Bearer {key}"}, json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()


def read_key():
    """The Decisions API key, or None when it is missing or not one ASCII token."""
    key = credentials.read_key(KEY_FILE)
    # Junk in the file would end up in a header and possibly an error message.
    if not key or not key.isascii() or len(key.split()) != 1:
        return None
    return key


def _answer(body, valid, timeout) -> Decision:
    """Post one single-question body; the answer if it is one of `valid`."""
    key = read_key()
    if key is None:
        return Decision(None, "no_key")
    try:
        data = _post(key, body, timeout)
    except requests.Timeout:
        return Decision(None, "timeout")
    except Exception:
        return Decision(None, "error")
    answer = ((data or {}).get("answers") or [{}])[0]
    if answer.get("type") == "refusal":
        return Decision(None, "refusal")
    choice, confidence = answer.get("choice"), answer.get("confidence")
    if choice not in valid or not isinstance(confidence, (int, float)):
        return Decision(None, "bad_answer")
    return Decision(choice, "ok", confidence)


async def ask(body, valid, timeout) -> Decision:
    """Ask one choice question. Never raises; a slow answer counts as a timeout."""
    start = time.monotonic()
    try:
        # requests' timeout is per socket operation, so cap the whole call too.
        decision = await asyncio.wait_for(asyncio.to_thread(_answer, body, valid, timeout), timeout)
    except asyncio.TimeoutError:
        decision = Decision(None, "timeout")
    except Exception:
        decision = Decision(None, "error")
    decision.latency_ms = round((time.monotonic() - start) * 1000)
    return decision


async def decide(settings, text, kind, context="", attachments=()) -> Decision:
    """Ask for a tier. Never raises; a slow answer counts as a timeout."""
    timeout = settings.get("router_timeout_ms", 800) / 1000
    threshold = settings.get("router_threshold", 0.6)
    decision = await ask(_body(text or "", kind, context, list(attachments)), TIERS, timeout)
    if decision.tier is not None and decision.confidence < threshold:
        decision.tier, decision.outcome = "standard", "low_confidence"
    return decision


def _effort_body(text, context, attachments):
    return {
        "model": MODEL,
        "input": _evidence(text, context, attachments),
        "questions": [{
            "type": "choice",
            "name": "effort",
            "instructions": (f"The request is {KINDS['turn']}. How hard does the assistant need "
                             "to think to handle it well? Pick the lowest effort that will do "
                             "it well."),
            "choices": EFFORT_CHOICES,
        }],
    }


async def decide_effort(settings, text, context="", attachments=()) -> Decision:
    """Ask how hard a main turn should think. Decision.tier is the effort.

    Never raises; below the threshold the answer is the default effort.
    """
    timeout = settings.get("router_timeout_ms", 800) / 1000
    threshold = settings.get("router_threshold", 0.6)
    decision = await ask(_effort_body(text or "", context, list(attachments)), EFFORTS, timeout)
    if decision.tier is not None and decision.confidence < threshold:
        decision.tier, decision.outcome = turn_effort(settings), "low_confidence"
    return decision


def turn_effort(settings) -> str:
    """The effort a main turn runs at when the router does not pick one."""
    value = settings.get("turn_effort", DEFAULT_EFFORT)
    return value if value in EFFORTS else DEFAULT_EFFORT


def record(settings, kind, decision: Decision, model, actual, run_mode=None):
    """Append one decision to the log. model: the router's pick; actual: what ran.

    run_mode: the mode to log, for a caller with a setting other than router_mode.
    """
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "kind": kind, "mode": run_mode or mode(settings), "tier": decision.tier,
                "outcome": decision.outcome, "confidence": decision.confidence,
                "latency_ms": decision.latency_ms, "model": model, "actual": actual,
            }) + "\n")
    except Exception:
        pass


async def background_model(settings, prompt, coding) -> str:
    """The model for a background job. The coding flag is the fallback."""
    fallback = (settings.get("coding_model", "claude-opus-5-5") if coding
                else settings.get("default_model", "claude-haiku-5-5"))
    current = mode(settings)
    if current == "off":
        return fallback
    decision = await decide(settings, prompt, "background")
    if decision.tier is None or (decision.outcome == "low_confidence" and coding):
        # Unsure is no reason to take Opus away from a job flagged as coding.
        choice = fallback
    else:
        choice = models(settings)[decision.tier]
    actual = choice if current == "on" else fallback
    record(settings, "background", decision, choice, actual)
    return actual


def subagent_hook(settings):
    """PreToolUse hook for Task/Agent: route the prompt, set input.model."""

    async def route_subagent(input_data, tool_use_id, context):
        tool_input = input_data.get("tool_input") or {}
        current = mode(settings)
        # A model named by the caller wins; forks ignore model overrides.
        if current == "off" or tool_input.get("model") or tool_input.get("subagent_type") == "fork":
            return {}
        decision = await decide(settings, tool_input.get("prompt", ""), "subagent")
        alias = ALIASES.get(decision.tier) if decision.tier else None
        applied = current == "on" and alias is not None
        record(settings, "subagent", decision, alias, alias if applied else None)
        if not applied:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {**tool_input, "model": alias},
        }}

    return route_subagent
