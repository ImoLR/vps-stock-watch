from __future__ import annotations

import unittest

from watcher.tw_sub_refresh import differences, find_node, node_in_config, outbound_of, parse_sub

LINE = ("vless://{uuid}@{addr}:443?encryption=none&security=tls&sni=media.example.com&fp=chrome&type=ws"
        "&host=media.example.com&path=%2Fabc%2F22112#{name}")


def sub(*nodes):
    return "\n".join(LINE.format(uuid=u, addr=a, name=n) for u, a, n in nodes)


class TwSubRefreshTest(unittest.TestCase):
    def test_parse_skips_cdn_copies_and_finds_the_whole_tag(self):
        raw = sub(("u1", "156.224.29.157", "%E4%B8%AD%E5%9C%8B%E5%8F%B0%E7%81%A3-TW-4789%C2%B7%E6%A1%83%E5%9C%92"),
                  ("u1", "104.25.20.20", "%E4%B8%AD%E5%9C%8B%E5%8F%B0%E7%81%A3-TW-4789%C2%B7%E6%A1%83%E5%9C%92%C2%B7CDN"),
                  ("u2", "156.224.29.157", "TW-47890"))
        nodes = parse_sub(raw)
        self.assertEqual(len(nodes), 2)
        node = find_node(nodes, "TW-4789")
        self.assertEqual((node["address"], node["uuid"], node["path"]), ("156.224.29.157", "u1", "/abc/22112"))
        self.assertEqual(find_node(nodes, "TW-47890")["uuid"], "u2")
        self.assertIsNone(find_node(nodes, "TW-1"))

    def test_a_new_entry_address_is_a_difference(self):
        node = parse_sub(sub(("u1", "156.224.29.157", "TW-4789")))[0]
        config = {"outbounds": [outbound_of(dict(node, address="45.78.30.28"), "tw4789"), {"tag": "direct"}]}
        old = node_in_config(config, "tw4789")
        self.assertEqual(differences(old, node), ["address 45.78.30.28 → 156.224.29.157"])
        self.assertEqual(differences(node_in_config({"outbounds": [outbound_of(node, "tw4789")]}, "tw4789"), node), [])
        # A new UUID is named, never shown.
        self.assertEqual(differences(old, dict(node, address="45.78.30.28", uuid="secret")), ["UUID"])



class RefresherRunTest(unittest.TestCase):
    """Every failure reaches Telegram (2026-12-21..26: five silent days)."""

    def refresher(self, tmp, hour=3):
        import json
        from pathlib import Path
        from unittest import mock

        from watcher import tw_sub_refresh as tw

        config = Path(tmp) / "config.json"
        node = parse_sub(sub(("u1", "45.78.30.28", "🇹🇼TW-4789")))[0]
        config.write_text(json.dumps({"outbounds": [outbound_of(node, "tw4789")]}))
        cfg = dict(tw.DEFAULTS, data_dir=str(Path(tmp) / "tw_sub"), xray_config=str(config))
        telegram = mock.Mock()
        with mock.patch.object(tw, "datetime", wraps=tw.datetime) as dt:
            dt.now.return_value = tw.datetime(2026, 12, 26, hour, 20)
            refresher = tw.Refresher(cfg, telegram)
        return refresher, telegram

    def test_new_config_is_tested_as_json(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from watcher import tw_sub_refresh as tw

        with tempfile.TemporaryDirectory() as tmp:
            refresher, _ = self.refresher(tmp)
            node = parse_sub(sub(("u1", "156.224.29.157", "🇹🇼TW-4789")))[0]
            ok = mock.Mock(returncode=0, stdout="", stderr="")
            with mock.patch.object(tw.subprocess, "run", return_value=ok) as run, mock.patch.object(tw.time, "sleep"):
                refresher.apply(node)
            tested = run.call_args_list[0].args[0][-1]
            self.assertTrue(tested.endswith("config.new.json"), tested)
            self.assertEqual(node_in_config(__import__("json").loads(Path(refresher.cfg["xray_config"]).read_text()),
                                            "tw4789")["address"], "156.224.29.157")

    def test_failures_are_told_at_night_once_then_recovery(self):
        import tempfile
        from unittest import mock

        from watcher import tw_sub_refresh as tw

        with tempfile.TemporaryDirectory() as tmp:
            refresher, telegram = self.refresher(tmp, hour=3)  # a quiet hour
            self.assertTrue(refresher.quiet)
            changed = sub(("u2", "156.224.29.157", "🇹🇼TW-4789"))
            refused = mock.Mock(returncode=1, stdout="", stderr="Failed to get format")
            with mock.patch.object(refresher, "fetch", return_value=(changed, "")), \
                    mock.patch.object(tw.subprocess, "run", return_value=refused):
                self.assertEqual(refresher.run(), 1)
                self.assertEqual(refresher.run(), 1)  # the same failure: not sent again
            self.assertEqual(telegram.send.call_count, 1)
            self.assertIn("新配置没能换上", telegram.send.call_args.args[0])
            # A crash is told too.
            with mock.patch.object(refresher, "fetch", return_value=(changed, "")), \
                    mock.patch.object(tw, "parse_sub", side_effect=KeyError("boom")):
                self.assertEqual(refresher.run(), 1)
            self.assertEqual(telegram.send.call_count, 2)
            self.assertIn("检查程序出错", telegram.send.call_args.args[0])
            # Working again: one ✅.
            same = sub(("u1", "45.78.30.28", "🇹🇼TW-4789"))
            with mock.patch.object(refresher, "fetch", return_value=(same, "")), \
                    mock.patch.object(tw, "trace", return_value="61.61.100.10"):
                self.assertEqual(refresher.run(), 0)
                self.assertEqual(refresher.run(), 0)
            self.assertEqual(telegram.send.call_count, 3)
            self.assertIn("恢复正常", telegram.send.call_args.args[0])

    def test_empty_subscription_and_fetch_failure_ask_for_a_new_address(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            refresher, telegram = self.refresher(tmp)
            with mock.patch.object(refresher, "fetch", return_value=("", "upload=0; download=0; total=0")):
                self.assertEqual(refresher.run(), 1)
            self.assertIn("一个节点都没有", telegram.send.call_args.args[0])
            with mock.patch.object(refresher, "fetch", side_effect=OSError("HTTP Error 404")):
                self.assertEqual(refresher.run(), 1)
            self.assertIn("新的订阅地址", telegram.send.call_args.args[0])
            self.assertEqual(telegram.send.call_count, 2)


    def test_quota_and_expiry_warnings(self):
        from watcher.tw_sub_refresh import Refresher

        gb = 2 ** 30
        self.assertEqual(Refresher.quota_warning("upload=0; download=%d; total=%d" % (1.48 * gb, 3 * gb)), "")
        self.assertIn("快用完了", Refresher.quota_warning("upload=0; download=%d; total=%d" % (2.8 * gb, 3 * gb)))
        self.assertEqual(Refresher.quota_warning(""), "")
        import tempfile
        import time as _time

        with tempfile.TemporaryDirectory() as tmp:
            refresher, _ = self.refresher(tmp)
            self.assertEqual(refresher.expire_warning("expire=0"), "")
            soon = refresher.expire_warning("expire=%d" % (_time.time() + 86400))
            self.assertIn("将在", soon)
            self.assertEqual(soon, refresher.expire_warning("expire=%d" % (_time.time() + 86400)))


if __name__ == "__main__":
    unittest.main()
