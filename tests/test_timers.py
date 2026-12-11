"""GET /status timers: read from `schedule.py list`, only the spoken ones, never blocking."""
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import timers

LISTING = (
    "18\tFri Dec 11 19:58:00 2026\t[SCHEDULED] A job you scheduled earlier has just fired. "
    "Follow the scheduler skill's \"When a scheduled job fires\" instructions. Announce out loud: \"Your timer is up.\"\n"
    "19\tFri Dec 11 18:30:00 2026\t[SCHEDULED] ... Announce out loud: \"The pasta is done.\"\n"
    "20\tSat Dec 12 06:00:00 2026\t[SCHEDULED] ... Check whether the backup ran.\n"
    "21\tSat Dec 12 07:00:00 2026\t(not scheduled by this skill)\n"
)


class TimersTest(unittest.TestCase):
    def test_parse_keeps_announcements_soonest_first(self):
        got = timers.parse(LISTING)
        self.assertEqual([(t["id"], t["message"]) for t in got],
                         [(19, "The pasta is done."), (18, "Your timer is up.")])
        self.assertEqual(got[1]["at"], datetime(2026, 12, 11, 19, 58).timestamp())

    def test_parse_nothing_scheduled(self):
        self.assertEqual(timers.parse("(nothing scheduled)\n"), [])

    def test_pending_refreshes_in_background_and_drops_past_due(self):
        now = time.time()
        listing = (f"1\t{datetime.fromtimestamp(now + 600):%a %b %d %H:%M:%S %Y}\t... Announce out loud: \"soon\"\n"
                   f"2\t{datetime.fromtimestamp(now - 60):%a %b %d %H:%M:%S %Y}\t... Announce out loud: \"firing\"\n")
        done = mock.Mock(returncode=0, stdout=listing)
        with mock.patch.object(timers, "_timers", []), mock.patch.object(timers, "_fetched", 0.0), \
                mock.patch("timers.subprocess.run", return_value=done) as run:
            timers.pending()                              # starts the refresh, never waits for it
            for _ in range(100):
                if timers._timers:
                    break
                time.sleep(0.01)
            self.assertEqual([t["message"] for t in timers.pending()], ["soon"])
            self.assertEqual(run.call_count, 1)           # cached within REFRESH_S

    def test_failed_refresh_keeps_the_last_list(self):
        old = [{"id": 1, "at": time.time() + 600, "message": "kept"}]
        with mock.patch.object(timers, "_timers", old), mock.patch.object(timers, "_fetched", 0.0), \
                mock.patch("timers.subprocess.run", side_effect=OSError("no ssh")):
            timers.pending()
            time.sleep(0.05)
            self.assertEqual(timers.pending(), old)


if __name__ == "__main__":
    unittest.main()
