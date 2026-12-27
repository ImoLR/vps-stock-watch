import unittest

from watcher.app import WatcherApp
from watcher.autobuy_status import ProblemAlert


class ProblemAlertTests(unittest.TestCase):
    def test_told_once_reminded_every_12_hours_and_recovery(self):
        now = [0.0]
        sent = []
        alert = ProblemAlert(sent.append, 12, clock=lambda: now[0])
        alert.ok("✅")
        self.assertEqual(sent, [])
        alert.bad("⚠️ login")
        alert.bad("⚠️ login")
        self.assertEqual(sent, ["⚠️ login"])
        now[0] = 12 * 3600
        alert.bad("⚠️ login")
        self.assertEqual(len(sent), 2)
        self.assertIn("已持续 12 小时", sent[1])
        alert.ok("✅")
        alert.ok("✅")
        self.assertEqual(sent[2:], ["✅"])

    def test_quiet_first_problem_still_gets_recovery(self):
        sent = []
        alert = ProblemAlert(sent.append, 12, clock=lambda: 0.0)
        alert.bad("⚠️", quiet=True)
        self.assertEqual(sent, [])
        alert.ok("✅")
        self.assertEqual(sent, ["✅"])


class ProviderOutageReminderTests(unittest.TestCase):
    def test_reminder_due_12_hours_after_the_last_tg(self):
        app = WatcherApp.__new__(WatcherApp)
        app.config = {"outage_repeat_hours": 12}
        self.assertIsNone(app._outage_reminder_due({}))
        self.assertIsNotNone(app._outage_reminder_due({"outage_alerted_at": "2026-01-01T00:00:00Z"}))
        self.assertIsNone(app._outage_reminder_due({
            "outage_alerted_at": "2026-01-01T00:00:00Z",
            "outage_reminded_at": "2999-01-01T00:00:00Z",
        }))


if __name__ == "__main__":
    unittest.main()
