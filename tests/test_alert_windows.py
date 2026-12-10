from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from watcher.fac_tg_watch import FacTelegramWatch, Relay, RelayState, announced_time, open_prep_alert
from watcher.fac_trigger import alert_every, open_alert
from watcher.providers.boilcloud_sale import BoilcloudSaleProvider


def at(hour, minute, second=0):
    return datetime(2026, 11, 27, hour, minute, second).timestamp()


class AlertWindowTest(unittest.TestCase):
    def test_window_cooldown_and_hourly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "alert.json")
            now = at(16, 30)
            self.assertIsNone(alert_every(path, now))
            self.assertTrue(open_alert(path, "festive-offer-closed", 30, 5, hourly=True, now=now))
            self.assertEqual(alert_every(path, now + 60), 5.0)
            # The same signal again within the hour: no new window.
            self.assertFalse(open_alert(path, "festive-offer-closed", 30, 5, now=now + 600))
            # Around the full hour: 2 s; after the window: nothing.
            self.assertTrue(open_alert(path, "target-card-9", 30, 5, hourly=True, now=at(16, 50)))
            self.assertEqual(alert_every(path, at(16, 59, 30)), 2.0)
            self.assertEqual(alert_every(path, at(17, 1, 0)), 2.0)
            self.assertEqual(alert_every(path, at(17, 5, 0)), 5.0)
            self.assertIsNone(alert_every(path, at(17, 30)))
            # A window that starts later.
            self.assertTrue(open_alert(path, "announce-x", 5, 2, start=at(22, 58), now=at(17, 0)))
            self.assertIsNone(alert_every(path, at(22, 0)))
            self.assertEqual(alert_every(path, at(22, 59)), 2.0)

    def test_announced_time(self):
        now = at(20, 0)
        self.assertEqual(announced_time("今晚 23:00 開賣", now), at(23, 0))
        self.assertEqual(announced_time("0:00 JST 開賣", now), at(23, 0))
        self.assertEqual(announced_time("明早 9：30 上架", now), at(9, 30) + 24 * 3600)
        self.assertIsNone(announced_time("黑五盲盒即將開賣", now))

    def test_announcement_without_link_opens_a_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = Relay("BOIL", {"channel_id": -100, "link_hosts": ["cloud.boil.network"],
                                   "alert_file": "alert.json", "prep_words": ["盲盒", "開賣"]}, Path(tmp))
            path = str(Path(tmp) / "alert.json")
            now = time.time()
            # With a shop link: the buyer is woken instead.
            self.assertFalse(open_prep_alert(relay, "盲盒 https://cloud.boil.network/store/festive-offer/x", [], now))
            self.assertFalse(open_prep_alert(relay, "HKT 維護通知", [], now))
            self.assertTrue(open_prep_alert(relay, "黑五盲盒第二彈 稍後開賣", [], now))
            self.assertEqual(alert_every(path, now + 10), 3.0)

    def test_sale_page_open_or_emptied_opens_a_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "alert.json")
            item = BoilcloudSaleProvider({"name": "boilcloud_sale", "alert_file": path})
            item._note_open("festive-offer", True)  # first look: no window
            self.assertIsNone(alert_every(path))
            item._note_open("festive-offer", True)
            self.assertIsNone(alert_every(path))
            item._note_open("festive-offer", False)  # emptied
            self.assertIn(alert_every(path), (2.0, 5.0))  # 2 s around a full hour


if __name__ == "__main__":
    unittest.main()


class MessageActionPinMessage:  # stands in for telethon's service action
    pass


def post(chat_id, message_id, text, age, sender=0):
    return SimpleNamespace(id=message_id, chat_id=chat_id, raw_text=text, entities=[], buttons=None,
                           date=datetime.fromtimestamp(time.time() - age, timezone.utc),
                           sender_id=sender, fwd_from=None)


def pin_line(chat_id, message_id, pinned, sender=0):
    return SimpleNamespace(id=message_id, chat_id=chat_id, action=MessageActionPinMessage(),
                           reply_to_msg_id=pinned, sender_id=sender)


class PinTest(unittest.TestCase):
    """BOIL pinning an older post (user, 2026-12-10)."""

    def watch(self, tmp, posts):
        relay = Relay("BOIL", {"channel_id": -1001, "channel_username": "chan", "group_id": -1002,
                               "link_hosts": ["cloud.boil.network"], "alert_file": "alert.json",
                               "prep_words": ["盲盒", "開賣"]}, Path(tmp))
        relay.admins = {7}
        watch = FacTelegramWatch.__new__(FacTelegramWatch)
        watch.relays = [relay]
        watch.by_channel = {relay.channel_id: relay}
        watch.by_group = {relay.group_id: relay}
        watch.state = RelayState(Path(tmp) / "state.json")
        watch._lock = asyncio.Lock()
        watch._pins = {}
        watch.sent = []

        async def notify(text):
            watch.sent.append(text)

        async def get_messages(chat_id, ids=None):
            return posts.get((chat_id, ids))

        async def refresh_admins(relay, force=False):
            return None

        watch.notify = notify
        watch.refresh_admins = refresh_admins
        watch.client = SimpleNamespace(get_messages=get_messages)
        return watch, relay, str(Path(tmp) / "alert.json")

    def test_old_channel_post_pinned_opens_a_window_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            posts = {(-1001, 715): post(-1001, 715, "黑五盲盒第二彈 稍後開賣 https://cloud.boil.network/store/festive-offer",
                                        3 * 3600)}
            watch, relay, path = self.watch(tmp, posts)
            asyncio.run(watch.handle_channel(pin_line(-1001, 900, 715)))
            self.assertEqual(len(watch.sent), 1)
            self.assertIn("频道置顶了一条旧帖", watch.sent[0])
            self.assertIn("已进入警戒", watch.sent[0])
            self.assertIn("t.me/chan/715", watch.sent[0])
            self.assertEqual(alert_every(path), 3.0)  # a shop link doesn't stop a pinned post
            self.assertEqual(watch.state.relay("BOIL")["channel_last_id"], 900)
            # The same pin again (catch-up, pull, the channel's own pin update): nothing new.
            asyncio.run(watch.handle_channel(pin_line(-1001, 900, 715)))
            asyncio.run(watch.handle_pin(relay, -1001, 715))
            self.assertEqual(len(watch.sent), 1)

    def test_new_post_pinned_was_relayed_already(self):
        with tempfile.TemporaryDirectory() as tmp:
            watch, relay, path = self.watch(tmp, {(-1001, 716): post(-1001, 716, "盲盒 稍後開賣", 60)})
            asyncio.run(watch.handle_pin(relay, -1001, 716))
            self.assertEqual(watch.sent, [])
            self.assertIsNone(alert_every(path))

    def test_old_post_without_a_sale_word_is_relayed_without_a_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            watch, relay, path = self.watch(tmp, {(-1001, 600): post(-1001, 600, "HKT 維護通知", 86400)})
            asyncio.run(watch.handle_pin(relay, -1001, 600))
            self.assertEqual(len(watch.sent), 1)
            self.assertNotIn("警戒", watch.sent[0])
            self.assertIsNone(alert_every(path))

    def test_group_pin_counts_only_from_boil_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            posts = {(-1002, 50): post(-1002, 50, "盲盒 開賣啦", 7200, sender=99),
                     (-1002, 51): post(-1002, 51, "盲盒 開賣啦", 7200, sender=99)}
            watch, relay, path = self.watch(tmp, posts)
            asyncio.run(watch.handle_pin(relay, -1002, 50, pinner=98))  # a member's post, a community admin
            self.assertEqual(watch.sent, [])
            asyncio.run(watch.handle_pin(relay, -1002, 51, pinner=7))  # pinned by BOIL's own account
            self.assertEqual(len(watch.sent), 1)
            self.assertIn("群里置顶了一条旧帖", watch.sent[0])
            self.assertIsNotNone(alert_every(path))

    def test_relay_without_an_alert_file_ignores_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            watch, relay, _ = self.watch(tmp, {(-1001, 715): post(-1001, 715, "盲盒 開賣", 7200)})
            relay.alert_file = None
            asyncio.run(watch.handle_pin(relay, -1001, 715))
            self.assertEqual(watch.sent, [])
