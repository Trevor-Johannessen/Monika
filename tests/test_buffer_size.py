"""Big tool results must not kill a query on the SDK's 1 MB stream-json line cap."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import controller as controller_mod
import orchestrationAgent as agent
from claude_agent_sdk import CLIJSONDecodeError


class BufferSizeTest(unittest.TestCase):
    def test_both_kinds_of_session_get_the_larger_buffer(self):
        args = [mock.MagicMock()] * 6
        self.assertEqual(agent.build_orchestrator_options({}, *args).max_buffer_size,
                         agent.DEFAULT_MAX_BUFFER_BYTES)
        self.assertEqual(agent.build_background_options({}).max_buffer_size,
                         agent.DEFAULT_MAX_BUFFER_BYTES)
        self.assertGreater(agent.DEFAULT_MAX_BUFFER_BYTES, 1024 * 1024)

    def test_the_setting_overrides_it(self):
        settings = {"sdk_max_buffer_bytes": 5_000_000}
        args = [mock.MagicMock()] * 6
        self.assertEqual(agent.build_orchestrator_options(settings, *args).max_buffer_size, 5_000_000)
        self.assertEqual(agent.build_background_options(settings).max_buffer_size, 5_000_000)


class OverflowReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_background_overflow_is_reported_briefly(self):
        c = controller_mod.Controller.__new__(controller_mod.Controller)
        c.settings, c.status = {}, None
        reports = []

        async def fake_query(prompt, options):
            raise CLIJSONDecodeError("x" * 2000, ValueError("Buffer size 2000000 exceeds limit 1048576"))
            yield

        async def report(prompt):
            reports.append(prompt.prompt)
            return ""

        c.prompt = report
        with mock.patch.object(controller_mod, "query", fake_query), \
                mock.patch.object(controller_mod, "build_background_options", lambda *a: None), \
                mock.patch.object(controller_mod.router, "background_model", mock.AsyncMock(return_value=None)):
            await c._run_background("big job", "cat a huge file", spoken=False)
        self.assertIn("more output than Monika can read", reports[0])
        self.assertNotIn("Buffer size", reports[0])


if __name__ == "__main__":
    unittest.main()
