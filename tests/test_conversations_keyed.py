"""Each keyed conversation (a Discord thread) keeps a session of its own."""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import controller as controller_mod


def bare_controller():
    c = controller_mod.Controller.__new__(controller_mod.Controller)
    c.settings = {}
    c.session_id = None
    c.last_update = datetime.now()
    c._conversation = None
    c._parked = {}
    c._client = None
    c._drop_client = False
    c._cleared = False
    c._interruption_note = None
    c.history = []
    return c


class KeyedConversationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        patches = [
            mock.patch.object(controller_mod, "STATE_PATH", self.state),
            mock.patch.object(controller_mod, "_transcript_exists", lambda sid: True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.c = bare_controller()

    async def test_threads_and_room_keep_separate_sessions(self):
        c = self.c
        c.session_id = "room"
        await c._activate("discord:1")
        self.assertIsNone(c.session_id)  # a new thread starts fresh
        c.session_id = "thread-1"
        await c._activate("discord:2")
        c.session_id = "thread-2"
        await c._activate("discord:1")
        self.assertEqual(c.session_id, "thread-1")
        await c._activate(None)
        self.assertEqual(c.session_id, "room")

    async def test_switching_drops_the_live_client(self):
        c = self.c
        client = mock.AsyncMock()
        c._client = client
        await c._activate("discord:1")
        client.disconnect.assert_awaited_once()
        self.assertIsNone(c._client)

    async def test_same_conversation_keeps_the_client(self):
        c = self.c
        client = mock.AsyncMock()
        c._client = client
        await c._activate(None)
        client.disconnect.assert_not_awaited()

    async def test_only_the_room_times_out(self):
        c = self.c
        stale = datetime.now() - timedelta(hours=5)
        await c._activate("discord:1")
        c.session_id, c.last_update = "thread-1", stale
        c._check_inactivity()
        self.assertEqual(c.session_id, "thread-1")
        await c._activate(None)
        c.session_id, c.last_update = "room", stale
        c._check_inactivity()
        self.assertIsNone(c.session_id)

    async def test_a_deleted_transcript_starts_fresh(self):
        c = self.c
        c._parked["discord:1"] = {"session_id": "gone", "last_update": "2026-01-01T00:00:00"}
        with mock.patch.object(controller_mod, "_transcript_exists", lambda sid: False):
            await c._activate("discord:1")
        self.assertIsNone(c.session_id)

    async def test_threads_survive_a_restart(self):
        c = self.c
        c.session_id = "room"
        await c._activate("discord:1")
        c.session_id = "thread-1"
        c._save_session()

        again = bare_controller()
        again._restore_session()
        self.assertEqual(again.session_id, "room")
        await again._activate("discord:1")
        self.assertEqual(again.session_id, "thread-1")

    async def test_an_old_state_file_still_loads(self):
        self.state.write_text('{"session_id": "room", "last_update": "%s"}'
                              % datetime.now().strftime(controller_mod.TIME_FORMAT))
        c = bare_controller()
        c._restore_session()
        self.assertEqual(c.session_id, "room")
        self.assertEqual(c._parked, {})


class TranscriptExistsTest(unittest.TestCase):
    def test_looks_in_the_cli_project_dir_for_the_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "projects" / "-usr-local-bin-monika"
            project.mkdir(parents=True)
            (project / "abc.jsonl").write_text("")
            with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": tmp}), \
                    mock.patch("os.getcwd", return_value="/usr/local/bin/monika"):
                self.assertTrue(controller_mod._transcript_exists("abc"))
                self.assertFalse(controller_mod._transcript_exists("xyz"))


if __name__ == "__main__":
    unittest.main()
