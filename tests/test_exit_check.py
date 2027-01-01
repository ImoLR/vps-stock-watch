from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from watcher import exit_check as ec

CONFIG = {
    "boil_autobuy": {
        "proxy": "socks5://127.0.0.1:1089", "exit_name": "hk99u",
        "backup_exits": [{"name": "158", "proxy": "socks5://127.0.0.1:1090"},
                         {"name": "hk99u-v6", "proxy": "socks5://127.0.0.1:1189", "family": "ipv6", "via": "hk99u"}],
        "accounts": {
            "b": {"label": "B号", "proxy": "socks5://127.0.0.1:1092", "exit_name": "tw61", "backup_exits": []},
            "d": {"label": "D号", "proxy": "socks5://127.0.0.1:1082", "exit_name": "tcs", "backup_exits": []},
        },
    },
    "dmit_autobuy": {"enabled": True, "proxy": "socks5://127.0.0.1:1081",
                     "probe_exits": [{"name": "DataWave HK2", "proxy": "socks5://127.0.0.1:1112"}]},
    "providers": [
        {"name": "dmit", "enabled": True, "proxy": "socks5://127.0.0.1:1081"},  # same port as dmit-egress
        {"name": "boilcloud_sale", "type": "boilcloud_sale", "enabled": True,
         "probe_exits": [{"name": "AWS HK", "proxy": "socks5://127.0.0.1:1086"}]},
        {"name": "off", "enabled": False, "proxy": "socks5://127.0.0.1:1999"},
    ],
}


class ExitCheckTest(unittest.TestCase):
    def cfg(self, tmp):
        return dict(ec.DEFAULTS, enabled=True, state_file=str(Path(tmp) / "exit_check.json"),
                    expect_ip={"tw61": "61.61.100.10"}, gap_seconds=0, recheck_minutes=0)

    def test_collects_every_exit_once_with_the_right_trace_page(self):
        exits = ec.collect(CONFIG, dict(ec.DEFAULTS))
        self.assertEqual([(e["name"], ec.port_of(e["proxy"])) for e in exits],
                         [("hk99u", "1089"), ("158", "1090"), ("hk99u-v6", "1189"), ("tw61", "1092"),
                          ("tcs", "1082"), ("dmit-egress", "1081"), ("DataWave HK2", "1112"), ("AWS HK", "1086")])
        by = {e["name"]: e for e in exits}
        self.assertEqual((by["tw61"]["owner"], by["tw61"]["family"]), ("b", "ipv4"))
        self.assertEqual(by["hk99u-v6"]["family"], "ipv6")
        self.assertIn("challenges.cloudflare.com", by["tcs"]["url"])
        self.assertIn("cloud.boil.network", by["AWS HK"]["url"])  # probe keys allow only BOIL
        self.assertEqual(by["AWS HK"]["owner"], "")

    def test_dead_exit_wrong_ip_family_and_shared_ip_are_told(self):
        seen = {"1089": "58.153.168.77", "1090": "2001:b011::1", "1189": "2404:c804::1", "1092": "",
                "1082": "58.153.168.77", "1081": "114.38.246.216", "1112": "103.97.175.50", "1086": "2406:da1e::1"}

        def trace(proxy, url, timeout):
            ip = seen[ec.port_of(proxy)]
            return {"ip": ip, "loc": "TW"} if ip else {"error": "curl: (35) Recv failure: Connection reset by peer"}

        with tempfile.TemporaryDirectory() as tmp:
            telegram = mock.Mock()
            check = ec.ExitCheck(CONFIG, self.cfg(tmp), telegram)
            with mock.patch.object(ec, "trace", side_effect=trace) as traced, mock.patch.object(ec.time, "sleep"):
                self.assertEqual(check.run(), 2)
            self.assertEqual(traced.call_count, 8 + 2)  # the 2 failed ones looked at again
            text = telegram.send.call_args.args[0]
            self.assertIn("tw61（1092）：不通", text)
            self.assertIn("158（1090）：走了 IPv6", text)
            self.assertIn("58.153.168.77 被几个号同时用", text)
            self.assertNotIn("AWS HK", text)  # probes may leave over IPv6
            state = json.loads(Path(tmp, "exit_check.json").read_text())
            self.assertEqual(len(state["problems"]), 3)

    def test_all_good_sends_nothing_and_a_recovered_exit_is_not_told(self):
        calls = {"n": 0}

        def trace(proxy, url, timeout):
            calls["n"] += 1
            if ec.port_of(proxy) == "1092":
                # Still reconnecting after 04:00 at first, fine 5 minutes later.
                return {"ip": "61.61.100.10"} if calls["n"] > 8 else {"error": "timeout"}
            ip = {"1189": "2404:c804::1", "1086": "2406:da1e::1"}.get(ec.port_of(proxy), "10.0.0.%s" % calls["n"])
            return {"ip": ip}

        with tempfile.TemporaryDirectory() as tmp:
            telegram = mock.Mock()
            with mock.patch.object(ec, "trace", side_effect=trace), mock.patch.object(ec.time, "sleep"):
                self.assertEqual(ec.ExitCheck(CONFIG, self.cfg(tmp), telegram).run(), 0)
            telegram.send.assert_not_called()

    def test_fixed_ip_must_match(self):
        exit_ = {"name": "tw61", "family": "ipv4"}
        self.assertEqual(ec.problems_of(exit_, {"ip": "61.61.100.10"}, {"expect_ip": {"tw61": "61.61.100.10"}}), [])
        self.assertIn("应该是 61.61.100.10",
                      ec.problems_of(exit_, {"ip": "61.61.100.11"}, {"expect_ip": {"tw61": "61.61.100.10"}})[0])

    def test_exits_that_follow_their_node_expect_the_ip_last_seen(self):
        """B's backups (user, 2027-01-01) may change IP: the one tw_sub_refresh saw last counts."""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            config = {"tw_sub_refresh": {"data_dir": tmp, "backups": [
                {"name": "tw26021", "want_ip": "60.249.1.53", "follow": "node"},
                {"name": "tw22524", "want_ip": "124.218.128.141", "follow": "node"},
                {"name": "fixed", "want_ip": "1.2.3.4"}]}}
            self.assertEqual(ec.followed_ips(config), {"tw26021": "60.249.1.53", "tw22524": "124.218.128.141"})
            (Path(tmp) / "state.json").write_text(json.dumps({"backups": {"tw26021": {"ip": "60.249.9.9"}}}))
            self.assertEqual(ec.followed_ips(config)["tw26021"], "60.249.9.9")
        self.assertEqual(ec.followed_ips({}), {})


if __name__ == "__main__":
    unittest.main()
