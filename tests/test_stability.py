"""Per-sentence voice stability: mapping, every fallback, modes and the speech hook.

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

import router
import stability
from speech import SpeechStream

SETTINGS = {"voice_stability_mode": "on", "voice_stability_timeout_ms": 800,
            "router_threshold": 0.6}


def answer(level, confidence=0.9):
    return {"answers": [{"type": "choice", "name": "stability", "choice": level,
                         "confidence": confidence}]}


class StabilityCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.creds = tmp / "creds"
        self.creds.mkdir()
        (self.creds / router.KEY_FILE).write_text("sk-test\n")
        self.calls = []
        self.reply = answer("calm")
        self.delay = 0
        self.patches = [
            mock.patch.dict(os.environ, {"MONIKA_CREDENTIALS_DIR": str(self.creds)}),
            mock.patch.object(router, "LOG_PATH", tmp / "routing.jsonl"),
            mock.patch.object(router, "_post", self.fake_post),
            mock.patch.object(stability, "PREFS_PATH", tmp / "voice.json"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def fake_post(self, key, body, timeout):
        self.calls.append((key, body, timeout))
        if self.delay:
            time.sleep(self.delay)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def log(self):
        if not router.LOG_PATH.exists():
            return []
        return [json.loads(line) for line in router.LOG_PATH.read_text().splitlines()]

    def choose(self, text="Sorry, that's bad news.", previous=None, **settings):
        return asyncio.run(stability.choose({**SETTINGS, **settings}, text, previous))


class MappingTests(StabilityCase):

    def test_every_level_maps_to_its_stability(self):
        expected = {"very_expressive": 0.55, "expressive": 0.6, "neutral": 0.7,
                    "calm": 0.8, "very_calm": 0.85}
        self.assertEqual(stability.LEVELS, expected)
        for level, value in expected.items():
            with self.subTest(level=level):
                self.reply = answer(level)
                self.assertEqual(self.choose(), value)

    def test_the_request_carries_the_sentence_and_the_one_before(self):
        self.choose("It's snowing!", previous="Guess what.")
        key, body, timeout = self.calls[0]
        self.assertEqual((key, body["model"], timeout), ("sk-test", router.MODEL, 0.8))
        self.assertIn("It's snowing!", body["input"])
        self.assertIn("Guess what.", body["input"])
        question = body["questions"][0]
        self.assertEqual((question["type"], question["name"]), ("choice", "stability"))
        self.assertEqual([c["value"] for c in question["choices"]], list(stability.LEVELS))

    def test_the_decision_is_logged(self):
        self.reply = answer("very_calm", 0.8)
        self.choose()
        entry = self.log()[0]
        self.assertEqual({k: entry[k] for k in
                          ("kind", "mode", "tier", "outcome", "confidence", "model", "actual")},
                         {"kind": "voice_stability", "mode": "on", "tier": "very_calm",
                          "outcome": "ok", "confidence": 0.8, "model": 0.85, "actual": 0.85})
        self.assertIsInstance(entry["latency_ms"], int)


class FallbackTests(StabilityCase):
    """Every failure speaks at 0.7 and is logged with why."""

    def assert_default(self, outcome, **settings):
        self.assertEqual(self.choose(**settings), 0.7)
        entry = self.log()[-1]
        self.assertEqual((entry["outcome"], entry["model"], entry["actual"]), (outcome, 0.7, 0.7))

    def test_no_key(self):
        (self.creds / router.KEY_FILE).unlink()
        self.assert_default("no_key")
        self.assertEqual(self.calls, [])

    def test_a_junk_key(self):
        (self.creds / router.KEY_FILE).write_text("two words\n")
        self.assert_default("no_key")

    def test_an_http_error(self):
        self.reply = requests.HTTPError("500")
        self.assert_default("error")

    def test_a_requests_timeout(self):
        self.reply = requests.Timeout()
        self.assert_default("timeout")

    def test_a_slow_answer_is_cut_off(self):
        self.delay = 0.5
        self.assert_default("timeout", voice_stability_timeout_ms=50)
        # asyncio.run then waits for the abandoned thread; the answer did not.
        self.assertLess(self.log()[-1]["latency_ms"], 400)

    def test_a_refusal(self):
        self.reply = {"answers": [{"type": "refusal", "name": "stability"}]}
        self.assert_default("refusal")

    def test_odd_answers(self):
        for reply in (answer("shouty"), {"answers": [{"type": "choice", "choice": "calm"}]},
                      {"answers": []}, {}, None):
            with self.subTest(reply=reply):
                self.reply = reply
                self.assert_default("bad_answer")

    def test_low_confidence_is_neutral(self):
        self.reply = answer("very_expressive", 0.3)
        self.assert_default("low_confidence")

    def test_a_failed_log_write_does_not_raise(self):
        with mock.patch.object(router, "LOG_PATH", Path("/proc/nope/routing.jsonl")):
            self.assertEqual(self.choose(), 0.8)


class ModeTests(StabilityCase):

    def test_off_asks_nobody(self):
        for value in ("off", "bogus", None):
            with self.subTest(mode=value):
                self.assertEqual(self.choose(voice_stability_mode=value), 0.7)
        self.assertEqual((self.calls, self.log()), ([], []))

    def test_shadow_logs_but_speaks_the_default(self):
        self.reply = answer("very_expressive")
        self.assertEqual(self.choose(voice_stability_mode="shadow"), 0.7)
        entry = self.log()[0]
        self.assertEqual((entry["mode"], entry["model"], entry["actual"]), ("shadow", 0.55, 0.7))


class RecordingVoice:
    """Records what each sentence was synthesised with; a little audio each."""

    def __init__(self, delay=0):
        self.spoken = []
        self.delay = delay

    def stream_pcm(self, text, previous_text=None, stability=None):
        self.spoken.append((text, previous_text, stability))
        if self.delay:
            time.sleep(self.delay)
        yield b"\x00\x00" * 240


class SpeechStreamTests(StabilityCase):

    async def speak(self, voice, sentences, **settings):
        speech = SpeechStream(voice, settings={**SETTINGS, **settings})
        for sentence in sentences:
            speech.say(sentence)
        await speech.close()
        return speech

    def test_on_speaks_each_sentence_at_its_own_stability(self):
        replies = {"Great news!": answer("very_expressive"), "It's late.": answer("very_calm")}

        def post(key, body, timeout):
            self.calls.append(body)
            return next(r for s, r in replies.items() if body["input"].startswith(
                f"Sentence to be spoken:\n{s}"))

        voice = RecordingVoice()
        with mock.patch.object(router, "_post", post):
            asyncio.run(self.speak(voice, ["Great news!", "It's late."]))
        self.assertEqual(voice.spoken, [("Great news!", None, 0.55),
                                        ("It's late.", "Great news!", 0.85)])
        # The second question had the first sentence as its context. The two
        # run in parallel threads, so they may land in either order.
        second = next(b for b in self.calls if "It's late." in b["input"])
        self.assertIn("Great news!", second["input"].split("for context only:")[1])

    def test_questions_overlap_with_synthesis(self):
        # Each question takes 0.2 s and each sentence 0.2 s to synthesise. In
        # series that is 1.2 s for three sentences; overlapped, well under.
        self.delay = 0.2
        start = time.monotonic()
        asyncio.run(self.speak(RecordingVoice(delay=0.2), ["One.", "Two.", "Three."]))
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(len(self.calls), 3)

    def test_a_failure_speaks_at_the_default(self):
        self.reply = requests.HTTPError("500")
        voice = RecordingVoice()
        asyncio.run(self.speak(voice, ["Hello."]))
        self.assertEqual(voice.spoken, [("Hello.", None, 0.7)])

    def test_shadow_never_waits_and_passes_no_stability(self):
        self.delay = 0.3
        voice = RecordingVoice()

        async def run():
            speech = SpeechStream(voice, settings={**SETTINGS, "voice_stability_mode": "shadow"})
            speech.say("Hello.")
            chunk = await asyncio.wait_for(speech.chunks().__anext__(), 0.2)
            await speech.close()
            return chunk
        self.assertTrue(asyncio.run(run()))
        self.assertEqual(voice.spoken, [("Hello.", None, None)])
        self.assertEqual(self.log()[0]["mode"], "shadow")

    def test_off_and_no_settings_ask_nothing(self):
        voice = RecordingVoice()
        asyncio.run(self.speak(voice, ["Hello."], voice_stability_mode="off"))

        async def bare():
            speech = SpeechStream(voice)
            speech.say("Again.")
            await speech.close()
        asyncio.run(bare())
        self.assertEqual(voice.spoken, [("Hello.", None, None), ("Again.", None, None)])
        self.assertEqual(self.calls, [])

    def test_low_emotion_overrides_the_default_setting(self):
        self.assertEqual(stability.expressiveness(), "default")
        self.reply = answer("very_expressive")
        for mode, expected in (("on", 0.8), ("shadow", 0.85), ("off", 0.85)):
            with self.subTest(mode=mode):
                voice = RecordingVoice()

                async def run():
                    speech = SpeechStream(voice, low_emotion=True,
                                          settings={**SETTINGS, "voice_stability_mode": mode})
                    speech.say("Good morning.")
                    await speech.close()
                asyncio.run(run())
                self.assertEqual(voice.spoken, [("Good morning.", None, expected)])

    def test_abort_with_questions_in_flight(self):
        self.delay = 0.1

        async def run():
            speech = SpeechStream(RecordingVoice(), settings=SETTINGS)
            speech.say("One.")
            speech.say("Two.")
            self.assertEqual(speech.abort(), [])
            await speech._worker
        asyncio.run(run())


class LowExpressivenessTests(StabilityCase):
    """voice_expressiveness "low": the same choices, mapped into 0.8-0.9."""

    def setUp(self):
        super().setUp()
        stability.set_expressiveness("low")

    def test_the_setting_persists_and_defaults_to_default(self):
        self.assertEqual(json.loads(stability.PREFS_PATH.read_text()),
                         {"expressiveness": "low"})
        stability._cached = None  # as after a restart
        self.assertEqual(stability.expressiveness(), "low")
        stability.PREFS_PATH.write_text("not json")
        stability._cached = None
        self.assertEqual(stability.expressiveness(), "default")
        with self.assertRaises(ValueError):
            stability.set_expressiveness("loud")

    def test_every_level_maps_into_the_low_band(self):
        for level, value in stability.LOW_LEVELS.items():
            with self.subTest(level=level):
                self.reply = answer(level)
                self.assertEqual(self.choose(), value)
        self.assertEqual(min(stability.LOW_LEVELS.values()), 0.8)
        self.assertEqual(max(stability.LOW_LEVELS.values()), 0.9)

    def test_failures_and_off_and_shadow_fall_back_to_0_85(self):
        self.assertEqual(self.choose(voice_stability_mode="off"), 0.85)
        self.reply = answer("very_expressive")
        self.assertEqual(self.choose(voice_stability_mode="shadow"), 0.85)
        self.reply = requests.HTTPError("500")
        self.assertEqual(self.choose(), 0.85)

    def test_speech_is_flat_in_every_mode(self):
        self.reply = answer("very_expressive")
        for mode, expected in (("on", 0.8), ("shadow", 0.85), ("off", 0.85)):
            with self.subTest(mode=mode):
                voice = RecordingVoice()
                asyncio.run(SpeechStreamTests.speak(self, voice, ["Hi."],
                                                    voice_stability_mode=mode))
                self.assertEqual(voice.spoken, [("Hi.", None, expected)])

    def test_default_again_restores_todays_behaviour(self):
        stability.set_expressiveness("default")
        self.assertIsNone(stability.fallback())
        voice = RecordingVoice()
        asyncio.run(SpeechStreamTests.speak(self, voice, ["Hi."], voice_stability_mode="off"))
        self.assertEqual(voice.spoken, [("Hi.", None, None)])

    def test_whole_clips_use_the_low_stability_only_when_low(self):
        import voice_elevenlabs
        v = voice_elevenlabs.Voice.__new__(voice_elevenlabs.Voice)
        v.client, v.voice, v.model = mock.MagicMock(), "v", "eleven_v4"
        v.instructions, v.directory, v.speed = "i", self.tmp.name, 1
        v.client.text_to_speech.convert.return_value = [b"mp3"]
        cwd = os.getcwd()
        os.chdir(self.tmp.name)  # generate_voice writes a temp file in the cwd
        try:
            with mock.patch("os.fork", return_value=1):
                v.generate_voice("Hi.")
                stability.set_expressiveness("default")
                v.generate_voice("Hi.")
        finally:
            os.chdir(cwd)
        low, default = v.client.text_to_speech.convert.call_args_list
        self.assertEqual(low.kwargs["voice_settings"].stability, 0.85)
        self.assertNotIn("voice_settings", default.kwargs)


class BackendTests(unittest.TestCase):

    def test_elevenlabs_passes_the_stability_and_defaults_to_0_7(self):
        import voice_elevenlabs
        v = voice_elevenlabs.Voice.__new__(voice_elevenlabs.Voice)
        v.client, v.voice, v.model = mock.MagicMock(), "v", "eleven_v4"
        v.stream_pcm("Hi.", stability=0.85)
        v.stream_pcm("Hi.")
        settings = [c.kwargs["voice_settings"] for c in v.client.text_to_speech.stream.call_args_list]
        self.assertEqual([(s.stability, s.similarity_boost) for s in settings],
                         [(0.85, 0.75), (0.7, 0.75)])

    def test_openai_ignores_stability(self):
        import voice
        v = voice.Voice.__new__(voice.Voice)
        v.client, v.voice, v.model, v.instructions, v.speed = mock.MagicMock(), "a", "m", "i", 1
        response = v.client.audio.speech.with_streaming_response.create.return_value.__enter__
        response.return_value.iter_bytes.return_value = [b"pcm"]
        self.assertEqual(list(v.stream_pcm("Hi.", stability=0.5)), [b"pcm"])
        self.assertNotIn("stability",
                         v.client.audio.speech.with_streaming_response.create.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
