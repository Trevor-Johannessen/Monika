import os
from datetime import datetime
import shutil
from openai import OpenAI

from credentials import read_key

class Voice():

    def __init__(
        self,
        model="gpt-4o-mini-tts",
        directory=None,
        voice="alloy",
        speed=None,
        instructions="Speak in a neutral tone.",
    ):
        self.client=OpenAI(api_key=read_key("openai.key"))
        self.model=model
        self.voice=voice
        self.instructions=instructions
        self.directory=directory
        self.speed = speed or 1
       
    def generate_voice(
        self,
        text,
        voice=None,
        model=None,
        instructions=None,
        directory=None,
        speed=None
    ):
        voice = voice or self.voice
        model = model or self.model
        instructions = instructions or self.instructions
        directory = directory or self.directory
        speed = speed or self.speed

        if not self.directory:
            raise Exception("No file path to store audio specified")

        time = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        filename = f"{directory}/{time}.mp3"
        filename_temp = f"./{time}.mp3"
    

        # Save the text to speech audio
        with self.client.audio.speech.with_streaming_response.create(
            model=model,
            voice=voice,
            input=text,
            instructions=instructions,
            speed=speed
        ) as response:
            response.stream_to_file(filename_temp)

        # Move the file to the specified drive.
        with open(filename_temp, "rb") as f:
            audio_data = f.read()
            pid = os.fork()
            if pid == 0: # Child process
                shutil.move(filename_temp, filename)
                os._exit(0)
            return audio_data


    def stream_pcm(self, text, previous_text=None, voice=None, model=None, stability=None):
        """Yield raw 24 kHz mono s16 PCM for one sentence, as it is generated.

        `previous_text` and `stability` are accepted for parity with the
        ElevenLabs backend; this API has no equivalent, so they are ignored.
        """
        with self.client.audio.speech.with_streaming_response.create(
            model=model or self.model,
            voice=voice or self.voice,
            input=text,
            instructions=self.instructions,
            speed=self.speed,
            response_format="pcm",
        ) as response:
            for chunk in response.iter_bytes():
                yield chunk
