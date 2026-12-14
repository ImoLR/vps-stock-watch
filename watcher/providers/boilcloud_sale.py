from __future__ import annotations

import logging
import socket
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from ..fac_trigger import open_alert, post_trigger
from ..models import Change, Product
from .base import BaseProvider, FetchError, is_challenge_page
from .boilcloud import BoilcloudProvider
from .highend import CYCLES, NOT_FOUND, parse_feed, parse_price


LOG = logging.getLogger(__name__)
FEED_PATH = "feeds/productsinfo.php"


class ExitFault(FetchError):
    """The exit failed (tunnel down, timeout, block page), not BOIL itself."""

    def __init__(self, message: str, reason: str, status: Optional[int] = None, blocked: bool = False):
        super().__init__(message, status, blocked)
        self.reason = reason


class ProbeExit:
    def __init__(self, item: Dict[str, Any], role: str):
        self.name = str(item["name"])
        proxy = str(item["proxy"]).replace("socks5://", "socks5h://", 1)  # DNS at the exit
        self.proxies = {"http": proxy, "https": proxy}
        parts = urlsplit(proxy)
        self.address = (parts.hostname or "127.0.0.1", parts.port or 1080)  # the local tunnel port
        self.role = role  # "probe" (takes turns) or "standby"
        self.last_used = float("-inf")
        self.down_until = float("-inf")
        self.down = False
        self.tunnel_down_since: Optional[float] = None  # local SOCKS port closed since
        self.tunnel_told = False

    def __repr__(self) -> str:
        return "ProbeExit(%s)" % self.name


class BoilcloudSaleProvider(BoilcloudProvider):
    """Watch BOILCLOUD's hidden holiday group and new PIDs (user, 2026-11-11).

    BOIL sells holiday items from the hidden WHMCS group ``store/festive-offer``
    (618 / National Day blind boxes, Christmas 2025, the 2026 HiNet plan) or as
    new PIDs in hidden zone groups, and posts the links on its Telegram
    channel. Each round reads the festive group (one request): a pseudo
    product ``category:festive-offer`` is available while the group lists
    products, so empty -> listed alerts like a restock, and its cards are
    products with stock. Every ``feed_every_rounds`` the open productsinfo feed
    probes ``probe_ahead`` PIDs above the highest seen; a new PID is reported
    once, with its prices. Notify only: these are hidden links. Every
    ``watch_every_rounds`` the public ``watch_groups`` (Taiwan) are read too,
    keeping only SeedNet cards: a SeedNet plan listed there is public. An open group
    also wakes the BOIL buyer (``autobuy_trigger_dir``), marked public only
    when the shop menu lists it.
    """

    DEFAULT_CATEGORIES = ("festive-offer",)

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.base_url = str(config.get("base_url", self.BASE_URL))
        # PIDs found by the feed, kept across rounds (the feed is not re-read).
        self._new_pids: Dict[str, Product] = {}
        # Target cards (SeedNet) on public groups, kept between their reads.
        self._group_cards: Dict[str, Product] = {}
        self._open_state: Dict[str, bool] = {}
        self._high_water = int(config.get("feed_start_pid") or 0)
        self._rounds = 0
        self._last_request: Optional[float] = None
        self._clock: Callable[[], float] = time.monotonic
        self._sleep: Callable[[float], None] = time.sleep
        # Probe group (user, 2026-12-07): ``probe_exits`` take turns, one per
        # round, so each IP polls every 2 rounds; a failed one is replaced by
        # the first working exit of the ``probe_standby`` pool, in its order
        # (user, 2026-12-14: every BestVM/DataWave box). The buy line
        # (``proxy``) is never used here, nor this host directly: with every
        # exit down the page is not read (only BOIL's TG channel is left).
        self._exits = [ProbeExit(item, "probe") for item in config.get("probe_exits") or []]
        self._standby = [ProbeExit(item, "standby") for item in config.get("probe_standby") or []]
        self._tunnel_open: Callable[[ProbeExit], bool] = self._port_listening
        self._slot = 0
        self._exit: Optional[ProbeExit] = None  # the exit of the running round
        self._last_products: Optional[List[Product]] = None

    def restore_state(self, provider_state: Dict[str, Any]) -> None:
        for item in (provider_state.get("products") or {}).values():
            product = Product.from_dict(item)
            if product.metadata.get("catalog_event") == "new_pid":
                self._new_pids[product.product_id] = product
            elif (product.metadata.get("discovery") or {}).get("type") == "public_group":
                self._group_cards[product.product_id] = product
        pids = [int(item.metadata["pid"]) for item in self._new_pids.values()]
        self._high_water = max(
            [self._high_water, int(provider_state.get("high_water_pid") or 0)] + pids
        )

    def update_state_after_success(
        self, provider_state: Dict[str, Any], products: List[Product]
    ) -> None:
        provider_state["high_water_pid"] = self._high_water

    def should_notify(self, change: Change) -> bool:
        # Every sale-item change alerts; the catalog provider's SeedNet/annual
        # stock filter is for regular products.
        return BaseProvider.should_notify(self, change)

    def fetch_products(self) -> List[Product]:
        if not self._exits:
            return self._fetch_round()
        slot, self._slot = self._slot, self._slot + 1
        self._check_tunnels()
        tried: List[ProbeExit] = []
        error: Optional[ExitFault] = None
        while True:
            chosen = self._pick_exit(slot, tried)
            if chosen is None:
                break
            tried.append(chosen)
            self._exit = chosen
            chosen.last_used = self._clock()
            try:
                products = self._fetch_round()
            except ExitFault as exc:
                error = exc
                self._exit_failed(chosen, exc)
                continue
            finally:
                self._exit = None
            self._exit_ok(chosen)
            self._last_products = products
            return products
        if error is not None or self._last_products is None:
            raise error or FetchError("no probe exit is free yet")
        # Every live exit polled less than a gap ago (one is down): skip this
        # round, so each IP still waits its gap; nothing changes meanwhile.
        LOG.info("boilcloud_sale: no probe exit free this round; skipped")
        self.last_scan_stats = {"requests": 0, "skipped": True}
        return list(self._last_products)

    # -- probe group exits ---------------------------------------------------

    def _gap(self) -> float:
        return float(self.config.get("probe_exit_gap_seconds", 290))

    def _free(self, item: ProbeExit, now: float, tried: List[ProbeExit]) -> bool:
        return (item not in tried and item.tunnel_down_since is None
                and now >= item.down_until and now - item.last_used >= self._gap())

    def _pick_exit(self, slot: int, tried: List[ProbeExit]) -> Optional[ProbeExit]:
        now = self._clock()
        own = self._exits[slot % len(self._exits)]
        others = [item for item in self._exits if item is not own]
        for item in [own] + self._standby + others:
            if self._free(item, now, tried):
                return item
        return None

    @staticmethod
    def _port_listening(item: ProbeExit) -> bool:
        try:
            with socket.create_connection(item.address, timeout=1.0):
                return True
        except OSError:
            return False

    def _check_tunnels(self) -> None:
        """Skip exits whose ssh tunnel is not listening (no BOIL request needed).

        A restart takes ~20 s, so TG only after ``probe_tunnel_alert_seconds``
        down, then once when it is back.
        """
        now = self._clock()
        after = float(self.config.get("probe_tunnel_alert_seconds", 600))
        for item in self._exits + self._standby:
            if self._tunnel_open(item):
                if item.tunnel_down_since is not None:
                    item.tunnel_down_since = None
                    if item.tunnel_told:
                        item.tunnel_told = False
                        self._tell("✅ <b>BOIL 探寻节点「%s」隧道恢复了</b>\n%s" % (item.name, self._plan()))
                continue
            if item.tunnel_down_since is None:
                LOG.warning("boilcloud_sale: tunnel of exit %s is not listening", item.name)
                item.tunnel_down_since = now
            elif not item.tunnel_told and now - item.tunnel_down_since >= after:
                item.tunnel_told = True
                self._tell("⚠️ <b>BOIL 探寻节点「%s」隧道断了 %d 分钟</b>\n先跳过它。%s"
                           % (item.name, round((now - item.tunnel_down_since) / 60), self._plan()))

    def _usable(self, item: ProbeExit) -> bool:
        return not item.down and item.tunnel_down_since is None

    def _plan(self) -> str:
        """Who polls now: the working probe exits, each failed one replaced by
        the next working standby."""
        live = [item for item in self._exits if self._usable(item)]
        spare = [item for item in self._standby if self._usable(item)]
        need = len(self._exits) - len(live)
        crew, spare = live + spare[:need], spare[need:]
        left = "后备还剩 %d 台。" % len(spare)
        if len(crew) >= 2:
            return "现在由%s轮班，照常每 %g 分钟查一次。%s" % (
                "".join("「%s」" % item.name for item in crew), self.interval / 60, left)
        if crew:
            return "暂时只剩「%s」，页面改成每 %d 分钟查一次。" % (crew[0].name, round(self._gap() / 60))
        return "探寻节点全部不通，活动页暂时查不到，只能靠 BOIL 的 TG 频道。"

    def _exit_failed(self, item: ProbeExit, exc: ExitFault) -> None:
        LOG.warning("boilcloud_sale: exit %s failed: %s", item.name, exc)
        block = bool(exc.blocked)
        pause = float(self.config.get(
            "probe_exit_block_seconds" if block else "probe_exit_retry_seconds", 3600 if block else 600
        ))
        item.down_until = self._clock() + pause
        if item.down:
            return  # already told; it failed its retry
        item.down = True
        self._tell("⚠️ <b>BOIL 探寻节点「%s」出问题</b>\n%s，%d 分钟后再试。\n%s"
                   % (item.name, exc.reason, round(pause / 60), self._plan()))

    def _exit_ok(self, item: ProbeExit) -> None:
        if not item.down:
            return
        item.down = False
        item.down_until = float("-inf")
        self._tell("✅ <b>BOIL 探寻节点「%s」恢复了</b>，回到正常轮班。" % item.name)

    def _tell(self, text: str) -> None:
        LOG.info("boilcloud_sale: notify: %s", text.replace("\n", " | "))
        if self.notify is not None:
            try:
                self.notify(text)
            except Exception:
                LOG.exception("boilcloud_sale: probe exit notice failed")

    def _fetch_round(self) -> List[Product]:
        started = time.monotonic()
        self._scan_request_count = 0
        slugs = [str(value) for value in self.config.get("categories") or self.DEFAULT_CATEGORIES]
        products: List[Product] = []
        cards: Dict[str, Product] = {}
        for slug in slugs:
            url = urljoin(self.base_url, "store/%s" % slug)
            status, final_url, text = self._get(url)
            if status == 404 or self._category_slug(final_url) != slug:
                # Gone, or redirected to the bare store: treat as closed.
                products.append(self._category_product(slug, url, False, closed="页面不存在或跳走"))
                continue
            if status != 200:
                raise FetchError("HTTP %s for %s" % (status, url), status)
            group_id = self._category_group_id(text, slug)
            items = self.parse_category(text, final_url, slug, self._heading(text) or slug, group_id)
            listed = self._listed_in_menu(text, slug)
            for item in items:
                item.metadata["discovery"] = {
                    "type": "sale_group",
                    "hidden": not listed,
                    "source": "store/%s" % slug,
                }
                cards.setdefault(item.product_id, item)
            products.append(
                self._category_product(slug, url, bool(items), len(items), self._heading(text), listed)
            )
            self._note_open(slug, bool(items))
        self._read_watch_groups()
        for key, item in self._group_cards.items():
            cards.setdefault(key, item)
        products.extend(cards[key] for key in sorted(cards, key=int))
        for item in products:
            if item.metadata.get("catalog_event") == "sale_category" and item.available:
                # Wake the BOIL buyer; it orders only once the group is public
                # (listed in the shop menu) or posted on Telegram.
                # Each card's text lets the buyer skip a group with no target card.
                texts = [
                    "%s %s" % (card.name, card.metadata.get("description") or "")
                    for card in cards.values()
                ]
                post_trigger(
                    self.config.get("autobuy_trigger_dir"), "boilcloud_sale", [item.url], "\n".join(texts),
                    public=bool(item.metadata.get("listed_in_menu")), cards=[text[:1000] for text in texts],
                )

        found: List[str] = []
        every = max(1, int(self.config.get("feed_every_rounds", 3)))
        if self._high_water and self._rounds % every == 0:
            found = self._probe_new_pids()
        self._rounds += 1
        products.extend(self._new_pids[key] for key in sorted(self._new_pids))
        self.last_scan_stats = {
            "categories": len(slugs),
            "open_categories": sum(
                1
                for item in products
                if item.metadata.get("catalog_event") == "sale_category" and item.available
            ),
            "sale_products": len(cards),
            "watched_group_cards": len(self._group_cards),
            "high_water_pid": self._high_water,
            "new_pids": found,
            "requests": self._scan_request_count,
            "duration_seconds": round(time.monotonic() - started, 3),
        }
        return products

    def _note_open(self, slug: str, is_open: bool) -> None:
        """The sale page opened, or emptied / closed (2026-11-27: emptied at
        16:30, the next blind box posted at 16:46): open an alert window."""
        previous = self._open_state.get(slug)
        self._open_state[slug] = is_open
        if previous is not None and previous != is_open:
            open_alert(self.config.get("alert_file"), "%s-%s" % (slug, "open" if is_open else "closed"),
                       30, 5, hourly=True)

    # -- public groups (target cards only) -----------------------------------

    def _read_watch_groups(self) -> None:
        """Every ``watch_every_rounds``, read the public ``watch_groups`` and
        keep only cards naming ``watch_keywords`` (SeedNet). These are listed
        in the shop, so an orderable one wakes the buyer as public."""
        groups = [str(value) for value in self.config.get("watch_groups") or []]
        every = max(1, int(self.config.get("watch_every_rounds", 2)))
        if not groups:
            self._group_cards = {}  # cards restored from before the groups were dropped
            return
        if self._rounds % every:
            return
        keywords = [str(word).casefold() for word in self.config.get("watch_keywords") or ["seednet"]]
        found: Dict[str, Product] = {}
        for slug in groups:
            url = urljoin(self.base_url, "store/%s" % slug)
            status, final_url, text = self._get(url)
            if status != 200 or self._category_slug(final_url) != slug:
                raise FetchError("HTTP %s for %s (%s)" % (status, url, final_url), status)
            label = self._category_label(text, slug, [])
            for item in self.parse_category(text, final_url, slug, label, self._category_group_id(text, slug)):
                blob = ("%s %s" % (item.name, item.metadata.get("description") or "")).casefold()
                if not any(word in blob for word in keywords):
                    continue
                item.metadata["discovery"] = {"type": "public_group", "hidden": False, "source": "store/%s" % slug}
                found.setdefault(item.product_id, item)
                if item.available:
                    text = "%s %s" % (item.name, item.metadata.get("description") or "")
                    post_trigger(
                        self.config.get("autobuy_trigger_dir"), "boilcloud_sale", [url],
                        text, public=True, cards=[text[:1000]],
                    )
        # Commit only after every group was read.
        self._group_cards = found

    # -- festive group ---------------------------------------------------------

    def _category_product(
        self,
        slug: str,
        url: str,
        is_open: bool,
        product_count: int = 0,
        heading: Optional[str] = None,
        listed: Optional[bool] = None,
        closed: str = "分组为空",
    ) -> Product:
        return Product(
            provider=self.name,
            product_id="category:%s" % slug,
            name="活动分组 %s" % (heading or slug),
            category="活动分组",
            available=is_open,
            url=url,
            metadata={
                "catalog_event": "sale_category",
                "category_slug": slug,
                "product_count": product_count if is_open else None,
                "closed_label": closed,
                # Whether the shop's own category menu lists the group (public).
                "listed_in_menu": listed if is_open else None,
            },
        )

    def _listed_in_menu(self, page_html: str, slug: str) -> bool:
        soup = BeautifulSoup(page_html, "lxml")
        for node in soup.select('.cart-sidebar [menuitemname="Categories"] a[href]'):
            if self._category_slug(urljoin(self.base_url, str(node.get("href") or ""))) == slug:
                return True
        return False

    @staticmethod
    def _heading(page_html: str) -> Optional[str]:
        soup = BeautifulSoup(page_html, "lxml")
        node = soup.select_one("#order-standard_cart h2.font-size-22") or soup.select_one(
            "#order-standard_cart h1"
        )
        text = " ".join(node.get_text(" ", strip=True).split()) if node else ""
        return text or None

    # -- new PIDs ----------------------------------------------------------------

    def _probe_new_pids(self) -> List[str]:
        ahead = max(1, int(self.config.get("probe_ahead", 2)))
        found: List[str] = []
        high_water = self._high_water
        new_pids = dict(self._new_pids)
        for pid in range(self._high_water + 1, self._high_water + ahead + 1):
            name = " ".join(self._feed(pid, "name").split())
            if name == NOT_FOUND:
                continue
            product = Product(
                provider=self.name,
                product_id="pid:%d" % pid,
                name=name,
                category="新 PID",
                url=urljoin(self.base_url, "cart.php?a=add&pid=%d" % pid),
                metadata={
                    "catalog_event": "new_pid",
                    "pid": pid,
                    "hidden_direct_link": True,
                    "discovery": {"type": "feed_probe", "hidden": True, "source": FEED_PATH},
                },
            )
            pricing: Dict[str, str] = {}
            for cycle in CYCLES:
                price = parse_price(self._feed(pid, "price", billingcycle=cycle))
                if price is not None:
                    pricing[cycle] = price
            product.pricing = pricing
            first = next(iter(pricing.items()), None)
            product.price = first[1] if first else None
            product.billing_cycle = first[0] if first else None
            new_pids[product.product_id] = product
            found.append(str(pid))
            high_water = max(high_water, pid)
        # Commit only after every request in the probe succeeded.
        self._new_pids = new_pids
        self._high_water = high_water
        return found

    def _feed(self, pid: int, get: str, **extra: str) -> str:
        params = {"pid": str(pid), "get": get}
        if get == "price":
            params["currency"] = str(self.config.get("currency_id", 1))
        params.update(extra)
        status, _, text = self._get(urljoin(self.base_url, FEED_PATH), params)
        if status != 200:
            raise FetchError("HTTP %s for %s pid=%s" % (status, FEED_PATH, pid), status)
        return parse_feed(text)

    # -- HTTP ------------------------------------------------------------------

    def _get(self, url: str, params: Optional[Dict[str, str]] = None):
        """One GET, spaced from the last one; a block page is never retried."""
        spacing = max(3.0, float(self.config.get("request_spacing_seconds", 5)))
        if self._last_request is not None:
            wait = spacing - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()
        self._scan_request_count += 1
        if self._exit is not None:
            # Probe group: one exit per round; a failure moves the round to another exit.
            try:
                response = self.session.get(url, params=params, timeout=self.timeout, allow_redirects=True,
                                            proxies=self._exit.proxies)
            except requests.RequestException as exc:
                name = type(exc).__name__
                raise ExitFault("request failed for %s (%s)" % (url, name), "连不上（%s）" % name) from None
        else:
            try:
                try:
                    response = self.session.get(url, params=params, timeout=self.timeout, allow_redirects=True)
                except requests.ConnectionError as exc:
                    if not self.proxy:
                        raise
                    # The tunnel is down: straight from this host (a block page never switches).
                    LOG.warning("boilcloud_sale: proxy failed (%s); direct", type(exc).__name__)
                    response = self.session.get(url, params=params, timeout=self.timeout, allow_redirects=True,
                                                proxies={"http": None, "https": None})
            except requests.RequestException as exc:
                raise FetchError("request failed for %s (%s)" % (url, type(exc).__name__)) from None
        text = response.text
        if response.status_code in (403, 429) or is_challenge_page(text):
            message = "HTTP %s for %s (challenge/block page)" % (response.status_code, url)
            if self._exit is not None:
                raise ExitFault(message, "被 BOIL/Cloudflare 拦了（HTTP %s）" % response.status_code,
                                response.status_code, True)
            raise FetchError(message, response.status_code, True)
        return response.status_code, response.url, text


__all__ = ["BoilcloudSaleProvider"]
