from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from watcher import boil_autobuy as ba
from watcher.fac_trigger import post_trigger, take_triggers
from watcher.providers.boilcloud_sale import BoilcloudSaleProvider

from tests.test_boilcloud import category_html


BASE = "https://cloud.boil.network/"
CFG = dict(ba.DEFAULTS)


DYNAMIC = "300Mbps 共享頻寬 動態 PPPoE IP"


def conf_page(name="2027 羊年 SeedNet 300Mbps VPS", cycles=None, desc="遠傳 SeedNet 寬頻 動態 IP"):
    cycles = cycles or [("annually", "$288.00 USD 年繳 + $3.00 USD 設定費")]
    options = "".join('<option value="%s">%s</option>' % item for item in cycles)
    return """
    <html><body><div class="product-info"><p class="product-title">%s</p><p>%s</p></div>
    <form id="frmConfigureProduct">
      <input type="hidden" name="configure" value="true"><input type="hidden" name="i" value="0">
      <select name="billingcycle">%s</select>
      <input type="text" name="hostname" value=""><input type="password" name="rootpw" value="">
      <input type="text" name="ns1prefix" value="abcd"><input type="text" name="ns2prefix" value="bcda">
      <select name="configoption[4]"><option value="17">75 MB/s + $98.00 USD 設定費</option>
        <option value="15">37.5 MB/s (300 Mbps)</option></select>
      <select name="configoption[13]"><option value="35">Debian 12</option><option value="36">Debian 13</option></select>
      <input type="checkbox" name="addons[3]" value="on">
    </form><input type="hidden" name="token" value="tok1"></body></html>
    """ % (name, desc, options)


def checkout_page(total="$291.00 USD", balance="$300.00 USD", custtype="existing"):
    return """
    <html><body><div id="totalDueToday" class="alert">購物車金額合計 : %s</div>
    <p>您的可用信用餘額為 %s。</p>
    <form id="frmCheckout" method="post" action="/cart.php?a=checkout">
      <input type="hidden" name="token" value="tok2"><input type="hidden" name="submit" value="true">
      <input type="hidden" name="custtype" value="%s">
      <input type="radio" name="account_id" value="1973" checked><input type="radio" name="account_id" value="new">
      <input type="text" name="loginemail" value=""><input type="password" name="loginpassword" value="">
      <input type="text" name="firstname" value="imolr">
      <input type="radio" name="applycredit" value="1" checked><input type="radio" name="applycredit" value="0">
      <input type="radio" name="paymentmethod" value="epay2" checked><input type="radio" name="paymentmethod" value="epay">
      <input type="tel" name="ccnumber" value="">
      <textarea name="notes"></textarea>
      <input type="checkbox" name="accepttos">
    </form></body></html>
    """ % (total, balance, custtype)


def invoice_page(status="Paid"):
    return '<html><body><div class="invoice-status"><span class="paid">%s</span></div></body></html>' % status


def services_page(rows):
    lines = "".join(
        '<tr onclick="clickableSafeRedirect(event, \'clientarea.php?action=productdetails&id=%d\', false)">'
        '<td>%s boilvps</td><td><span class="label status status-%s">x</span></td></tr>' % (sid, name, status)
        for sid, status, name in rows)
    return "<table><tbody>%s</tbody></table>" % lines


def cart_view(items):
    if not items:
        return '<div class="view-cart-empty">您的購物車是空的</div>'
    lines = "".join('<div class="item">x</div>' for _ in range(items))
    return ('<div class="view-cart-items">%s</div>'
            '<form method="post" action="/cart.php?a=empty"><input type="hidden" name="token" value="tok9">'
            '<button type="submit">清空購物車</button></form>' % lines)


def resp(text="", url=BASE, status=200, headers=None):
    return SimpleNamespace(status_code=status, text=text, url=url, headers=headers or {})


class HelperTest(unittest.TestCase):
    def test_parse_usd(self):
        self.assertEqual(ba.parse_usd("購物車金額合計 : $1,066.50 USD"), 1066.5)
        self.assertIsNone(ba.parse_usd("免費"))

    def test_target_filter(self):
        def key(text):
            target = ba.match_target(text, CFG)
            return target and target["key"]

        self.assertEqual(key("2027 羊年 SeedNet 300Mbps VPS 動態 PPPoE IP"), "seednet")
        self.assertEqual(key("台中 遠傳 VPS 動態 IP"), "seednet")
        self.assertIsNone(key("2027 羊年 SeedNet 300Mbps VPS"))  # no 動態: not bought
        self.assertIsNone(key("1區NAT - SeedNet 300M 動態"))
        self.assertIsNone(key("靜態 SeedNet 500Mbps 動態 IPv6"))
        self.assertIsNone(key("聖誕盲盒（獎池含 SeedNet 年付）動態"))
        self.assertIsNone(key("2026年馬上來HiNet 248Mbps 動態 IP"))
        # "nat" only as a word.
        self.assertEqual(key("SeedNet International VPS 動態"), "seednet")
        # Japan / USA, as BOIL words them.
        self.assertEqual(key("2區 - SoftBank 1000Mbps VPS 東京練馬・日本 動態 IP・支援自主更換"), "jpus")
        self.assertEqual(key("1區 - NTT/docomo 5G Mobile VPS 東京・日本 動態 IP 位址"), "jpus")
        self.assertIsNone(key("3區 - JCOM 1000Mbps VPS 東京練馬・日本 動態 IP 位址「CGNAT」"))
        self.assertIsNone(key("2區 - SoftBank 100Mbps VPS 東京練馬・日本 1TB 流量"))  # no 動態
        self.assertEqual(key("2027 羊年 Comcast 1000Mbps 加州・美國 動態 IP"), "jpus")
        self.assertIsNone(key("3區 - 靜態 BIGLOBE 1000Mbps VPS 日本 靜態 IP 位址「MAP-E」"))
        # USA may be static (user, 2026-12-20), never NAT; Japan stays dynamic-only.
        self.assertEqual(key("1區 - 靜態 ATT 500Mbps VPS 加州・美國 靜態IPv4・動態IPv6"), "jpus")
        self.assertEqual(key("Spectrum 1000Mbps VPS 洛杉磯・美國 1TB 流量"), "jpus")
        self.assertIsNone(key("1區NAT - Comcast 1000Mbps 加州・美國 靜態 IP"))
        self.assertIsNone(key("AT&T 500Mbps 美國 動態 IP「CGNAT」"))
        self.assertIsNone(key("SoftBank 日本・美國 雙線 靜態 IP"))  # names Japan too: must be dynamic

    def test_ipv4_must_be_dynamic(self):
        def ok(text):
            return ba.ipv4_dynamic(text, CFG["require_words"], CFG["static_words"])

        # BOIL's own SeedNet text: the IPv6 is dynamic too, the PPPoE IP counts.
        self.assertTrue(ok("SeedNet 獨立 IPv4 ×1 HiNet IPv6 /64（SLAAC・動態） 動態 PPPoE IP"))
        self.assertTrue(ok("動態 IP 位址"))
        self.assertTrue(ok("動態 IP・支援自主更換"))
        # Only the IPv6 is dynamic: not enough.
        self.assertFalse(ok("SeedNet 獨立 IPv4 ×1 HiNet IPv6 /64（SLAAC・動態）"))
        self.assertFalse(ok("IPv6：動態"))
        self.assertFalse(ok("靜態IPv4・動態IPv6"))
        # Static IPv6 is fine; a static IPv4 / plain static IP is not.
        self.assertTrue(ok("動態 IPv4・靜態 IPv6 /64"))
        self.assertTrue(ok("動態 PPPoE IP，IPv6 /64（靜態）"))
        self.assertFalse(ok("動態 IPv6・靜態 IPv4"))
        self.assertFalse(ok("靜態 IP 位址 動態 IPv6"))
        self.assertFalse(ok("靜態 SeedNet 500Mbps 動態 IP"))
        # No word at all: static.
        self.assertFalse(ok("SeedNet 獨立 IPv4 ×1"))
        self.assertTrue(ok("Dynamic IPv4, static IPv6"))
        self.assertFalse(ok("Static IP, dynamic IPv6"))

    def test_plan_cycles(self):
        seednet, jpus = CFG["targets"]
        short = CFG["short_cycles"]
        annual_only = {"annually": "$288.00 USD 年繳 + $3.00 USD 設定費"}
        self.assertEqual(ba.plan_cycles(annual_only, seednet, short, False), ("只有年付", 28.5, [("annually", 291 / 12)]))
        self.assertEqual(ba.plan_cycles({"annually": "$348.00 USD 年繳"}, seednet, short, False)[2], [])
        # A sale's annual-only SeedNet: any price (user, 2026-12-20).
        self.assertEqual(ba.plan_cycles({"annually": "$888.00 USD 年繳"}, seednet, short, False, sale=True),
                         (ba.SALE_ANNUAL_ONLY, float("inf"), [("annually", 74.0)]))
        # Japan annual-only: up to $40 a month, in a sale too.
        self.assertEqual(ba.plan_cycles({"annually": "$468.00 USD 年繳"}, jpus, short, False)[2], [("annually", 39.0)])
        self.assertEqual(ba.plan_cycles({"annually": "$498.00 USD 年繳"}, jpus, short, False, sale=True)[1:], (40.0, []))
        # Several cycles: cheapest per month first, over-cap ones left out ...
        regular = {"monthly": "$38.00 USD 月繳", "quarterly": "$108.00 USD 季繳",
                   "semiannually": "$-1.00 USD", "annually": "$428.00 USD 年繳"}
        self.assertEqual(ba.plan_cycles(regular, seednet, short, False), ("多周期", 28.5, []))
        self.assertEqual(ba.plan_cycles(regular, seednet, short, False, sale=True), ("多周期", 28.5, []))
        mixed = {"monthly": "$28.50 USD 月繳", "annually": "$288.00 USD 年繳"}
        self.assertEqual([c for c, _ in ba.plan_cycles(mixed, seednet, short, False)[2]], ["annually", "monthly"])
        self.assertEqual(ba.plan_cycles({"monthly": "$28.51 USD 月繳"}, seednet, short, False)[2], [])
        # ... unless a promo code may bring them down.
        self.assertEqual([c for c, _ in ba.plan_cycles(regular, seednet, short, True)[2]],
                         ["annually", "quarterly", "monthly"])
        # Japan/USA: quarterly or longer at <= $40 a month; monthly is not looked at.
        self.assertEqual(ba.plan_cycles({"monthly": "$29.00 USD 月繳"}, jpus, short, False)[2], [])
        self.assertEqual(ba.plan_cycles({"monthly": "$9.00 USD 月繳", "quarterly": "$120.00 USD 季繳"}, jpus, short, False),
                         ("多周期", 40.0, [("quarterly", 40.0)]))
        self.assertEqual(ba.plan_cycles({"monthly": "$9.00 USD 月繳", "quarterly": "$121.00 USD 季繳"}, jpus, short, False)[2], [])
        both = {"quarterly": "$114.00 USD 季繳", "annually": "$420.00 USD 年繳"}
        self.assertEqual(ba.plan_cycles(both, jpus, short, False)[2], [("annually", 35.0), ("quarterly", 38.0)])

    def test_lottery_box_target(self):
        box = {"key": "luckybox", "label": "盲盒", "include": ["盲盒", "lucky box", "luckybox", "福袋"],
               "name_exclude": [], "ipv4_rule": False, "by_total": True, "need_balance": True}
        cfg = dict(CFG, targets=list(CFG["targets"]) + [box])

        def key(text):
            target = ba.match_target(text, cfg)
            return target and target["key"]

        # Black Friday's box: names SeedNet / 日本 prizes, no 動態 -> the box.
        self.assertEqual(key("2026年黑五盲盒 獎池：SeedNet 年付、SoftBank 日本 1000Mbps"), "luckybox")
        self.assertEqual(key("聖誕 Lucky Box 1區NAT 靜態 IP"), "luckybox")  # no NAT / IP rule for it
        # Regular targets still come first and keep their rules.
        self.assertEqual(key("2027 羊年 SeedNet 300Mbps VPS 動態 PPPoE IP"), "seednet")
        self.assertIsNone(key("2027 羊年 SeedNet 300Mbps VPS"))
        self.assertIsNone(key("1區NAT - SeedNet 300M 動態"))
        # Any cycle, cheapest total first, no cap.
        cycles = {"annually": "$999.00 USD 年繳", "monthly": "$111.00 USD 月繳"}
        rule, cap, ranked = ba.plan_cycles(cycles, box, CFG["short_cycles"], False)
        self.assertEqual((rule, cap), ("任意周期", float("inf")))
        self.assertEqual([c for c, _ in ranked], ["monthly", "annually"])

    def test_promo_codes(self):
        self.assertEqual(ba.promo_codes("黑五優惠碼：BF2026，年付 7 折"), ["BF2026"])
        self.assertEqual(ba.promo_codes("优惠码 `XMAS-50` 和 折扣碼「NY27」"), ["XMAS-50", "NY27"])
        self.assertEqual(ba.promo_codes("Promo code: boil88 (once per account)"), ["boil88"])
        self.assertEqual(ba.promo_codes("優惠碼明天公布"), [])
        self.assertEqual(ba.promo_codes("SeedNet 補貨了"), [])

    def test_classify_url(self):
        self.assertEqual(ba.classify_url(BASE + "cart.php?a=add&pid=540", BASE), ("pid", "540"))
        self.assertEqual(ba.classify_url(BASE + "store/festive-offer", BASE), ("group", "festive-offer"))
        self.assertEqual(
            ba.classify_url(BASE + "index.php?rp=/store/festive-offer/2026-xmas-seednet", BASE),
            ("product", BASE + "store/festive-offer/2026-xmas-seednet"),
        )
        self.assertEqual(ba.classify_url("https://ippanel.boil.network/", BASE), ("other", None))
        self.assertEqual(ba.classify_url(BASE, BASE), ("other", None))

    def test_trigger_targets(self):
        def targets(source, text, urls, **extra):
            return ba.trigger_targets(dict(extra, source=source, text=text, urls=urls), CFG)

        festive = BASE + "store/festive-offer"
        # Maintenance notice with the home page link: nothing.
        self.assertEqual(targets("tg-channel", "網站升級通知", [BASE]), [])
        # Regular HKT restock group: nothing; a SeedNet post on a group: armed.
        self.assertEqual(targets("tg-channel", "HKT 補貨", [BASE + "store/hong-kong-shared-bandwidth"]), [])
        self.assertEqual(
            targets("tg-channel", "SeedNet 補貨", [BASE + "store/taiwan-shared-bandwidth"]),
            [BASE + "store/taiwan-shared-bandwidth"],
        )
        # Festive link on TG: armed; product links always.
        self.assertEqual(targets("tg-channel", "聖誕快樂", [festive]), [festive])
        self.assertEqual(
            targets("tg-group", "看", [BASE + "cart.php?a=add&amp;pid=540".replace("&amp;", "&")]),
            [BASE + "cart.php?a=add&pid=540"],
        )
        # SeedNet sale post with only the home page: the sale group.
        self.assertEqual(targets("tg-channel", "聖誕 SeedNet 年付 今晚上架", [BASE]), [festive])
        # Site monitor: only when one card is a full target not bought yet.
        self.assertEqual(targets("boilcloud_sale", "HKT 777Mbps 半年付", [festive], public=True), [])
        self.assertEqual(targets("boilcloud_sale", "羊年 SeedNet 300M", [festive], public=False), [])
        seednet = "羊年 SeedNet 300M " + DYNAMIC
        self.assertEqual(targets("boilcloud_sale", seednet, [festive], public=False), [festive])
        self.assertEqual(
            targets("boilcloud_sale", "x", [festive], public=True, cards=["HKT 777Mbps", seednet]), [festive])
        # The 2026 Black Friday blind box names SeedNet / Japan prizes: nothing.
        box = "2026年黑五盲盒 隨機開出 SeedNet 動態 IP、日本 SoftBank 等"
        self.assertEqual(targets("boilcloud_sale", box, [festive], public=True, cards=[box]), [])
        # Several cards whose words only add up to a target together: nothing.
        self.assertEqual(targets("boilcloud_sale", "x", [festive], public=True,
                                 cards=["羊年 SeedNet 靜態 IP", "HKT " + DYNAMIC]), [])
        # SeedNet already bought: only a Japan/USA card arms it.
        self.assertEqual(ba.trigger_targets(
            {"source": "boilcloud_sale", "text": seednet, "urls": [festive], "cards": [seednet]},
            CFG, done=["seednet"]), [])
        # Site monitor on a public group (one card): only a full target.
        japan = BASE + "store/japan-shared-bandwidth"
        self.assertEqual(targets("boilcloud_sale", "靜態 SoftBank 1000Mbps 日本", [japan], public=True), [])
        self.assertEqual(targets("boilcloud_sale", "SoftBank 1000Mbps 日本 動態 IP", [japan], public=True), [japan])
        # A code-only post arms nothing (the buyer learns the code); with a link, just the link.
        self.assertEqual(targets("tg-channel", "黑五優惠碼：BF2026", [BASE], promo=True), [])
        self.assertEqual(targets("tg-channel", "聖誕快樂 優惠碼 XMAS", [festive]), [festive])
        self.assertFalse(ba.quiet_target(festive, {"source": "boilcloud_sale", "urls": [festive]}, CFG))
        self.assertTrue(ba.quiet_target(japan, {"source": "boilcloud_sale", "urls": [japan]}, CFG))
        self.assertFalse(ba.quiet_target(japan, {"source": "tg-channel", "urls": [japan]}, CFG))

    def test_public_rules(self):
        self.assertTrue(ba.trigger_is_public({"source": "tg-channel"}))
        self.assertTrue(ba.trigger_is_public({"source": "boilcloud_sale", "public": True}))
        self.assertFalse(ba.trigger_is_public({"source": "boilcloud_sale", "public": False}))
        self.assertEqual(ba.public_wait(4, None, 100), 0)
        self.assertEqual(ba.public_wait(4, 99, 100), 3)

    def test_conf_form_picks_annual_and_free_options(self):
        data, info = ba.conf_form(conf_page(), "annually", "seednet", "Pw12345678!9")
        self.assertEqual(info["name"], "2027 羊年 SeedNet 300Mbps VPS")
        self.assertEqual(data["billingcycle"], "annually")
        self.assertEqual(data["configoption[4]"], "15")  # not the paid upgrade
        self.assertEqual(data["configoption[13]"], "35")
        self.assertEqual((data["hostname"], data["rootpw"]), ("seednet", "Pw12345678!9"))
        self.assertNotIn("addons[3]", data)
        self.assertEqual(data["token"], "tok1")

    def test_conf_form_without_annual(self):
        data, info = ba.conf_form(conf_page(cycles=[("monthly", "$38 月繳")]), "annually", "h", "p")
        self.assertIsNone(data)
        self.assertIn("没有annually周期", info["why"])

    def test_checkout_form(self):
        data, info = ba.checkout_form(checkout_page())
        self.assertEqual((info["total"], info["balance"]), (291.0, 300.0))
        self.assertEqual(data["applycredit"], "1")
        self.assertEqual(data["paymentmethod"], "epay2")
        self.assertEqual(data["account_id"], "1973")
        self.assertEqual(data["accepttos"], "on")
        self.assertNotIn("ccnumber", data)
        self.assertNotIn("loginemail", data)
        data, _ = ba.checkout_form(checkout_page(), accept_tos=False)
        self.assertNotIn("accepttos", data)

    def test_invoice_helpers(self):
        self.assertEqual(ba.invoice_status(invoice_page("Paid")), "Paid")
        self.assertEqual(ba.invoice_status(invoice_page("未付款")), "Unpaid")
        self.assertEqual(ba.invoice_id(BASE + "viewinvoice.php?id=88"), "88")
        self.assertEqual(ba.invoice_id(BASE + "cart.php?a=complete", '<a href="viewinvoice.php?id=91">'), "91")

    def test_group_listed(self):
        public = [("hong-kong-shared-bandwidth", "香港"), ("taiwan-shared-bandwidth", "台灣")]
        self.assertFalse(ba.group_listed(category_html(public, [], empty=True), "festive-offer", BASE))
        listed = category_html(public + [("festive-offer", "節日特別提供")], [], empty=True)
        self.assertTrue(ba.group_listed(listed, "festive-offer", BASE))


class BurstWindowTest(unittest.TestCase):
    def window(self, *when, minutes=(0,), hours=range(8, 24)):
        return ba.burst_window(datetime(2026, 11, 27, *when), minutes, hours, 30, 60)

    def test_inside_around_the_hour(self):
        self.assertEqual(self.window(12, 59, 30), (True, 0.0))
        self.assertEqual(self.window(13, 0, 0), (True, 0.0))
        self.assertEqual(self.window(13, 1, 0), (True, 0.0))

    def test_seconds_until_the_next_window(self):
        self.assertEqual(self.window(12, 59, 0), (False, 30.0))
        self.assertEqual(self.window(13, 1, 1), (False, 3509.0))
        self.assertEqual(self.window(13, 10, 0, minutes=(0, 30)), (False, 1170.0))

    def test_hours_outside_the_list_are_skipped(self):
        # 23:00 is the last mark; the next one is 08:00 the next morning.
        self.assertEqual(self.window(23, 0, 30), (True, 0.0))
        inside, wait = self.window(23, 5, 0)
        self.assertFalse(inside)
        self.assertEqual(wait, (8 * 3600 + 55 * 60) - 30)
        self.assertEqual(self.window(7, 59, 40), (True, 0.0))  # 08:00's lead


class FakeSite:
    """Answers the buyer's requests by URL; records every call."""

    def __init__(self, checkout=None, invoice_status="Paid", add_url=None, cycles=None,
                 name="SeedNet 300Mbps VPS", desc="遠傳 SeedNet 寬頻 動態 IP", promo=None,
                 festive_cards=None):
        self.calls = []
        self.festive_cards = festive_cards
        self.sold_out = False  # product links answer 缺貨中
        self.services = []  # (id, status, name) on clientarea.php?action=services
        self.in_cart = 0
        self.cycles = cycles
        self.name, self.desc = name, desc
        # promo: (code, checkout page once the code is applied)
        self.promo = promo
        self.promo_applied = False
        self.configured = []
        self.checkout = checkout or checkout_page()
        self.invoice_status = invoice_status
        self.add_url = add_url or BASE + "cart.php?a=confproduct&i=0"
        self.posted_checkout = None
        self.invoices = [70]

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if "a=empty" in url:
            assert method == "POST", "BOIL answers a GET of cart.php?a=empty with 403"
            self.in_cart = 0
            return resp(url=BASE + "cart.php?a=view")
        if "a=view" in url and method == "GET":
            return resp(cart_view(self.in_cart), BASE + "cart.php?a=view")
        if "a=empty" not in url and ("a=add&pid=" in url or "store/taiwan-home-broadband/" in url
                                     or re.search(r"/store/[^/]+/product-\d+$", url)):
            if self.sold_out:
                return resp("糟糕，發生問題了... 缺貨中 很抱歉，本產品 / 服務目前處於缺貨中", url)
            self.in_cart += 1
            self.promo_applied = False
            return resp(conf_page(name=self.name, cycles=self.cycles, desc=self.desc), self.add_url)
        if "a=confproduct" in url:
            self.configured.append(kwargs.get("data", {}).get("billingcycle"))
            return resp("")
        if "a=view" in url and method == "POST":
            code = kwargs.get("data", {}).get("promocode")
            self.promo_applied = bool(self.promo) and code == self.promo[0]
            return resp("" if self.promo_applied else '<div class="alert-danger">代碼無效</div>')
        if "a=checkout" in url and method == "GET":
            page = self.promo[1] if self.promo_applied else self.checkout
            return resp(page, BASE + "cart.php?a=checkout")
        if "action=invoices" in url:
            return resp('<a href="logout.php">登出</a>' + "".join('<a href="viewinvoice.php?id=%d">' % i for i in self.invoices))
        if "viewinvoice.php" in url:
            return resp(invoice_page(self.invoice_status), url)
        if "action=services" in url:
            return resp(services_page(self.services), url)
        if "clientarea.php" in url:
            return resp('<a href="logout.php">登出</a>', BASE + "clientarea.php")
        if "store/festive-offer" in url:
            return resp(
                category_html([("festive-offer", "節日特別提供")], self.festive_cards if self.festive_cards is not None else [
                    {"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 2, "bandwidth": DYNAMIC},
                    {"pid": 541, "name": "HKT 777Mbps", "stock": 5, "bandwidth": DYNAMIC},
                ], current="festive-offer"),
                BASE + "store/festive-offer",
            )
        if "store/japan-shared-bandwidth" in url:
            return resp(
                category_html([("japan-shared-bandwidth", "日本")], [
                    {"pid": 311, "name": "2區 - SoftBank 1000Mbps VPS", "stock": 1, "region": "東京・日本",
                     "bandwidth": "動態 IP・支援自主更換"},
                    {"pid": 310, "name": "2區 - 靜態 AsahiNet 1000Mbps VPS", "stock": 1, "region": "東京・日本"},
                ], current="japan-shared-bandwidth"),
                BASE + "store/japan-shared-bandwidth",
            )
        if "store/hong-kong-shared-bandwidth" in url:
            return resp(category_html([("hong-kong-shared-bandwidth", "香港")], [], empty=True))
        raise AssertionError("unexpected request %s %s" % (method, url))

    def post_checkout(self, url, data=None, timeout=None, headers=None):
        self.calls.append(("POST", url))
        self.posted_checkout = data
        self.checkout_headers = headers
        self.invoices.append(71)
        return resp("<p>訂單已完成</p>", BASE + "cart.php?a=complete")


class BuyerTest(unittest.TestCase):
    def buyer(self, tmp, site):
        args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None)
        config = {"boil_autobuy": {
            "marker_file": str(Path(tmp) / "done.json"),
            "cookie_file": str(Path(tmp) / "cookies.json"),
            "account_file": str(Path(tmp) / "none.env"),
            "trigger_dir": str(Path(tmp) / "triggers"),
            "promo_file": str(Path(tmp) / "promo.json"),
            "alert_file": str(Path(tmp) / "alert.json"),
            "clearance_file": str(Path(tmp) / "clearance.json"),
            "debug_dir": str(Path(tmp) / "debug"),
            "page_spacing_seconds": 0, "order_spacing_seconds": 0, "configure_spacing_seconds": 0,
        }}
        with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), \
                patch.object(ba, "telegram_credentials", return_value={"token": None, "chat_id": None}):
            buyer = ba.BoilAutoBuyer(config, args)
        buyer.session.request = mock.Mock(side_effect=site.request)
        buyer.public_session.request = mock.Mock(side_effect=site.request)
        buyer.session.post = mock.Mock(side_effect=site.post_checkout)
        buyer.sent = []
        buyer.notify = buyer.sent.append
        buyer.last_login_check = 1e18  # skip the warm-up login in these tests
        return buyer

    def test_public_tg_festive_link_buys_the_seednet_card_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            self.assertFalse(buyer.poll_armed())  # Japan/USA still to buy: keeps watching
            festive = BASE + "store/festive-offer"
            added = [url for _, url in site.calls if "/product-" in url or "a=add&pid=" in url]
            # The card's own link, never cart.php?a=add&pid= ("直链下单").
            self.assertEqual(added, [festive + "/product-540"])  # HKT card never touched
            # Read logged out; then opened logged in and clicked, with the group as referer.
            self.assertEqual([c.args[1] for c in buyer.public_session.request.call_args_list], [festive])
            logged_in = buyer.session.request.call_args_list
            urls = [c.args[1] for c in logged_in]
            self.assertLess(urls.index(festive), urls.index(festive + "/product-540"))
            click = logged_in[urls.index(festive + "/product-540")]
            self.assertEqual(click.kwargs["headers"]["Referer"], festive)
            self.assertEqual(site.posted_checkout["accepttos"], "on")
            # Like the page: configure -> cart -> checkout, each with the page before as referer.
            steps = [(c.args[0], c.args[1], (c.kwargs.get("headers") or {}).get("Referer"))
                     for c in buyer.session.request.call_args_list]
            conf = next(i for i, (m, u, _) in enumerate(steps) if m == "POST" and u.endswith("a=confproduct"))
            self.assertEqual([u.rsplit("/", 1)[1] for _, u, _ in steps[conf:conf + 3]],
                             ["cart.php?a=confproduct", "cart.php?a=view", "cart.php?a=checkout"])
            self.assertEqual(steps[conf + 2][2], BASE + "cart.php?a=view")
            self.assertEqual(site.checkout_headers["Referer"], BASE + "cart.php?a=checkout")
            self.assertEqual(site.posted_checkout["applycredit"], "1")
            self.assertEqual(site.configured, ["annually"])
            marker = json.loads((Path(tmp) / "done_seednet.json").read_text("utf-8"))
            self.assertEqual((marker["target"], marker["invoice"], marker["invoice_status"]), ("seednet", "71", "Paid"))
            self.assertFalse((Path(tmp) / "done.json").exists())
            self.assertIn("付款成功", buyer.sent[-2])
            self.assertIn("确认邮件", buyer.sent[-2])
            self.assertIn("继续等：日本/美國", buyer.sent[-1])
            self.assertIn(BASE + "store/festive-offer", buyer.armed)
            self.assertFalse(buyer.switch.control.paused())
            # The next round: SeedNet is done, nothing is ordered again.
            buyer.armed[BASE + "store/festive-offer"]["next"] = 0
            site.calls.clear()
            buyer.poll_armed()
            self.assertEqual([url for _, url in site.calls if "a=add" in url or "/product-" in url], [])

    def test_both_targets_bought_pauses_the_buyer(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "done_seednet.json").write_text(json.dumps({"product": "SeedNet", "invoice": "70"}), "utf-8")
            site = FakeSite(name="2區 - SoftBank 1000Mbps VPS", desc="東京練馬・日本 動態 IP・支援自主更換",
                            cycles=[("annually", "$468.00 USD 年繳")],
                            checkout=checkout_page(total="$468.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(set(buyer.done), {"seednet"})
            buyer.arm([BASE + "store/japan-shared-bandwidth"], "tg-channel", True)
            self.assertTrue(buyer.poll_armed())
            added = [url for _, url in site.calls if "/product-" in url]
            self.assertEqual(added, [BASE + "store/japan-shared-bandwidth/product-311"])  # not the static one
            self.assertTrue((Path(tmp) / "done_jpus.json").exists())
            self.assertTrue((Path(tmp) / "done.json").exists())
            self.assertTrue(buyer.switch.control.paused())
            self.assertEqual(buyer.armed, {})

    def test_japan_is_bought_only_when_the_balance_pays_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2027 羊年 SoftBank 1000Mbps VPS", desc="東京・日本 動態 IP",
                            cycles=[("annually", "$468.00 USD 年繳")],
                            checkout=checkout_page(total="$468.00 USD", balance="$258.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("600"), ba.OrderResult.WAIT)  # stays armed for a top-up
            self.assertIsNone(site.posted_checkout)
            self.assertIn("余额不够", buyer.sent[0])
            self.assertNotIn("600", buyer.price_dropped)
            buyer.order("600")
            self.assertEqual(len(buyer.sent), 1)  # told once
            # Topped up enough to pay it and still keep SeedNet's $342.
            site.checkout = checkout_page(total="$468.00 USD", balance="$810.00 USD")
            self.assertEqual(buyer.order("600"), ba.OrderResult.BOUGHT)

    def test_short_balance_places_no_order(self):
        # BOIL takes stock only at payment: an order the balance can't pay holds nothing.
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(checkout=checkout_page(total="$291.00 USD", balance="$100.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.WAIT)
            self.assertIsNone(site.posted_checkout)
            self.assertIn("余额不够全额付款", buyer.sent[0])
            self.assertNotIn("seednet", buyer.done)

    def test_lottery_box_is_bought_only_when_the_balance_pays_it_and_seednet(self):
        box = {"key": "luckybox", "label": "盲盒", "include": ["盲盒"], "name_exclude": [],
               "ipv4_rule": False, "by_total": True, "need_balance": True}
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2027年聖誕盲盒", desc="獎池：SeedNet 年付、SoftBank 日本",
                            cycles=[("monthly", "$111.00 USD 月繳"), ("annually", "$999.00 USD 年繳")],
                            checkout=checkout_page(total="$111.00 USD", balance="$400.00 USD"))
            buyer = self.buyer(tmp, site)
            buyer.targets = buyer.cfg["targets"] = list(buyer.targets) + [box]
            # $400 - $111 < SeedNet's $342: no order, stays armed.
            self.assertEqual(buyer.order("700"), ba.OrderResult.WAIT)
            self.assertIsNone(site.posted_checkout)
            self.assertIn("盲盒要余额全额付清，而且付完还要留 $342 给 SeedNet", buyer.sent[0])
            site.checkout = checkout_page(total="$111.00 USD", balance="$480.00 USD")
            self.assertEqual(buyer.order("700"), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured[-1], "monthly")  # cheapest total
            self.assertIn("luckybox", buyer.done)
            # One per account: the next box is not a target any more.
            self.assertEqual(buyer.order("701"), ba.OrderResult.DROP)

    def test_box_only_sale_buys_the_box_without_keeping_seednets_money(self):
        # User, 2026-12-11: one announcement per sale; box only -> buy the box.
        box = {"key": "luckybox", "label": "盲盒", "include": ["盲盒"], "name_exclude": [],
               "ipv4_rule": False, "by_total": True, "need_balance": True}
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2027年聖誕盲盒", desc="獎池：SeedNet 年付",
                            cycles=[("monthly", "$111.00 USD 月繳")],
                            checkout=checkout_page(total="$111.00 USD", balance="$400.00 USD"),
                            festive_cards=[{"pid": 700, "name": "2027年聖誕盲盒", "stock": 3,
                                            "bandwidth": "獎池：SeedNet 年付"}])
            buyer = self.buyer(tmp, site)
            buyer.targets = buyer.cfg["targets"] = list(buyer.targets) + [box]
            self.assertEqual(buyer.attempt(BASE + "store/festive-offer"), ba.OrderResult.BOUGHT)
            self.assertEqual(buyer.sale_keys, {"luckybox"})
            self.assertIn("luckybox", buyer.done)

    def test_invoice_list_read_ahead_keeps_it_out_of_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.cart_dirty = False
            with patch.object(ba.requests.Session, "request",
                              side_effect=lambda method, url, **kwargs: site.request(method, url, **kwargs)):
                buyer.preread_invoice()
                buyer.invoice_reader.join(5)
            self.assertEqual(buyer.known_invoice[0], 70)
            buyer.preread_invoice()  # fresh: no second read
            self.assertFalse(buyer.invoice_reader.is_alive())
            site.calls.clear()
            self.assertEqual(buyer.order(BASE + "store/festive-offer/product-540"), ba.OrderResult.BOUGHT)
            submit = site.calls.index(("POST", BASE + "cart.php?a=checkout"))
            self.assertTrue(any("a=checkout" in url for _, url in site.calls[:submit]))
            self.assertFalse(any("action=invoices" in url for _, url in site.calls[:submit]))
            # The new invoice is remembered for the next order of the same sale.
            self.assertEqual(buyer.known_invoice[0], 71)

    def test_second_account_has_its_own_files_and_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None,
                                      account="b")
            config = {"boil_autobuy": {
                "label": "A号", "marker_file": str(Path(tmp) / "done.json"),
                "cookie_file": str(Path(tmp) / "cookies.json"), "clearance_file": str(Path(tmp) / "cl.json"),
                "proxy": "socks5://127.0.0.1:1089", "exit_name": "hk99u",
                "accounts": {"b": {
                    "label": "B号", "account_file": str(Path(tmp) / "b.env"),
                    "marker_file": str(Path(tmp) / "b_done.json"), "cookie_file": str(Path(tmp) / "b_cookies.json"),
                    "clearance_file": str(Path(tmp) / "b_cl.json"), "trigger_dir": str(Path(tmp) / "b_triggers"),
                    "promo_file": str(Path(tmp) / "b_promo.json"),
                    "proxy": "socks5://127.0.0.1:1091", "exit_name": "pqstw",
                    "backup_exits": [{"name": "tw61", "proxy": "socks5://127.0.0.1:1092"}]}}}}
            (Path(tmp) / "b.env").write_text("BOIL_EMAIL=b@example.com\nBOIL_PASSWORD={A!+;m)|x=y{\n", "utf-8")
            status = Path(tmp) / "status"
            with patch.object(ba, "STATUS_DIR", str(status)), \
                    patch.object(ba, "telegram_credentials", return_value={"token": None, "chat_id": None}):
                buyer = ba.BoilAutoBuyer(config, args)
            self.assertEqual(buyer.name, "boil_b")
            self.assertEqual((buyer.email, buyer.password), ("b@example.com", "{A!+;m)|x=y{"))
            self.assertEqual([e.name for e in buyer.exits], ["pqstw", "tw61"])
            self.assertEqual(buyer.main_exit.proxy, "socks5://127.0.0.1:1091")
            self.assertEqual(buyer.trigger_dir, str(Path(tmp) / "b_triggers"))
            self.assertEqual(buyer.exits[1].path, Path(tmp) / "b_cl_tw61.json")
            self.assertEqual(buyer.heartbeat.path, status / "boil_b.json")
            self.assertEqual(buyer.heartbeat.data["title"], "BOIL·B号 SeedNet / 日本/美國")
            buyer.telegram = mock.Mock()
            buyer.notify("✅ <b>BOIL 抢购</b>")
            buyer.telegram.send.assert_called_once_with("[B号] ✅ <b>BOIL 抢购</b>")
            args.account = "c"
            with patch.object(ba, "STATUS_DIR", str(status)), self.assertRaises(SystemExit):
                ba.BoilAutoBuyer(config, args)

    def test_camoufox_account_uses_camoufox_with_its_saved_identity(self):
        from watcher import fox

        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None,
                                      account="c")
            box = {"key": "luckybox", "label": "盲盒", "include": ["盲盒"], "name_exclude": [],
                   "ipv4_rule": False, "by_total": True, "need_balance": True}
            config = {"boil_autobuy": {
                "label": "A号", "marker_file": str(Path(tmp) / "done.json"),
                "cookie_file": str(Path(tmp) / "cookies.json"), "clearance_file": str(Path(tmp) / "cl.json"),
                "proxy": "socks5://127.0.0.1:1089", "exit_name": "hk99u",
                "backup_exits": [{"name": "158", "proxy": "socks5://127.0.0.1:1090"}],
                "accounts": {"c": {
                    "label": "C号", "targets": [box], "order_mode": "camoufox",
                    "account_file": str(Path(tmp) / "c.env"), "marker_file": str(Path(tmp) / "c_done.json"),
                    "cookie_file": str(Path(tmp) / "c_cookies.json"), "clearance_file": str(Path(tmp) / "c_cl.json"),
                    "trigger_dir": str(Path(tmp) / "c_triggers"), "promo_file": str(Path(tmp) / "c_promo.json"),
                    "browser_profile": str(Path(tmp) / "c_profile"),
                    "proxy": "socks5://127.0.0.1:1091", "exit_name": "pqstw", "dormant": True,
                    "backup_exits": []}}}}
            with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), \
                    patch.object(ba, "telegram_credentials", return_value={"token": None, "chat_id": None}):
                buyer = ba.BoilAutoBuyer(config, args)
            self.assertTrue(buyer.browser_mode and buyer.fox)
            self.assertEqual([e.name for e in buyer.exits], ["pqstw"])  # not A's 158
            session = buyer.new_browser(str(Path(tmp) / "c_profile_buy"), 0, buyer.main_exit)
            self.assertIsInstance(session, fox.FoxSession)
            self.assertEqual(session.proxy, "socks5://127.0.0.1:1091")
            self.assertEqual(session.identity_file, Path(str(Path(tmp) / "c_profile") + ".fox.json"))
            self.assertEqual((session.os_name, session.locale, session.timezone), ("windows", "zh-TW", "Asia/Taipei"))
            self.assertEqual(session.humanize_seconds, 0.7)
            buyer.main_exit.down_until = time.monotonic() + 60  # tunnel down: still never straight from this host
            self.assertEqual(buyer.new_browser("p", 0, buyer.main_exit).proxy, "socks5://127.0.0.1:1091")
            # Box only: nothing is kept back for SeedNet.
            self.assertEqual(buyer.reserve_for(box, 111.0, 115.0, BASE + "store/festive-offer/x", None), 0.0)
            args.order_mode = "firefox"
            with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), self.assertRaises(SystemExit):
                ba.BoilAutoBuyer(config, args)

    def test_chromium_account_with_one_camoufox_exit(self):
        """B (user, 2026-12-31): tw61 stays Chromium, its backup tw8525 is
        Camoufox (own _fox profiles, B's one identity, Camoufox's clicker)."""
        from watcher import fac_autobuy, fox

        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None,
                                      account="b")
            profile = str(Path(tmp) / "b_profile")
            config = {"boil_autobuy": {
                "label": "A号", "marker_file": str(Path(tmp) / "done.json"),
                "cookie_file": str(Path(tmp) / "cookies.json"), "clearance_file": str(Path(tmp) / "cl.json"),
                "proxy": "socks5://127.0.0.1:1089", "exit_name": "hk99u",
                "accounts": {"b": {
                    "label": "B号", "order_mode": "browser", "chrome_executable": "/x/chrome",
                    "account_file": str(Path(tmp) / "b.env"), "marker_file": str(Path(tmp) / "b_done.json"),
                    "cookie_file": str(Path(tmp) / "b_cookies.json"), "clearance_file": str(Path(tmp) / "b_cl.json"),
                    "trigger_dir": str(Path(tmp) / "b_triggers"), "promo_file": str(Path(tmp) / "b_promo.json"),
                    "browser_profile": profile, "browser_port": 9296,
                    "proxy": "socks5://127.0.0.1:1092", "exit_name": "tw61", "dormant": True,
                    "backup_exits": [{"name": "tw8525", "proxy": "socks5://127.0.0.1:1093",
                                      "browser": "camoufox"}]}}}}
            with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), \
                    patch.object(ba, "telegram_credentials", return_value={"token": None, "chat_id": None}):
                buyer = ba.BoilAutoBuyer(config, args)
            tw61, tw8525 = buyer.exits
            self.assertFalse(buyer.fox)
            self.assertEqual((tw61.fox, tw8525.fox), (False, True))
            chrome = buyer.new_browser(profile + "_buy", 9297, tw61)
            self.assertIsInstance(chrome, fac_autobuy.ChromeSession)
            self.assertEqual(chrome.executable, "/x/chrome")
            firefox = buyer.new_browser(profile + "_standby", 9298, tw8525)
            self.assertIsInstance(firefox, fox.FoxSession)
            self.assertEqual(firefox.profile_dir, Path(profile + "_standby_fox"))
            self.assertEqual(firefox.identity_file, Path(profile + ".fox.json"))
            self.assertEqual(firefox.proxy, "socks5://127.0.0.1:1093")
            renewal = buyer.new_browser(profile, 9296, tw8525)
            self.assertEqual(renewal.profile_dir, Path(profile + "_fox"))
            self.assertEqual(buyer.clicker(tw8525).first, fox.TurnstileClicker().first)
            self.assertEqual(buyer.clicker(tw61).first, 6.0)
            # The Camoufox standby holding the buy slot's profile still frees it.
            buyer.buy_chrome = buyer.new_browser(profile + "_buy", 9297, tw8525)
            self.assertEqual(buyer.browser_slot(standby=True), (profile + "_standby", 9298))
            buyer.standby, buyer.buy_chrome = buyer.buy_chrome, None
            self.assertEqual(buyer.browser_slot(standby=False), (profile + "_standby", 9298))
            config["boil_autobuy"]["accounts"]["b"]["backup_exits"][0]["browser"] = "firefox"
            with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), self.assertRaises(SystemExit):
                ba.BoilAutoBuyer(config, args)

    def test_camoufox_identity_is_drawn_once_and_reused(self):
        from watcher import fox

        drawn = {"executable_path": "/x/camoufox-bin", "headless": False, "env": {
            "CAMOU_CONFIG_2": 'Firefox/158.0"}', "FONTCONFIG_FILE": "/x/fonts.conf",
            "CAMOU_CONFIG_1": '{"timezone":"Asia/Taipei","navigator.userAgent":"Mozilla/5.0 (Windows NT 10.0; rv:158.0) Gecko/20100101 '}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.fox.json"
            with patch.object(fox, "new_identity", return_value=drawn) as new:
                self.assertEqual(fox.load_identity(path, "windows", "zh-TW", "Asia/Taipei"), drawn)
                self.assertEqual(fox.load_identity(path, "windows", "zh-TW", "Asia/Taipei"), drawn)
            new.assert_called_once_with("windows", "zh-TW", "Asia/Taipei")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            # A file with the whole environment in it (first version): cleaned, same fingerprint.
            leaky = dict(drawn, env=dict(drawn["env"], DISPLAY=":99", XAUTHORITY="/tmp/x", TELEGRAM_BOT_TOKEN="t"))
            path.write_text(json.dumps(leaky), "utf-8")
            self.assertEqual(fox.load_identity(path, "windows", "zh-TW", "Asia/Taipei"), drawn)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", path.read_text("utf-8"))
            self.assertEqual(fox._own_env(leaky), drawn)
        self.assertEqual(fox.user_agent(drawn), "Mozilla/5.0 (Windows NT 10.0; rv:158.0) Gecko/20100101 Firefox/158.0")
        faster = fox.with_config(drawn, **{"humanize": True, "humanize:maxTime": 0.7})
        self.assertEqual(fox._config(faster), dict(fox._config(drawn), humanize=True, **{"humanize:maxTime": 0.7}))
        self.assertEqual(fox.user_agent(faster), fox.user_agent(drawn))  # same identity
        self.assertEqual(faster["env"]["FONTCONFIG_FILE"], "/x/fonts.conf")
        self.assertEqual(sorted(k for k in faster["env"] if k.startswith("CAMOU_CONFIG_")), ["CAMOU_CONFIG_1"])

    def test_dormant_accounts_wake_one_after_another_on_an_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            buyer.cfg.update(dormant=True, wake_slot=2, wake_gap_seconds=[10, 20])
            signals = []
            buyer.presale_signal = lambda: signals.append(time.monotonic())
            delays = [buyer.wake_delay() for _ in range(50)]
            self.assertTrue(all(20 <= d <= 40 for d in delays) and len(set(delays)) > 1)
            # One window: every account draws the same gaps, so slot 2 wakes
            # one gap (10-20 s) after slot 1, never in the same second.
            for start in range(1_800_000_000, 1_800_000_000 + 200 * 37, 37):
                second = buyer.wake_delay(start)
                self.assertEqual(buyer.wake_delay(start), second)
                buyer.cfg.update(wake_slot=1)
                first = buyer.wake_delay(start)
                buyer.cfg.update(wake_slot=2)
                self.assertTrue(10 <= first <= 20 and 10 <= second - first <= 20, (first, second))
            self.assertNotEqual(buyer.wake_delay(1_800_000_000), buyer.wake_delay(1_800_003_600))
            alert = Path(tmp) / "alert.json"
            alert.write_text(json.dumps({"windows": [
                {"reason": "a", "start": 900.0, "end": 2900.0},
                {"reason": "b", "start": 500.0, "end": 1500.0},
                {"reason": "old", "start": 100.0, "end": 400.0}]}), "utf-8")
            self.assertEqual(ba.alert_start(str(alert), now=1000.0), 500.0)
            self.assertEqual(ba.alert_start(str(alert), now=2000.0), 900.0)
            self.assertIsNone(ba.alert_start(str(alert), now=3000.0))
            self.assertIsNone(ba.alert_start(str(Path(tmp) / "none.json")))
            clock = [1000.0]
            with patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(buyer, "wake_delay", return_value=25.0):
                self.assertFalse(buyer.sale_near(True))   # alert window: waits its turn
                clock[0] += 24
                self.assertFalse(buyer.sale_near(True))
                self.assertEqual(signals, [])
                clock[0] += 1
                self.assertTrue(buyer.sale_near(True))    # its turn: renew, log in ...
                self.assertTrue(buyer.sale_near(True))
                self.assertEqual(len(signals), 1)
                self.assertFalse(buyer.sale_near(False))  # window closed
                self.assertFalse(buyer.sale_near(True))   # a new window: waits again
                buyer.armed["x"] = {"public": True}
                self.assertTrue(buyer.sale_near(True))    # a link armed meanwhile: at once
                self.assertEqual(len(signals), 2)
            buyer.cfg.update(dormant=False)
            self.assertEqual(buyer.wake_delay(), 0.0)    # A is awake anyway

    def test_challenge_page_is_seen_in_any_language(self):
        self.assertTrue(ba.browser_challenge("請稍候…", BASE + "cart.php?a=view", "<html>"))
        self.assertTrue(ba.browser_challenge("Just a moment...", BASE + "cart.php", ""))
        self.assertTrue(ba.browser_challenge("", BASE + "cart.php?a=view&__cf_chl_rt_tk=abc", "<html>"))
        self.assertTrue(ba.browser_challenge("x", BASE + "cart.php", "<script>window._cf_chl_opt={}</script>"))
        # BOIL's own checkout page with a Turnstile widget is not a challenge.
        page = '<title>購物車 - BOILCLOUD</title><div id="cf-chl-widget-x"></div>' \
               '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        self.assertFalse(ba.browser_challenge("購物車 - BOILCLOUD", BASE + "cart.php?a=checkout", page))

    def test_turnstile_box_is_clicked_a_few_times_only(self):
        from watcher import fox

        frame = mock.Mock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x")
        frame.frame_element.return_value.bounding_box.return_value = {"x": 10, "y": 20, "width": 300, "height": 65}
        page = mock.Mock(frames=[mock.Mock(url=BASE + "cart.php"), frame])
        clicker = fox.TurnstileClicker(first=0, every=0, limit=2)
        for _ in range(4):
            clicker.maybe(page)
        self.assertEqual(page.mouse.click.call_count, 2)
        page.mouse.click.assert_called_with(40, 52.5)
        waiting = fox.TurnstileClicker(first=60)
        waiting.maybe(page)  # too early: the page may pass by itself
        self.assertEqual(page.mouse.click.call_count, 2)

    def test_every_account_gets_every_trigger_in_the_real_config(self):
        """A TG link or a sale card must wake every BOIL account (user,
        2026-12-15): each account's queue is in the relay's and the monitor's list."""
        import yaml

        config = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text("utf-8"))
        section = config["boil_autobuy"]
        queues = {section.get("trigger_dir") or ba.DEFAULTS["trigger_dir"]}
        queues |= {account["trigger_dir"] for account in (section.get("accounts") or {}).values()}
        self.assertEqual(len(queues), 1 + len(section.get("accounts") or {}))  # no two share a queue
        lists = []

        def walk(node):
            if isinstance(node, dict):
                value = node.get("autobuy_trigger_dir")
                if isinstance(value, list) and any("boil" in str(v) for v in value):
                    lists.append(set(value))
                for child in node.values():
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        walk(config)
        self.assertEqual(len(lists), 2)  # the TG relay and boilcloud_sale
        for found in lists:
            self.assertEqual(found, queues)

    def test_triggers_fan_out_to_every_buyer(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = str(Path(tmp) / "a"), str(Path(tmp) / "b")
            self.assertIsNotNone(post_trigger([a, b], "tg-channel", [BASE + "store/festive-offer"], "開賣"))
            first, second = take_triggers(a), take_triggers(b)
            self.assertEqual(len(first), 1)
            self.assertEqual(first, second)
            self.assertEqual(take_triggers(a), [])

    def test_seednet_card_goes_before_japan_in_one_festive_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            site_request = site.request
            page = category_html([("festive-offer", "節日特別提供")], [
                {"pid": 601, "name": "2027 羊年 SoftBank 1000Mbps VPS", "stock": 1, "region": "東京・日本",
                 "bandwidth": "動態 IP", "cycle": ("annually", "年繳")},
                {"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 1, "bandwidth": DYNAMIC,
                 "cycle": ("annually", "年繳")},
            ], current="festive-offer")

            def request(method, url, **kwargs):
                if url.endswith("store/festive-offer"):
                    site.calls.append((method, url))
                    return resp(page, BASE + "store/festive-offer")
                return site_request(method, url, **kwargs)

            buyer = self.buyer(tmp, site)
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=request)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            buyer.poll_armed()
            added = [url for _, url in site.calls if "/product-" in url]
            self.assertEqual(added[0], BASE + "store/festive-offer/product-540")

    def test_japan_annual_only_over_40_a_month_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="SoftBank 1000Mbps VPS", desc="日本 動態 IP", cycles=[("annually", "$498.00 USD 年繳")])
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("311"), ba.OrderResult.DROP)
            self.assertIn("价格不符", buyer.sent[0])
            self.assertIn("≤ $40", buyer.sent[0])

    def test_promo_code_brings_a_regular_plan_under_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            regular = [("monthly", "$38.00 USD 月繳"), ("quarterly", "$108.00 USD 季繳"), ("annually", "$428.00 USD 年繳")]
            site = FakeSite(cycles=regular, checkout=checkout_page(total="$428.00 USD", balance="$600.00 USD"),
                            promo=("BF2026", checkout_page(total="$299.60 USD", balance="$600.00 USD")))
            buyer = self.buyer(tmp, site)
            # Without a code: over $28.5 a month, not even configured.
            self.assertEqual(buyer.order("551"), ba.OrderResult.DROP)
            self.assertEqual(site.configured, [])
            self.assertIn("551", buyer.price_dropped)
            # BOIL posts a code: the miss is re-opened and the code tried.
            buyer.learn_codes(["BF2026"], "tg-channel")
            self.assertEqual(buyer.price_dropped, set())
            self.assertIn("BF2026", buyer.sent[-1])
            self.assertEqual(json.loads((Path(tmp) / "promo.json").read_text("utf-8"))[0]["code"], "BF2026")
            self.assertEqual(buyer.order("551"), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured, ["annually"])
            marker = json.loads((Path(tmp) / "done_seednet.json").read_text("utf-8"))
            self.assertIn("优惠码 BF2026", marker["plan"])

    def test_wrong_promo_code_misses_quietly_for_a_code_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            regular = [("monthly", "$38.00 USD 月繳"), ("annually", "$428.00 USD 年繳")]
            site = FakeSite(cycles=regular, checkout=checkout_page(total="$428.00 USD"), promo=("OTHER", ""))
            buyer = self.buyer(tmp, site)
            buyer.promos = [{"code": "BF2026", "at": 9e12}]
            self.assertEqual(buyer.order("551", quiet=True), ba.OrderResult.DROP)
            self.assertEqual(site.configured, ["annually", "monthly"])  # cheapest per month first
            self.assertEqual(buyer.sent, [])
            self.assertIsNone(site.posted_checkout)

    def test_regular_group_from_the_monitor_disarms_after_one_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2區 - SoftBank 1000Mbps VPS", desc="東京練馬・日本 動態 IP",
                            cycles=[("monthly", "$198.00 USD 月繳")])
            buyer = self.buyer(tmp, site)
            japan = BASE + "store/japan-shared-bandwidth"
            buyer.arm([japan], "boilcloud_sale", True, quiet=[japan])
            self.assertFalse(buyer.poll_armed())
            self.assertNotIn(japan, buyer.armed)
            self.assertEqual(buyer.sent, [])

    def test_sale_group_from_the_monitor_disarms_without_a_target_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(festive_cards=[{"pid": 553, "name": "2026年黑五盲盒", "stock": 0,
                                            "bandwidth": "隨機開出 SeedNet 動態 IP"}])
            buyer = self.buyer(tmp, site)
            festive = BASE + "store/festive-offer"
            buyer.arm([festive], "boilcloud_sale", True)
            self.assertFalse(buyer.poll_armed())
            self.assertNotIn(festive, buyer.armed)  # the monitor's 5-min read re-arms it
            # Posted on Telegram too: keeps watching (a card may still come).
            buyer.arm([festive], "boilcloud_sale", True)
            buyer.arm([festive], "tg-channel", True)
            self.assertFalse(buyer.poll_armed())
            self.assertIn(festive, buyer.armed)
            entry = buyer.armed[festive]
            self.assertGreater(entry["next"] - time.monotonic(), CFG["fast_poll_seconds"] - 5)

    def test_block_page_stops_every_request_for_an_hour(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.last_login_check = float("-inf")  # the warm-up login hits the block
            buyer.session.request = mock.Mock(return_value=resp("Attention Required! | Cloudflare", status=403))
            festive = BASE + "store/festive-offer"
            buyer.arm([festive], "tg-channel", True)
            self.assertFalse(buyer.poll_armed())  # no crash
            self.assertIn("限流", buyer.sent[0])
            self.assertGreater(buyer.blocked_until - time.monotonic(), 3500)
            calls = buyer.session.request.call_count
            # New links while blocked wait too.
            buyer.arm([BASE + "cart.php?a=add&pid=540"], "tg-channel", True)
            self.assertFalse(buyer.poll_armed())
            self.assertEqual(buyer.session.request.call_count, calls)
            self.assertTrue(all(e["next"] >= buyer.blocked_until for e in buyer.armed.values()))

    def test_proxy_is_used_for_every_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None)
            config = {"boil_autobuy": {"proxy": "socks5://127.0.0.1:1082",
                                       "marker_file": str(Path(tmp) / "done.json"),
                                       "cookie_file": str(Path(tmp) / "cookies.json"),
                                       "promo_file": str(Path(tmp) / "promo.json"),
                                       "clearance_file": str(Path(tmp) / "clearance.json")}}
            with patch.object(ba, "STATUS_DIR", str(Path(tmp) / "status")), \
                    patch.object(ba, "telegram_credentials", return_value={"token": None, "chat_id": None}):
                buyer = ba.BoilAutoBuyer(config, args)
            for session in (buyer.session, buyer.public_session):
                self.assertEqual(session.proxies["https"], "socks5h://127.0.0.1:1082")

    def test_sold_out_tg_link_is_opened_every_second_until_stock(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            site.sold_out = True
            buyer = self.buyer(tmp, site)
            link = BASE + "store/festive-offer/product-540"
            buyer.arm([link], "tg-channel", True, text="🎄 羊年 SeedNet 300M 年付 開賣")
            self.assertFalse(buyer.poll_armed())
            entry = buyer.armed[link]
            self.assertTrue(buyer.rushing(entry))
            self.assertAlmostEqual(entry["next"] - time.monotonic(), 1.0, delta=0.5)
            # The cart is looked at first (nothing in it: no empty-cart post).
            self.assertEqual(site.calls, [("GET", BASE + "cart.php?a=view"), ("GET", link)])
            # Retries: only the link itself (nothing went into the cart, so no "empty cart" page).
            site.calls.clear()
            entry["next"] = 0
            buyer.poll_armed()
            self.assertEqual(site.calls, [("GET", link)])
            # Stock is out: bought on the next try.
            site.sold_out = False
            entry["next"] = 0
            buyer.poll_armed()
            self.assertIsNotNone(site.posted_checkout)
            self.assertIn("付款成功", "".join(buyer.sent))

    def test_sold_out_tg_link_gives_up_after_the_rush(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            site.sold_out = True
            buyer = self.buyer(tmp, site)
            link = BASE + "store/festive-offer/product-540"
            buyer.arm([link], "tg-channel", True, text="SeedNet 年付")
            buyer.poll_armed()
            buyer.armed[link]["rush_until"] = time.monotonic() - 1
            buyer.armed[link]["next"] = 0
            buyer.poll_armed()
            self.assertNotIn(link, buyer.armed)
            self.assertIn("一直缺货", buyer.sent[-1])

    def test_sold_out_blind_box_link_is_not_rushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(festive_cards=[{"pid": 553, "name": "2026年黑五盲盒", "stock": 0,
                                            "bandwidth": "日本 SoftBank 動態 IP"}])
            site.sold_out = True
            buyer = self.buyer(tmp, site)
            link = BASE + "store/festive-offer/product-553"
            # The post names 日本 and HiNet, but also 盲盒 and NAT: its card decides.
            buyer.arm([link], "tg-channel", True, text="神秘盲盒 第二弹 🇯🇵 日本 Docomo 🇨🇦 Telus（NAT）")
            buyer.poll_armed()
            self.assertNotIn(link, buyer.armed)
            self.assertEqual([c.args[1] for c in buyer.public_session.request.call_args_list],
                             [BASE + "store/festive-offer"])
            self.assertEqual(buyer.sent, [])

    def test_sold_out_link_from_the_monitor_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            site.sold_out = True
            buyer = self.buyer(tmp, site)
            link = BASE + "store/festive-offer/product-540"
            buyer.arm([link], "boilcloud_sale", True)
            buyer.poll_armed()
            self.assertNotIn(link, buyer.armed)

    def test_tunnel_down_never_goes_direct_nor_resends_a_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.session.proxies = {"https": "socks5h://127.0.0.1:1082"}
            # 2026-12-26: the xray exit tw61 reset every TLS handshake.
            reset = ba.requests.ConnectionError("Connection aborted.", ConnectionResetError(104, "reset by peer"))
            buyer.session.request = mock.Mock(side_effect=reset)
            with self.assertRaises(ba.requests.ConnectionError):
                buyer.request("GET", "clientarea.php")
            for call in buyer.session.request.call_args_list:
                self.assertNotIn("proxies", call.kwargs)  # never straight from this host
            self.assertEqual(len(buyer.sent), 1)
            self.assertIn("不会改从本机直连", buyer.sent[0])
            self.assertGreater(buyer.main_exit.down_until, time.monotonic())
            # Still through the tunnel next time; the TG is not sent again.
            with self.assertRaises(ba.requests.ConnectionError):
                buyer.request("GET", "clientarea.php")
            self.assertEqual(buyer.session.request.call_count, 2)
            self.assertEqual(len(buyer.sent), 1)
            self.assertNotIn("proxies", buyer.session.request.call_args.kwargs)
            # A checkout cut off mid-way is not sent again.
            buyer.session.request = mock.Mock(side_effect=ba.requests.ConnectionError("reset by peer"))
            with self.assertRaises(ba.requests.ConnectionError):
                buyer.request("POST", "cart.php?a=checkout", data={})
            self.assertEqual(buyer.session.request.call_count, 1)

    def exits_buyer(self, tmp, site, fresh=("main", "dw", "bv")):
        """A buyer with a main exit and two backups; ``fresh`` exits hold a good clearance."""
        buyer = self.buyer(tmp, site)
        main = buyer.main_exit
        main.proxy = "socks5://127.0.0.1:1082"
        buyer.exits = [main, ba.Exit("dw", "socks5://127.0.0.1:1083", Path(tmp) / "c_dw.json"),
                       ba.Exit("bv", "socks5://127.0.0.1:1084", Path(tmp) / "c_bv.json")]
        for exit_ in buyer.exits:
            if exit_.name in fresh:
                exit_.ua, exit_.cookie, exit_.at = "UA-" + exit_.name, {"value": "clr-" + exit_.name}, time.time()
        buyer._dress(buyer.public_session, main)
        buyer.use_exit(main)
        return buyer

    @staticmethod
    def challenge(url="cart.php?a=view"):
        return resp("<title>Just a moment...</title>", BASE + url, status=403, headers={"cf-mitigated": "challenge"})

    def test_idle_challenge_is_not_a_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.session.request = mock.Mock(return_value=self.challenge())
            with self.assertRaises(ba.ChallengeError):
                buyer.empty_cart()
            self.assertTrue(buyer.main_exit.stale)
            self.assertEqual(buyer.blocked_until, float("-inf"))
            self.assertEqual(buyer.session.request.call_count, 1)  # no exit switch while idle
            self.assertIs(buyer.due_renewal(), buyer.main_exit)  # the keeper renews it

    def test_challenge_mid_buy_goes_on_through_the_next_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            seen = []

            def request(method, url, **kwargs):
                seen.append((method, url, buyer.session.proxies.get("https"), buyer.session.cookies.get("cf_clearance")))
                if buyer.exit.name in ("main", "dw") and "a=confproduct" in url:
                    return self.challenge("cart.php?a=confproduct")
                return site.request(method, url, **kwargs)

            buyer.session.request = mock.Mock(side_effect=request)
            # BOIL ties the login and the cart to the IP (2026-12-19): the step is
            # not sent again through the next exit, the order starts again there.
            for left in ("main", "dw"):
                with self.assertRaises(ba.ChallengeError):
                    buyer.order("540")
                self.assertTrue(buyer.retry_now)
                buyer.retry_now = False
                self.assertNotEqual(buyer.exit.name, left)
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)
            confs = [item for item in seen if "a=confproduct" in item[1] and item[0] == "POST"]
            # The POST went out three times: main, backup 1 (both challenged), backup 2.
            self.assertEqual([c[2] for c in confs], ["socks5h://127.0.0.1:1082", "socks5h://127.0.0.1:1083",
                                                     "socks5h://127.0.0.1:1084"])
            self.assertEqual([c[3] for c in confs], ["clr-main", "clr-dw", "clr-bv"])
            self.assertEqual(buyer.session.headers["User-Agent"], "UA-bv")
            self.assertEqual(site.configured, ["annually"])  # BOIL saw it once
            self.assertTrue(buyer.main_exit.stale and buyer.exits[1].stale)
            # Each exit its own login (cookie jar); the buy line uses bv's now.
            self.assertIs(buyer.session.cookies, buyer.exits[2].jar)
            self.assertIsNot(buyer.exits[0].jar, buyer.exits[2].jar)
            self.assertTrue(buyer.exits[0].cart_dirty)  # main's cart got the product, never emptied there
            # The next buy starts on the first good exit.
            buyer.pick_exit()
            self.assertEqual(buyer.exit.name, "bv")

    def test_challenged_checkout_is_sent_again_through_the_next_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            exits = []

            def post(url, **kwargs):
                exits.append(buyer.exit.name)
                if buyer.exit.main:
                    return self.challenge("cart.php?a=checkout")
                return site.post_checkout(url, **kwargs)

            buyer.session.post = mock.Mock(side_effect=post)
            with self.assertRaises(ba.ChallengeError):  # started again on dw (its own login and cart)
                buyer.order("540")
            self.assertEqual(buyer.exit.name, "dw")
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)
            self.assertEqual(exits, ["main", "dw"])
            self.assertEqual(site.invoices, [70, 71])  # one order

    def test_every_exit_challenged_waits_for_the_main_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site, fresh=("main",))  # backups not warm
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            answers = [self.challenge()]
            buyer.session.request = mock.Mock(
                side_effect=lambda m, u, **k: answers.pop(0) if answers else site.request(m, u, **k))
            tries = []

            def renew(exit_=None, keep=False):
                tries.append(exit_.name)
                if len(tries) < 3:
                    return False  # nonstop: tried again a few seconds later
                exit_.cookie, exit_.at, exit_.stale = {"value": "clr-new"}, time.time(), False
                buyer._dress(buyer.session, exit_)
                return True

            buyer.cfg["urgent_retry_seconds"] = 0.01
            with patch.object(buyer, "refresh_clearance", side_effect=renew):
                buyer.empty_cart()
            self.assertEqual(tries, ["main", "main", "main"])
            self.assertEqual(buyer.session.cookies.get("cf_clearance"), "clr-new")
            self.assertIn("都要过 Cloudflare 验证", buyer.sent[0])
            self.assertIn("store/festive-offer", buyer.sent[0])

    def test_endless_challenges_are_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            buyer.public_session.request = mock.Mock(return_value=self.challenge())

            def renew(exit_=None, keep=False):  # Chromium passes every time ...
                exit_.at, exit_.stale = time.time(), False
                return True

            buyer.cfg["urgent_retry_seconds"] = 0
            with patch.object(buyer, "refresh_clearance", side_effect=renew):
                with self.assertRaises(ba.ChallengeError):  # ... but HTTP never does
                    buyer.request("GET", "store/festive-offer", public=True)
            self.assertEqual(buyer.public_session.request.call_count, 2 * 3 + 3)

    def test_wait_for_the_main_exit_gives_up_and_keeps_the_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site, fresh=())
            link = BASE + "store/festive-offer/product-540"
            buyer.arm([link], "tg-channel", True, text="SeedNet 年付")
            buyer.last_login_check = 1e18
            buyer.session.request = mock.Mock(return_value=self.challenge())
            buyer.cfg["challenge_wait_minutes"] = 0.001
            with patch.object(buyer, "refresh_clearance", return_value=False):
                self.assertFalse(buyer.poll_armed())
            self.assertIn(link, buyer.armed)
            self.assertEqual(buyer.blocked_until, float("-inf"))

    def test_backup_tunnel_down_goes_to_the_next_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            buyer.use_exit(buyer.exits[1])
            refused = ba.requests.ConnectionError(SimpleNamespace(reason=ba.NewConnectionError(None, "refused")))

            def request(method, url, **kwargs):
                if buyer.exit.name == "dw":
                    raise refused
                return site.request(method, url, **kwargs)

            buyer.session.request = mock.Mock(side_effect=request)
            with self.assertRaises(ba.ChallengeError):  # bv has its own login: started again there
                buyer.request("GET", "clientarea.php")
            self.assertTrue(buyer.retry_now)
            self.assertEqual(buyer.exit.name, "bv")
            self.assertIn("logout", buyer.request("GET", "clientarea.php").text)
            self.assertFalse(buyer.exit_ok(buyer.exits[1]))

    def test_renewal_schedule(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            main, dw, bv = buyer.exits
            for exit_ in buyer.exits:
                exit_.at = time.time() - 19.5 * 60
            self.assertIsNone(buyer.due_renewal())  # under 20 min: fine; backups only near a sale
            # Normally at a random 20-26 min, a new one after each renewal.
            self.assertTrue(20 <= main.renew_after <= 26)
            main.renew_after = 21
            main.at = time.time() - 21.5 * 60
            self.assertIs(buyer.due_renewal(), main)
            main.at = time.time() - 20.5 * 60
            self.assertIsNone(buyer.due_renewal())
            buyer.near_sale = True  # near a sale: at 20 min
            self.assertIs(buyer.due_renewal(), main)
            main.at = time.time()
            self.assertIsNone(buyer.due_renewal())  # backups at 19.5 min: not yet
            dw.at = bv.at = time.time() - 21 * 60
            self.assertIs(buyer.due_renewal(), dw)
            buyer.quiet = True
            self.assertIsNone(buyer.due_renewal())
            buyer.quiet = False
            # Failures back off 2, 5, 10, 30 min; TG after the third in a row.
            with patch.object(buyer, "refresh_clearance", return_value=False):
                for minutes in (2, 5, 10, 30, 30):
                    dw.next_try = float("-inf")
                    buyer.renew(dw)
                    self.assertAlmostEqual(dw.next_try - time.monotonic(), minutes * 60, delta=2)
            self.assertEqual(sum("连续 3 次过不了" in text for text in buyer.sent), 1)
            # The main exit challenged while links are armed: again in seconds.
            main.stale = True
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            with patch.object(buyer, "refresh_clearance", return_value=False):
                buyer.renew(main)
            self.assertAlmostEqual(main.next_try - time.monotonic(), 3, delta=1)
            with patch.object(buyer, "refresh_clearance", return_value=True):
                main.next_try = float("-inf")
                buyer.renew(dw)
            self.assertIn("又能过", buyer.sent[-1])

    def test_sale_signal_renews_every_exit_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            main, dw, bv = buyer.exits
            main.at = time.time() - 12 * 60  # 18 min left: only checked
            dw.at = time.time() - 60  # a backup renewed a minute ago: renewed again all the same
            bv.cookie = None
            main.next_try = time.monotonic() + 600  # backing off after a failure
            self.assertIsNone(buyer.due_renewal())
            buyer.presale_signal()
            self.assertEqual([e.fresh for e in buyer.exits], ["check", "renew", "renew"])
            renewed = []

            def renew(exit_=None, keep=False):
                renewed.append((exit_.name, keep))
                exit_.cookie, exit_.at = {"value": "clr"}, time.time()
                return True

            buyer.near_sale = True
            with patch.object(buyer, "refresh_clearance", side_effect=renew):
                while True:
                    exit_ = buyer.due_renewal()
                    if exit_ is None:
                        break
                    buyer.renew(exit_)
            self.assertEqual(renewed, [("main", True), ("dw", False), ("bv", False)])
            # Under 15 min left: the main one is renewed too.
            main.at = time.time() - 16 * 60
            buyer.presale_signal()
            self.assertEqual(main.fresh, "renew")

    def test_a_new_alert_window_is_a_sale_signal_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.main_exit.ua, buyer.main_exit.cookie = "UA", {"value": "clr"}
            buyer.main_exit.at = time.time() - 10 * 60
            buyer.quiet_step = mock.Mock(return_value=False)
            buyer.get_ready = mock.Mock()
            buyer.keep_clearances = mock.Mock()
            ba.open_alert(buyer.cfg["alert_file"], "announce", 20, 3)
            signals = []
            loops = []

            def sleep(seconds):
                loops.append(seconds)
                if len(loops) >= 3:
                    buyer.stopping = True

            with patch.object(buyer, "presale_signal", side_effect=lambda: signals.append(1)), \
                    patch.object(ba.time, "sleep", side_effect=sleep), \
                    patch.object(buyer.switch, "startup"):
                buyer.run()
            self.assertEqual(signals, [1])  # once per window, not every loop
            self.assertTrue(buyer.near_sale)
            # No logged-in cart (or any) page while idle (user, 2026-12-10).
            self.assertEqual(site.calls, [])

    def test_dormant_buyer_sleeps_until_a_sale_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.cfg["dormant"] = True
            buyer.quiet_step = mock.Mock(return_value=False)
            buyer.keep_clearances = mock.Mock()
            buyer.refresh_clearance = mock.Mock(return_value=True)

            def check_login():
                buyer.last_login_check = time.monotonic()
                return True
            buyer.check_login = mock.Mock(side_effect=check_login)
            loops = []

            def sleep(seconds):
                loops.append(seconds)
                if len(loops) == 3:  # a while asleep, then an alert window opens
                    self.assertEqual(buyer.due_renewal(), None)  # no routine renewal, however old
                    ba.open_alert(buyer.cfg["alert_file"], "announce", 20, 3)
                if len(loops) == 4:
                    # Woken: the exit is due its sale renewal; no login before it is in.
                    self.assertIs(buyer.due_renewal(), buyer.main_exit)
                    buyer.check_login.assert_not_called()
                    buyer.main_exit.fresh = None  # (the keeper renewed it)
                if len(loops) >= 6:
                    buyer.stopping = True

            with patch.object(ba.time, "sleep", side_effect=sleep), patch.object(buyer.switch, "startup"), \
                    patch.object(buyer, "preread_invoice"):
                buyer.run()
            # Started: told on TG, nothing sent to BOIL (user, 2026-12-11).
            self.assertEqual(len(buyer.sent), 1)
            self.assertIn("休眠", buyer.sent[0])
            self.assertEqual(site.calls, [])
            buyer.refresh_clearance.assert_not_called()
            # Woken by the window: logged in once, with the clearance renewed for it.
            buyer.check_login.assert_called_once_with()
            self.assertIsNotNone(buyer.main_exit.login_at)
            self.assertTrue(buyer.near_sale)

    def test_order_steps_wait_a_random_1_to_2_s_after_each_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.cfg["order_spacing_seconds"] = [1.0, 2.0]
            buyer.cfg["configure_spacing_seconds"] = [2.0, 3.0]
            clock = [1000.0]
            gaps = []
            sent = []
            urls = []
            submitted = []

            def sleep(seconds):
                gaps.append(seconds)
                clock[0] += seconds

            def request(method, url, **kwargs):
                sent.append(clock[0])
                urls.append(url)
                clock[0] += 0.4  # the page takes 0.4 s to come back
                return site.request(method, url, **kwargs)

            def post(url, **kwargs):
                sent.append(clock[0])
                submitted.append(len(sent))
                return site.post_checkout(url, **kwargs)

            buyer.session.request = mock.Mock(side_effect=request)
            buyer.session.post = mock.Mock(side_effect=post)
            buyer.cart_dirty = False
            with patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(ba.time, "sleep", side_effect=sleep):
                self.assertEqual(buyer.order(BASE + "store/festive-offer/product-540"), ba.OrderResult.BOUGHT)
            steps = sent[:submitted[0]]
            # add, configure, cart, checkout page, invoices, submit: each 1-2 s after the last
            # page came back; the configure form 2-3 s after its page; the cart
            # right after the configure post (the page's own script goes on).
            self.assertGreaterEqual(len(steps), 6)
            for index, (before, after) in enumerate(zip(steps, steps[1:]), 1):
                low, high = ((2.0, 3.0) if "a=confproduct" in urls[index]
                             else (0.0, 0.0) if "a=confproduct" in urls[index - 1] else (1.0, 2.0))
                self.assertGreaterEqual(after - (before + 0.4), low - 1e-6)
                self.assertLessEqual(after - (before + 0.4), high + 1e-6)
            self.assertIn("a=confproduct", "".join(urls[:submitted[0]]))
            self.assertGreater(len({round(g, 3) for g in gaps}), 2)  # random, not one fixed gap

    def test_blocked_main_exit_fails_over_to_the_backup_and_comes_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            hk, b158 = buyer.exits[0], buyer.exits[1]
            buyer.exits = [hk, b158]
            buyer.cfg["exit_name"] = "main"
            block = resp("<title>Attention Required! | Cloudflare</title>", status=403)

            def request(method, url, **kwargs):
                if buyer.session.proxies.get("https") == "socks5h://127.0.0.1:1082":
                    return block
                return site.request(method, url, **kwargs)

            buyer.session.request = mock.Mock(side_effect=request)
            with self.assertRaises(ba.ChallengeError):  # dw has its own login: started again there
                buyer.request("GET", "clientarea.php")
            self.assertIn("logout", buyer.request("GET", "clientarea.php").text)
            self.assertIs(buyer.main_exit, b158)
            self.assertTrue(b158.main and not hk.main)
            self.assertEqual(buyer.public_session.proxies["https"], "socks5h://127.0.0.1:1083")
            self.assertEqual(buyer.blocked_until, float("-inf"))  # nothing stops
            self.assertIn("拦了出口 main", buyer.sent[0])
            self.assertIn("改走 dw", buyer.sent[0])
            self.assertFalse(buyer.exit_ok(hk))
            self.assertIsNot(buyer.due_renewal(), hk)
            # Back to the main one once its pause is over and no sale is near.
            buyer.go_home()
            self.assertIs(buyer.main_exit, b158)
            hk.blocked_until = float("-inf")
            buyer.near_sale = True
            buyer.go_home()
            self.assertIs(buyer.main_exit, b158)
            buyer.near_sale = False
            buyer.go_home()
            self.assertIs(buyer.main_exit, hk)
            self.assertEqual(hk.fresh, "renew")
            self.assertEqual(buyer.exits, [hk, b158])

    def test_block_on_every_exit_still_stops_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.session.request = mock.Mock(return_value=resp("Attention Required! | Cloudflare", status=403))
            for _ in range(2):  # blocked: the order starts again on the next exit
                with self.assertRaises(ba.ChallengeError):
                    buyer.request("GET", "clientarea.php")
            with self.assertRaises(ba.BlockedError):
                buyer.request("GET", "clientarea.php")
            self.assertEqual(buyer.session.request.call_count, 3)  # each exit once

    def test_main_tunnel_down_goes_through_the_backup_not_direct(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            refused = ba.requests.ConnectionError(SimpleNamespace(reason=ba.NewConnectionError(None, "refused")))

            def request(method, url, **kwargs):
                if buyer.session.proxies.get("https") == "socks5h://127.0.0.1:1082":
                    raise refused
                self.assertNotIn("proxies", kwargs)  # never straight from this host
                return site.request(method, url, **kwargs)

            buyer.session.request = mock.Mock(side_effect=request)
            with self.assertRaises(ba.ChallengeError):  # dw has its own login: started again there
                buyer.request("GET", "clientarea.php")
            self.assertIn("logout", buyer.request("GET", "clientarea.php").text)
            self.assertEqual(buyer.main_exit.name, "dw")
            self.assertIn("隧道不通", buyer.sent[0])

    def test_tunnel_down_ten_minutes_tells_once_then_says_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.home = buyer.main_exit
            down = {"socks5://127.0.0.1:1083"}
            clock = [1000.0]

            def check():
                buyer.next_tunnel_check = float("-inf")
                with patch.object(ba, "socks_up", side_effect=lambda p: p not in down), \
                        patch.object(ba.time, "monotonic", return_value=clock[0]):
                    buyer.watch_tunnels()

            check()
            clock[0] += 5 * 60
            check()
            self.assertEqual(buyer.sent, [])  # not yet 10 minutes
            buyer.quiet = True
            clock[0] += 6 * 60
            check()
            self.assertEqual(buyer.sent, [])  # quiet hours: only logged
            buyer.quiet = False
            check()
            check()
            self.assertEqual(len(buyer.sent), 1)
            self.assertIn("备用出口 dw 的隧道断了 11 分钟", buyer.sent[0])
            self.assertIn("main、bv", buyer.sent[0])
            down.clear()
            clock[0] += 60
            check()
            self.assertIn("dw 的隧道恢复了", buyer.sent[1])
            check()
            self.assertEqual(len(buyer.sent), 2)

    def test_tunnel_down_and_back_unnoticed_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.home = buyer.main_exit
            with patch.object(ba, "socks_up", return_value=False):
                buyer.watch_tunnels()
            buyer.next_tunnel_check = float("-inf")
            with patch.object(ba, "socks_up", return_value=True):
                buyer.watch_tunnels()
            self.assertEqual(buyer.sent, [])
            self.assertIsNone(buyer.main_exit.tunnel_lost)

    def test_socks_up_needs_a_socks_greeting(self):
        import socket  # noqa: PLC0415
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def answer(reply):
            conn, _ = server.accept()
            conn.recv(3)
            conn.sendall(reply)
            conn.close()

        for reply, want in ((b"\x05\x00", True), (b"HTTP", False)):
            thread = threading.Thread(target=answer, args=(reply,))
            thread.start()
            self.assertEqual(ba.socks_up("socks5://127.0.0.1:%d" % port), want)
            thread.join()
        server.close()
        self.assertFalse(ba.socks_up("socks5://127.0.0.1:%d" % port))

    def test_check_exits_reports_a_dead_tunnel_and_goes_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            buyer.exits = buyer.exits[:2]
            out = io.StringIO()
            with patch.object(ba, "socks_up", side_effect=lambda p: p.endswith(":1082")), \
                    patch.object(ba.requests.Session, "get", return_value=resp("<p>ok</p>", BASE)), \
                    patch.object(buyer, "refresh_clearance", return_value=True), \
                    patch.object(ba.time, "sleep"), contextlib.redirect_stdout(out):
                self.assertEqual(buyer.check_exits(), 1)
            self.assertIn("main: cart page over HTTP 200", out.getvalue())
            self.assertIn("dw: tunnel down", out.getvalue())

    def test_check_keeps_a_clearance_cloudflare_still_accepts(self):
        class FakeChrome:
            def __init__(self, issue, *args):
                self.jar = [{"name": "cf_clearance", "value": "other-exit", "domain": ".cloud.boil.network"}]
                self.page = mock.Mock()
                self.page.context.clear_cookies.side_effect = lambda name: self.jar.clear()
                self.page.context.add_cookies.side_effect = self.jar.extend
                self.page.context.cookies.side_effect = lambda url: list(self.jar)

                def goto(*a, **k):
                    if issue or not self.jar:  # Cloudflare wants its challenge again
                        self.jar[:] = [{"name": "cf_clearance", "value": "new", "domain": ".cloud.boil.network"}]

                self.page.goto.side_effect = goto
                self.page.title.return_value = "購物車 - BOILCLOUD"
                self.page.evaluate.return_value = "Mozilla/5.0 Chrome/148.0.0.0"

            def start(self):
                pass

            def stop(self):
                pass

        import watcher.fac_autobuy as fa
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            main = buyer.main_exit
            at = time.time() - 10 * 60
            main.ua, main.cookie, main.at = "UA", {"name": "cf_clearance", "value": "mine", "domain": ".cloud.boil.network",
                                                  "path": "/", "partitionKey": "x"}, at
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep"), \
                    patch.object(fa, "chrome_executable", return_value="chromium"):
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome(False)):
                    self.assertTrue(buyer.refresh_clearance(main, keep=True))
                self.assertEqual((main.cookie["value"], main.at), ("mine", at))  # kept, same end time
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome(True)):
                    self.assertTrue(buyer.refresh_clearance(main, keep=True))
                self.assertEqual(main.cookie["value"], "new")
                self.assertGreater(main.at, at)
                self.assertEqual(buyer.session.cookies.get("cf_clearance"), "new")

    def test_block_page_in_the_browser_fails_over(self):
        class BlockedChrome:
            def __init__(self, *args):
                self.page = mock.Mock()
                self.page.context.cookies.return_value = []
                self.page.title.return_value = "Attention Required! | Cloudflare"

            def start(self):
                pass

            def stop(self):
                pass

        import watcher.fac_autobuy as fa
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep"), \
                    patch.object(fa, "chrome_executable", return_value="chromium"), \
                    patch.object(fa, "ChromeSession", BlockedChrome):
                self.assertFalse(buyer.refresh_clearance())
            self.assertEqual(buyer.main_exit.name, "dw")
            self.assertGreater(buyer.exits[1].blocked_until, time.monotonic())

    def test_renewal_goes_through_its_own_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            started = []

            class FakeChrome:
                def __init__(self, executable, profile, port, args):
                    started.append(args)
                    self.page = mock.Mock()
                    self.page.context.cookies.return_value = [{"name": "cf_clearance", "value": "fresh"}]
                    self.page.title.return_value = "購物車 - BOILCLOUD"
                    self.page.evaluate.return_value = "Mozilla/5.0 Chrome/148.0.0.0"

                def start(self):
                    pass

                def stop(self):
                    pass

            import watcher.fac_autobuy as fa
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep"), \
                    patch.object(fa, "chrome_executable", return_value="chromium"), \
                    patch.object(fa, "ChromeSession", FakeChrome):
                self.assertTrue(buyer.refresh_clearance(buyer.exits[2]))
            body = base64.b64decode(started[0][0].split(",", 1)[1]).decode()
            self.assertIn("127.0.0.1:1084", body)
            # Saved for that exit only; the sessions on the main exit keep theirs.
            self.assertEqual(json.loads((Path(tmp) / "c_bv.json").read_text("utf-8"))["cookie"]["value"], "fresh")
            self.assertEqual(buyer.session.cookies.get("cf_clearance"), "clr-main")
            self.assertEqual(buyer.public_session.cookies.get("cf_clearance"), "clr-main")

    def test_target_card_warns_when_the_balance_cannot_pay(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            with patch.object(buyer, "balance", return_value=100.0):
                buyer.presale_started("540", "2027 羊年 SeedNet", BASE + "store/festive-offer")
            self.assertIn("余额 $100.00，不够年付上限 $342", buyer.sent[0])
            with patch.object(buyer, "balance", return_value=600.0):
                buyer.presale_started("541", "2027 羊年 SeedNet B", BASE + "store/festive-offer")
            self.assertNotIn("余额", buyer.sent[1])

    def test_japan_leaves_seednet_its_money(self):
        with tempfile.TemporaryDirectory() as tmp:
            # $468 Japan annual with $600: SeedNet ($342 cap) could no longer be paid.
            site = FakeSite(name="2區 - SoftBank 1000Mbps VPS", desc="東京練馬・日本 動態 IP",
                            cycles=[("annually", "$468.00 USD 年繳")],
                            checkout=checkout_page(total="$468.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("311"), ba.OrderResult.WAIT)
            self.assertIsNone(site.posted_checkout)
            self.assertIn("留 $342 给 SeedNet", buyer.sent[0])
            # SeedNet bought: Japan may use the balance.
            buyer.done["seednet"] = {"product": "SeedNet"}
            buyer.notified.clear()
            self.assertEqual(buyer.order("311"), ba.OrderResult.BOUGHT)

    def test_renewal_drops_the_old_cookie_and_needs_a_passed_page(self):
        class FakeChrome:
            def __init__(self, titles, *args):
                self.jar = [{"name": "cf_clearance", "value": "old", "domain": ".cloud.boil.network"}]
                self.titles = titles
                self.page = mock.Mock()
                self.page.context.clear_cookies.side_effect = lambda name: self.jar.clear()
                self.page.context.cookies.side_effect = lambda url: list(self.jar)
                self.page.goto.side_effect = lambda *a, **k: self.jar.append(
                    {"name": "cf_clearance", "value": "new", "domain": ".cloud.boil.network"}) if titles else None
                self.page.title.side_effect = lambda: titles.pop(0) if titles else "Just a moment..."
                self.page.evaluate.return_value = "Mozilla/5.0 Chrome/148.0.0.0"

            def start(self):
                pass

            def stop(self):
                pass

        import watcher.fac_autobuy as fa
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            buyer.cfg["clearance_timeout_seconds"] = 3
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep"), \
                    patch.object(fa, "chrome_executable", return_value="chromium"):
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome(["Just a moment...", "購物車 - BOILCLOUD"])):
                    self.assertTrue(buyer.refresh_clearance())
                self.assertEqual(buyer.session.cookies.get("cf_clearance"), "new")
                # The challenge never cleared: the old cookie is not taken as new.
                buyer.cfg["clearance_timeout_seconds"] = 0.05
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome([])):
                    self.assertFalse(buyer.refresh_clearance())
                self.assertEqual(buyer.session.cookies.get("cf_clearance"), "new")

    def test_renewal_gives_up_sooner_while_links_are_armed(self):
        import watcher.fac_autobuy as fa

        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            gotos = []

            class StuckChrome:  # Cloudflare never lets it through
                def __init__(self, *args):
                    self.page = mock.Mock()
                    self.page.context.cookies.return_value = []
                    self.page.title.return_value = "Just a moment..."
                    self.page.goto.side_effect = lambda *a, **k: gotos.append(k["timeout"])

                def start(self):
                    pass

                def stop(self):
                    pass

            clock = [0.0]

            def sleep(seconds):
                clock[0] += seconds
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep", side_effect=sleep), \
                    patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(fa, "chrome_executable", return_value="chromium"), \
                    patch.object(fa, "ChromeSession", StuckChrome):
                self.assertFalse(buyer.refresh_clearance())
                self.assertAlmostEqual(clock[0], 60, delta=1)  # idle: up to 60 s
                buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
                clock[0] = 0.0
                self.assertFalse(buyer.refresh_clearance())
                self.assertAlmostEqual(clock[0], 11, delta=1)  # buying: 11 s, then a fresh try
            self.assertEqual(gotos, [40000, 11000])

    def test_stuck_renewal_clicks_the_box_reloads_once_and_keeps_the_page(self):
        import watcher.fac_autobuy as fa

        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            pages = []

            class StuckChrome:  # stops at "Verify you are human"
                def __init__(self, *args):
                    self.page = mock.Mock()
                    self.page.context.cookies.return_value = []
                    self.page.title.return_value = "Just a moment..."
                    self.page.content.return_value = "<title>Just a moment...</title>"
                    box = mock.Mock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x")
                    box.frame_element.return_value.bounding_box.return_value = {"x": 100, "y": 200, "width": 300, "height": 65}
                    self.page.frames = [box]
                    pages.append(self.page)

                def start(self):
                    pass

                def stop(self):
                    pass

            clock = [0.0]
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), \
                    patch.object(ba.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(fa, "chrome_executable", return_value="chromium"), \
                    patch.object(fa, "ChromeSession", StuckChrome):
                self.assertFalse(buyer.refresh_clearance())
                # Plain Chromium glides the mouse to the box before each click.
                self.assertGreaterEqual(pages[0].mouse.click.call_count, 2)
                self.assertTrue(pages[0].mouse.move.called)
                self.assertEqual(pages[0].reload.call_count, 1)
                saved = sorted(p.name for p in (Path(tmp) / "debug").glob("*.html"))
                self.assertEqual(len(saved), 2)  # before the reload, and when given up
                self.assertTrue(saved[0].endswith("renew-main.html") or saved[1].endswith("renew-main.html"))
                # Links armed: the short urgent try has no reload (a new browser follows).
                buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
                self.assertFalse(buyer.refresh_clearance())
                self.assertEqual(pages[1].reload.call_count, 0)

    def test_renewal_notes_the_ip_cloudflare_saw_and_the_wrong_family(self):
        import watcher.fac_autobuy as fa

        class FakeChrome:
            def __init__(self, ip, *args):
                self.page = mock.Mock()
                self.page.context.cookies.return_value = [{"name": "cf_clearance", "value": "fresh"}]
                self.page.title.return_value = "購物車 - BOILCLOUD"
                self.page.evaluate.side_effect = lambda js: (
                    "fl=1\nip=%s\nts=1\n" % ip if "cdn-cgi/trace" in js else "Mozilla/5.0 Chrome/148.0.0.0")

            def start(self):
                pass

            def stop(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            with patch.dict(ba.os.environ, {"DISPLAY": ":99"}), patch.object(ba.time, "sleep"), \
                    patch.object(fa, "chrome_executable", return_value="chromium"):
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome("42.2.135.41")):
                    self.assertTrue(buyer.refresh_clearance())
                self.assertEqual(buyer.main_exit.ip, "42.2.135.41")
                self.assertEqual(buyer.sent, [])
                with patch.object(fa, "ChromeSession", lambda *a: FakeChrome("2404:c804::41")):
                    self.assertTrue(buyer.refresh_clearance())
                    self.assertTrue(buyer.refresh_clearance())
            self.assertEqual(len(buyer.sent), 1)  # told once
            self.assertIn("走的是 IPv6", buyer.sent[0])
            self.assertIn("应该走 IPv4", buyer.sent[0])

    def test_ipv6_last_resort_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            v6 = ba.Exit("hk99u-v6", "socks5://127.0.0.1:1189", Path(tmp) / "c_v6.json", family="ipv6", via="main")
            buyer.exits.append(v6)
            page = mock.Mock()
            page.evaluate.return_value = "ip=2404:c804::41\n"
            buyer.note_browser_ip(v6, page)
            self.assertEqual((v6.ip, buyer.sent), ("2404:c804::41", []))  # IPv6 is what it is for
            buyer.note_browser_ip(buyer.main_exit, page)
            self.assertIn("走的是 IPv6", buyer.sent[0])
            # The relay's own port answers, but the tunnel it rides on is down: so is it.
            up = lambda proxy: not proxy.endswith(":1082")
            with patch.object(ba, "socks_up", side_effect=up):
                buyer.watch_tunnels()
            self.assertGreater(v6.down_until, time.monotonic())
            self.assertFalse(buyer.exit_ok(v6))

    def test_fresh_clearance_challenged_compares_browser_and_http_ip(self):
        class Inline:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            main = buyer.main_exit
            main.ip = "42.2.135.41"
            http = mock.MagicMock()
            http.get.return_value = resp("fl=1\nip=2404:c804::41\n")
            buyer.session.request = mock.Mock(return_value=self.challenge())
            with patch.object(ba.threading, "Thread", Inline), patch.object(buyer, "_new_session", return_value=http):
                with self.assertRaises(ba.ChallengeError):
                    buyer.request("GET", "cart.php?a=view")
            self.assertIn("IPv4 和 IPv6 混用", buyer.sent[0])
            self.assertIn("42.2.135.41", buyer.sent[0])
            # Same IP from both: nothing to tell; an old clearance: not compared.
            buyer.sent.clear()
            main.stale, http.get.return_value = False, resp("ip=42.2.135.41\n")
            with patch.object(ba.threading, "Thread", Inline), patch.object(buyer, "_new_session", return_value=http):
                with self.assertRaises(ba.ChallengeError):
                    buyer.request("GET", "cart.php?a=view")
                main.stale, main.at = False, time.time() - 20 * 60
                with self.assertRaises(ba.ChallengeError):
                    buyer.request("GET", "cart.php?a=view")
            self.assertEqual(buyer.sent, [])
            self.assertEqual(http.get.call_count, 2)

    def test_buy_browser_reloads_only_a_page_it_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            clock = [0.0]
            with patch.object(ba.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]):
                for reload_ok, reloads in ((True, 1), (False, 0)):
                    chrome = mock.Mock()
                    chrome.page.title.return_value = "Just a moment..."
                    chrome.page.content.return_value = "<title>Just a moment...</title>"
                    chrome.page.url = BASE + "cart.php?a=view"
                    chrome.page.frames = []
                    chrome.page.context.cookies.return_value = []
                    buyer.buy_chrome = chrome
                    with self.assertRaises(ba.ChallengeError):
                        buyer._bpage(reload_ok=reload_ok)
                    # A form post's answer (checkout) is never reloaded: it could be sent again.
                    self.assertEqual(chrome.page.reload.call_count, reloads)
            self.assertEqual(len(list((Path(tmp) / "debug").glob("*.html"))), 3)

    def test_invoice_and_service_status(self):
        self.assertEqual(ba.invoice_status(invoice_page("已退款")), "Refunded")
        self.assertEqual(ba.invoice_status(invoice_page("Cancelled")), "Cancelled")
        self.assertEqual(ba.invoice_status(invoice_page("未付款")), "Unpaid")
        self.assertEqual(ba.invoice_status(invoice_page("已付款")), "Paid")
        rows = ba.service_rows(services_page([(4048, "active", "馬年專輯"), (4099, "terminated", "勞動777")]))
        self.assertEqual([(sid, status) for sid, status, _ in rows], [(4048, "active"), (4099, "terminated")])

    def test_pac_sends_only_boil_and_the_challenge_host_through_the_tunnel(self):
        url = ba.pac_script(["cloud.boil.network", "challenges.cloudflare.com"], "socks5://127.0.0.1:1082")
        body = base64.b64decode(url.split(",", 1)[1]).decode()
        self.assertIn('host == "cloud.boil.network" || host == "challenges.cloudflare.com"', body)
        self.assertIn('"SOCKS5 127.0.0.1:1082"', body)
        self.assertIn('return "DIRECT"', body)
        self.assertTrue(ba.cf_challenge(resp("x", headers={"cf-mitigated": "challenge"})))
        self.assertFalse(ba.cf_challenge(resp("<title>Attention Required! | Cloudflare</title>", status=403)))

    def test_hidden_group_is_never_opened_logged_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            buyer.arm([BASE + "store/festive-offer"], "boilcloud_sale", False)
            self.assertFalse(buyer.poll_armed())
            self.assertEqual(buyer.session.request.call_count, 0)
            self.assertEqual(
                [call.args[1] for call in buyer.public_session.request.call_args_list],
                [CFG["menu_url"]],
            )
            entry = buyer.armed[BASE + "store/festive-offer"]
            self.assertFalse(entry["public"])
            self.assertGreater(entry["next"], entry["since"] + 100)
            # A TG post makes it public at once.
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            self.assertTrue(buyer.armed[BASE + "store/festive-offer"]["public"])

    def test_over_budget_notifies_once_and_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(checkout=checkout_page(total="$388.12 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.DROP)
            self.assertIsNone(site.posted_checkout)
            self.assertIn("价格不符", buyer.sent[0])
            self.assertIn("折合每月 $32.34", buyer.sent[0])
            self.assertIn("540", buyer.price_dropped)
            buyer.order("540")
            self.assertEqual(len(buyer.sent), 1)
            self.assertEqual(site.calls[-1], ("POST", BASE + "cart.php?a=empty"))

    def test_plan_with_several_cycles_buys_the_cheapest_per_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("monthly", "$28.00 USD 月繳"), ("annually", "$288.00 USD 年繳")],
                            checkout=checkout_page(total="$288.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured, ["annually"])

    def test_plan_with_several_cycles_all_over_the_cap_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("monthly", "$38.00 USD 月繳"), ("annually", "$428.00 USD 年繳")])
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.DROP)
            self.assertIsNone(site.posted_checkout)
            self.assertIn("多周期", buyer.sent[0])
            self.assertIn("折合每月 $35.67", buyer.sent[0])
            self.assertNotIn(("GET", BASE + "cart.php?a=checkout"), site.calls)

    def test_annual_price_over_75_percent_outside_a_sale_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("annually", "$348.00 USD 年繳")])
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.DROP)
            self.assertIn("只有年付", buyer.sent[0])
            self.assertIn("$348.00 USD 年繳，折合每月 $29.00", buyer.sent[0])
            self.assertIn("≤ $28.5（300M 正价约 $38/月 的 75%）", buyer.sent[0])
            self.assertIsNone(site.posted_checkout)

    def test_bigger_bandwidth_is_held_to_75_percent_of_its_scaled_regular_price(self):
        # User, 2026-12-20: <= 75% of the regular price for the bandwidth; a
        # 500M SeedNet (no regular one) is scaled from 300M $38 -> ~$63.3 -> $47.5.
        seednet = ba.DEFAULTS["targets"][0]
        self.assertEqual(ba.bandwidth_mbps("SeedNet 500Mbps VPS"), 500.0)
        self.assertEqual(ba.bandwidth_mbps("SeedNet 1 Gbps"), 1000.0)
        self.assertEqual(ba.bandwidth_mbps("2027 羊年 SeedNet 500M 專輯"), 500.0)
        self.assertIsNone(ba.bandwidth_mbps("SeedNet VPS 2核 | 2G 內存 37.5 MB/s"))
        self.assertEqual(ba.bandwidth_mbps("SeedNet VPS", "台灣 300Mbps 共享頻寬"), 300.0)
        self.assertEqual(ba.priced_target(seednet, "SeedNet 300Mbps VPS", "")["any_cycle_month"], 28.5)
        self.assertEqual(ba.priced_target(seednet, "SeedNet 500Mbps VPS", "")["any_cycle_month"], 47.5)
        self.assertEqual(ba.priced_target(seednet, "SeedNet VPS", "")["any_cycle_month"], 28.5)  # unknown: 300M
        link = BASE + "store/taiwan-home-broadband/product-540"
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="SeedNet 500Mbps VPS", desc="台灣 500Mbps SeedNet 動態 PPPoE IP",
                            cycles=[("monthly", "$47.50 USD 月繳"), ("annually", "$540.00 USD 年繳")],
                            checkout=checkout_page(total="$540.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order(link), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured, ["annually"])  # $45 a month beats $47.50
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="SeedNet 500Mbps VPS", desc="台灣 500Mbps SeedNet 動態 PPPoE IP",
                            cycles=[("monthly", "$48.00 USD 月繳"), ("annually", "$576.00 USD 年繳")])
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order(link), ba.OrderResult.DROP)
            self.assertIn("500M 正价约 $63.33/月 的 75%", buyer.sent[0])

    def test_sale_words_in_the_post_or_the_product_make_it_a_sale(self):
        link = BASE + "store/taiwan-home-broadband/product-540"
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("annually", "$588.00 USD 年繳")],
                            checkout=checkout_page(total="$588.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            buyer.arm([link], "tg-channel", True, text="🎄 跨年限定 SeedNet 500M 年付，開賣！")
            buyer.poll_armed()
            self.assertIn("seednet", buyer.done)
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2027 羊年專輯 SeedNet 300Mbps", desc="每人限購一份 動態 PPPoE IP",
                            cycles=[("annually", "$588.00 USD 年繳")],
                            checkout=checkout_page(total="$588.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order(link), ba.OrderResult.BOUGHT)
        with tempfile.TemporaryDirectory() as tmp:
            # A regular restock post: no sale word -> 75% of the regular price.
            site = FakeSite(cycles=[("annually", "$588.00 USD 年繳")])
            buyer = self.buyer(tmp, site)
            buyer.arm([link], "tg-channel", True, text="SeedNet 300M 補貨，優惠碼另行公布")
            buyer.poll_armed()
            self.assertNotIn("seednet", buyer.done)
            self.assertIsNone(site.posted_checkout)

    def test_smaller_bandwidth_card_is_tried_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            site_request = site.request
            page = category_html([("festive-offer", "節日特別提供")], [
                {"pid": 560, "name": "2027 羊年 SeedNet 500Mbps VPS", "stock": 1, "bandwidth": DYNAMIC,
                 "cycle": ("annually", "年繳")},
                {"pid": 561, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 1, "bandwidth": DYNAMIC,
                 "cycle": ("annually", "年繳")},
            ], current="festive-offer")

            def request(method, url, **kwargs):
                if url.endswith("store/festive-offer"):
                    site.calls.append((method, url))
                    return resp(page, BASE + "store/festive-offer")
                return site_request(method, url, **kwargs)

            buyer = self.buyer(tmp, site)
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=request)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            buyer.poll_armed()
            added = [url for _, url in site.calls if "/product-" in url]
            self.assertEqual(added[0], BASE + "store/festive-offer/product-561")

    def test_sale_annual_only_seednet_is_bought_at_any_price_the_balance_pays(self):
        # User, 2026-12-20: a festive annual-only SeedNet, whatever it costs;
        # max_total ($480) doesn't hold it, only the balance does.
        link = BASE + "store/festive-offer/product-540"
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("annually", "$588.00 USD 年繳")],
                            checkout=checkout_page(total="$588.00 USD", balance="$500.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order(link), ba.OrderResult.WAIT)  # can't pay: no order, stays armed
            self.assertIsNone(site.posted_checkout)
            self.assertIn("余额不够全额付款", buyer.sent[0])
            site.checkout = checkout_page(total="$588.00 USD", balance="$600.00 USD")
            self.assertEqual(buyer.order(link), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured[-1], "annually")
            self.assertIn("seednet", buyer.done)
            self.assertIn("付款后余额约 $12.00，下次活动前记得充值", buyer.sent[-2])

    def test_sale_rule_needs_the_sale_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("annually", "$588.00 USD 年繳")],
                            checkout=checkout_page(total="$588.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertTrue(buyer.in_sale_group("1", BASE + "store/festive-offer"))
            self.assertTrue(buyer.in_sale_group(BASE + "index.php?rp=/store/festive-offer/x", None))
            self.assertFalse(buyer.in_sale_group(BASE + "store/taiwan-home-broadband/product-540", None))
            self.assertFalse(buyer.in_sale_group("540", None))
            # A regular group or a bare PID: the $30 cap.
            self.assertEqual(buyer.order(BASE + "store/taiwan-home-broadband/product-540"), ba.OrderResult.DROP)
            self.assertIsNone(site.posted_checkout)

    def test_sale_with_several_cycles_keeps_the_30_cap(self):
        link = BASE + "store/festive-offer/product-540"
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("quarterly", "$120.00 USD 季繳"), ("annually", "$588.00 USD 年繳")],
                            checkout=checkout_page(total="$588.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order(link), ba.OrderResult.DROP)
            self.assertIn("多周期", buyer.sent[0])
            self.assertIsNone(site.posted_checkout)

    def test_usa_static_quarterly_is_bought_but_not_nat(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="1區 - 靜態 ATT 500Mbps VPS", desc="加州・美國 靜態IPv4・動態IPv6",
                            cycles=[("monthly", "$29.00 USD 月繳"), ("quarterly", "$105.00 USD 季繳")],
                            checkout=checkout_page(total="$105.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            buyer.done["seednet"] = {"product": "SeedNet"}
            self.assertEqual(buyer.order("320"), ba.OrderResult.BOUGHT)
            self.assertEqual(site.configured, ["quarterly"])
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="1區NAT - ATT 500Mbps VPS", desc="加州・美國 靜態 IP",
                            cycles=[("quarterly", "$105.00 USD 季繳")])
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("321"), ba.OrderResult.DROP)
            self.assertIsNone(site.posted_checkout)

    def test_account_b_goes_for_japan_usa_first_in_the_real_config(self):
        import yaml

        config = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text("utf-8"))
        section = config["boil_autobuy"]
        self.assertEqual([t["key"] for t in section["targets"]], ["seednet", "jpus", "luckybox"])
        b = section["accounts"]["b"]["targets"]
        self.assertEqual([t["key"] for t in b], ["jpus", "seednet", "luckybox"])
        # First choice keeps nothing back for the other; same rules as A otherwise.
        self.assertFalse(b[0].get("need_balance") or b[1].get("need_balance"))
        rules = lambda t: {k: v for k, v in t.items() if k != "need_balance"}  # noqa: E731
        self.assertEqual([rules(t) for t in b[:2]], [rules(section["targets"][1]), rules(section["targets"][0])])
        self.assertEqual(b[2], section["targets"][2])
        # B's festive group: the Japan card is opened before SeedNet; with
        # Japan bought, SeedNet keeps nothing back for it and is bought next.
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(name="2027 羊年 SoftBank 1000Mbps VPS", desc="東京・日本 動態 IP",
                            cycles=[("annually", "$420.00 USD 年繳")],
                            checkout=checkout_page(total="$420.00 USD", balance="$900.00 USD"))
            site_request = site.request
            page = category_html([("festive-offer", "節日特別提供")], [
                {"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 1, "bandwidth": DYNAMIC,
                 "cycle": ("annually", "年繳")},
                {"pid": 601, "name": "2027 羊年 SoftBank 1000Mbps VPS", "stock": 1, "region": "東京・日本",
                 "bandwidth": "動態 IP", "cycle": ("annually", "年繳")},
            ], current="festive-offer")

            def request(method, url, **kwargs):
                if url.endswith("store/festive-offer"):
                    site.calls.append((method, url))
                    return resp(page, BASE + "store/festive-offer")
                return site_request(method, url, **kwargs)

            buyer = self.buyer(tmp, site)
            buyer.targets = buyer.cfg["targets"] = b
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=request)
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            buyer.poll_armed()
            added = [url for _, url in site.calls if "/product-" in url]
            self.assertEqual(added[0], BASE + "store/festive-offer/product-601")
            self.assertIn("jpus", buyer.done)

    def test_seednet_without_dynamic_is_not_bought(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(desc="遠傳 SeedNet 寬頻")
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.DROP)
            self.assertIsNone(site.posted_checkout)

    def test_annual_only_at_the_cap_is_bought(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(cycles=[("annually", "$342.00 USD 年繳")], checkout=checkout_page(total="$342.00 USD", balance="$600.00 USD"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)

    def test_tg_product_link_without_pid_is_ordered(self):
        # BOIL's store product links redirect straight to confproduct&i=0.
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            link = BASE + "store/taiwan-home-broadband/2027-seednet"
            buyer.arm([link], "tg-channel", True)
            buyer.poll_armed()
            self.assertIn(("GET", link), site.calls)
            self.assertIsNotNone(site.posted_checkout)

    def test_logged_out_checkout_is_never_submitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(checkout=checkout_page(custtype="new"))
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.WAIT)
            self.assertIsNone(site.posted_checkout)

    def test_dry_run_stops_before_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540", mode="dry"), ba.OrderResult.WAIT)
            self.assertIsNone(site.posted_checkout)
            self.assertFalse((Path(tmp) / "done.json").exists())

    def test_unpaid_order_counts_only_once_paid(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(invoice_status="Unpaid")
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.WAIT)
            self.assertIn("还没付款成功", buyer.sent[0])
            self.assertIn("viewinvoice.php?id=71", buyer.sent[0])
            self.assertIn("请马上手动付款", buyer.sent[-1])
            self.assertNotIn("seednet", buyer.done)
            self.assertFalse((Path(tmp) / "done_seednet.json").exists())
            # No second order while this invoice is being paid.
            checkouts = site.calls.count(("POST", BASE + "cart.php?a=checkout"))
            self.assertEqual(buyer.order("540"), ba.OrderResult.WAIT)
            self.assertEqual(site.calls.count(("POST", BASE + "cart.php?a=checkout")), checkouts)
            # Paid on a retry: now it counts (and is checked again later).
            site.invoice_status = "Paid"
            buyer.followups[0]["next"] = 0
            buyer.run_followups()
            self.assertEqual(buyer.done["seednet"]["state"], "paid")
            self.assertIn("付款成功", "".join(buyer.sent))
            self.assertEqual([f["kind"] for f in buyer.followups], ["confirm"])

    def test_unpaid_invoice_is_given_up_after_the_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(invoice_status="Unpaid")
            buyer = self.buyer(tmp, site)
            buyer.order("540")
            buyer.followups[0]["next"] = 0
            buyer.followups[0]["until"] = 0
            buyer.run_followups()
            self.assertEqual(buyer.followups, [])
            self.assertEqual(buyer.pay_hold, {})
            self.assertIn("放弃这张账单", buyer.sent[-1])

    def test_paid_order_is_confirmed_when_the_machine_is_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)
            site.services = [(838, "active", "蛇年專輯 HiNet 120Mbps VPS"),
                             (5001, "pending", "2027 羊年 SeedNet 300Mbps VPS")]
            buyer.followups[0]["next"] = 0
            buyer.run_followups()
            self.assertEqual(buyer.done["seednet"]["service_id"], 5001)
            self.assertEqual(len(buyer.followups), 1)  # still pending: checked again later
            site.services[1] = (5001, "active", "2027 羊年 SeedNet 300Mbps VPS")
            buyer.followups[0]["next"] = 0
            buyer.run_followups()
            self.assertEqual(buyer.followups, [])
            self.assertIn("开通了", buyer.sent[-1])
            marker = json.loads((Path(tmp) / "done_seednet.json").read_text("utf-8"))
            self.assertEqual(marker["state"], "active")

    def test_refunded_order_is_not_bought_and_the_buyer_goes_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "done_jpus.json").write_text(json.dumps({"product": "JP", "invoice": "60"}), "utf-8")
            site = FakeSite()
            buyer = self.buyer(tmp, site)
            self.assertEqual(buyer.order("540"), ba.OrderResult.BOUGHT)
            self.assertTrue(buyer.switch.control.paused())  # both kinds "bought"
            site.invoice_status = "Refunded"
            buyer.followups[0]["next"] = 0
            buyer.run_followups()
            self.assertNotIn("seednet", buyer.done)
            self.assertFalse((Path(tmp) / "done_seednet.json").exists())
            self.assertEqual(len(list(Path(tmp).glob("done_seednet-lost-*.json"))), 1)
            self.assertFalse(buyer.switch.control.paused())  # back to buying
            self.assertIn("没抢到", buyer.sent[-1])

    def test_paid_orders_are_checked_again_after_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "done_seednet.json").write_text(json.dumps(
                {"product": "SeedNet", "invoice": "71", "state": "paid", "check_at": [time.time() + 600],
                 "invoice_url": BASE + "viewinvoice.php?id=71"}), "utf-8")
            buyer = self.buyer(tmp, FakeSite())
            self.assertEqual([(f["kind"], f["key"]) for f in buyer.followups], [("confirm", "seednet")])

    def test_out_of_stock_keeps_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite(add_url=BASE + "cart.php?a=add&pid=540")
            site_request = site.request

            def request(method, url, **kwargs):
                if "a=add&pid=" in url:
                    site.calls.append((method, url))
                    return resp("<p>缺貨</p>", BASE + "cart.php?a=add&pid=540")
                return site_request(method, url, **kwargs)

            buyer = self.buyer(tmp, site)
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=request)
            self.assertEqual(buyer.order("540"), ba.OrderResult.WAIT)

    def festive(self, site, cards):
        """Serve festive-offer with ``cards`` (a list the test may change)."""
        site_request = site.request

        def request(method, url, **kwargs):
            if url.endswith("store/festive-offer"):
                site.calls.append((method, url))
                page = category_html([("festive-offer", "節日特別提供")], cards, current="festive-offer")
                return resp(page, BASE + "store/festive-offer")
            return site_request(method, url, **kwargs)

        return request

    def test_target_card_without_stock_starts_hourly_bursts(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            cards = [{"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 0, "bandwidth": DYNAMIC,
                      "cycle": ("annually", "年繳")}]
            buyer = self.buyer(tmp, site)
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=self.festive(site, cards))
            url = BASE + "store/festive-offer"
            buyer.arm([url], "boilcloud_sale", True)
            with patch.object(buyer, "burst_now", return_value=(False, 40.0)):
                buyer.poll_armed()
                self.assertTrue(buyer.bursting(url))
                self.assertIn("还没放货", buyer.sent[0])
                # The TG relay pulls the channel for a while too.
                self.assertIn(ba.alert_every(str(Path(tmp) / "alert.json")), (2.0, 5.0))
                self.assertIsNone(site.posted_checkout)
                # Outside a window: back no later than the window opens.
                self.assertAlmostEqual(buyer.armed[url]["next"] - time.monotonic(), 20.0, delta=1)
                self.assertEqual(buyer.interval_for(buyer.armed[url], url), 20.0)
                buyer.armed[url]["since"] -= 3600  # past the fast minutes: 60 s, cut to 40
                self.assertEqual(buyer.interval_for(buyer.armed[url], url), 40.0)
            with patch.object(buyer, "burst_now", return_value=(True, 0.0)):
                self.assertEqual(buyer.interval_for(buyer.armed[url], url), 3.0)
                # The hour: stock is out. The burst warm-up already read the invoices.
                cards[0]["stock"] = 2
                buyer.armed[url]["next"] = 0
                site.calls.clear()
                buyer.poll_armed()
            self.assertIsNotNone(site.posted_checkout)
            submit = site.calls.index(("POST", BASE + "cart.php?a=checkout"))
            invoice_reads = [i for i, (_, u) in enumerate(site.calls[:submit]) if "action=invoices" in u]
            # Read once by the warm-up, before the group page; not again right before checkout.
            self.assertEqual(len(invoice_reads), 1)
            self.assertLess(invoice_reads[0], site.calls.index(("GET", url)))
            self.assertEqual(json.loads((Path(tmp) / "done_seednet.json").read_text("utf-8"))["invoice"], "71")
            self.assertLessEqual(len(buyer.sent), 4)  # told about the wait once
            self.assertEqual(sum("还没放货" in text for text in buyer.sent), 1)

    def test_blind_box_without_stock_starts_no_bursts(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            cards = [{"pid": 553, "name": "2026年黑五盲盒", "stock": 0, "region": "香港：",
                      "bandwidth": "日本： SoftBank 1G獨享 月付 美國： ATT 500M 季付"}]
            buyer = self.buyer(tmp, site)
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=self.festive(site, cards))
            url = BASE + "store/festive-offer"
            buyer.arm([url], "boilcloud_sale", True)
            buyer.poll_armed()
            self.assertFalse(buyer.bursting(url))
            self.assertEqual(buyer.sent, [])

    def test_tg_group_link_with_a_waiting_target_card_is_read_every_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            cards = [{"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 0, "bandwidth": DYNAMIC,
                      "cycle": ("annually", "年繳")}]
            buyer = self.buyer(tmp, site)
            buyer.cfg["bursts"] = False
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=self.festive(site, cards))
            url = BASE + "store/festive-offer"
            buyer.arm([url], "tg-channel", True, text="羊年 SeedNet 開賣")
            buyer.poll_armed()
            entry = buyer.armed[url]
            self.assertTrue(buyer.rushing(entry))
            self.assertAlmostEqual(entry["next"] - time.monotonic(), 1.0, delta=0.5)
            self.assertNotIn("整点", "".join(buyer.sent))
            self.assertFalse(buyer.bursting(url))
            # Read at 1 s spacing while rushing.
            with patch.object(buyer, "request", wraps=buyer.request) as request:
                entry["next"] = 0
                buyer.poll_armed()
            self.assertEqual(request.call_args_list[0].kwargs["spacing"], 1.0)
            # After the rush: kept armed at the usual pace, told once.
            entry["rush_until"] = time.monotonic() - 1
            for _ in range(2):
                entry["next"] = 0
                buyer.poll_armed()
            self.assertIn(url, buyer.armed)
            self.assertEqual(sum("一直没货" in text for text in buyer.sent), 1)
            self.assertAlmostEqual(entry["next"] - time.monotonic(), 20.0, delta=1)
            # A new TG post: looked at now, and rushed again.
            entry["next"] = time.monotonic() + 300
            buyer.arm([url], "tg-channel", True, text="補貨")
            self.assertLessEqual(entry["next"], time.monotonic())
            self.assertNotIn("rush_until", entry)
            # Stock: bought.
            cards[0]["stock"] = 2
            buyer.poll_armed()
            self.assertIsNotNone(site.posted_checkout)

    def test_monitor_armed_group_with_a_waiting_card_is_not_rushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            cards = [{"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 0, "bandwidth": DYNAMIC,
                      "cycle": ("annually", "年繳")}]
            buyer = self.buyer(tmp, site)
            buyer.cfg["bursts"] = False
            buyer.session.request = buyer.public_session.request = mock.Mock(side_effect=self.festive(site, cards))
            url = BASE + "store/festive-offer"
            buyer.arm([url], "boilcloud_sale", True)
            buyer.poll_armed()
            self.assertIn(url, buyer.armed)
            self.assertFalse(buyer.rushing(buyer.armed[url]))
            self.assertIn("等 BOIL 的 TG 帖子", buyer.sent[0])

    def test_bursts_stop_after_the_max_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.buyer(tmp, FakeSite())
            url = BASE + "store/festive-offer"
            buyer.presale = {url: ["540"]}
            buyer.presale_seen = {"540": time.time() - 37 * 3600}
            self.assertFalse(buyer.bursting(url))
            buyer.presale_seen = {"540": time.time() - 3600}
            self.assertTrue(buyer.bursting(url))


    # -- ready exits, one login per exit, the standby browser (user, 2026-12-19) --
    def v6_exits(self, buyer, tmp):
        v6 = [ba.Exit(name, "socks5://127.0.0.1:%d" % port, Path(tmp) / ("c_%s.json" % name), family="ipv6", via=via)
              for name, port, via in (("main-v6", 1189, "main"), ("dw-v6", 1190, "dw"), ("bv-v6", 1191, "bv"))]
        buyer.exits += v6
        return v6

    def test_three_ready_exits_and_ipv6_steps_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.exits_buyer(tmp, FakeSite())
            main, dw, bv = buyer.exits
            main_v6, dw_v6, _ = self.v6_exits(buyer, tmp)
            buyer.cfg["ready_exits"] = 3
            self.assertEqual(buyer.ready_exits(), [main, dw, bv])
            bv.tunnel_lost = time.monotonic()  # 马年's tunnel is down: the first IPv6 line steps in
            buyer.presale_signal()
            self.assertEqual([e.fresh for e in buyer.exits], ["check", "renew", None, "renew", None, None])
            renewed = []

            def renew(exit_=None, keep=False):
                renewed.append(exit_.name)
                exit_.cookie, exit_.at, exit_.stale = {"value": "clr"}, time.time(), False
                return True

            buyer.near_sale = True
            with patch.object(buyer, "refresh_clearance", side_effect=renew):
                while True:
                    exit_ = buyer.due_renewal()
                    if exit_ is None:
                        break
                    buyer.renew(exit_)
            self.assertEqual(renewed, ["main", "dw", "main-v6"])  # 3 lines, not 6
            # dw does not pass: the next IPv6 line steps in for it.
            dw.failures, dw.stale = 1, True
            self.assertEqual(buyer.ready_exits(), [main, main_v6, dw_v6])
            self.assertIs(buyer.due_renewal(), dw_v6)

    def test_each_ready_exit_logs_in_through_its_own_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = FakeSite()
            buyer = self.exits_buyer(tmp, site)
            main, dw, bv = buyer.exits
            buyer.cfg["ready_exits"] = 2
            buyer.cfg["order_spacing_seconds"] = [1.0, 2.0]
            logins = []
            paces = []
            check_login = buyer.check_login

            def login():
                logins.append((buyer.exit.name, buyer.session.cookies is buyer.exit.jar))
                return check_login()

            buyer.check_login = mock.Mock(side_effect=login)
            buyer.pace = lambda spacing=None: paces.append(spacing)
            buyer.presale_signal()
            buyer.login_ready()
            self.assertEqual(logins, [])  # not before the clearance renewed for this sale
            main.fresh = None
            buyer.login_ready()
            buyer.login_ready()  # dw's renewal still to come
            dw.fresh, dw.at = None, time.time()
            buyer.login_ready()
            buyer.login_ready()  # nothing left: bv is not one of the 2 ready exits
            self.assertEqual(logins, [("main", True), ("dw", True)])
            self.assertIsNotNone(main.login_at)
            self.assertIsNotNone(dw.login_at)
            self.assertIsNone(bv.login_at)
            self.assertIs(buyer.exit, main)  # the buy line is back on its exit
            self.assertEqual(paces, [None, None])  # an alert window: the normal page gaps
            # A sale on (a link armed): the login pages 1-2 s apart.
            buyer.arm([BASE + "store/festive-offer"], "tg-channel", True)
            paces.clear()
            buyer.use_exit(bv)
            buyer.ensure_login()
            self.assertEqual(paces, [[1.0, 2.0]])
            # The next sale signal checks every login again.
            buyer.presale_signal()
            self.assertIsNone(main.login_at)

    def browser_buyer(self, tmp):
        """A browser account with three exits, each logged in with a good clearance."""
        buyer = self.exits_buyer(tmp, FakeSite())
        buyer.browser_mode = True
        for exit_ in buyer.exits:
            exit_.login_at, exit_.fresh = time.monotonic(), None
        return buyer

    @staticmethod
    def fake_browser(name, titles):
        """A browser whose page shows ``titles`` in turn (the last one stays)."""
        chrome = mock.Mock()
        chrome.profile_dir = Path(name)
        chrome.running = True
        shown = list(titles)

        def title():
            return shown.pop(0) if len(shown) > 1 else shown[0]

        def content():
            return ("<title>%s</title>" % chrome.page.title.last) + '<a href="logout.php">登出</a>'

        def read_title():
            chrome.page.title.last = title()
            return chrome.page.title.last

        chrome.page.title = mock.Mock(side_effect=read_title)
        chrome.page.title.last = titles[0]
        chrome.page.content = mock.Mock(side_effect=content)
        chrome.page.url = BASE + "store/festive-offer"
        chrome.page.frames = []
        chrome.page.context.cookies.return_value = []

        def stop():
            chrome.running = False

        chrome.stop = mock.Mock(side_effect=stop)
        return chrome

    def test_challenged_buy_browser_hands_the_order_to_the_standby_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.browser_buyer(tmp)
            main, dw, bv = buyer.exits
            wall = "Just a moment..."
            buy = self.fake_browser("buy", [wall])
            spare = self.fake_browser("standby", ["BoilCloud"])
            buyer.buy_chrome, buyer.buy_chrome_exit = buy, main
            buyer.standby, buyer.standby_exit, buyer.standby_ok = spare, dw, True
            with self.assertRaises(ba.ChallengeError):
                buyer._bpage(reload_ok=True)
            # The order goes on in the standby (dw) at once; the challenged one stays to pass.
            self.assertTrue(buyer.retry_now)
            self.assertIs(buyer.exit, dw)
            self.assertIs(buyer.session.cookies, dw.jar)
            self.assertEqual((buyer.buy_chrome, buyer.buy_chrome_exit), (spare, dw))
            self.assertEqual((buyer.standby, buyer.standby_exit, buyer.repairing), (buy, main, True))
            self.assertTrue(main.stale)
            buy.stop.assert_not_called()
            buyer.retry_now = False
            # dw challenged too, main still on its challenge: dw's browser closes and
            # the order moves to bv (a new browser there, its clearance and login).
            spare.page.title = mock.Mock(return_value=wall)
            spare.page.content = mock.Mock(return_value="<title>%s</title>" % wall)
            buy.page.title = mock.Mock(return_value=wall)
            buy.page.content = mock.Mock(return_value="<title>%s</title>" % wall)
            with self.assertRaises(ba.ChallengeError):
                buyer._bpage(reload_ok=True)
            spare.stop.assert_called_once()
            self.assertIsNone(buyer.buy_chrome)
            self.assertIs(buyer.exit, bv)
            self.assertEqual((buyer.standby, buyer.standby_exit), (buy, main))  # still passing there
            # bv challenged as well, nothing else left: it waits there, and the
            # first browser to pass wins: main's passes first -> back to it.
            third = self.fake_browser("buy2", [wall])
            buyer.buy_chrome, buyer.buy_chrome_exit = third, bv
            passed = iter([False, False, True])  # main's browser passes on the third look

            def tend():
                if buyer.repairing and next(passed, True):
                    buyer.standby_ok, buyer.repairing = True, False
                    main.stale = False
            clock = [0.0]
            with patch.object(buyer, "tend_standby", side_effect=tend), \
                    patch.object(ba.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
                with self.assertRaises(ba.ChallengeError):
                    buyer._bpage(reload_ok=True)
            self.assertIs(buyer.exit, main)
            self.assertEqual((buyer.buy_chrome, buyer.standby, buyer.standby_exit), (buy, third, bv))
            self.assertTrue(buyer.repairing)

    def test_no_other_browser_after_the_order_is_submitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.browser_buyer(tmp)
            main, dw, _ = buyer.exits
            buy = self.fake_browser("buy", ["Just a moment..."])
            spare = self.fake_browser("standby", ["BoilCloud"])
            buyer.buy_chrome, buyer.buy_chrome_exit = buy, main
            buyer.standby, buyer.standby_exit, buyer.standby_ok = spare, dw, True
            clock = [0.0]
            with patch.object(ba.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(ba.time, "monotonic", side_effect=lambda: clock[0]):
                with self.assertRaises(ba.ChallengeError):
                    buyer._bpage(leave_ok=False)  # after 完成訂購: wait there, never elsewhere
            self.assertIs(buyer.exit, main)
            self.assertFalse(buyer.retry_now)
            self.assertIs(buyer.standby, spare)

    def test_standby_opens_on_the_next_ready_exit_and_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.browser_buyer(tmp)
            main, dw, bv = buyer.exits
            buyer.buy_chrome, buyer.buy_chrome_exit = self.fake_browser("buy", ["BoilCloud"]), main
            started = []

            def new_browser(profile, port, exit_, playwright=None):
                chrome = self.fake_browser(profile, ["Just a moment...", "BoilCloud"])
                chrome.page.url = "about:blank"  # not on BOIL until it opens the account page
                chrome.page.goto.side_effect = lambda url, **kwargs: setattr(chrome.page, "url", url)
                started.append((profile, port, exit_.name, chrome))
                return chrome

            with patch.object(buyer, "new_browser", side_effect=new_browser), \
                    patch.object(buyer, "order_playwright", return_value=None), \
                    patch.object(buyer, "due_renewal", return_value=None):
                buyer.keep_standby()
            self.assertEqual([item[:3] for item in started],
                             [(buyer.standby_profile(), int(buyer.cfg["browser_port"]) + 2, "dw")])
            chrome = started[0][3]
            chrome.page.goto.assert_called_once_with(BASE + "clientarea.php", wait_until="domcontentloaded")
            self.assertFalse(buyer.standby_ok)  # still on the challenge
            buyer.keep_standby()
            self.assertTrue(buyer.standby_ok)  # passed, logged in: ready
            # Its exit can't buy any more (challenged elsewhere): closed.
            dw.stale = True
            buyer.keep_standby()
            self.assertIsNone(buyer.standby)
            chrome.stop.assert_called_once()
            # One that shows BOIL logged out is closed, its exit logs in again, and
            # no new standby for a minute (2026-12-19 test: it was reopened every 9 s).
            dw.stale = False
            with patch.object(buyer, "new_browser", side_effect=new_browser), \
                    patch.object(buyer, "order_playwright", return_value=None), \
                    patch.object(buyer, "due_renewal", return_value=None):
                buyer.keep_standby()
                out = started[-1][3]
                out.page.content = mock.Mock(return_value="<title>BoilCloud</title><form class='login-form'>")
                out.page.title = mock.Mock(return_value="BoilCloud")
                buyer.keep_standby()
                self.assertIsNone(buyer.standby)
                self.assertIsNone(dw.login_at)
                dw.login_at = time.monotonic()
                buyer.keep_standby()
            self.assertEqual(len(started), 2)

    def test_browser_account_stays_on_the_exit_it_moved_to(self):
        with tempfile.TemporaryDirectory() as tmp:
            buyer = self.browser_buyer(tmp)
            main, dw, _ = buyer.exits
            buyer.use_exit(dw)
            buyer.buy_chrome, buyer.buy_chrome_exit = self.fake_browser("buy", ["BoilCloud"]), dw
            buyer.pick_exit()
            self.assertIs(buyer.exit, dw)  # main is fine again, but no going back and forth
            dw.stale = True
            buyer.pick_exit()
            self.assertIs(buyer.exit, main)


class MonitorHookTest(unittest.TestCase):
    def test_open_festive_group_queues_a_trigger_with_card_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            item = BoilcloudSaleProvider({
                "name": "boilcloud_sale", "autobuy_trigger_dir": tmp, "feed_every_rounds": 100,
            })
            item._sleep = lambda seconds: None
            item._rounds = 1
            page = category_html(
                [("hong-kong-shared-bandwidth", "香港")],
                [{"pid": 540, "name": "2027 羊年 SeedNet 300Mbps VPS", "stock": 2, "bandwidth": DYNAMIC},
                 {"pid": 541, "name": "2026年黑五盲盒", "stock": 5}],
                current="festive-offer",
            )
            with patch.object(item.session, "get", return_value=resp(page, BASE + "store/festive-offer")):
                item.fetch_products()
            triggers = take_triggers(tmp)
            self.assertEqual(len(triggers), 1)
            self.assertEqual(triggers[0]["source"], "boilcloud_sale")
            self.assertIs(triggers[0]["public"], False)
            self.assertIn("SeedNet", triggers[0]["text"])
            self.assertEqual(len(triggers[0]["cards"]), 2)
            self.assertEqual(
                ba.trigger_targets(triggers[0], CFG), [BASE + "store/festive-offer"]
            )
            self.assertEqual(ba.trigger_targets(triggers[0], CFG, done=["seednet"]), [])

    def test_public_taiwan_group_keeps_only_seednet_and_wakes_buyer_as_public(self):
        with tempfile.TemporaryDirectory() as tmp:
            item = BoilcloudSaleProvider({
                "name": "boilcloud_sale", "autobuy_trigger_dir": tmp, "feed_every_rounds": 100,
                "watch_groups": ["taiwan-shared-bandwidth"], "watch_every_rounds": 2,
            })
            item._sleep = lambda seconds: None
            item._rounds = 2
            festive = category_html([("taiwan-shared-bandwidth", "A區")], [], empty=True)
            taiwan = category_html(
                [("taiwan-shared-bandwidth", "A區台灣家寬「個人用戶」")],
                [{"pid": 74, "name": "1區 - HiNet 500Mbps VPS", "stock": 0},
                 {"pid": 545, "name": "「羊年專輯」20區 - SeedNet 300Mbps VPS", "stock": 3,
                  "cycle": ("annually", "年繳"), "bandwidth": DYNAMIC}],
                current="taiwan-shared-bandwidth",
            )
            pages = [resp(festive, BASE + "store/festive-offer"),
                     resp(taiwan, BASE + "store/taiwan-shared-bandwidth")]
            with patch.object(item.session, "get", side_effect=pages):
                products = item.fetch_products()
            ids = [p.product_id for p in products]
            self.assertEqual(ids, ["category:festive-offer", "545"])
            triggers = take_triggers(tmp)
            self.assertEqual([(t["urls"], t["public"]) for t in triggers],
                             [([BASE + "store/taiwan-shared-bandwidth"], True)])
            self.assertEqual(ba.trigger_targets(triggers[0], CFG), [BASE + "store/taiwan-shared-bandwidth"])
            # Next round skips the group but keeps the card (no fake removal).
            with patch.object(item.session, "get", return_value=resp(festive, BASE + "store/festive-offer")) as get:
                again = item.fetch_products()
            self.assertEqual(get.call_count, 1)
            self.assertEqual([p.product_id for p in again], ids)

    def test_dropped_watch_groups_forget_their_restored_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            item = BoilcloudSaleProvider({"name": "boilcloud_sale", "autobuy_trigger_dir": tmp, "feed_every_rounds": 100})
            item._sleep = lambda seconds: None
            card = {"provider": "boilcloud_sale", "product_id": "493", "name": "靜態 ATT 2000Mbps", "available": True,
                    "metadata": {"discovery": {"type": "public_group", "hidden": False, "source": "store/usa-shared-bandwidth"}}}
            item.restore_state({"products": {"boilcloud_sale:493": card}})
            self.assertIn("493", item._group_cards)
            festive = category_html([("festive-offer", "節日特別提供")], [], empty=True)
            with patch.object(item.session, "get", return_value=resp(festive, BASE + "store/festive-offer")):
                products = item.fetch_products()
            self.assertEqual([p.product_id for p in products], ["category:festive-offer"])
            self.assertEqual(take_triggers(tmp), [])

    def test_post_trigger_passes_extra_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            post_trigger(tmp, "x", ["https://a/"], "t", public=True)
            self.assertIs(take_triggers(tmp)[0]["public"], True)


if __name__ == "__main__":
    unittest.main()
