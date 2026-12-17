from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from watcher.voice_guard import DEFAULTS, VoiceGuard, read_signals

T0 = 1797500000.0


class FakeSystemd:
    """systemctl is-active / stop / start for one unit."""

    def __init__(self, active=True):
        self.active = active
        self.calls = []

    def __call__(self, cmd, **kwargs):
        action = cmd[1]
        self.calls.append(action)
        if action == "is-active":
            return SimpleNamespace(returncode=0 if self.active else 3,
                                   stdout="active" if self.active else "inactive", stderr="")
        self.active = action == "start"
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


class VoiceGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg = dict(DEFAULTS, alert_file=str(root / "boil_alert.json"), status_dir=str(root),
                        state_file=str(root / "voice_guard.json"))
        self.windows = []
        self.write_alert()
        self.systemd = FakeSystemd()
        self.tg = FakeTelegram()
        self.guard = VoiceGuard(self.cfg, self.tg, run=self.systemd)

    def tearDown(self):
        self.tmp.cleanup()

    def write_alert(self):
        Path(self.cfg["alert_file"]).write_text(json.dumps({"windows": self.windows, "opened": {}}), "utf-8")

    def window(self, reason, start, minutes):
        self.windows.append({"reason": reason, "start": start, "end": start + minutes * 60, "every": 3})
        self.write_alert()

    def buyer(self, name, now, armed=(), state="watching"):
        updated = datetime.fromtimestamp(now, timezone.utc).isoformat()
        Path(self.cfg["status_dir"], "%s.json" % name).write_text(json.dumps(
            {"name": name, "state": state, "armed": list(armed), "updated_at": updated}), "utf-8")

    def test_link_sale_ends_when_every_link_is_gone(self):
        self.buyer("boil", T0)
        self.buyer("boil_b", T0)
        self.guard.step(T0)
        self.assertTrue(self.systemd.active)
        # An announcement: off, TG says so.
        self.window("announce", T0 + 10, 20)
        self.guard.step(T0 + 10)
        self.assertFalse(self.systemd.active)
        self.assertIn("🔇", self.tg.sent[-1])
        # The link comes, A orders, B still rushes the sold-out link.
        url = "https://cloud.boil.network/store/festive-offer/x"
        self.buyer("boil", T0 + 200, [url], state="ordering")
        self.buyer("boil_b", T0 + 200, [url])
        self.guard.step(T0 + 200)
        self.buyer("boil", T0 + 230)  # A bought (or gave up): no link left
        self.guard.step(T0 + 230)
        self.assertFalse(self.systemd.active)
        # B drops it after the 60 s rush: over, though the 20-min window runs on.
        self.buyer("boil_b", T0 + 262)
        self.buyer("boil", T0 + 262)
        self.guard.step(T0 + 262)
        self.assertTrue(self.systemd.active)
        self.assertIn("🔊", self.tg.sent[-1])
        self.assertIn("抢购结束", self.tg.sent[-1])
        # The same window still running does not stop it again ...
        self.guard.step(T0 + 300)
        self.assertTrue(self.systemd.active)
        # ... a new link (posted again) does.
        self.buyer("boil", T0 + 400, [url])
        self.guard.step(T0 + 400)
        self.assertFalse(self.systemd.active)

    def test_announcement_only_waits_for_the_window(self):
        self.window("announce", T0, 10)
        self.guard.step(T0)
        self.assertFalse(self.systemd.active)
        self.guard.step(T0 + 9 * 60)
        self.assertFalse(self.systemd.active)
        self.guard.step(T0 + 10 * 60)
        self.assertTrue(self.systemd.active)

    def test_at_most_max_minutes_plus_grace_for_an_order(self):
        self.window("target-card-553", T0, 30)
        self.guard.step(T0)
        self.assertFalse(self.systemd.active)
        self.buyer("boil", T0 + 15 * 60 - 1, ["u"], state="ordering")
        self.guard.step(T0 + 15 * 60)
        self.assertFalse(self.systemd.active)  # an order in progress: grace
        self.buyer("boil", T0 + 18 * 60 - 1, ["u"], state="ordering")
        self.guard.step(T0 + 18 * 60)
        self.assertTrue(self.systemd.active)
        self.assertIn("15 分钟上限", self.tg.sent[-1])
        # The window and link it already saw keep it on.
        self.buyer("boil", T0 + 19 * 60, ["u"])
        self.guard.step(T0 + 19 * 60)
        self.assertTrue(self.systemd.active)

    def test_cap_without_order(self):
        self.window("target-card-553", T0, 30)
        self.guard.step(T0)
        self.guard.step(T0 + 15 * 60)
        self.assertTrue(self.systemd.active)

    def test_stale_and_paused_buyers_are_ignored(self):
        self.buyer("boil", T0 - 600, ["u"])  # not running
        self.buyer("boil_b", T0, ["v"], state="paused")
        self.assertEqual(read_signals(self.cfg, T0), (set(), set(), False))
        self.buyer("boil_c", T0, ["w"])
        self.assertEqual(read_signals(self.cfg, T0)[1], {"link:boil_c:w"})

    def test_voice_already_off_is_left_off(self):
        self.systemd.active = False
        self.window("announce", T0, 5)
        self.guard.step(T0)
        self.guard.step(T0 + 6 * 60)
        self.assertNotIn("start", self.systemd.calls)
        self.assertEqual(self.tg.sent, [])

    def test_state_survives_a_restart(self):
        self.window("announce", T0, 5)
        self.guard.step(T0)
        again = VoiceGuard(self.cfg, self.tg, run=self.systemd)
        self.assertTrue(again.state["off"] and again.state["ours"])
        again.step(T0 + 6 * 60)
        self.assertTrue(self.systemd.active)


if __name__ == "__main__":
    unittest.main()
