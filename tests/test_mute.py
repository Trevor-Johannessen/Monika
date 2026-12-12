"""Mute (mute.py): state and expiry, the set_mute and say tools, the settings
API, streamed room turns, and announcements."""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mute
import orchestrationAgent
from mcp.types import CallToolRequest, CallToolRequestParams
from speech import SpeechStream

stubs = {name: mock.MagicMock() for name in ("controller", "voice", "voice_elevenlabs", "dashboard")}
with mock.patch.dict(sys.modules, stubs):
    import server
import controller as controller_mod
from prompt import Prompt

SETTINGS = {"notify_urls": {"discord": "http://localhost:4100/notify"},
            "mute_discord_reply_to": None}


class MuteCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "mute.json"
        for p in (mock.patch.object(mute, "STATE_PATH", self.path),
                  mock.patch.object(mute, "_cached", None)):
            p.start()
            self.addCleanup(p.stop)
        self.posts = []
        p = mock.patch.object(mute, "_post", side_effect=lambda url, body: self.posts.append(body))
        p.start()
        self.addCleanup(p.stop)


class StateTests(MuteCase):
    def test_off_by_default_and_on_bad_files(self):
        self.assertEqual(mute.state(), {"mode": "off", "until": None, "remaining_s": None})
        self.path.write_text('{"mode": "loud"}')
        mute._cached = None
        self.assertEqual(mute.mode(), "off")

    def test_until_turned_off_persists(self):
        mute.set_mode("text")
        mute._cached = None  # as after a restart
        self.assertEqual(mute.state(), {"mode": "text", "until": None, "remaining_s": None})
        mute.set_mode("off")
        self.assertEqual(mute.mode(), "off")

    def test_a_duration_persists_its_expiry_and_runs_out(self):
        state = mute.set_mode("full", 60)
        self.assertEqual(state["remaining_s"], 3600)
        self.assertAlmostEqual(json.loads(self.path.read_text())["until"], time.time() + 3600, delta=5)
        mute._cached = None
        self.assertEqual(mute.mode(), "full")
        with mock.patch.object(mute.time, "time", return_value=time.time() + 3601):
            self.assertEqual(mute.state(), {"mode": "off", "until": None, "remaining_s": None})

    def test_bad_values(self):
        for args in (("loud",), ("text", 0), ("text", -5), ("text", "60"), ("text", True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                mute.set_mode(*args)

    def test_only_room_turns_are_muted(self):
        settings = {"notify_urls": {"discord": "u", "discord-voice": "u"}}
        self.assertTrue(mute.applies(settings, "middleman"))
        self.assertTrue(mute.applies(settings, None))
        self.assertFalse(mute.applies(settings, "discord-voice"))

    def test_post_text_goes_to_the_configured_thread(self):
        mute.post_text(dict(SETTINGS, mute_discord_reply_to="123"), "hello")
        mute.post_text(SETTINGS, "  ")
        self.assertEqual(self.posts, [{"text": "hello", "reply_to": "123"}])


def control_server(spoken=True, speech=None):
    options = orchestrationAgent.build_orchestrator_options(
        SETTINGS, on_clear=lambda: None, voice=mock.MagicMock(), is_spoken=lambda: spoken,
        get_speech=lambda: speech, on_background=lambda d, p, c=False: None,
        get_origin=lambda: (None, None))
    return options.mcp_servers["control"]["instance"]


def call(server, name, arguments):
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(
        name=name, arguments=arguments))
    return asyncio.run(server.request_handlers[CallToolRequest](request)).root


class ToolTests(MuteCase):
    def test_set_mute(self):
        server_ = control_server()
        result = call(server_, "set_mute", {"mode": "text", "minutes": 30})
        self.assertIn("Muted (text) for 30 minutes", result.content[0].text)
        self.assertEqual(mute.mode(), "text")
        result = call(server_, "set_mute", {"mode": "off"})
        self.assertIn("Unmuted", result.content[0].text)
        self.assertEqual(mute.mode(), "off")

    def test_say_when_muted(self):
        with mock.patch.object(orchestrationAgent.requests, "post") as play:
            mute.set_mode("text")
            call(control_server(), "say", {"text": "Your pasta is ready."})
            mute.set_mode("full")
            result = call(control_server(), "say", {"text": "Your pasta is ready."})
            play.assert_not_called()
        self.assertEqual(self.posts, [{"text": "Your pasta is ready.", "reply_to": None}])
        self.assertIn("nothing was said", result.content[0].text)


class SettingsApiTests(MuteCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(server.stability, "PREFS_PATH", self.path.with_name("voice.json"))
        p.start()
        self.addCleanup(p.stop)

    def test_mute_with_and_without_minutes(self):
        reply = asyncio.run(server.set_runtime_settings({"mute": "full", "mute_minutes": 15}))
        self.assertEqual(reply["settings"]["mute"], "full")
        self.assertEqual(reply["options"]["mute"], ["off", "text", "full"])
        self.assertEqual(reply["mute"]["remaining_s"], 900)
        reply = asyncio.run(server.set_runtime_settings({"mute": "text"}))
        self.assertIsNone(reply["mute"]["until"])

    def test_bad_input_is_400(self):
        for body in ({"mute": "loud"}, {"mute_minutes": 5}, {"mute": "text", "mute_minutes": 0},
                     {"mute": "text", "mute_minutes": "1h"}):
            with self.subTest(body=body), self.assertRaises(HTTPException) as cm:
                asyncio.run(server.set_runtime_settings(body))
            self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(mute.mode(), "off")

    def test_status_shows_mute(self):
        mute.set_mode("text", 60)
        with mock.patch.object(server, "controller") as c, \
                mock.patch.object(server.timers, "pending", return_value=[]):
            c.status.snapshot.return_value = {"state": "idle"}
            self.assertEqual(asyncio.run(server.status())["mute"]["mode"], "text")


class RecordingVoice:
    def __init__(self):
        self.spoken = []

    def stream_pcm(self, text, previous_text=None, stability=None):
        self.spoken.append(text)
        yield b"\0\0"


class StreamedTurnTests(MuteCase):
    """server.stream_prompt with a fake controller that says two sentences."""

    def run_turn(self, source="middleman", toggle=None, settings=SETTINGS):
        voice = RecordingVoice()

        async def fake_prompt(data, speech=None):
            speech.say("Lead in.")
            if toggle:
                mute.set_mode(toggle)
            speech.say("Done.")
            return "Done."

        async def go():
            with mock.patch.object(server, "voice", voice), \
                    mock.patch.object(server, "settings", dict(settings, voice_stability_mode="off")), \
                    mock.patch.object(server.requests, "post"), \
                    mock.patch.object(server, "controller") as c:
                c.prompt = fake_prompt
                response = await server.stream_prompt(
                    Prompt(prompt="hi", return_type="audio", audio_format="pcm",
                           attributes={"source": source}))
                body = [chunk async for chunk in response.body_iterator]
                await asyncio.sleep(0.05)
                return body
        body = asyncio.run(go())
        return voice.spoken, body

    def test_unmuted_speaks(self):
        self.assertEqual(self.run_turn()[0], ["Lead in.", "Done."])
        self.assertEqual(self.posts, [])

    def test_text_mute_is_silent_and_posts_the_reply(self):
        mute.set_mode("text")
        spoken, body = self.run_turn()
        self.assertEqual((spoken, body), ([], []))
        self.assertEqual(self.posts, [{"text": "Done.", "reply_to": None}])

    def test_full_mute_is_silent_and_sends_nothing(self):
        mute.set_mode("full")
        self.assertEqual(self.run_turn()[0], [])
        self.assertEqual(self.posts, [])

    def test_the_turn_that_mutes_is_still_spoken(self):
        self.assertEqual(self.run_turn(toggle="full")[0], ["Lead in.", "Done."])

    def test_the_unmute_confirmation_is_spoken(self):
        mute.set_mode("text")
        self.assertEqual(self.run_turn(toggle="off")[0], ["Done."])
        self.assertEqual(self.posts, [])

    def test_discord_voice_is_not_muted(self):
        mute.set_mode("full")
        settings = {"notify_urls": dict(SETTINGS["notify_urls"], **{"discord-voice": "http://x"})}
        spoken, _ = self.run_turn(source="discord-voice", settings=settings)
        self.assertEqual(spoken, ["Lead in.", "Done."])


class AnnounceTests(MuteCase):
    def announce(self):
        c = controller_mod.Controller.__new__(controller_mod.Controller)
        c.settings, c._voice = SETTINGS, mock.MagicMock()
        with mock.patch.object(controller_mod.requests, "post") as play:
            asyncio.run(c._announce("The job finished."))
        return play

    def test_unmuted_plays(self):
        self.announce().assert_called_once()

    def test_text_mute_posts_instead(self):
        mute.set_mode("text")
        self.announce().assert_not_called()
        self.assertEqual(self.posts, [{"text": "The job finished.", "reply_to": None}])

    def test_full_mute_drops_it(self):
        mute.set_mode("full")
        self.announce().assert_not_called()
        self.assertEqual(self.posts, [])


if __name__ == "__main__":
    unittest.main()
