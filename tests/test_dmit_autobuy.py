import tempfile
import unittest
from pathlib import Path
from unittest import mock

from watcher.dmit_autobuy import ExitFault, ProbeGroup, cart_total, complete_ids, round_gap
from watcher.fac_trigger import take_triggers
from watcher.providers.dmit import DmitProvider

CFG = {
    "probe_exits": [
        {"name": "A", "proxy": "socks5://127.0.0.1:1110"},
        {"name": "B", "proxy": "socks5://127.0.0.1:1111"},
        {"name": "C", "proxy": "socks5://127.0.0.1:1112"},
    ],
    "probe_standby": [{"name": "S", "proxy": "socks5://127.0.0.1:1113"}],
    "probe_round_seconds": [80, 95],
    "probe_exit_gap_seconds": [270, 360],
    "probe_exit_retry_seconds": 600,
    "probe_exit_block_seconds": 3600,
    "probe_tunnel_alert_seconds": 600,
}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def group(rng=None):
    clock = Clock()
    told = []
    probes = ProbeGroup(dict(CFG), told.append, clock=clock, rng=rng or (lambda low, high: low))
    probes.tunnel_open = lambda item: True
    return probes, clock, told


def run(probes, clock, seconds, fail=()):
    """Advance second by second; returns (time, exit name) of each probe."""
    seen = []
    end = clock.now + seconds
    while clock.now < end:
        probes.check_tunnels()
        item = probes.pick()
        if item is not None:
            probes.used(item)
            seen.append((clock.now, item.name))
            if item.name in fail:
                probes.failed(item, ExitFault("timeout"))
            else:
                probes.ok(item)
        clock.now += 1
    return seen


class HelpersTest(unittest.TestCase):
    def test_cart_total_prefers_the_cart_sum(self):
        text = "小計\n$36.90 USD\nTotals\n$36.90 USD 年繳\n購物車金額合計:\n$36.90 USD\nCheckout"
        self.assertEqual(cart_total(text), 36.9)
        self.assertEqual(cart_total("Totals $73.80 USD 二年繳 購物車金額合計: $73.80 USD"), 73.8)
        self.assertIsNone(cart_total("您的購物車目前為空"))
        english = "Subtotal $36.90 USD Totals $36.90 USD Annually Apply Promo Code TOTAL DUE TODAY: $36.90 USD Checkout"
        self.assertEqual(cart_total(english), 36.9)

    def test_complete_page_ids(self):
        page = '<p>您的訂單編號是： <strong>1234567890</strong></p><a href="viewinvoice.php?id=98765">付款</a>'
        self.assertEqual(complete_ids(page), ("1234567890", "98765"))
        self.assertEqual(complete_ids("<p>nothing</p>"), (None, None))

    def test_round_gap_inside_its_span(self):
        for _ in range(200):
            self.assertTrue(90 <= round_gap([90, 120]) <= 120)

    def test_real_order_page_price(self):
        page = """<div class="product-title">TYO.AS3.T1.WEE</div><select id="inputBillingcycle">
        <option value="annually" selected>$36.90 USD 年繳</option>
        <option value="biennially">$73.80 USD 二年繳</option></select>"""
        in_stock, name, plans = DmitProvider.parse_order_page(page, "https://www.dmit.io/cart.php?a=confproduct&i=0")
        self.assertTrue(in_stock)
        self.assertEqual(name, "TYO.AS3.T1.WEE")
        self.assertEqual(plans["annually"], "$36.90 USD")


class WaitOrderPageTest(unittest.TestCase):
    class Page:
        def __init__(self, reads):
            self.reads = list(reads)

        def content(self):
            item = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
            if isinstance(item, Exception):
                raise item
            return item

    def wait(self, reads, seconds=2.0):
        from watcher.dmit_autobuy import DmitAutoBuyer

        with mock.patch("watcher.dmit_autobuy.time.sleep"):
            return DmitAutoBuyer.wait_order_page(self.Page(reads), seconds)

    def probe_read(self, reads, seconds=0.05):
        from watcher.dmit_autobuy import DmitAutoBuyer

        with mock.patch("watcher.dmit_autobuy.time.sleep"):
            return DmitAutoBuyer.read_probe_page(self.Page(reads), seconds)

    def test_navigating_keeps_the_last_read(self):
        text = self.wait([RuntimeError("navigating"), "<div>Out of Stock</div>"])
        self.assertIn("Out of Stock", text)

    def test_probe_sees_the_check_page_by_its_html(self):
        # The title can look done while the check is still up (12-18 20:11).
        text, checking = self.probe_read(["<title>www.dmit.io</title><script>window._cf_chl_opt={}</script>"])
        self.assertTrue(checking)
        text, checking = self.probe_read(["", RuntimeError("navigating"), "<h1>Out of Stock</h1>"])
        self.assertFalse(checking)
        self.assertIn("Out of Stock", text)


class LoginStateTest(unittest.TestCase):
    """12-22 23:53: the client area read once, half-built after Cloudflare's
    check, gave a false "login failed"."""

    class Page:
        def __init__(self, bodies, form=False):
            self.bodies, self.form = list(bodies), form

        def inner_text(self, _selector):
            return self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]

        def locator(self, _selector):
            return mock.Mock(count=lambda: 1 if self.form else 0)

    def state(self, page, seconds=5.0):
        from watcher.dmit_autobuy import DmitAutoBuyer

        buyer = DmitAutoBuyer.__new__(DmitAutoBuyer)
        buyer.chrome, buyer.email = mock.Mock(page=page), "me@example.com"
        clock = Clock()
        with mock.patch("watcher.dmit_autobuy.time.monotonic", clock), \
                mock.patch("watcher.dmit_autobuy.time.sleep", lambda s: setattr(clock, "now", clock.now + s)):
            return buyer.login_state(seconds)

    def test_waits_for_the_page_to_show_the_email(self):
        self.assertTrue(self.state(self.Page(["", "", "Client Area me@example.com"])))

    def test_login_form_means_logged_out(self):
        self.assertFalse(self.state(self.Page([""], form=True)))

    def test_neither_in_time(self):
        self.assertIsNone(self.state(self.Page([""])))


class DormantTest(unittest.TestCase):
    """Dormant (user, 2026-12-30): no routine login check at all."""

    def buyer(self, dormant):
        from watcher.dmit_autobuy import DmitAutoBuyer

        buyer = DmitAutoBuyer.__new__(DmitAutoBuyer)
        buyer.cfg = {"dormant": dormant, "login_check_hours": 6}
        buyer.last_login_check = float("-inf")
        return buyer

    def test_dormant_never_due(self):
        self.assertFalse(self.buyer(True).login_due())

    def test_awake_due_after_start(self):
        self.assertTrue(self.buyer(False).login_due())


class ProbeGroupTest(unittest.TestCase):
    def test_three_exits_take_turns_each_ip_within_its_gap(self):
        probes, clock, told = group(rng=__import__("random").uniform)
        seen = run(probes, clock, 6 * 3600)
        names = [name for _, name in seen]
        self.assertEqual(set(names), {"A", "B", "C"})  # the standby never polls
        rounds = [b - a for (a, _), (b, _) in zip(seen, seen[1:])]
        self.assertTrue(all(80 <= gap <= 240 for gap in rounds), (min(rounds), max(rounds)))
        self.assertLess(sorted(rounds)[len(rounds) // 2], 120)  # mostly ~100 s
        for name in "ABC":
            times = [at for at, who in seen if who == name]
            gaps = [b - a for a, b in zip(times, times[1:])]
            self.assertTrue(all(270 <= gap <= 400 for gap in gaps), (name, min(gaps), max(gaps)))
            self.assertLess(sum(gap > 361 for gap in gaps), len(gaps) * 0.05)
        self.assertEqual(told, [])

    def test_failed_exit_is_told_once_and_standby_steps_in(self):
        probes, clock, told = group()
        seen = run(probes, clock, 3 * 3600, fail={"B"})
        self.assertEqual(len([text for text in told if "「B」出问题" in text]), 1)  # retries fail silently
        self.assertIn("S", [name for _, name in seen])
        b_times = [at for at, name in seen if name == "B"]
        self.assertTrue(all(later - earlier >= 600 for earlier, later in zip(b_times, b_times[1:])))

    def test_recovery_is_told(self):
        probes, clock, told = group()
        run(probes, clock, 400, fail={"A"})
        run(probes, clock, 1200)
        self.assertTrue(any("「A」恢复了" in text for text in told))

    def test_block_benches_for_an_hour(self):
        probes, clock, told = group()
        item = probes.pick()
        probes.used(item)
        probes.failed(item, ExitFault("403", blocked=True))
        self.assertEqual(item.down_until, clock.now + 3600)
        self.assertIn("60 分钟后再试", told[-1])

    def test_closed_tunnel_skipped_and_told_after_ten_minutes(self):
        probes, clock, told = group()
        probes.tunnel_open = lambda item: item.name != "A"
        seen = run(probes, clock, 700)
        self.assertNotIn("A", [name for _, name in seen])
        self.assertTrue(any("「A」隧道断了" in text for text in told))
        probes.tunnel_open = lambda item: True
        probes.check_tunnels()
        self.assertTrue(any("「A」隧道恢复了" in text for text in told))

    def test_all_down_told_once(self):
        probes, clock, told = group()
        probes.tunnel_open = lambda item: False
        run(probes, clock, 1300)
        self.assertEqual(len([text for text in told if "全部不通" in text and "🚨" in text]), 1)

    def test_standby_steps_in_with_camoufox(self):
        # User 12-22: a failed exit means Cloudflare got strict, the stand-in goes with the new browser.
        cfg = dict(CFG, probe_standby_browser="camoufox",
                   probe_standby=[{"name": "S", "proxy": "socks5://127.0.0.1:1113"},
                                  {"name": "T", "proxy": "socks5://127.0.0.1:1114", "browser": "chromium"}])
        told = []
        probes = ProbeGroup(cfg, told.append, clock=Clock(), rng=lambda low, high: low)
        self.assertEqual([item.browser for item in probes.exits], ["chromium"] * 3)
        self.assertEqual([item.browser for item in probes.standby], ["camoufox", "chromium"])
        probes.tunnel_open = lambda item: True
        probes.failed(probes.exits[1], ExitFault("timeout"))
        self.assertIn("「S」（新浏览器）", told[-1])
        self.assertNotIn("「T」（新浏览器）", told[-1])


class ProbeBrowserTest(unittest.TestCase):
    def buyer(self):
        from types import SimpleNamespace

        from watcher.dmit_autobuy import DEFAULTS, DmitAutoBuyer

        cfg = dict(DEFAULTS, probe_profile_dir="data/dmit_probe")
        return SimpleNamespace(cfg=cfg, executable="/x/chrome"), DmitAutoBuyer.probe_session

    def test_standby_session_is_camoufox_with_its_own_identity(self):
        from watcher.dmit_autobuy import ProbeExit
        from watcher.fac_autobuy import ChromeSession
        from watcher.fox import FoxSession

        buyer, session = self.buyer()
        aws = ProbeExit({"name": "AWS HK", "proxy": "socks5://127.0.0.1:1110", "fox_timezone": "Asia/Hong_Kong"},
                        "standby")
        aws.browser = "camoufox"
        fox = session(buyer, aws)
        self.assertIsInstance(fox, FoxSession)
        self.assertEqual(str(fox.profile_dir), "data/dmit_probe/aws-hk-fox")
        self.assertEqual(str(fox.identity_file), "data/dmit_probe/aws-hk-fox.fox.json")
        self.assertEqual((fox.proxy, fox.timezone), ("socks5://127.0.0.1:1110", "Asia/Hong_Kong"))
        hk = ProbeExit({"name": "BestVM HK 标准", "proxy": "socks5://127.0.0.1:1111"}, "probe")
        hk.browser = "chromium"
        self.assertIsInstance(session(buyer, hk), ChromeSession)

    def test_verify_button_is_clicked_when_there_is_no_box(self):
        # dmit.io 12-22 12:31: a plain "Verify you are human" button, no Turnstile frame: never clicked.
        from watcher import fox

        button = mock.Mock()
        button.count.return_value = 1
        button.bounding_box.return_value = {"x": 192, "y": 336, "width": 166, "height": 35}
        page = mock.Mock(frames=[mock.Mock(url="https://www.dmit.io/cart.php?a=add&pid=228")])
        page.get_by_role.return_value.first = button
        self.assertFalse(fox.click_turnstile(page))  # other sites: box only, as before
        self.assertTrue(fox.click_turnstile(page, button=True))
        page.mouse.click.assert_called_once_with(275, 353.5)
        name = page.get_by_role.call_args.kwargs["name"]
        self.assertTrue(name.search("Verify you are human") and name.search("確認您是真人"))
        button.count.return_value = 0
        self.assertFalse(fox.click_turnstile(page, button=True))


class TriggerTest(unittest.TestCase):
    def test_monitor_wakes_the_buyer_on_autobuy_pid(self):
        with tempfile.TemporaryDirectory() as folder:
            provider = DmitProvider({
                "name": "dmit", "type": "dmit", "autobuy_trigger_dir": folder,
                "watch_pids": [
                    {"pid": 228, "name": "TYO.T1.WEE", "keywords": ["tyo+wee"], "autobuy": True},
                    {"pid": 197, "name": "HKG.T1.WEE", "keywords": ["hkg+wee"]},
                ],
            })
            page = ('<div class="product-title">%s</div><select id="inputBillingcycle">'
                    '<option value="annually">$36.90 USD 年繳</option></select>')
            conf = "https://www.dmit.io/cart.php?a=confproduct&i=0"
            provider._browser_pages = mock.Mock(return_value=[
                (conf, page % "TYO.AS3.T1.WEE"), (conf, page % "HKG.AS3.T1.WEE")])
            provider.fetch_products()
            triggers = take_triggers(folder)
            self.assertEqual([t["urls"] for t in triggers], [["https://www.dmit.io/cart.php?a=add&pid=228"]])

    def test_tg_post_label_wakes_the_buyer(self):
        from watcher.fac_tg_watch import vendor_channel
        from watcher.providers.tgchannel import keyword_labels

        vendor = vendor_channel({
            "name": "DMIT", "ids": [1],
            "keywords": {"T1.WEE": ["t1.wee"], "TYO T1.WEE": ["tyo+wee", "东京+wee"]},
            "autobuy_trigger_dir": "data/autobuy/dmit_triggers", "autobuy_labels": ["TYO T1.WEE"],
            "autobuy_url": "https://www.dmit.io/cart.php?a=add&pid=228",
        }, {"_path": "/x/config.yaml"})
        self.assertEqual(vendor["autobuy_dir"], str(Path("/x/data/autobuy/dmit_triggers")))
        tyo = keyword_labels("东京 T1.WEE 补货", [], vendor["keywords"])
        lax = keyword_labels("LAX T1.WEE restock", [], vendor["keywords"])
        self.assertTrue(set(tyo) & set(vendor["autobuy_labels"]))
        self.assertFalse(set(lax) & set(vendor["autobuy_labels"]))


class BoilPauseTest(unittest.TestCase):
    def test_probes_pause_while_a_boil_sale_may_be_on(self):
        import json
        import time
        from types import SimpleNamespace

        from watcher import dmit_autobuy
        from watcher.fac_trigger import open_alert

        with tempfile.TemporaryDirectory() as folder:
            signals = dict(dmit_autobuy.BOIL_SIGNALS, alert_file=str(Path(folder) / "boil_alert.json"),
                           status_dir=folder)
            buyer = SimpleNamespace(cfg={"pause_for_boil": True}, boil_paused=False)
            with mock.patch.object(dmit_autobuy, "BOIL_SIGNALS", signals):
                busy = lambda: dmit_autobuy.DmitAutoBuyer.boil_busy(buyer)
                self.assertFalse(busy())
                open_alert(signals["alert_file"], "announce", 15, 3)  # BOIL's alert window
                self.assertTrue(busy())
                self.assertTrue(buyer.boil_paused)
                Path(signals["alert_file"]).unlink()
                self.assertFalse(busy())
                # A link armed in a BOIL buyer (its status file) pauses them too.
                Path(folder, "boil_b.json").write_text(json.dumps({
                    "name": "boil_b", "state": "watching", "armed": ["https://cloud.boil.network/store/festive-offer"],
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00")}), "utf-8")
                self.assertTrue(busy())
                buyer.cfg["pause_for_boil"] = False
                self.assertFalse(busy())


if __name__ == "__main__":
    unittest.main()


class GiaHuntTest(unittest.TestCase):
    """Tokyo CN2 GIA ~$238/yr side order (user, 2026-12-22)."""

    def setUp(self):
        from watcher.dmit_autobuy import DEFAULTS

        self.hunt = dict(DEFAULTS["gia_hunt"], enabled=True)

    @staticmethod
    def card(pid, name, region="Tokyo", available=True):
        from types import SimpleNamespace

        return SimpleNamespace(product_id=str(pid), name=name, region=region, available=available,
                               price=None, billing_cycle=None)

    def test_only_tokyo_cn2_gia_cards_in_stock(self):
        from watcher.dmit_autobuy import gia_candidates

        cards = [
            self.card(138, "TYO.AS3.Pro.TINY"),
            self.card(228, "TYO.AS3.T1.WEE"),          # the T1.WEE target itself
            self.card(133, "TYO.AS3.T1.MINI"),         # Tier 1, not CN2 GIA
            self.card(139, "TYO.AS3.Pro.STARTER", available=False),
            self.card(217, "HKG.Pro.MongKok", region="Hong Kong"),
            self.card(300, "TYO.AS3.Pro.WEE"),
        ]
        found = gia_candidates(cards, self.hunt, 228)
        self.assertEqual([c.product_id for c in found], ["138", "300"])

    def test_price_at_most_248_nearest_238_no_lower_limit(self):
        from watcher.dmit_autobuy import gia_pick, price_range

        self.assertEqual(gia_pick([(138, "a", 299.0), (300, "b", 249.0)], self.hunt), None)
        self.assertEqual(gia_pick([(138, "a", 248.0), (300, "b", 236.0), (301, "c", 228.0)], self.hunt)[0], 300)
        self.assertEqual(gia_pick([(138, "a", 299.0), (301, "c", 119.0)], self.hunt)[0], 301)  # cheaper is fine
        self.assertEqual(price_range(0, 248), "≤ $248")
        self.assertEqual(price_range(228, 248), "$228–248")

    def buyer(self, folder):
        from types import SimpleNamespace

        from watcher.dmit_autobuy import DmitAutoBuyer

        config = {"dmit_autobuy": {
            "account_file": str(Path(folder) / "none.env"), "marker_file": str(Path(folder) / "t1.json"),
            "gia_hunt": {"enabled": True, "marker_file": str(Path(folder) / "gia.json")},
        }}
        args = SimpleNamespace(no_notify=True, probe_once=["x"], chrome="/x/chrome")
        with mock.patch("watcher.dmit_autobuy.telegram_credentials", return_value={"token": "", "chat_id": ""}):
            buyer = DmitAutoBuyer(config, args)
        buyer.told = []
        buyer.notify = buyer.told.append
        buyer.switch = mock.Mock()
        buyer.switch.control.paused.return_value = False
        return buyer

    def test_window_opens_quietly_and_runs_after_the_t1_purchase_only(self):
        from watcher.autobuy_status import BOUGHT_REASON

        with tempfile.TemporaryDirectory() as folder:
            buyer = self.buyer(folder)
            self.assertEqual(buyer.hunt["max_total"], 248.0)  # defaults kept under a partial config
            self.assertFalse(buyer.gia_due())
            buyer.start_gia_hunt("T1.WEE 下单页有货")
            self.assertEqual(buyer.told, [])  # nothing sent while T1.WEE is being ordered
            self.assertTrue(buyer.gia_due())
            buyer.switch.control.paused.return_value = True
            buyer.switch.control.read.return_value = {"reason": BOUGHT_REASON}
            self.assertTrue(buyer.gia_due())  # paused by the T1.WEE purchase: still looks
            buyer.switch.control.read.return_value = {"reason": "在 Telegram 手动停止"}
            self.assertFalse(buyer.gia_due())  # paused by hand: no
            Path(folder, "gia.json").write_text("{}")
            buyer.switch.control.paused.return_value = False
            self.assertFalse(buyer.gia_due())  # one GIA plan only

    def test_gia_order_writes_its_own_marker(self):
        from watcher.dmit_autobuy import Target

        with tempfile.TemporaryDirectory() as folder:
            buyer = self.buyer(folder)
            target = Target(138, "东京 CN2 GIA ≈$238 年付", ["tyo.as3.pro.tiny"], "annually", 248,
                            Path(folder, "gia.json"), 228, gia=True)
            buyer.record_order("TYO.AS3.Pro.TINY", 238.0, "123", "456", "", target)
            self.assertTrue(Path(folder, "gia.json").exists())
            self.assertFalse(Path(folder, "t1.json").exists())
            self.assertIn("只抢这一台", buyer.told[-1])
