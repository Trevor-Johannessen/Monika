"""What Monika is doing right now, for GET /status (the homescreen reads it).

In memory only, updated by the controller as a turn runs. Nothing here may
raise into a turn: a status that is briefly wrong costs nothing, a turn that
fails because of it would.
"""
import time

from speech import strip_mood_tag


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
        self.jobs = {}           # id -> {"description", "started_at", "tool"}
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

    def job_started(self, description):
        self._next_job += 1
        self.jobs[self._next_job] = {"description": description,
                                     "started_at": time.time(), "tool": None}
        return self._next_job

    def job_tool(self, job_id, name):
        if job_id in self.jobs:
            self.jobs[job_id]["tool"] = name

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
            "jobs": [{"description": j["description"], "tool": j["tool"],
                      "elapsed_s": round(now - j["started_at"], 1)}
                     for j in self.jobs.values()],
            "now": now,
        }
