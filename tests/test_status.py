"""GET /status follows a turn: thinking, in a tool, speaking, done; and jobs."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import controller as controller_mod
from claude_agent_sdk import ResultMessage, StreamEvent
from status import Status


def event(ev, parent=None):
    return StreamEvent(uuid="u", session_id="s", event=ev, parent_tool_use_id=parent)


def tool_start(name):
    return {"type": "content_block_start", "content_block": {"type": "tool_use", "name": name}}


def text(t):
    return {"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}


class FakeClient:
    def __init__(self, messages, status, seen):
        self.messages, self.status, self.seen = messages, status, seen

    async def receive_response(self):
        for m in self.messages:
            yield m
            self.seen.append(self.status.snapshot())


class StatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_spoken_turn(self):
        c = controller_mod.Controller.__new__(controller_mod.Controller)
        c.status = Status()
        c.status.turn_started("what's the weather", None, spoken=True)
        self.assertEqual(c.status.snapshot()["state"], "thinking")
        seen = []
        msgs = [event(tool_start("Bash")),
                event(tool_start("Read"), parent="sub"),   # a subagent's tool: ignored
                event(text("[happy]It's ")), event(text("sunny.")),
                ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                              is_error=False, num_turns=1, session_id="s", result="It's sunny.")]
        await c._consume(FakeClient(msgs, c.status, seen), None, None)
        self.assertEqual((seen[0]["state"], seen[0]["tool"]), ("thinking", "Bash"))
        self.assertEqual(seen[1]["tool"], "Bash")
        self.assertEqual((seen[3]["state"], seen[3]["reply"], seen[3]["tool"]),
                         ("speaking", "It's sunny.", None))
        c.status.turn_finished("It's sunny.")
        snap = c.status.snapshot()
        self.assertEqual((snap["state"], snap["heard"], snap["reply"]),
                         ("done", "what's the weather", "It's sunny."))
        self.assertIsNotNone(snap["finished_ago_s"])

    def test_a_text_turn_is_replying(self):
        s = Status()
        s.turn_started("hi", "discord", spoken=False)
        s.stream_event(text("hello"))
        self.assertEqual((s.snapshot()["state"], s.snapshot()["source"]), ("replying", "discord"))

    def test_jobs(self):
        s = Status()
        job = s.job_started("rebuild the index")
        s.job_tool(job, "Bash")
        self.assertEqual(s.snapshot()["jobs"][0]["description"], "rebuild the index")
        self.assertEqual(s.snapshot()["jobs"][0]["tool"], "Bash")
        s.job_finished(job)
        self.assertEqual(s.snapshot()["jobs"], [])

    def test_a_failed_turn_goes_idle(self):
        s = Status()
        s.turn_started("x", None, spoken=False)
        s.turn_failed()
        self.assertEqual(s.snapshot()["state"], "idle")


if __name__ == "__main__":
    unittest.main()
