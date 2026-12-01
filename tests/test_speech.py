"""Sentence splitting and the SpeechStream pipeline in speech.py."""

import asyncio
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from speech import SentenceSplitter, SpeechStream, pcm_seconds


def feed_all(splitter, deltas):
    out = []
    for delta in deltas:
        out += splitter.feed(delta)
    out += splitter.flush()
    return out


class SentenceSplitterTests(unittest.TestCase):

    def test_emits_on_the_terminator_not_at_the_end(self):
        s = SentenceSplitter()
        self.assertEqual(s.feed("Hello there. "), ["Hello there."])
        self.assertEqual(s.feed("Still going"), [])
        self.assertEqual(s.flush(), ["Still going"])

    def test_a_terminator_split_across_deltas(self):
        s = SentenceSplitter()
        self.assertEqual(s.feed("It is cold"), [])
        self.assertEqual(s.feed("."), [])
        self.assertEqual(s.feed(" Wrap up warm."), ["It is cold."])
        self.assertEqual(s.flush(), ["Wrap up warm."])

    def test_several_sentences_in_one_delta(self):
        s = SentenceSplitter()
        self.assertEqual(
            feed_all(s, ["One. Two! Three? Four"]),
            ["One.", "Two!", "Three?", "Four"],
        )

    def test_terminator_runs_and_closing_quotes_stay_attached(self):
        s = SentenceSplitter()
        self.assertEqual(
            feed_all(s, ['He said "go now!" Then he left.']),
            ['He said "go now!"', "Then he left."],
        )

    def test_decimals_and_abbreviations_do_not_split(self):
        # A terminator only ends a sentence when whitespace follows it.
        s = SentenceSplitter()
        self.assertEqual(feed_all(s, ["It is 21.5 degrees outside."]),
                         ["It is 21.5 degrees outside."])

    def test_flush_on_an_empty_buffer_emits_nothing(self):
        s = SentenceSplitter()
        self.assertEqual(s.feed("Done. "), ["Done."])
        self.assertEqual(s.flush(), [])

    def test_whitespace_only_input(self):
        s = SentenceSplitter()
        self.assertEqual(feed_all(s, ["   ", "\n"]), [])


class NoMoodTagTests(unittest.TestCase):
    """The leading [mood] tag is gone: brackets are ordinary text."""

    def test_a_leading_bracket_is_spoken_as_written(self):
        s = SentenceSplitter()
        self.assertEqual(feed_all(s, ["[weather] It is raining."]),
                         ["[weather] It is raining."])

    def test_an_unclosed_bracket_is_not_held_back(self):
        s = SentenceSplitter()
        self.assertEqual(s.feed("[exc"), [])
        self.assertEqual(s.feed("ited] Good news. "), ["[excited] Good news."])

    def test_no_mood_api_remains(self):
        import speech
        import status
        import voice_elevenlabs
        self.assertFalse(hasattr(speech, "strip_mood_tag"))
        self.assertFalse(hasattr(SentenceSplitter(), "mood"))
        self.assertFalse(hasattr(voice_elevenlabs, "_MOOD_SETTINGS"))
        self.assertFalse(hasattr(status, "strip_mood_tag"))

    def test_the_system_prompt_no_longer_asks_for_one(self):
        import orchestrationAgent
        self.assertNotIn("mood tag", orchestrationAgent.BASE_INSTRUCTIONS)

    def test_status_shows_the_reply_verbatim(self):
        import status
        st = status.Status()
        st.turn_finished("[see note 1] hello")
        self.assertEqual(st.snapshot()["reply"], "[see note 1] hello")


class PcmSecondsTests(unittest.TestCase):

    def test_one_second_of_24k_mono_s16(self):
        self.assertAlmostEqual(pcm_seconds(24000 * 2), 1.0)



class FakeVoice:
    """One second of silence per sentence, delivered instantly."""

    def stream_pcm(self, text, previous_text=None, stability=None):
        yield b"\x00\x00" * 24000


class SpeechStreamAbortTests(unittest.IsolatedAsyncioTestCase):

    async def test_abort_reports_what_has_started_playing(self):
        speech = SpeechStream(FakeVoice())
        for sentence in ("One.", "Two.", "Three."):
            speech.say(sentence)
        while len(speech._timeline) < 3:
            await asyncio.sleep(0.01)
        # Pretend 1.5 s of audio has played: "Two." is partway through.
        speech._first_chunk_at = time.monotonic() - 1.5
        self.assertEqual(speech.abort(), ["One.", "Two."])

    async def test_abort_before_any_audio_heard_nothing(self):
        speech = SpeechStream(FakeVoice())
        self.assertEqual(speech.abort(), [])
        speech.say("Too late.")
        await speech._worker
        self.assertEqual(speech._parts, [])


if __name__ == "__main__":
    unittest.main()
