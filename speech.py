"""Turn model text into speech while the model is still writing it.

One turn produces one ordered PCM stream: text deltas go into a
SentenceSplitter, whole sentences go to a SpeechStream, and the PCM the TTS
returns for each one is appended to an asyncio.Queue that the HTTP response
body drains. Playback therefore starts on the first sentence instead of after
the last one. With voice_stability_mode set, each sentence's ElevenLabs
stability is chosen as it is queued (stability.py), so the question overlaps
with synthesis of the sentence before it.
"""

import asyncio
import os
import time
import wave
from datetime import datetime

import stability

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2
CHANNELS = 1

_SENTENCE_END = ".!?"


def pcm_seconds(pcm_bytes):
    return pcm_bytes / float(SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)


class SentenceSplitter:
    """Accumulate text deltas and hand back whole sentences.

    A sentence ends at . ! or ? followed by whitespace, or at a flush.
    """

    def __init__(self):
        self._buf = ""

    def feed(self, text):
        """Add a text delta; return the sentences that are now complete."""
        self._buf += text or ""
        out = []
        while True:
            end = self._sentence_end()
            if end is None:
                break
            sentence = self._buf[:end].strip()
            self._buf = self._buf[end:].lstrip()
            if sentence:
                out.append(sentence)
        return out

    def flush(self):
        """Emit whatever is left, finished or not."""
        rest = self._buf.strip()
        self._buf = ""
        return [rest] if rest else []

    def _sentence_end(self):
        """Index just past the terminator of the first complete sentence."""
        for i, ch in enumerate(self._buf):
            if ch not in _SENTENCE_END:
                continue
            # Run through "?!" and any closing quote or bracket.
            j = i + 1
            while j < len(self._buf) and self._buf[j] in _SENTENCE_END:
                j += 1
            while j < len(self._buf) and self._buf[j] in '"\')]':
                j += 1
            if j >= len(self._buf):
                return None  # might still be mid-terminator
            if self._buf[j].isspace():
                return j
        return None


class SpeechStream:
    """An ordered sentence -> PCM pipeline for one turn.

    Sentences are synthesised one at a time, in the order they were submitted,
    so the room hears the reply in the order it was written. Chunks land on
    `_out` as they arrive from the TTS; the HTTP response body iterates them.
    """

    def __init__(self, voice, directory=None, verbose=False, settings=None, silenced=None,
                 low_emotion=False):
        self._voice = voice
        # Use the low stability levels whatever the runtime setting says.
        self._low_emotion = low_emotion
        # Callable: True while sentences must not be spoken (mute.py).
        self._silenced = silenced
        self._directory = directory
        self._verbose = verbose
        self._settings = settings or {}
        self._in = asyncio.Queue()
        self._out = asyncio.Queue()
        self._parts = []
        self._closed = False
        self._first_chunk_at = None
        # (sentence, offset in seconds where its audio starts), so an
        # interruption can tell roughly how far into the reply the room got.
        self._timeline = []
        self._aborted = False
        # Stability questions still running, and the last sentence queued
        # (the context for the next one's question).
        self._choices = []
        self._last_said = None
        self._worker = asyncio.create_task(self._run())

    def say(self, text):
        """Queue one sentence. Safe to call from a tool or the turn loop."""
        text = (text or "").strip()
        if self._silenced is not None and self._silenced():
            return
        if text and not self._closed:
            choice = None
            if stability.mode(self._settings) != "off":
                # Started now, so it runs while earlier sentences are spoken.
                choice = asyncio.get_running_loop().create_task(
                    stability.choose(self._settings, text, self._last_said,
                                     low=self._low_emotion))
                self._choices.append(choice)
            self._last_said = text
            self._in.put_nowait((text, choice))

    async def close(self):
        """No more sentences; wait for the queued ones to finish speaking."""
        if self._closed:
            return
        self._closed = True
        self._in.put_nowait(None)
        await self._worker

    def abort(self):
        """Stop speaking now. Returns the sentences the room has started hearing.

        Hearing is estimated from the wall clock since the first chunk went out:
        the speaker plays in real time, so anything whose audio starts after
        that point never made it into the room.
        """
        elapsed = 0.0
        if self._first_chunk_at is not None:
            elapsed = time.monotonic() - self._first_chunk_at
        heard = [text for text, start in self._timeline
                 if self._first_chunk_at is not None and start < elapsed]
        if not self._aborted:
            self._aborted = True
            self._closed = True
            while not self._in.empty():
                self._in.get_nowait()
            self._in.put_nowait(None)
        return heard

    async def chunks(self):
        """Async-iterate the PCM for the HTTP response body."""
        while True:
            chunk = await self._out.get()
            if chunk is None:
                return
            yield chunk

    @property
    def audio_seconds(self):
        return pcm_seconds(sum(len(p) for p in self._parts))

    async def _run(self):
        previous = None
        while True:
            item = await self._in.get()
            if item is None:
                break
            if self._aborted:
                break
            text, choice = item
            # Shadow mode only logs, so it never waits on the answer.
            value = None
            if choice is not None and stability.mode(self._settings) == "on":
                value = await choice  # capped by its own timeout; never raises
            if value is None:
                value = stability.fallback(self._low_emotion)  # None unless low
            try:
                await self._speak(text, previous, value)
            except Exception as exc:  # a failed sentence must not end the turn
                print(f"Could not speak {text!r}: {exc}")
            previous = text
        self._out.put_nowait(None)
        await self._finish()

    async def _speak(self, text, previous, value=None):
        loop = asyncio.get_running_loop()
        self._timeline.append((text, self.audio_seconds))

        def pump():
            for chunk in self._voice.stream_pcm(text, previous_text=previous, stability=value):
                if self._aborted:
                    break
                if not chunk:
                    continue
                if self._first_chunk_at is None:
                    self._first_chunk_at = time.monotonic()
                self._parts.append(chunk)
                loop.call_soon_threadsafe(self._out.put_nowait, chunk)

        await asyncio.to_thread(pump)

    async def _finish(self):
        """Archive the turn as one WAV, and let shadow-mode questions log."""
        if self._choices:
            await asyncio.gather(*self._choices, return_exceptions=True)
        if self._directory and self._parts:
            try:
                await asyncio.to_thread(self._write_wav)
            except OSError as exc:
                print(f"Could not save the voice line: {exc}")

    def _write_wav(self):
        name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = os.path.join(self._directory, f"{name}.wav")
        with wave.open(path, "wb") as out:
            out.setnchannels(CHANNELS)
            out.setsampwidth(SAMPLE_WIDTH)
            out.setframerate(SAMPLE_RATE)
            out.writeframes(b"".join(self._parts))
