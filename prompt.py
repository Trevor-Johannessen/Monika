from pydantic import BaseModel

class Prompt(BaseModel):
    prompt: str
    return_type: str = "text"
    # "pcm" asks for one streamed 24 kHz mono s16 body that starts before the
    # reply is finished; "mp3" is the whole clip in one piece.
    audio_format: str = "mp3"
    attributes: dict = {}
    # A text reply that should also play on the room speaker (Minecraft chat).
    speak: bool = False
    # The user spoke over the reply in flight: stop it, and answer this instead.
    interrupt: bool = False
    # Speak this reply (pcm only) as if voice_expressiveness were "low".
    low_emotion: bool = False
    # Uploaded files as {name, media_type, data(base64)}; see attachments.py.
    attachments: list[dict] = []
    # A conversation of its own ("discord:<thread id>"), kept across visits
    # with no inactivity timeout. None is the shared room conversation.
    conversation: str | None = None
