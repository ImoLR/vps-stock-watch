"""Relay FACHOST's Telegram announcements to the watcher's bot chat.

Runs as its own service (deploy/fac-tg-watch.service) with a logged-in
Telegram *user* session, because a bot cannot join the vendor's group or
read its channel. Telegram pushes new messages over the open connection, so
nothing is polled except a 10-minute channel catch-up after reconnects.

Read-only: it never sends, reacts, joins or marks anything read in the
vendor's chats. Only the watcher bot (TELEGRAM_BOT_TOKEN) posts, to
TELEGRAM_CHAT_ID.

What is relayed:
- channel: every new post, plus edits that change the text;
- group: messages with a fachost.cloud link (anyone), and messages from
  group admins (people, or bots named fac_*) that hit a sale keyword.

Only a FAC link posted on the channel or by a group admin is also queued for
the FAC auto-buyer (``autobuy_trigger_dir``; see watcher.fac_autobuy).
Keyword-only messages are relayed but arm nothing (user, 2026-11-11: group
chat hits sale words all the time; 20 s polling is too much for that).

``relays`` (2026-11-11, user): other vendors relayed the same way as FAC
(BOIL): every channel post, and group messages with the vendor's shop link
or a staff sale post. ``staff_usernames`` narrows "admin" to the vendor's own
accounts when the group has many community admins.

``watch_channels`` (2026-11-10, user): other vendors' channels the account
follows (DMIT). Only posts naming a watched plan are relayed, with their
short links resolved to PIDs; pushed like the FAC channel, never polled.

``topic_groups`` (2026-11-26, user): chat groups read for a topic (LeiKwan
「利群會聚」). A staff member's message (or a channel post forwarded into the
group) with a sale or topic word is relayed at once; anyone else's message
naming the topic is collected and sent as a digest every few hours. Every
hit is also appended to a JSONL log. Never wakes an auto-buyer.

Pins (2026-12-10, user): for a relay with an alert file (BOIL), an older
post pinned now is relayed again with a 📌 note, and with a sale word it
opens an alert window (see ``handle_pin``).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Union

import requests

from .config import load_config, telegram_credentials
from .fac_trigger import alert_every, open_alert, post_trigger
from .providers.tgchannel import keyword_labels, resolve_links
from .telegram import TelegramClient as BotClient
from .telegram import TelegramError, format_channel_post


LOG = logging.getLogger("fac_tg_watch")
CST = timezone(timedelta(hours=8))
AUTH_FAILED_EXIT = 3
DEFAULT_KEYWORDS = (
    "黑五", "black friday", "雙11", "双11", "雙十一", "双十一", "年付", "年繳",
    "年缴", "special-regulations", "優惠碼", "优惠码", "折扣碼", "折扣码",
    "優惠券", "优惠券", "上架", "上新", "補貨", "补货", "預售", "预售", "限時",
    "限时", "限量", "活動", "活动", "週年", "周年", "anniversary",
)
FAC_HOSTS = ("fachost.cloud", "fachost.com")
# A post pinned within this long of being sent was relayed when it came.
PIN_FRESH_SECONDS = 600
# One pin is handled once, whichever update reports it first.
PIN_REPEAT_SECONDS = 1800


def link_pattern(hosts: Iterable[str]) -> "re.Pattern[str]":
    return re.compile(
        r"https?://(?:www\.)?(?:%s)(?![\w.-])[^\s<>\"')\]]*" % "|".join(re.escape(h) for h in hosts),
        re.I,
    )


LINK = link_pattern(FAC_HOSTS)


def message_urls(text: str, entities: Iterable[Any] = (), buttons: Any = None) -> List[str]:
    """Every URL in a message: plain text, hidden text links and buttons."""
    urls: List[str] = []
    for value in re.findall(r"https?://[^\s<>\"')\]]+", text or ""):
        urls.append(value)
    for entity in entities or ():
        url = getattr(entity, "url", None)
        if url:
            urls.append(url)
    for row in buttons or ():
        for button in row:
            url = getattr(button, "url", None)
            if url:
                urls.append(url)
    seen: Set[str] = set()
    result = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def fac_links(urls: Iterable[str], pattern: "re.Pattern[str]" = LINK) -> List[str]:
    return [url for url in urls if pattern.match(url)]


def matches_keyword(text: str, keywords: Iterable[str]) -> bool:
    lowered = (text or "").casefold()
    return any(keyword.casefold() in lowered for keyword in keywords)


def group_relay_reason(
    text: str,
    urls: List[str],
    sender_is_admin: bool,
    keywords: Iterable[str],
    pattern: "re.Pattern[str]" = LINK,
    vendor: str = "FAC",
) -> Optional[str]:
    """Why a group message is relayed, or None to skip it."""
    if fac_links(urls, pattern):
        return "含 %s 链接" % vendor
    if sender_is_admin and matches_keyword(text, keywords):
        return "管理员 + 活动关键词"
    return None


def format_relay(
    source: str,
    when: Any,
    text: str,
    urls: List[str],
    link: Optional[str],
    sender: Optional[str] = None,
    reason: Optional[str] = None,
    edited: bool = False,
    vendor: str = "FAC",
    pattern: "re.Pattern[str]" = LINK,
) -> str:
    heading = {
        "channel": "📣 %s 公告频道%s" % (vendor, "（已编辑）" if edited else ""),
        "group": "💬 %s 群消息" % vendor,
    }[source]
    lines = ["<b>%s</b>" % heading]
    meta = []
    if when is not None:
        meta.append(when.astimezone(CST).strftime("%m-%d %H:%M"))
    if sender:
        meta.append(html.escape(sender))
    if reason:
        meta.append(html.escape(reason))
    if meta:
        lines.append(" · ".join(meta))
    lines.append("")
    body = (text or "").strip() or "（无文字，可能是图片或文件）"
    if len(body) > 3000:
        body = body[:3000] + "…"
    lines.append(html.escape(body))
    links = fac_links(urls, pattern)
    if links:
        lines.append("")
        lines.append("<b>%s 链接：</b>" % html.escape(vendor))
        for url in links[:10]:
            lines.append('<a href="%s">%s</a>' % (html.escape(url, quote=True), html.escape(url)))
    if link:
        lines.extend(["", '<a href="%s">打开原消息</a>' % html.escape(link, quote=True)])
    return "\n".join(lines)


def pinned_id(message: Any) -> Optional[int]:
    """The post a "pinned «…»" service message points at, else None."""
    if type(getattr(message, "action", None)).__name__ != "MessageActionPinMessage":
        return None
    value = getattr(message, "reply_to_msg_id", None)
    return int(value) if value else None


def text_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


class RelayState:
    """Last relayed channel post and text digests, so restarts don't repeat."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("channel_last_id", None)
        self.data.setdefault("digests", {})

    def relay(self, name: Optional[str]) -> Dict[str, Any]:
        """FAC keeps the top-level keys (older files); other vendors nest."""
        if name is None:
            return self.data
        entry = self.data.setdefault("relays", {}).setdefault(name, {})
        entry.setdefault("channel_last_id", None)
        entry.setdefault("digests", {})
        return entry

    def save(self) -> None:
        for entry in [self.data] + list((self.data.get("relays") or {}).values()):
            digests = entry["digests"]
            if len(digests) > 500:
                for key in sorted(digests, key=lambda value: int(value))[:-500]:
                    digests.pop(key, None)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


def _env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for line in path.read_text("utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.strip().split("=", 1)
            values[key] = value
    return values


def _display(entity: Any) -> str:
    if entity is None:
        return "?"
    name = " ".join(
        part for part in (getattr(entity, "first_name", None), getattr(entity, "last_name", None)) if part
    ) or getattr(entity, "title", None) or ""
    username = getattr(entity, "username", None)
    return "%s%s" % (name, " @%s" % username if username else "")


def vendor_channel(item: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
    """One ``watch_channels`` entry; ``watched_pids_from`` copies a provider's
    ``watch_pids`` so the two lists cannot drift apart."""
    watched = {str(pid) for pid in item.get("watched_pids") or []}
    source = item.get("watched_pids_from")
    if source:
        for provider in config.get("providers") or []:
            if provider.get("name") == source:
                watched.update(str(spec["pid"]) for spec in provider.get("watch_pids") or [])
    return {
        "name": str(item.get("name") or "频道"),
        "ids": [int(value) for value in item["ids"]],
        # Trading channels: a post must also say "restock" and not "buy/sell".
        "require_words": [str(word) for word in item.get("require_words") or []],
        "skip_words": [str(word) for word in item.get("skip_words") or []],
        "keywords": {
            str(label): [str(alias) for alias in aliases]
            for label, aliases in (item.get("keywords") or {}).items()
        },
        "hosts": [str(host) for host in item.get("resolve_hosts") or []],
        "watched": watched,
        # A post naming one of ``autobuy_labels`` wakes that vendor's buyer
        # (DMIT T1.WEE, user 2026-12-18): a trigger for ``autobuy_url``.
        "autobuy_dir": (str(Path(str(config.get("_path") or "config.yaml")).parent / str(item["autobuy_trigger_dir"]))
                        if item.get("autobuy_trigger_dir") else None),
        "autobuy_labels": [str(label) for label in item.get("autobuy_labels") or []],
        "autobuy_url": str(item.get("autobuy_url") or ""),
    }


def topic_reason(
    text: str,
    trusted: bool,
    topic_words: Iterable[str],
    sale_words: Iterable[str],
) -> Optional[str]:
    """``"staff"`` (send now), ``"topic"`` (digest) or None for a group message."""
    on_topic = matches_keyword(text, topic_words)
    if trusted and (on_topic or matches_keyword(text, sale_words)):
        return "staff"
    if on_topic:
        return "topic"
    return None


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def format_topic_hit(name: str, item: Dict[str, Any]) -> str:
    lines = ["<b>📣 %s 群：老板/销售发言</b>" % html.escape(name)]
    lines.append(" · ".join(html.escape(part) for part in (item["when"], item["sender"]) if part))
    if item.get("reply"):
        lines.extend(["", "<i>↪ 回复：%s</i>" % html.escape(item["reply"])])
    lines.extend(["", html.escape(item["text"] or "（无文字）")])
    lines.extend(["", '<a href="%s">打开原消息</a>' % html.escape(item["link"], quote=True)])
    return "\n".join(lines)


def format_topic_digest(name: str, topic: str, items: List[Dict[str, Any]], limit: int = 3500) -> List[str]:
    """One or more messages (Telegram caps a message at 4096 characters)."""
    header = "<b>🗂 %s 群「%s」讨论摘要（%d 条）</b>" % (html.escape(name), html.escape(topic), len(items))
    blocks = []
    for item in items:
        block = ["• %s %s" % (html.escape(item["when"]), html.escape(item["sender"]))]
        if item.get("reply"):
            block.append("  <i>↪ %s</i>" % html.escape(item["reply"]))
        block.append("  %s  <a href=\"%s\">原消息</a>" % (
            html.escape(item["text"] or "（无文字）"), html.escape(item["link"], quote=True)))
        blocks.append("\n".join(block))
    messages: List[str] = []
    current = header
    for block in blocks:
        if len(current) + len(block) + 2 > limit and current != header:
            messages.append(current)
            current = header + "（续）"
        current += "\n\n" + block
    messages.append(current)
    return messages


class TopicGroup:
    """A chat group read for one topic (``topic_groups`` entry)."""

    def __init__(self, item: Dict[str, Any], base: Path):
        self.name = str(item.get("name") or "群")
        self.group_id = int(item["group_id"])
        self.topic = str(item.get("topic") or self.name)
        # User IDs (usernames change); a linked channel's ID counts as staff too.
        self.staff_ids = {int(value) for value in item.get("staff_ids") or []}
        self.topic_words = [str(word) for word in item.get("topic_words") or []]
        self.sale_words = [str(word) for word in item.get("sale_words") or DEFAULT_KEYWORDS]
        self.digest_seconds = max(600, int(item.get("digest_seconds", 7200)))
        self.digest_max_items = max(5, int(item.get("digest_max_items", 30)))
        self.log_path = base / str(item.get("log_file") or "data/tg/topic_%s.jsonl" % self.group_id)
        # Hourly "seen/hits" log line: shows the group's updates still arrive.
        self.seen = 0
        self.hits = 0
        self.counted_at = time.monotonic()
        self.first_logged = False


class Relay:
    """One vendor's announcement channel and chat group."""

    def __init__(self, name: str, item: Dict[str, Any], base: Path, primary: bool = False):
        self.name = name
        # FAC's state stays at the top level of relay_state.json.
        self.state_key = None if primary else name
        self.channel_id = int(item["channel_id"])
        self.channel_username = item.get("channel_username")
        self.group_id = int(item["group_id"]) if item.get("group_id") else None
        self.link = link_pattern(item.get("link_hosts") or (FAC_HOSTS if primary else ()))
        self.keywords = list(item.get("keywords") or DEFAULT_KEYWORDS)
        # Admin bots count only with this username prefix (FAC's own fac_*).
        self.bot_prefix = str(item.get("admin_bot_prefix") or ("fac_" if primary else "")).lower()
        self.staff = {
            str(value).lower().lstrip("@") for value in item.get("staff_usernames") or []
        }
        # BOIL: a channel/staff post naming a promo code reaches the buyer
        # even without a shop link (the buyer learns the code from the text).
        self.promo_words = [str(word) for word in item.get("promo_words") or []]
        self.promo_url = str(item.get("promo_url") or "")
        # One queue per buyer: a list fans each trigger out (BOIL, 2 accounts).
        trigger_dir = item.get("autobuy_trigger_dir")
        self.trigger_dir: Union[str, List[str], None] = (
            [str(base / str(value)) for value in trigger_dir] if isinstance(trigger_dir, list)
            else str(base / str(trigger_dir)) if trigger_dir else None)
        # BOIL (2026-11-27): alert windows, during which the channel is also
        # pulled (see watcher.fac_trigger.open_alert). An announcement from the
        # channel or staff with these words but no shop link opens one.
        alert_file = item.get("alert_file")
        self.alert_file = str(base / str(alert_file)) if alert_file else None
        self.prep_words = [str(word) for word in item.get("prep_words") or []]
        self.pull_daily_cap = int(item.get("pull_daily_cap", 600))
        self.admins: Set[int] = set()
        self.admins_at = 0.0

    def is_admin(self, user: Any) -> bool:
        username = (getattr(user, "username", None) or "").lower()
        if self.staff:
            return username in self.staff
        # Group-management bots (lottery, cleanup) are noise.
        if getattr(user, "bot", False):
            return bool(self.bot_prefix) and username.startswith(self.bot_prefix)
        return True


def announced_time(text: str, now: Optional[float] = None) -> Optional[float]:
    """The sale time an announcement names ("23:00", "0:00 JST"), as a Unix
    time within the next day (this host runs on Taiwan / China time)."""
    match = re.search(r"(?<!\d)([01]?\d|2[0-3])\s*[:：]\s*([0-5]\d)(?!\d)", text or "")
    if not match:
        return None
    now = time.time() if now is None else now
    base = datetime.fromtimestamp(now).replace(hour=int(match.group(1)), minute=int(match.group(2)),
                                               second=0, microsecond=0)
    when = base.timestamp()
    if re.search(r"JST|日本時間|日本时间", text[match.start():match.end() + 12], re.I):
        when -= 3600  # JST is an hour ahead
    if when < now - 300:
        when += 24 * 3600
    return when if when - now <= 24 * 3600 else None


def open_prep_alert(relay: "Relay", text: str, urls: Iterable[str], now: Optional[float] = None,
                    pinned: Optional[int] = None) -> bool:
    """An announcement (sale words, no shop link) opens an alert window: 20
    minutes at 3 s, or 2 s from 2 minutes before to 3 minutes after the time
    it names. An older post BOIL pins now (``pinned``: its id) counts even
    with a shop link: the pin is the news, and it never wakes a buyer."""
    if not relay.alert_file or not relay.prep_words:
        return False
    if pinned is None and relay.link.search(" ".join(urls) + " " + (text or "")):
        return False
    lowered = (text or "").casefold()
    if not any(word.casefold() in lowered for word in relay.prep_words):
        return False
    now = time.time() if now is None else now
    prefix = "pin-%d-" % pinned if pinned is not None else ""
    when = announced_time(text, now)
    if when is not None and when - now > 120:
        return open_alert(relay.alert_file, "%sannounce-%d" % (prefix, int(when)), 5, 2, start=when - 120, now=now)
    return open_alert(relay.alert_file, prefix + "announce", 20, 3, now=now)


class FacTelegramWatch:
    def __init__(self, config: Dict[str, Any], bot: Optional[BotClient]):
        from telethon import TelegramClient

        base = Path(config["_path"]).parent
        self.cfg = config["fac_tg_watch"]
        session_dir = (base / str(self.cfg.get("session_dir", "data/tg"))).resolve()
        creds = _env_file(session_dir / "user.env")
        self.client = TelegramClient(
            str(session_dir / "fac_user"), int(creds["TG_API_ID"]), creds["TG_API_HASH"]
        )
        self.bot = bot
        self.relays = [Relay("FAC", self.cfg, base, primary=True)] + [
            Relay(str(item["name"]), item, base) for item in self.cfg.get("relays") or []
        ]
        self.by_channel = {relay.channel_id: relay for relay in self.relays}
        self.by_group = {relay.group_id: relay for relay in self.relays if relay.group_id is not None}
        self.trigger_dir = self.relays[0].trigger_dir
        self.keywords = self.relays[0].keywords
        self.catch_up_seconds = max(60, int(self.cfg.get("catch_up_seconds", 600)))
        self.admin_refresh_seconds = max(300, int(self.cfg.get("admin_refresh_seconds", 3600)))
        self.state = RelayState(session_dir / "relay_state.json")
        self._lock = asyncio.Lock()
        self.vendor_channels = [
            vendor_channel(item, config) for item in self.cfg.get("watch_channels") or []
        ]
        self.vendor_by_id = {
            chat_id: vendor for vendor in self.vendor_channels for chat_id in vendor["ids"]
        }
        self.state.data.setdefault("vendor_last_ids", {})
        self.topic_groups = {
            group.group_id: group
            for group in (TopicGroup(item, base) for item in self.cfg.get("topic_groups") or [])
        }
        self.state.data.setdefault("topic_groups", {})
        self._empty_logged: Set[int] = set()
        self.http = requests.Session()
        # "chat:post" -> when its pin was handled (time.monotonic()).
        self._pins: Dict[str, float] = {}

    async def notify(self, message: str) -> None:
        if not self.bot:
            LOG.info("notification disabled: %s", message.replace("\n", " | "))
            return
        try:
            await asyncio.to_thread(self.bot.send, message)
        except TelegramError:
            LOG.exception("relay notification failed")

    def trigger(
        self, source: str, text: str, urls: List[str], trusted: bool, relay: Optional[Relay] = None
    ) -> None:
        """Queue a sighting for the auto-buyer: a FAC link from the channel or
        a group admin. Keywords alone, or links from other members, don't."""
        links = fac_links(urls, relay.link if relay else LINK)
        directory = relay.trigger_dir if relay else self.trigger_dir
        if trusted and links:
            post_trigger(directory, source, links, text)
        elif (trusted and relay is not None and relay.promo_url
              and any(word.casefold() in (text or "").casefold() for word in relay.promo_words)):
            post_trigger(directory, source, [relay.promo_url], text, promo=True)

    @staticmethod
    def _channel_link(relay: Relay, message_id: int) -> str:
        if relay.channel_username:
            return "https://t.me/%s/%s" % (relay.channel_username, message_id)
        return "https://t.me/c/%s/%s" % (str(relay.channel_id)[4:], message_id)

    async def refresh_admins(self, relay: Relay, force: bool = False) -> None:
        if relay.group_id is None or (
            not force and time.monotonic() - relay.admins_at < self.admin_refresh_seconds
        ):
            return
        from telethon.tl.types import ChannelParticipantsAdmins

        admins: Set[int] = set()
        try:
            async for user in self.client.iter_participants(relay.group_id, filter=ChannelParticipantsAdmins):
                if relay.is_admin(user):
                    admins.add(int(user.id))
        except Exception:
            LOG.exception("cannot list %s group admins; keeping %d known", relay.name, len(relay.admins))
            return
        relay.admins = admins
        relay.admins_at = time.monotonic()
        LOG.info("%s group admins refreshed: %d", relay.name, len(admins))

    async def handle_channel(self, message: Any, edited: bool = False) -> None:
        relay = self.by_channel.get(int(getattr(message, "chat_id", 0) or 0), self.relays[0])
        pin = pinned_id(message)
        if pin is not None:
            # The "pinned «…»" line itself (pushed, pulled or caught up): once.
            async with self._lock:
                state = self.state.relay(relay.state_key)
                if state["digests"].get(str(message.id)) == "pin":
                    return
                state["digests"][str(message.id)] = "pin"
                last = state["channel_last_id"]
                if last is None or message.id > last:
                    state["channel_last_id"] = message.id
                self.state.save()
            await self.handle_pin(relay, relay.channel_id, pin)
            return
        async with self._lock:
            state = self.state.relay(relay.state_key)
            key = str(message.id)
            digest = text_digest(message.raw_text or "")
            previous = state["digests"].get(key)
            if previous == digest:
                return
            if edited and previous is None:
                # Edit of a post from before this watcher started: skip old history.
                last = state["channel_last_id"]
                if last is None or message.id <= last:
                    state["digests"][key] = digest
                    self.state.save()
                    return
            urls = message_urls(message.raw_text, message.entities, message.buttons)
            self.trigger("tg-channel", message.raw_text, urls, True, relay)
            open_prep_alert(relay, message.raw_text, urls)
            await self.notify(
                format_relay(
                    "channel",
                    message.date,
                    message.raw_text,
                    urls,
                    self._channel_link(relay, message.id),
                    edited=edited and previous is not None,
                    vendor=relay.name,
                    pattern=relay.link,
                )
            )
            state["digests"][key] = digest
            last = state["channel_last_id"]
            if last is None or message.id > last:
                state["channel_last_id"] = message.id
            self.state.save()

    async def handle_group(self, message: Any) -> None:
        relay = self.by_group.get(int(getattr(message, "chat_id", 0) or 0))
        if relay is None:
            return
        # Channel posts auto-forwarded into the group are relayed already.
        fwd = getattr(message, "fwd_from", None)
        if int(message.sender_id or 0) == relay.channel_id or (fwd and getattr(fwd, "channel_post", None)):
            return
        await self.refresh_admins(relay)
        sender_id = int(message.sender_id or 0)
        is_admin = sender_id in relay.admins
        urls = message_urls(message.raw_text, message.entities, message.buttons)
        reason = group_relay_reason(
            message.raw_text, urls, is_admin, relay.keywords, relay.link, relay.name
        )
        if not reason:
            return
        self.trigger("tg-group", message.raw_text, urls, is_admin, relay)
        if is_admin:
            open_prep_alert(relay, message.raw_text, urls)
        sender = await message.get_sender()
        link = "https://t.me/c/%s/%s" % (str(relay.group_id)[4:], message.id)
        await self.notify(
            format_relay(
                "group", message.date, message.raw_text, urls, link, _display(sender), reason,
                vendor=relay.name, pattern=relay.link,
            )
        )

    async def handle_pin(self, relay: Relay, chat_id: int, pinned: int, pinner: Optional[int] = None) -> None:
        """A post was pinned in ``relay``'s channel or group (user, 2026-12-10).
        A post pinned within minutes of being sent was relayed when it came;
        an older one pinned now is news again: relayed with a 📌 note and,
        with a sale word, it opens an alert window (see open_prep_alert). In
        the group only a pin by BOIL's own accounts, or of their post or a
        channel post, counts. Relays without an alert file ignore pins."""
        if not relay.alert_file:
            return
        key = "%s:%s" % (chat_id, pinned)
        if time.monotonic() - self._pins.get(key, float("-inf")) < PIN_REPEAT_SECONDS:
            return
        self._pins[key] = time.monotonic()
        message = await self.client.get_messages(chat_id, ids=pinned)
        if message is None:
            LOG.info("%s pin of %s/%s: post not found", relay.name, chat_id, pinned)
            return
        in_group = chat_id != relay.channel_id
        if in_group:
            await self.refresh_admins(relay)
            sender = int(message.sender_id or 0)
            fwd = getattr(message, "fwd_from", None)
            if not (pinner in relay.admins or sender in relay.admins or sender == relay.channel_id
                    or (fwd and getattr(fwd, "channel_post", None))):
                LOG.info("%s group pin of %s by %s skipped (not BOIL's own)", relay.name, pinned, pinner)
                return
        if message.date is not None and time.time() - message.date.timestamp() < PIN_FRESH_SECONDS:
            LOG.info("%s pinned its new post %s/%s (relayed when sent)", relay.name, chat_id, pinned)
            return
        text = message.raw_text or ""
        urls = message_urls(text, message.entities, message.buttons)
        opened = open_prep_alert(relay, text, urls, pinned=pinned)
        LOG.info("%s pinned an older post %s/%s%s", relay.name, chat_id, pinned,
                 ": alert window opened" if opened else "")
        link = ("https://t.me/c/%s/%s" % (str(chat_id)[4:], pinned) if in_group
                else self._channel_link(relay, pinned))
        await self.notify(
            "📌 <b>%s %s置顶了一条旧帖</b>%s\n\n" % (
                html.escape(relay.name), "群里" if in_group else "频道",
                "：已进入警戒（TG 加快拉取，买家先续好通行证）" if opened else "")
            + format_relay("group" if in_group else "channel", message.date, text, urls, link,
                           vendor=relay.name, pattern=relay.link)
        )

    async def handle_vendor(self, message: Any) -> None:
        chat_id = int(message.chat_id)
        vendor = self.vendor_by_id.get(chat_id)
        if vendor is None:
            return
        async with self._lock:
            last = self.state.data["vendor_last_ids"].get(str(chat_id))
            if last is not None and message.id <= last:
                return
            self.state.data["vendor_last_ids"][str(chat_id)] = message.id
            self.state.save()
        text = message.raw_text or ""
        urls = message_urls(text, message.entities, message.buttons)
        if not text and not urls:
            if chat_id not in self._empty_logged:
                # @DMITstock posts arrived empty on 11-10; keep one for a look.
                self._empty_logged.add(chat_id)
                LOG.info("empty post %s/%s: %s", chat_id, message.id, str(message.to_dict())[:1500])
            return
        labels = keyword_labels(text, urls, vendor["keywords"])
        if not labels:
            return
        if vendor["skip_words"] and matches_keyword(text, vendor["skip_words"]):
            LOG.info("vendor post %s/%s skipped (trade post): %s", chat_id, message.id, text[:80])
            return
        if vendor["require_words"] and not matches_keyword(text, vendor["require_words"]):
            return
        links = await asyncio.to_thread(
            resolve_links, self.http, urls, vendor["hosts"], vendor["watched"]
        )
        chat = await message.get_chat()
        username = getattr(chat, "username", None)
        link = (
            "https://t.me/%s/%s" % (username, message.id)
            if username
            else "https://t.me/c/%s/%s" % (str(chat_id)[4:], message.id)
        )
        LOG.info("vendor post %s/%s: %s", chat_id, message.id, labels)
        if vendor["autobuy_dir"] and set(labels) & set(vendor["autobuy_labels"]):
            post_trigger(vendor["autobuy_dir"], "tg-vendor", [vendor["autobuy_url"]] if vendor["autobuy_url"] else links, text)
        await self.notify(
            format_channel_post(
                "%s · %s" % (vendor["name"], getattr(chat, "title", None) or chat_id),
                labels,
                text,
                links,
                link,
                message.date.astimezone(CST).strftime("%m-%d %H:%M") if message.date else None,
            )
        )

    def _topic_state(self, group: TopicGroup) -> Dict[str, Any]:
        entry = self.state.data["topic_groups"].setdefault(str(group.group_id), {})
        entry.setdefault("pending", [])
        entry.setdefault("last_digest", 0)
        return entry

    async def handle_topic(self, message: Any) -> None:
        group = self.topic_groups.get(int(getattr(message, "chat_id", 0) or 0))
        if group is None:
            return
        group.seen += 1
        if not group.first_logged:
            group.first_logged = True
            LOG.info("%s group: first message since start (%s)", group.name, message.id)
        text = message.raw_text or ""
        sender_id = int(message.sender_id or 0)
        fwd = getattr(message, "fwd_from", None)
        fwd_channel = getattr(getattr(fwd, "from_id", None), "channel_id", None) if fwd else None
        trusted = sender_id in group.staff_ids or (
            fwd_channel is not None and int("-100%s" % fwd_channel) in group.staff_ids
        )
        reason = topic_reason(text, trusted, group.topic_words, group.sale_words)
        if not reason:
            return
        group.hits += 1
        reply = None
        if getattr(message, "reply_to_msg_id", None):
            try:
                original = await message.get_reply_message()
                if original is not None:
                    reply = "%s：%s" % (
                        _display(await original.get_sender()), _clip(original.raw_text or "（图片/文件）", 150)
                    )
            except Exception:
                LOG.exception("%s reply lookup failed", group.name)
        item = {
            "id": message.id,
            "when": message.date.astimezone(CST).strftime("%m-%d %H:%M") if message.date else "",
            "sender": _display(await message.get_sender()),
            "reason": reason,
            "text": _clip(text, 3000 if reason == "staff" else 500),
            "reply": reply,
            "link": "https://t.me/c/%s/%s" % (str(group.group_id)[4:], message.id),
        }
        LOG.info("%s topic hit %s/%s: %s", group.name, reason, message.id, item["text"][:80])
        try:
            group.log_path.parent.mkdir(parents=True, exist_ok=True)
            with group.log_path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(item, ensure_ascii=False) + "\n")
            os.chmod(group.log_path, 0o600)
        except OSError:
            LOG.exception("%s topic log write failed", group.name)
        if reason == "staff":
            await self.notify(format_topic_hit(group.name, item))
            return
        async with self._lock:
            state = self._topic_state(group)
            state["pending"].append(item)
            full = len(state["pending"]) >= group.digest_max_items
            self.state.save()
        if full:
            await self.send_topic_digest(group)

    async def send_topic_digest(self, group: TopicGroup) -> None:
        async with self._lock:
            state = self._topic_state(group)
            items = list(state["pending"])
            state["pending"] = []
            state["last_digest"] = time.time()
            self.state.save()
        if not items:
            return
        for message in format_topic_digest(group.name, group.topic, items):
            await self.notify(message)

    async def _topic_digest_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            for group in list(self.topic_groups.values()):
                if time.monotonic() - group.counted_at >= 3600:
                    LOG.info("%s group last hour: %d messages seen, %d hits", group.name, group.seen, group.hits)
                    group.seen = group.hits = 0
                    group.counted_at = time.monotonic()
                try:
                    if time.time() - self._topic_state(group)["last_digest"] >= group.digest_seconds:
                        await self.send_topic_digest(group)
                except Exception:
                    LOG.exception("%s topic digest failed", group.name)

    async def catch_up_vendors(self) -> None:
        for chat_id in self.vendor_by_id:
            last = self.state.data["vendor_last_ids"].get(str(chat_id))
            if last is None:
                latest = await self.client.get_messages(chat_id, limit=1)
                self.state.data["vendor_last_ids"][str(chat_id)] = latest[0].id if latest else 0
                self.state.save()
                continue
            missed = []
            async for message in self.client.iter_messages(chat_id, min_id=last, reverse=True, limit=50):
                missed.append(message)
            for message in missed:
                try:
                    await self.handle_vendor(message)
                except Exception:
                    LOG.exception("vendor post handling failed")

    async def catch_up(self, relay: Relay) -> None:
        """Relay channel posts missed while disconnected (cheap, one API call)."""
        state = self.state.relay(relay.state_key)
        last = state["channel_last_id"]
        if last is None:
            latest = await self.client.get_messages(relay.channel_id, limit=1)
            state["channel_last_id"] = latest[0].id if latest else 0
            self.state.save()
            return
        missed = []
        async for message in self.client.iter_messages(relay.channel_id, min_id=last, reverse=True, limit=50):
            missed.append(message)
        for message in missed:
            await self.handle_channel(message)

    async def _alert_loop(self) -> None:
        """Inside an alert window, also ask the channel for its newest post
        (one message, ``every`` seconds) in case Telegram's push is slow; a
        post found first is handled exactly like a pushed one (no repeats)."""
        from telethon.errors import FloodWaitError

        relays = [relay for relay in self.relays if relay.alert_file]
        last_pull: Dict[str, float] = {}
        pulls: Dict[str, int] = {}
        paused_until = 0.0
        capped: Set[str] = set()
        while True:
            await asyncio.sleep(0.5)
            for relay in relays:
                every = alert_every(relay.alert_file)
                if every is None or time.time() < paused_until:
                    continue
                if time.monotonic() - last_pull.get(relay.name, float("-inf")) < every:
                    continue
                day = "%s:%s" % (relay.name, time.strftime("%Y-%m-%d"))
                if pulls.get(day, 0) >= relay.pull_daily_cap:
                    if day not in capped:
                        capped.add(day)
                        LOG.warning("%s: %d channel pulls today, push only until tomorrow", relay.name, pulls[day])
                    continue
                last_pull[relay.name] = time.monotonic()
                pulls = {key: value for key, value in pulls.items() if key.endswith(day[-10:])}
                pulls[day] = pulls.get(day, 0) + 1
                try:
                    latest = await self.client.get_messages(relay.channel_id, limit=1)
                except FloodWaitError as exc:
                    paused_until = time.time() + max(int(getattr(exc, "seconds", 0) or 0), 1800)
                    LOG.warning("%s channel pull: flood wait %ss; push only for a while", relay.name,
                                getattr(exc, "seconds", "?"))
                    continue
                except Exception:
                    LOG.exception("%s channel pull failed", relay.name)
                    continue
                if not latest:
                    continue
                last = self.state.relay(relay.state_key)["channel_last_id"]
                if last is not None and latest[0].id > last:
                    LOG.info("%s channel post %s pulled (before or without its push)", relay.name, latest[0].id)
                    await self.handle_channel(latest[0])

    async def _catch_up_loop(self) -> None:
        while True:
            await asyncio.sleep(self.catch_up_seconds)
            for relay in self.relays:
                try:
                    await self.catch_up(relay)
                except Exception:
                    LOG.exception("%s channel catch-up failed", relay.name)
            try:
                await self.catch_up_vendors()
            except Exception:
                LOG.exception("vendor channel catch-up failed")

    async def run(self) -> int:
        from telethon import events
        from telethon.errors import UnauthorizedError

        await self.client.connect()
        try:
            if not await self.client.is_user_authorized():
                await self.notify("<b>⚠️ FAC TG 监听：登录已失效</b>\n\n需要重新登录 TG 账号后才能继续转发。")
                return AUTH_FAILED_EXIT
            me = await self.client.get_me()
            LOG.info("logged in as id=%s", me.id)
            # Resolve every chat once so events can match them by ID. FAC must
            # open; a later vendor that fails is dropped with a log line.
            first_starts = []
            for relay in list(self.relays):
                try:
                    await self.client.get_entity(relay.channel_id)
                    if relay.group_id is not None:
                        await self.client.get_entity(relay.group_id)
                except Exception:
                    if relay is self.relays[0]:
                        raise
                    LOG.exception("cannot open %s chats; skipping that relay", relay.name)
                    self.relays.remove(relay)
                    continue
                await self.refresh_admins(relay, force=True)
                if self.state.relay(relay.state_key)["channel_last_id"] is None:
                    first_starts.append(relay)
                await self.catch_up(relay)
            self.by_channel = {relay.channel_id: relay for relay in self.relays}
            self.by_group = {
                relay.group_id: relay for relay in self.relays if relay.group_id is not None
            }
            for chat_id in list(self.vendor_by_id):
                try:
                    await self.client.get_entity(chat_id)
                except Exception:
                    LOG.exception("cannot open vendor channel %s; skipping it", chat_id)
                    self.vendor_by_id.pop(chat_id)
            await self.catch_up_vendors()
            if self.vendor_by_id:
                LOG.info("watching vendor channels: %s", sorted(self.vendor_by_id))

                @self.client.on(events.NewMessage(chats=list(self.vendor_by_id)))
                async def on_vendor(event):  # noqa: ANN001
                    try:
                        await self.handle_vendor(event.message)
                    except Exception:
                        LOG.exception("vendor post handling failed")

            @self.client.on(events.NewMessage(chats=list(self.by_channel)))
            async def on_channel(event):  # noqa: ANN001
                await self.handle_channel(event.message)

            @self.client.on(events.MessageEdited(chats=list(self.by_channel)))
            async def on_channel_edit(event):  # noqa: ANN001
                await self.handle_channel(event.message, edited=True)

            if self.by_group:
                @self.client.on(events.NewMessage(chats=list(self.by_group)))
                async def on_group(event):  # noqa: ANN001
                    try:
                        await self.handle_group(event.message)
                    except Exception:
                        LOG.exception("group message handling failed")

            # Pins: the "pinned «…»" service line (channel and group), and the
            # channel's own pin update in case no such line comes.
            pin_relays = [relay for relay in self.relays if relay.alert_file]
            if pin_relays:
                from telethon.tl.types import UpdatePinnedChannelMessages

                @self.client.on(events.ChatAction(chats=[relay.channel_id for relay in pin_relays] + [
                    relay.group_id for relay in pin_relays if relay.group_id is not None]))
                async def on_pin(event):  # noqa: ANN001
                    message = event.action_message
                    pin = pinned_id(message) if message is not None else None
                    if not event.new_pin or pin is None:
                        return
                    chat = int(event.chat_id)
                    try:
                        if chat in self.by_channel:
                            await self.handle_channel(message)
                        elif chat in self.by_group:
                            await self.handle_pin(self.by_group[chat], chat, pin, int(message.sender_id or 0))
                    except Exception:
                        LOG.exception("pin handling failed")

                @self.client.on(events.Raw(types=UpdatePinnedChannelMessages))
                async def on_raw_pin(update):  # noqa: ANN001
                    relay = self.by_channel.get(int("-100%s" % update.channel_id))
                    if not update.pinned or relay is None or not relay.alert_file:
                        return
                    try:
                        for pin in update.messages:
                            await self.handle_pin(relay, relay.channel_id, int(pin))
                    except Exception:
                        LOG.exception("pin handling failed")

            # Topic groups are extras: a group that cannot be opened is dropped
            # with a log line and never holds up the FAC relay.
            for group_id in list(self.topic_groups):
                try:
                    await self.client.get_entity(group_id)
                except Exception:
                    LOG.exception("cannot open topic group %s; skipping it", group_id)
                    self.topic_groups.pop(group_id)
            if self.topic_groups:
                LOG.info("watching topic groups: %s", sorted(self.topic_groups))

                @self.client.on(events.NewMessage(chats=list(self.topic_groups)))
                async def on_topic(event):  # noqa: ANN001
                    try:
                        await self.handle_topic(event.message)
                    except Exception:
                        LOG.exception("topic group message handling failed")

                for group in self.topic_groups.values():
                    state = self._topic_state(group)
                    if not state.get("announced"):
                        state["announced"] = True
                        state["last_digest"] = time.time()
                        self.state.save()
                        await self.notify(
                            "<b>✅ %s 群监听已启动</b>\n\n老板/销售发的活动或「%s」消息马上转发；"
                            "群友讨论「%s」每 %d 小时汇总一次。"
                            % (html.escape(group.name), html.escape(group.topic),
                               html.escape(group.topic), group.digest_seconds // 3600)
                        )

            for relay in first_starts:
                await self.notify(
                    "<b>✅ %s TG 监听已启动</b>\n\n公告频道每条都会转发；群里只转发含 %s 链接、"
                    "或%s发的活动消息。"
                    % (relay.name, relay.name, "官方账号" if relay.staff else "管理员")
                )
            tasks = [asyncio.ensure_future(self._catch_up_loop())]
            if any(relay.alert_file for relay in self.relays):
                tasks.append(asyncio.ensure_future(self._alert_loop()))
            if self.topic_groups:
                tasks.append(asyncio.ensure_future(self._topic_digest_loop()))
            try:
                await self.client.run_until_disconnected()
            finally:
                for task in tasks:
                    task.cancel()
            return 1
        except UnauthorizedError:
            LOG.exception("Telegram session rejected")
            await self.notify("<b>⚠️ FAC TG 监听：登录已失效</b>\n\n需要重新登录 TG 账号后才能继续转发。")
            return AUTH_FAILED_EXIT
        finally:
            await self.client.disconnect()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    config = load_config(args.config)
    if not (config.get("fac_tg_watch") or {}).get("enabled", False):
        LOG.info("fac_tg_watch is disabled in the config")
        return 0
    bot = None
    if not args.no_notify:
        credentials = telegram_credentials()
        if not credentials["token"] or not credentials["chat_id"]:
            LOG.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
            return 2
        bot = BotClient(credentials["token"], credentials["chat_id"])
    async def run() -> int:
        # Build the client inside the running loop: Telethon (and asyncio.Lock
        # on 3.9) bind to the loop current at construction time.
        return await FacTelegramWatch(config, bot).run()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
