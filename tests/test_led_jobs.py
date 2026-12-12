"""One LED sweep per background job, kept in step as jobs start and finish."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import controller as controller_mod
import led_jobs
from status import Status

URL = "http://led:3337"


class FakeStrip:
    """Just enough of led-server: keyed effects that can be posted, listed, deleted."""

    def __init__(self, fail=False):
        self.effects, self.next_id, self.fail = {}, 1, fail

    def _resp(self, body=None):
        r = mock.Mock()
        r.json.return_value = body or {}
        r.raise_for_status.return_value = None
        return r

    def post(self, url, json=None, timeout=None):
        if self.fail:
            raise ConnectionError("led-server down")
        assert timeout and timeout <= 5
        for eid, e in self.effects.items():
            if (e["layer"], e["key"]) == (json["layer"], json["key"]):
                self.effects[eid] = json
                return self._resp()
        self.effects[self.next_id] = json
        self.next_id += 1
        return self._resp()

    def get(self, url, timeout=None):
        return self._resp({"effects": [{"id": i, **e} for i, e in self.effects.items()]})

    def delete(self, url, timeout=None):
        self.effects.pop(int(url.rsplit("/", 1)[1]))
        return self._resp()

    def sweeps(self):
        return sorted((e for e in self.effects.values() if e["key"].startswith("agent-status")),
                      key=lambda e: e["segment"]["start_pct"])


def patched(strip):
    return mock.patch.multiple(led_jobs.requests, post=strip.post, get=strip.get,
                               delete=strip.delete)


class ShowTest(unittest.TestCase):
    def test_one_sweep_per_job_then_clear(self):
        strip = FakeStrip()
        strip.effects[99] = {"layer": "base", "key": "room", "pattern": "solid"}
        with patched(strip):
            led_jobs.show(URL, 3)
            s = strip.sweeps()
            self.assertEqual([e["key"] for e in s], ["agent-status", "agent-status-2", "agent-status-3"])
            self.assertTrue(all(e["pattern"] == "scanner" and e["colors"] == ["#FFB000"]
                                and e["speed"] == 45 and e["layer"] == "ambient"
                                and e["replace"] is False for e in s))
            self.assertEqual([e["reverse"] for e in s], [False, True, False])
            self.assertEqual([round(e["segment"]["start_pct"]) for e in s], [0, 33, 67])
            self.assertNotIn("length_pct", s[-1]["segment"])

            led_jobs.show(URL, 1)
            s = strip.sweeps()
            self.assertEqual(len(s), 1)
            self.assertEqual(s[0]["segment"], {"start_pct": 0.0})  # whole strip again

            led_jobs.show(URL, 0)
            self.assertEqual(strip.sweeps(), [])
        self.assertIn(99, strip.effects)  # the room light is left alone


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def controller(self, settings):
        c = controller_mod.Controller.__new__(controller_mod.Controller)
        c.settings, c.status, c._led_tasks = settings, Status(), set()
        return c

    async def drain(self, c):
        while c._led_tasks:
            await asyncio.gather(*list(c._led_tasks))

    async def test_follows_jobs_starting_and_finishing(self):
        strip = FakeStrip()
        c = self.controller({"led_server": URL})
        with patched(strip):
            a = c.status.job_started("a")
            c._show_jobs_on_strip()
            b = c.status.job_started("b")
            c._show_jobs_on_strip()
            await self.drain(c)
            self.assertEqual(len(strip.sweeps()), 2)
            c.status.job_finished(a)
            c._show_jobs_on_strip()
            await self.drain(c)
            self.assertEqual(len(strip.sweeps()), 1)
            c.status.job_finished(b)
            c._show_jobs_on_strip()
            await self.drain(c)
            self.assertEqual(strip.sweeps(), [])

    async def test_strip_down_never_raises(self):
        c = self.controller({"led_server": URL})
        with patched(FakeStrip(fail=True)):
            c.status.job_started("a")
            c._show_jobs_on_strip()
            await self.drain(c)  # no exception

    async def test_no_url_no_calls(self):
        c = self.controller({})
        with mock.patch.object(led_jobs, "show") as show:
            c._show_jobs_on_strip()
            await self.drain(c)
        show.assert_not_called()

    async def test_a_background_job_lights_and_clears_the_strip(self):
        strip = FakeStrip()
        c = self.controller({"led_server": URL})
        seen = []

        async def fake_query(prompt, options):
            await self.drain(c)
            seen.append(len(strip.sweeps()))
            return
            yield

        async def fake_prompt(report):
            return ""

        c.prompt = fake_prompt
        with patched(strip), \
                mock.patch.object(controller_mod, "query", fake_query), \
                mock.patch.object(controller_mod, "build_background_options", lambda *a: None), \
                mock.patch.object(controller_mod.router, "background_model",
                                  mock.AsyncMock(return_value="m")):
            await c._run_background("job", "do it", spoken=False)
            await self.drain(c)
        self.assertEqual(seen, [1])
        self.assertEqual(strip.sweeps(), [])


if __name__ == "__main__":
    unittest.main()
