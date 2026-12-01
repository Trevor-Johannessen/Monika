"""Model routing: fallbacks, shadow vs on, the turn hook and the sub-agent hook.

The Decisions API is never called: router._post (the HTTP layer) is replaced.
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import controller as controller_mod
import orchestrationAgent as agent
import router
from claude_agent_sdk import ResultMessage
from prompt import Prompt

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"
SETTINGS = {"default_model": SONNET, "escalation_model": SONNET, "coding_model": OPUS,
            "router_threshold": 0.6, "router_timeout_ms": 800}


def answer(tier, confidence=0.9):
    return {"answers": [{"type": "choice", "name": "tier", "choice": tier,
                         "confidence": confidence}]}


class RouterCase(unittest.TestCase):
    """A key on disk, a temp log, and a fake HTTP layer recording its calls."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "creds").mkdir()
        (tmp / "creds" / router.KEY_FILE).write_text("sk-test\n")
        self.calls = []
        self.reply = answer("light")
        self.patches = [
            mock.patch.dict(os.environ, {"MONIKA_CREDENTIALS_DIR": str(tmp / "creds"),
                                         "MONIKA_CONVERSATIONS_DIR": str(tmp / "conv")}),
            mock.patch.object(router, "LOG_PATH", tmp / "routing.jsonl"),
            mock.patch.object(router, "_post", self.fake_post),
            mock.patch.object(controller_mod, "STATE_PATH", tmp / "state.json"),
            mock.patch.object(controller_mod, "REMINDERS_DIR", str(tmp / "none")),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def fake_post(self, key, body, timeout):
        self.calls.append((key, body, timeout))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def log(self):
        if not router.LOG_PATH.exists():
            return []
        return [json.loads(line) for line in router.LOG_PATH.read_text().splitlines()]

    def decide(self, text="turn the lights off", kind="turn", **settings):
        return asyncio.run(router.decide({**SETTINGS, **settings}, text, kind))


class DecideTests(RouterCase):

    def test_a_confident_answer_is_the_tier(self):
        self.reply = answer("heavy", 0.95)
        d = self.decide()
        self.assertEqual((d.tier, d.outcome, d.confidence), ("heavy", "ok", 0.95))

    def test_the_request_is_one_choice_question(self):
        self.decide("x" * 10000)
        key, body, timeout = self.calls[0]
        self.assertEqual((key, body["model"], timeout), ("sk-test", "gpt-6-luna", 0.8))
        (q,) = body["questions"]
        self.assertEqual(q["type"], "choice")
        self.assertEqual([c["value"] for c in q["choices"]], ["light", "standard", "heavy"])
        self.assertLess(len(body["input"]), router.MAX_TEXT + 100)

    def test_low_confidence_is_standard(self):
        self.reply = answer("light", 0.4)
        d = self.decide()
        self.assertEqual((d.tier, d.outcome), ("standard", "low_confidence"))

    def test_failures_mean_no_tier(self):
        for reply, outcome in [
            (requests.Timeout(), "timeout"),
            (requests.HTTPError("429"), "error"),
            (ValueError("not json"), "error"),
            ({"answers": [{"type": "refusal", "name": "tier"}]}, "refusal"),
            ({"answers": []}, "bad_answer"),
            (answer("enormous"), "bad_answer"),
        ]:
            self.reply = reply
            d = self.decide()
            self.assertEqual((d.tier, d.outcome), (None, outcome), reply)

    def test_no_key_means_no_tier_and_no_call(self):
        (Path(os.environ["MONIKA_CREDENTIALS_DIR"]) / router.KEY_FILE).unlink()
        d = self.decide()
        self.assertEqual((d.tier, d.outcome, self.calls), (None, "no_key", []))

    def test_a_slow_answer_is_a_timeout(self):
        def slow(key, body, timeout):
            time.sleep(0.3)
            return answer("light")
        with mock.patch.object(router, "_post", slow):
            d = self.decide(router_timeout_ms=50)
        self.assertEqual((d.tier, d.outcome), (None, "timeout"))
        self.assertLess(d.latency_ms, 250)

    def test_logging_never_raises(self):
        with mock.patch.object(router, "LOG_PATH", Path("/proc/nope/routing.jsonl")):
            router.record(SETTINGS, "turn", router.Decision("light", "ok", 0.9), HAIKU, HAIKU)

    def test_a_decision_is_logged(self):
        router.record({**SETTINGS, "router_mode": "shadow"}, "turn",
                      router.Decision("light", "ok", 0.9, 120), HAIKU, SONNET)
        (entry,) = self.log()
        self.assertEqual({k: entry[k] for k in ("kind", "mode", "tier", "confidence", "latency_ms",
                                                "model", "actual")},
                         {"kind": "turn", "mode": "shadow", "tier": "light", "confidence": 0.9,
                          "latency_ms": 120, "model": HAIKU, "actual": SONNET})


class BackgroundTests(RouterCase):

    def model(self, mode, coding=False):
        return asyncio.run(router.background_model({**SETTINGS, "router_mode": mode},
                                                   "fix the bug", coding))

    def test_off_asks_nobody(self):
        self.assertEqual((self.model("off"), self.model("off", True)), (SONNET, OPUS))
        self.assertEqual((self.calls, self.log()), ([], []))

    def test_shadow_logs_the_pick_but_keeps_todays_model(self):
        self.reply = answer("heavy")
        self.assertEqual(self.model("shadow"), SONNET)
        self.assertEqual((self.log()[0]["model"], self.log()[0]["actual"]), (OPUS, SONNET))

    def test_on_uses_the_pick(self):
        self.reply = answer("heavy")
        self.assertEqual(self.model("on"), OPUS)
        self.reply = answer("light")
        self.assertEqual(self.model("on", coding=True), HAIKU)

    def test_on_falls_back_to_the_coding_flag(self):
        self.reply = requests.Timeout()
        self.assertEqual((self.model("on"), self.model("on", True)), (SONNET, OPUS))

    def test_unsure_does_not_take_opus_from_a_coding_job(self):
        self.reply = answer("light", 0.3)
        self.assertEqual((self.model("on"), self.model("on", True)), (SONNET, OPUS))

    def test_thinking_follows_the_model(self):
        self.assertEqual(agent.build_background_options(SETTINGS, False, OPUS).thinking,
                         {"type": "adaptive"})
        self.assertEqual(agent.build_background_options(SETTINGS, True, HAIKU).thinking,
                         {"type": "disabled"})
        opts = agent.build_background_options(SETTINGS, True)
        self.assertEqual((opts.model, opts.thinking), (OPUS, {"type": "adaptive"}))


class SubagentHookTests(RouterCase):

    def run_hook(self, mode, **tool_input):
        hook = router.subagent_hook({**SETTINGS, "router_mode": mode})
        tool_input = {"description": "d", "prompt": "write a parser", **tool_input}
        return asyncio.run(hook({"tool_name": "Agent", "tool_input": tool_input}, "t1", None))

    def test_on_rewrites_the_model(self):
        self.reply = answer("heavy")
        out = self.run_hook("on", subagent_type="general-purpose")["hookSpecificOutput"]
        self.assertEqual(out["updatedInput"], {"description": "d", "prompt": "write a parser",
                                               "subagent_type": "general-purpose", "model": "opus"})
        self.assertEqual(out["permissionDecision"], "allow")
        self.assertEqual(self.log()[0]["actual"], "opus")

    def test_shadow_logs_and_changes_nothing(self):
        self.reply = answer("light")
        self.assertEqual(self.run_hook("shadow"), {})
        self.assertEqual((self.log()[0]["model"], self.log()[0]["actual"]), ("haiku", None))

    def test_off_explicit_model_and_forks_are_left_alone(self):
        self.assertEqual(self.run_hook("off"), {})
        self.assertEqual(self.run_hook("on", model="sonnet"), {})
        self.assertEqual(self.run_hook("on", subagent_type="fork"), {})
        self.assertEqual(self.calls, [])

    def test_a_failure_inherits(self):
        self.reply = requests.HTTPError("500")
        self.assertEqual(self.run_hook("on"), {})

    def test_installed_in_both_option_sets(self):
        def matchers(opts):
            return [m.matcher for m in opts.hooks["PreToolUse"]]
        self.assertIn("Task|Agent",
                      matchers(agent.build_orchestrator_options(SETTINGS, *[mock.MagicMock()] * 7)))
        self.assertIn("Task|Agent", matchers(agent.build_background_options(SETTINGS)))


class FakeClient:
    def __init__(self):
        self.models = []
        self.fail_set_model = False

    async def query(self, prompt):
        pass

    async def set_model(self, model):
        if self.fail_set_model:
            raise RuntimeError("no such model")
        self.models.append(model)

    async def receive_response(self):
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id="s1", result="ok")


class TurnTests(RouterCase):

    def controller(self, mode):
        c = controller_mod.Controller({**SETTINGS, "router_mode": mode, "router_turns": True},
                                      voice=None)
        c._client, c._client_model = FakeClient(), SONNET
        return c

    def turn(self, c, text="hi"):
        return asyncio.run(c.prompt(Prompt(prompt=text)))

    def test_off_never_routes(self):
        c = self.controller("off")
        self.turn(c)
        self.assertEqual((self.calls, c._client.models, self.log()), ([], [], []))

    def test_shadow_logs_but_keeps_the_model(self):
        c = self.controller("shadow")
        self.turn(c)
        self.assertEqual(c._client.models, [])
        self.assertEqual((self.log()[0]["model"], self.log()[0]["actual"]), (HAIKU, SONNET))

    def test_on_moves_a_light_turn_to_haiku(self):
        c = self.controller("on")
        self.assertEqual(self.turn(c), "ok")
        self.assertEqual((c._client.models, c._client_model), ([HAIKU], HAIKU))

    def test_heavy_runs_on_standard_never_opus(self):
        c = self.controller("on")
        c._client_model = HAIKU
        self.reply = answer("heavy")
        self.turn(c)
        self.assertEqual(c._client.models, [SONNET])

    def test_once_up_a_session_stays_up(self):
        c = self.controller("on")
        self.reply = answer("standard")
        self.turn(c)
        self.reply = answer("light")
        self.turn(c)
        self.assertEqual((c._client.models, c._client_model), ([], SONNET))
        # A fresh session starts over.
        c.clear_session()
        c._drop_client = False  # keep the fake client instead of starting a real CLI
        c._client, c._client_model = FakeClient(), SONNET
        self.turn(c)
        self.assertEqual(c._client.models, [HAIKU])

    def test_a_router_failure_runs_on_the_default_model(self):
        c = self.controller("on")
        c._client_model = HAIKU
        self.reply = requests.Timeout()
        self.turn(c)
        self.assertEqual(c._client.models, [SONNET])

    def test_a_failed_switch_does_not_lose_the_turn(self):
        c = self.controller("on")
        c._client.fail_set_model = True
        self.assertEqual(self.turn(c), "ok")
        self.assertEqual(self.log()[0]["actual"], SONNET)

    def test_escalating_from_light_stays_up_when_on(self):
        c = self.controller("on")
        orig = c._client.receive_response

        async def escalate_once():
            if not c._client.models[1:]:
                c._request_escalation()
            async for m in orig():
                yield m
        c._client.receive_response = escalate_once
        self.turn(c)
        self.assertEqual((c._client.models, c._client_model), ([HAIKU, SONNET], SONNET))
        self.assertIn("s1", c._routed_up)


if __name__ == "__main__":
    unittest.main()
