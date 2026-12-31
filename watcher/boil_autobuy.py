"""BOILCLOUD (cloud.boil.network) auto-buyer, driven by the BOIL monitors.

Targets (user, 2026-11-11; rules of 2026-11-24): one plan of each kind,
each a dynamic IP VPS (the text must say 動態; not static, NAT / CGNAT or a
blind box):

* SeedNet (遠傳): an annual-only plan at <= $28.5 a month, or a plan with
  several cycles whose cheapest cycle comes to <= $28.5 a month;
* Japan / USA: an annual-only plan at <= $40 a month, or a plan with
  several cycles whose cheapest cycle comes to < $30 a month (probably only
  with a promo code posted by BOIL).

"Annual-only" = annually on offer and no monthly / quarterly / half-yearly
cycle. The price per month is today's total (price + setup fee, after a
promo code) over the cycle's months. BOIL sells such holiday plans around
Black Friday, Christmas and the new year, named after the zodiac year (2026
马年 HiNet; next one probably 羊年).

Like the FAC buyer it does not watch the site by itself. The Telegram relay
(a cloud.boil.network link posted on BOIL's channel or by BOIL's own
accounts in the group) and the ``boilcloud_sale`` provider (festive-offer
lists a target card) drop trigger files (``fac_trigger``); each trigger arms
its links for a few hours, and armed links are checked one page at a time
(every 20 s for 10 minutes, then every 5 minutes). A block page stops every
request to BOIL for an hour. All of it can go through ``proxy``; a buy can
also go on through ``backup_exits`` when Cloudflare challenges it (see
``challenged``), while a background thread keeps every exit's clearance.

Hidden links are never ordered (user, 2026-11-08 / 2026-11-11). A link is
public once it was posted on Telegram, or once its group shows up in the
shop's category menu. Until then the buyer only re-checks that menu on a
public page, logged out; it never opens the hidden page while logged in.

BOIL puts sale stock out on the hour (2026 Black Friday: a 0-stock card in
the public festive-offer, stock at 0:00 JST, sold out within a minute). So
while a public sale group shows a target card that has no stock yet, the
buyer reads that group every few seconds around each full hour (see
``burst_*``), logged in and with the newest invoice id already read.

Two lines (user, 2026-11-27, after BOIL said it blocks "script refreshes
and direct-link orders"): every refresh of a group runs logged out; the
logged-in session only buys. It opens the group page, then the card's own
立即購買 link with the group as Referer (never cart.php?a=add&pid=N), or the
link BOIL posted on Telegram. A posted link that still says 缺貨中 (the post
can beat the stock by a couple of seconds) is opened again every second for
a minute if it may be a target.

The shop is plain WHMCS with no captcha, so this is plain HTTP (requests),
no browser. Order: the card / posted link (a store product link redirects
straight to the configure page, with no pid in it) -> confproduct (the
cheapest cycle per month, default options, no paid upgrades) -> promo code
on the cart page, if BOIL posted one -> checkout page (today's total and
balance) -> submit with "apply credit" (the default). A short balance
leaves an unpaid invoice: Telegram sends the pay link at once, the buyer
tries to apply the balance, then reports. Each kind is bought once (one
marker file per kind); with every kind bought the buyer pauses (resume from
Telegram /autobuy).
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import json
import logging
import os
import random
import re
import secrets
import signal
import socket
import string
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import NewConnectionError

from .autobuy_status import Control, Heartbeat, ProblemAlert, Switch, ready_text
from .config import load_config, telegram_credentials
from .fac_trigger import alert_every, alert_start, open_alert, take_triggers
from .providers.base import is_challenge_page
from .providers.boilcloud import BoilcloudProvider
from .quiet_hours import in_quiet_hours, parse_quiet_hours
from .telegram import TelegramClient, TelegramError


LOG = logging.getLogger("boil_autobuy")
NAME = "boil"
STATUS_DIR = "data/autobuy"
# Profiles of a Camoufox exit of a Chromium account: <profile>_fox (see new_browser).
FOX_SUFFIX = "_fox"
DEFAULTS: Dict[str, Any] = {
    "base_url": "https://cloud.boil.network/",
    "account_file": "data/boil_account.env",
    "cookie_file": "data/boil_cookies.json",
    # Written once every kind is bought (pauses the buyer); each kind also
    # gets its own marker, <stem>_<key><suffix>.
    "marker_file": "data/boil_autobuy_done.json",
    "promo_file": "data/autobuy/boil_promo.json",
    "trigger_dir": "data/autobuy/boil_triggers",
    # What to buy, first match wins. ``include`` is matched against the
    # product name + description (not the group heading: every Taiwan
    # heading lists "HiNet/SeedNet/Kbro"). Caps are USD per month: one for
    # annual-only plans, one for plans that also sell shorter cycles.
    # ``sale_annual_any_price``: an annual-only plan in a sale (see is_sale)
    # has no cap at all (only the balance limits it); ``regular_month``
    # (Mbps -> regular USD a month) with ``regular_ratio``: the caps are that
    # share of the plan's regular price, by its bandwidth (see priced_target;
    # the two caps above are then for the smallest one); ``cycles``: only
    # these cycles count; ``static_ok``: a card naming these words (and none
    # of the target's other words) needs no dynamic IPv4. See plan_cycles /
    # match_target.
    "targets": [
        {"key": "seednet", "label": "SeedNet", "include": ["seednet", "seed net", "遠傳", "远传"],
         "annual_only_month": 28.5, "any_cycle_month": 28.5, "sale_annual_any_price": True,
         "regular_month": {300: 38.0}, "regular_ratio": 0.75},
        # Second choice: only when the balance pays it in full, so it never
        # leaves an invoice that would eat SeedNet's money.
        {"key": "jpus", "label": "日本/美國", "include": ["日本", "japan", "美國", "美国", "usa"],
         "annual_only_month": 40.0, "any_cycle_month": 40.0, "cycles": ["quarterly", "semiannually", "annually"],
         "static_ok": ["美國", "美国", "usa"], "need_balance": True},
    ],
    # The IPv4 must be dynamic (user, 2026-11-24; BOIL: whatever doesn't say
    # 動態 is static): a dynamic word about IPv4 or a plain "IP", and no
    # static word about them. Words about IPv6 don't count either way
    # ("IPv6 /64（SLAAC・動態）", "靜態IPv4・動態IPv6"); see ipv4_dynamic().
    "require_words": ["動態", "动态", "dynamic"],
    "static_words": ["靜態", "静态", "static"],
    # And none of these (Latin ones as whole words): NAT, CGNAT, blind boxes.
    "name_exclude": ["nat", "cgnat", "盲盒", "lucky box", "福袋"],
    # A plan offering any of these is not an annual-only plan.
    "short_cycles": ["monthly", "quarterly", "semiannually"],
    # Hard ceiling on today's total, whatever the rules allow.
    "max_total": 480.0,
    # Per product: at most this many cycle / promo code tries.
    "max_tries": 4,
    "hostname": "boilvps",
    # Sale groups worth watching without a target word in the post.
    "sale_groups": ["festive-offer"],
    # A product is also a sale one (is_sale) when the post that brought its
    # link, or its own name / description, says one of these (user,
    # 2026-12-20: BOIL's Christmas / New Year / zodiac sales are announced
    # on TG; zodiac albums say 每人限購). Not 優惠 / 補貨: regular restocks.
    "sale_event_words": [
        "聖誕", "圣诞", "christmas", "xmas", "跨年", "元旦", "新年", "新春", "春節", "春节", "過年", "过年",
        "節日", "节日", "活動", "活动", "限定", "限量", "限購", "限购", "抽獎", "抽奖", "週年", "周年",
        "黑五", "black friday", "festive", "專輯", "专辑",
        "鼠年", "牛年", "虎年", "兔年", "龍年", "龙年", "蛇年", "馬年", "马年", "羊年", "猴年",
        "雞年", "鸡年", "狗年", "豬年", "猪年",
    ],
    # A target sale post with a sale word but no store link arms these.
    "default_urls": ["https://cloud.boil.network/store/festive-offer"],
    # Promo codes from BOIL (channel or staff) are kept this long.
    "promo_days": 14,
    "sale_words": [
        "年付", "年繳", "年缴", "聖誕", "圣诞", "節日", "节日", "活動", "活动", "上架", "上新",
        "補貨", "补货", "限量", "優惠", "优惠", "黑五", "週年", "周年", "開賣", "开卖", "羊年",
        "festive", "christmas", "annual",
    ],
    # A public page whose category sidebar lists every public group.
    "menu_url": "https://cloud.boil.network/store/hong-kong-shared-bandwidth",
    "arm_minutes": 360,
    "fast_poll_seconds": 20,
    "fast_minutes": 10,
    # Same pace as the site monitor (2026-11-27, user: back to 5 minutes).
    "slow_poll_seconds": 300,
    # A 403/429/challenge page stops every request for this long.
    "blocked_pause_minutes": 60,
    # Optional egress for every BOIL request, e.g. "socks5://127.0.0.1:1082"
    # (an SSH -D tunnel); DNS resolves at the proxy.
    "proxy": "",
    # Polls and menu checks keep >=4 s between pages; the few requests of one
    # order (add, configure, checkout page, submit) run closer together: the
    # agreed snipe target only. Gaps count from when the last page came back
    # (as a person reading it before the next click); a [low, high] pair is a
    # new random gap each time: order steps 1-2 s (user, 2026-12-10).
    "page_spacing_seconds": 4,
    "order_spacing_seconds": [1.0, 2.0],
    # ... except the configure page (billing cycle, hostname, password, OS):
    # a person stays longer there (user, 2026-12-10).
    "configure_spacing_seconds": [2.0, 3.0],
    # A posted product link that still says 缺貨中 (BOIL's post can beat the
    # stock by a couple of seconds): opened again every second for this long,
    # if it may be a target (user, 2026-11-27).
    "rush_seconds": 60,
    # An order the balance did not pay: its invoice is paid again every 10 s
    # this long (no second order meanwhile), then given up.
    "pay_retry_seconds": 120,
    "rush_spacing_seconds": 1.0,
    # A tunnel that failed a request counts as down this long (the account
    # goes on through its next exit if it has one). Never straight from this
    # host: each account only ever uses its own exits (user, 2026-12-20; on
    # 2026-12-26 04:34 the old fallback logged account B in from the LA box).
    "tunnel_down_minutes": 10,
    # Every exit's local SOCKS port is looked at this often (no request
    # leaves the box); one down this long gets a TG, and another when it is
    # back. In the quiet hours only logged; still down when they end -> TG
    # (user, 2026-12-11: 158 was down 04:02-13:35 and nobody knew).
    "tunnel_check_seconds": 60,
    "tunnel_alert_minutes": 10,
    # Taiwan time, e.g. "00:05-09:05": no BOIL request at all meanwhile
    # (TG still notifies; its links are dropped). When they end, the
    # clearance is renewed and the login checked (see watcher.quiet_hours).
    "quiet_hours": "",
    # cart.php sits behind a Cloudflare managed challenge (2026-11-27): a
    # plain Chromium passes it by itself (~15-25 s) and its cf_clearance,
    # with the same user agent and IP, lets these HTTP sessions in. No
    # logged-in cart check to keep it fresh any more (user, 2026-12-10: it
    # was the main account's only daytime footprint); the cart is emptied
    # right before a buy when it may hold something.
    "browser_profile": "data/boil_profile",
    "browser_port": 9294,
    # How orders are placed: "http" (plain requests, the pages' own form
    # posts) or "browser" (user, 2026-12-11, account B: the whole order is
    # clicked through in a Chromium, like the FAC buyer: the card's
    # 立即購買, the configure page's 繼續, 結帳, 完成訂購). The browser has
    # its own profile and port, starts when a sale may be near (or at the
    # first order step) and stops when nothing is near any more. Prices,
    # rules and the invoice checks stay the same. "camoufox" (user,
    # 2026-12-15: account C and every account added later): the same browser
    # steps in Camoufox (Firefox), whose clearances are passed in Camoufox
    # too, with one fixed identity per account (see watcher.fox).
    "order_mode": "http",
    "buy_browser_profile": "",   # default: <browser_profile>_buy
    "buy_browser_port": 0,       # default: browser_port + 1
    # Longest wait for one page in the buy browser, and for Cloudflare's
    # challenge there (the browser passes it by itself).
    "browser_step_timeout_seconds": 30,
    "browser_challenge_seconds": 30,
    # Cloudflare made stricter for a sale (user, 2026-12-17: shops always do
    # it then) may stop at "Verify you are human" or keep spinning: every
    # browser (plain Chromium too, gliding the mouse there as the FAC buyer
    # does) clicks the box when the challenge has not passed by itself after
    # a few seconds, and a challenge still up after these seconds gets one
    # reload, as a person would do: in the buy browser only on a page it
    # opened itself (never after a form post such as the checkout), and in a
    # renewal (not the urgent 11 s ones: those start a new browser anyway).
    # Clearances passed in 6-19 s from start (2026-12-10..17, one 39 s).
    "browser_reload_seconds": 12,
    "clearance_reload_seconds": 20,
    # A stuck challenge page is kept here (HTML + screenshot, newest 40).
    "debug_dir": "data/debug/boil",
    # The family BOIL must see on every exit (user, 2026-12-11: IPv4). The
    # browser notes the IP Cloudflare saw when it passes; plain HTTP then
    # challenged on a fresh clearance compares its own (IPv4/IPv6 mixed up
    # = the clearance can't fit) and Telegram says so.
    "exit_family": "ipv4",
    # order_mode camoufox: the account's saved launch options (default
    # <browser_profile>.fox.json), drawn once as this OS / language / zone.
    "fox_identity_file": "",
    "fox_os": "windows",
    "fox_locale": "zh-TW",
    "fox_timezone": "Asia/Taipei",
    # Camoufox moves the mouse like a person before each click; its longest
    # move (default 1.5 s) is capped here: about 0.8 s less per click (user,
    # 2026-12-15: as fast as it reasonably goes). 0 keeps Camoufox's default.
    "fox_humanize_seconds": 0.7,
    # Chromium to run ("" = this venv Playwright's build). An account with a
    # Camoufox exit runs in .venv-fox (Playwright 1.62) but keeps the 1.60
    # Chromium build it had in .venv.
    "chrome_executable": "",
    "clearance_file": "data/boil_clearance.json",
    "clearance_timeout_seconds": 60,
    # While links are armed a try that has not passed by then is given up
    # and started again (urgent_retry_seconds later): 49 passes since 11-25
    # took 5-10 s (one 17 s), the stuck ones never passed (user, 2026-11-29).
    "urgent_clearance_timeout_seconds": 11,
    # BOIL's clearance lasts 30 minutes (measured 2026-11-27: 6 min old ok,
    # 30 and 36 min old challenged), so it is renewed before that: at a new
    # random age in this range each time normally (user, 2026-12-10: a fixed
    # 27 min showed as clockwork in BOIL's Cloudflare events), earlier while a
    # sale may be near (alert window or links armed). About 60 Chromium runs
    # a day, ~25 s each.
    "clearance_renew_minutes": [20, 26],
    "clearance_renew_near_sale_minutes": 20,
    # A clearance older than this is not used to buy (it ends at 30).
    "clearance_usable_minutes": 28,
    "clearance_lifetime_minutes": 30,
    # A sale signal renews every exit, except that the main exit's clearance
    # with at least this long left is only checked: the browser opens the
    # cart page with it (not deleted) and Cloudflare either still accepts it
    # (kept, nothing new) or challenges it (passed: a new one). So the one in
    # hand is never thrown away for a try that might get stuck (user, 2026-12-11).
    "presale_check_remaining_minutes": 15,
    # Asleep until a sale signal (user, 2026-12-11, account B): no BOIL
    # request at all while nothing is near (no renewal or login check at the
    # start or at the end of the quiet hours, no routine renewals or login
    # checks). A sale signal (alert window opened or a link armed) wakes it:
    # every exit is renewed and the login checked, as for an awake buyer.
    "dormant": False,
    # Woken by an alert window only (no link armed yet), dormant accounts
    # wake one after another, not all in the same second (user, 2026-12-15:
    # a warning comes ~3-4 min before the sale): account in slot N waits N
    # random gaps of wake_gap_seconds, the same gaps for every account in one
    # window (user 2026-12-18: 5-15 s, was 10-20; B slot 1: 5-15 s, C 5-15 s
    # after B ...). An armed link wakes every account at once.
    "wake_slot": 0,
    "wake_gap_seconds": [5, 15],
    # The main exit's name in logs and Telegram (``proxy`` is its tunnel).
    "exit_name": "main",
    # Backup exits for the logged-in (buy) line, in order (user, 2026-11-28),
    # e.g. [{name: datawave-hk2, proxy: "socks5://127.0.0.1:1083"}]. Each has
    # its own clearance (data/boil_clearance_<name>.json), renewed only while
    # a sale may be near, and its own login (<cookie_file stem>_<name>.json):
    # BOIL ties the login and the cart to the IP (2026-12-19). A challenge
    # mid-buy moves the buy to the next one with a good clearance and starts
    # the order there again from the group page (Cloudflare answered the
    # challenged step, BOIL never saw it, so nothing is doubled).
    # Refreshes (logged out) always go through ``proxy``.
    "backup_exits": [],
    # How many exits are kept ready (clearance passed and logged in) while a
    # sale may be near: the first ones in order that work, so an IPv6 line
    # steps in only for an IPv4 one that is down, blocked or won't pass
    # (user, 2026-12-19, main account: 3 = HK99U, 158, 马年). 0 = every exit.
    "ready_exits": 0,
    # Browser accounts with more than one ready exit keep a second, standby
    # browser on the next ready exit, logged in there (user, 2026-12-19): a
    # challenge in the buy browser leaves it to pass there while the order
    # goes on at once in the standby; see swap_or_wait. Default profile
    # <browser_profile>_standby, port buy_browser_port + 1.
    "standby_browser_profile": "",
    "standby_browser_port": 0,
    # Renewals run in a background thread (a buy never waits for Chromium
    # unless no exit is left). A failed renewal is tried again after these
    # minutes (one step per failure in a row; TG after clearance_alert_failures)
    # ... except the main exit challenged while links are armed: again every
    # urgent_retry_seconds, nonstop (user, 2026-11-28).
    "clearance_backoff_minutes": [2, 5, 10, 30],
    "clearance_alert_failures": 3,
    "urgent_retry_seconds": 3,
    # A buy with every exit challenged waits this long for the main exit to
    # pass again, then gives up for this round (the link stays armed).
    "challenge_wait_minutes": 10,
    # Alert windows shared with the TG relay and the monitor (fac_trigger).
    "alert_file": "data/autobuy/boil_alert.json",
    # Hourly bursts (user, 2026-11-26). BOIL puts sale stock out on the hour:
    # the 2026 Black Friday box sat in the public festive-offer with 0 stock
    # from ~22:55, got its stock at 0:00 JST (23:00 TW) and was gone in a
    # minute. While a public sale group shows a target card with no stock
    # yet, the group is read every burst_seconds from burst_lead s before to
    # burst_tail s after each of burst_minutes past the hours in burst_hours
    # (local time = TW), for at most burst_max_hours after the card first
    # showed up. A card that isn't a target never starts this.
    # 2026-11-28 (user): off for now, BOIL's TG post comes with the stock or
    # before it, so the TG relay is what counts.
    "bursts": True,
    "burst_minutes": [0],
    "burst_hours": list(range(8, 24)),
    "burst_lead_seconds": 30,
    "burst_tail_seconds": 60,
    "burst_seconds": 3,
    "burst_max_hours": 36,
    # The newest invoice id read while warming up for a burst stays good
    # this long (saves one page right before checkout).
    "invoice_cache_seconds": 600,
    "login_check_hours": 12,
    "max_order_failures": 3,
    "public_delay_seconds": 4,
    "hidden_poll_seconds": 120,
    "checkout_alert_seconds": 20,
    "checkout_wait_seconds": 90,
    "timeout_seconds": 30,
}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
CYCLE_MONTHS = {"monthly": 1, "quarterly": 3, "semiannually": 6, "annually": 12, "biennially": 24, "triennially": 36}
# plan_cycles' rule for an annual-only plan in a sale group with no price cap.
SALE_ANNUAL_ONLY = "活动只有年付"
# "優惠碼：XMAS2026", "promo code BF50" ... (Telegram raw text, no markup).
PROMO = re.compile(
    r"(?:優惠碼|优惠码|折扣碼|折扣码|優惠代碼|优惠代码|促銷代碼|促销代码|促銷碼|促销码|promo\s*code|coupon(?:\s*code)?)"
    r"\s*(?:[:：是为為]|is)?\s*[「『\"'`“]?([A-Za-z0-9][A-Za-z0-9_-]{2,31})(?![A-Za-z0-9_-])",
    re.I,
)
OUT_OF_STOCK = re.compile(r"缺貨|缺货|售罄|out of stock", re.I)
PAID = re.compile(r"\b(paid)\b|已付款", re.I)
UNPAID = re.compile(r"\b(unpaid)\b|未付款", re.I)
REFUNDED = re.compile(r"\b(refunded)\b|退款", re.I)
CANCELLED = re.compile(r"\b(cancell?ed)\b|已取消", re.I)
# After payment (user, 2026-11-27): BOIL takes stock only when an order is
# paid, and even a paid order may get no machine (BOIL then refunds or
# cancels it; the winners get an email). So a paid order is checked again.
CONFIRM_CHECK_MINUTES = (3, 10, 30, 60, 180)
LOST_SERVICE = ("cancelled", "terminated", "fraud")


class OrderResult:
    BOUGHT = "bought"   # an order (invoice) was created
    WAIT = "wait"       # not orderable yet / sold out: keep the link armed
    DROP = "drop"       # never going to match: disarm the link


class BlockedError(RuntimeError):
    pass


class ChallengeError(RuntimeError):
    """Cloudflare's challenge and no exit with a good clearance: not a block,
    nothing was sent to BOIL; try again later."""


class Exit:
    """One way out to BOIL (an SSH -D tunnel), its own Cloudflare clearance
    (cf_clearance is tied to the IP and the user agent) and its own login:
    BOIL's login session is tied to the IP too (2026-12-19: logged in through
    HK99U, the same cookies through 158 were logged out, HK99U still in; a
    second login through 158 kept both), and so is the cart (it lives in that
    session)."""

    def __init__(self, name: str, proxy: str, path: Path, main: bool = False, family: str = "", via: str = "",
                 jar_path: Optional[Path] = None, browser: str = ""):
        self.name = name
        self.proxy = proxy
        self.path = path
        self.main = main
        self.family = family  # the IP family BOIL must see here (default: exit_family)
        self.via = via        # an IPv6 relay: the IPv4 exit whose tunnel it rides on
        self.browser = browser  # "camoufox": this exit's browsers are Camoufox though the account's are Chromium
        self.fox = browser == "camoufox"  # set again once the account's order_mode is known
        self.jar = requests.cookies.RequestsCookieJar()  # this exit's BOIL session (login, cart)
        self.jar_path = jar_path
        self.login_at: Optional[float] = None  # monotonic: logged in here (this sale signal)
        self.cart_dirty = True                 # its cart may hold something
        self.ua = ""
        self.cookie: Optional[Dict[str, Any]] = None
        self.at = 0.0                     # time.time() of the last renewal
        self.stale = False                # challenged since that renewal
        self.failures = 0                 # renewals failed in a row
        self.alerted = False
        self.next_try = float("-inf")     # monotonic: no renewal before this
        self.down_until = float("-inf")   # monotonic: tunnel down
        self.renew_after: Optional[float] = None  # minutes: this one's random renewal age
        self.fresh: Optional[str] = None  # a sale may be near: "renew" or "check" it now
        self.blocked_until = float("-inf")  # monotonic: BOIL blocked this exit
        self.told_blocked = float("-inf")   # monotonic: last Telegram about that
        self.tunnel_lost: Optional[float] = None  # monotonic: its SOCKS port stopped answering
        self.told_tunnel = False                  # TG sent for that
        self.told_dead = float("-inf")            # monotonic: last TG "no exit left, not going direct"
        self.ip = ""                    # the IP Cloudflare saw when the browser passed
        self.told_family: set = set()     # IP mix-ups already sent to Telegram
        try:
            saved = json.loads(path.read_text("utf-8"))
            self.ua, self.cookie, self.at = str(saved["ua"]), dict(saved["cookie"]), float(saved.get("at") or 0)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            for item in json.loads(jar_path.read_text("utf-8")) if jar_path else []:
                self.jar.set(item["name"], item["value"], domain=item.get("domain"), path=item.get("path", "/"))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def save_jar(self) -> None:
        if self.jar_path is None:
            return
        items = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.jar]
        self.jar_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.jar_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items), "utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.jar_path)

    def age_minutes(self) -> Optional[float]:
        return (time.time() - self.at) / 60 if self.cookie and self.at else None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ua": self.ua, "cookie": self.cookie, "at": self.at}), "utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


def trace_ip(text: str) -> str:
    """The ``ip=`` line of Cloudflare's /cdn-cgi/trace."""
    match = re.search(r"^ip=(\S+)", text or "", re.M)
    return match.group(1) if match else ""


def ip_kind(ip: str) -> str:
    return "ipv6" if ":" in ip else "ipv4" if ip else ""


def pick_seconds(value: Any) -> float:
    """A number as it is, or a [low, high] pair as a random number in it."""
    if isinstance(value, (list, tuple)):
        return random.uniform(float(value[0]), float(value[-1]))
    return float(value)


def cart_is_empty(page_html: str) -> bool:
    """cart.php?a=view shows no product line."""
    soup = BeautifulSoup(page_html, "lxml")
    if soup.select_one(".view-cart-empty"):
        return True
    return not soup.select(".view-cart-items .item")


def empty_cart_form(page_html: str, page_url: str) -> Optional[Tuple[str, Dict[str, str]]]:
    """The cart page's 清空購物車 form: (action URL, fields)."""
    soup = BeautifulSoup(page_html, "lxml")
    for form in soup.select("form"):
        action = str(form.get("action") or "")
        if "a=empty" not in action and not form.select_one('input[name="a"][value="empty"]'):
            continue
        data = {str(node.get("name")): str(node.get("value") or "")
                for node in form.select("input[name]") if str(node.get("type") or "").lower() != "checkbox"}
        return urljoin(page_url, action or page_url), data
    return None


def cf_challenge(response: Any) -> bool:
    """Cloudflare's managed challenge ("Just a moment..."), not a block page."""
    headers = getattr(response, "headers", None) or {}
    if str(headers.get("cf-mitigated") or "").lower() == "challenge":
        return True
    return "<title>just a moment" in (getattr(response, "text", "") or "")[:3000].lower()


def browser_challenge(title: str, url: str, text: str) -> bool:
    """A browser is on Cloudflare's challenge page, or on its way off it:
    the title in any language ("Just a moment...", 請稍候… in a zh-TW
    Camoufox), the challenge token in the URL, or the challenge's own script
    variable. (Not "challenges.cloudflare.com" or "cf-chl-": BOIL's own pages
    carry a Turnstile widget with those.)"""
    lowered = title.lower()
    return ("just a moment" in lowered or "請稍候" in title or "请稍候" in title or "__cf_chl_" in url
            or "_cf_chl_opt" in text or "<title>just a moment" in text[:3000].lower())


def pac_script(hosts: Iterable[str], proxy: str) -> str:
    """A PAC file sending only ``hosts`` through the SOCKS ``proxy``, as a data: URL."""
    hostport = urlparse(proxy).netloc
    test = " || ".join('host == "%s"' % host for host in hosts)
    body = 'function FindProxyForURL(url, host) { if (%s) return "SOCKS5 %s"; return "DIRECT"; }' % (test, hostport)
    return "data:application/x-javascript-config;base64," + base64.b64encode(body.encode()).decode()


def socks_up(proxy: str, timeout: float = 3.0) -> bool:
    """Does the local SOCKS5 port of ``proxy`` (an SSH -D tunnel) answer a
    greeting? ssh listens only while connected, so nothing leaves the box."""
    parsed = urlparse(proxy)
    try:
        with socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 1080), timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")
            return sock.recv(2) == b"\x05\x00"
    except OSError:
        return False


def not_sent(exc: Exception) -> bool:
    """A connection error raised before the request left (tunnel down)."""
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(exc, (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout)) or isinstance(
        reason, NewConnectionError)


# --------------------------------------------------------------------------
# Pure helpers (unit tested)

def parse_usd(text: Any) -> Optional[float]:
    """First ``$1,234.56`` amount in ``text``."""
    match = re.search(r"\$\s*(-?\d[\d,]*(?:\.\d+)?)", str(text or ""))
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def cart_link(base_url: str, item: str) -> str:
    """What to open to put ``item`` (a PID or a store product link) in the cart."""
    return urljoin(base_url, "cart.php?a=add&pid=%s" % item if item.isdigit() else item)


def text_matches(text: str, include: Iterable[str], exclude: Iterable[str]) -> bool:
    lowered = " ".join((text or "").split()).casefold()
    if not any(word.casefold() in lowered for word in include):
        return False
    for word in exclude:
        # Whole Latin words only, so "nat" never hits inside a longer word.
        if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(word.casefold()), lowered):
            return False
    return True


def mentions(text: str, words: Iterable[str]) -> bool:
    lowered = (text or "").casefold()
    return any(word.casefold() in lowered for word in words)


def _word_spans(text: str, words: Iterable[str]) -> List[Tuple[int, int]]:
    lowered = text.lower()  # keeps CJK offsets
    spans = []
    for word in words:
        word = word.lower()
        if not word:
            continue
        pattern = re.escape(word)
        if re.fullmatch(r"[a-z ]+", word):
            pattern = r"(?<![a-z])%s(?![a-z])" % pattern
        spans.extend(match.span() for match in re.finditer(pattern, lowered))
    return spans


def ip_family(text: str, start: int, end: int) -> str:
    """Whether the word at text[start:end] is about "v4", "v6" or a plain IP ("any").

    "動態IPv6" / "IPv6：動態" name the family next to the word; inside
    brackets the family is the one named just before them, as in
    "HiNet IPv6 /64（SLAAC・動態）".
    """
    after = re.sub(r"[\s:：]", "", text[end:end + 12]).lower()
    for family in ("v6", "v4"):
        if after.startswith(("ip" + family, family)):
            return family
    before = re.sub(r"[\s:：]", "", text[max(0, start - 12):start]).lower()
    for family in ("v6", "v4"):
        if before.endswith(family):
            return family
    opener = max(text.rfind("（", 0, start), text.rfind("(", 0, start))
    closer = max(text.rfind("）", 0, start), text.rfind(")", 0, start))
    if opener > closer:
        lead = text[max(0, opener - 24):opener].lower()
        v6, v4 = lead.rfind("v6"), lead.rfind("v4")
        if max(v6, v4) >= 0:
            return "v6" if v6 > v4 else "v4"
    return "any"


def ipv4_dynamic(text: str, dynamic_words: Iterable[str], static_words: Iterable[str]) -> bool:
    """True when the text says the IPv4 (or the plain IP) is dynamic and
    never that it is static. What it says about IPv6 doesn't matter."""
    text = text or ""
    dynamic = any(ip_family(text, a, b) != "v6" for a, b in _word_spans(text, dynamic_words))
    static = any(ip_family(text, a, b) != "v6" for a, b in _word_spans(text, static_words))
    return dynamic and not static


def target_named(text: str, target: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """``text`` names ``target`` and none of its excluded words (a target may
    bring its own ``name_exclude``: the blind box has none)."""
    return text_matches(text, target["include"], target.get("name_exclude", cfg["name_exclude"]))


def static_ok(text: str, target: Dict[str, Any]) -> bool:
    """The card is one whose IPv4 may be static (user, 2026-12-20: a USA
    machine may be static, never NAT; a Japanese one must be dynamic): it
    names a ``static_ok`` word and none of the target's other words."""
    words = [str(word) for word in target.get("static_ok") or []]
    others = [str(word) for word in target["include"] if word not in words]
    return bool(words) and mentions(text, words) and not mentions(text, others)


def match_target(text: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The first target whose words ``text`` names, if it is clean and its
    IPv4 is dynamic (unless the target says ``ipv4_rule: false``, or the
    card is a ``static_ok`` one)."""
    dynamic = None
    for target in cfg["targets"]:
        if not target_named(text, target, cfg):
            continue
        if cfg.get("ipv4_rule", True) and target.get("ipv4_rule", True) and not static_ok(text, target):
            if dynamic is None:
                dynamic = ipv4_dynamic(text, cfg["require_words"], cfg["static_words"])
            if not dynamic:
                continue
        return target
    return None


def month_cap(target: Dict[str, Any], key: str) -> float:
    """A target's per-month cap; none set (the blind box) = no cap."""
    value = target.get(key)
    return float("inf") if value is None else float(value)


# "300Mbps", "1 Gbps", "500M"; not "2G 內存" (RAM) or "37.5 MB/s".
BANDWIDTH = re.compile(r"(\d+(?:\.\d+)?)\s*(?:([MG])bps|(M)(?![A-Za-z]))", re.I)


def bandwidth_mbps(*texts: str) -> Optional[float]:
    """The plan's bandwidth in Mbps, from the first text that names one
    (the name before the description)."""
    for text in texts:
        match = BANDWIDTH.search(text or "")
        if match:
            return float(match.group(1)) * (1000 if (match.group(2) or "").upper() == "G" else 1)
    return None


def regular_month(target: Dict[str, Any], mbps: Optional[float]) -> Optional[float]:
    """The regular price a month for ``mbps`` (user, 2026-12-20): from the
    target's ``regular_month`` table; a bandwidth not in it is scaled from
    the nearest one (500M from SeedNet 300M $38: ~$63.3); unknown -> the
    smallest. None without a table."""
    table = {float(k): float(v) for k, v in (target.get("regular_month") or {}).items()}
    if not table:
        return None
    if mbps is None or mbps <= 0:
        return table[min(table)]
    if mbps in table:
        return table[mbps]
    near = min(table, key=lambda value: (abs(value - mbps), value))
    return table[near] * mbps / near


def priced_target(target: Dict[str, Any], name: str, description: str) -> Dict[str, Any]:
    """``target`` with its caps set to ``regular_ratio`` (0.75) of this
    plan's regular price (and ``regular`` / ``mbps`` for the messages)."""
    mbps = bandwidth_mbps(name, description)
    regular = regular_month(target, mbps)
    if regular is None:
        return target
    cap = round(regular * float(target.get("regular_ratio", 0.75)), 2)
    return dict(target, annual_only_month=cap, any_cycle_month=cap, regular=round(regular, 2), mbps=mbps)


def card_order(card: Any) -> Tuple[float, float, bool]:
    """Among one target's cards: smaller bandwidth first, then the cheaper
    listed price a month, then annual (user, 2026-12-20)."""
    description = str(card.metadata.get("description") or "")
    mbps = bandwidth_mbps(card.name, description)
    price = parse_usd(card.price)
    per_month = price / CYCLE_MONTHS.get(str(card.billing_cycle), 1) if price is not None else float("inf")
    return (mbps if mbps is not None else float("inf"), per_month, card.billing_cycle != "annually")


def target_words(cfg: Dict[str, Any]) -> List[str]:
    return [str(word) for target in cfg["targets"] for word in target["include"]]


def cycle_prices(cycles: Dict[str, str]) -> Dict[str, float]:
    """Listed first payment (price + setup fee) per known cycle, from labels
    like "$288.00 USD 年繳 + $3.00 USD 設定費"."""
    prices: Dict[str, float] = {}
    for value, label in cycles.items():
        amounts = [float(v.replace(",", "")) for v in re.findall(r"\$\s*(-?\d[\d,]*(?:\.\d+)?)", label or "")]
        if value in CYCLE_MONTHS and amounts and amounts[0] >= 0:
            prices[value] = sum(amounts)
    return prices


def plan_cycles(cycles: Dict[str, str], target: Dict[str, Any], short_cycles: Iterable[str],
                promo: bool, sale: bool = False) -> Tuple[str, float, List[Tuple[str, float]]]:
    """(rule, cap per month, [(cycle, listed per month)] worth trying, cheapest first).

    Annual-only (annually and no short cycle): only annually, at the
    annual-only cap; in a sale group (``sale``) a ``sale_annual_any_price``
    target has no cap (user, 2026-12-20: a festive annual-only SeedNet is
    bought at any price the balance pays). Otherwise any cycle at the other
    cap, cheapest per month first (a tie goes to the longer cycle); a target
    with ``cycles`` only tries those (Japan/USA: quarterly or longer).
    Without a promo code a cycle whose listed price is over the cap is not
    tried. ``by_total`` (the blind box): any cycle, cheapest total first.
    """
    prices = cycle_prices(cycles)
    if target.get("cycles"):
        prices = {value: price for value, price in prices.items() if value in target["cycles"]}
    if target.get("by_total"):
        rule, cap, pool = "任意周期", month_cap(target, "any_cycle_month"), list(prices)
    elif "annually" in prices and not any(value in cycles for value in short_cycles):
        if sale and target.get("sale_annual_any_price"):
            rule, cap = SALE_ANNUAL_ONLY, float("inf")
        else:
            rule, cap = "只有年付", month_cap(target, "annual_only_month")
        pool = ["annually"]
    else:
        rule, cap, pool = "多周期", month_cap(target, "any_cycle_month"), list(prices)
    if target.get("by_total"):
        order = lambda item: (round(prices[item[0]], 2), CYCLE_MONTHS[item[0]])  # noqa: E731
    else:
        order = lambda item: (round(item[1], 4), -CYCLE_MONTHS[item[0]])  # noqa: E731
    ranked = sorted(((value, prices[value] / CYCLE_MONTHS[value]) for value in pool if value in prices), key=order)
    if not promo:
        ranked = [item for item in ranked if item[1] <= cap + 0.005]
    return rule, cap, ranked


def promo_codes(text: str) -> List[str]:
    """Promo codes named in a post, in order, without repeats."""
    found: List[str] = []
    for match in PROMO.finditer(text or ""):
        code = match.group(1)
        if code.lower() not in ("http", "https", "www") and code not in found:
            found.append(code)
    return found


def classify_url(url: str, base_url: str) -> Tuple[str, Optional[str]]:
    """("group", slug) | ("product", url) | ("pid", pid) | ("other", None)."""
    parsed = urlparse(url)
    base = urlparse(base_url)
    if (parsed.hostname or "").lower() != (base.hostname or "").lower():
        return "other", None
    query = parse_qs(parsed.query)
    if parsed.path.rstrip("/").endswith("cart.php") and query.get("pid"):
        pid = query["pid"][0]
        return ("pid", pid) if pid.isdigit() else ("other", None)
    route = unquote(query.get("rp", [""])[0]) or unquote(parsed.path)
    parts = [part for part in route.split("/") if part and part != "index.php"]
    if len(parts) >= 2 and parts[0] == "store":
        if len(parts) == 2:
            return "group", parts[1]
        return "product", urljoin(base_url, "store/%s/%s" % (parts[1], parts[2]))
    return "other", None


def trigger_is_public(trigger: Dict[str, Any]) -> bool:
    """Telegram posts are public; the site monitor says whether the menu lists it."""
    return str(trigger.get("source") or "").startswith("tg-") or trigger.get("public") is True


def trigger_targets(trigger: Dict[str, Any], cfg: Dict[str, Any], done: Iterable[str] = ()) -> List[str]:
    """The links worth arming for one trigger (as canonical URLs).

    Product links are always tried (one check shows the name). A group link
    is armed when the post talks about a target, or it is a sale group posted
    on Telegram. A group the site monitor reads arms only for a card that is
    a target not bought yet (the trigger carries each card's text): the
    monitor already reads the group every few minutes, so the buyer stays
    off the site until there is something to buy (2026-11-27: a Black Friday
    blind box, whose text names SeedNet prizes, kept it polling for 18 h
    until BOIL blocked the IP). A target sale post without a store link arms
    the default sale group; a post that only carries a promo code arms
    nothing (the buyer learns the code). Maintenance notices and regular HKT
    restocks arm nothing.
    """
    base = str(cfg["base_url"])
    text = str(trigger.get("text") or "")
    source = str(trigger.get("source") or "")
    about_target = mentions(text, target_words(cfg))
    if trigger.get("promo"):
        return []  # a code-only post: the buyer just learns the code
    done = set(done)
    cards = trigger.get("cards")
    card_texts = [str(card) for card in cards] if isinstance(cards, list) else [text]
    wanted = any(
        target is not None and target["key"] not in done
        for target in (match_target(card, cfg) for card in card_texts)
    )
    targets: List[str] = []
    other = False
    for url in trigger.get("urls") or []:
        kind, value = classify_url(str(url), base)
        target = None
        if kind == "pid":
            target = urljoin(base, "cart.php?a=add&pid=%s" % value)
        elif kind == "product":
            target = value
        elif kind == "group" and source == "boilcloud_sale":
            if wanted:
                target = urljoin(base, "store/%s" % value)
        elif kind == "group" and (about_target or value in cfg["sale_groups"]):
            target = urljoin(base, "store/%s" % value)
        elif kind == "other":
            other = True
        if target and target not in targets:
            targets.append(target)
    if not targets and (other or not trigger.get("urls")) and about_target and mentions(text, cfg["sale_words"]):
        targets.extend(url for url in cfg["default_urls"] if url not in targets)
    return targets


def quiet_target(url: str, trigger: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """A regular group armed by the site monitor (if ``watch_groups`` is used):
    misses are logged, not sent (they would repeat for every regular plan)."""
    kind, value = classify_url(url, str(cfg["base_url"]))
    return kind == "group" and value not in cfg["sale_groups"] and trigger.get("source") == "boilcloud_sale"


def group_listed(page_html: str, slug: str, base_url: str) -> bool:
    """True when the page's category sidebar links ``store/<slug>``."""
    soup = BeautifulSoup(page_html, "lxml")
    for node in soup.select('.cart-sidebar [menuitemname="Categories"] a[href]'):
        kind, value = classify_url(urljoin(base_url, str(node.get("href") or "")), base_url)
        if kind == "group" and value == slug:
            return True
    return False


def public_wait(min_age: float, last_hidden_at: Optional[float], now: float) -> float:
    """Seconds left so a link has been public for ``min_age`` s (see FAC buyer)."""
    if last_hidden_at is None:
        return 0.0
    return max(0.0, min_age - (now - last_hidden_at))


def burst_window(now: datetime, minutes: Iterable[int], hours: Iterable[int],
                 lead: float, tail: float) -> Tuple[bool, float]:
    """(inside a burst window at ``now``, seconds until the next one opens).

    A window runs from ``lead`` s before to ``tail`` s after HH:MM for every
    MM in ``minutes`` and HH in ``hours`` (``now``'s own clock)."""
    hours, minutes = {int(h) for h in hours}, sorted({int(m) for m in minutes})
    base = now.replace(minute=0, second=0, microsecond=0)
    wait = float("inf")
    for step in range(-1, 49):
        mark_hour = base + timedelta(hours=step)
        if mark_hour.hour not in hours:
            continue
        for minute in minutes:
            mark = mark_hour.replace(minute=minute)
            start, end = mark - timedelta(seconds=lead), mark + timedelta(seconds=tail)
            if start <= now <= end:
                return True, 0.0
            if start > now:
                wait = min(wait, (start - now).total_seconds())
    return False, wait


def random_password() -> str:
    alphabet = string.ascii_letters + string.digits
    core = "".join(secrets.choice(alphabet) for _ in range(14))
    return core + secrets.choice("!#%+") + secrets.choice(string.digits)


def conf_form(page_html: str, cycle: Optional[str], hostname: str, password: str) -> Tuple[Optional[Dict[str, str]], Dict[str, Any]]:
    """Form data for ``frmConfigureProduct`` with ``cycle`` (None: the page's
    own choice, set by the caller later) and default options.

    Returns (data or None, info). ``info`` has the product name, its
    description, the cycles on offer and why it can't be configured.
    Selects keep their selected (else first) option, but never pick an option
    that costs extra when a free one exists; checkboxes (add-ons) stay off.
    """
    soup = BeautifulSoup(page_html, "lxml")
    form = soup.select_one("form#frmConfigureProduct")
    title = soup.select_one(".product-info .product-title")
    info_node = soup.select_one(".product-info")
    info: Dict[str, Any] = {
        "name": " ".join(title.get_text(" ", strip=True).split()) if title else "",
        "description": " ".join(info_node.get_text(" ", strip=True).split()) if info_node else "",
        "cycles": {},
        "why": "",
    }
    if form is None:
        info["why"] = "没有商品配置表单"
        return None, info
    data: Dict[str, str] = {}
    for node in form.select("input[name], select[name], textarea[name]"):
        name = str(node.get("name"))
        if node.name == "select":
            options = [
                (str(opt.get("value") or ""), " ".join(opt.get_text(" ", strip=True).split()))
                for opt in node.select("option")
            ]
            if name == "billingcycle":
                info["cycles"] = dict(options)
                data[name] = cycle or (options[0][0] if options else "")
                continue
            chosen = node.select_one("option[selected]")
            value = str(chosen.get("value") or "") if chosen else (options[0][0] if options else "")
            free = [opt for opt in options if "+" not in opt[1]]
            if free and value not in [opt[0] for opt in free]:
                value = free[0][0]
            data[name] = value
            continue
        kind = str(node.get("type") or "text").lower()
        if kind in ("checkbox", "radio"):
            if node.has_attr("checked") and kind == "radio":
                data[name] = str(node.get("value") or "on")
            continue
        data[name] = str(node.get("value") or "")
    if "billingcycle" not in data:
        info["why"] = "页面没有付款周期选项"
        return None, info
    if cycle is not None and cycle not in info["cycles"]:
        info["why"] = "没有%s周期（只有 %s）" % (cycle, "、".join(info["cycles"].values()) or "?")
        return None, info
    if "hostname" in data and not data["hostname"]:
        data["hostname"] = hostname
    if "rootpw" in data and not data["rootpw"]:
        data["rootpw"] = password
    for key in ("ns1prefix", "ns2prefix"):
        if key in data and not data[key]:
            data[key] = key[:3]
    token = soup.select_one("input[name=token]")
    if "token" not in data and token is not None:
        data["token"] = str(token.get("value") or "")
    return data, info


def checkout_form(page_html: str, accept_tos: bool = True) -> Tuple[Optional[Dict[str, str]], Dict[str, Any]]:
    """Form data for ``frmCheckout`` as the page sets it (apply credit on),
    plus the TOS box. Info: today's total and the account balance."""
    soup = BeautifulSoup(page_html, "lxml")
    total_node = soup.select_one("#totalDueToday") or soup.select_one("#totalCartPrice")
    text = soup.get_text(" ", strip=True)
    balance = re.search(r"(?:信用餘額為|信用余额为|credit balance of)\s*(\$\s*[\d,]+(?:\.\d+)?)", text, re.I)
    info: Dict[str, Any] = {
        "total": parse_usd(total_node.get_text(" ", strip=True)) if total_node else None,
        "balance": parse_usd(balance.group(1)) if balance else (0.0 if "applycredit" not in page_html else None),
        "why": "",
    }
    form = soup.select_one("form#frmCheckout")
    if form is None:
        info["why"] = "没有结账表单（购物车可能是空的）"
        return None, info
    data: Dict[str, str] = {}
    for node in form.select("input[name], select[name], textarea[name]"):
        name = str(node.get("name"))
        kind = str(node.get("type") or "text").lower()
        if node.name == "select":
            chosen = node.select_one("option[selected]") or node.select_one("option")
            data[name] = str(chosen.get("value") or "") if chosen else ""
        elif kind == "radio":
            if node.has_attr("checked"):
                data[name] = str(node.get("value") or "")
        elif kind == "checkbox":
            if name == "accepttos":
                if accept_tos:
                    data[name] = "on"
            elif node.has_attr("checked"):
                data[name] = str(node.get("value") or "on")
        elif name.startswith("cc") or name in ("loginemail", "loginpassword"):
            continue  # card fields and the "log in as another user" box
        else:
            data.setdefault(name, str(node.get("value") or node.get_text() or ""))
    return data, info


def invoice_id(url: str, page_html: str = "") -> Optional[str]:
    for source in (url, page_html):
        match = re.search(r"viewinvoice\.php\?id=(\d+)", source or "")
        if match:
            return match.group(1)
    return None


def invoice_status(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    node = soup.select_one(".invoice-status span, .invoice-status")
    text = " ".join((node.get_text(" ", strip=True) if node else "").split())
    if UNPAID.search(text):
        return "Unpaid"
    if REFUNDED.search(text):
        return "Refunded"
    if CANCELLED.search(text):
        return "Cancelled"
    if PAID.search(text):
        return "Paid"
    return text or "?"


def service_rows(page_html: str) -> List[Tuple[int, str, str]]:
    """clientarea.php?action=services: (service id, status, row text), where
    status is the label's status-* class (active, pending, terminated ...)."""
    rows = []
    for row in BeautifulSoup(page_html, "lxml").select("table tbody tr"):
        match = re.search(r"productdetails&(?:amp;)?id=(\d+)", str(row))
        if not match:
            continue
        label = row.select_one(".status, .label")
        classes = [str(value) for value in (label.get("class") or [])] if label else []
        status = next((value[7:] for value in classes if value.startswith("status-")), "")
        rows.append((int(match.group(1)), status, " ".join(row.get_text(" ", strip=True).split())))
    return rows


def _read_env(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for line in path.read_text("utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.strip().split("=", 1)
            values[key.strip()] = value.strip()
    return values


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------

class BoilAutoBuyer:
    def __init__(self, config: Dict[str, Any], args: argparse.Namespace):
        cfg = dict(DEFAULTS)
        cfg.update(config.get("boil_autobuy") or {})
        # Another BOIL account (user, 2026-12-11): ``--account b`` runs the
        # same rules with boil_autobuy.accounts.b laid over them (its own
        # login, files, exits, browser port and trigger queue).
        accounts = cfg.pop("accounts", None) or {}
        account = str(getattr(args, "account", None) or "")
        if account:
            if account not in accounts:
                raise SystemExit("no boil_autobuy.accounts.%s in the config" % account)
            cfg.update(accounts[account] or {})
        self.name = "%s_%s" % (NAME, account) if account else NAME
        self.cfg = cfg
        self.args = args
        self.base_url = str(cfg["base_url"])
        self.targets = list(cfg["targets"])
        self.short_cycles = [str(v) for v in cfg["short_cycles"]]
        self.max_total = float(cfg["max_total"])
        # One-off tests: this cycle only (public test items may lack annually).
        self.force_cycle: Optional[str] = None
        self.marker_path = Path(str(cfg["marker_file"]))
        self.promo_path = Path(str(cfg["promo_file"]))
        self.promos: List[Dict[str, Any]] = self._load_promos()
        # Targets already bought (key -> marker), from their marker files.
        self.done: Dict[str, Dict[str, Any]] = {}
        for target in self.targets:
            try:
                self.done[target["key"]] = json.loads(self.target_marker(target["key"]).read_text("utf-8"))
            except (OSError, ValueError):
                pass
        # Paid orders to re-check, and unpaid invoices still being paid.
        self.followups: List[Dict[str, Any]] = []
        self.pay_hold: Dict[str, float] = {}
        now = time.time()
        for key, record in self.done.items():
            if record.get("state") == "paid":
                times = [float(t) for t in record.get("check_at") or [] if float(t) > now] or [now]
                self.followups.append({"kind": "confirm", "key": key, "times": times, "next": times[0]})
        self.trigger_dir = str(cfg["trigger_dir"])
        self.cookie_path = Path(str(cfg["cookie_file"]))
        account_file = Path(str(cfg["account_file"]))
        account = _read_env(account_file) if account_file.exists() else {}
        self.email = account.get("BOIL_EMAIL", "")
        self.password = account.get("BOIL_PASSWORD", "")
        self.timeout = float(cfg["timeout_seconds"])
        self.session = self._new_session()  # the logged-in line: its cookies are the buy exit's jar
        # Menu checks run logged out, so a hidden page is never seen logged in.
        self.public_session = self._new_session()
        self.parser = BoilcloudProvider({"name": "boilcloud", "base_url": self.base_url})
        self.telegram: Optional[TelegramClient] = None
        credentials = telegram_credentials()
        if credentials["token"] and credentials["chat_id"] and not getattr(args, "no_notify", False):
            self.telegram = TelegramClient(credentials["token"], credentials["chat_id"])
        self.login_problem = ProblemAlert(self.notify)
        self.armed: Dict[str, Dict[str, Any]] = {}
        self.failures: Dict[str, int] = {}
        self.notified: set = set()
        # PIDs / product links that will never match (name, no cycles) ...
        self.dropped: set = set()
        # ... or not at this price (tried again with a new promo code).
        self.price_dropped: set = set()
        self.spacing: Any = cfg["order_spacing_seconds"]
        # Target cards waiting for stock in a public sale group: when each
        # was first seen (time.time()), and which ones each group shows now.
        self.presale_seen: Dict[str, float] = {}
        self.presale: Dict[str, List[str]] = {}
        # (newest invoice id, when read) from a burst warm-up.
        self.known_invoice: Optional[Tuple[Optional[int], float]] = None
        self.invoice_reader: Optional[threading.Thread] = None
        self.invoice_read_at = float("-inf")
        self.last_page_at = float("-inf")
        self.last_login_check = float("-inf")
        self.wake_login, self.wake_login_next = False, float("-inf")  # a sale signal: ready exits log in
        self.blocked_until = float("-inf")
        parse_quiet_hours(cfg["quiet_hours"])  # a typo fails at start
        self.quiet = False
        self.next_tunnel_check = float("-inf")
        # The exits: refreshes always use the main one, a buy the first good one.
        clearance_path = Path(str(cfg["clearance_file"]))
        self.main_exit = Exit(str(cfg["exit_name"]), str(cfg.get("proxy") or "").strip(), clearance_path, main=True,
                              jar_path=self.cookie_path)
        self.exits = [self.main_exit] + [
            Exit(str(item["name"]), str(item["proxy"]).strip(),
                 clearance_path.with_name("%s_%s%s" % (clearance_path.stem, item["name"], clearance_path.suffix)),
                 family=str(item.get("family") or ""), via=str(item.get("via") or ""),
                 jar_path=self.cookie_path.with_name("%s_%s%s" % (self.cookie_path.stem, item["name"],
                                                                  self.cookie_path.suffix)),
                 browser=str(item.get("browser") or ""))
            for item in (cfg["backup_exits"] or []) if self.main_exit.proxy]
        # The configured main exit; after a fail-over it becomes main again
        # once it can be used and no sale is near (see go_home).
        self.home = self.main_exit
        self.exit = self.main_exit
        self._dress(self.public_session, self.main_exit)
        self.session.cookies = self.main_exit.jar
        self._dress(self.session, self.main_exit)
        # The order was stopped to go on through another exit: try it again at once.
        self.retry_now = False
        self.chrome_lock = threading.Lock()
        self.keeper: Optional[threading.Thread] = None
        self.near_sale = False
        self.wake_at: Optional[float] = None  # a staggered wake-up still to come
        self.told_all_challenged = False
        # Set by add_to_cart: the last product page said 缺貨中.
        self.sold_out = False
        # Targets the sale being bought sells (None: not read yet); see reserve_for.
        self.sale_keys: Optional[set] = None
        self.sale_texts: List[str] = []  # the posts that armed the link being tried (see is_sale)
        # Buying in a browser (order_mode: browser): its Chromium, the exit it
        # goes out through, and the thread it belongs to (Playwright's sync
        # API is per thread).
        mode = str(getattr(args, "order_mode", None) or cfg["order_mode"])
        if mode not in ("http", "browser", "camoufox"):
            raise SystemExit("order_mode must be http, browser or camoufox, not %r" % mode)
        self.browser_mode = mode in ("browser", "camoufox")
        self.fox = mode == "camoufox"  # every browser of this account is Camoufox
        # A backup exit may still be Camoufox alone (``browser: camoufox``,
        # user 2026-12-31: B's backup, first tw8525 where plain Chromium kept spinning).
        for exit_ in self.exits:
            if exit_.browser not in ("", "camoufox"):
                raise SystemExit("exit %s: browser can only be camoufox, not %r" % (exit_.name, exit_.browser))
            exit_.fox = self.fox or exit_.browser == "camoufox"
        self.buy_chrome: Any = None
        self.buy_chrome_exit: Optional[Exit] = None
        self.buy_thread: Optional[threading.Thread] = None
        # The second browser (see standby_browser_profile): ready on another
        # exit, or ``repairing`` = a buy browser left to pass a challenge.
        self.standby: Any = None
        self.standby_exit: Optional[Exit] = None
        self.standby_ok = False
        self.repairing = False
        self.repair_clicker: Any = None
        self.repair_since = 0.0
        self.repair_reloaded = False
        self.standby_retry_at = float("-inf")  # monotonic: no new standby before (after a failure)
        self.playwright: Any = None  # shared by the buy and standby browsers (see order_playwright)
        self.stopping = False
        # A one-off test run: a challenge is handled as in a buy.
        self.one_off = bool(getattr(args, "dry_run_url", None) or getattr(args, "tos_probe_url", None)
                            or getattr(args, "check_exits", False))
        self.heartbeat = Heartbeat(
            STATUS_DIR,
            self.name,
            "%s %s" % (self.site_label(), " / ".join(str(t["label"]) for t in self.targets)),
            "各买一台（每个账号）：%s；有官方优惠码就用，余额付款" % "；".join(
                "%s 任意周期挑今日总价最便宜的，不看动态 IP / NAT，余额要全额付清" % t["label"] if t.get("by_total")
                else "%s %s（非 NAT/CGNAT/盲盒）%s%s"
                % (t["label"],
                   "动态 IPv4" + ("（%s 可静态）" % "/".join(t["static_ok"][:1]) if t.get("static_ok") else ""),
                   "活动机只有年付不限价（余额付得清就买），其他" if t.get("sale_annual_any_price") else "",
                   "折合每月 ≤ 同带宽正价的 %g%%（%s）" % (
                       float(t.get("regular_ratio", 0.75)) * 100,
                       "、".join("%gM $%g" % (float(k), float(v)) for k, v in t["regular_month"].items()))
                   if t.get("regular_month") else
                   "只有年付 ≤ $%g/月、%s ≤ $%g/月" % (
                       t["annual_only_month"],
                       "多周期（只看%s）" % "/".join(t["cycles"]) if t.get("cycles") else "多周期",
                       t["any_cycle_month"]))
                for t in self.targets),
            float(cfg["fast_poll_seconds"]),
        )
        self.switch = Switch(Control(STATUS_DIR, self.name), self.marker_path, self.beat)

    # -- plumbing ----------------------------------------------------------
    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})
        proxy = str(self.cfg.get("proxy") or "").strip().replace("socks5://", "socks5h://", 1)
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    def _dress(self, session: requests.Session, exit_: Exit) -> None:
        """Send ``session`` out through ``exit_``, with its clearance and user agent."""
        proxy = exit_.proxy.replace("socks5://", "socks5h://", 1)
        session.proxies.clear()
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        session.headers["User-Agent"] = exit_.ua or UA
        for cookie in [c for c in session.cookies if c.name == "cf_clearance"]:
            session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        if exit_.cookie:
            session.cookies.set("cf_clearance", str(exit_.cookie["value"]),
                                domain=str(exit_.cookie.get("domain") or ".cloud.boil.network"),
                                path=str(exit_.cookie.get("path") or "/"))

    def new_browser(self, profile: str, port: int, exit_: Exit, playwright: Any = None) -> Any:
        """A browser (not started) going out through ``exit_``: Chromium with
        a PAC (only BOIL and Cloudflare's challenge host go through the
        tunnel), or Camoufox through the tunnel; never straight from this
        host, even with the tunnel down. ``playwright``: the one the
        buy and standby browsers share (one per thread). A Camoufox exit
        of a Chromium account keeps its profiles apart (``<profile>_fox``:
        Firefox can't open a Chromium profile) and the account's one identity."""
        proxy = exit_.proxy
        extra = {"playwright": playwright} if playwright is not None else {}
        if exit_.fox:
            from .fox import FoxSession

            if not self.fox:
                profile += FOX_SUFFIX
            return FoxSession(profile, str(self.cfg["fox_identity_file"] or "%s.fox.json" % self.cfg["browser_profile"]),
                              proxy, str(self.cfg["fox_os"]), str(self.cfg["fox_locale"]), str(self.cfg["fox_timezone"]),
                              float(self.cfg["fox_humanize_seconds"] or 0), **extra)
        from .fac_autobuy import ChromeSession, chrome_executable

        args = []
        if proxy:
            args.append("--proxy-pac-url=" + pac_script([urlparse(self.base_url).hostname, "challenges.cloudflare.com"], proxy))
        return ChromeSession(str(self.cfg["chrome_executable"] or "") or chrome_executable(), profile, port, args, **extra)

    def order_playwright(self) -> Any:
        """The Playwright the buy and standby browsers share (accounts with
        backup exits in a browser mode; Playwright allows one per thread),
        started on first use; None: each browser starts its own."""
        if not (self.browser_mode and len(self.exits) > 1):
            return None
        if self.playwright is None:
            from playwright.sync_api import sync_playwright

            self.playwright = sync_playwright().start()
        return self.playwright

    def browser_slot(self, standby: bool) -> Tuple[str, int]:
        """A profile and port no running browser uses: after swaps the buy
        browser may be the one started on the standby's (and the other way)."""
        buy = (str(self.cfg["buy_browser_profile"] or "%s_buy" % self.cfg["browser_profile"]),
               int(self.cfg["buy_browser_port"] or int(self.cfg["browser_port"]) + 1))
        spare = (self.standby_profile(), int(self.cfg["standby_browser_port"] or buy[1] + 1))
        taken = {str(getattr(c, "profile_dir", "")).removesuffix(FOX_SUFFIX) for c in (self.buy_chrome, self.standby)
                 if c is not None}
        for slot in ((spare, buy) if standby else (buy, spare)):
            if str(Path(slot[0])) not in taken:
                return slot
        raise RuntimeError("both browser profiles are in use")

    def clicker(self, exit_: Exit) -> Any:
        """Clicks Cloudflare's box when a challenge stops at it (see
        browser_reload_seconds), counted from the page being open: plain
        Chromium after 6 s (as the FAC buyer; it usually passes by itself in
        ~5 s, and an early click on the spinner only slowed it: 14 and 20 s
        vs a 9 s median on 2026-12-17), gliding the mouse there first.
        ``exit_``: the exit of the browser it clicks in."""
        from .fox import TurnstileClicker

        return TurnstileClicker() if exit_.fox else TurnstileClicker(first=6.0, every=12.0, move=True)

    def save_debug(self, label: str, page: Any) -> None:
        """Keep a stuck challenge page (HTML + screenshot) for a look later."""
        folder = Path(str(self.cfg["debug_dir"]))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            stem = folder / ("%s-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3], self.name, label))
            try:
                text = page.content()
            except Exception:
                text = ""
            stem.with_suffix(".html").write_text(text, "utf-8")
            page.screenshot(path=str(stem.with_suffix(".png")), timeout=5000)
            LOG.info("stuck page saved: %s.png", stem)
            for old in sorted(folder.iterdir(), key=lambda item: item.stat().st_mtime)[:-60]:
                old.unlink()
        except Exception:
            LOG.debug("cannot save the stuck page", exc_info=True)

    def note_browser_ip(self, exit_: Exit, page: Any) -> None:
        """The IP Cloudflare saw from the browser that just passed (one small
        fetch on the same page); the wrong family is sent to Telegram."""
        try:
            text = page.evaluate("() => fetch('/cdn-cgi/trace', {cache: 'no-store', signal: AbortSignal.timeout(3000)})"
                                 ".then(r => r.text())")
        except Exception:
            LOG.debug("cannot read the browser's IP", exc_info=True)
            return
        ip = trace_ip(str(text))
        if not ip:
            return
        if ip != exit_.ip:
            LOG.info("exit %s: Cloudflare sees the browser as %s", exit_.name, ip)
        exit_.ip = ip
        want, kind = str(exit_.family or self.cfg["exit_family"] or ""), ip_kind(ip)
        if want and kind != want and kind not in exit_.told_family:
            exit_.told_family.add(kind)
            label = {"ipv4": "IPv4", "ipv6": "IPv6"}
            self.notify("⚠️ <b>BOIL 出口 %s 走的是 %s</b>（BOIL 看到 %s），应该走 %s。\n"
                        "多半是出口机的 sshd 优先用了 %s（/etc/gai.conf），请检查。"
                        % (html.escape(exit_.name), label[kind], html.escape(ip), label.get(want, want), label[kind]))

    def check_family(self, exit_: Exit) -> None:
        """Plain HTTP challenged on a clearance the browser passed minutes ago:
        in the background, the IP Cloudflare sees from HTTP is compared with
        the browser's. Different (IPv4 vs IPv6, or a new dynamic IP) = the
        clearance can't fit; Telegram says which."""
        age = exit_.age_minutes()
        if not exit_.ip or not exit_.proxy or age is None or age > 5:
            return

        def run() -> None:
            try:
                session = self._new_session()
                self._dress(session, exit_)
                ip = trace_ip(session.get(urljoin(self.base_url, "cdn-cgi/trace"), timeout=10).text)
            except Exception:
                LOG.debug("cannot read the HTTP IP of exit %s", exit_.name, exc_info=True)
                return
            if not ip or ip == exit_.ip:
                LOG.info("exit %s: HTTP is seen as %s too: the IP is not why it was challenged", exit_.name, ip)
                return
            key = "%s>%s" % (exit_.ip, ip)
            LOG.warning("exit %s: browser passed as %s, HTTP is seen as %s", exit_.name, exit_.ip, ip)
            if key in exit_.told_family:
                return
            exit_.told_family.add(key)
            mixed = ip_kind(ip) != ip_kind(exit_.ip)
            self.notify("⚠️ <b>BOIL 出口 %s：浏览器和下单请求的 IP 不一样</b>\n浏览器过验证时：%s\n下单请求：%s\n%s"
                        % (html.escape(exit_.name), html.escape(exit_.ip), html.escape(ip),
                           "IPv4 和 IPv6 混用了，通行证对不上，会一直要验证。" if mixed
                           else "出口的动态 IP 刚换了，下次续通行证就好。"))

        threading.Thread(target=run, name="ip-check", daemon=True).start()

    def use_exit(self, exit_: Exit) -> None:
        """The logged-in line goes out through ``exit_``, with that exit's own
        login (BOIL ties it to the IP, 2026-12-19; on 2026-11-27 it still
        survived AWS -> TCS)."""
        if exit_ is not self.exit:
            LOG.info("buy line: exit %s -> %s", self.exit.name, exit_.name)
        self.exit = exit_
        self.session.cookies = exit_.jar
        self._dress(self.session, exit_)

    @property
    def cart_dirty(self) -> bool:
        """The buy exit's cart may hold something (each login has its own cart)."""
        return self.exit.cart_dirty

    @cart_dirty.setter
    def cart_dirty(self, value: bool) -> None:
        self.exit.cart_dirty = value

    def exit_ok(self, exit_: Exit) -> bool:
        """Good to buy through: not challenged since its renewal, clearance
        not about to end, tunnel up. The main exit needs no clearance while
        Cloudflare has asked for none."""
        if exit_.stale or time.monotonic() < max(exit_.down_until, exit_.blocked_until):
            return False
        age = exit_.age_minutes()
        if age is None:
            return exit_.main
        return age < float(self.cfg["clearance_usable_minutes"])

    def pick_exit(self) -> None:
        """A buy starts on the main exit, or on the first good backup while
        the main one isn't good. A browser account stays on the exit its buy
        browser is on while that one can buy (no going back and forth)."""
        if self.browser_mode and self.buy_chrome is not None and self.buy_chrome_exit is self.exit \
                and self.can_buy_through(self.exit):
            return
        self.use_exit(next((e for e in self.exits if self.exit_ok(e)), self.main_exit))

    def make_main(self, to: Exit) -> None:
        """``to`` becomes the main exit: refreshes, the buy line's first
        choice and the everyday renewals go through it."""
        old = self.main_exit
        if to is old:
            return
        old.main, to.main = False, True
        self.main_exit = to
        self.exits = [to] + [e for e in self.exits if e is not to]
        self._dress(self.public_session, to)
        self.use_exit(to)
        if not self.exit_ok(to) or to.age_minutes() is None:
            to.fresh = "renew"
        LOG.warning("main exit: %s -> %s", old.name, to.name)

    def fail_over(self, exit_: Exit, why: str) -> bool:
        """``exit_`` can't be used for now (blocked by BOIL, or its tunnel is
        down): the main account goes on through the next usable exit, and if
        ``exit_`` was the main one, refreshes do too (user, 2026-12-11: HK99U
        blocked as a sale shows up -> 158 at once). False if none is left."""
        now = time.monotonic()
        nxt = next((e for e in self.exits if e is not exit_
                    and now >= e.blocked_until and now >= e.down_until), None)
        if nxt is None:
            return False
        LOG.warning("exit %s: %s; going on through %s", exit_.name, why, nxt.name)
        if exit_.main:
            self.make_main(nxt)
        elif exit_ is self.exit:
            self.use_exit(nxt)
        return True

    def exit_blocked(self, exit_: Exit, why: str) -> bool:
        """BOIL blocked ``exit_`` (a block page, not a challenge): it rests
        blocked_pause_minutes, and the account goes on through another exit
        (see fail_over). False if none is left: the caller stops everything."""
        minutes = float(self.cfg["blocked_pause_minutes"])
        exit_.blocked_until = time.monotonic() + minutes * 60
        exit_.stale = True
        if not self.fail_over(exit_, "blocked (%s)" % why):
            return False
        if time.monotonic() - exit_.told_blocked > 12 * 3600:
            exit_.told_blocked = time.monotonic()
            self.notify("⛔ <b>BOIL 拦了出口 %s</b>（%s）\n主账号马上改走 %s；%s %g 分钟内不再用，"
                        "之后没在抢购时自动换回。"
                        % (html.escape(exit_.name), html.escape(why), html.escape(self.main_exit.name),
                           html.escape(exit_.name), minutes))
        return True

    def go_home(self) -> None:
        """After a fail-over: the configured main exit takes over again once
        it may be used and no sale is near (its clearance is renewed first)."""
        home = self.home
        now = time.monotonic()
        if (self.main_exit is home or self.armed or self.near_sale
                or now < home.blocked_until or now < home.down_until):
            return
        LOG.info("main exit %s usable again: back to it", home.name)
        self.make_main(home)
        home.fresh = "renew"

    def watch_tunnels(self) -> None:
        """Every tunnel_check_seconds: is each exit's SOCKS port up? Down for
        tunnel_alert_minutes -> TG (not in the quiet hours), back -> TG again."""
        now = time.monotonic()
        if now < self.next_tunnel_check:
            return
        self.next_tunnel_check = now + float(self.cfg["tunnel_check_seconds"])
        for exit_ in self.exits:
            if not exit_.proxy:
                continue
            if exit_.via:
                # An IPv6 relay's own port is always up: it is down with the tunnel it rides on.
                base = next((e for e in self.exits if e.name == exit_.via), None)
                if base is not None and base.tunnel_lost is not None:
                    exit_.down_until = max(exit_.down_until, now + float(self.cfg["tunnel_check_seconds"]) + 5)
                continue
            role = "日常出口" if exit_ is self.home else "备用出口"
            if socks_up(exit_.proxy):
                if exit_.tunnel_lost is not None:
                    minutes = (now - exit_.tunnel_lost) / 60
                    LOG.info("exit %s tunnel back after %.0f min", exit_.name, minutes)
                    if exit_.told_tunnel:
                        self.notify("✅ <b>BOIL 主账号%s %s 的隧道恢复了</b>（断了约 %.0f 分钟）"
                                    % (role, html.escape(exit_.name), minutes))
                exit_.tunnel_lost, exit_.told_tunnel = None, False
                continue
            if exit_.tunnel_lost is None:
                exit_.tunnel_lost = now
                LOG.warning("exit %s tunnel down (%s not answering)", exit_.name, exit_.proxy)
            minutes = (now - exit_.tunnel_lost) / 60
            if exit_.told_tunnel or self.quiet or minutes < float(self.cfg["tunnel_alert_minutes"]):
                continue
            exit_.told_tunnel = True
            others = [e.name for e in self.exits if e is not exit_ and e.proxy and e.tunnel_lost is None]
            self.notify("⚠️ <b>BOIL 主账号%s %s 的隧道断了 %.0f 分钟</b>\n%s 连不上，systemd 还在自动重连"
                        "（多半是那台机器断线或换了 IP）。%s恢复了会再报。"
                        % (role, html.escape(exit_.name), minutes, html.escape(exit_.proxy),
                           "要用时会改走 %s。" % html.escape("、".join(others)) if others
                           else "其他出口也不通：主账号没有可用出口！"))

    def _save_cookies(self) -> None:
        """The buy exit's login, kept for the next start."""
        try:
            self.exit.save_jar()
        except OSError:
            LOG.exception("cannot save the cookies of exit %s", self.exit.name)

    def target_marker(self, key: str) -> Path:
        return self.marker_path.with_name("%s_%s%s" % (self.marker_path.stem, key, self.marker_path.suffix))

    def all_done(self) -> bool:
        return all(target["key"] in self.done for target in self.targets)

    def done_summary(self) -> str:
        return "；".join(
            "%s：%s %s 账单 #%s %s" % (target["label"], d.get("product"), d.get("plan"), d.get("invoice"), d.get("invoice_status"))
            for target in self.targets for d in [self.done.get(target["key"])] if d
        )

    def _load_promos(self) -> List[Dict[str, Any]]:
        try:
            items = json.loads(self.promo_path.read_text("utf-8"))
            return [item for item in items if item.get("code")]
        except (OSError, ValueError, AttributeError, TypeError):
            return []

    def active_codes(self) -> List[str]:
        cutoff = time.time() - float(self.cfg["promo_days"]) * 86400
        return [str(item["code"]) for item in self.promos if float(item.get("at") or 0) >= cutoff][:3]

    def learn_codes(self, codes: Iterable[str], source: str) -> None:
        """Remember BOIL's promo codes (newest first); a new one re-opens price misses."""
        known = {str(item["code"]) for item in self.promos}
        new = [code for code in codes if code not in known]
        if not new:
            return
        self.promos = [{"code": code, "at": time.time(), "source": source} for code in reversed(new)] + self.promos
        self.promos = self.promos[:10]
        try:
            self.promo_path.parent.mkdir(parents=True, exist_ok=True)
            self.promo_path.write_text(json.dumps(self.promos, ensure_ascii=False, indent=2), "utf-8")
        except OSError:
            LOG.exception("cannot save promo codes")
        self.price_dropped.clear()
        LOG.info("promo codes from %s: %s", source, new)
        self.notify("🎟 <b>BOIL 优惠码</b> %s\n来自 %s。之后下单都会先填这个码，再按用码后的价格判断。"
                    % (html.escape("、".join(new)), html.escape(source)))

    def beat(self, **values: Any) -> None:
        # One-off test/login runs must not overwrite the service's status.
        if not (getattr(self.args, "dry_run_url", None) or getattr(self.args, "check_login", False)
                or getattr(self.args, "tos_probe_url", None) or getattr(self.args, "check_exits", False)):
            self.heartbeat.update(**values)

    def site_label(self) -> str:
        """"BOIL" in the bot's buyer list, with the account's label."""
        label = str(self.cfg.get("label") or "")
        return "BOIL·%s" % label if label else "BOIL"

    def notify(self, text: str) -> None:
        label = str(self.cfg.get("label") or "")
        if label:
            # Which account: every message names it (two buyers send alike).
            text = "[%s] %s" % (html.escape(label), text)
        LOG.info("notify: %s", text.replace("\n", " | "))
        if self.telegram is None:
            return
        try:
            self.telegram.send(text)
        except TelegramError:
            LOG.exception("Telegram notification failed")

    def pace(self, spacing: Any = None) -> None:
        """Wait until ``spacing`` (default page_spacing_seconds; a [low, high]
        pair: random) has passed since the last page came back."""
        gap = pick_seconds(self.cfg["page_spacing_seconds"] if spacing is None else spacing)
        wait = gap - (time.monotonic() - self.last_page_at)
        if wait <= 0:
            return
        if self.standby is None or (self.standby_ok and not self.repairing) \
                or threading.current_thread() is not self.buy_thread:
            time.sleep(wait)
            return
        end = time.monotonic() + wait
        while True:  # the browser left on a challenge is helped along meanwhile
            self.tend_standby()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.3, left))

    def request(self, method: str, url: str, spacing: Any = None,
                public: bool = False, referer: Optional[str] = None, **kwargs: Any) -> requests.Response:
        """One request, spaced from the last page (see ``pace``); a block page
        raises BlockedError. ``public``: the logged-out session (refreshes);
        else the logged-in one."""
        self.pace(spacing)
        try:
            return self._request(method, url, public, referer, **kwargs)
        finally:
            self.last_page_at = time.monotonic()

    def _request(self, method: str, url: str, public: bool, referer: Optional[str],
                 **kwargs: Any) -> requests.Response:
        session = self.public_session if public else self.session
        kwargs.setdefault("timeout", self.timeout)
        headers = dict(kwargs.get("headers") or {})
        if referer:
            headers["Referer"] = referer
        if method == "POST":
            headers.setdefault("Origin", self.base_url.rstrip("/"))  # as a browser's form post
        if headers:
            kwargs["headers"] = headers
        response = self._send(session, method, urljoin(self.base_url, url), **kwargs)
        rounds = 0
        while cf_challenge(response):
            # Cloudflare answered, BOIL never saw it: sending it again (even a
            # POST) is safe, through the next exit or once the main one passed.
            rounds += 1
            self.challenged(url, public, rounds)
            response = self._send(session, method, urljoin(self.base_url, url), **kwargs)
        if response.status_code in (403, 429) or is_challenge_page(response.text):
            why = "HTTP %s for %s%s" % (response.status_code, url,
                                        " (Cloudflare challenge)" if cf_challenge(response) else "")
            # Refused before BOIL acted on it: sent again through another exit
            # (a logged-in step: the order starts again there, see moved_on).
            blocked = self.main_exit if public else self.exit
            if self.exit_blocked(blocked, why):
                if not public:
                    self.moved_on(blocked, "被 BOIL 拦了")
                return self._request(method, url, public, referer, **kwargs)
            raise BlockedError(why)
        if not public:
            self._save_cookies()
        return response

    def _send(self, session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Through ``proxy``; if the tunnel is down, through the account's next
        exit, and with none left the error stands: never straight from this
        host (user, 2026-12-20: an account only ever uses its own exits). A
        block page never switches the route."""
        if not session.proxies:
            return session.request(method, url, **kwargs)
        backup = session is self.session and not self.exit.main
        try:
            return session.request(method, url, **kwargs)
        except requests.ConnectionError as exc:
            if method != "GET" and not not_sent(exc):
                raise  # it may have reached BOIL: the checkout's own checks decide
            if backup:
                before = self.exit
                self.exit_down(exc)
                self.moved_on(before, "隧道不通")
            minutes = float(self.cfg["tunnel_down_minutes"])
            main = self.main_exit
            main.down_until = time.monotonic() + minutes * 60
            before = self.exit
            if self.fail_over(main, "tunnel down (%s)" % type(exc).__name__):
                self.notify("⚠️ <b>BOIL 出口 %s 的隧道不通</b>（%s）\n主账号改走 %s，%g 分钟后没在抢购时换回。"
                            % (html.escape(main.name), html.escape(type(exc).__name__),
                               html.escape(self.main_exit.name), minutes))
                if session is self.session:
                    self.moved_on(before, "隧道不通")
                return self._send(session, method, url, **kwargs)
            LOG.warning("tunnel down (%s): exit %s, no other exit, not going direct",
                        type(exc).__name__, main.name)
            if time.monotonic() - main.told_dead > 30 * 60:
                main.told_dead = time.monotonic()
                self.notify("⚠️ <b>BOIL 出口 %s 不通</b>（%s）\n这个号没有别的出口，也不会改从本机直连"
                            "（每个号只走自己的 IP）：出口修好之前这个号抢不了。"
                            % (html.escape(main.name), html.escape(type(exc).__name__)))
            raise

    # -- Cloudflare clearance ------------------------------------------------
    def challenged(self, url: str, public: bool, rounds: int = 1) -> None:
        """Cloudflare asked for its challenge on ``url``. Not a block: while
        links are armed (or in a one-off run) the buy line moves on to the
        next exit with a good clearance; with none left, it waits for the main
        exit, which is renewed nonstop meanwhile (user, 2026-11-28). Otherwise,
        or after challenge_wait_minutes, ChallengeError (nothing was sent)."""
        exit_ = self.main_exit if public else self.exit
        if not exit_.stale:
            self.check_family(exit_)  # a fresh clearance refused: same IP as the browser's?
        exit_.stale = True
        LOG.warning("Cloudflare challenge on %s via exit %s", url, exit_.name)
        if not (self.armed or self.one_off):
            raise ChallengeError("Cloudflare challenge on %s (exit %s)" % (url, exit_.name))
        if rounds > 2 * len(self.exits) + 2:
            # Chromium passes, yet HTTP is still challenged: something else is wrong.
            raise ChallengeError("Cloudflare challenge on %s %d times in a row" % (url, rounds))
        before = self.exit
        if not public and self.next_exit(exit_):
            self.moved_on(before, "要过 Cloudflare 验证")
        self.wait_for_main(url)
        if not public:
            self.use_exit(self.main_exit)
            if self.exit is not before:
                self.moved_on(before, "要过 Cloudflare 验证")

    def moved_on(self, before: Exit, why: str) -> None:
        """The buy line had to leave ``before`` mid-order: the new exit has
        its own login and cart (BOIL ties both to the IP), so the step is not
        sent again there; the order starts again at once (retry_now) from the
        group page. Nothing reached BOIL through ``before`` for this step."""
        self.retry_now = True
        raise ChallengeError("exit %s %s: the order starts again through %s" % (before.name, why, self.exit.name))

    def next_exit(self, after: Exit) -> bool:
        """The buy line moves to the first good backup after ``after``."""
        for exit_ in self.exits[self.exits.index(after) + 1:]:
            if self.exit_ok(exit_):
                LOG.warning("buy line: exit %s can't be used now, going on through %s", after.name, exit_.name)
                self.use_exit(exit_)
                return True
        return False

    def exit_down(self, exc: Exception) -> None:
        """The current backup's tunnel is down: the next exit, else the main one."""
        exit_ = self.exit
        exit_.down_until = time.monotonic() + float(self.cfg["tunnel_down_minutes"]) * 60
        LOG.warning("exit %s tunnel down (%s)", exit_.name, type(exc).__name__)
        if not self.next_exit(exit_):
            self.use_exit(self.main_exit)

    def wait_for_main(self, url: str) -> None:
        """Every exit is challenged: wait until the main one passes again."""
        if not self.told_all_challenged:
            self.told_all_challenged = True
            links = [link for link, entry in self.armed.items() if entry["public"]]
            self.notify("🧩 <b>BOIL：%d 个出口都要过 Cloudflare 验证</b>\n%s\n主出口在一直重新验证，过了就接着下单；"
                        "最多等 %g 分钟。%s"
                        % (len([e for e in self.exits if time.monotonic() >= e.down_until]), html.escape(url),
                           float(self.cfg["challenge_wait_minutes"]),
                           "\n要买也可以自己手动点：\n" + "\n".join(html.escape(link) for link in links) if links else ""))
        main = self.main_exit
        deadline = time.monotonic() + float(self.cfg["challenge_wait_minutes"]) * 60
        while time.monotonic() < deadline and not self.stopping:
            if self.exit_ok(main):
                return
            if self.keeper is not None and self.keeper.is_alive():
                time.sleep(0.5)  # the keeper renews it (urgent: links are armed)
            elif time.monotonic() >= main.next_try:
                self.renew(main, urgent=True)
            else:
                time.sleep(min(1.0, max(0.05, main.next_try - time.monotonic())))
        raise ChallengeError("Cloudflare challenge on %s: no exit passed within %g min"
                             % (url, float(self.cfg["challenge_wait_minutes"])))

    def refresh_clearance(self, exit_: Optional[Exit] = None, keep: bool = False) -> bool:
        """See _refresh_clearance. On the thread that runs the buy browser it
        runs in a helper thread (one Playwright per thread)."""
        if self.buy_chrome is None or threading.current_thread() is not self.buy_thread:
            return self._refresh_clearance(exit_, keep)
        box: List[bool] = []
        helper = threading.Thread(target=lambda: box.append(self._refresh_clearance(exit_, keep)),
                                  name="clearance-once", daemon=True)
        helper.start()
        helper.join()
        return bool(box and box[0])

    def _refresh_clearance(self, exit_: Optional[Exit] = None, keep: bool = False) -> bool:
        """Open the cart page once in a plain Chromium (it passes Cloudflare's
        challenge by itself) through ``exit_`` (default: the main one), then
        give its cf_clearance and user agent to the sessions using that exit.
        Only BOIL and Cloudflare's challenge host go through the tunnel, so
        the clearance matches the IP of every request. One Chromium at a time.
        ``keep``: open it with the exit's current clearance instead of none;
        if Cloudflare still accepts it, it is kept as it is (same end time).
        A block page there blocks the exit (see exit_blocked)."""
        exit_ = exit_ or self.main_exit
        keep = keep and exit_.cookie is not None
        now = time.monotonic()
        if not os.environ.get("DISPLAY"):
            LOG.error("Cloudflare challenge on cart.php, but no DISPLAY for the browser (run under xvfb-run)")
            return False
        old_age = exit_.age_minutes()
        timeout = float(self.cfg["urgent_clearance_timeout_seconds" if self.armed else "clearance_timeout_seconds"])
        cookie = None
        block_title = ""
        with self.chrome_lock:
            chrome = self.new_browser(str(self.cfg["browser_profile"]), int(self.cfg["browser_port"]), exit_)
            # One reload when still stuck (an urgent try is short and starts a new browser instead).
            reload_at = None if self.armed else float(self.cfg["clearance_reload_seconds"])
            try:
                chrome.start()
                # The profile keeps the last cf_clearance: while it is still good
                # Cloudflare lets the page through without a new one, and the
                # "renewed" cookie would be the old one, dying at its old time
                # (2026-11-27 21:54: "renewed", challenged 3 min later).
                chrome.page.context.clear_cookies(name="cf_clearance")
                if keep:
                    # The profile is shared by every exit: put this one's back.
                    chrome.page.context.add_cookies([{key: value for key, value in exit_.cookie.items() if key in (
                        "name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")}])
                chrome.page.goto(urljoin(self.base_url, "cart.php?a=view"), wait_until="domcontentloaded",
                                 timeout=min(40.0, timeout) * 1000)
                opened = time.monotonic()
                clicker = self.clicker(exit_)  # its wait counts from the open page, not the browser start
                # Passed: the cookie is set and the shop's own page is back (on the
                # way the title is briefly a token, and the page navigates).
                deadline = now + timeout
                while time.monotonic() < deadline:
                    time.sleep(1)
                    found = next((item for item in chrome.page.context.cookies(self.base_url)
                                  if item["name"] == "cf_clearance"), None)
                    try:
                        title = chrome.page.title()
                    except Exception:  # navigating
                        title = ""
                    if found is not None and "boilcloud" in title.lower():
                        cookie = found  # only a page that really passed counts
                        break
                    if re.search(r"attention required|access denied|blocked", title, re.I):
                        block_title = title  # a block page, not a challenge
                        break
                    clicker.maybe(chrome.page)
                    if reload_at is not None and time.monotonic() - opened >= reload_at:
                        reload_at = None
                        LOG.warning("Cloudflare's challenge still up after %.0fs (exit %s): reloading once",
                                    time.monotonic() - opened, exit_.name)
                        self.save_debug("renew-%s" % exit_.name, chrome.page)
                        try:
                            chrome.page.reload(wait_until="domcontentloaded", timeout=20000)
                        except Exception:
                            LOG.debug("reload failed", exc_info=True)
                        clicker = self.clicker(exit_)
                if cookie is not None:
                    self.note_browser_ip(exit_, chrome.page)
                elif not block_title:
                    self.save_debug("renew-%s-failed" % exit_.name, chrome.page)
                # The user agent the page really sends (Chrome reduces it to
                # Chrome/N.0.0.0; the clearance is tied to that exact string).
                ua = ""
                for _ in range(5 if cookie is not None else 0):
                    try:
                        ua = str(chrome.page.evaluate("navigator.userAgent"))
                        break
                    except Exception:  # still navigating
                        time.sleep(1)
                if cookie is not None and not ua and exit_.fox:
                    from .fox import load_identity, user_agent

                    ua = user_agent(load_identity(chrome.identity_file, chrome.os_name, chrome.locale, chrome.timezone))
                elif cookie is not None and not ua:
                    full = str(chrome.browser.new_browser_cdp_session().send("Browser.getVersion")["userAgent"])
                    ua = re.sub(r"Chrome/(\d+)[\d.]*", r"Chrome/\1.0.0.0", full)
            except Exception:
                LOG.exception("the browser could not pass the Cloudflare challenge (exit %s)", exit_.name)
            finally:
                chrome.stop()
        if block_title:
            LOG.warning("exit %s: block page in the browser (%s)", exit_.name, block_title)
            self.exit_blocked(exit_, "浏览器打开购物车页被拦：%s" % block_title)
            return False
        if cookie is None:
            LOG.warning("Cloudflare's challenge not passed after %.0fs (exit %s)", time.monotonic() - now, exit_.name)
            return False
        if keep and str(cookie.get("value")) == str(exit_.cookie.get("value")):
            exit_.stale = False
            LOG.info("cf_clearance of exit %s still accepted (%.0f min old): kept, checked in %.0fs",
                     exit_.name, old_age or 0, time.monotonic() - now)
            return True
        exit_.ua, exit_.cookie, exit_.at, exit_.stale = ua, cookie, time.time(), False
        exit_.renew_after = None  # a new random age for the next one
        if exit_.main:
            self._dress(self.public_session, exit_)
        if exit_ is self.exit:
            self._dress(self.session, exit_)
        try:
            exit_.save()
        except OSError:
            LOG.exception("cannot save the clearance")
        LOG.info("cf_clearance renewed in %.0fs (exit %s)%s", time.monotonic() - now, exit_.name,
                 " (the last one was %.0f min old)" % old_age if old_age is not None else "")
        return True

    def renew(self, exit_: Exit, urgent: bool = False) -> bool:
        """One renewal of ``exit_``; a failure sets when to try again."""
        mode, exit_.fresh = exit_.fresh, None  # tried once; a failure leaves the old one in use
        ok = self.refresh_clearance(exit_, keep=(mode == "check"))
        if ok:
            if exit_.alerted:
                self.notify("✅ <b>BOIL 出口 %s 又能过 Cloudflare 验证了</b>" % html.escape(exit_.name))
            exit_.failures, exit_.alerted, exit_.next_try = 0, False, float("-inf")
            if exit_.main:
                self.told_all_challenged = False
            return True
        exit_.failures += 1
        if urgent or (exit_.main and exit_.stale and self.armed):
            exit_.next_try = time.monotonic() + float(self.cfg["urgent_retry_seconds"])
            return False
        steps = [float(m) for m in self.cfg["clearance_backoff_minutes"]] or [2.0]
        minutes = steps[min(exit_.failures, len(steps)) - 1]
        exit_.next_try = time.monotonic() + minutes * 60
        if exit_.failures >= int(self.cfg["clearance_alert_failures"]) and not exit_.alerted:
            exit_.alerted = True
            self.notify("⚠️ <b>BOIL 出口 %s 连续 %d 次过不了 Cloudflare 验证</b>\n%g 分钟后再试。%s"
                        % (html.escape(exit_.name), exit_.failures, minutes,
                           "这期间开抢会先走备用出口。" if exit_.main and len(self.exits) > 1 else
                           "这期间开抢可能要等验证，会慢一些。" if exit_.main else "这期间它不当备用。"))
        return False

    def due_renewal(self) -> Optional[Exit]:
        """The exit to renew now, if any: the main one when challenged or
        before its clearance ends; backups only while a sale may be near."""
        if self.quiet or time.monotonic() < self.blocked_until:
            return None
        near = self.near_sale or bool(self.armed)
        if self.cfg["dormant"] and not near:
            return None
        now = time.monotonic()
        ready = self.ready_exits() if near else []
        for exit_ in self.exits:
            if now < exit_.next_try or now < max(exit_.down_until, exit_.blocked_until):
                continue
            if not exit_.main and exit_ not in ready:
                continue  # only the ready backups (ready_exits) are kept warm
            if exit_.fresh:
                return exit_
            if near:
                limit = float(self.cfg["clearance_renew_near_sale_minutes"])
            else:
                if exit_.renew_after is None:
                    exit_.renew_after = pick_seconds(self.cfg["clearance_renew_minutes"])
                limit = exit_.renew_after
            age = exit_.age_minutes()
            if exit_.main and (exit_.stale or (age is not None and age > limit)):
                return exit_
            if not exit_.main and near and (exit_.stale or age is None or age > limit):
                return exit_
        return None

    def ready_exits(self) -> List[Exit]:
        """The exits kept ready (clearance passed, logged in) while a sale may
        be near: the first ``ready_exits`` in order that can be used now, so
        the next one (an IPv6 line) steps in for one whose tunnel is down,
        that BOIL blocked or that did not pass Cloudflare this time (user,
        2026-12-19: the main account keeps 3 logins, not 6)."""
        limit = int(self.cfg["ready_exits"] or 0) or len(self.exits)
        now = time.monotonic()
        ready: List[Exit] = []
        for exit_ in self.exits:
            if now < max(exit_.down_until, exit_.blocked_until) or exit_.tunnel_lost is not None:
                continue
            if exit_.failures and not self.exit_ok(exit_):
                continue  # did not pass: the next one steps in (still retried if it is the main one)
            ready.append(exit_)
            if len(ready) >= limit:
                break
        return ready

    def keep_clearances(self) -> None:
        """Background thread: renew whatever is due, one Chromium at a time."""
        while not self.stopping:
            time.sleep(1)
            try:
                exit_ = self.due_renewal()
                if exit_ is not None:
                    age = exit_.age_minutes()
                    LOG.info("renewing the clearance of exit %s (%s)", exit_.name, "challenged" if exit_.stale
                             else "%.0f min old" % age if age is not None else "none yet")
                    self.renew(exit_)
            except Exception:
                LOG.exception("clearance keeper failed")

    def wake_delay(self, start: Optional[float] = None) -> float:
        """How long this account waits before waking on an alert window.
        Every account draws the gaps from the same seed (the window's
        ``start``, user 2026-12-18), so slot N waits exactly one gap longer
        than slot N-1: never two accounts in the same second."""
        slot = int(self.cfg["wake_slot"] or 0)
        if not self.cfg["dormant"] or slot <= 0:
            return 0.0
        gap = self.cfg["wake_gap_seconds"]
        if start is None or not isinstance(gap, (list, tuple)):
            return sum(pick_seconds(gap) for _ in range(slot))
        draw = random.Random("boil-wake:%d" % int(start))
        return sum(draw.uniform(float(gap[0]), float(gap[-1])) for _ in range(slot))

    def sale_near(self, near: bool) -> bool:
        """``near`` (a link armed or an alert window open) as this account acts
        on it: the first moment sends the presale signal, after this account's
        wake_delay when only an alert window is open (see wake_slot). False
        while it still waits its turn: no renewal, login or browser yet."""
        if not near:
            self.wake_at = None
        elif not self.near_sale:
            now = time.monotonic()
            if self.wake_at is None:
                self.wake_at = now + (0.0 if self.armed else
                                      self.wake_delay(alert_start(str(self.cfg["alert_file"]))))
                if self.wake_at > now:
                    LOG.info("a sale may be near: waking in %.0fs (slot %s)", self.wake_at - now, self.cfg["wake_slot"])
            if self.armed or now >= self.wake_at:
                self.wake_at = None
                self.presale_signal()
            else:
                near = False
        self.near_sale = near
        return near

    def presale_signal(self) -> None:
        """A sale may be near (an alert window opened or a link was armed):
        every exit gets a fresh clearance at once (the keeper renews them),
        however new its last one, so it lasts the whole sale and was passed
        under whatever Cloudflare setting BOIL has just before the sale
        (user, 2026-12-10). The main exit's one with presale_check_remaining
        minutes left is only checked, never thrown away (user, 2026-12-11).
        Background renewals still cover posts with no warning."""
        left = float(self.cfg["presale_check_remaining_minutes"])
        life = float(self.cfg["clearance_lifetime_minutes"])
        for exit_ in self.exits:
            # Every exit gets its chance again, and every login is checked again
            # (an exit's IP may have changed since, e.g. HK99U's at ~04:00).
            exit_.failures, exit_.login_at = 0, None
        ready = self.ready_exits()
        for exit_ in self.exits:
            if exit_ not in ready:
                exit_.fresh = None  # steps in only for a ready one that can't be used
                continue
            age = exit_.age_minutes()
            keep = exit_.main and not exit_.stale and age is not None and life - age >= left
            exit_.fresh = "check" if keep else "renew"
            exit_.next_try = min(exit_.next_try, time.monotonic())
        LOG.info("a sale may be near: %s", ", ".join("%s %s" % (e.fresh, e.name) for e in ready))
        self.wake_login, self.wake_login_next = True, time.monotonic()  # each ready exit logs in too
        if self.browser_mode:
            try:
                self.buy_browser()  # started now, not at the first order step (no request yet)
            except Exception:
                LOG.exception("cannot start the buy browser")

    # -- login -------------------------------------------------------------
    @staticmethod
    def logged_in(page_html: str) -> bool:
        return "logout" in page_html.lower()

    def login_spacing(self) -> Any:
        """Gaps between the login pages: 1-2 s once a link is armed (a sale
        is on), the normal page gap otherwise (an alert window: no hurry;
        user, 2026-12-19)."""
        return self.cfg["order_spacing_seconds"] if self.armed else None

    def ensure_login(self) -> bool:
        """Logged in through the buy exit (each exit has its own login)."""
        spacing = self.login_spacing()
        exit_ = self.exit
        response = self.request("GET", "clientarea.php", spacing=spacing)
        if "login" not in urlparse(response.url).path and self.logged_in(response.text):
            exit_.login_at = time.monotonic()
            return True
        exit_.login_at = None
        if not self.email or not self.password:
            self.notify("⚠️ <b>BOIL 抢购：没有账号密码</b>（data/boil_account.env）")
            return False
        page = self.request("GET", "login", spacing=spacing)
        token = BeautifulSoup(page.text, "lxml").select_one("form.login-form input[name=token]")
        response = self.request("POST", "login", spacing=spacing, data={
            "token": str(token.get("value")) if token else "",
            "username": self.email, "password": self.password, "rememberme": "on",
        })
        if self.logged_in(response.text):
            LOG.info("logged in to BOIL (exit %s)", exit_.name)
            exit_.login_at = time.monotonic()
            return True
        error = BeautifulSoup(response.text, "lxml").select_one(".login-form .alert-danger, .alert-danger")
        why = error.get_text(" ", strip=True)[:200] if error else "未知原因"
        self.notify("⚠️ <b>BOIL 抢购：登录失败</b>\n%s" % html.escape(why))
        return False

    def check_login(self) -> bool:
        self.last_login_check = time.monotonic()
        ok = self.ensure_login()
        self.beat(login_ok=ok, login_checked_at=_now_iso())
        return ok

    def login_ready(self) -> None:
        """While a sale may be near: each ready exit logged in through its own
        session (BOIL ties the login to the IP), one exit per call, the buy
        exit first, the others once their fresh clearance is in (the normal
        page gaps: no hurry before a sale). While a link is armed and due
        within seconds only the buy exit (the others log in when the order
        moves there, at 1-2 s gaps). A failure is tried again after 30 s."""
        now = time.monotonic()
        if now < max(self.wake_login_next, self.blocked_until):
            return
        ready = self.ready_exits()
        hurry = bool(self.armed) and min(entry["next"] for entry in self.armed.values()) < now + 5
        # Only through a clearance passed for this sale (not one being renewed
        # or challenged: that would only meet Cloudflare's challenge again).
        todo = [e for e in ready if e.login_at is None and e.fresh is None and not e.stale
                and (e is self.exit or (not hurry and self.exit_ok(e)))]
        todo.sort(key=lambda e: e is not self.exit)
        if not todo:
            return
        exit_, back = todo[0], self.exit
        ok = False
        try:
            if exit_ is not back:
                self.use_exit(exit_)
            ok = self.check_login()
        except BlockedError as exc:
            self.blocked(exc)
        except ChallengeError as exc:
            LOG.warning("login through exit %s: %s", exit_.name, exc)
            ok = None  # stale now: logged in once its clearance is renewed
        except Exception:
            LOG.exception("login through exit %s failed", exit_.name)
        finally:
            self.retry_now = False
            if self.exit is not back and back in self.exits:
                self.use_exit(back)
        if ok:
            exit_.login_at = time.monotonic()
            LOG.info("sale may be near: logged in through exit %s", exit_.name)
        elif ok is False:
            self.wake_login_next = time.monotonic() + 30

    def empty_cart(self) -> None:
        """Empty the cart the way its page does: open cart.php?a=view and, if
        anything is in it, post its 清空購物車 form. (A plain GET of
        cart.php?a=empty got a 403 on 2026-11-27: BOIL blocks links a browser
        never opens by itself.)"""
        if not self.cart_dirty:
            return  # emptied already, and nothing added since
        if self.browser_mode and self.buy_chrome is not None:
            self._empty_cart_browser()
            return
        spacing = self.cfg["order_spacing_seconds"]
        view = self.request("GET", "cart.php?a=view", spacing=spacing)
        if not cart_is_empty(view.text):
            form = empty_cart_form(view.text, view.url)
            if form is None:
                raise RuntimeError("购物车页里找不到“清空購物車”的表单")
            self.request("POST", form[0], spacing=spacing, referer=view.url, data=form[1])
        self.cart_dirty = False

    def newest_invoice(self, spacing: Any = None) -> Optional[int]:
        response = self.request("GET", "clientarea.php?action=invoices", spacing=spacing)
        ids = [int(value) for value in re.findall(r"viewinvoice\.php\?id=(\d+)", response.text)]
        return max(ids) if ids else None

    def balance(self) -> Optional[float]:
        response = self.request("GET", "clientarea.php?action=addfunds")
        text = BeautifulSoup(response.text, "lxml").get_text(" ", strip=True)
        # Not "餘額上限" (the balance cap) on the same page.
        match = re.search(r"(?:目前餘額|目前余额|current balance)\s*:?\s*(\$\s*[\d,]+(?:\.\d+)?)", text, re.I)
        return parse_usd(match.group(1)) if match else None

    # -- buying in a browser (order_mode: browser) -----------------------
    def buy_browser(self) -> Any:
        """The buy line's browser (started if needed) going out through the
        current buy exit, with that exit's login and clearance put into it.
        A new exit means another browser (its proxy is set at start): the
        standby one when it is on that exit, else a new one."""
        if self.buy_chrome is not None and (not self.buy_chrome.running or self.buy_chrome_exit is not self.exit):
            if self.standby is not None and self.standby_exit is self.exit and self.standby.running:
                self.promote_standby()
            else:
                self.stop_buy_browser()
        if self.buy_chrome is None:
            exit_ = self.exit
            if self.standby is not None and self.standby_exit is exit_ and self.standby.running:
                self.promote_standby()
            else:
                profile, port = self.browser_slot(standby=False)
                chrome = self.new_browser(profile, port, exit_, self.order_playwright())
                chrome.start()
                chrome.page.set_default_timeout(float(self.cfg["browser_step_timeout_seconds"]) * 1000)
                self.buy_chrome, self.buy_chrome_exit = chrome, exit_
                LOG.info("buy browser started (exit %s)", exit_.name)
            self.buy_thread = threading.current_thread()
        self._cookies_into(self.buy_chrome, self.buy_chrome_exit)
        return self.buy_chrome.page

    def stop_buy_browser(self) -> None:
        if self.buy_chrome is None:
            return
        try:
            self._cookies_from(self.buy_chrome, self.buy_chrome_exit)
        except Exception:
            LOG.exception("cannot read the buy browser's cookies")
        try:
            self.buy_chrome.stop()
        finally:
            self.buy_chrome = self.buy_chrome_exit = None
            if self.standby is None:
                self.buy_thread = None
            LOG.info("buy browser stopped")

    def stop_browsers(self) -> None:
        self.stop_standby()
        self.stop_buy_browser()
        self.buy_thread = None
        if self.playwright is not None:
            try:
                self.playwright.stop()
            except Exception:
                LOG.debug("cannot stop Playwright", exc_info=True)
            self.playwright = None

    def _cookies_into(self, chrome: Any, exit_: Exit) -> None:
        """``exit_``'s login (its own jar) and newest clearance into ``chrome``."""
        cookies = []
        for cookie in exit_.jar:
            if cookie.name == "cf_clearance" or "boil" not in (cookie.domain or ""):
                continue
            item = {"name": cookie.name, "value": cookie.value or "", "domain": cookie.domain,
                    "path": cookie.path or "/", "secure": bool(cookie.secure)}
            if cookie.expires:
                item["expires"] = float(cookie.expires)
            cookies.append(item)
        if exit_.cookie:
            cookies.append({key: value for key, value in exit_.cookie.items() if key in (
                "name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")})
        if cookies:
            chrome.page.context.add_cookies(cookies)

    def _cookies_from(self, chrome: Any, exit_: Optional[Exit]) -> None:
        """``chrome``'s BOIL cookies back to its exit's jar (the login may have
        been renewed); a clearance it passed on its own goes to that exit."""
        if chrome is None or exit_ is None or not chrome.running:
            return
        for item in chrome.page.context.cookies(self.base_url):
            if item["name"] == "cf_clearance":
                if str(item["value"]) != str((exit_.cookie or {}).get("value")):
                    exit_.cookie, exit_.at, exit_.stale, exit_.renew_after = item, time.time(), False, None
                    try:
                        exit_.save()
                    except OSError:
                        LOG.exception("cannot save the clearance")
                    if exit_ is self.exit:
                        self._dress(self.session, exit_)
                    if exit_.main:
                        self._dress(self.public_session, exit_)
                continue
            exit_.jar.set(item["name"], item["value"], domain=item["domain"], path=item["path"])
        try:
            exit_.save_jar()
        except OSError:
            LOG.exception("cannot save the cookies of exit %s", exit_.name)

    def _cookies_into_browser(self) -> None:
        self._cookies_into(self.buy_chrome, self.buy_chrome_exit)

    def _cookies_from_browser(self) -> None:
        self._cookies_from(self.buy_chrome, self.buy_chrome_exit)

    # -- the standby browser (user, 2026-12-19) ---------------------------
    def standby_profile(self) -> str:
        return str(self.cfg["standby_browser_profile"] or "%s_standby" % self.cfg["browser_profile"])

    def can_buy_through(self, exit_: Optional[Exit]) -> bool:
        """Ready for an order right now: clearance good (not being renewed for
        the sale) and logged in there."""
        return (exit_ is not None and exit_.fresh is None and exit_.login_at is not None and self.exit_ok(exit_)
                and (exit_.cookie is not None or not exit_.proxy))

    def standby_wanted(self) -> bool:
        return self.browser_mode and len(self.ready_exits()) > 1

    def standby_target(self) -> Optional[Exit]:
        """The first ready exit other than the buy exit that can buy now."""
        return next((e for e in self.ready_exits() if e is not self.exit and self.can_buy_through(e)), None)

    def keep_standby(self) -> None:
        """Main loop while a sale may be near, for browser accounts with more
        than one ready exit: next to the buy browser, a second browser on the
        next ready exit, logged in there (it opens the account page once). It
        opens only while no renewal browser runs (two browsers an account),
        and is closed when its exit can't be used any more. A browser left to
        pass a challenge (repairing) is helped along (see tend_standby)."""
        if self.standby is not None:
            if not self.standby.running:
                self.stop_standby()
            elif self.repairing or not self.standby_ok:
                self.tend_standby()
            elif self.standby_exit is self.exit or not self.can_buy_through(self.standby_exit):
                LOG.info("standby browser on exit %s not needed or not usable now: closed", self.standby_exit.name)
                self.stop_standby()
            return
        if self.buy_chrome is None or not self.standby_wanted() or time.monotonic() < self.standby_retry_at:
            return
        target = self.standby_target()
        if target is None or self.chrome_lock.locked() or self.due_renewal() is not None:
            return
        self.pace()  # before the browser exists: nothing to tend yet
        profile, port = self.browser_slot(standby=True)
        chrome = self.new_browser(profile, port, target, self.order_playwright())
        chrome.start()
        chrome.page.set_default_timeout(float(self.cfg["browser_step_timeout_seconds"]) * 1000)
        self.buy_thread = threading.current_thread()
        self._cookies_into(chrome, target)
        LOG.info("standby browser started (exit %s)", target.name)
        try:
            chrome.page.goto(urljoin(self.base_url, "clientarea.php"), wait_until="domcontentloaded")
        except Exception:
            LOG.warning("standby browser: account page did not open (exit %s)", target.name, exc_info=True)
        self.last_page_at = time.monotonic()
        self.standby, self.standby_exit, self.standby_ok, self.repairing = chrome, target, False, False
        self.repair_clicker, self.repair_since, self.repair_reloaded = self.clicker(target), time.monotonic(), False
        self.tend_standby()

    def tend_standby(self) -> None:
        """A look at the second browser (between order steps too): past
        Cloudflare's challenge -> usable (its clearance and login read back);
        still on it -> the box clicked, one fresh look at the account page
        after browser_reload_seconds; given up after twice
        browser_challenge_seconds (the keeper renews that exit instead)."""
        chrome, exit_ = self.standby, self.standby_exit
        if chrome is None or exit_ is None or (self.standby_ok and not self.repairing):
            return
        if self.buy_thread is not None and threading.current_thread() is not self.buy_thread:
            return  # Playwright objects belong to the thread that started them
        try:
            page = chrome.page
            title, text, url = page.title(), page.content(), page.url
            if page.evaluate("document.readyState") == "loading":
                return  # half-built: a missing logout link means nothing yet
        except Exception:  # navigating
            return
        if not str(url).startswith(self.base_url):
            return  # not on BOIL yet (about:blank)
        if re.search(r"attention required|access denied|blocked", title, re.I):
            self.stop_standby()
            self.exit_blocked(exit_, "第二个浏览器被拦：%s" % title)
            return
        if text and not browser_challenge(title, url, text):
            if not self.logged_in(text):
                LOG.warning("browser on exit %s is logged out: closed (logged in again first; "
                            "no standby for a minute)", exit_.name)
                exit_.login_at = None
                self.stop_standby()
                self.standby_retry_at = time.monotonic() + 60
                return
            self._cookies_from(chrome, exit_)
            exit_.stale = False
            if self.repairing:
                LOG.info("browser left on exit %s passed Cloudflare after %.0fs: standby again",
                         exit_.name, time.monotonic() - self.repair_since)
            self.standby_ok, self.repairing = True, False
            return
        waited = time.monotonic() - self.repair_since
        if self.repair_clicker is not None:
            self.repair_clicker.maybe(page)
        if waited >= float(self.cfg["browser_reload_seconds"]) and not self.repair_reloaded:
            self.repair_reloaded = True
            LOG.warning("browser on exit %s still on the challenge after %.0fs: opening the account page",
                        exit_.name, waited)
            self.save_debug("standby-%s" % exit_.name, page)
            try:
                page.goto(urljoin(self.base_url, "clientarea.php"), wait_until="commit", timeout=10000)
            except Exception:
                LOG.debug("standby reload failed", exc_info=True)
            self.repair_clicker = self.clicker(exit_)
        elif waited >= 2 * float(self.cfg["browser_challenge_seconds"]):
            LOG.warning("browser on exit %s did not pass in %.0fs: closed", exit_.name, waited)
            exit_.stale = True
            self.stop_standby()
            self.standby_retry_at = time.monotonic() + 60

    def stop_standby(self) -> None:
        if self.standby is None:
            return
        try:
            if self.standby_ok and not self.repairing:
                self._cookies_from(self.standby, self.standby_exit)
        except Exception:
            LOG.exception("cannot read the standby browser's cookies")
        try:
            self.standby.stop()
        finally:
            LOG.info("standby browser stopped (exit %s)", self.standby_exit.name if self.standby_exit else "?")
            self.standby = self.standby_exit = None
            self.standby_ok = self.repairing = False

    def promote_standby(self) -> None:
        """The standby browser becomes the buy browser (its exit is the buy
        exit now); the old buy browser, if Cloudflare holds it, stays to pass
        there (repairing), else it is closed."""
        old, old_exit = self.buy_chrome, self.buy_chrome_exit
        self.buy_chrome, self.buy_chrome_exit = self.standby, self.standby_exit
        self.standby = self.standby_exit = None
        self.standby_ok = self.repairing = False
        if old is not None and old.running and old_exit is not None and old_exit.stale:
            self.standby, self.standby_exit, self.repairing, self.standby_ok = old, old_exit, True, False
            self.repair_clicker, self.repair_since, self.repair_reloaded = self.clicker(old_exit), time.monotonic(), False
        elif old is not None:
            try:
                self._cookies_from(old, old_exit)
                old.stop()
            except Exception:
                LOG.exception("cannot stop the old buy browser")
        LOG.info("buy browser: now the one on exit %s", self.buy_chrome_exit.name)

    def leave_challenge(self) -> None:
        """Cloudflare's challenge in the buy browser (before the order is
        submitted): the order does not wait for it (user, 2026-12-19).
        - the standby browser is ready: the order goes on there at once, and
          the challenged one stays to pass (repairing; ready again after);
        - else another ready exit can buy: the challenged browser stays to pass
          if the second slot is free, else it is closed, and a new browser
          opens on that exit (~2 s);
        - else nothing: the buy browser waits for the challenge itself.
        Leaving raises ChallengeError; the order starts again at once there
        (its own login and cart)."""
        exit_ = self.buy_chrome_exit
        if exit_ is None:
            return
        if self.standby is not None and self.standby_ok and not self.repairing \
                and self.can_buy_through(self.standby_exit):
            exit_.stale = True
            self.use_exit(self.standby_exit)
            self.promote_standby()
            self.moved_on(exit_, "浏览器要过 Cloudflare 验证（留在那边过，订单马上改到第二个浏览器）")
        other = next((e for e in self.ready_exits() if e not in (exit_, self.standby_exit)
                      and self.can_buy_through(e)), None)
        if other is None:
            return
        exit_.stale = True
        chrome = self.buy_chrome
        self.buy_chrome = self.buy_chrome_exit = None
        if self.standby is None:
            self.standby, self.standby_exit, self.repairing, self.standby_ok = chrome, exit_, True, False
            self.repair_clicker, self.repair_since, self.repair_reloaded = self.clicker(exit_), time.monotonic(), False
        else:
            try:
                chrome.stop()
            except Exception:
                LOG.exception("cannot stop the challenged buy browser")
        self.use_exit(other)
        self.moved_on(exit_, "浏览器要过 Cloudflare 验证（订单改到 %s 的新浏览器）" % other.name)

    def _bpage(self, reload_ok: bool = False, leave_ok: bool = True) -> SimpleNamespace:
        """The page the buy browser is on, once it is loaded and past
        Cloudflare's challenge (it passes by itself, or with a click on the
        box). A block page blocks the exit (the link stays armed, next try
        elsewhere). ``reload_ok``: a page this browser opened itself (a GET),
        reloaded once if the challenge stays up browser_reload_seconds; never
        a form post's answer, which a reload could send again. ``leave_ok``:
        before the order is submitted the order moves to another browser or
        exit instead of waiting (see leave_challenge); never after 完成訂購."""
        page = self.buy_chrome.page
        deadline = time.monotonic() + float(self.cfg["browser_challenge_seconds"])
        challenged = False
        clicker = None
        reload_at: Optional[float] = None
        while True:
            try:
                page.wait_for_load_state("domcontentloaded")
                title, text = page.title(), page.content()
            except Exception:  # navigating
                title, text = "", ""
            if re.search(r"attention required|access denied|blocked", title, re.I):
                why = "浏览器下单时被拦：%s" % title
                self.stop_buy_browser()
                if self.exit_blocked(self.exit, why):
                    raise ChallengeError(why)  # nothing ordered: next try through another exit
                raise BlockedError(why)
            if text and not browser_challenge(title, page.url, text):
                if not challenged:
                    break
                # Just off the challenge: the shop's page may still be loading
                # (2026-12-15, Camoufox: read too early -> "no configure form").
                try:
                    page.wait_for_load_state("load")
                    title, text = page.title(), page.content()
                except Exception:
                    title, text = "", ""
                if text and not browser_challenge(title, page.url, text):
                    break
            if not challenged and text:
                challenged = True
                LOG.warning("buy browser: Cloudflare challenge on %s (exit %s)", page.url, self.exit.name)
                clicker = self.clicker(self.exit)
                if reload_ok:
                    reload_at = time.monotonic() + float(self.cfg["browser_reload_seconds"])
            if challenged and leave_ok:
                self.leave_challenge()  # raises when the order can go on elsewhere
                self.tend_standby()     # the other browser may get there first
            if clicker is not None:
                clicker.maybe(page)
            if reload_at is not None and time.monotonic() >= reload_at:
                reload_at = None
                LOG.warning("buy browser: challenge still up after %gs: reloading once",
                            float(self.cfg["browser_reload_seconds"]))
                self.save_debug("buy-%s" % self.exit.name, page)
                try:
                    page.reload(wait_until="domcontentloaded")
                except Exception:
                    LOG.debug("reload failed", exc_info=True)
                clicker = self.clicker(self.exit)
            if time.monotonic() > deadline:
                self.save_debug("buy-%s-failed" % self.exit.name, page)
                self.exit.stale = True
                self.stop_buy_browser()
                raise ChallengeError("Cloudflare challenge in the buy browser not passed in %gs"
                                     % float(self.cfg["browser_challenge_seconds"]))
            time.sleep(0.3)
        self.last_page_at = time.monotonic()
        LOG.debug("buy browser page: %s", page.url)
        return SimpleNamespace(text=text, url=page.url, status_code=200, headers={})

    def _bgoto(self, url: str, spacing: Any = None) -> SimpleNamespace:
        page = self.buy_browser()
        self.pace(spacing)
        page.goto(urljoin(self.base_url, url), wait_until="domcontentloaded")
        return self._bpage(reload_ok=True)

    def _bclick(self, selector: str, arrived: Any, spacing: Any = None) -> SimpleNamespace:
        """Click ``selector`` (spaced like a request) and wait for the page whose URL ``arrived`` accepts."""
        page = self.buy_chrome.page
        self.pace(self.spacing if spacing is None else spacing)
        page.click(selector)
        page.wait_for_url(arrived, wait_until="domcontentloaded")
        return self._bpage()

    def _add_to_cart_browser(self, pid: str, referer: Optional[str]) -> Optional[SimpleNamespace]:
        """As add_to_cart, in the buy browser: the card's own 立即購買 on the
        group page when it is open there, else its link."""
        page = self.buy_browser()
        if self.cart_dirty:
            self._empty_cart_browser()
        self.cart_dirty = True
        self.sold_out = False
        kind, value = classify_url(pid, self.base_url)
        path = urlparse(str(value)).path.rstrip("/") if kind == "product" else ""
        if path and referer and urlparse(page.url).path.rstrip("/") != urlparse(referer).path.rstrip("/"):
            self._bgoto(referer, self.spacing)
        link = page.query_selector('a.btn-order-now[href$="%s"], a[href$="%s"]' % (path, path)) if path else None
        self.pace(self.spacing)
        if link is not None:
            link.click()
            page.wait_for_url(lambda url: urlparse(url).path.rstrip("/") != urlparse(referer or "").path.rstrip("/"),
                              wait_until="domcontentloaded")
        else:
            page.goto(cart_link(self.base_url, pid), wait_until="domcontentloaded")
        response = self._bpage()
        if "a=confproduct" in response.url:
            return response
        if OUT_OF_STOCK.search(BeautifulSoup(response.text, "lxml").get_text(" ", strip=True)):
            LOG.info("pid %s out of stock", pid)
            self.sold_out = True
            self.cart_dirty = False
        else:
            LOG.info("pid %s: no configure page (%s)", pid, response.url)
        return None

    def _configure_browser(self, data: Dict[str, str], spacing: Any) -> str:
        """Fill the configure page as conf_form chose (cycle first: the page
        reloads its options for it), then 繼續. Errors shown, or ""."""
        page = self.buy_chrome.page
        form = "#frmConfigureProduct"
        cycle = page.query_selector('%s select[name="billingcycle"]' % form)
        if cycle is not None and cycle.input_value() != data.get("billingcycle"):
            started = time.monotonic()
            cycle.select_option(str(data["billingcycle"]))
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            LOG.debug("billing cycle %s chosen, page settled in %.1fs", data["billingcycle"], time.monotonic() - started)
        for key, value in data.items():
            if key == "billingcycle":
                continue
            node = page.query_selector('%s [name="%s"]' % (form, key))
            if node is None or not node.is_visible():
                continue
            if node.evaluate("node => node.tagName") == "SELECT":
                if node.input_value() != value:
                    node.select_option(str(value))
            elif node.get_attribute("type") in (None, "text", "password") and not node.input_value() and value:
                node.fill(str(value))
        self.pace(spacing)
        page.click("#btnCompleteProductConfig")  # 繼續
        try:
            page.wait_for_url(lambda url: "a=confproduct" not in url, wait_until="domcontentloaded",
                              timeout=float(self.cfg["browser_step_timeout_seconds"]) * 1000)
        except Exception:
            shown = [node.inner_text().strip() for node in page.query_selector_all(
                "#containerProductValidationErrors, .alert-danger") if node.is_visible()]
            return " ".join(shown) or "繼續之后没有进入购物车"
        return ""

    def _apply_promo_browser(self, code: str) -> None:
        page = self.buy_chrome.page
        self.pace(self.spacing)
        page.fill("#inputPromotionCode", code)
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click('button[name="validatepromo"]')
        response = self._bpage()
        for node in BeautifulSoup(response.text, "lxml").select(".alert-warning, .alert-danger, .alert-success"):
            if "w-hidden" not in (node.get("class") or []):
                LOG.info("promo code %s: %s", code, node.get_text(" ", strip=True)[:200])

    def _submit_browser(self, name: str, accept_tos: bool) -> Optional[SimpleNamespace]:
        """完成訂購 on the checkout page: the balance applied, the TOS box
        ticked (unless a TOS probe). Waits like the HTTP checkout: a TG after
        checkout_alert_seconds, up to checkout_wait_seconds. A challenge after
        the click is passed by the browser (BOIL did not get it)."""
        page = self.buy_chrome.page
        credit = page.query_selector("#useCreditOnCheckout")
        if credit is not None and not credit.is_checked():
            credit.check()
        tos = page.query_selector("#accepttos")
        if tos is not None and tos.is_checked() != accept_tos:
            tos.set_checked(accept_tos, force=True)
        self.pace(self.spacing)
        started = time.monotonic()
        page.click("#btnCompleteOrder")
        alerted = False
        while "a=checkout" in page.url:
            waited = time.monotonic() - started
            shown = [node.inner_text().strip() for node in page.query_selector_all(
                ".checkout-error-feedback, .alert-danger") if node.is_visible() and node.inner_text().strip()]
            if shown or waited >= float(self.cfg["checkout_wait_seconds"]):
                break
            if not alerted and waited >= float(self.cfg["checkout_alert_seconds"]):
                alerted = True
                self.notify(
                    "⏳ <b>BOIL 结账 %d 秒没有回应，请马上手动接手</b>\n%s\n"
                    "先看账单页，有新账单就付那张，别再下一单：%s"
                    % (int(self.cfg["checkout_alert_seconds"]), html.escape(name),
                       html.escape(urljoin(self.base_url, "clientarea.php?action=invoices"))))
            time.sleep(0.2)
        response = self._bpage(leave_ok=False)  # after 完成訂購: never another browser
        self._cookies_from_browser()
        return response

    def _empty_cart_browser(self) -> None:
        """清空購物車 and its 是 in the buy browser."""
        page = self.buy_chrome.page
        spacing = self.cfg["order_spacing_seconds"]
        view = self._bgoto("cart.php?a=view", spacing)
        if not cart_is_empty(view.text):
            self.pace(spacing)
            page.click("#btnEmptyCart")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#modalEmptyCart button.btn-primary")  # 是
            if not cart_is_empty(self._bpage().text):
                raise RuntimeError("购物车没清空")
        self.cart_dirty = False

    # -- one product ---------------------------------------------------------
    def miss(self, pid: str, name: str, target: Dict[str, Any], rule: str, cap: float,
             why: str, quiet: bool) -> str:
        """Not at this price: tell the user once (unless quiet), keep for a new code."""
        LOG.info("pid %s (%s) misses %s %s <= $%g/month: %s", pid, name, target["label"], rule, cap, why)
        key = "price:%s" % pid
        if not quiet and key not in self.notified:
            self.notified.add(key)
            limit = ("折合每月要 ≤ $%g" % cap if cap != float("inf")
                     else "不限价，余额付得清就买" if rule == SALE_ANNUAL_ONLY
                     else "今日总价要 ≤ $%g" % self.max_total)
            if target.get("regular") and cap != float("inf"):
                limit += "（%s正价约 $%g/月 的 %g%%）" % (
                    "%gM " % target["mbps"] if target.get("mbps") else "",
                    target["regular"], float(target.get("regular_ratio", 0.75)) * 100)
            self.notify(
                "💸 <b>BOIL 抢购：%s 价格不符，没有下单</b>\n%s · %s：%s\n%s\n%s"
                % (html.escape(name), html.escape(target["label"]), rule, limit, html.escape(why),
                   html.escape(cart_link(self.base_url, pid)))
            )
        self.price_dropped.add(pid)
        self.empty_cart()
        return OrderResult.DROP

    def add_to_cart(self, pid: str, referer: Optional[str] = None) -> Optional[requests.Response]:
        """Put ``pid`` in an empty cart; its configure page, or None (not orderable)."""
        if self.browser_mode:
            return self._add_to_cart_browser(pid, referer)
        if self.cart_dirty:
            self.empty_cart()
        self.cart_dirty = True
        self.sold_out = False
        response = self.request("GET", cart_link(self.base_url, pid), spacing=self.spacing, referer=referer)
        if "a=confproduct" in response.url:
            return response
        if OUT_OF_STOCK.search(BeautifulSoup(response.text, "lxml").get_text(" ", strip=True)):
            LOG.info("pid %s out of stock", pid)
            self.sold_out = True
            self.cart_dirty = False  # nothing went into the cart
        else:
            LOG.info("pid %s: no configure page (%s)", pid, response.url)
        return None

    def apply_promo(self, code: str, token: str) -> None:
        if self.browser_mode:
            self._apply_promo_browser(code)
            return
        view = urljoin(self.base_url, "cart.php?a=view")
        reply = self.request("POST", "cart.php?a=view", spacing=self.spacing, referer=view,
                             data={"token": token, "promocode": code, "validatepromo": "true"})
        # "您填寫的優惠代碼並不存在。" comes as a warning; hidden alerts are page furniture.
        for node in BeautifulSoup(reply.text, "lxml").select(".alert-warning, .alert-danger, .alert-success"):
            if "w-hidden" not in (node.get("class") or []):
                LOG.info("promo code %s: %s", code, node.get_text(" ", strip=True)[:200])

    def order(self, pid: str, mode: str = "live", quiet: bool = False, referer: Optional[str] = None) -> str:
        """Order ``pid`` (a PID or a store product link) if it is a target at
        its price. ``mode``: live, dry (stop before checkout) or tos (submit
        checkout without the TOS box: WHMCS refuses, no order). ``quiet``:
        misses are only logged, and pages keep the normal spacing."""
        self.spacing = self.cfg["page_spacing_seconds" if quiet else "order_spacing_seconds"]
        response = self.add_to_cart(pid, referer)
        if response is None:
            return OrderResult.WAIT
        _, info = conf_form(response.text, None, str(self.cfg["hostname"]), random_password())
        name = info["name"] or "PID %s" % pid
        target = match_target("%s %s" % (info["name"], info["description"]), self.cfg)
        if target is None or target["key"] in self.done:
            LOG.info("pid %s (%s) is not a target%s", pid, name, " still to buy" if target else "")
            self.dropped.add(pid)
            self.empty_cart()
            return OrderResult.DROP
        if not info["cycles"]:
            self.dropped.add(pid)
            self.empty_cart()
            return self.order_failed(pid, name, info["why"] or "页面没有付款周期选项", final=True)
        codes = self.active_codes()
        sale = self.is_sale(pid, referer, info)
        target = priced_target(target, info["name"], info["description"])
        rule, cap, ranked = plan_cycles(info["cycles"], target, self.short_cycles, bool(codes), sale)
        if codes:
            # A code taking off more than two thirds is not worth the requests.
            ranked = [item for item in ranked if item[1] <= 3 * cap]
        if self.force_cycle:
            ranked = [(self.force_cycle, 0.0)] if self.force_cycle in info["cycles"] else []
        if not ranked:
            cheapest = plan_cycles(info["cycles"], target, self.short_cycles, True, sale)[2]
            why = ("最便宜：%s，折合每月 $%.2f" % (info["cycles"][cheapest[0][0]], cheapest[0][1])
                   if cheapest else "没有可选的周期（%s）" % "、".join(info["cycles"].values()))
            return self.miss(pid, name, target, rule, cap, why, quiet)
        tries = [(cycle, code) for code in (codes or [None]) for cycle, _ in ranked][:int(self.cfg["max_tries"])]
        misses: List[str] = []
        for index, (cycle, code) in enumerate(tries):
            if index:
                response = self.add_to_cart(pid, referer)
                if response is None:
                    return OrderResult.WAIT
            data, _ = conf_form(response.text, cycle, str(self.cfg["hostname"]), random_password())
            if data is None:
                continue
            data["i"] = data.get("i") or parse_qs(urlparse(response.url).query).get("i", ["0"])[0]
            # The page's own steps: the configure form (ajax), the cart, checkout.
            configure_spacing = self.spacing if quiet else self.cfg["configure_spacing_seconds"]
            if self.browser_mode:
                errors = self._configure_browser(data, configure_spacing)
            else:
                reply = self.request("POST", "cart.php?a=confproduct", referer=response.url, spacing=configure_spacing,
                                     headers={"X-Requested-With": "XMLHttpRequest"}, data=dict(data, ajax="1"))
                errors = BeautifulSoup(reply.text, "lxml").get_text(" ", strip=True)
            if errors:
                self.empty_cart()
                return self.order_failed(pid, name, "配置被拒：%s" % errors[:200])
            if self.browser_mode:
                view = self._bpage()  # the configure page went on to the cart by itself
            else:
                # As the page's own script does once 繼續's ajax post is
                # accepted: straight on to the cart, no click and no wait
                # (user, 2026-12-11; was a 1-2 s gap like a click).
                view = self.request("GET", "cart.php?a=view", spacing=0, referer=response.url)
            if code:
                self.apply_promo(code, data.get("token", ""))
            if self.browser_mode:
                page = self._bclick("#checkout", lambda url: "a=checkout" in url)  # 結帳
            else:
                page = self.request("GET", "cart.php?a=checkout", spacing=self.spacing, referer=view.url)
            form, totals = checkout_form(page.text, accept_tos=(mode != "tos"))
            total, balance = totals["total"], totals["balance"]
            label = info["cycles"].get(cycle, cycle) + (" · 优惠码 %s" % code if code else "")
            LOG.info("pid %s %s [%s]: total %s, balance %s", pid, name, label, total, balance)
            if form is None or total is None:
                self.empty_cart()
                return self.order_failed(pid, name, totals["why"] or "读不到今日总价")
            if form.get("custtype") != "existing" or not form.get("account_id"):
                # Logged out: checkout would try to sign up a new customer.
                LOG.warning("checkout is not for the logged-in account; logging in again")
                self.empty_cart()
                self.last_login_check = float("-inf")
                self.ensure_login()
                return OrderResult.WAIT
            per_month = total / CYCLE_MONTHS.get(cycle, 1)
            # max_total holds Japan/USA and the box, not SeedNet: a sale's
            # annual-only one or one within 75% of its regular price (a 500M
            # annual can top $480) is limited by the balance only (user, 2026-12-20).
            over_total = (rule != SALE_ANNUAL_ONLY and not target.get("regular")
                          and total > self.max_total + 0.005)
            if (per_month > cap + 0.005 and not self.force_cycle) or over_total:
                misses.append("%s：今日总价 $%.2f，折合每月 $%.2f" % (label, total, per_month))
                self.empty_cart()
                continue
            # SeedNet first: while it is not bought and the same sale sells
            # it, Japan/USA and the box must leave enough to pay SeedNet's
            # annual cap (nothing unpaid holds stock).
            reserve = self.reserve_for(target, total, balance, pid, referer)
            if (balance is not None and balance + 0.005 < total + reserve) or (target.get("need_balance") and balance is None):
                # BOIL takes stock only at payment: an order the balance can't
                # pay holds nothing. Keep the link armed: bought once topped up.
                key = "balance:%s" % pid
                if key not in self.notified:
                    self.notified.add(key)
                    self.notify(
                        "💰 <b>BOIL 抢购：%s 符合条件，但余额不够全额付款，没有下单</b>\n%s · %s：今日总价 $%.2f"
                        "（每月 $%.2f），余额 %s\nBOIL 付款成功才扣库存，付不了款的订单不算数；%s"
                        "充值后程序会自己再试。\n%s"
                        % (html.escape(name), html.escape(target["label"]), html.escape(label), total, per_month,
                           "$%.2f" % balance if balance is not None else "读不到",
                           ("%s要余额全额付清，而且付完还要留 $%.0f 给 SeedNet。" % (target["label"], reserve)
                            if reserve else "%s要余额全额付清才买。" % target["label"])
                           if target.get("need_balance") else "",
                           html.escape(cart_link(self.base_url, pid)))
                    )
                self.empty_cart()
                return OrderResult.WAIT
            if time.time() < self.pay_hold.get(target["key"], 0.0):
                # An order for this target is still being paid: no second one.
                self.empty_cart()
                return OrderResult.WAIT
            if mode == "dry":
                print("DRY RUN ok: %s, %s, total $%.2f ($%.2f/month), balance %s, checkout fields %s"
                      % (name, label, total, per_month, balance, sorted(form)))
                self.empty_cart()
                return OrderResult.WAIT
            if mode == "tos":
                if self.browser_mode:
                    result = self._submit_browser(name, accept_tos=False)
                else:
                    result = self.request("POST", "cart.php?a=checkout", spacing=self.spacing, data=form,
                                          referer=urljoin(self.base_url, "cart.php?a=checkout"))
                refused = "a=checkout" in result.url and invoice_id(result.url, result.text) is None
                error = BeautifulSoup(result.text, "lxml").select_one(".checkout-error-feedback, .alert-danger")
                print("TOS probe: refused=%s url=%s error=%r" % (
                    refused, result.url, error.get_text(" ", strip=True)[:200] if error else None))
                self.empty_cart()
                return OrderResult.WAIT
            return self.checkout(pid, name, label, form, total, balance, target)
        return self.miss(pid, name, target, rule, cap, "；".join(misses) or "周期选不上", quiet)

    def in_sale_group(self, pid: str, referer: Optional[str]) -> bool:
        """Whether the product is sold in a sale group (festive-offer): its
        store link or the group page it was opened from says so. A bare PID
        says nothing."""
        for url in (pid, referer or ""):
            kind, value = classify_url(url, self.base_url)
            if kind == "product":
                return urlparse(str(value)).path.strip("/").split("/")[1] in self.cfg["sale_groups"]
            if kind == "group":
                return value in self.cfg["sale_groups"]
        return False

    def is_sale(self, pid: str, referer: Optional[str], info: Dict[str, Any]) -> bool:
        """A sale product (user, 2026-12-20): in a sale group, or the post
        that brought its link (BOIL's channel / staff only) or its own name /
        description names a sale (sale_event_words: 聖誕, 跨年, 元旦, 羊年,
        每人限購 ...)."""
        if self.in_sale_group(pid, referer):
            return True
        words = self.cfg["sale_event_words"]
        return any(mentions(text, words) for text in list(self.sale_texts) + [
            "%s %s" % (info.get("name") or "", info.get("description") or "")])

    def reserve_for(self, target: Dict[str, Any], total: float, balance: Optional[float],
                    pid: str, referer: Optional[str]) -> float:
        """What a need_balance target (Japan/USA, the box) must leave in the
        balance: SeedNet's annual cap, only while SeedNet is not bought AND
        this sale sells it too (user, 2026-12-11: a sale is one announcement;
        box only -> the box is bought; box + annual -> annual first). The
        sale's cards: from the group page just read (``sale_keys``), else
        its public group page is read once, only when it matters."""
        if not target.get("need_balance"):
            return 0.0
        caps = {t["key"]: float(t["annual_only_month"]) * 12 for t in self.targets
                if t["key"] not in self.done and not t.get("need_balance")}
        if not caps or (balance is not None and balance + 0.005 >= total + max(caps.values())):
            return max(caps.values(), default=0.0)  # enough either way
        keys = self.sale_keys
        if keys is None:
            kind, value = classify_url(referer or pid, self.base_url)
            group = (urlparse(str(value)).path.strip("/").split("/")[1] if kind == "product"
                     else value if kind == "group" else str(self.cfg["sale_groups"][0]))
            keys = set()
            try:
                page = self.request("GET", urljoin(self.base_url, "store/%s" % group),
                                    spacing=self.spacing, public=True)
                for card in self.parser.parse_category(page.text, page.url, group):
                    found = match_target("%s %s" % (card.name, card.metadata.get("description") or ""), self.cfg)
                    if found is not None:
                        keys.add(found["key"])
            except BlockedError:
                raise
            except Exception:
                LOG.exception("cannot read the sale group %s; keeping SeedNet's money", group)
                keys = set(caps)
            self.sale_keys = keys
        reserve = max((cap for key, cap in caps.items() if key in keys), default=0.0)
        LOG.info("%s: sale sells %s; leaves $%.0f for SeedNet", target["key"], sorted(keys) or "-", reserve)
        return reserve

    def preread_invoice(self) -> None:
        """While a sale may be near: the account's newest invoice id is read
        ahead, in the background (a copy of the logged-in session), so the
        checkout need not read it between the checkout page and 完成訂購 (it
        tells the new invoice apart; ~2 s, user 2026-12-11). Kept
        invoice_cache_seconds; tried at most once a minute."""
        now = time.monotonic()
        cached = self.known_invoice
        if (now - self.invoice_read_at < 60 or now < self.blocked_until
                or (self.invoice_reader is not None and self.invoice_reader.is_alive())
                or (cached is not None and now - cached[1] <= float(self.cfg["invoice_cache_seconds"]) - 60)):
            return
        self.invoice_read_at = now
        session = self._new_session()
        self._dress(session, self.exit)
        for cookie in self.session.cookies:
            if cookie.name != "cf_clearance":
                session.cookies.set_cookie(cookie)
        url = urljoin(self.base_url, "clientarea.php?action=invoices")

        def read() -> None:
            try:
                response = session.get(url, timeout=self.timeout)
                if response.status_code != 200 or cf_challenge(response) or not self.logged_in(response.text):
                    LOG.info("invoice list not read ahead (HTTP %s); the checkout reads it", response.status_code)
                    return
                ids = [int(value) for value in re.findall(r"viewinvoice\.php\?id=(\d+)", response.text)]
                self.known_invoice = (max(ids) if ids else None, time.monotonic())
                LOG.info("newest invoice read ahead: %s", self.known_invoice[0])
            except Exception:
                LOG.exception("cannot read the invoice list ahead")

        self.invoice_reader = threading.Thread(target=read, name="invoice-ahead", daemon=True)
        self.invoice_reader.start()

    def checkout(self, pid: str, name: str, cycle_label: str, form: Dict[str, str],
                 total: float, balance: Optional[float], target: Dict[str, Any]) -> str:
        reader = self.invoice_reader
        if reader is not None and reader.is_alive():
            reader.join(timeout=5)  # started with the sale signal, ~9 s ago
        cached = self.known_invoice
        if cached is not None and time.monotonic() - cached[1] <= float(self.cfg["invoice_cache_seconds"]):
            known = cached[0]  # read ahead (sale signal, or a burst's warm-up)
        else:
            known = self.newest_invoice(self.spacing)
        self.known_invoice = None
        self.beat(state="ordering", detail="正在下单 %s" % name)
        if self.browser_mode:
            response = self._submit_browser(name, accept_tos=True)
            return self._after_checkout(pid, name, cycle_label, response, known, total, balance, target)
        self.pace(self.spacing)  # the submit waits like any other step
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        alerted = False
        started = time.monotonic()
        rounds = 0
        while True:
            future = pool.submit(self._submit_checkout, form)
            response = None
            while True:
                try:
                    response = future.result(timeout=1)
                    break
                except ChallengeError:
                    pool.shutdown(wait=False)
                    raise  # its tunnel refused it (nothing sent): again through the next exit
                except concurrent.futures.TimeoutError:
                    if not alerted and time.monotonic() - started >= float(self.cfg["checkout_alert_seconds"]):
                        alerted = True
                        self.notify(
                            "⏳ <b>BOIL 结账 %d 秒没有回应，请马上手动接手</b>\n%s\n"
                            "先看账单页，有新账单就付那张，别再下一单：%s"
                            % (int(self.cfg["checkout_alert_seconds"]), html.escape(name),
                               html.escape(urljoin(self.base_url, "clientarea.php?action=invoices")))
                        )
                except Exception:
                    LOG.exception("checkout request failed")
                    break
            if response is None or not cf_challenge(response):
                break
            # Cloudflare stopped the submit before BOIL saw it: no order yet,
            # so it is sent again through the next exit (or the main one, once
            # it passed); giving up raises ChallengeError (the link stays armed).
            rounds += 1
            try:
                self.challenged("cart.php?a=checkout", False, rounds)
            except ChallengeError:
                pool.shutdown(wait=False)
                raise
        pool.shutdown(wait=False)
        self.last_page_at = time.monotonic()
        return self._after_checkout(pid, name, cycle_label, response, known, total, balance, target)

    def _after_checkout(self, pid: str, name: str, cycle_label: str, response: Any, known: Optional[int],
                        total: float, balance: Optional[float], target: Dict[str, Any]) -> str:
        self._save_cookies()
        invoice = invoice_id(response.url, response.text) if response is not None else None
        if invoice is None:
            newest = self.newest_invoice()
            if newest is not None and (known is None or newest > known):
                invoice = str(newest)
        if invoice is None:
            why = "结账后没有找到新账单（%s）" % (response.url if response is not None else "请求没有回应")
            return self.order_failed(pid, name, why)
        # The next order of this sale (the box after SeedNet) needs no read.
        self.known_invoice = (int(invoice), time.monotonic())
        self.cart_dirty = False
        return self.record_order(pid, name, cycle_label, invoice, total, balance, target)

    def _submit_checkout(self, form: Dict[str, str]) -> requests.Response:
        """The checkout POST, through the buy line's exit. A backup tunnel that
        refused the connection (nothing sent): the next exit."""
        while True:
            try:
                return self.session.post(
                    urljoin(self.base_url, "cart.php?a=checkout"), data=form,
                    timeout=float(self.cfg["checkout_wait_seconds"]),
                    headers={"Referer": urljoin(self.base_url, "cart.php?a=checkout"),
                             "Origin": self.base_url.rstrip("/")})
            except requests.ConnectionError as exc:
                if self.exit.main or not not_sent(exc):
                    raise
                before = self.exit
                self.exit_down(exc)
                self.moved_on(before, "隧道不通")

    def record_order(self, pid: str, name: str, cycle_label: str, invoice: str,
                     total: float, balance: Optional[float], target: Dict[str, Any]) -> str:
        """An order exists. Only a paid one counts (BOIL takes stock at payment):
        pay it from the balance now; a paid order is then checked again until
        BOIL opens the machine, or refunds / cancels it."""
        invoice_url = urljoin(self.base_url, "viewinvoice.php?id=%s" % invoice)
        status = invoice_status(self.request("GET", invoice_url).text)
        result = {
            "at": _now_iso(), "target": target["key"], "product": name, "pid": pid, "plan": cycle_label,
            "invoice": invoice, "invoice_url": invoice_url, "invoice_status": status,
            "total": total, "balance_before": balance,
        }
        LOG.info("order created: %s", result)
        title = "%s · %s · %s" % (html.escape(target["label"]), html.escape(name), html.escape(cycle_label))
        why = ""
        if status != "Paid":
            self.notify(
                "🛒 <b>BOIL 已下单，但还没付款成功</b>\n%s\n账单 #%s：%s，今日总价 $%.2f\n"
                "BOIL 付款成功才扣库存，程序正在用余额付款，结果马上再发。你也可以直接上去付：%s"
                % (title, invoice, html.escape(status), total, html.escape(invoice_url))
            )
            for _ in range(3):
                why = self.pay_with_credit(invoice_url)
                status = invoice_status(self.request("GET", invoice_url).text)
                if status == "Paid":
                    break
            result.update(invoice_status=status, pay_attempt=why)
        if status != "Paid":
            # Not bought: an unpaid order holds nothing. Keep paying this
            # invoice for a little while, without placing a second order.
            hold = float(self.cfg["pay_retry_seconds"])
            self.pay_hold[target["key"]] = time.time() + hold
            self.followups.append({"kind": "pay", "key": target["key"], "record": result,
                                   "next": time.time() + 10, "until": time.time() + hold})
            self.notify(
                "🚨 <b>BOIL 下单了，但余额付款没成功——没付款就不算抢到，请马上手动付款</b>\n%s\n账单 #%s：%s\n"
                "原因：%s\n%s\n程序 %d 秒内每 10 秒再试一次余额付款，之后继续抢。"
                % (title, invoice, html.escape(status), html.escape(why), html.escape(invoice_url), int(hold))
            )
            return OrderResult.WAIT
        return self.paid(result, target)

    def paid(self, result: Dict[str, Any], target: Dict[str, Any]) -> str:
        """A paid order: counts as bought for now (the target pauses), and is
        checked again after CONFIRM_CHECK_MINUTES."""
        now = time.time()
        times = [now + minutes * 60 for minutes in CONFIRM_CHECK_MINUTES]
        result.update(state="paid", invoice_status="Paid", paid_at=_now_iso(), check_at=times)
        self.pay_hold.pop(target["key"], None)
        marker = self.target_marker(target["key"])
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        self.done[target["key"]] = result
        self.followups.append({"kind": "confirm", "key": target["key"], "times": times, "next": times[0]})
        title = "%s · %s · %s" % (html.escape(target["label"]), html.escape(str(result["product"])),
                                  html.escape(str(result["plan"])))
        self.notify(
            "💳 <b>BOIL 付款成功（余额）</b>\n%s\n账单 #%s：已付款，$%.2f\n%s\n"
            "BOIL 要看付款时的库存：收到 BOIL 的确认邮件、机器开通，才算真正抢到。程序会在 %s 分钟后查订单状态；"
            "BOIL 退款或取消的话会自动继续抢。%s"
            % (title, result["invoice"], float(result["total"]), html.escape(str(result["invoice_url"])),
               "、".join(str(m) for m in CONFIRM_CHECK_MINUTES),
               # The user tops up after a sale, not before (user, 2026-12-20).
               "\n💰 付款后余额约 $%.2f，下次活动前记得充值。" % (float(result["balance_before"]) - float(result["total"]))
               if result.get("balance_before") is not None else "\n💰 下次活动前记得看一下余额、充值。")
        )
        left = [t["label"] for t in self.targets if t["key"] not in self.done]
        if left:
            self.notify("👉 BOIL 抢购继续等：%s" % html.escape("、".join(left)))
            self.beat(result=self.done_summary())
        else:
            self.marker_path.write_text(json.dumps(
                {"at": _now_iso(), "bought": self.done}, ensure_ascii=False, indent=2), encoding="utf-8")
            self.switch.bought(self.done_summary())
        return OrderResult.BOUGHT

    def run_followups(self) -> None:
        """Due re-checks of unpaid invoices and paid orders (also while paused)."""
        now = time.time()
        for item in list(self.followups):
            if item["next"] > now or time.monotonic() < self.blocked_until:
                continue
            try:
                if item["kind"] == "pay":
                    self.follow_payment(item)
                else:
                    self.follow_confirm(item)
            except BlockedError as exc:
                self.blocked(exc)
                return
            except Exception:
                LOG.exception("follow-up of %s failed", item.get("key"))
                item["next"] = time.time() + 60

    def follow_payment(self, item: Dict[str, Any]) -> None:
        record = item["record"]
        target = next(t for t in self.targets if t["key"] == item["key"])
        status = invoice_status(self.request("GET", record["invoice_url"]).text)
        if status == "Paid":
            self.followups.remove(item)
            self.paid(record, target)
            return
        if time.time() >= item["until"]:
            self.followups.remove(item)
            self.pay_hold.pop(item["key"], None)
            self.notify("😶 <b>BOIL 账单 #%s 还是没付款成功（%s），程序放弃这张账单，继续抢</b>\n"
                        "没付款就不算抢到。你要手动付的话：%s"
                        % (record["invoice"], html.escape(status), html.escape(record["invoice_url"])))
            return
        record["pay_attempt"] = self.pay_with_credit(record["invoice_url"])
        item["next"] = time.time() + 10

    def follow_confirm(self, item: Dict[str, Any]) -> None:
        key = item["key"]
        record = self.done.get(key)
        if record is None:
            self.followups.remove(item)
            return
        status = invoice_status(self.request("GET", str(record["invoice_url"])).text)
        rows = service_rows(self.request("GET", "clientarea.php?action=services").text)
        service = None
        if record.get("service_id"):
            service = next((row for row in rows if row[0] == record["service_id"]), None)
        else:
            # The newest service whose line names this product.
            named = [row for row in rows if str(record["product"]) in row[2]]
            service = max(named) if named else None
            if service is not None:
                record["service_id"] = service[0]
        service_status = service[1] if service else "?"
        LOG.info("BOIL order %s: invoice %s, service %s", record["invoice"], status, service_status)
        title = "%s · %s" % (html.escape(key), html.escape(str(record["product"])))
        if status in ("Refunded", "Cancelled") or service_status in LOST_SERVICE:
            self.followups.remove(item)
            self.lost(key, record, "账单：%s，服务：%s" % (status, service_status))
            return
        if service_status == "active":
            self.followups.remove(item)
            record["state"] = "active"
            self.target_marker(key).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            self.notify("🎉 <b>BOIL 开通了：%s</b>\n账单 #%s 已付款，服务已开通（编号 %s）。再看一下有没有 BOIL 的确认邮件。"
                        % (title, record["invoice"], record.get("service_id")))
            return
        item["times"] = [t for t in item["times"] if t > time.time()]
        self.target_marker(key).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        if item["times"]:
            item["next"] = item["times"][0]
            return
        self.followups.remove(item)
        self.notify("⏳ <b>BOIL 付款后 %d 分钟还没开通：%s</b>\n账单 #%s：%s，服务：%s。请看邮件：BOIL 只给抢到的人发确认邮件。"
                    "没抢到（没邮件、被退款）的话，在 TG /autobuy 恢复，程序会继续抢。"
                    % (CONFIRM_CHECK_MINUTES[-1], title, record["invoice"], html.escape(status), service_status))

    def lost(self, key: str, record: Dict[str, Any], why: str) -> None:
        """A paid order BOIL refunded or cancelled: not bought, buy again."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        marker = self.target_marker(key)
        record["state"] = "lost"
        try:
            marker.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(marker), str(marker.with_name("%s-lost-%s%s" % (marker.stem, stamp, marker.suffix))))
        except OSError:
            LOG.exception("cannot move %s aside", marker)
        self.done.pop(key, None)
        if self.marker_path.exists():
            # Everything was bought (buyer paused): resume it.
            self.switch.rearm()
            self.switch.control.set(False, "")
        self.notify("↩️ <b>BOIL 这单没抢到：%s · %s</b>\n%s。付了款但 BOIL 退款或取消了（库存不够）。程序继续抢：%s"
                    % (html.escape(key), html.escape(str(record["product"])), html.escape(why),
                       html.escape("、".join(t["label"] for t in self.targets if t["key"] not in self.done))))

    def pay_with_credit(self, invoice_url: str) -> str:
        """Best effort: WHMCS invoices offer "apply credit" when there is a balance."""
        try:
            page = self.request("GET", invoice_url, spacing=self.cfg["order_spacing_seconds"])
            soup = BeautifulSoup(page.text, "lxml")
            field = soup.select_one('form input[name="applycredit"]')
            if field is None:
                return "账单页没有“使用余额”选项（余额可能不够）"
            form = field.find_parent("form")
            data = {
                str(node.get("name")): str(node.get("value") or "")
                for node in form.select("input[name]")
                if str(node.get("type") or "").lower() not in ("checkbox", "radio") or node.has_attr("checked")
            }
            action = urljoin(invoice_url, str(form.get("action") or invoice_url))
            self.request("POST", action, spacing=self.cfg["order_spacing_seconds"], referer=page.url, data=data)
            return "已提交“使用余额付款”"
        except Exception as exc:  # incl. BlockedError: the user must still hear about it
            LOG.exception("applying credit to %s failed", invoice_url)
            return "余额付款出错：%s" % exc

    def order_failed(self, key: str, name: str, why: str, final: bool = False) -> str:
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        give_up = final or count >= int(self.cfg["max_order_failures"])
        self.notify(
            "❌ <b>BOIL 下单失败</b>：%s\n%s\n%s\n%s"
            % (html.escape(name), html.escape(why),
               html.escape(cart_link(self.base_url, key)),
               "已放弃这个商品。" if give_up else "下一轮重试（第 %d 次）。" % count)
        )
        return OrderResult.DROP if give_up else OrderResult.WAIT

    # -- armed links -----------------------------------------------------------
    def attempt(self, url: str, quiet: bool = False, spacing: Optional[float] = None,
                monitor_only: bool = False) -> str:
        self.pick_exit()
        self.sale_keys = None
        # The posts that armed this link: a sale word in them makes it a sale (is_sale).
        self.sale_texts = list((self.armed.get(url) or {}).get("texts") or [])
        kind, value = classify_url(url, self.base_url)
        if kind == "group" and value:
            # Refresh line: read the group logged out.
            page = self.request("GET", url, spacing=spacing, public=True)
            if "/store/%s" % value not in unquote(page.url):
                self.presale.pop(url, None)
                return OrderResult.WAIT
            cards = self.parser.parse_category(page.text, page.url, value)
            order = {target["key"]: index for index, target in enumerate(self.targets)}
            matching = []
            for card in cards:
                target = match_target("%s %s" % (card.name, card.metadata.get("description") or ""), self.cfg)
                if target is not None and target["key"] not in self.done:
                    # Targets in config order; then the smaller bandwidth, the
                    # lower price, annual cards (likely annual-only) first.
                    matching.append(((order[target["key"]],) + card_order(card), card))
            matching = [card for _, card in sorted(matching, key=lambda item: item[0])]
            # Every target this sale sells, in stock or not (see reserve_for).
            self.sale_keys = {found["key"] for found in (
                match_target("%s %s" % (card.name, card.metadata.get("description") or ""), self.cfg)
                for card in cards) if found is not None}
            LOG.info("group %s: %d cards, %d matching", value, len(cards), len(matching))
            bought = False
            pending = False
            opened = False
            waiting: List[str] = []
            for card in matching:
                # The card's own 立即購買 link, never cart.php?a=add&pid= (BOIL
                # blocks "直链下单" since Black Friday 2026).
                key = str(card.metadata.get("card_url") or card.product_id)
                if key in self.dropped or key in self.price_dropped:
                    continue
                if self.failures.get(key, 0) >= int(self.cfg["max_order_failures"]):
                    continue
                if card.available is False:
                    # Sold out: wait for it, unless only a monitor or code armed this.
                    pending = pending or not quiet
                    if value in self.cfg["sale_groups"]:
                        waiting.append(card.product_id)
                        self.presale_started(card.product_id, card.name, url)
                    continue
                if not opened:
                    # Buy line: open the group logged in, then click the card
                    # (an old cart is emptied before, not between the two).
                    if self.browser_mode:
                        self.buy_browser()
                    self.empty_cart()
                    if self.browser_mode:
                        self._bgoto(url, self.cfg["order_spacing_seconds"])
                    else:
                        self.request("GET", url, spacing=self.cfg["order_spacing_seconds"])
                    opened = True
                result = self.order(key, quiet=quiet, referer=url)
                if result == OrderResult.BOUGHT:
                    bought = True
                    if self.all_done():
                        break
                elif result == OrderResult.WAIT:
                    pending = True
            if waiting and not self.all_done():
                self.presale[url] = waiting
            else:
                self.presale.pop(url, None)
            if bought:
                return OrderResult.BOUGHT
            if monitor_only and not matching:
                return OrderResult.DROP  # the site monitor re-arms it for a target card
            if value in self.cfg["sale_groups"] or pending:
                return OrderResult.WAIT
            return OrderResult.DROP  # a regular group with nothing left to try
        if kind == "pid" and value:
            url = value
        if kind not in ("pid", "product") or url in self.dropped or url in self.price_dropped:
            return OrderResult.DROP
        return self.order(url, quiet=quiet)

    def arm(self, urls: Iterable[str], source: str, public: bool, quiet: Iterable[str] = (),
            text: str = "") -> None:
        now = time.monotonic()
        until = now + float(self.cfg["arm_minutes"]) * 60
        quiet = set(quiet)
        new = []
        for url in urls:
            entry = self.armed.get(url)
            if entry is None:
                self.armed[url] = {"since": now, "until": until, "public": public,
                                   "next": max(now, self.blocked_until),
                                   "hidden_seen": None, "quiet": url in quiet, "sources": {source},
                                   "texts": [text] if text else []}
                new.append(url)
            else:
                entry["until"] = max(entry["until"], until)
                entry.setdefault("sources", set()).add(source)
                if source.startswith("tg-"):
                    # A new post: look now (not at the next 5-min poll), and rush again.
                    entry["next"] = max(now, self.blocked_until)
                    entry.pop("rush_until", None)
                    entry.pop("rush_told", None)
                if text:
                    entry.setdefault("texts", []).append(text)
                if url not in quiet:
                    entry["quiet"] = False
                if public and not entry["public"]:
                    self.make_public(url, "TG 已发布" if source.startswith("tg-") else "已出现在商城菜单")
        if new:
            LOG.info("armed by %s (%s): %s", source, "public" if public else "not public yet", new)

    def make_public(self, url: str, why: str) -> float:
        entry = self.armed[url]
        entry["public"] = True
        now = time.monotonic()
        wait = 0.0 if why == "TG 已发布" else public_wait(
            float(self.cfg["public_delay_seconds"]), entry.get("hidden_seen"), now)
        entry["next"] = now + wait
        LOG.info("%s is public now (%s); ordering in %.1f s", url, why, wait)
        return wait

    def check_public(self, url: str) -> bool:
        """For a group only the site monitor saw: is it in the shop menu yet?"""
        kind, slug = classify_url(url, self.base_url)
        page = self.request("GET", str(self.cfg["menu_url"]), public=True)
        if kind == "group" and slug and group_listed(page.text, slug, self.base_url):
            wait = self.make_public(url, "已出现在商城菜单")
            self.notify("👀 <b>BOIL 活动分组已出现在商城菜单</b>，%s\n%s"
                        % ("马上下单" if wait < 0.5 else "%.0f 秒后下单" % wait, html.escape(url)))
            return True
        self.armed[url]["hidden_seen"] = time.monotonic()
        return False

    def presale_started(self, pid: str, name: str, url: str) -> None:
        """A target card waiting for stock in a public sale group: tell the user once."""
        if pid in self.presale_seen:
            return
        self.presale_seen[pid] = time.time()
        cfg = self.cfg
        open_alert(str(cfg["alert_file"]), "target-card-%s" % pid, 30, 5, hourly=True)
        LOG.info("target card %s (%s) in %s has no stock yet%s", pid, name, url,
                 ": hourly bursts on" if cfg["bursts"] else "")
        # BOIL takes stock only at payment: is the balance enough to pay?
        need = max((float(t["annual_only_month"]) * 12 for t in self.targets
                    if t["key"] not in self.done and not t.get("need_balance")), default=0.0)
        try:
            balance = self.balance()
        except BlockedError:
            raise
        except Exception:
            LOG.exception("cannot read the balance")
            balance = None
        warn = ""
        if balance is not None and balance + 0.005 < need:
            warn = ("\n💰 余额 $%.2f，不够年付上限 $%.0f：BOIL 付款成功才扣库存，余额付不了就不会下单，请先充值。"
                    % (balance, need))
        if cfg["bursts"]:
            plan = ("每个整点（%s 点，台湾时间）前 %d 秒到后 %d 秒每 %g 秒看一次，有货马上下单；最长盯 %g 小时。"
                    % ("%d–%d" % (min(cfg["burst_hours"]), max(cfg["burst_hours"])), int(cfg["burst_lead_seconds"]),
                       int(cfg["burst_tail_seconds"]), float(cfg["burst_seconds"]), float(cfg["burst_max_hours"])))
        else:
            plan = "等 BOIL 的 TG 帖子：一发帖马上下单，没货就每秒看一次，看 %g 秒。" % float(cfg["rush_seconds"])
        self.notify("⏰ <b>BOIL 活动页出现目标商品，还没放货</b>：%s\n%s\n%s%s"
                    % (html.escape(name), html.escape(url), plan, warn))

    def bursting(self, url: str) -> bool:
        """Whether ``url`` shows a target card waiting for stock (within burst_max_hours)."""
        if not self.cfg["bursts"]:
            return False
        limit = float(self.cfg["burst_max_hours"]) * 3600
        return any(time.time() - self.presale_seen.get(pid, 0.0) <= limit for pid in self.presale.get(url, ()))

    def burst_now(self) -> Tuple[bool, float]:
        cfg = self.cfg
        return burst_window(datetime.now(), cfg["burst_minutes"], cfg["burst_hours"],
                            float(cfg["burst_lead_seconds"]), float(cfg["burst_tail_seconds"]))

    def interval_for(self, entry: Dict[str, Any], url: Optional[str] = None) -> float:
        fast = self.switch.interval(float(self.cfg["fast_poll_seconds"]))
        if time.monotonic() - entry["since"] < float(self.cfg["fast_minutes"]) * 60:
            interval = fast
        else:
            interval = max(fast, float(self.cfg["slow_poll_seconds"]))
        if url is not None and self.bursting(url):
            inside, wait = self.burst_now()
            return float(self.cfg["burst_seconds"]) if inside else max(0.5, min(interval, wait))
        return interval

    def blocked(self, exc: Exception) -> None:
        """A block page: no request to BOIL at all for ``blocked_pause_minutes``."""
        minutes = float(self.cfg["blocked_pause_minutes"])
        self.blocked_until = time.monotonic() + minutes * 60
        for item in self.armed.values():
            item["next"] = max(item["next"], self.blocked_until)
        LOG.warning("blocked (%s): pausing %g min", exc, minutes)
        links = [url for url, entry in self.armed.items() if entry["public"]]
        self.notify("⛔ <b>BOIL 抢购：疑似被网站限流</b>\n%s\n暂停 %g 分钟，期间不再访问 BOIL（不换 IP 硬冲）。%s"
                    % (html.escape(str(exc)), minutes,
                       "\n要买请自己手动点：\n" + "\n".join(html.escape(url) for url in links) if links else ""))

    def poll_armed(self) -> bool:
        now = time.monotonic()
        for url in list(self.armed):
            if self.armed[url]["until"] < now:
                LOG.info("disarming %s (window over)", url)
                self.armed.pop(url, None)
        if now < self.blocked_until:
            return False
        due = [url for url, entry in self.armed.items() if entry["next"] <= time.monotonic()]
        # A burst window is open for a group with a target card waiting for stock.
        burst_open = (any(self.armed[url]["public"] and self.bursting(url) for url in due)
                      and self.burst_now()[0])
        fresh = float(self.cfg["burst_lead_seconds"]) + float(self.cfg["burst_tail_seconds"]) + 30
        try:
            if due and any(self.armed[url]["public"] for url in due):
                self.pick_exit()
            # The buy exit's own login (each exit has one): never checked, or not lately.
            checked = (self.exit.login_at if self.exit.login_at is not None else
                       self.last_login_check if self.exit is self.home else float("-inf"))
            since_check = time.monotonic() - checked
            if due and any(self.armed[url]["public"] for url in due) and (
                    since_check > 600 or (burst_open and since_check > fresh)):
                # Warm up: be logged in with an empty cart before the first order
                # (and again as each burst starts). The cart is opened only if it
                # may hold something (user, 2026-12-10: no regular cart checks).
                if not self.check_login():
                    for entry in self.armed.values():
                        entry["next"] = time.monotonic() + 300
                    return False
                self.empty_cart()
            if burst_open and (self.known_invoice is None or time.monotonic() - self.known_invoice[1] > fresh):
                # The checkout won't have to read this during the burst.
                self.known_invoice = (self.newest_invoice(), time.monotonic())
        except BlockedError as exc:
            self.blocked(exc)
            return False
        except ChallengeError as exc:
            LOG.warning("warm-up: %s", exc)
            return False
        for url in due:
            if self.stopping or self.switch.control.paused():
                return False
            entry = self.armed[url]
            try:
                if not entry["public"]:
                    # Hidden so far: never open it while logged in.
                    self.beat(state="watching", detail="等 %s 公开（商城菜单或 TG）" % url)
                    if not self.check_public(url):
                        entry["next"] = time.monotonic() + float(self.cfg["hidden_poll_seconds"])
                    continue
                burst = self.bursting(url) and self.burst_now()[0]
                self.beat(state="watching", detail="%s %s" % ("整点冲刺" if burst else "检查", url))
                spacing = (float(self.cfg["burst_seconds"]) if burst else
                           float(self.cfg["rush_spacing_seconds"]) if self.rushing(entry) else None)
                result = self.attempt(url, quiet=bool(entry.get("quiet")), spacing=spacing,
                                      monitor_only=entry.get("sources") == {"boilcloud_sale"})
                kind = classify_url(url, self.base_url)[0]
                if result == OrderResult.WAIT and (
                        (self.sold_out and kind in ("pid", "product")) or (kind == "group" and self.presale.get(url))):
                    result = self.sold_out_link(url, entry)
            except BlockedError as exc:
                self.blocked(exc)
                return False
            except ChallengeError as exc:
                # Not a block and nothing was sent: the link stays armed.
                LOG.warning("%s: %s", url, exc)
                result = OrderResult.WAIT
                if self.retry_now:
                    # Moved to another exit mid-order: again at once from there.
                    self.retry_now = False
                    entry["next"] = time.monotonic()
                    continue
            except Exception as exc:  # a page changed under us; retry next round
                LOG.exception("attempt on %s failed", url)
                result = OrderResult.WAIT
                if self.failures.get(url, 0) == 0:
                    self.notify("⚠️ <b>BOIL 抢购出错</b>（会重试）\n%s\n%s" % (
                        html.escape(url), html.escape(str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__)))
                self.failures[url] = self.failures.get(url, 0) + 1
            if result == OrderResult.BOUGHT and self.all_done():
                self.armed.clear()
                return True
            if result == OrderResult.DROP:
                self.armed.pop(url, None)
                self.presale.pop(url, None)
            elif url in self.armed:
                entry["next"] = time.monotonic() + (
                    float(self.cfg["rush_spacing_seconds"]) if self.rushing(entry) else self.interval_for(entry, url))
        return False

    def rushing(self, entry: Optional[Dict[str, Any]] = None) -> bool:
        now = time.monotonic()
        entries = [entry] if entry is not None else list(self.armed.values())
        return any(item.get("rush_until", 0.0) > now for item in entries)

    def sold_out_link(self, url: str, entry: Dict[str, Any]) -> str:
        """A posted product link says 缺貨中. BOIL's post can beat the stock
        by a couple of seconds (2026-11-26: post 22:59:58, stock about 23:00:00),
        and the posted link is the most normal way in, so a link from Telegram
        that may be a target is opened again every second for ``rush_seconds``
        (user, 2026-11-27). Otherwise, or after that, it is sold out: dropped.
        A posted group link whose target card has no stock yet: the group is
        read (logged out) every second for as long (user, 2026-11-28), then
        at the usual pace; it stays armed."""
        group = classify_url(url, self.base_url)[0] == "group"
        now = time.monotonic()
        if "rush_until" not in entry:
            if not any(str(source).startswith("tg-") for source in entry.get("sources", ())):
                if group:
                    return OrderResult.WAIT
                LOG.info("%s is sold out; dropped", url)
                return OrderResult.DROP
            if not group and not self.may_be_target(url, entry):
                LOG.info("%s is sold out and not a target; dropped", url)
                return OrderResult.DROP
            entry["rush_until"] = now + float(self.cfg["rush_seconds"])
            LOG.info("%s %s: opening it every %gs for %gs", url,
                     "has a target card without stock" if group else "is sold out",
                     float(self.cfg["rush_spacing_seconds"]), float(self.cfg["rush_seconds"]))
            return OrderResult.WAIT
        if now < entry["rush_until"]:
            return OrderResult.WAIT
        if group:
            if not entry.get("rush_told"):
                entry["rush_told"] = True
                LOG.info("%s: target card still without stock after %gs", url, float(self.cfg["rush_seconds"]))
                self.notify("😶 <b>BOIL 抢购：活动页的目标商品 %g 秒内一直没货</b>\n%s\n之后照常盯着：前 %g 分钟每 %g 秒，"
                            "之后每 %g 分钟看一次。"
                            % (float(self.cfg["rush_seconds"]), html.escape(url), float(self.cfg["fast_minutes"]),
                               float(self.cfg["fast_poll_seconds"]), float(self.cfg["slow_poll_seconds"]) / 60))
            return OrderResult.WAIT
        LOG.info("%s still sold out after %gs; dropped", url, float(self.cfg["rush_seconds"]))
        self.notify("😶 <b>BOIL 抢购：TG 链接 %g 秒内一直缺货，放弃</b>\n%s"
                    % (float(self.cfg["rush_seconds"]), html.escape(url)))
        return OrderResult.DROP

    def may_be_target(self, url: str, entry: Dict[str, Any]) -> bool:
        """Whether a sold-out posted link may be a target. A post naming a
        target with no excluded word: yes. Otherwise its card on the public
        group page decides (a blind box post names 日本 but also 盲盒 / NAT;
        a SeedNet post may say 非 NAT); no card found: yes if the post names a
        target at all (the configure page decides once it has stock)."""
        left = [target for target in self.targets if target["key"] not in self.done]
        texts = [str(text) for text in entry.get("texts") or [] if text]
        if any(target_named(text, target, self.cfg) for text in texts for target in left):
            return True
        kind, value = classify_url(url, self.base_url)
        if kind == "product":
            group = urlparse(str(value)).path.strip("/").split("/")[1]
        else:
            group = str(self.cfg["sale_groups"][0])
        group_url = urljoin(self.base_url, "store/%s" % group)
        page = self.request("GET", group_url, spacing=float(self.cfg["rush_spacing_seconds"]), public=True)
        for card in self.parser.parse_category(page.text, page.url, group):
            card_path = urlparse(str(card.metadata.get("card_url") or "")).path.rstrip("/")
            if (kind == "product" and card_path == urlparse(str(value)).path.rstrip("/")) or (
                    kind == "pid" and card.product_id == str(value)):
                target = match_target("%s %s" % (card.name, card.metadata.get("description") or ""), self.cfg)
                return target is not None and target["key"] not in self.done
        return any(mentions(text, target["include"]) for text in texts for target in left)

    def idle_detail(self) -> str:
        left = "、".join(t["label"] for t in self.targets if t["key"] not in self.done)
        if self.armed:
            return "已触发，正在盯 %d 个链接：%s" % (len(self.armed), "、".join(
                url if entry["public"] else "%s（未公开，只看菜单）" % url
                for url, entry in self.armed.items()))
        return "待命（还要买：%s）：等 BOIL TG 频道/官方账号发链接，或 festive-offer 上架" % left

    def quiet_step(self) -> bool:
        """True in the quiet hours: no BOIL request at all (no polls, renewals,
        login or order checks); TG triggers are dropped, as the relay already
        told the user. On the way out the clearance is renewed and the login
        checked, so the day starts ready (user, 2026-11-28)."""
        spec = str(self.cfg["quiet_hours"])
        if in_quiet_hours(spec):
            if not self.quiet:
                self.quiet = True
                self.armed.clear()
                self.near_sale = False  # a window still open at the end is a new signal
                LOG.info("quiet hours %s (Taiwan): no BOIL requests until they end", spec)
            for trigger in take_triggers(self.trigger_dir):
                source = str(trigger.get("source"))
                if source.startswith("tg-"):
                    self.learn_codes(promo_codes(str(trigger.get("text") or "")), source)
                LOG.info("quiet hours: trigger from %s dropped: %s", source, trigger.get("urls"))
            self.beat(state="watching", detail="夜间暂停（台湾时间 %s）：不访问 BOIL，TG 照常通知" % spec)
            return True
        if self.quiet:
            LOG.info("quiet hours over: renewing the clearance and checking the login")
            self.get_ready("夜间暂停结束")
        return False

    def get_ready(self, why: str) -> None:
        """Renew the main exit's clearance and check the login, then say on
        TG how it went (after a start and when the quiet hours end; user,
        2026-11-29). Nothing is ordered for it. A dormant buyer sends nothing
        to BOIL: it only says on TG that it started."""
        if self.cfg["dormant"]:
            self.quiet = False
            if why == "已启动":
                self.notify(self.dormant_text())
            else:
                LOG.info("%s: dormant, nothing renewed or checked", why)
            return
        renewed = login = None
        if time.monotonic() >= self.blocked_until:
            try:
                renewed = self.renew(self.main_exit)
                self.quiet = False  # only now: the keeper would renew it too
                login = self.check_login()
            except BlockedError as exc:
                self.blocked(exc)
            except Exception:
                LOG.exception("login check (%s) failed", why)
        self.quiet = False
        self.notify(ready_text("BOIL", why, [("Cloudflare 通行证（%s）" % self.main_exit.name, renewed), ("登录", login)],
                               self.ready_state()))

    def dormant_text(self) -> str:
        return ("✅ <b>BOIL 抢购：已启动（休眠）</b>\n平时不访问 BOIL：不续 Cloudflare 通行证、不查登录。"
                "有预兆（提醒窗口）或开抢链接时唤醒：先续通行证、登录，再照常抢。\n%s"
                % html.escape(self.ready_state()))

    def ready_state(self) -> str:
        if self.switch.control.paused():
            return "已暂停：%s" % (self.switch.control.read().get("reason") or "在 Telegram 手动停止")
        if time.monotonic() < self.blocked_until:
            return "被 BOIL 拦了，暂停访问"
        return self.idle_detail()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self.switch.startup(self.marker_result())
        self.beat(state="watching", detail=self.idle_detail())
        login_every = float(self.cfg["login_check_hours"]) * 3600
        # Started in the quiet hours: the keeper must know before its first look.
        if self.quiet_step():
            self.notify(self.dormant_text() if self.cfg["dormant"] else ready_text(
                "BOIL", "已启动", [], "夜间暂停中（台湾时间 %s）：不访问 BOIL，结束时续通行证、"
                                     "查登录后再报一次" % self.cfg["quiet_hours"]))
        elif self.switch.control.paused():
            self.notify(ready_text("BOIL", "已启动", [], self.ready_state()))
        else:
            self.get_ready("已启动")
        self.keeper = threading.Thread(target=self.keep_clearances, name="clearance-keeper", daemon=True)
        self.keeper.start()
        try:
            while not self.stopping:
                self.watch_tunnels()
                if self.quiet_step():
                    time.sleep(1)
                    continue
                self.run_followups()
                if self.switch.hold():
                    take_triggers(self.trigger_dir)  # a paused buyer ignores sightings
                    self.armed.clear()
                    continue
                if self.switch.rearm():
                    for key in list(self.done):
                        marker = self.target_marker(key)
                        if marker.exists():
                            os.replace(str(marker), str(marker.with_name("%s-%s%s" % (
                                marker.stem, datetime.now().strftime("%Y%m%d-%H%M%S"), marker.suffix))))
                    self.done.clear()
                    LOG.info("resumed after a purchase; old markers archived")
                for trigger in take_triggers(self.trigger_dir):
                    source = str(trigger.get("source"))
                    if source.startswith("tg-"):
                        self.learn_codes(promo_codes(str(trigger.get("text") or "")), source)
                    targets = trigger_targets(trigger, self.cfg, self.done)
                    if targets:
                        self.arm(targets, source, trigger_is_public(trigger),
                                 [url for url in targets if quiet_target(url, trigger, self.cfg)],
                                 str(trigger.get("text") or ""))
                    else:
                        LOG.info("trigger from %s arms nothing: %s", trigger.get("source"), trigger.get("urls"))
                # The keeper renews the clearances (backups too while this is set).
                near = self.sale_near(bool(self.armed) or alert_every(str(self.cfg["alert_file"])) is not None)
                if (self.buy_chrome is not None or self.standby is not None) and not near:
                    self.stop_browsers()
                if not near:
                    self.wake_login = False
                elif self.wake_login:  # set by the sale signal
                    self.login_ready()
                    try:
                        self.keep_standby()
                    except Exception:
                        LOG.exception("standby browser failed")
                        self.stop_standby()
                if near:
                    self.preread_invoice()
                self.go_home()
                if self.armed:
                    if self.poll_armed():
                        continue
                elif ((near or not self.cfg["dormant"])
                      and time.monotonic() - self.last_login_check >= login_every
                      and time.monotonic() >= self.blocked_until):
                    try:
                        self.check_login()
                    except BlockedError as exc:
                        self.blocked(exc)
                    except Exception as exc:
                        LOG.exception("login check failed")
                        # Told at once, again every 12 h (user, 12-27).
                        self.login_problem.bad("⚠️ <b>BOIL 抢购：登录检查出错</b>\n%s"
                                               % html.escape(str(exc)[:200]))
                    else:
                        self.login_problem.ok("✅ <b>BOIL 抢购：登录检查恢复正常</b>")
                # The armed links tell the voice guard when a sale is over.
                self.beat(state="watching", detail=self.idle_detail(), armed=sorted(self.armed))
                # Triggers are looked for more often while a sale may be near.
                time.sleep(0.2 if self.rushing() or alert_every(str(self.cfg["alert_file"])) else 1)
        finally:
            self.stop_browsers()
            self.beat(state="stopped", detail="进程已退出")
        return 0

    def marker_result(self) -> str:
        return self.done_summary()

    def _on_signal(self, signum, frame) -> None:  # noqa: ANN001
        self.stopping = True

    # -- one-off commands --------------------------------------------------
    def named_exit(self, name: str) -> Exit:
        for exit_ in self.exits:
            if exit_.name == name:
                return exit_
        raise SystemExit("no exit %r (have: %s)" % (name, ", ".join(e.name for e in self.exits)))

    def check_exits(self) -> int:
        """Logged out, one exit at a time: does the shop page load, does
        Chromium pass the challenge there, and does the cart page then load
        over HTTP? No account is used."""
        gap = float(self.cfg["page_spacing_seconds"])
        bad = 0
        for exit_ in self.exits:
            if exit_.proxy and not socks_up(exit_.proxy):
                # 2026-12-11: 158's tunnel was down and the whole check died on it.
                print("%s: tunnel down (%s not answering), skipped" % (exit_.name, exit_.proxy))
                bad += 1
                continue
            session = self._new_session()
            self._dress(session, exit_)
            try:
                shop = session.get(urljoin(self.base_url, "store/festive-offer"), timeout=self.timeout)
                print("%s: festive-offer HTTP %s%s" % (exit_.name, shop.status_code,
                                                       " (challenge)" if cf_challenge(shop) else ""))
                time.sleep(gap)
                ok = self.refresh_clearance(exit_)
                print("%s: browser %s" % (exit_.name, "passed" if ok else "did NOT pass"))
                time.sleep(gap)
                self._dress(session, exit_)
                cart = session.get(urljoin(self.base_url, "cart.php?a=view"), timeout=self.timeout)
                print("%s: cart page over HTTP %s%s" % (exit_.name, cart.status_code,
                                                        " (challenge)" if cf_challenge(cart) else ""))
                bad += not (ok and cart.status_code == 200 and not cf_challenge(cart))
            except requests.RequestException as exc:
                print("%s: error %s" % (exit_.name, type(exc).__name__))
                bad += 1
            time.sleep(gap)
        return 1 if bad else 0

    def run_once(self, url: str, mode: str) -> int:
        if getattr(self.args, "exit", None):
            self.use_exit(self.named_exit(str(self.args.exit)))
        if not self.check_login():
            print("NOT logged in")
            return 1
        print("logged in; balance:", self.balance())
        kind, value = classify_url(url, self.base_url)
        if kind not in ("pid", "product") or not value:
            raise SystemExit("need a product link or cart.php?a=add&pid=N")
        pid = value
        # Tests use a broad target so a public regular product can stand in.
        self.cfg = dict(self.cfg, ipv4_rule=False, name_exclude=[], targets=[{
            "key": "test", "label": "测试", "include": [""], "annual_only_month": 1e9, "any_cycle_month": 1e9}])
        self.targets = self.cfg["targets"]
        self.done = {}
        if getattr(self.args, "cycle", None):
            self.force_cycle = str(self.args.cycle)
        if self.browser_mode:
            self.buy_browser()  # warm, as when a sale may be near: not timed
        started = time.monotonic()
        referer = getattr(self.args, "referer", None)
        try:
            if referer:  # as attempt(): the group first, logged in, then its card
                self.empty_cart()
                if self.browser_mode:
                    self._bgoto(referer, self.cfg["order_spacing_seconds"])
                else:
                    self.request("GET", referer, spacing=self.cfg["order_spacing_seconds"])
            print("result:", self.order(pid, mode=mode, referer=referer))
        finally:
            print("order flow took %.1fs (%s)" % (time.monotonic() - started,
                                                 "browser" if self.browser_mode else "http"))
            self.stop_browsers()
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--account", help="another BOIL account: boil_autobuy.accounts.<name> over the main settings")
    parser.add_argument("--check-login", action="store_true", help="log in once (if needed) and exit")
    parser.add_argument("--dry-run-url", help="run the order flow on this PUBLIC product up to the checkout page, then empty the cart")
    parser.add_argument("--tos-probe-url", help="like --dry-run-url, then submit checkout WITHOUT the TOS box (WHMCS refuses; no order)")
    parser.add_argument("--cycle", help="with --dry-run-url / --tos-probe-url: billing cycle to test (public test items may lack annually)")
    parser.add_argument("--order-mode", choices=["http", "browser", "camoufox"],
                        help="with --dry-run-url / --tos-probe-url: place the order this way (default: the config's)")
    parser.add_argument("--referer", help="with --dry-run-url / --tos-probe-url: the group page the card is on (opened first)")
    parser.add_argument("--exit", help="with --dry-run-url / --tos-probe-url: start the buy line on this exit (main or a backup's name)")
    parser.add_argument("--check-exits", action="store_true",
                        help="logged out, per exit: shop page, Chromium challenge, cart page over HTTP; then exit")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config(args.config)
    one_off = args.check_login or args.dry_run_url or args.tos_probe_url or args.check_exits
    section = dict(config.get("boil_autobuy") or {})
    if args.account:
        section.update((section.get("accounts") or {}).get(args.account) or {})
    if not one_off and not section.get("enabled"):
        LOG.info("boil_autobuy%s is disabled in the config", " account %s" % args.account if args.account else "")
        return 0
    buyer = BoilAutoBuyer(config, args)
    if args.check_login:
        ok = buyer.check_login()
        print("logged in" if ok else "NOT logged in", "| balance:", buyer.balance() if ok else None)
        return 0 if ok else 1
    if args.check_exits:
        return buyer.check_exits()
    if args.dry_run_url:
        return buyer.run_once(args.dry_run_url, "dry")
    if args.tos_probe_url:
        return buyer.run_once(args.tos_probe_url, "tos")
    return buyer.run()


if __name__ == "__main__":
    raise SystemExit(main())
