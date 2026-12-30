"""DMIT (dmit.io) auto-buyer with its own probe group (user, 2026-12-18).

Target: TYO.AS3.T1.WEE, PID 228, the public regular plan ($36.90 a year),
annual cycle only, today's total at or under ``max_total``. DMIT lets an
order stay unpaid, so the buyer only places the order (no balance needed);
Telegram gets the invoice link and the user pays by hand. One order, then
the buyer pauses itself (marker file; resume from Telegram /autobuy).

Probe group (like BOIL's, user 2026-12-18): three exits take turns opening
the order page logged out, one page per round, in turn. Each IP waits a
random 4.5-6 min after its probe (the user's rule) and rounds stay at least
80-95 s (random) apart, so the three stay staggered: a probe every ~100 s. dmit.io keeps the whole
site behind Cloudflare, so every probe is a browser with its own profile per
exit, which keeps the exit's clearance: a plain Chromium (started directly,
driven over CDP, headed under xvfb) for the three, Camoufox for a standby
stepping in (user, 2026-12-22: a failed exit means Cloudflare got strict,
so the stand-in goes with the new browser; one fixed identity per exit).
A check page's plain "Verify you are human" button is clicked like the box.
The probe tunnels' key only reaches www.dmit.io / dmit.io and Cloudflare's
challenge host; every other request is dropped here. A failed exit is
benched (timeout: 10 min, block page: 60 min) and the standby takes its
turn; Telegram hears about each failure and recovery. DMIT itself blocks
some ranges outright with a "403 Access Restricted" page (BestVM HK 年付 /
TW / JP B on 2026-12-18): such an exit counts as blocked.

The buyer side signs in once in a while (through the buy line, 马年 HiNet
socks :1081) and orders in Camoufox (user, 2026-12-18: the "new browser",
as BOIL accounts C/D; one fixed Windows / zh-TW / Taipei identity in
data/dmit_fox_profile.fox.json); ``order_browser: chromium`` falls back to a
plain Chromium over CDP (profile data/dmit_profile). It is
also woken by triggers: the 30-min dmit monitor seeing PID 228 in stock,
or a DMIT channel post naming T1.WEE (fac_tg_watch). The product is public,
so a sighting is ordered at once (docs/autobuy-lessons.md section 1).

Tokyo CN2 GIA side order (user, 2026-12-22): DMIT may put out a Tokyo CN2
GIA plan at about $238 a year (maybe TYO.Pro.TINY). Once T1.WEE shows in
stock (a probe, the order page, the monitor or a DMIT post) or is bought, a
``gia_hunt`` window opens: right after the T1.WEE attempt, then every minute
for 15 minutes, the buy line reads the PUBLIC store (cart.php, logged in),
takes the Tokyo "Pro" (CN2 GIA) cards in stock, reads each one's annual price
on its order page and orders ONE annual plan whose total is at most $248
(the nearest to $238; no lower limit since the same day, user: "nothing that
good comes cheaper"). Unpaid order + TG invoice, like T1.WEE; its own marker
(data/dmit_autobuy_gia_done.json): one only. In stock but priced outside
the range: told once, not ordered. A product not in the public store is
never ordered (hidden links: notify only).

Order flow (WHMCS, checked 2026-12-18 on the public HKG twin, PID 197):
cart.php?a=add&pid=N -> confproduct (cycle select hidden behind buttons,
annual is the default; SSH key method "paste" + our public key, OS default
Debian 13) -> "繼續" -> cart.php?a=view -> cart.php?a=checkout (Turnstile,
accept ToS, payment method left at its default) -> "完成訂購". A
``--dry-run`` stops at the checkout and submits it WITHOUT the ToS box
ticked: WHMCS refuses and creates no order; the cart is emptied after.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import signal
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from .autobuy_status import BOUGHT_REASON, Control, Heartbeat, ProblemAlert, Switch, ready_text
from .config import load_config, telegram_credentials
from .fac_autobuy import ChromeSession, _read_env, chrome_executable, parse_money
from .fac_trigger import take_triggers
from .fox import TurnstileClicker
from .providers.base import ParseError
from .providers.dmit import DmitProvider, keyword_hit
from .telegram import TelegramClient, TelegramError
from .voice_guard import DEFAULTS as BOIL_SIGNALS, read_signals


LOG = logging.getLogger("dmit_autobuy")
NAME = "dmit"
STATUS_DIR = "data/autobuy"
TRIGGER_DIR = "data/autobuy/dmit_triggers"
DEFAULTS: Dict[str, Any] = {
    "base_url": "https://www.dmit.io/",
    "pid": 228,
    "product_label": "TYO.T1.WEE",
    # The order page's product name must hit one ("a+b" = both parts).
    "name_keywords": ["tyo+wee"],
    "cycle": "annually",
    "max_total": 40.0,
    "account_file": "data/dmit_account.env",
    "ssh_key_file": "data/dmit_vm_ed25519.pub",
    "hostname": "",
    # "camoufox" (user, 2026-12-18) or "chromium" (plain Chromium over CDP).
    "order_browser": "camoufox",
    "fox_profile_dir": "data/dmit_fox_profile",
    "fox_identity_file": "data/dmit_fox_profile.fox.json",
    "fox_os": "windows",
    "fox_locale": "zh-TW",
    "fox_timezone": "Asia/Taipei",
    "fox_humanize_seconds": 0.7,
    "profile_dir": "data/dmit_profile",
    "cdp_port": 9298,
    # The probes' Chromium; set when the venv's Playwright has another build
    # (.venv-fox: Playwright 1.62, Chromium installed for 1.60).
    "chrome_executable": "",
    "proxy": "socks5://127.0.0.1:1081",
    "marker_file": "data/dmit_autobuy_done.json",
    "trigger_dir": TRIGGER_DIR,
    "login_check_hours": 6,
    # Dormant (user, 2026-12-30): no routine login check; the login is
    # checked (and renewed) only when the probes / a trigger wake it to
    # order. DMIT sells restocks without a quantity cap, so the ~30 s this
    # adds don't matter; the 6-hourly check kept running into Cloudflare.
    "dormant": False,
    "page_spacing_seconds": 1,
    "challenge_seconds": 45,
    # Checkout may hang: TG after checkout_alert_seconds, invoice list after checkout_wait_seconds.
    "checkout_alert_seconds": 20,
    "checkout_wait_seconds": 90,
    # A trigger (monitor / TG post) re-checks the page every arm_poll_seconds for arm_minutes.
    "arm_minutes": 5,
    "arm_poll_seconds": 30,
    # Never two order attempts closer than this (a probe seeing stock again, a trigger).
    "attempt_gap_seconds": 60,
    # -- probe group --
    "probe_exits": [],
    "probe_standby": [],
    # Each IP's own wait after its probe, and the least time between two rounds.
    "probe_round_seconds": [80, 95],
    "probe_exit_gap_seconds": [270, 360],
    "probe_exit_retry_seconds": 600,
    "probe_exit_block_seconds": 3600,
    "probe_tunnel_alert_seconds": 600,
    "probe_profile_dir": "data/dmit_probe",
    "probe_cdp_port": 9299,
    # The browser a standby probes with (an exit's own ``browser`` wins).
    "probe_standby_browser": "camoufox",
    "probe_hosts": ["www.dmit.io", "dmit.io", "challenges.cloudflare.com"],
    # While a BOIL sale may be on (an alert window, a link armed or an order
    # going on in any BOIL buyer, as the voice guard reads them), no probe
    # and no routine login check: their browser's memory goes to the BOIL
    # buyers (user, 2026-12-19). Triggers (monitor, TG) are still acted on.
    "pause_for_boil": True,
    "debug_dir": "data/debug/dmit_autobuy",
    # Tokyo CN2 GIA plan at about $238 a year, looked for once T1.WEE is in
    # stock or bought (user, 2026-12-22); see the module docstring.
    "gia_hunt": {
        "enabled": False,
        "label": "东京 CN2 GIA ≈$238 年付",
        "store_path": "cart.php",
        "region": "Tokyo",
        "name_prefix": "TYO",
        # DMIT's CN2 GIA line is "Pro" (T1 = Tier 1, no China route).
        "name_keywords": ["tyo+pro", "tyo+gia", "tyo+cn2"],
        "cycle": "annually",
        "aim": 238.0,
        "min_total": 0.0,  # no lower limit (user, 12-22, was 228)
        "max_total": 248.0,
        "window_minutes": 15,
        "check_seconds": 60,
        "max_candidates": 4,
        "marker_file": "data/dmit_autobuy_gia_done.json",
    },
}
INVOICE_ID = re.compile(r"viewinvoice\.php\?id=(\d+)")
ORDER_NUMBER = re.compile(r"(?:訂單編號|订单编号|Order Number)\D{0,20}(\d{5,})", re.I)
TOS_ERROR = re.compile(r"服務條款|服务条款|terms of service", re.I)
CHECK_PAGE = re.compile(r"<title>\s*(just a moment|请稍候|請稍候)", re.I)


# --------------------------------------------------------------------------
# Pure helpers (unit tested)

def cart_total(text: str) -> Optional[float]:
    """The cart total of a cart/checkout page text: "購物車金額合計: $36.90 USD"
    in Chinese, "TOTAL DUE TODAY: $36.90 USD" in English (Camoufox gets English)."""
    for label in (r"購物車金額合計|购物车金额合计", r"Total Due Today|今日應付|今日应付"):
        match = re.search(r"(?:%s)\s*:?\s*(\$[\d,]+(?:\.\d+)?)" % label, text, re.I)
        if match:
            return parse_money(match.group(1))
    return None


def complete_ids(page_html: str) -> Tuple[Optional[str], Optional[str]]:
    """(order number, invoice id) shown on the order-complete page."""
    text = re.sub(r"<[^>]+>", " ", page_html)
    order = ORDER_NUMBER.search(text)
    invoice = INVOICE_ID.search(page_html)
    return (order.group(1) if order else None, invoice.group(1) if invoice else None)


def gia_candidates(products: List[Any], hunt: Dict[str, Any], exclude_pid: int) -> List[Any]:
    """The store cards worth opening: in stock, in the hunt's region, a CN2
    GIA ("Pro") name, not the T1.WEE target itself."""
    prefix = str(hunt.get("name_prefix") or "").lower()
    region = str(hunt.get("region") or "").lower()
    out = []
    for product in products:
        name = str(product.name or "")
        if not product.available or str(product.product_id) == str(exclude_pid):
            continue
        if not ((region and str(product.region or "").lower() == region) or (prefix and name.lower().startswith(prefix))):
            continue
        if keyword_hit(name, [str(value) for value in hunt["name_keywords"]]):
            out.append(product)
    return out[: int(hunt.get("max_candidates") or 4)]


def price_range(low: float, high: float) -> str:
    return "$%g–%g" % (low, high) if low > 0 else "≤ $%g" % high


def gia_pick(prices: List[Tuple[Any, str, float]], hunt: Dict[str, Any]) -> Optional[Tuple[Any, str, float]]:
    """The (pid, name, annual price) inside min..max, nearest to the aim."""
    low, high, aim = float(hunt["min_total"]), float(hunt["max_total"]), float(hunt["aim"])
    inside = [item for item in prices if low <= item[2] <= high]
    return min(inside, key=lambda item: abs(item[2] - aim)) if inside else None


def round_gap(span: Any, rng: Callable[[float, float], float] = random.uniform) -> float:
    low, high = (float(value) for value in span)
    return rng(low, high)


class ExitFault(RuntimeError):
    def __init__(self, reason: str, blocked: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.blocked = blocked


class Target:
    """What one order goes for: T1.WEE (the main target) or the GIA plan."""

    def __init__(self, pid: int, label: str, keywords: List[str], cycle: str, max_total: float,
                 marker_path: Path, min_total: float = 0.0, gia: bool = False):
        self.pid, self.label, self.keywords, self.cycle = int(pid), label, list(keywords), cycle
        self.max_total, self.min_total, self.marker_path, self.gia = float(max_total), float(min_total), marker_path, gia


class ProbeExit:
    def __init__(self, item: Dict[str, Any], role: str):
        self.name = str(item["name"])
        self.proxy = str(item["proxy"])
        parts = urlsplit(self.proxy)
        self.address = (parts.hostname or "127.0.0.1", parts.port or 1080)
        self.slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-") or str(self.address[1])
        self.role = role
        # "chromium" or "camoufox"; a standby defaults to probe_standby_browser.
        self.browser = str(item.get("browser") or "").lower()
        self.fox_timezone = str(item.get("fox_timezone") or "")
        self.last_used = float("-inf")
        self.gap = 0.0  # this IP's own wait after its last probe (drawn each time)
        self.down_until = float("-inf")
        self.down = False
        self.tunnel_down_since: Optional[float] = None
        self.tunnel_told = False

    def __repr__(self) -> str:
        return "ProbeExit(%s)" % self.name


class ProbeGroup:
    """Exits taking turns; picks who probes next and keeps the TG notices."""

    def __init__(self, cfg: Dict[str, Any], tell: Callable[[str], None],
                 clock: Callable[[], float] = time.monotonic,
                 rng: Callable[[float, float], float] = random.uniform):
        self.cfg = cfg
        self.exits = [ProbeExit(item, "probe") for item in cfg.get("probe_exits") or []]
        self.standby = [ProbeExit(item, "standby") for item in cfg.get("probe_standby") or []]
        for item in self.exits + self.standby:
            if not item.browser:
                item.browser = str(cfg.get("probe_standby_browser") or "chromium").lower() \
                    if item.role == "standby" else "chromium"
        self.tell = tell
        self.clock = clock
        self.rng = rng
        self.tunnel_open: Callable[[ProbeExit], bool] = self._port_listening
        self.turn = 0
        self.next_round = clock()
        self.all_down_told = False

    # -- who is next ---------------------------------------------------------
    def _usable(self, item: ProbeExit) -> bool:
        """Tunnel up, and not benched (or its bench time is over: one more try)."""
        return item.tunnel_down_since is None and (not item.down or self.clock() >= item.down_until)

    def crew(self) -> List[ProbeExit]:
        """The working probe exits, each failed one replaced by the next working standby."""
        live = [item for item in self.exits if self._usable(item)]
        spare = [item for item in self.standby if self._usable(item)]
        return live + spare[: len(self.exits) - len(live)]

    def plan(self) -> str:
        crew = self.crew()
        spare = [item for item in self.standby if self._usable(item) and item not in crew]
        def label(item: ProbeExit) -> str:
            return "「%s」%s" % (item.name, "（新浏览器）" if item.browser == "camoufox" else "")

        if len(crew) >= 2:
            return "现在由%s轮流查，每个 IP 每 4.5–6 分钟一次。后备还剩 %d 台。" % (
                "".join(label(item) for item in crew), len(spare))
        if crew:
            return "暂时只剩%s，它每 4.5–6 分钟查一次。" % label(crew[0])
        return "探寻节点全部不通，TYO.T1.WEE 暂时查不到，只能靠 DMIT 的 TG 频道。"

    def due_in(self) -> float:
        return max(0.0, self.next_round - self.clock())

    def pick(self) -> Optional[ProbeExit]:
        """The exit for the round that is due now (None: nobody may probe yet)."""
        now = self.clock()
        if now < self.next_round:
            return None
        crew = self.crew()
        if not crew:
            return None
        for offset in range(len(crew)):
            item = crew[(self.turn + offset) % len(crew)]
            if now - item.last_used >= item.gap:
                self.turn = (self.turn + offset + 1) % len(crew)
                return item
        # Everyone probed too recently (fewer exits than usual): wait for the first.
        self.next_round = min(item.last_used + item.gap for item in crew)
        return None

    def used(self, item: ProbeExit) -> None:
        now = self.clock()
        item.last_used = now
        item.gap = round_gap(self.cfg["probe_exit_gap_seconds"], self.rng)
        self.next_round = now + round_gap(self.cfg["probe_round_seconds"], self.rng)

    # -- health --------------------------------------------------------------
    @staticmethod
    def _port_listening(item: ProbeExit) -> bool:
        try:
            with socket.create_connection(item.address, timeout=1.0):
                return True
        except OSError:
            return False

    def check_tunnels(self) -> None:
        if self.all_down_told and self.crew():
            self.all_down_told = False
        """A closed local tunnel port is skipped (no DMIT request); TG after
        ``probe_tunnel_alert_seconds`` down, and again once it is back."""
        now = self.clock()
        after = float(self.cfg["probe_tunnel_alert_seconds"])
        for item in self.exits + self.standby:
            if self.tunnel_open(item):
                if item.tunnel_down_since is not None:
                    item.tunnel_down_since = None
                    if item.tunnel_told:
                        item.tunnel_told = False
                        self.tell("✅ <b>DMIT 探寻节点「%s」隧道恢复了</b>\n%s" % (item.name, self.plan()))
                continue
            if item.tunnel_down_since is None:
                LOG.warning("tunnel of probe exit %s is not listening", item.name)
                item.tunnel_down_since = now
            elif not item.tunnel_told and now - item.tunnel_down_since >= after:
                item.tunnel_told = True
                self.tell("⚠️ <b>DMIT 探寻节点「%s」隧道断了 %d 分钟</b>\n先跳过它。%s"
                          % (item.name, round((now - item.tunnel_down_since) / 60), self.plan()))
        self._all_down_notice()

    def failed(self, item: ProbeExit, fault: ExitFault) -> None:
        LOG.warning("probe exit %s failed: %s", item.name, fault.reason)
        pause = float(self.cfg["probe_exit_block_seconds" if fault.blocked else "probe_exit_retry_seconds"])
        item.down_until = self.clock() + pause
        if not item.down:  # a failed retry is not told again
            item.down = True
            self.tell("⚠️ <b>DMIT 探寻节点「%s」出问题</b>\n%s，%d 分钟后再试。\n%s"
                      % (item.name, html.escape(fault.reason), round(pause / 60), self.plan()))
        self._all_down_notice()

    def ok(self, item: ProbeExit) -> None:
        if item.down:
            item.down = False
            item.down_until = float("-inf")
            self.tell("✅ <b>DMIT 探寻节点「%s」恢复了</b>，回到正常轮班。" % item.name)

    def _all_down_notice(self) -> None:
        if self.exits and not self.crew() and not self.all_down_told:
            self.all_down_told = True
            self.tell("🚨 <b>DMIT 探寻组全部不通</b>\n%s" % self.plan())


# --------------------------------------------------------------------------
# The buyer

class OrderResult:
    BOUGHT = "bought"
    WAIT = "wait"      # sold out (again) / not orderable now
    DROP = "drop"      # wrong product or over the price cap
    FAILED = "failed"  # something broke; TG already has the link


class BlockedError(RuntimeError):
    pass


class DmitAutoBuyer:
    def __init__(self, config: Dict[str, Any], args: argparse.Namespace):
        cfg = dict(DEFAULTS)
        cfg.update(config.get("dmit_autobuy") or {})
        cfg["gia_hunt"] = dict(DEFAULTS["gia_hunt"], **((config.get("dmit_autobuy") or {}).get("gia_hunt") or {}))
        self.cfg = cfg
        self.args = args
        self.base_url = str(cfg["base_url"])
        self.pid = int(getattr(args, "pid", None) or cfg["pid"])
        self.keywords = [str(value) for value in (getattr(args, "keywords", None) or cfg["name_keywords"])]
        self.max_total = float(cfg["max_total"])
        self.marker_path = Path(str(cfg["marker_file"]))
        self.main = Target(self.pid, str(cfg["product_label"]), self.keywords, str(cfg["cycle"]),
                           self.max_total, self.marker_path)
        self.hunt = cfg["gia_hunt"]
        self.gia_marker = Path(str(self.hunt["marker_file"]))
        self.gia_until = float("-inf")
        self.gia_next = float("-inf")
        self.gia_told: set = set()
        self.gia_note = ""  # the "looking now" TG, sent by the first round (never during a T1.WEE order)
        self.trigger_dir = str(cfg["trigger_dir"])
        account_file = Path(str(cfg["account_file"]))
        account = _read_env(account_file) if account_file.exists() else {}
        self.email = account.get("DMIT_EMAIL", "")
        self.password = account.get("DMIT_PASSWORD", "")
        key_file = Path(str(cfg["ssh_key_file"]))
        self.ssh_key = key_file.read_text("utf-8").strip() if key_file.exists() else ""
        self.executable = getattr(args, "chrome", None) or str(cfg.get("chrome_executable") or "") or chrome_executable()
        self.fox = str(cfg["order_browser"]).lower() == "camoufox"
        if self.fox:
            from .fox import FoxSession

            self.chrome: Any = FoxSession(
                str(cfg["fox_profile_dir"]), str(cfg["fox_identity_file"]), str(cfg.get("proxy") or ""),
                str(cfg["fox_os"]), str(cfg["fox_locale"]), str(cfg["fox_timezone"]),
                float(cfg["fox_humanize_seconds"] or 0),
            )
        else:
            extra = ["--proxy-server=%s" % cfg["proxy"]] if cfg.get("proxy") else []
            self.chrome = ChromeSession(self.executable, str(cfg["profile_dir"]), int(cfg["cdp_port"]), extra)
        self.telegram: Optional[TelegramClient] = None
        credentials = telegram_credentials()
        if credentials["token"] and credentials["chat_id"] and not getattr(args, "no_notify", False):
            self.telegram = TelegramClient(credentials["token"], credentials["chat_id"])
        self.parser = DmitProvider({
            "name": "dmit", "type": "dmit", "timeout_seconds": cfg["challenge_seconds"],
            "debug_dir": cfg["debug_dir"],
        })
        self.probes = ProbeGroup(cfg, self.notify)
        self.login_problem = ProblemAlert(self.notify)
        self.armed_until = float("-inf")
        self.next_armed_check = float("-inf")
        self.last_attempt = float("-inf")
        self.last_page_at = float("-inf")
        self.last_login_check = float("-inf")
        self.login_ok: Optional[bool] = None
        self.known_invoice: Optional[int] = None
        self.last_probe_text = "还没查过"
        self.boil_paused = False
        self._retried_cart = False
        self.failures = 0
        self.drop_until = float("-inf")
        self.stopping = False
        self.heartbeat = Heartbeat(
            STATUS_DIR, NAME, "DMIT %s" % cfg["product_label"],
            "PID %d 年付，总价 ≤ $%g；下单不付款，TG 发账单链接" % (self.pid, self.max_total), 105.0,
        )
        self.switch = Switch(Control(STATUS_DIR, NAME), self.marker_path, self.beat)

    @property
    def add_url(self) -> str:
        return self.pid_url(self.pid)

    def pid_url(self, pid: int) -> str:
        return urljoin(self.base_url, "cart.php?a=add&pid=%d" % int(pid))

    # -- plumbing ----------------------------------------------------------
    def beat(self, **values: Any) -> None:
        if not (getattr(self.args, "dry_run", False) or getattr(self.args, "check_login", False)
                or getattr(self.args, "probe_once", False)):
            self.heartbeat.update(**values)

    def notify(self, text: str) -> None:
        LOG.info("notify: %s", text.replace("\n", " | "))
        if self.telegram is None:
            return
        try:
            self.telegram.send(text)
        except TelegramError:
            LOG.exception("Telegram notification failed")

    @property
    def page(self):
        return self.chrome.page

    def goto(self, url: str) -> int:
        """Load one page on the buy line and wait out Cloudflare's check."""
        wait = float(self.cfg["page_spacing_seconds"]) - (time.monotonic() - self.last_page_at)
        if wait > 0:
            time.sleep(wait)
        self.last_page_at = time.monotonic()
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        status = response.status if response is not None else 0
        if not self.wait_challenge(float(self.cfg["challenge_seconds"])):
            LOG.warning("Cloudflare still checking %s, reloading once", url)
            self.page.reload(wait_until="domcontentloaded", timeout=60000)
            if not self.wait_challenge(float(self.cfg["challenge_seconds"])):
                self.save_debug("buy-challenge")
                raise BlockedError("Cloudflare check not passed for %s (one reload)" % url)
        time.sleep(1)
        content = self.page.content().lower()
        if "access restricted" in content or "why have i been blocked" in content:
            self.save_debug("buy-blocked")
            raise BlockedError("DMIT blocked the buy line (%s) for %s" % (status, url))
        return status

    def wait_challenge(self, seconds: float, page: Any = None) -> bool:
        """Wait for Cloudflare's check page to go; its box is clicked if it stops.
        Judged by the HTML as well as the title, as the probes are: the title
        can look done while the check is still up (12-18)."""
        page = page or self.page
        # Camoufox moves the mouse like a person by itself; Chromium is glided there.
        clicker = TurnstileClicker(first=6.0, every=12.0, limit=3, move=page is not self.page or not self.fox,
                                   button=True)
        deadline = time.monotonic() + seconds
        while True:
            try:
                text = page.content()
                if not (re.search(r"just a moment|请稍候|請稍候", page.title() or "", re.I)
                        or "_cf_chl_opt" in text or CHECK_PAGE.search(text[:3000])):
                    return True
                clicker.maybe(page)
            except Exception:
                pass  # navigating between the check and the page
            if time.monotonic() >= deadline:
                return False
            time.sleep(1)

    def save_debug(self, label: str) -> None:
        folder = Path(str(self.cfg["debug_dir"]))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            stem = folder / ("%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), label))
            stem.with_suffix(".html").write_text(self.page.content(), encoding="utf-8")
            self.page.screenshot(path=str(stem.with_suffix(".png")), full_page=True, timeout=8000)
            files = sorted(folder.iterdir(), key=lambda item: item.stat().st_mtime)
            for old in files[:-40]:
                old.unlink()
        except Exception:
            LOG.debug("could not save the debug page", exc_info=True)

    def body_text(self) -> str:
        return self.page.inner_text("body")

    # -- login -------------------------------------------------------------
    def logged_in(self) -> bool:
        return bool(self.email) and self.email.lower() in self.body_text().lower()

    def login_state(self, seconds: float = 15.0) -> Optional[bool]:
        """True = our email shows, False = a login form shows, None = neither
        within ``seconds``. Answers as soon as one shows (no delay when the
        page is ready); 12-22 23:53 a single read right after Cloudflare's
        check found a half-built client area and told a false login failure."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                if self.logged_in():
                    return True
                if self.page.locator('input[name="password"]').count():
                    return False
            except Exception:
                pass  # navigating
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)

    def check_login(self) -> bool:
        """Open the client area; sign in if needed. Also notes the newest invoice."""
        self.goto(urljoin(self.base_url, "clientarea.php"))
        state = self.login_state()
        if not state:
            if not (self.email and self.password):
                LOG.error("no DMIT login in %s", self.cfg["account_file"])
                return False
            if state is None:
                self.save_debug("login-form-missing")
                return False
            LOG.info("signing in to DMIT as %s", self.email)
            self.page.fill('input[name="username"]', self.email)
            self.page.fill('input[name="password"]', self.password)
            remember = self.page.locator('input[name="rememberme"]')
            if remember.count() and not remember.first.is_checked():
                remember.first.check(force=True)
            time.sleep(1)
            self.page.locator("#login").first.click()
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=30000)
            except Exception:
                pass
            time.sleep(3)
            self.wait_challenge(30)
            if "incorrect=true" in self.page.url or not self.login_state(10):
                self.save_debug("login-failed")
                LOG.error("DMIT login failed (%s)", self.page.url)
                return False
            LOG.info("DMIT login ok")
        self.known_invoice = self.newest_invoice()
        return True

    def newest_invoice(self) -> Optional[int]:
        self.goto(urljoin(self.base_url, "clientarea.php?action=invoices"))
        ids = [int(value) for value in INVOICE_ID.findall(self.page.content())]
        ids += [int(value) for value in re.findall(r"invoiceid=(\d+)", self.page.content())]
        return max(ids) if ids else 0

    # -- ordering ----------------------------------------------------------
    def order(self, why: str, dry_run: bool = False, target: Optional[Target] = None) -> str:
        """One order attempt through the buy line. The browser is started and
        stopped by the caller."""
        target = target or self.main
        url = self.pid_url(target.pid)
        if not target.gia:
            self.last_attempt = time.monotonic()
        started = time.monotonic()
        self.beat(state="ordering", detail="%s 有货（%s），正在下单" % (target.label, why))
        if not self.logged_in_now():
            return self.order_failed("登录失败", target)
        self.goto(url)
        page_html = self.wait_order_page(self.page)
        try:
            in_stock, name, plans = self.parser.parse_order_page(page_html, self.page.url)
        except ParseError:
            self.save_debug("order-page")
            return self.order_failed("下单页认不出来（已存 debug）", target)
        if not in_stock:
            LOG.info("PID %d is sold out on the order page", target.pid)
            return OrderResult.WAIT
        if not target.gia:
            self.start_gia_hunt("T1.WEE 下单页有货")
        if not name or not keyword_hit(name, target.keywords):
            self.notify("⚠️ <b>DMIT PID %d 卖的是「%s」</b>，不是目标 %s，不下单。\n%s"
                        % (target.pid, html.escape(str(name)), html.escape(target.label), url))
            return OrderResult.DROP
        cycle = target.cycle
        price = parse_money(plans.get(cycle))
        if price is None or price > target.max_total or price < target.min_total:
            self.notify("⚠️ <b>DMIT %s 年付价格 %s</b>，不符合（要 %s）或没有年付，不下单。\n%s"
                        % (html.escape(name), html.escape(str(plans.get(cycle))),
                           price_range(target.min_total, target.max_total), url))
            return OrderResult.DROP
        self.page.evaluate(
            """(cycle) => { const s = document.querySelector('#inputBillingcycle');
                if (s && s.value !== cycle) { s.value = cycle; s.dispatchEvent(new Event('change', {bubbles: true})); } }""",
            cycle,
        )
        if self.cfg.get("hostname") and self.page.locator("#inputHostname").count():
            self.page.fill("#inputHostname", str(self.cfg["hostname"]))
        if self.ssh_key:
            box = self.page.locator("#dmitSshKey")
            if box.count():
                if not box.is_visible():
                    self.page.locator('.dmit-key-method[data-method="paste"]').first.click()
                    time.sleep(0.5)
                box.fill(self.ssh_key)
        time.sleep(1)
        self.page.locator("#btnCompleteProductConfig").click()
        try:
            self.page.wait_for_url(re.compile(r"a=view|a=checkout"), timeout=30000)
        except Exception:
            self.save_debug("after-config")
            return self.order_failed("配置页点「繼續」后没进购物车")
        total = self.wait_total()
        if total is None or total > target.max_total:
            # Leftovers in the cart (an earlier run) push the total up: empty, retry once.
            LOG.warning("cart total %s over the cap; emptying the cart", total)
            self.goto(urljoin(self.base_url, "cart.php?a=empty"))
            if getattr(self, "_retried_cart", False):
                self._retried_cart = False
                return self.order_failed("购物车总价 %s 超过上限" % total, target)
            self._retried_cart = True
            return self.order(why, dry_run, target)
        self._retried_cart = False
        self.goto(urljoin(self.base_url, "cart.php?a=checkout"))
        if not self.login_state():
            LOG.warning("logged out at checkout; signing in again")
            self.login_ok = self.check_login()
            self.last_login_check = time.monotonic()
            if not self.login_ok:
                return self.order_failed("结账时发现没登录，自动登录也失败", target)
            self.goto(urljoin(self.base_url, "cart.php?a=checkout"))
        try:
            self.page.locator("#btnCompleteOrder").wait_for(state="visible", timeout=20000)
        except Exception:
            self.save_debug("checkout-page")
            return self.order_failed("结账页没出现「完成訂購」按钮", target)
        checkout_total = cart_total(self.body_text())
        if checkout_total is not None and checkout_total > target.max_total:
            return self.order_failed("结账页总价 $%g 超过上限" % checkout_total, target)
        if not self.wait_turnstile():
            LOG.warning("checkout Turnstile gave no token; submitting anyway")
        tos = self.page.locator("#accepttos")
        if tos.count() and not dry_run and not tos.first.is_checked():
            tos.first.check(force=True)
        known = self.known_invoice
        LOG.info("submitting the DMIT checkout (%s, %.1f s since the trigger)%s",
                 name, time.monotonic() - started, " WITHOUT ToS (dry run)" if dry_run else "")
        self.page.locator("#btnCompleteOrder").click()
        return self.after_submit(name, price, known, dry_run, target)

    def wait_total(self, seconds: float = 15.0) -> Optional[float]:
        deadline = time.monotonic() + seconds
        while True:
            try:
                total = cart_total(self.body_text())
            except Exception:
                total = None
            if total is not None or time.monotonic() >= deadline:
                return total
            time.sleep(0.5)

    def logged_in_now(self) -> bool:
        """Trust a login check from the last login_check_hours (saves ~5 s on
        an order); a lost login still shows at checkout and is fixed there."""
        if self.login_ok and time.monotonic() - self.last_login_check < float(self.cfg["login_check_hours"]) * 3600:
            return True
        self.login_ok = self.check_login()
        self.last_login_check = time.monotonic()
        return bool(self.login_ok)

    def wait_turnstile(self, seconds: int = 40) -> bool:
        for waited in range(seconds):
            token = self.page.evaluate('() => (document.querySelector("[name=cf-turnstile-response]") || {}).value')
            if token is None or token:
                return True
            if waited in (6, 20):
                TurnstileClicker(first=0, every=99, limit=1, move=not self.fox).maybe(self.page)
            time.sleep(1)
        return False

    def after_submit(self, name: str, price: float, known: Optional[int], dry_run: bool,
                     target: Optional[Target] = None) -> str:
        target = target or self.main
        alert = float(self.cfg["checkout_alert_seconds"])
        limit = float(self.cfg["checkout_wait_seconds"])
        started = time.monotonic()
        told = False
        while time.monotonic() - started < limit:
            url = self.page.url
            if "a=complete" in url or "viewinvoice" in url:
                break
            if "dmit.io" not in (urlsplit(url).hostname or "dmit.io"):
                # Sent on to the payment gateway: the order exists; find its invoice.
                LOG.info("checkout went on to %s", urlsplit(url).hostname)
                newest = self.newest_invoice()
                if dry_run:
                    self.notify("🚨 <b>DMIT 演练意外建了单</b>（账单 %s），请上去取消。" % newest)
                    return OrderResult.BOUGHT
                return self.record_order(name, price, None, str(newest) if newest else None, "结账后跳到了付款网关",
                                         target)
            if "a=checkout" in url or "a=view" in url:
                try:
                    errors = self.page.locator(".alert-danger, .checkout-error-feedback").filter(visible=True).all_inner_texts()
                except Exception:
                    errors = []
                text = " ".join(item.strip() for item in errors if item.strip())
                if text:
                    if dry_run and TOS_ERROR.search(text):
                        LOG.info("dry run: WHMCS refused without the ToS box: %s", text[:200])
                        print("DRY RUN OK: checkout refused without ToS:", text[:200])
                        return OrderResult.WAIT
                    self.save_debug("checkout-error")
                    return self.order_failed("结账页报错：%s" % text[:300], target)
            if not told and time.monotonic() - started >= alert and not dry_run:
                told = True
                self.notify("⏳ <b>DMIT 结账 %d 秒没反应</b>\n可以手动上去看：先看账单页有没有新账单，有就付那张，别再下一单。\n"
                            "https://www.dmit.io/clientarea.php?action=invoices" % alert)
            time.sleep(1)
        else:
            if dry_run:
                print("DRY RUN: no answer from checkout")
                self.save_debug("dry-run-no-answer")
                return OrderResult.FAILED
            newest = self.newest_invoice()
            if newest and known is not None and newest > known:
                return self.record_order(name, price, None, str(newest), "账单页找到新账单（结账页没回）", target)
            self.save_debug("checkout-hang")
            return self.order_failed("结账 %d 秒没反应，账单页也没有新账单" % limit, target)
        time.sleep(2)
        order_no, invoice = complete_ids(self.page.content())
        if dry_run:
            # Should never get here: without the ToS box WHMCS must refuse.
            self.notify("🚨 <b>DMIT 演练意外建了单</b>（订单 %s / 账单 %s），请上去取消。" % (order_no, invoice))
            return OrderResult.BOUGHT
        return self.record_order(name, price, order_no, invoice, "", target)

    def record_order(self, name: str, price: float, order_no: Optional[str], invoice: Optional[str], note: str,
                     target: Optional[Target] = None) -> str:
        target = target or self.main
        invoice_url = urljoin(self.base_url, "viewinvoice.php?id=%s" % invoice) if invoice else \
            urljoin(self.base_url, "clientarea.php?action=invoices")
        data = {
            "product": name, "pid": target.pid, "plan": target.cycle, "price": price,
            "order": order_no, "invoice": invoice, "invoice_url": invoice_url, "note": note,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        target.marker_path.parent.mkdir(parents=True, exist_ok=True)
        target.marker_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        if target.gia:
            after = "%s只抢这一台，不再找了。" % self.hunt["label"]
        elif self.gia_open():
            after = "T1.WEE 抢购已自动停止；接下来到 %s 还会在东京区找%s。" % (
                datetime.fromtimestamp(time.time() + self.gia_until - time.monotonic()).strftime("%H:%M"),
                self.hunt["label"])
        else:
            after = "抢购程序已自动停止。"
        self.notify(
            "✅ <b>DMIT 下单成功：%s 年付 $%.2f</b>\n订单 %s，账单 %s（<b>未付款</b>）%s\n"
            "付款：%s\nDMIT 没付的单过一阵可能被自动取消，请尽快付款。%s"
            % (html.escape(name), price, order_no or "?", invoice or "?",
               "\n" + html.escape(note) if note else "", invoice_url, after)
        )
        return OrderResult.BOUGHT

    def order_failed(self, why: str, target: Optional[Target] = None) -> str:
        target = target or self.main
        LOG.warning("order failed (%s): %s", target.label, why)
        self.notify("❌ <b>DMIT %s 下单失败</b>：%s\n手动下单：%s"
                    % (html.escape(target.label), html.escape(why), self.pid_url(target.pid)))
        return OrderResult.FAILED

    # -- Tokyo CN2 GIA side order (user, 2026-12-22) -------------------------
    def gia_open(self) -> bool:
        return bool(self.hunt.get("enabled")) and not self.gia_marker.exists() and time.monotonic() < self.gia_until

    def start_gia_hunt(self, why: str) -> None:
        """T1.WEE is in stock (or bought): look for the GIA plan for a while."""
        if not self.hunt.get("enabled") or self.gia_marker.exists():
            return
        now = time.monotonic()
        fresh = now >= self.gia_until
        self.gia_until = max(self.gia_until, now + float(self.hunt["window_minutes"]) * 60)
        if fresh:
            self.gia_next = now
            self.gia_told = set()
            LOG.info("GIA hunt open for %s min (%s)", self.hunt["window_minutes"], why)
            self.gia_note = ("🔎 <b>DMIT T1.WEE 有货</b>（%s）\n接下来 %s 分钟每 %s 秒看一次公开商店的东京区，"
                        "找%s（%s，CN2 GIA / Pro），有就下一单年付（不付款，发账单）。"
                        % (html.escape(why), self.hunt["window_minutes"], self.hunt["check_seconds"],
                           html.escape(str(self.hunt["label"])),
                           price_range(float(self.hunt["min_total"]), float(self.hunt["max_total"]))))

    def gia_due(self) -> bool:
        if not self.gia_open() or time.monotonic() < self.gia_next:
            return False
        control = self.switch.control
        # The T1.WEE purchase pauses the buyer, a pause by hand stops this too.
        return not control.paused() or control.read().get("reason") == BOUGHT_REASON

    def gia_round(self) -> str:
        """One look at the public store; orders the plan if it is there."""
        self.gia_next = time.monotonic() + float(self.hunt["check_seconds"])
        if self.gia_note:
            note, self.gia_note = self.gia_note, ""
            self.notify(note)
        try:
            self.chrome.start()
            result = self.gia_look()
        except Exception as exc:
            LOG.exception("GIA hunt round failed")
            result = OrderResult.FAILED
            if "error" not in self.gia_told:
                self.gia_told.add("error")
                self.notify("⚠️ DMIT 找%s时出错：%s（下一分钟再看）"
                            % (html.escape(str(self.hunt["label"])), html.escape(str(exc).splitlines()[0][:200])))
        finally:
            self.chrome.stop()
        if result == OrderResult.BOUGHT:
            self.gia_until = float("-inf")
        elif time.monotonic() + float(self.hunt["check_seconds"]) >= self.gia_until and "end" not in self.gia_told:
            self.gia_told.add("end")
            self.notify("🔎 DMIT %s：%s 分钟里公开商店的东京区都没看到，不找了（下次 T1.WEE 有货再找）。"
                        % (html.escape(str(self.hunt["label"])), self.hunt["window_minutes"]))
        return result

    def gia_look(self, look_only: bool = False) -> str:
        if not self.logged_in_now():
            return OrderResult.FAILED
        self.goto(urljoin(self.base_url, str(self.hunt["store_path"])))
        deadline = time.monotonic() + 20
        text = self.page.content()
        while "cart-products-box" not in text and time.monotonic() < deadline:
            time.sleep(0.5)
            text = self.page.content()
        cards = gia_candidates(self.parser.parse_catalog(text), self.hunt, self.pid)
        LOG.info("GIA hunt: %d Tokyo CN2 GIA card(s) in stock: %s", len(cards),
                 ", ".join("%s %s (%s %s)" % (c.product_id, c.name, c.price, c.billing_cycle) for c in cards) or "-")
        prices: List[Tuple[Any, str, float]] = []
        seen: List[str] = []
        cycle = str(self.hunt["cycle"])
        for card in cards:
            self.goto(self.pid_url(int(card.product_id)))
            in_stock, name, plans = self.parser.parse_order_page(self.wait_order_page(self.page), self.page.url)
            price = parse_money(plans.get(cycle))
            seen.append("%s（PID %s）年付 %s" % (name or card.name, card.product_id, plans.get(cycle) or "没有"))
            if in_stock and price is not None:
                prices.append((int(card.product_id), str(name or card.name), price))
        pick = gia_pick(prices, self.hunt)
        if look_only:
            print("GIA CHECK: %d card(s) in stock:" % len(cards), "; ".join(seen) or "-", "| would order:", pick)
            return OrderResult.WAIT
        if pick is None:
            key = "|".join(sorted(seen))
            if seen and key not in self.gia_told:
                self.gia_told.add(key)
                self.notify("🔎 DMIT 东京区有 CN2 GIA 有货，但年付不符合（要 %s），不下单：\n%s"
                            % (price_range(float(self.hunt["min_total"]), float(self.hunt["max_total"])),
                               "\n".join(html.escape(line) for line in seen)))
            return OrderResult.WAIT
        pid, name, price = pick
        self.notify("🟢 <b>DMIT 东京区出现 %s 年付 $%.2f</b>（PID %d，公开商店里），马上下单…\n%s"
                    % (html.escape(name), price, pid, self.pid_url(pid)))
        target = Target(pid, str(self.hunt["label"]), [name.lower()], cycle, float(self.hunt["max_total"]),
                        self.gia_marker, float(self.hunt["min_total"]), gia=True)
        return self.order("东京区 GIA", target=target)

    def attempt(self, why: str) -> str:
        now = time.monotonic()
        if now - self.last_attempt < float(self.cfg["attempt_gap_seconds"]) or now < self.drop_until:
            LOG.info("order attempt skipped (%s): too soon after the last one, or the plan did not match", why)
            return OrderResult.WAIT
        try:
            self.chrome.start()
            result = self.order(why)
        except BlockedError as exc:
            result = self.order_failed("下单线被挡：%s" % exc)
        except Exception as exc:
            LOG.exception("order attempt crashed")
            try:
                self.save_debug("order-crash")
            except Exception:
                pass
            result = self.order_failed("程序出错：%s" % str(exc).splitlines()[0][:200])
        finally:
            self.chrome.stop()
        if result == OrderResult.BOUGHT:
            self.start_gia_hunt("T1.WEE 已抢到")
            self.switch.bought(self.marker_result())
            self.armed_until = float("-inf")
        elif result == OrderResult.DROP:
            self.drop_until = time.monotonic() + 3600  # told once; not again for an hour
        self.failures = self.failures + 1 if result == OrderResult.FAILED else 0
        if self.failures >= 3:
            self.failures = 0
            self.switch.control.set(True, "连续 3 次下单失败，自动停止")
            self.notify("⏹ <b>DMIT 抢购连续 3 次下单失败，已自动停止</b>\n看过日志后在 /autobuy 里恢复。")
        return result

    # -- probe group -------------------------------------------------------
    def probe_session(self, item: ProbeExit) -> Any:
        """The exit's own browser, one profile per exit (Camoufox: also one
        fixed identity per exit, so its clearance holds)."""
        folder = Path(str(self.cfg["probe_profile_dir"]))
        if item.browser == "camoufox":
            from .fox import FoxSession

            return FoxSession(
                str(folder / ("%s-fox" % item.slug)), str(folder / ("%s-fox.fox.json" % item.slug)), item.proxy,
                str(self.cfg["fox_os"]), str(self.cfg["fox_locale"]),
                item.fox_timezone or str(self.cfg["fox_timezone"]), float(self.cfg["fox_humanize_seconds"] or 0),
            )
        return ChromeSession(self.executable, str(folder / item.slug), int(self.cfg["probe_cdp_port"]),
                             ["--proxy-server=%s" % item.proxy])

    def probe(self, item: ProbeExit) -> Tuple[bool, Optional[str]]:
        """Open the order page logged out through ``item``: (in stock, name).

        A plain Chromium started directly (like the buy line), one profile per
        exit: it keeps the exit's clearance and is let through at once on the
        next visit. A Playwright-launched Chromium was challenged on every
        visit (27 s each, 2026-12-18) even with the clearance kept. A standby
        goes with Camoufox (``probe_standby_browser``); its tunnel drops any
        other host, so no request filter there."""
        from playwright.sync_api import Error as PlaywrightError

        allowed = {str(host) for host in self.cfg["probe_hosts"]}
        timeout = float(self.cfg["challenge_seconds"])
        fox = item.browser == "camoufox"
        started = time.monotonic()
        chrome = self.probe_session(item)
        try:
            chrome.start()
            page = chrome.page
            if not fox:
                page.route("**/*", lambda route: route.continue_()
                           if urlsplit(route.request.url).hostname in allowed
                           and route.request.resource_type not in ("image", "media", "font")
                           else route.abort())
            had_clearance = any(c["name"] == "cf_clearance" for c in page.context.cookies(self.base_url))
            launched = time.monotonic()
            page.goto(self.add_url, wait_until="domcontentloaded", timeout=timeout * 1000)
            loaded = time.monotonic()
            challenged = bool(re.search(r"just a moment|请稍候|請稍候", page.title() or "", re.I))
            text, checking = self.read_probe_page(page, timeout, move=not fox)
            timing = "%s %.1f s, page %.1f s, %s%s" % (
                "Camoufox" if fox else "browser", launched - started, loaded - launched,
                "challenge %.1f s" % (time.monotonic() - loaded) if challenged else "no challenge",
                "" if had_clearance else ", no clearance kept")
            if checking:
                page.reload(wait_until="domcontentloaded", timeout=timeout * 1000)
                text, checking = self.read_probe_page(page, timeout, move=not fox)
            if checking:
                self.parser._save_debug("probe-%s-challenge" % item.slug, text, page)
                raise ExitFault("Cloudflare 验证 %d 秒没过（刷新过一次）" % (time.monotonic() - started), blocked=True)
            lowered = text.lower()
            if "access restricted" in lowered or "why have i been blocked" in lowered:
                self.parser._save_debug("probe-%s-blocked" % item.slug, text, page)
                raise ExitFault("DMIT 返回封锁页（403 Access Restricted）", blocked=True)
            try:
                in_stock, name, _plans = self.parser.parse_order_page(text, page.url)
            except ParseError:
                self.parser._save_debug("probe-%s-odd" % item.slug, text, page)
                raise ExitFault("页面认不出来（已存 debug）")
        except ExitFault:
            raise
        except PlaywrightError as exc:
            raise ExitFault("浏览器出错：%s" % str(exc).splitlines()[0][:160])
        except RuntimeError as exc:  # Chromium did not start
            raise ExitFault("浏览器没启动：%s" % str(exc)[:160])
        except Exception as exc:  # Camoufox did not start ...
            first = (str(exc).splitlines() or [type(exc).__name__])[0]
            raise ExitFault("%s出错：%s" % ("Camoufox " if fox else "浏览器", first[:160]))
        finally:
            chrome.stop()
        LOG.info("probe %s: PID %d %s (%s) in %.1f s (%s)", item.name, self.pid,
                 "IN STOCK" if in_stock else "sold out", name, time.monotonic() - started, timing)
        return in_stock, name

    @staticmethod
    def order_page_seen(text: str) -> bool:
        lowered = text.lower()
        return ("product-title" in text or "out of stock" in lowered
                or "orders for it have been suspended" in lowered or "access restricted" in lowered)

    @classmethod
    def wait_order_page(cls, page: Any, seconds: float = 15.0) -> str:
        """The order page's HTML once it shows a stock signal (or a block page)."""
        deadline = time.monotonic() + seconds
        text = ""
        while True:
            try:
                text = page.content()
            except Exception:
                pass  # navigating: keep the last read
            if cls.order_page_seen(text):
                time.sleep(0.5)  # the billing options right below the title
                try:
                    return page.content()
                except Exception:
                    return text
            if time.monotonic() >= deadline:
                return text
            time.sleep(0.5)

    @classmethod
    def read_probe_page(cls, page: Any, seconds: float, move: bool = True) -> Tuple[str, bool]:
        """(HTML, still on Cloudflare's check) once the order page shows a stock
        signal or ``seconds`` are up; the check's box (or its "Verify you are
        human" button) is clicked while it stays; ``move``: glide the mouse
        there (Chromium; Camoufox moves it by itself).

        Judged by the HTML, not the title: the title can look done while the
        check is still up (12-18 20:11 HK "Verify you are human", 20:19 DE
        blank check page), and a page still moving on reads blank (20:05)."""
        clicker = TurnstileClicker(first=6.0, every=12.0, limit=3, move=move, button=True)
        deadline = time.monotonic() + seconds
        text = ""
        while True:
            try:
                text = page.content()
            except Exception:
                pass  # navigating: keep the last read
            if cls.order_page_seen(text):
                time.sleep(0.5)  # the billing options right below the title
                try:
                    return page.content(), False
                except Exception:
                    return text, False
            checking = "_cf_chl_opt" in text or bool(CHECK_PAGE.search(text[:3000]))
            if checking:
                clicker.maybe(page)
            if time.monotonic() >= deadline:
                return text, checking
            time.sleep(0.5)

    def probe_round(self) -> Optional[bool]:
        """One probe if one is due: True = in stock (target product)."""
        self.probes.check_tunnels()
        item = self.probes.pick()
        if item is None:
            return None
        self.probes.used(item)
        try:
            in_stock, name = self.probe(item)
        except ExitFault as fault:
            self.probes.failed(item, fault)
            return None
        self.probes.ok(item)
        stamp = datetime.now().strftime("%H:%M:%S")
        if in_stock and name and not keyword_hit(name, self.keywords):
            self.last_probe_text = "%s「%s」：PID %d 卖的不是目标（%s）" % (stamp, item.name, self.pid, name)
            return False
        self.last_probe_text = "%s「%s」：%s" % (stamp, item.name, "有货" if in_stock else "缺货")
        if in_stock:
            self.notify("🟢 <b>DMIT %s 有货！</b>（探寻节点「%s」看到）马上下单…\n%s"
                        % (html.escape(str(name)), html.escape(item.name), self.add_url))
            self.start_gia_hunt("探寻节点「%s」看到" % item.name)
        return in_stock

    # -- main loop -----------------------------------------------------------
    def boil_busy(self) -> bool:
        """A BOIL sale may be on (see pause_for_boil); the change is logged."""
        busy = False
        if self.cfg["pause_for_boil"]:
            try:
                windows, links, ordering = read_signals(dict(BOIL_SIGNALS), time.time())
                busy = bool(windows or links or ordering)
            except Exception:
                LOG.exception("cannot read the BOIL sale signals")
        if busy != self.boil_paused:
            self.boil_paused = busy
            LOG.info("BOIL sale signal %s: probes %s", "on" if busy else "over", "paused" if busy else "back")
        return busy

    def idle_detail(self) -> str:
        login = {True: "登录 ✓", False: "登录 ✗",
                 None: "登录下单时再查" if self.cfg["dormant"] else "登录未查"}[self.login_ok]
        if self.boil_paused:
            return "BOIL 可能在开抢：探寻暂停（浏览器内存让给 BOIL），TG/监控提醒照常。%s" % login
        return "探寻组：%s；上次 %s；下次约 %d 秒后。%s" % (
            "、".join(item.name for item in self.probes.crew()) or "全部不通",
            self.last_probe_text, self.probes.due_in(), login)

    def login_due(self) -> bool:
        if self.cfg["dormant"]:
            return False
        return time.monotonic() - self.last_login_check >= float(self.cfg["login_check_hours"]) * 3600

    def dormant_text(self) -> str:
        return ("✅ <b>DMIT 抢购：已启动（休眠）</b>\n平时不登录 DMIT，只有探寻组在查。"
                "探寻组 / 监控 / TG 发现有货时才唤醒：先登录，再照常下单。\n%s"
                % html.escape(self.idle_detail()))

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self.switch.startup(self.marker_result())
        startup_told = False
        try:
            while not self.stopping:
                if self.gia_due():  # also after the T1.WEE purchase paused the buyer
                    self.gia_round()
                    continue
                if self.switch.hold():
                    take_triggers(self.trigger_dir)  # a paused buyer ignores sightings
                    self.armed_until = float("-inf")
                    if not startup_told:
                        startup_told = True
                        self.notify(ready_text("DMIT", "已启动", [], "已暂停：%s" % (
                            self.switch.control.read().get("reason") or "在 Telegram 手动停止")))
                    continue
                if self.switch.rearm():
                    LOG.info("resumed after a purchase; old marker archived")
                if self.cfg["dormant"] and not startup_told:
                    startup_told = True
                    self.notify(self.dormant_text())
                now = time.monotonic()
                for trigger in take_triggers(self.trigger_dir):
                    LOG.info("trigger from %s: %s", trigger.get("source"), str(trigger.get("text"))[:120])
                    self.armed_until = now + float(self.cfg["arm_minutes"]) * 60
                    self.next_armed_check = now
                    self.start_gia_hunt("%s 提醒" % ("DMIT 频道" if "tg" in str(trigger.get("source") or "").lower()
                                                     else "30 分钟监控"))
                busy = self.boil_busy()
                if self.login_due() and not busy:
                    self.last_login_check = now
                    try:
                        self.chrome.start()
                        self.login_ok = self.check_login()
                    except Exception as exc:
                        LOG.exception("login check failed")
                        self.login_ok = None
                        # Told at once (user, 12-27: 07:30 failure was silent),
                        # again every 12 h; retried in 15 min, not 6 h.
                        self.last_login_check = now - float(self.cfg["login_check_hours"]) * 3600 + 900
                        self.login_problem.bad(
                            "⚠️ <b>DMIT 抢购：登录检查出错</b>\n%s\n下单线路（%s）可能不通，有货时可能下不了单；15 分钟后再查。"
                            % (html.escape(str(exc)[:200]), html.escape(str(self.cfg.get("proxy") or "直连"))),
                            quiet=not startup_told)
                    else:
                        self.login_problem.ok("✅ <b>DMIT 抢购：登录检查恢复正常</b>")
                    finally:
                        self.chrome.stop()
                    if not startup_told:
                        startup_told = True
                        self.notify(ready_text("DMIT", "已启动", [("登录", self.login_ok)], self.idle_detail()))
                    elif self.login_ok is False:
                        self.notify("⚠️ <b>DMIT 抢购：登录失效且自动登录失败</b>\n请检查账号密码（data/dmit_account.env）。")
                    continue
                if now < self.armed_until and now >= self.next_armed_check:
                    self.next_armed_check = now + float(self.cfg["arm_poll_seconds"])
                    if self.attempt("TG/监控提醒") == OrderResult.BOUGHT:
                        continue
                elif not busy and self.probe_round():
                    if self.attempt("探寻组看到有货") == OrderResult.WAIT and time.monotonic() >= self.drop_until:
                        self.notify("😶 DMIT %s：探寻看到有货，但下单时已经没货了（或刚试过）。继续探寻。"
                                    % html.escape(str(self.cfg["product_label"])))
                    continue
                self.beat(state="watching", detail=self.idle_detail())
                time.sleep(1)
        finally:
            self.chrome.stop()
            self.beat(state="stopped", detail="进程已退出")
        return 0

    def marker_result(self) -> str:
        try:
            data = json.loads(self.marker_path.read_text("utf-8"))
        except (OSError, ValueError):
            return ""
        return "%s %s 订单 %s 账单 %s（未付款）" % (data.get("product"), data.get("plan"), data.get("order"), data.get("invoice"))

    def _on_signal(self, signum, frame) -> None:  # noqa: ANN001
        self.stopping = True

    # -- one-off commands --------------------------------------------------
    def run_check_login(self) -> int:
        """With --report the result goes to TG as well (a scheduled test of
        the dormant buyer's buy line; user, 2026-12-30)."""
        report = getattr(self.args, "report", False)
        line = html.escape(str(self.cfg.get("proxy") or "直连"))
        try:
            self.chrome.start()
            ok = self.check_login()
        except Exception as exc:
            LOG.exception("login check failed")
            if report:
                self.notify("⚠️ <b>DMIT 抢购：登录测试出错</b>\n%s\n下单线路（%s）可能不通，有货时可能下不了单。"
                            % (html.escape(str(exc)[:200]), line))
            return 1
        finally:
            self.chrome.stop()
        print("logged in" if ok else "NOT logged in", "newest invoice:", self.known_invoice)
        if report:
            self.notify("✅ <b>DMIT 抢购：登录测试正常</b>\n下单线路 %s，最新账单 #%s；继续休眠。" % (line, self.known_invoice)
                        if ok else "⚠️ <b>DMIT 抢购：登录测试没通过</b>\n能打开 DMIT，但没登录上；"
                        "请检查账号密码（data/dmit_account.env）。")
        return 0 if ok else 1

    def run_dry_run(self) -> int:
        """Walk the order to the checkout and submit it without the ToS box
        (no order), then empty the cart. Use a PUBLIC in-stock product."""
        try:
            self.chrome.start()
            result = self.order("演练", dry_run=True)
            print("result:", result)
            return 0 if result == OrderResult.WAIT else 1
        finally:
            try:
                time.sleep(3)
                self.goto(urljoin(self.base_url, "cart.php?a=empty"))
                print("cart emptied:", "目前為空" in self.body_text() or "empty" in self.body_text().lower())
            finally:
                self.chrome.stop()

    def run_gia_check(self) -> int:
        """Read the public store once as the hunt does; never orders."""
        try:
            self.chrome.start()
            self.gia_look(look_only=True)
            return 0
        finally:
            self.chrome.stop()

    def run_probe_once(self, names: List[str]) -> int:
        items = [item for item in self.probes.exits + self.probes.standby if not names or item.name in names]
        bad = 0
        for index, item in enumerate(items):
            if index:
                time.sleep(8)
            try:
                in_stock, name = self.probe(item)
                print("PROBE %-16s ok: %s %s" % (item.name, name, "IN STOCK" if in_stock else "sold out"))
            except ExitFault as fault:
                bad += 1
                print("PROBE %-16s FAILED: %s" % (item.name, fault.reason))
        return 1 if bad else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--chrome", help="Chromium executable (default: Playwright's)")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--check-login", action="store_true", help="check/renew the login once and exit")
    parser.add_argument("--report", action="store_true", help="with --check-login: send the result to TG")
    parser.add_argument("--dry-run", action="store_true",
                        help="walk --pid to checkout, submit WITHOUT ToS (no order), empty the cart, exit")
    parser.add_argument("--pid", type=int, help="with --dry-run: a PUBLIC in-stock PID (e.g. 197)")
    parser.add_argument("--keywords", nargs="+", help="with --dry-run: name keywords for --pid (e.g. hkg+wee)")
    parser.add_argument("--probe-once", nargs="*", metavar="EXIT",
                        help="probe the target once through each (or the named) exit, 8 s apart, and exit")
    parser.add_argument("--gia-check", action="store_true",
                        help="read the public store once for the Tokyo GIA plan (no order) and exit")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config(args.config)
    one_off = args.check_login or args.dry_run or args.gia_check or args.probe_once is not None
    if not one_off and not (config.get("dmit_autobuy") or {}).get("enabled"):
        LOG.info("dmit_autobuy is disabled in the config")
        return 0
    if not os.environ.get("DISPLAY"):
        LOG.error("no DISPLAY: run under xvfb-run (dmit.io's Cloudflare blocks headless Chromium)")
        return 2
    if args.dry_run and not args.pid:
        raise SystemExit("--dry-run needs --pid of a public in-stock product (never the target)")
    buyer = DmitAutoBuyer(config, args)
    if args.check_login:
        return buyer.run_check_login()
    if args.dry_run:
        return buyer.run_dry_run()
    if args.probe_once is not None:
        return buyer.run_probe_once(args.probe_once)
    if args.gia_check:
        return buyer.run_gia_check()
    return buyer.run()


if __name__ == "__main__":
    raise SystemExit(main())
