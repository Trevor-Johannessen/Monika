"""GET/POST /settings: runtime settings, currently voice_expressiveness."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

stubs = {name: mock.MagicMock() for name in ("controller", "voice", "voice_elevenlabs", "dashboard", "speech")}
with mock.patch.dict(sys.modules, stubs):
    import server
import stability


class SettingsApiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(stability, "PREFS_PATH", Path(tmp.name) / "voice.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_default_then_set_low(self):
        self.assertEqual(await server.get_runtime_settings(),
                         {"settings": {"voice_expressiveness": "default"},
                          "options": {"voice_expressiveness": ["default", "low"]}})
        reply = await server.set_runtime_settings({"voice_expressiveness": "low"})
        self.assertEqual(reply["settings"], {"voice_expressiveness": "low"})
        self.assertEqual(stability.fallback(), 0.85)

    async def test_bad_input_is_400_and_changes_nothing(self):
        for body in ({"voice_expressiveness": "loud"}, {"volume": 3},
                     {"voice_expressiveness": "low", "nope": 1}):
            with self.subTest(body=body), self.assertRaises(HTTPException) as cm:
                await server.set_runtime_settings(body)
            self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(stability.expressiveness(), "default")


if __name__ == "__main__":
    unittest.main()
