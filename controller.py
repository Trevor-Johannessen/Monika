"""
    The controller is responseible for setting up all required agents and giving an interface for them to be used.
"""

import asyncio
import json
import os
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import requests

import conversations
import led_jobs
import mute
import router
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    AssistantMessage,
    CLIJSONDecodeError,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolUseBlock,
    query,
)
from attachments import AttachmentError, build_blocks
from orchestrationAgent import build_background_options, build_orchestrator_options
from prompt import Prompt
from speech import SentenceSplitter
from status import Status

REMINDERS_DIR = "/etc/monika/reminders"
INACTIVITY_SECONDS = 900

# Survives a restart so a redeploy mid-conversation doesn't drop the thread.
# Lives on the NFS home mount next to the conversation log.
STATE_PATH = Path.home() / ".monika" / "state.json"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _transcript_exists(session_id: str) -> bool:
    """Whether the CLI still has this session to resume.

    It deletes transcripts after cleanupPeriodDays, and resuming a deleted one
    fails every turn with "No conversation found". The CLI runs in our cwd.
    """
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    project = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
    return (config / "projects" / project / f"{session_id}.jsonl").exists()

VOICE_INSTRUCTION = (
    "\n\nIMPORTANT: Respond using complete words only. Do not use any special characters "
    "such as &, *, #, @, or degree symbols. Write out all units and measurements as words "
    '(e.g. "degrees" not "°", "and" not "&", "percent" not "%").'
)

# How this turn's words reach the user. The client is persistent and the system
# prompt is fixed for the whole session, but delivery changes per request, so
# the mode rides along with the prompt instead. It also keeps the cached prefix
# intact, which a per-turn system prompt would not.
DELIVERY_STREAMED = (
    "\n\nDelivery: your words are spoken aloud in the room as you write them, "
    "sentence by sentence, while you are still working."
)

DELIVERY_WHOLE = (
    "\n\nDelivery: only your finished reply is spoken, as one clip at the end. "
    "Anything you write before then is discarded unheard, so write no lead-in "
    "and put everything the user needs in the final answer."
)

DELIVERY_SILENT = (
    "\n\nDelivery: this turn is written, not spoken. Nothing is said aloud."
)

MUTED = {
    "text": (
        "\n\nMute: you are text-muted. Nothing you write is spoken in the room; "
        "your finished reply is posted to Discord instead, so keep it short and "
        "skip the lead-in."
    ),
    "full": (
        "\n\nMute: you are fully muted. Nothing you write is spoken or sent "
        "anywhere, though the turn is still logged. Do what was asked and keep "
        "the reply to a few words."
    ),
}

INTERRUPTED_SILENT = (
    "[The user cut in before you had said anything aloud, and what you were "
    "doing was stopped. Their next message follows. It may redirect or refine "
    "what you were working on; carry on from there only if it still makes sense.]"
)

INTERRUPTED_SPOKEN = (
    "[The user cut in while you were speaking, and you were stopped. They heard "
    "roughly this much of your reply, the last sentence possibly only in part: "
    "\"{heard}\" Nothing after that was said. Their next message follows. It may "
    "redirect or refine what you were saying; do not repeat what they already "
    "heard, and carry on from there only if it still makes sense.]"
)

BACKGROUND_DONE = (
    "[Background task finished: {description}]\n{result}\n\n"
    "Tell the user the outcome now, briefly."
)

TURN_LIMIT_REPLY = "I hit my step limit on that one and stopped, so it may be only partly done."


class Controller:

    # What GET /status reports. A class default of None keeps tests that build
    # a bare Controller with __new__ working; __init__ gives each one its own.
    status = None
    # The effort the live client is set to, None when there is no client.
    _client_effort = None
    # Background-job LED updates: serialised, and held so they are not collected.
    _led_lock = None
    _led_tasks: set = set()

    def __init__(self, settings, voice):
        self.settings = settings
        self.status = Status()
        self._voice = voice
        # Background workers in flight. Holding a reference keeps a task from
        # being garbage-collected before it reports back.
        self._background: set[asyncio.Task] = set()
        self._led_tasks: set[asyncio.Task] = set()
        self.session_id: str | None = None
        self.last_update = datetime.now()
        # Which conversation the live session belongs to: None is the shared
        # room conversation, otherwise a caller's key ("discord:<thread id>").
        # The others are parked here as {"session_id", "last_update"}, the
        # room's under "", and resumed when their next turn comes in.
        self._conversation: str | None = None
        self._parked: dict[str, dict] = {}
        # Whether the reply to the turn in flight will be spoken. The say tool
        # reads this so text-mode callers never make noise in the room.
        self._spoken = False
        # The turn in flight, when it is being spoken as it is written. The say
        # tool writes into this instead of synthesising a clip of its own.
        self._speech = None
        # The most recent spoken reply. It can still be playing after its turn
        # has finished, so an interruption needs it past the turn's end.
        self._last_speech = None
        self._interrupted = False
        # Prepended to the next prompt after an interruption.
        self._interruption_note = None
        # Where the turn in flight came from ("discord", ...) and, for Discord,
        # the thread or channel to answer in. A background job launched by the
        # turn reports back to the same place.
        self._source = None
        self._reply_to = None
        self.history: list[dict] = []  # display-only, for webhooks
        self.initial_prompt = settings.get("inital_prompt", "")
        self.webhooks = settings.get("webhooks", [])
        self._base_options: ClaudeAgentOptions = build_orchestrator_options(
            settings, self.clear_session, voice, lambda: self._spoken, lambda: self._speech,
            self.start_background, lambda: (self._source, self._reply_to),
        )
        # One long-lived CLI for the whole conversation, instead of a fresh
        # process per prompt. Guarded by a lock because two concurrent prompts
        # would otherwise interleave on the same session.
        self._client: ClaudeSDKClient | None = None
        self._drop_client = False
        self._cleared = False
        self._lock = asyncio.Lock()
        # Routing: the last exchange per conversation, so "yes, do that" can be routed.
        self._route_context: dict[str, str] = {}
        self._restore_session()

    def _restore_session(self):
        """Pick the live session back up after a restart, if it is still fresh.

        The SDK's session transcripts outlive the process, so the only thing
        lost on restart is the session id. Anything older than the inactivity
        window would have been dropped anyway; long-term recall is the `recall`
        skill's job, not this one's.
        """
        try:
            state = json.loads(STATE_PATH.read_text())
        except (OSError, json.JSONDecodeError):
            return
        convs = state.get("conversations") or {}
        self._parked = {k: v for k, v in convs.items() if isinstance(v, dict)}
        try:
            last = datetime.strptime(state["last_update"], TIME_FORMAT)
        except (ValueError, KeyError, TypeError):
            return
        if (datetime.now() - last).total_seconds() > INACTIVITY_SECONDS:
            return
        self.session_id = state.get("session_id")
        self.last_update = last
        if self.settings.get("verbose") and self.session_id:
            print(f"Resuming session {self.session_id} from {last}")

    def _live_entry(self) -> dict:
        return {"session_id": self.session_id,
                "last_update": self.last_update.strftime(TIME_FORMAT)}

    def _save_session(self):
        convs = {**self._parked, (self._conversation or ""): self._live_entry()}
        room = convs.pop("", {})
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps({
                "session_id": room.get("session_id"),
                "last_update": room.get("last_update",
                                        datetime.now().strftime(TIME_FORMAT)),
                "conversations": convs,
            }))
        except OSError:
            pass

    async def _activate(self, conversation: str | None):
        """Make `conversation` the live session, parking the current one.

        One CLI serves every conversation, so switching costs a reconnect.
        Call with the lock held.
        """
        if conversation == self._conversation:
            return
        await self._disconnect()
        self._parked[self._conversation or ""] = self._live_entry()
        entry = self._parked.pop(conversation or "", {})
        self._conversation = conversation
        self.session_id = entry.get("session_id")
        try:
            self.last_update = datetime.strptime(entry["last_update"], TIME_FORMAT)
        except (KeyError, ValueError, TypeError):
            self.last_update = datetime.now()
        if self.session_id and not _transcript_exists(self.session_id):
            self.session_id = None
        # An interruption belongs to the conversation it happened in.
        self._interruption_note = None

    def clear_session(self):
        # Called from the clear_context tool mid-turn, so the client can only
        # be torn down once the turn that asked for it has finished.
        self.session_id = None
        self.history = []
        self._drop_client = True
        self._cleared = True
        self._save_session()

    async def switch_session(self, session_id: str | None):
        """Start a fresh conversation (None) or resume an earlier one by id.

        Waits for any turn in flight, which shares the one session.
        """
        async with self._lock:
            await self._activate(None)
            await self._disconnect()
            self.session_id = session_id
            self.history = []
            self.last_update = datetime.now()
            self._save_session()

    async def _disconnect(self):
        client, self._client = self._client, None
        self._drop_client = False
        self._client_effort = None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:
            if self.settings.get("verbose"):
                print("Could not disconnect the agent cleanly")

    async def _ensure_client(self) -> ClaudeSDKClient:
        if self._client is not None:
            return self._client
        opts = self._base_options
        if self.session_id:
            opts = replace(opts, resume=self.session_id)
        client = ClaudeSDKClient(options=opts)
        await client.connect()
        self._client = client
        self._client_effort = opts.effort
        return client

    async def _route_turn(self, client, prompt: Prompt):
        """Set the live client's thinking effort to what the router picks.

        The model never changes. The CLI sends a changed effort as a
        per-message setting, so it costs no reconnect and keeps the prompt
        cache. A router failure runs at turn_effort. Shadow mode only logs.
        """
        current = router.mode(self.settings)
        if current == "off" or not self.settings.get("router_turns"):
            return
        key = self._conversation or ""
        decision = await router.decide_effort(
            self.settings, prompt.prompt, context=self._route_context.get(key, ""),
            attachments=[str(a.get("media_type") or "file") for a in prompt.attachments or []])
        choice = decision.tier or router.turn_effort(self.settings)
        if current == "on" and choice != self._client_effort:
            try:
                await _set_effort(client, choice)
                self._client_effort = choice
            except Exception as exc:
                # Stay at the current effort rather than lose the turn.
                print(f"Could not set effort {choice}: {exc!r}")
        router.record(self.settings, "turn", decision, choice, self._client_effort)

    def _check_inactivity(self):
        # Only the room conversation times out; a keyed one (a Discord
        # thread) is meant to be picked up again days later.
        if self._conversation is None and (datetime.now() - self.last_update).total_seconds() > INACTIVITY_SECONDS:
            self.clear_session()

    def update_webhook(self):
        payload = self.to_dict()
        for url in self.webhooks:
            try:
                requests.post(url, json=payload)
            except Exception:
                if self.settings.get("verbose"):
                    print(f"Could not update {url}")

    def to_dict(self):
        return {
            "last_updated": self.last_update.strftime("%Y-%m-%d %H:%M:%S"),
            "history": self.history,
        }

    def _load_pending_reminders(self) -> str:
        if not os.path.isdir(REMINDERS_DIR):
            return ""
        blocks = []
        for name in sorted(os.listdir(REMINDERS_DIR)):
            path = os.path.join(REMINDERS_DIR, name)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r") as f:
                    body = f.read().strip()
            except OSError:
                continue
            blocks.append(f"File: {name}\n{body}")
        return "\n\n".join(blocks)

    def _build_prompt_text(self, prompt: Prompt) -> str:
        prompt.attributes["time"] = prompt.attributes.get(
            "time", datetime.strftime(datetime.now(), "%Y-%m-%d %H:%M:%S")
        )
        # Add the day of the week to attributes
        time_str = prompt.attributes.get("time")
        if time_str:
            try:
                dt = datetime.strptime(time_str.split()[0], "%Y-%m-%d")
                prompt.attributes["day"] = dt.strftime("%A")
            except (ValueError, IndexError):
                pass
        text = (
            f"{prompt.prompt}\n\nBelow is information that may help with the above prompt. "
            f"Only use relevant information:\n{prompt.attributes}"
        )
        reminders_text = self._load_pending_reminders()
        if reminders_text:
            text += (
                "\n\nPending reminders (evaluate each Trigger against the current time and the user's "
                "message; if fired, surface the message to the user and delete the file; otherwise "
                "ignore silently):\n" + reminders_text
            )
        return text

    async def prompt(self, prompt: Prompt, speech=None) -> str:
        """Run one turn. Only one at a time: they share a single CLI session."""
        if prompt.interrupt:
            await self._interrupt()
        async with self._lock:
            return await self._run_turn(prompt, speech)

    def start_background(self, description: str, prompt: str, coding: bool = False):
        """Run a job on a session of its own; the conversation carries on.

        These cannot be the CLI's own background subagents: while one of those
        is running, the CLI will not read the next message, so Monika would be
        exactly as stuck as with a foreground one.
        """
        # Announce the result aloud only if the conversation is happening aloud.
        spoken = self._spoken
        task = asyncio.create_task(self._run_background(
            description, prompt, spoken, self._source, self._reply_to,
            self._conversation, coding))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _run_background(self, description: str, prompt: str, spoken: bool,
                              source: str | None = None, reply_to=None,
                              conversation: str | None = None, coding: bool = False):
        result = ""
        job = self.status.job_started(description, prompt) if self.status else None
        self._show_jobs_on_strip()
        try:
            model = await router.background_model(self.settings, prompt, coding)
            async for msg in query(prompt=prompt, options=build_background_options(self.settings, coding, model)):
                if job and isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            self.status.job_tool(job, block.name, block.input)
                        elif isinstance(block, TextBlock) and msg.parent_tool_use_id is None:
                            self.status.job_text(job, block.text)
                if isinstance(msg, ResultMessage):
                    result = msg.result or ""
                    if msg.is_error:
                        result = f"It failed: {result or msg.subtype}"
        except CLIJSONDecodeError:
            # Usually one tool result bigger than sdk_max_buffer_bytes.
            result = "It failed: a tool returned more output than Monika can read in one go."
        except Exception as exc:
            result = f"It failed: {exc}"
        finally:
            if job:
                self.status.job_finished(job)
                self._show_jobs_on_strip()
        if self.settings.get("verbose"):
            print(f"Background task {description!r} finished: {result}")
        # A client that registered a notify URL for its source (Discord) gets
        # the answer as text, even for a spoken turn: its audio never reaches
        # the room speaker.
        notify_url = self.settings.get("notify_urls", {}).get(source) if source else None
        attributes = {"source": source, "reply_to": reply_to} if notify_url else {}
        report = Prompt(
            prompt=BACKGROUND_DONE.format(description=description,
                                          result=result or "(no output)"),
            return_type="audio" if spoken and not notify_url else "text",
            attributes=attributes,
            conversation=conversation,
        )
        try:
            answer = await self.prompt(report)
            if answer.strip() and notify_url:
                await asyncio.to_thread(
                    requests.post, notify_url,
                    json={"text": answer, "reply_to": reply_to}, timeout=30,
                )
            elif answer.strip() and spoken:
                await self._announce(answer)
        except Exception as exc:
            print(f"Could not report background task {description!r}: {exc!r}")

    def _show_jobs_on_strip(self):
        """Fire and forget: one LED sweep per running background job.

        Updates run one after another and each reads the job count when it
        runs, so a burst of starts and finishes still ends on the right count.
        A slow or missing led-server never touches the job or a turn.
        """
        url = self.settings.get("led_server")
        if not url or not self.status:
            return
        if self._led_lock is None:
            self._led_lock = asyncio.Lock()

        async def update():
            async with self._led_lock:
                try:
                    await asyncio.to_thread(led_jobs.show, url, len(self.status.jobs))
                except Exception as exc:
                    if self.settings.get("verbose"):
                        print(f"Could not update the LED strip: {exc!r}")

        task = asyncio.create_task(update())
        self._led_tasks.add(task)
        task.add_done_callback(self._led_tasks.discard)

    async def _announce(self, text: str):
        """Speak a reply nobody is waiting on an HTTP response for.

        Muted: text mute posts it to Discord instead, full mute drops it.
        """
        current = mute.mode()
        if current != "off":
            if current == "text":
                await asyncio.to_thread(mute.post_text, self.settings, text)
            return
        audio = await asyncio.to_thread(self._voice.generate_voice, text)
        await asyncio.to_thread(
            requests.post,
            f"{self.settings.get('speaker_server', 'http://pi1:3335')}/play",
            files={"file": ("announce.mp3", audio, "audio/mpeg")},
            data={"role": "voice"},
            headers={"X-Client-Name": "monika"},
            timeout=30,
        )

    async def _interrupt(self):
        """Stop the reply in flight and remember what the user heard of it."""
        heard = []
        if self._last_speech is not None:
            heard = self._last_speech.abort()
            self._last_speech = None
        if heard:
            self._interruption_note = INTERRUPTED_SPOKEN.format(heard=" ".join(heard))
        else:
            self._interruption_note = INTERRUPTED_SILENT
        # Only a turn that is still running has anything to stop; the reply
        # may just as well be finished and merely still playing.
        if self._lock.locked() and self._client is not None:
            self._interrupted = True
            try:
                await self._client.interrupt()
            except Exception as exc:
                if self.settings.get("verbose"):
                    print(f"Could not interrupt the turn: {exc!r}")

    async def _consume(self, client, splitter, speech) -> tuple[str, bool]:
        """Drain one response, speaking text as it arrives. -> (result, saw_result)"""
        result = ""
        saw_result = False
        async for msg in client.receive_response():
            if self.status and isinstance(msg, StreamEvent) and msg.parent_tool_use_id is None:
                self.status.stream_event(msg.event)
            if speech is not None and isinstance(msg, StreamEvent):
                # Subagent output is not part of the reply to the room.
                if msg.parent_tool_use_id is None:
                    self._feed_speech(msg.event, splitter, speech)
                continue
            if isinstance(msg, ResultMessage):
                saw_result = True
                self.session_id = msg.session_id
                if msg.subtype == "success" and msg.result:
                    result = msg.result
                elif msg.subtype == "error_max_turns":
                    # A stopped turn has no result, which would otherwise be silence.
                    result = TURN_LIMIT_REPLY
                    if speech is not None:
                        speech.say(result)
        return result, saw_result

    def _feed_speech(self, event: dict, splitter: SentenceSplitter, speech) -> None:
        kind = event.get("type")
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                for sentence in splitter.feed(delta.get("text", "")):
                    speech.say(sentence)
        elif kind == "content_block_stop":
            for sentence in splitter.flush():
                speech.say(sentence)

    async def _run_turn(self, prompt: Prompt, speech) -> str:
        await self._activate(prompt.conversation)
        self._check_inactivity()
        if self._drop_client:
            await self._disconnect()
        # Whatever was cleared before this turn is already settled; only a
        # clear that happens during it should reach the finally below.
        self._cleared = False

        try:
            blocks = build_blocks(prompt.attachments)
        except AttachmentError as exc:
            return str(exc)
        self._source = prompt.attributes.get("source")
        self._reply_to = prompt.attributes.get("reply_to")

        base_text = self._build_prompt_text(prompt)
        self.history.append({"role": "user", "content": base_text})
        self.update_webhook()

        send_text = base_text
        self._spoken = prompt.return_type == "audio"
        if self._spoken:
            send_text = base_text + VOICE_INSTRUCTION
            send_text += DELIVERY_STREAMED if speech is not None else DELIVERY_WHOLE
        else:
            send_text += DELIVERY_SILENT
        if self._spoken and mute.applies(self.settings, self._source):
            send_text += MUTED.get(mute.mode(), "")
        if self._interruption_note:
            send_text = f"{self._interruption_note}\n\n{send_text}"
            self._interruption_note = None
        if self._client is None and not self.session_id and self.initial_prompt:
            send_text = f"{self.initial_prompt}\n\n{send_text}"

        self._speech = speech
        if speech is not None:
            self._last_speech = speech
        self._interrupted = False
        if self.status:
            # A background job's report is not something the user said.
            heard = None if prompt.prompt.startswith("[Background task finished") else prompt.prompt
            self.status.turn_started(heard, self._source, self._spoken)
        splitter = SentenceSplitter()
        time_start = datetime.now()
        result = ""
        try:
            client = await self._ensure_client()
            await self._route_turn(client, prompt)
            if blocks:
                await client.query(_one_message(send_text, blocks))
            else:
                await client.query(send_text)
            result, _ = await self._consume(client, splitter, speech)
        except BaseException:
            # A CLI that has fallen over would otherwise poison every later
            # turn; the old process-per-prompt healed itself by dying. Keep the
            # session id so the replacement resumes where this left off.
            self._drop_client = True
            if self.status:
                self.status.turn_failed()
            raise
        finally:
            self._speech = None
            if self._cleared:
                # clear_context fired during this turn. The id the turn just
                # reported belongs to the session being thrown away, so drop
                # it again -- otherwise the next turn resumes what was cleared.
                self.session_id = None
                self._cleared = False
            if self._drop_client:
                await self._disconnect()
        time_delta = datetime.now() - time_start

        routing = router.mode(self.settings)
        if routing != "off":
            self._route_context[self._conversation or ""] = (
                f"User: {prompt.prompt[:300]}\nAssistant: {result[:300]}")
        if self.status:
            self.status.turn_finished(result)
        self.last_update = datetime.now()
        self.history.append({"role": "assistant", "content": result})

        # Long-term memory: the raw prompt, not the context-padded one the model
        # saw. Searched later by the `recall` skill.
        logged = prompt.prompt
        if prompt.attachments:
            names = ", ".join(str(a.get("name") or "file") for a in prompt.attachments)
            logged += f"\n[attached: {names}]"
        conversations.append(logged, result, session=self.session_id,
                             when=self.last_update)
        self._save_session()

        if self.settings.get("verbose"):
            print(f"Response took {time_delta.total_seconds()} seconds.")

        self.update_webhook()
        return result


async def _set_effort(client: ClaudeSDKClient, effort: str):
    """Set the thinking effort for the live session's next turns.

    The SDK has no method for this, so send the CLI's own apply_flag_settings
    control request (effortLevel), through the client's private query handle.
    Verified on claude-agent-sdk 0.1.81 with CLI 2.1.334.
    """
    await client._query._send_control_request(
        {"subtype": "apply_flag_settings", "settings": {"effortLevel": effort}})


async def _one_message(text: str, blocks: list[dict]):
    """One user message carrying text plus attachment blocks, as stream-json."""
    yield {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}, *blocks]},
        "parent_tool_use_id": None,
        "session_id": "default",
    }
