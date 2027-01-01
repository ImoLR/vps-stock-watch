from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher.app import WatcherApp
from watcher.route_watch import (
    MisakaRouteWatcher,
    RouteChange,
    RouteStateStore,
    RouteWatchError,
    normalized_asn_path,
    route_features,
)
from watcher.models import Product
from watcher.state import StateStore
from watcher.telegram import (
    ROUTE_STATUS_CALLBACK,
    format_route_changes,
    format_route_status,
)


class FakeTelegram:
    chat_id = "12345"

    def __init__(self):
        self.sent = []
        self.answered = []

    def send(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))
        return {"message_id": len(self.sent)}

    def answer_callback(self, callback_query_id, text=None, show_alert=False):
        self.answered.append((callback_query_id, text, show_alert))


def callback(data):
    return {
        "callback_query": {
            "id": "route-callback",
            "from": {"id": 12345},
            "message": {"chat": {"id": 12345}},
            "data": data,
        }
    }


def node(country="HK", node_id="234"):
    return {
        "id": node_id,
        "probe_id": int(node_id),
        "country_code": country,
        "location": {"HK": "Hong Kong", "TW": "Taipei", "JP": "Tokyo"}[country],
        "level": "Premium Plus",
        "test_ipv4": "45.11.104.140",
        "test_ipv6": "2407:b9c0:f001:7::2",
    }


def target(target_id="telecom", operator="China Telecom"):
    return {
        "id": target_id,
        "operator": operator,
        "label": "广东电信",
        "ip": "202.96.128.86",
    }


def snapshot(path, rtt=30.0):
    return {
        "measured_at": "2026-09-29T00:00:00Z",
        "report_id": "report-1",
        "source_probe_id": "234",
        "destination_reached": True,
        "raw_hops": [],
        "normalized_asn_path": list(path),
        "fingerprint": ">".join(path),
        "features": route_features(path),
        "destination_rtt_ms": rtt,
        "asn_enriched_hops": len(path),
        "public_hops": len(path),
    }


class FakeASNResolver:
    def __init__(self, mapping):
        self.mapping = mapping

    def enrich(self, ip, cache, org_cache):
        value = self.mapping.get(ip)
        cache[ip] = value
        return value


class FakeWebSocket:
    def __init__(self):
        self.messages = iter(
            [
                "./channel-1",
                json.dumps(
                    {
                        "created": True,
                        "id": "report-1",
                        "created_at": "2026-09-29T00:00:00Z",
                        "tasks": [{"id": "task-1", "probe_id": 234}],
                    }
                ),
                "M/task-1/0/H/45.11.104.140",
                "M/task-1/0/P/1000/1",
                "M/task-1/1/H/202.96.128.86",
                "M/task-1/1/P/30000/2",
                "M/task-1/C",
            ]
        )
        self.sent = []

    def recv(self):
        return next(self.messages)

    def send(self, value):
        self.sent.append(json.loads(value))

    def settimeout(self, _value):
        pass

    def close(self):
        pass


class RouteDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RouteStateStore(str(Path(self.directory.name) / "route.json"))
        self.watcher = MisakaRouteWatcher(
            {"focus_regions": ["HK", "TW", "JP"], "targets": [target()]},
            self.store,
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_discovers_highest_labeled_line_probe_and_excludes_unlabeled(self):
        probes = {
            "slug": "misaka",
            "probes": [
                {"id": 90, "country": "HK", "location": "Hong Kong", "description": "Premium", "ipv4": True, "test_ipv4": "hk-premium.test", "slug": "hk"},
                {"id": 234, "country": "HK", "location": "Hong Kong", "description": "Premium Plus", "ipv4": True, "test_ipv4": "hk-plus.test", "slug": "hk-plus"},
                {"id": 232, "country": "TW", "location": "Taipei", "description": "Premium Plus", "ipv4": True, "test_ipv4": "tw-plus.test", "slug": "tw-plus"},
                {"id": 233, "country": "TW", "location": "Taipei", "description": "", "ipv4": True, "test_ipv4": "tw-unlabeled.test", "slug": "tw"},
                {"id": 116, "country": "JP", "location": "Tokyo", "description": "Premium", "ipv4": True, "test_ipv4": "jp-premium.test", "slug": "jp"},
                {"id": 158, "country": "JP", "location": "Tokyo", "description": "Premium Plus", "ipv4": True, "test_ipv4": "jp-plus.test", "slug": "jp-plus"},
            ],
        }
        addresses = {
            "hk-plus.test": "45.11.104.140",
            "tw-plus.test": "45.150.242.130",
            "jp-plus.test": "103.170.232.190",
        }
        regions = []
        for country, region_id, ipv4, ipv6 in (
            ("HK", "HKG12", "45.11.104.140", "2407:b9c0:f001:7::2"),
            ("TW", "TPE01", "45.150.242.130", "2407:b9c0:b001::2"),
            ("JP", "NRT04", "103.170.232.190", "2407:b9c0:1:40::2"),
        ):
            regions.append(
                {
                    "id": region_id,
                    "country_code": country,
                    "name": country,
                    "speedtests": [
                        {"label": "Premium Plus (IPv4)", "url": "https://%s/" % ipv4},
                        {"label": "Premium Plus (IPv6)", "url": "https://[%s]/" % ipv6},
                    ],
                }
            )
        self.watcher._get_json = lambda url: probes if "probe/lg" in url else regions
        with patch("watcher.route_watch.socket.gethostbyname", side_effect=lambda name: addresses[name]):
            nodes = self.watcher.discover_nodes()
        self.assertEqual([item["id"] for item in nodes], ["234", "232", "158"])
        self.assertEqual([item["level"] for item in nodes], ["Premium Plus"] * 3)
        self.assertTrue(all(item["node_type"] == "line" for item in nodes))
        self.assertEqual(nodes[1]["test_ipv6"], "2407:b9c0:b001::2")
        self.assertNotIn("233", [item["id"] for item in nodes])

    def discover_with_speedtests(self, official):
        probes = {
            "slug": "misaka",
            "probes": [
                {"id": 234, "country": "HK", "location": "Hong Kong", "description": "Premium Plus", "ipv4": True, "test_ipv4": "hk-plus.test"},
                {"id": 232, "country": "TW", "location": "Taipei", "description": "Premium Plus", "ipv4": True, "test_ipv4": "tw-plus.test"},
                {"id": 158, "country": "JP", "location": "Tokyo", "description": "Premium Plus", "ipv4": True, "test_ipv4": "jp-plus.test"},
            ],
        }
        addresses = {
            "hk-plus.test": "45.11.104.140",
            "tw-plus.test": "45.150.242.130",
            "jp-plus.test": "103.170.232.190",
        }
        regions = [
            {
                "id": country,
                "country_code": country,
                "speedtests": [{"label": "Premium Plus (IPv4)", "url": "https://%s/" % ipv4}],
            }
            for country, ipv4 in official.items()
        ]
        self.watcher._get_json = lambda url: probes if "probe/lg" in url else regions
        with patch("watcher.route_watch.socket.gethostbyname", side_effect=lambda name: addresses[name]):
            return self.watcher.discover_nodes()

    def test_probe_in_the_speedtest_subnet_is_measured_and_marked(self):
        # 2026-12-05: Misaka moved TW Premium Plus to .97, ping.sx still .130.
        nodes = self.discover_with_speedtests(
            {"HK": "45.11.104.140", "TW": "45.150.242.97", "JP": "103.170.232.190"}
        )
        self.assertEqual([item["id"] for item in nodes], ["234", "232", "158"])
        self.assertEqual(self.watcher.skipped_regions, {})
        self.assertEqual(
            self.watcher.subnet_regions,
            {"TW": {"probe_id": "232", "probe_ipv4": "45.150.242.130", "official": ["45.150.242.97"]}},
        )
        self.assertEqual(nodes[1]["official_ipv4"], ["45.150.242.97"])
        self.assertNotIn("official_ipv4", nodes[0])

    def test_region_whose_probe_ip_is_outside_the_speedtest_subnet_is_skipped(self):
        nodes = self.discover_with_speedtests(
            {"HK": "45.11.104.140", "TW": "45.150.243.97", "JP": "103.170.232.190"}
        )
        self.assertEqual([item["id"] for item in nodes], ["234", "158"])
        self.assertEqual(list(self.watcher.skipped_regions), ["TW"])
        self.assertIn("45.150.242.130", self.watcher.skipped_regions["TW"])
        self.assertIn("45.150.243.97", self.watcher.skipped_regions["TW"])
        self.assertEqual(self.watcher.subnet_regions, {})

    def test_no_region_passing_fails_the_cycle(self):
        with self.assertRaises(RouteWatchError):
            self.discover_with_speedtests(
                {"HK": "192.0.2.1", "TW": "192.0.2.2", "JP": "192.0.2.3"}
            )

    def test_parser_keeps_timeouts_but_normalization_ignores_them(self):
        hops = {}
        task = "abc"
        self.watcher._parse_mtr_frame("M/abc/0/X/1", task, hops)
        self.watcher._parse_mtr_frame("M/abc/1/H/10.0.0.1", task, hops)
        self.watcher._parse_mtr_frame("M/abc/2/H/203.0.113.1", task, hops)
        self.watcher._parse_mtr_frame("M/abc/2/P/2500/2", task, hops)
        self.assertEqual(hops[0]["samples"], [None])
        self.assertEqual(hops[2]["samples"], [2.5])
        self.assertEqual(
            normalized_asn_path(
                [
                    {"asn": "AS917"},
                    {},
                    {"asn": "AS917"},
                    {"asn": "AS4134"},
                ]
            ),
            ["AS917", "AS4134"],
        )

    def test_measurement_uses_selected_source_and_ipv4_only(self):
        fake = FakeWebSocket()
        with patch("watcher.route_watch.websocket.create_connection", return_value=fake):
            result = self.watcher.measure(node(), target())
        payload = fake.sent[0]
        self.assertEqual(payload["type"], "lg")
        self.assertEqual(payload["tool"], "mtr")
        self.assertEqual(payload["options"]["probe"], "234")
        self.assertEqual(payload["options"]["version"], "ipv4")
        self.assertNotIn("test_ipv6", payload["options"])
        self.assertTrue(result["destination_reached"])

    def test_asn_enrichment_failure_rejects_route(self):
        self.watcher.asn_resolver = FakeASNResolver({})
        raw = {
            "report_id": "1",
            "source_probe_id": "234",
            "raw_hops": [
                {"hop": 0, "ip": "8.8.8.8", "samples": [1.0]},
                {"hop": 1, "ip": "202.96.128.86", "samples": [30.0]},
            ],
        }
        configured = dict(target(), expected_asn="AS4134", expected_prefix="202.96.128.0/18")
        with self.assertRaises(RouteWatchError):
            self.watcher.enrich_and_normalize(raw, node(), configured, {}, {})


class RouteLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "route.json"
        self.store = RouteStateStore(str(self.path))
        self.messages = []
        self.config = {
            "targets": [target()],
            "confirmation_count": 2,
            "minimum_asn_enrichment_ratio": 0.5,
        }
        self.watcher = MisakaRouteWatcher(
            self.config, self.store, notify=self.messages.append
        )
        self.watcher.discover_nodes = lambda: [node()]
        self.watcher.measure = lambda _node, _target: {"raw": True}

    def tearDown(self):
        self.directory.cleanup()

    def set_snapshots(self, values):
        iterator = iter(values)
        self.watcher.enrich_and_normalize = lambda *_args: next(iterator)

    def test_baseline_candidate_confirmation_recovery_and_restart(self):
        old = snapshot(["AS917", "AS58453", "AS4134"], 35)
        new = snapshot(["AS917", "AS4809", "AS4134"], 24)
        self.set_snapshots([old, new, new])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(self.messages, [])
        self.assertTrue(self.watcher.run_cycle())
        route = self.store.data["routes"]["234:telecom"]
        self.assertEqual(route["candidate"]["count"], 1)
        self.assertEqual(self.messages, [])

        restarted_store = RouteStateStore(str(self.path))
        restarted = MisakaRouteWatcher(
            self.config, restarted_store, notify=self.messages.append
        )
        restarted.discover_nodes = lambda: [node()]
        restarted.measure = lambda *_args: {"raw": True}
        restarted.enrich_and_normalize = lambda *_args: new
        self.assertTrue(restarted.run_cycle())
        self.assertEqual(
            restarted_store.data["routes"]["234:telecom"]["baseline"]["fingerprint"],
            new["fingerprint"],
        )
        self.assertEqual(len(self.messages), 1)
        self.assertIn("精品线路：无 → CN2", self.messages[0])

        restarted.enrich_and_normalize = lambda *_args: old
        self.assertTrue(restarted.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertTrue(restarted.run_cycle())
        self.assertEqual(len(self.messages), 2)

    def test_confirmed_change_without_premium_network_moves_baseline_silently(self):
        old = snapshot(["AS917", "AS58453", "AS9808", "AS4837", "AS17816", "AS17623"])
        new = snapshot(["AS917", "AS58453", "AS9808", "AS17623"])
        self.set_snapshots([old, new, new])
        for _ in range(3):
            self.assertTrue(self.watcher.run_cycle())
        route = self.store.data["routes"]["234:telecom"]
        self.assertEqual(route["baseline"]["fingerprint"], new["fingerprint"])
        self.assertIsNotNone(route["last_change_at"])
        self.assertEqual(self.messages, [])

    def test_only_changes_involving_a_premium_network_are_notified(self):
        cases = [
            # Ordinary transit flap via CMI, as seen on HK -> Guangdong Unicom.
            (["AS917", "AS58453", "AS4837", "AS17623"], ["AS917", "AS58453", "AS17623"], None),
            # Still CN2 before and after; only the transit around it moved.
            (["AS23961", "AS4809", "AS4134"], ["AS23961", "AS969", "AS4809", "AS4134"], "CN2 → CN2"),
            (["AS917", "AS58453", "AS4134"], ["AS917", "AS4809", "AS4134"], "无 → CN2"),
            (["AS917", "AS4809", "AS4134"], ["AS917", "AS3356", "AS4134"], "CN2 → 无"),
            (["AS917", "AS4809", "AS4134"], ["AS917", "AS23764", "AS4134"], "CN2 → CTG"),
            (["AS917", "AS4837", "AS17623"], ["AS917", "AS9929", "AS17623"], "无 → 9929"),
            (["AS917", "AS4837", "AS17623"], ["AS917", "AS10099", "AS4837", "AS17623"], "无 → 10099"),
            (
                ["AS917", "AS10099", "AS4837", "AS17623"],
                ["AS917", "AS10099", "AS9929", "AS17623"],
                "10099 → 9929、10099",
            ),
            (["AS917", "AS58453", "AS56040"], ["AS917", "AS58807", "AS9808", "AS56040"], "无 → CMIN2"),
        ]
        for old, new, premium in cases:
            with self.subTest(old=old, new=new):
                change = RouteChange("234:telecom", node(), target(), snapshot(old), snapshot(new))
                messages = self.watcher._change_messages([change], [target()])
                if premium is None:
                    self.assertEqual(messages, [])
                else:
                    self.assertEqual(len(messages), 1)
                    self.assertIn("精品线路：%s" % premium, messages[0])

    def test_same_asn_path_ignores_rtt_and_interface_changes(self):
        first = snapshot(["AS917", "AS58453", "AS4134"], 30)
        second = snapshot(["AS917", "AS58453", "AS4134"], 41)
        first["raw_hops"] = [{"ip": "1.1.1.1"}]
        second["raw_hops"] = [{"ip": "1.0.0.1"}, {"ip": None}]
        self.set_snapshots([first, second])
        self.assertTrue(self.watcher.run_cycle())
        self.assertTrue(self.watcher.run_cycle())
        route = self.store.data["routes"]["234:telecom"]
        self.assertIsNone(route.get("candidate"))
        self.assertEqual(self.messages, [])

    def test_outage_alert_after_three_failures_once_then_recovery(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base, base])
        self.assertTrue(self.watcher.run_cycle())
        working = self.watcher.measure
        self.watcher.measure = lambda *_args: (_ for _ in ()).throw(
            RouteWatchError("ASN DNS lookup failed")
        )
        for _ in range(2):
            self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(self.messages, [])
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Misaka 线路监控异常", self.messages[0])
        self.assertIn("连续失败：3 轮", self.messages[0])
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.watcher.measure = working
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("线路监控已恢复", self.messages[1])
        self.assertIsNone(self.store.data["outage_alerted_at"])

    def test_skipped_region_is_told_once_and_again_when_back(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base] * 6)
        tw = node("TW", "232")
        self.watcher.discover_nodes = lambda: [node(), tw]
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(self.messages, [])

        def skip_tw():
            self.watcher.skipped_regions = {"TW": "probe 232 (45.150.242.130) does not match"}
            return [node()]

        self.watcher.discover_nodes = skip_tw
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾暂停检测", self.messages[0])
        self.assertTrue(self.store.data["nodes"]["232"]["skipped"])
        self.assertIn("232:telecom", self.store.data["routes"])
        since = self.store.data["skipped_regions"]["TW"]["since"]
        status = "\n".join(format_route_status(self.store.data))
        self.assertIn("暂停检测：台湾", status)
        self.assertIn("暂停检测，下面是暂停前的结果", status)

        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.store.data["skipped_regions"]["TW"]["since"], since)

        self.watcher.discover_nodes = lambda: [node(), tw]
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("台湾恢复检测", self.messages[1])
        self.assertEqual(self.store.data["skipped_regions"], {})
        self.assertNotIn("skipped", self.store.data["nodes"]["232"])

    def test_subnet_fallback_is_told_once_and_the_switch_to_the_new_ip(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base] * 8)
        old_tw = dict(node("TW", "232"), test_ipv4="45.150.242.130", official_ipv4=["45.150.242.97"])
        note = {"probe_id": "232", "probe_ipv4": "45.150.242.130", "official": ["45.150.242.97"]}

        def subnet():
            self.watcher.subnet_regions = {"TW": dict(note)}
            return [node(), old_tw]

        self.watcher.discover_nodes = subnet
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾先用旧测试点测", self.messages[0])
        self.assertIn("45.150.242.130", self.messages[0])
        self.assertIn("45.150.242.97", self.messages[0])
        self.assertIn("232:telecom", self.store.data["routes"])
        status = "\n".join(format_route_status(self.store.data))
        self.assertIn("不一致，同一网段", status)

        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)

        new_tw = dict(node("TW", "240"), test_ipv4="45.150.242.97")
        self.watcher.discover_nodes = lambda: [node(), new_tw]
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("ping.sx 测试点已换到官网 IP", self.messages[1])
        self.assertIn("测试点 240（45.150.242.97）", self.messages[1])
        self.assertEqual(self.store.data["subnet_regions"], {})

    def test_subnet_fallback_probe_that_cannot_measure_skips_only_its_region(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base] * 4)
        old_tw = dict(node("TW", "232"), test_ipv4="45.150.242.130", official_ipv4=["45.150.242.97"])

        def subnet():
            self.watcher.subnet_regions = {
                "TW": {"probe_id": "232", "probe_ipv4": "45.150.242.130", "official": ["45.150.242.97"]}
            }
            return [node(), old_tw]

        def measure(item, _target):
            if item["id"] == "232":
                raise RouteWatchError("Misaka LG probe 232 failed the MTR task")
            return {"raw": True}

        self.watcher.discover_nodes = subnet
        self.watcher.measure = measure
        self.assertTrue(self.watcher.run_cycle())
        self.assertIn("234:telecom", self.store.data["routes"])
        self.assertNotIn("232:telecom", self.store.data["routes"])
        self.assertEqual(self.store.data["subnet_regions"], {})
        self.assertIn("cannot measure", self.store.data["skipped_regions"]["TW"]["reason"])
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾暂停检测", self.messages[0])

        self.watcher.discover_nodes = lambda: [old_tw]
        self.watcher.subnet_regions = {}
        self.assertFalse(self.watcher.run_cycle())

    def test_matching_probe_that_cannot_measure_skips_only_its_region(self):
        # 12-23..27: Misaka listed .130 again, so 232 matched exactly; its
        # failed MTR must not stop the other regions.
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base] * 4)
        tw = dict(node("TW", "232"), test_ipv4="45.150.242.130")

        def measure(item, _target):
            if item["id"] == "232":
                raise RouteWatchError("Misaka LG probe 232 failed the MTR task")
            return {"raw": True}

        self.watcher.discover_nodes = lambda: [node(), tw]
        self.watcher.measure = measure
        self.assertTrue(self.watcher.run_cycle())
        self.assertIn("234:telecom", self.store.data["routes"])
        self.assertNotIn("232:telecom", self.store.data["routes"])
        self.assertIn("cannot measure", self.store.data["skipped_regions"]["TW"]["reason"])
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾暂停检测", self.messages[0])

    def test_skipped_region_back_on_the_subnet_fallback_sends_one_message(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base] * 4)

        def skip_tw():
            self.watcher.skipped_regions = {"TW": "no match"}
            return [node()]

        self.watcher.discover_nodes = skip_tw
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)

        def subnet():
            self.watcher.subnet_regions = {
                "TW": {"probe_id": "232", "probe_ipv4": "45.150.242.130", "official": ["45.150.242.97"]}
            }
            return [node(), node("TW", "232")]

        self.watcher.discover_nodes = subnet
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("台湾先用旧测试点测", self.messages[1])

    def test_failure_preserves_confirmed_baseline(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base])
        self.assertTrue(self.watcher.run_cycle())
        before = self.store.data["routes"]["234:telecom"]["baseline"]
        self.watcher.measure = lambda *_args: (_ for _ in ()).throw(
            RouteWatchError("destination unreachable")
        )
        self.assertFalse(self.watcher.run_cycle())
        after = self.store.data["routes"]["234:telecom"]["baseline"]
        self.assertEqual(after, before)
        self.assertIn("destination unreachable", self.store.data["last_error"])

    def test_route_failure_cannot_modify_stock_state_file(self):
        stock_path = Path(self.directory.name) / "stock.json"
        stock = StateStore(str(stock_path))
        stock.record_success(
            "misaka", [Product("misaka", "HKG12:1", "Small", available=False)]
        )
        stock.save()
        before = hashlib.sha256(stock_path.read_bytes()).hexdigest()
        self.watcher.measure = lambda *_args: (_ for _ in ()).throw(
            RouteWatchError("rate limited")
        )
        self.assertFalse(self.watcher.run_cycle())
        after = hashlib.sha256(stock_path.read_bytes()).hexdigest()
        self.assertEqual(before, after)

    def test_failed_enrichment_keeps_raw_attempt_without_replacing_baseline(self):
        base = snapshot(["AS917", "AS4134"])
        self.set_snapshots([base])
        self.assertTrue(self.watcher.run_cycle())
        before = self.store.data["routes"]["234:telecom"]["baseline"]
        raw = {
            "report_id": "failed-enrichment",
            "source_probe_id": "234",
            "destination": "202.96.128.86",
            "raw_hops": [{"hop": 1, "ip": "202.96.128.86", "samples": [30.0]}],
        }
        self.watcher.measure = lambda *_args: raw
        self.watcher.enrich_and_normalize = lambda *_args: (_ for _ in ()).throw(
            RouteWatchError("ASN enrichment incomplete")
        )
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(
            self.store.data["routes"]["234:telecom"]["baseline"], before
        )
        self.assertEqual(
            self.store.data["last_failed_raw_attempts"]["234:telecom"], raw
        )

    def test_overlapping_cycle_is_skipped_without_touching_state(self):
        before = self.store.snapshot()
        self.assertTrue(self.watcher._cycle_lock.acquire(blocking=False))
        try:
            self.assertFalse(self.watcher.run_cycle())
        finally:
            self.watcher._cycle_lock.release()
        self.assertEqual(self.store.snapshot(), before)

    def test_feature_detection_covers_premium_networks_and_cmi(self):
        features = route_features(
            ["AS917", "AS4809", "AS23764", "AS9929", "AS10099", "AS58807", "AS58453"]
        )
        for label in ("CN2", "CTG", "9929", "10099", "CMIN2", "CMI"):
            self.assertIn(label, features)


class RouteTelegramTests(unittest.TestCase):
    def test_multiple_targets_are_rendered_as_consistent_change(self):
        old = snapshot(["AS917", "AS58453", "AS4134"], 35)
        new = snapshot(["AS917", "AS4809", "AS4134"], 24)
        changes = [
            RouteChange("234:a", node(), target("a"), old, new),
            RouteChange("234:b", node(), target("b"), old, new),
        ]
        rendered = format_route_changes(changes, 2)
        self.assertIn("2/2 个中国电信目标确认变化", rendered)
        self.assertIn("方向：回程（Misaka → 中国大陆）", rendered)

    def test_current_route_query_reads_state_without_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            route_path = Path(directory) / "route.json"
            stock_path = Path(directory) / "state.json"
            store = RouteStateStore(str(route_path))
            store.data.update(
                {
                    "initialized": True,
                    "last_success_at": "2026-09-29T00:00:00Z",
                    "nodes": {"234": node()},
                    "targets": {"telecom": target()},
                    "routes": {
                        "234:telecom": {
                            "node_id": "234",
                            "target_id": "telecom",
                            "baseline": snapshot(["AS917", "AS4134"]),
                            "current": snapshot(["AS917", "AS4134"]),
                            "candidate": None,
                        }
                    },
                }
            )
            store.save()
            before = hashlib.sha256(route_path.read_bytes()).hexdigest()
            app = WatcherApp(
                {
                    "state_path": str(stock_path),
                    "poll_interval_seconds": 60,
                    "providers": [{"name": "misaka", "type": "misaka"}],
                    "route_watch": {
                        "enabled": True,
                        "state_path": str(route_path),
                        "targets": [target()],
                    },
                },
                notifications=False,
            )
            app.telegram = FakeTelegram()
            app.process_update(callback(ROUTE_STATUS_CALLBACK))
            after = hashlib.sha256(route_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            rendered = "\n".join(text for text, _markup in app.telegram.sent)
            self.assertIn("Misaka 当前线路", rendered)
            self.assertIn("AS917 → AS4134", rendered)
            self.assertIn("返回状态", json.dumps(app.telegram.sent[-1][1], ensure_ascii=False))

    def test_route_status_chunks_without_interactive_pagination(self):
        state = {
            "initialized": True,
            "last_success_at": "2026-09-29T00:00:00Z",
            "nodes": {"234": node()},
            "targets": {"telecom": target()},
            "routes": {
                "234:telecom": {
                    "node_id": "234",
                    "target_id": "telecom",
                    "current": snapshot(["AS%d" % value for value in range(100, 150)]),
                }
            },
        }
        messages = format_route_status(state, max_length=500)
        self.assertGreaterEqual(len(messages), 2)
        self.assertTrue(all(len(message) <= 500 for message in messages))


class FakeResponse:
    def __init__(self, status, value):
        self.status_code = status
        self._value = value
        self.text = json.dumps(value)

    def json(self):
        return self._value


class FakeGlobalping:
    """Globalping API stand-in: one MTR result per POST, by source ASN."""

    def __init__(self, hops_by_asn, missing=()):
        self.hops_by_asn = hops_by_asn
        self.missing = set(missing)
        # Reused measurement IDs whose probe went offline: Globalping still
        # answers 202, the result says "offline".
        self.offline = set()
        self.posts = []
        self.results = {}

    def post(self, url, json=None, timeout=None):
        self.posts.append(json)
        locations = json["locations"]
        if isinstance(locations, str):
            asn = self.results.get(locations, {}).get("asn")
            if locations in self.missing or asn is None:
                return FakeResponse(422, {"error": "no probes"})
        else:
            asn = locations[0]["asn"]
            if asn not in self.hops_by_asn:
                return FakeResponse(422, {"error": "no probes"})
        measurement = "m%d" % len(self.posts)
        self.results[measurement] = {
            "asn": asn,
            "target": json["target"],
            "offline": isinstance(locations, str) and locations in self.offline,
        }
        return FakeResponse(202, {"id": measurement})

    def get(self, url, timeout=None):
        measurement = url.rsplit("/", 1)[1]
        item = self.results[measurement]
        if item["offline"]:
            return FakeResponse(200, {
                "status": "finished",
                "results": [{
                    "probe": {"asn": item["asn"], "city": "Hangzhou", "network": "Chinanet"},
                    "result": {"status": "offline", "hops": []},
                }],
            })
        hops = [
            {"resolvedAddress": ip, "resolvedHostname": None, "asn": asns, "timings": [{"rtt": 30.0}]}
            for ip, asns in self.hops_by_asn[item["asn"]]
        ]
        return FakeResponse(200, {
            "status": "finished",
            "results": [{
                "probe": {"asn": item["asn"], "city": "Dongguan", "network": "Chinanet"},
                "result": {"status": "finished", "hops": hops},
            }],
        })


class RouteGlobalpingTests(unittest.TestCase):
    TW_IP = "45.150.242.97"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = RouteStateStore(str(Path(self.directory.name) / "route.json"))
        self.messages = []
        self.config = {
            "targets": [target("telecom_guangdong")],
            "confirmation_count": 2,
            "minimum_asn_enrichment_ratio": 0.6,
            "alert_repeat_hours": 12,
            "globalping": {
                "regions": ["TW"],
                "sources": {"telecom_guangdong": [{"country": "CN", "asn": 4134, "city": "Dongguan"}]},
            },
        }
        self.resolver = FakeASNResolver({
            "116.231.104.1": {"asn": "AS4812", "asn_number": "4812", "asn_org": "", "prefix": "116.231.0.0/16"},
            "63.218.211.65": {"asn": "AS3491", "asn_number": "3491", "asn_org": "", "prefix": ""},
            self.TW_IP: {"asn": "AS23961", "asn_number": "23961", "asn_org": "", "prefix": ""},
        })
        self.watcher = MisakaRouteWatcher(
            self.config, self.store, notify=self.messages.append, asn_resolver=self.resolver
        )
        # The real resolver raises for an unannounced hop; the fake returns None.
        self.gp = FakeGlobalping({4134: [
            ("192.168.1.1", []),
            ("116.231.104.1", [4812]),
            ("59.43.80.146", []),
            ("59.43.248.238", []),
            ("63.218.211.65", [3491]),
            ("45.11.107.234", [969]),
            (self.TW_IP, [23961]),
        ]})
        self.watcher.session = self.gp
        hk = node()
        tw = dict(node("TW", "232"), test_ipv4="45.150.242.130")

        def discover():
            self.watcher.region_map = {"TW": {"name": "Taipei", "speedtests": [
                {"label": "Premium Plus (IPv4)", "url": "https://45.150.242.130/"},
                {"label": "Premium Plus (IPv4)", "url": "https://%s/" % self.TW_IP},
            ]}}
            self.watcher.directory = {"probes": [
                {"id": 232, "country": "TW", "location": "Taipei", "test_ipv4": "tw-a.example"},
            ]}
            return [hk, tw]

        def measure(item, _target):
            if item["id"] == "232" and self.tw_broken:
                raise RouteWatchError("Misaka LG probe 232 failed the MTR task")
            return {"raw_hops": [], "report_id": "r", "source_probe_id": item["id"]}

        self.tw_broken = True
        self.watcher.discover_nodes = discover
        self.watcher.measure = measure
        real_enrich = self.watcher.enrich_and_normalize
        hk_snapshot = snapshot(["AS917", "AS4134"])

        def enrich(raw, item, tgt, cache, org_cache):
            if item.get("source") == "globalping":
                return real_enrich(raw, item, tgt, cache, org_cache)
            return dict(hk_snapshot, source_probe_id=item["id"])

        self.watcher.enrich_and_normalize = enrich
        patches = [
            patch("watcher.route_watch.time.sleep", lambda _s: None),
            patch("watcher.route_watch.socket.gethostbyname", lambda _h: "45.150.242.130"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def tearDown(self):
        self.directory.cleanup()

    def test_tw_falls_back_to_globalping_and_back(self):
        self.store.data["skipped_regions"] = {"TW": {"reason": "old", "since": "2026-12-07T09:31:00Z"}}
        self.assertTrue(self.watcher.run_cycle())
        route = self.store.data["routes"]["gp-TW:telecom_guangdong"]["current"]
        self.assertEqual(route["normalized_asn_path"], ["AS4812", "AS4809", "AS3491", "AS969", "AS23961"])
        self.assertEqual(self.gp.posts[0]["target"], self.TW_IP)  # not the broken probe's .130
        self.assertIn("TW", self.store.data["fallback_regions"])
        self.assertNotIn("TW", self.store.data["skipped_regions"])
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾改从大陆反向测", self.messages[0])
        self.assertIn(self.TW_IP, self.messages[0])

        # Next cycle reuses the probe (measurement ID), no new TG.
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(self.gp.posts[-1]["locations"], "m1")
        self.assertEqual(len(self.messages), 1)

        self.tw_broken = False
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("ping.sx 测试点恢复了", self.messages[1])
        self.assertEqual(self.store.data["fallback_regions"], {})

    def test_globalping_failure_keeps_region_skipped_and_reminds(self):
        self.gp.hops_by_asn = {}
        self.assertTrue(self.watcher.run_cycle())
        self.assertIn("Globalping", self.store.data["skipped_regions"]["TW"]["reason"])
        self.assertEqual(len(self.messages), 1)
        self.assertIn("台湾暂停检测", self.messages[0])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.store.data["skipped_regions"]["TW"]["since"] = "2026-01-01T00:00:00Z"
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("仍在暂停检测（提醒）", self.messages[1])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)

    def test_other_source_probe_with_same_premium_lines_is_quiet(self):
        self.assertTrue(self.watcher.run_cycle())
        key = "gp-TW:telecom_guangdong"
        self.gp.missing.add("m1")  # the old probe went offline
        self.store.data["routes"][key]["baseline"]["source_probe_id"] = "globalping:4134:Other:x"
        # Another transit after CN2: the premium line is the same, no TG.
        hops = self.gp.hops_by_asn[4134]
        self.gp.hops_by_asn[4134] = [
            ("129.250.1.1", [2914]) if ip == "63.218.211.65" else (ip, asns) for ip, asns in hops
        ]
        self.resolver.mapping["129.250.1.1"] = {"asn": "AS2914", "asn_number": "2914", "asn_org": "", "prefix": ""}
        for _ in range(3):
            self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)  # only the fallback notice
        baseline = self.store.data["routes"][key]["baseline"]
        self.assertIn("AS2914", baseline["normalized_asn_path"])  # latest path kept
        self.assertIn("AS4809", baseline["normalized_asn_path"])

    def test_premium_line_lost_is_told_even_from_another_probe(self):
        self.assertTrue(self.watcher.run_cycle())
        key = "gp-TW:telecom_guangdong"
        self.gp.missing.add("m1")
        self.store.data["routes"][key]["baseline"]["source_probe_id"] = "globalping:4134:Other:x"
        self.gp.hops_by_asn[4134] = [h for h in self.gp.hops_by_asn[4134] if not h[0].startswith("59.43")]
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)  # once: not confirmed yet
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("精品线路：CN2 GIA → 无", self.messages[1])
        self.assertIn("去程", self.messages[1])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)

    def _telecom_hops(self, backbone):
        # Dongguan 01-01 18:25: province -> [163 backbone] -> 59.43 -> PCCW.
        self.resolver.mapping["202.97.43.82"] = {"asn": "AS4134", "asn_number": "4134", "asn_org": "", "prefix": ""}
        hops = [h for h in self.gp.hops_by_asn[4134] if h[0] not in ("202.97.43.82", None)]
        at = next(i for i, h in enumerate(hops) if h[0].startswith("59.43"))
        if backbone == "163":
            hops.insert(at, ("202.97.43.82", [4134]))
        elif backbone == "silent":
            hops.insert(at, (None, []))
        self.gp.hops_by_asn[4134] = hops

    def test_cn2_gt_to_gia_is_told_and_a_silent_hop_is_not(self):
        key = "gp-TW:telecom_guangdong"
        self._telecom_hops("163")
        self.assertTrue(self.watcher.run_cycle())
        from watcher.route_watch import premium_networks

        self.assertEqual(premium_networks(self.store.data["routes"][key]["baseline"]), ["CN2 GT"])
        # 12-31 Dongguan: the 202.97 hop did not answer -> undecided, no change.
        self._telecom_hops("silent")
        for _ in range(3):
            self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)  # only the fallback notice
        self.assertEqual(premium_networks(self.store.data["routes"][key]["baseline"]), ["CN2 GT"])
        # Straight from the province into 59.43: full GIA, told after 2 runs.
        self._telecom_hops("none")
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("精品线路：CN2 GT → CN2 GIA", self.messages[1])
        self.assertIn("CN2 半程（GT）→ 全程（GIA）", self.messages[1])
        # An undecided run after GIA changes nothing either.
        self._telecom_hops("silent")
        for _ in range(2):
            self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self._telecom_hops("163")
        for _ in range(2):
            self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 3)
        self.assertIn("CN2 全程（GIA）→ 半程（GT）", self.messages[2])

    def test_one_carrier_without_probe_waits_quietly(self):
        self.config["targets"].append(target("unicom_guangdong", "China Unicom"))
        self.config["globalping"]["sources"]["unicom_guangdong"] = [{"country": "CN", "asn": 4837}]
        self.assertTrue(self.watcher.run_cycle())
        self.assertIn("gp-TW:telecom_guangdong", self.store.data["routes"])
        self.assertNotIn("gp-TW:unicom_guangdong", self.store.data["routes"])
        self.assertIn("TW", self.store.data["fallback_regions"])
        self.assertEqual(len(self.messages), 1)  # only the fallback notice

    def test_globalping_gap_is_quiet_until_24_hours(self):
        self.assertTrue(self.watcher.run_cycle())
        since = self.store.data["fallback_regions"]["TW"]["since"]
        hops = self.gp.hops_by_asn
        self.gp.hops_by_asn = {}
        self.gp.missing.add("m1")
        for _ in range(3):
            self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)  # only the fallback notice
        self.assertEqual(self.store.data["skipped_regions"], {})
        self.assertEqual(self.store.data["fallback_regions"]["TW"]["since"], since)
        self.assertIn("gp-TW", self.store.data["nodes"])
        self.store.data["globalping_outage"]["TW"]["since"] = "2026-01-01T00:00:00Z"
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("台湾去程一直测不了", self.messages[1])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.store.data["globalping_outage"]["TW"]["alerted_at"] = "2026-01-01T00:00:00Z"
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 3)
        self.assertIn("仍然测不了（提醒）", self.messages[2])
        self.gp.hops_by_asn = hops
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 4)
        self.assertIn("台湾去程恢复检测", self.messages[3])
        self.assertEqual(self.store.data["globalping_outage"], {})

    def test_probe_that_stops_short_tries_the_next_choice(self):
        self.assertTrue(self.watcher.run_cycle())
        original = self.gp.get
        calls = []

        def short_once(url, timeout=None):
            response = original(url, timeout)
            calls.append(url)
            if len(calls) == 1:  # the reused probe of the 2nd cycle
                hops = response._value["results"][0]["result"]["hops"]
                response._value["results"][0]["result"]["hops"] = hops[:-1]
            return response

        self.gp.get = short_once
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(self.gp.posts[-1]["locations"][0]["asn"], 4134)
        self.assertEqual(len(self.messages), 1)

    def test_offline_reused_probe_takes_the_configured_sources(self):
        # 12-28..29: the reused measurement IDs were accepted but came back
        # "offline", and TW stayed skipped instead of taking a fresh probe.
        self.assertTrue(self.watcher.run_cycle())
        self.gp.offline.add("m1")
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(self.gp.posts[-2]["locations"], "m1")
        self.assertEqual(self.gp.posts[-1]["locations"][0]["asn"], 4134)
        self.assertNotIn("TW", self.store.data["skipped_regions"])
        self.assertIn("TW", self.store.data["fallback_regions"])
        self.assertEqual(len(self.messages), 1)  # only the first fallback notice

    def test_tw_latency_under_100_is_told_after_two_runs_and_when_back(self):
        self.config["latency_alert"] = {"regions": ["TW"], "threshold_ms": 100, "confirmation_count": 2}
        self.assertTrue(self.watcher.run_cycle())  # 30 ms once: not yet
        self.assertEqual(len(self.messages), 1)  # the fallback notice
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("台湾延迟低于 100 ms", self.messages[1])
        self.assertIn("CN2", self.messages[1])
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        original = self.gp.get

        def slow(url, timeout=None):
            response = original(url, timeout)
            for hop in response._value["results"][0]["result"]["hops"]:
                hop["timings"] = [{"rtt": 180.0}]
            return response

        self.gp.get = slow
        self.assertTrue(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 3)
        self.assertIn("回到 100 ms 以上", self.messages[2])

    def test_outage_reminder_every_12_hours(self):
        self.watcher.discover_nodes = lambda: (_ for _ in ()).throw(RouteWatchError("ping.sx down"))
        for _ in range(3):
            self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 1)
        self.store.data["outage_alerted_at"] = "2026-01-01T00:00:00Z"
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)
        self.assertIn("仍然异常（提醒）", self.messages[1])
        self.assertFalse(self.watcher.run_cycle())
        self.assertEqual(len(self.messages), 2)


if __name__ == "__main__":
    unittest.main()
