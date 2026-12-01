"""GET /status follows a turn: thinking, in a tool, speaking, done; and jobs."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import controller as controller_mod
from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent, TextBlock, ToolUseBlock
from status import Status, clean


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

    def test_job_detail_is_truncated_and_bounded(self):
        s = Status()
        job = s.job_started("tidy up", "word " * 1000)
        for i in range(20):
            s.job_tool(job, "Bash", {"command": "cat /etc/shadow", "description": f"step {i}"})
        s.job_text(job, "Halfway there.")
        s.job_text(job, "  ")
        snap = s.snapshot()["jobs"][0]
        self.assertEqual(len(snap["prompt"]), 1000)
        self.assertEqual([a["summary"] for a in snap["activity"]], [f"step {i}" for i in range(12, 20)])
        self.assertEqual(snap["progress"], "Halfway there.")
        self.assertEqual((snap["id"], snap["tool"]), (job, "Bash"))
        self.assertNotIn("shadow", str(snap))

    def test_credentials_are_redacted(self):
        for text in ("password=hunter2zz", "the password is hunter2zz", 'API_KEY: "hunter2zz"',
                     "--token hunter2zz", "https://me:hunter2zz@host/x",
                     "Authorization: Bearer hunter2zzhunter2zz", "sk-ant-hunter2zz-abcdef",
                     "key 0123456789abcdef0123456789abcdef",
                     "-----BEGIN OPENSSH PRIVATE KEY-----\nhunter2zz\n"):
            s = Status()
            job = s.job_started(text, text)
            s.job_tool(job, "WebSearch", {"query": text})
            s.job_text(job, text)
            shown = str(s.snapshot()["jobs"])
            self.assertIn("[redacted]", shown, text)
            self.assertNotIn("hunter2zz", shown, text)
            self.assertNotIn("0123456789abcdef", shown, text)
        self.assertEqual(clean("Check /mnt/fs1/workspace/homelab-guide/kb/index.md today", 200),
                         "Check /mnt/fs1/workspace/homelab-guide/kb/index.md today")

    async def test_a_background_job_reports_progress(self):
        c = controller_mod.Controller.__new__(controller_mod.Controller)
        c.status, c.settings = Status(), {}
        seen = []

        async def fake_query(prompt, options):
            yield AssistantMessage(content=[TextBlock(text="Looking."),
                                            ToolUseBlock(id="1", name="Read", input={"file_path": "/a/b.py"})],
                                   model="m")
            seen.append(c.status.snapshot()["jobs"][0])

        async def report(prompt):
            return ""

        c.prompt = report
        with mock.patch.object(controller_mod, "query", fake_query), \
                mock.patch.object(controller_mod, "build_background_options", lambda *a: None):
            await c._run_background("read it", "Read b.py", spoken=False)
        self.assertEqual((seen[0]["prompt"], seen[0]["progress"], seen[0]["activity"][0]["summary"]),
                         ("Read b.py", "Looking.", "b.py"))
        self.assertEqual(c.status.snapshot()["jobs"], [])

    def test_a_failed_turn_goes_idle(self):
        s = Status()
        s.turn_started("x", None, spoken=False)
        s.turn_failed()
        self.assertEqual(s.snapshot()["state"], "idle")


if __name__ == "__main__":
    unittest.main()
