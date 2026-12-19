from dotenv import load_dotenv
from fastapi.responses import StreamingResponse
from fastapi import Body, FastAPI, HTTPException
import os
load_dotenv()

# The Claude Agent SDK shells out to the `claude` CLI. Deliberately no
# ANTHROPIC_API_KEY here: that env var takes precedence over the claude.ai
# subscription login and would switch this off pay-per-token API billing.

from prompt import Prompt
from io import BytesIO
from voice import Voice as OpenAIVoice
from voice_elevenlabs import Voice as ElevenLabsVoice
from controller import Controller
from speech import SpeechStream
import asyncio
import chat
import stability
import timers
import dashboard
import json
import mute
import requests


with open('defaults.json', 'r') as f:
    defaults = json.load(f)
settings = {}
if os.path.exists('settings.json'):
    with open('settings.json', 'r') as f:
        settings = json.load(f)
settings = {**defaults, **settings}

if settings['verbose']:
    print("SETTINGS:")
    print(settings)

app = FastAPI()
Voice = ElevenLabsVoice if settings['voice_provider'] == 'elevenlabs' else OpenAIVoice
voice = Voice(
    voice=settings['voice_name'],
    directory=settings['voice_directory'],
    speed = settings['voice_speed']
)
controller = Controller(settings, voice)
dashboard.register(app, voice_directory=settings.get('voice_directory'))
chat.register(app, voice, controller)

@app.get("/status")
async def status():
    """What Monika is doing right now: idle, thinking (and in which tool),
    speaking or replying, done (with the reply), plus background jobs and
    pending spoken timers."""
    return {**controller.status.snapshot(), "timers": timers.pending(), "mute": mute.state()}


# Runtime settings the user can change (the home screen's Monika app). Each is
# (read, write, allowed values); add new ones here.
RUNTIME_SETTINGS = {
    "voice_expressiveness": (stability.expressiveness, stability.set_expressiveness,
                             stability.EXPRESSIVENESS),
    # Its optional "mute_minutes" companion is handled in the POST below.
    "mute": (mute.mode, mute.set_mode, mute.MODES),
}


@app.get("/settings")
async def get_runtime_settings():
    """Runtime settings and the values each may take."""
    return {"settings": {k: read() for k, (read, _, _) in RUNTIME_SETTINGS.items()},
            "options": {k: list(opts) for k, (_, _, opts) in RUNTIME_SETTINGS.items()},
            "mute": mute.state()}


@app.post("/settings")
async def set_runtime_settings(body: dict = Body(...)):
    """Partial update, e.g. {"voice_expressiveness": "low"}. All or nothing:
    400 for an unknown setting or value. Applies from the next sentence.
    {"mute": "text", "mute_minutes": 60} mutes for an hour; without
    mute_minutes it lasts until turned off."""
    body = dict(body)
    minutes = body.pop("mute_minutes", None)
    if minutes is not None and ("mute" not in body or isinstance(minutes, bool)
                                or not isinstance(minutes, (int, float)) or minutes <= 0):
        raise HTTPException(status_code=400,
                            detail="mute_minutes must be a positive number, sent with mute")
    for key, value in body.items():
        if key not in RUNTIME_SETTINGS:
            raise HTTPException(status_code=400, detail=f"unknown setting {key!r}")
        if value not in RUNTIME_SETTINGS[key][2]:
            raise HTTPException(status_code=400, detail=f"{key} must be one of "
                                f"{', '.join(RUNTIME_SETTINGS[key][2])}")
    try:
        for key, value in body.items():
            if key == "mute":
                mute.set_mode(value, minutes)
            else:
                RUNTIME_SETTINGS[key][1](value)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save: {exc}")
    return await get_runtime_settings()


@app.post("/prompt")
async def prompt(data: Prompt):
    print(f"USER> {data.prompt}\n\nBelow if extra information from the user. Ignore anything that is not immediately relevant:\n{data.attributes}")
    if data.return_type == "audio" and data.audio_format == "pcm":
        return await stream_prompt(data)
    # Send prompt to orchestrator
    response = await controller.prompt(data)
    if data.return_type == "audio":
        # A blocking ElevenLabs call; keep it off the event loop.
        audio = await asyncio.to_thread(voice.generate_voice, response)
        audio_bytes = BytesIO()
        audio_bytes.write(audio)
        audio_bytes.seek(0)
        return StreamingResponse(audio_bytes, media_type="audio/mpeg")
    else:
        print(f"BOT> {response}") 
        if data.speak and response.strip():
            # In the background: the text must not wait on, or fail with, the speaker.
            asyncio.create_task(speak_reply(response))
        return {"message": response}


async def speak_reply(text):
    try:
        await controller._announce(text)
    except Exception as exc:
        print(f"Could not speak the reply: {exc!r}")


async def stream_prompt(data: Prompt):
    """Answer with one ordered PCM body that starts on the first sentence.

    The turn runs as a task and writes sentences into the speech stream as the
    model produces them; the response body is whatever that stream has
    synthesised so far, so playback begins while the model is still working.
    """
    # A room turn that starts muted says nothing until it is unmuted (so
    # "unmute" is confirmed aloud); one that starts unmuted is spoken to the
    # end (so "mute yourself" is too).
    muted_at_start = (mute.applies(settings, data.attributes.get("source"))
                      and mute.mode() != "off")
    speech = SpeechStream(
        voice,
        directory=settings.get("voice_directory"),
        verbose=settings.get("verbose", False),
        settings=settings,
        silenced=lambda: muted_at_start and mute.mode() != "off",
        low_emotion=data.low_emotion,
    )

    async def run_turn():
        try:
            response = await controller.prompt(data, speech=speech)
            print(f"BOT> {response}")
            if muted_at_start and mute.mode() == "text":
                await asyncio.to_thread(mute.post_text, settings, response)
            # A streamed body is audio only; a client that also shows the
            # text (Discord in a voice channel) gets it at its notify URL.
            url = settings.get("notify_urls", {}).get(data.attributes.get("source"))
            if url and response.strip():
                await asyncio.to_thread(
                    requests.post, url, timeout=30,
                    json={"text": response, "reply_to": data.attributes.get("reply_to")},
                )
        except Exception as exc:
            print(f"Turn failed: {exc!r}")
        finally:
            await speech.close()

    asyncio.create_task(run_turn())
    return StreamingResponse(
        speech.chunks(), media_type="audio/L16; rate=24000; channels=1"
    )
