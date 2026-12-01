"""What Monika is doing right now, for GET /status (the homescreen reads it).

In memory only, updated by the controller as a turn runs. Nothing here may
raise into a turn: a status that is briefly wrong costs nothing, a turn that
fails because of it would.
"""
import os
import re
import time

from speech import strip_mood_tag

# How much of a background job /status shows.
PROMPT_MAX = 1000
PROGRESS_MAX = 600
SUMMARY_MAX = 120
ACTIVITY_MAX = 8

# /status is open to the network and job text is free-form, so anything that
# looks like a credential is blanked. This errs on the side of hiding too much.
_SECRETS = [(re.compile(pattern, flags), repl) for pattern, repl, flags in (
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
     "[redacted]", re.S),
    # user:password@ in a URL
    (r"(://)[^/\s:@]*:[^/\s@]+@", r"\1[redacted]@", 0),
    (r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 [redacted]", re.I),
    # password=x, API_KEY: "x", --token x, "the password is x"
    (r"((?:password|passwd|passcode|pwd|secret|token|api[_-]?key|access[_-]?key|credential|authorization|cookie)"
     r"[\w-]*[\"']?(?:\s*[:=]\s*|\s+is\s+)|--(?:password|token|secret|api-key)\s+)"
     r"(?!(?:Bearer|Basic) )(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&]+)", r"\1[redacted]", re.I),
    # well-known key shapes
    (r"\b(?:sk-|sk_|ghp_|gho_|ghs_|github_pat_|xox[abprs]-|AKIA|AIza|ya29\.|eyJ)[A-Za-z0-9._-]{12,}",
     "[redacted]", 0),
    # any other long run mixing letters and digits (hex digests, random keys)
    (r"(?<![A-Za-z0-9+_=-])(?=[A-Za-z0-9+_=-]*[0-9])(?=[A-Za-z0-9+_=-]*[A-Za-z])[A-Za-z0-9+_=-]{32,}",
     "[redacted]", 0),
)]


def clean(text, limit):
    """Redact, then truncate (that order, so a cut can't expose half a key)."""
    text = str(text or "").strip()
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def summarize_tool(name, args):
    """One line on what a tool call is for. Never a command or its output."""
    if not isinstance(args, dict):
        return ""
    if name in ("Bash", "Task", "Agent"):
        text = args.get("description")
    elif name == "WebSearch":
        text = args.get("query")
    elif name == "Skill":
        text = args.get("skill")
    elif name in ("Read", "Write", "Edit"):
        text = os.path.basename(str(args.get("file_path") or ""))
    else:
        text = ""
    return clean(text, SUMMARY_MAX)


class Status:
    def __init__(self):
        self.state = "idle"      # idle | thinking | speaking | replying | done
        self.heard = None        # the prompt as the user gave it
        self.source = None       # attributes.source ("discord", ...), None for the room
        self.reply = ""
        self.tool = None         # the tool the turn is in, None between tools
        self.started_at = None
        self.finished_at = None
        self._spoken = False
        self.jobs = {}           # id -> see job_started
        self._next_job = 0

    # -- the turn -----------------------------------------------------------

    def turn_started(self, heard, source, spoken):
        self.state = "thinking"
        self.heard = heard
        self.source = source
        self.reply = ""
        self.tool = None
        self._spoken = spoken
        self.started_at = time.time()
        self.finished_at = None

    def stream_event(self, event):
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self.tool = block.get("name")
                self.state = "thinking"
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                self.reply += delta.get("text", "")
                self.tool = None
                self.state = "speaking" if self._spoken else "replying"

    def turn_finished(self, reply):
        self.state = "done"
        self.reply = reply
        self.tool = None
        self.finished_at = time.time()

    def turn_failed(self):
        self.state = "idle"
        self.tool = None
        self.finished_at = time.time()

    # -- background jobs ----------------------------------------------------

    def job_started(self, description, prompt=""):
        self._next_job += 1
        self.jobs[self._next_job] = {"description": clean(description, SUMMARY_MAX),
                                     "prompt": clean(prompt, PROMPT_MAX),
                                     "started_at": time.time(), "tool": None,
                                     "activity": [], "progress": ""}
        return self._next_job

    def job_tool(self, job_id, name, args=None):
        job = self.jobs.get(job_id)
        if job:
            job["tool"] = name
            job["activity"] = job["activity"][1 - ACTIVITY_MAX:] + [
                {"tool": name, "summary": summarize_tool(name, args), "at": time.time()}]

    def job_text(self, job_id, text):
        """The latest thing the worker wrote."""
        if job_id in self.jobs and str(text or "").strip():
            self.jobs[job_id]["progress"] = clean(text, PROGRESS_MAX)

    def job_finished(self, job_id):
        self.jobs.pop(job_id, None)

    # -- the endpoint -------------------------------------------------------

    def snapshot(self):
        now = time.time()
        _, reply = strip_mood_tag(self.reply)
        return {
            "state": self.state,
            "heard": self.heard,
            "source": self.source,
            "reply": reply,
            "tool": self.tool,
            "elapsed_s": round((self.finished_at or now) - self.started_at, 1)
                         if self.started_at else None,
            "finished_ago_s": round(now - self.finished_at, 1) if self.finished_at else None,
            "jobs": [{"id": job_id, **j, "activity": list(j["activity"]),
                      "elapsed_s": round(now - j["started_at"], 1)}
                     for job_id, j in self.jobs.items()],
            "now": now,
        }
