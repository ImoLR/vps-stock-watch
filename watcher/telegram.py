from __future__ import annotations

import html
import logging
import re
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import requests

from .autobuy_status import LIVE_STATES, effective_state, sort_statuses
from .models import Change, ChangeType, Product


LOG = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        error_code: Optional[int] = None,
        description: Optional[str] = None,
    ):
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.description = description


class TelegramClient:
    def __init__(self, token: str, chat_id: str, timeout: int = 20):
        self._token = token
        self.chat_id = str(chat_id)
        self.timeout = timeout
        self.base_url = "https://api.telegram.org/bot%s" % token
        self.session = requests.Session()

    def send(
        self, text: str, reply_markup: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        request: Dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            request["reply_markup"] = reply_markup
        result = self._post("sendMessage", request)
        return result if isinstance(result, dict) else {}

    def answer_callback(
        self, callback_query_id: str, text: Optional[str] = None, show_alert: bool = False
    ) -> None:
        request: Dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
        }
        if text:
            request["text"] = text
        self._post("answerCallbackQuery", request)

    def _post(self, method: str, request: Dict[str, Any]) -> Any:
        try:
            response = self.session.post(
                self.base_url + "/" + method,
                json=request,
                timeout=self.timeout,
            )
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            # requests exceptions can contain the full bot-token URL.
            raise TelegramError("Telegram request failed (%s)" % type(exc).__name__) from None
        if not isinstance(payload, dict):
            raise TelegramError("Telegram request failed: invalid JSON response")
        if response.status_code >= 400 or not payload.get("ok"):
            raise self._api_error("Telegram request failed", response.status_code, payload)
        return payload.get("result")

    def commands(self, offset: int) -> List[Dict[str, Any]]:
        try:
            response = self.session.get(
                self.base_url + "/getUpdates",
                params={
                    "offset": offset,
                    "timeout": 0,
                    "allowed_updates": '["message","callback_query"]',
                },
                timeout=self.timeout,
            )
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise TelegramError("Telegram getUpdates failed (%s)" % type(exc).__name__) from None
        if not isinstance(payload, dict):
            raise TelegramError("Telegram getUpdates failed: invalid JSON response")
        if response.status_code >= 400 or not payload.get("ok"):
            raise self._api_error(
                "Telegram getUpdates failed", response.status_code, payload
            )
        return list(payload.get("result", []))

    def _api_error(
        self, context: str, status: int, payload: Dict[str, Any]
    ) -> TelegramError:
        raw_code = payload.get("error_code")
        error_code = (
            raw_code
            if isinstance(raw_code, int) and not isinstance(raw_code, bool)
            else None
        )
        raw_description = payload.get("description")
        description = self._sanitize_description(raw_description)
        details = ["HTTP %s" % status]
        if error_code is not None:
            details.append("error_code=%s" % error_code)
        if description:
            details.append("description=%s" % description)
        return TelegramError(
            "%s: %s" % (context, "; ".join(details)),
            status=status,
            error_code=error_code,
            description=description or None,
        )

    def _sanitize_description(self, value: Any) -> str:
        if not isinstance(value, str):
            return ""
        clean = " ".join(value.replace(self._token, "[redacted]").split())
        return clean[:500]

    def set_commands(self, commands: List[Dict[str, str]]) -> None:
        self._post("setMyCommands", {"commands": commands})

    def bot_commands(self) -> List[Dict[str, str]]:
        result = self._post("getMyCommands", {})
        return list(result) if isinstance(result, list) else []


INTERVAL_MENU_CALLBACK = "scan_interval:menu"
INTERVAL_BACK_CALLBACK = "scan_interval:back"
INTERVAL_PROVIDER_PREFIX = "scan_interval:provider:"
STOCK_MENU_CALLBACK = "stock:menu"
STOCK_PROVIDER_PREFIX = "stock:provider:"
ROUTE_STATUS_CALLBACK = "route:misaka"
ROUTE_BACK_CALLBACK = "route:back"
AUTOBUY_CALLBACK = "autobuy:menu"
AUTOBUY_START_PREFIX = "autobuy:start:"
AUTOBUY_START_CONFIRM_PREFIX = "autobuy:start!:"
AUTOBUY_STOP_PREFIX = "autobuy:stop:"
AUTOBUY_INTERVAL_PREFIX = "autobuy:interval:"
STATUS_BACK_CALLBACK = "status:menu"
STOCK_MESSAGE_LIMIT = 3900

BOT_COMMANDS = [
    {"command": "status", "description": "查看监控状态"},
    {"command": "stock", "description": "查询当前可购买库存"},
    {"command": "autobuy", "description": "查看抢购程序"},
]


def status_menu_markup(route_enabled: bool = False) -> Dict[str, Any]:
    rows = []
    if route_enabled:
        rows.append(
            [{"text": "🛣 Misaka 当前线路", "callback_data": ROUTE_STATUS_CALLBACK}]
        )
    rows.append(
        [{"text": "⏱ 设置扫描间隔", "callback_data": INTERVAL_MENU_CALLBACK}]
    )
    rows.append([{"text": "🛒 抢购程序", "callback_data": AUTOBUY_CALLBACK}])
    return {"inline_keyboard": rows}


def autobuy_markup(statuses: Iterable[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Start/stop and interval buttons for every buyer whose process is alive."""
    rows = []
    for status in sort_statuses(list(statuses)):
        state = effective_state(status)
        if state not in LIVE_STATES:
            continue
        name = str(status["name"])
        title = str(status.get("title") or name)
        control = status.get("control") or {}
        stopped = bool(control["paused"]) if "paused" in control else state == "paused"
        rows.append(
            [
                {
                    "text": ("▶️ 启动 " if stopped else "⏹ 停止 ") + title,
                    "callback_data": (AUTOBUY_START_PREFIX if stopped else AUTOBUY_STOP_PREFIX)
                    + name,
                },
                {"text": "⏱ 间隔", "callback_data": AUTOBUY_INTERVAL_PREFIX + name},
            ]
        )
    rows.append(
        [
            {"text": "🔄 刷新", "callback_data": AUTOBUY_CALLBACK},
            {"text": "← 返回状态", "callback_data": STATUS_BACK_CALLBACK},
        ]
    )
    return {"inline_keyboard": rows}


def autobuy_confirm_markup(name: str) -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ 确认启动", "callback_data": AUTOBUY_START_CONFIRM_PREFIX + name},
                {"text": "取消", "callback_data": AUTOBUY_CALLBACK},
            ]
        ]
    }


def format_autobuy_start_confirm(status: Dict[str, Any]) -> str:
    return (
        "⚠️ <b>%s</b> 上次已经抢到：\n%s\n\n"
        "启动后一旦有货会<b>再下单一台并扣款</b>。确认启动吗？"
        % (
            html.escape(str(status.get("title") or status.get("name"))),
            html.escape(str(status.get("result") or "-")),
        )
    )


def format_autobuy_interval_prompt(status: Dict[str, Any], current: float, low: int, high: int) -> str:
    return (
        "⏱ <b>%s</b> 轮询间隔\n当前：每 %g 秒\n\n请直接发送新的秒数（%d–%d 的整数），"
        "发送“取消”返回。"
        % (html.escape(str(status.get("title") or status.get("name"))), current, low, high)
    )


def route_status_markup() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "← 返回状态", "callback_data": ROUTE_BACK_CALLBACK}]
        ]
    }


def is_currently_available(product: Dict[str, Any]) -> bool:
    if product.get("available") is False:
        return False
    stock = product.get("stock")
    if isinstance(stock, int) and not isinstance(stock, bool):
        return stock > 0
    return product.get("available") is True


def is_hidden_inventory(product: Dict[str, Any]) -> bool:
    metadata = product.get("metadata")
    if not isinstance(metadata, dict):
        return False
    discovery = metadata.get("discovery")
    if isinstance(discovery, dict) and isinstance(discovery.get("hidden"), bool):
        return discovery["hidden"]
    # Compatibility for snapshots written before the unified discovery object.
    return bool(
        metadata.get("hidden_public")
        or metadata.get("configured_extra_pid")
    )


def available_products(provider_state: Dict[str, Any]) -> List[Dict[str, Any]]:
    products = provider_state.get("products", {})
    if not isinstance(products, dict):
        return []
    result = [item for item in products.values() if isinstance(item, dict) and is_currently_available(item)]
    return sorted(
        result,
        key=lambda item: (
            1 if is_hidden_inventory(item) else 0,
            _stock_sort_order(item),
            str(item.get("category") or "").casefold(),
            str(item.get("name") or "").casefold(),
            str(item.get("product_id") or ""),
        ),
    )


def _stock_sort_order(item: Dict[str, Any]) -> int:
    metadata = item.get("metadata")
    value = metadata.get("sort_order") if isinstance(metadata, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 9999


def format_stock_menu(state: Dict[str, Any], provider_names: List[str]) -> str:
    lines = ["<b>📦 当前可购买库存</b>", "", "请选择网站："]
    providers = state.get("providers", {})
    for name in provider_names:
        count = len(available_products(providers.get(name, {})))
        lines.append("%s：%d" % (html.escape(_provider_name(name)), count))
    return "\n".join(lines)


def stock_menu_markup(
    state: Dict[str, Any], provider_names: List[str]
) -> Dict[str, Any]:
    providers = state.get("providers", {})
    rows = []
    for name in provider_names:
        count = len(available_products(providers.get(name, {})))
        rows.append(
            [
                {
                    "text": "%s · %d" % (_provider_name(name), count),
                    "callback_data": STOCK_PROVIDER_PREFIX + name + ":0",
                }
            ]
        )
    rows.append([{"text": "🔄 刷新", "callback_data": STOCK_MENU_CALLBACK}])
    return {"inline_keyboard": rows}


def format_stock_provider(
    state: Dict[str, Any],
    name: str,
    interval: int,
    max_length: int = STOCK_MESSAGE_LIMIT,
    now: Optional[datetime] = None,
) -> List[str]:
    provider = state.get("providers", {}).get(name, {})
    products = available_products(provider)
    monitored = provider.get("products", {})
    monitored_count = len(monitored) if isinstance(monitored, dict) else 0
    if not products:
        lines = [
            "<b>📦 %s 当前库存</b>" % html.escape(_provider_name(name)),
            "",
            "当前暂无可购买库存",
            "监控商品：%d" % monitored_count,
            "最近成功扫描：%s" % _time(provider.get("last_success_at")),
        ]
        if _is_stale(provider.get("last_success_at"), interval, now):
            lines.append("⚠️ 数据可能已过期")
        return ["\n".join(lines)]
    hidden = sum(1 for item in products if is_hidden_inventory(item))
    normal_products = [item for item in products if not is_hidden_inventory(item)]
    hidden_products = [item for item in products if is_hidden_inventory(item)]

    # Leave room for the message header. Category blocks are kept whole whenever
    # possible; oversized categories are split only between product lines.
    body_limit = max(1, max_length - 220)
    body_chunks = _stock_body_chunks(normal_products, hidden_products, body_limit)
    chunk_count = len(body_chunks)
    messages = []
    for index, body in enumerate(body_chunks, 1):
        title = "<b>📦 %s 当前库存" % html.escape(_provider_name(name))
        if chunk_count > 1:
            title += " (%d/%d)" % (index, chunk_count)
        title += "</b>"
        header = [title]
        if index == 1:
            header.extend(["", "当前可购买：%d" % len(products)])
            if hidden:
                header.append("🕵️ 其中隐藏库存：%d" % hidden)
            header.append("最近成功扫描：%s" % _time(provider.get("last_success_at")))
            if _is_stale(provider.get("last_success_at"), interval, now):
                header.append("⚠️ 数据可能已过期")
        message = "\n".join(header + (["", body] if body else []))
        if len(message) > max_length:
            raise ValueError("stock message exceeds Telegram length limit")
        messages.append(message)
    return messages


def stock_provider_markup() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "← 返回网站列表", "callback_data": STOCK_MENU_CALLBACK}]
        ]
    }


def _stock_body_chunks(
    normal_products: List[Dict[str, Any]],
    hidden_products: List[Dict[str, Any]],
    limit: int,
) -> List[str]:
    if not normal_products and not hidden_products:
        return ["当前没有可购买商品。"]

    chunks: List[str] = []
    current = ""
    for section_title, products in (
        ("🟢 正常库存", normal_products),
        ("🕵️ 隐藏库存", hidden_products),
    ):
        if not products:
            continue
        section_pending = True
        for category, category_products in _group_stock_products(products).items():
            lines = [_stock_product_line(item) for item in category_products]
            first_prefix = []
            if section_pending:
                first_prefix.extend(["<b>%s</b>" % section_title, ""])
            first_prefix.append("<b>【%s】</b>" % html.escape(category))
            block = "\n".join(first_prefix + lines)
            candidate = _join_stock_blocks(current, block)
            if len(candidate) <= limit:
                current = candidate
                section_pending = False
                continue

            if current:
                chunks.append(current)
                current = ""

            prefix = first_prefix
            for line_index, line in enumerate(lines):
                if line_index:
                    prefix = ["<b>【%s · 续】</b>" % html.escape(category)]
                candidate = (
                    "\n".join(prefix + [line])
                    if not current
                    else _join_stock_blocks(current, line)
                )
                if len(candidate) > limit and current:
                    chunks.append(current)
                    current = "\n".join(prefix + [line])
                else:
                    current = candidate
                prefix = []
            section_pending = False
    if current:
        chunks.append(current)
    return chunks or ["当前没有可购买商品。"]


def _group_stock_products(
    products: List[Dict[str, Any]],
) -> "OrderedDict[str, List[Dict[str, Any]]]":
    groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
    for item in products:
        category = str(item.get("category") or "未分类")
        groups.setdefault(category, []).append(item)
    return groups


def _stock_product_line(item: Dict[str, Any]) -> str:
    name = html.escape(
        str(item.get("name") or item.get("product_id") or "未命名商品")
    )
    price = html.escape(str(item.get("price") or "价格未提供"))
    cycle = _short_billing_cycle(item.get("billing_cycle"))
    price_cycle = "%s/%s" % (price, html.escape(cycle)) if cycle else price
    url = item.get("url")
    link = (
        '<a href="%s">🛒 直达</a>' % html.escape(str(url), quote=True)
        if url
        else "🛒 链接未提供"
    )
    return "• %s · %s · %s" % (name, price_cycle, link)


def _short_billing_cycle(value: Any) -> str:
    if not value:
        return ""
    shown = str(value).strip()
    normalized = shown.casefold().replace("_", " ").replace("-", " ")
    return {
        "monthly": "月",
        "1 month": "月",
        "quarterly": "季",
        "3 months": "季",
        "semiannually": "半年",
        "semi annually": "半年",
        "6 months": "半年",
        "annually": "年",
        "yearly": "年",
        "12 months": "年",
        "biennially": "两年",
        "2 years": "两年",
        "triennially": "三年",
        "3 years": "三年",
        "one time": "一次性",
        "onetime": "一次性",
    }.get(normalized, shown)


def _join_stock_blocks(left: str, right: str) -> str:
    return "%s\n\n%s" % (left, right) if left else right


INTERVAL_UNITS = {
    "s": 1, "sec": 1, "秒": 1,
    "m": 60, "min": 60, "分": 60, "分钟": 60, "分鐘": 60,
    "h": 3600, "hr": 3600, "小时": 3600, "小時": 3600,
}
_INTERVAL_PART = re.compile(r"([0-9]+)\s*([a-z\u4e00-\u9fff]*)")


def parse_interval(text: str) -> Optional[int]:
    """Parse ``90``, ``90s``, ``30m``, ``2h``, ``1h30m`` or ``2小时`` into seconds.

    A bare number means seconds. Returns ``None`` for anything else
    (decimals, negative numbers, unknown units).
    """
    value = "".join(str(text).split()).casefold()
    if not value:
        return None
    total, position = 0, 0
    for match in _INTERVAL_PART.finditer(value):
        if match.start() != position:
            return None
        unit = match.group(2) or "s"
        if unit not in INTERVAL_UNITS:
            return None
        total += int(match.group(1)) * INTERVAL_UNITS[unit]
        position = match.end()
    return total if position == len(value) else None


def format_duration(seconds: int) -> str:
    """Show an interval as 2 小时 / 30 分钟 / 1 小时 30 分钟 / 45 秒."""
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append("%d 小时" % hours)
    if minutes:
        parts.append("%d 分钟" % minutes)
    if secs or not parts:
        parts.append("%d 秒" % secs)
    return " ".join(parts)


def format_interval_menu(intervals: Dict[str, int], provider_names: List[str]) -> str:
    lines = ["<b>⏱ 扫描间隔设置</b>", ""]
    for name in provider_names:
        lines.append(
            "%s：%s" % (html.escape(_provider_name(name)), format_duration(intervals[name]))
        )
    lines.extend(["", "请选择要修改的商家："])
    return "\n".join(lines)


def interval_menu_markup(provider_names: List[str]) -> Dict[str, Any]:
    rows = [
        [
            {
                "text": _provider_name(name),
                "callback_data": INTERVAL_PROVIDER_PREFIX + name,
            }
        ]
        for name in provider_names
    ]
    rows.append([{"text": "返回", "callback_data": INTERVAL_BACK_CALLBACK}])
    return {"inline_keyboard": rows}


def format_interval_prompt(name: str, current: int, minimum: int, maximum: int) -> str:
    return "\n".join(
        [
            "<b>⏱ 设置 %s 扫描间隔</b>" % html.escape(_provider_name(name)),
            "",
            "当前：%s" % format_duration(current),
            "",
            "请直接输入新的扫描间隔，例如：",
            "90 或 90s = 90 秒；30m = 30 分钟；2h = 2 小时；1h30m = 1 小时 30 分钟",
            "允许范围：%s–%s。" % (format_duration(minimum), format_duration(maximum)),
            "",
            "发送“取消”可退出设置。",
        ]
    )


def format_interval_success(name: str, old: int, new: int) -> str:
    return "\n".join(
        [
            "<b>✅ 设置成功</b>",
            "",
            html.escape(_provider_name(name)),
            "%s → %s" % (format_duration(old), format_duration(new)),
            "",
            "新的扫描间隔已经生效。",
        ]
    )


def format_interval_invalid(minimum: int, maximum: int) -> str:
    return "\n".join(
        [
            "输入无效，请输入 %s–%s 之间的间隔，如 90、30m、2h、1h30m。"
            % (format_duration(minimum), format_duration(maximum)),
            "发送“取消”可退出设置。",
        ]
    )


def format_channel_post(
    source: str,
    labels: List[str],
    text: str,
    links: List[Dict[str, Any]],
    url: Optional[str],
    when: Optional[str] = None,
) -> str:
    """A vendor channel post that names a watched plan (DMIT special plans)."""
    lines = ["<b>📣 %s 新帖（%s）</b>" % (html.escape(source), html.escape("、".join(labels)))]
    if when:
        lines.append(html.escape(when))
    lines.extend(["", html.escape(text[:1200])])
    for item in links:
        if item.get("pid"):
            lines.append(
                "PID %s：%s %s"
                % (
                    html.escape(str(item["pid"])),
                    html.escape("https://www.dmit.io/cart.php?a=add&pid=%s" % item["pid"]),
                    "（已在监控）" if item.get("watched") else "（新 PID，还没在监控里）",
                )
            )
    if url:
        lines.extend(["", '<a href="%s">打开频道帖子</a>' % html.escape(url, quote=True)])
    return "\n".join(lines)


def _format_lowest_tier(provider: str, product: Product) -> str:
    """The cheapest plan of a watched region + routing profile changed."""
    meta = product.metadata
    old, new = meta.get("old_tier"), meta.get("new_tier")

    def tier(value: Optional[Dict[str, Any]], missing: str) -> str:
        if not value:
            return missing
        state = value.get("available")
        return "%s %s%s" % (
            html.escape(str(value.get("name"))),
            html.escape(str(value.get("price") or "")),
            "" if state is None else "（%s）" % ("有货" if state else "无货"),
        )

    if not old:
        heading = "🆕 %s 监控地区新增线路" % provider
    elif not new:
        heading = "🗑 %s 监控地区的线路没了" % provider
    else:
        heading = "🔁 %s 最低档换了机型" % provider
    lines = ["<b>%s</b>" % html.escape(heading), ""]
    _append(lines, "地区", product.region)
    _append(lines, "线路", meta.get("routing_profile"))
    lines.append("原最低档：%s" % tier(old, "（没有这条线路）"))
    lines.append("现最低档：%s" % tier(new, "（这条线路已没有机型）"))
    if new and product.url:
        lines.extend(["", '<a href="%s">打开购买页</a>' % html.escape(product.url, quote=True)])
    return "\n".join(lines)


def format_change(change: Change, suspicious_keywords: Iterable[str]) -> str:
    product, old = change.product, change.old
    provider = _provider_name(product.provider)
    if product.metadata.get("catalog_event") == "sale_category":
        is_open = bool(product.available)
        if change.type == ChangeType.NEW:
            heading = "🆕 %s 新增监控活动分类" % provider
        elif is_open:
            heading = "🎉 %s 活动分类已开放" % provider
        else:
            heading = "🔒 %s 活动分类已关闭" % provider
        lines = [
            "<b>%s</b>" % html.escape(heading),
            "",
            "分类：%s" % html.escape(product.name),
            "状态：%s"
            % ("已开放" if is_open else "未开放（%s）" % product.metadata.get("closed_label", "404")),
        ]
        if is_open and product.metadata.get("product_count") is not None:
            lines.append("商品数：%s" % product.metadata["product_count"])
        listed = product.metadata.get("listed_in_menu")
        if is_open and isinstance(listed, bool):
            lines.append(
                "商城菜单：%s" % ("已列出（公开）" if listed else "未列出（隐藏分组，等频道公布）")
            )
        if product.url:
            lines.extend(["", '<a href="%s">打开活动分类</a>' % html.escape(product.url, quote=True)])
        return "\n".join(lines)
    if product.metadata.get("catalog_event") == "channel_post":
        meta = product.metadata
        return format_channel_post(
            provider, meta.get("labels") or [], str(meta.get("text") or product.name),
            meta.get("links") or [], product.url,
        )
    if (
        change.type == ChangeType.NEW
        and product.metadata.get("catalog_event") == "region"
    ):
        return "\n".join(
            [
                "<b>🌏 %s 发现新地区</b>" % html.escape(provider),
                "",
                "地区：%s" % html.escape(product.name),
                "Region ID：%s" % html.escape(product.product_id),
            ]
        )
    if product.metadata.get("catalog_event") == "lowest_tier":
        return _format_lowest_tier(provider, product)
    headings = {
        ChangeType.NEW: "🆕 %s 发现新品" % provider,
        ChangeType.RESTOCK: "🔥 %s 补货" % provider,
        ChangeType.SOLD_OUT: "🔴 %s 售罄" % provider,
        ChangeType.STOCK: "📦 %s 库存变化" % provider,
        ChangeType.PRICE: "💰 %s 价格变化" % provider,
        ChangeType.PROMOTION: _promotion_heading(provider, product, old),
        ChangeType.NAME: "✏️ %s 商品名称变化" % provider,
        ChangeType.DETAILS: "📝 %s 商品信息变化" % provider,
        ChangeType.REMOVED: "🗑 %s 商品下架" % provider,
    }
    if change.type == ChangeType.NEW and product.metadata.get("hidden_direct_link"):
        headings[ChangeType.NEW] = "🕵️ %s 发现隐藏新品（未上架，可能是提前准备的活动直链）" % provider
    if "pid_reused" in (getattr(change, "fields", None) or []):
        # DMIT special plans: the watched PID now sells another product.
        headings[ChangeType.NAME] = "⚠️ %s 监控的 PID 换成了别的产品（不算补货）" % provider
    if "listing" in (getattr(change, "fields", None) or []):
        # A known PID moved onto / off the store menu (TCSCloud).
        headings[ChangeType.NEW] = "🛒 %s 商品上架到店面" % provider
        headings[ChangeType.REMOVED] = "📤 %s 商品从店面下架（直链可能仍能下单）" % provider
    lines = ["<b>%s</b>" % html.escape(headings[change.type]), ""]
    lines.append("名称：%s" % html.escape(product.name))
    lines.append("ID / PID：%s" % html.escape(product.product_id))
    if change.type == ChangeType.DETAILS and old:
        labels = {"category": "分类", "specs": "规格", "description": "描述"}
        for field in change.fields:
            if field == "specs":
                for key in list(product.specs) + [k for k in old.specs if k not in product.specs]:
                    if product.specs.get(key) != old.specs.get(key):
                        lines.append(
                            "%s：%s → %s"
                            % (html.escape(key), _shown(old.specs.get(key)), _shown(product.specs.get(key)))
                        )
            elif field == "description":
                lines.append("描述已改动：")
                lines.append(html.escape((product.metadata.get("description") or "")[:500]))
            else:
                lines.append(
                    "%s：%s → %s"
                    % (labels.get(field, field), _shown(getattr(old, field, None)), _shown(getattr(product, field, None)))
                )
    if change.type == ChangeType.NAME and old:
        lines.append("原名称：%s" % html.escape(old.name))
    _append(lines, "类型", product.category)
    _append(lines, "地区", product.region)
    _append(lines, "价格", product.price)
    _append(lines, "付款周期", product.billing_cycle)
    for key, label in (
        ("cpu", "CPU"), ("ram", "RAM"), ("disk", "硬盘"),
        ("traffic", "流量"), ("bandwidth", "带宽"),
        ("ipv4", "IPv4"), ("ipv6", "IPv6"),
    ):
        _append(lines, label, product.specs.get(key))
    if change.type == ChangeType.RESTOCK:
        lines.append("状态：无货 → 有货")
    elif change.type == ChangeType.SOLD_OUT:
        lines.append("状态：有货 → 无货")
    elif product.available is not None:
        lines.append("状态：%s" % ("有货" if product.available else "无货"))
    elif (
        change.type == ChangeType.NEW
        and product.metadata.get("catalog_only")
        and isinstance(product.metadata.get("catalog_available"), bool)
    ):
        lines.append(
            "状态：%s"
            % ("有货" if product.metadata["catalog_available"] else "无货")
        )
    if old and "stock" in change.fields:
        lines.append("库存：%s → %s" % (old.stock, product.stock))
    elif product.stock is not None:
        lines.append("库存：%s" % product.stock)
    if change.type == ChangeType.PRICE and old:
        if "price" in change.fields:
            lines.append("价格变化：%s → %s" % (_shown(old.price), _shown(product.price)))
        if "billing_cycle" in change.fields:
            lines.append(
                "付款周期变化：%s → %s"
                % (_shown(old.billing_cycle), _shown(product.billing_cycle))
            )
        if "pricing" in change.fields:
            # Keep the provider's tier order (7 / 30 / 90 days), not alphabetical.
            cycles = list(product.pricing) + [
                cycle for cycle in old.pricing if cycle not in product.pricing
            ]
            for cycle in cycles:
                if old.pricing.get(cycle) != product.pricing.get(cycle):
                    lines.append(
                        "%s价格：%s → %s"
                        % (
                            html.escape(_cycle_label(cycle)),
                            _shown(old.pricing.get(cycle)),
                            _shown(product.pricing.get(cycle)),
                        )
                    )
    if change.type == ChangeType.NEW and product.pricing:
        for cycle, price in product.pricing.items():
            lines.append("%s：%s" % (html.escape(_cycle_label(cycle)), _shown(price)))
    if change.type == ChangeType.PROMOTION and old:
        for field, label in (
            ("original_price", "原价"),
            ("sale_price", "促销价"),
            ("discount_amount", "优惠金额"),
            ("discount_percentage", "优惠比例"),
            ("promotion", "促销"),
        ):
            if field in change.fields:
                lines.append(
                    "%s：%s → %s"
                    % (label, _shown(getattr(old, field)), _shown(getattr(product, field)))
                )
    if change.type == ChangeType.NEW and _suspicious(product, suspicious_keywords):
        lines.extend(["", "⚠️ 疑似测试商品"])
    if product.url:
        lines.extend(["", '<a href="%s">购买 / 查看商品</a>' % html.escape(product.url, quote=True)])
    return "\n".join(lines)


def format_provider_outage(
    name: str, last_success: Optional[str], error: Optional[str], reminder: bool = False
) -> str:
    return "\n".join(
        [
            "<b>⚠️ %s 监控%s</b>"
            % (html.escape(_provider_name(name)), "仍然异常（每 12 小时提醒）" if reminder else "异常"),
            "",
            "上次成功：%s" % _time(last_success),
            "错误：%s" % html.escape((error or "未知")[:300]),
            "",
            "这期间该商家的上新、补货、价格变化都收不到；恢复后会再通知。",
        ]
    )


def format_provider_recovery(name: str, alerted_at: Optional[str]) -> str:
    return "\n".join(
        [
            "<b>✅ %s 监控已恢复</b>" % html.escape(_provider_name(name)),
            "",
            "异常通知时间：%s" % _time(alerted_at),
            "恢复时间：%s" % _time(datetime.now(timezone.utc).isoformat()),
        ]
    )


def format_status(
    state: Dict[str, Any],
    provider_intervals: Optional[Dict[str, int]] = None,
    route_state: Optional[Dict[str, Any]] = None,
    route_interval: Optional[int] = None,
    enabled: Optional[Iterable[str]] = None,
) -> str:
    providers = state.get("providers", {})
    if enabled is not None:
        # Disabled providers keep their old state; don't report it as live.
        names = set(enabled)
        providers = {name: value for name, value in providers.items() if name in names}
    all_products = [item for provider in providers.values() for item in provider.get("products", {}).values()]
    available = sum(1 for item in all_products if item.get("available") is True)
    healthy = bool(providers) and all(
        provider.get("last_success_at") and not provider.get("last_error")
        for provider in providers.values()
    )
    successes = [
        provider.get("last_success_at")
        for provider in providers.values()
        if provider.get("last_success_at")
    ]
    lines = [
        "<b>%s VPS Stock Watch 状态</b>" % ("✅" if healthy else "⚠️"),
        "",
        "程序状态：%s" % ("正常" if healthy else "异常或尚未完成首次检查"),
        "最近成功：%s" % _time(max(successes) if successes else None),
    ]
    lines.append("Provider 数量：%s" % len(providers))
    lines.append("商品数量：%s" % len(all_products))
    lines.append("当前有货：%s" % available)
    lines.append("累计发现新品：%s" % state.get("counters", {}).get("new_products", 0))
    lines.append("累计通知：%s" % state.get("counters", {}).get("notifications", 0))
    for name, provider in sorted(providers.items()):
        provider_products = list(provider.get("products", {}).values())
        provider_available = sum(
            1 for item in provider_products if item.get("available") is True
        )
        provider_healthy = bool(provider.get("last_success_at")) and not provider.get("last_error")
        lines.extend(
            [
                "",
                "<b>%s</b>" % html.escape(_provider_name(name)),
                "状态：%s" % ("正常" if provider_healthy else "异常或尚未完成首次检查"),
                "最近检查：%s" % _time(provider.get("last_check_at")),
                "最近成功：%s" % _time(provider.get("last_success_at")),
            ]
        )
        stats = provider.get("catalog_stats")
        if name == "misaka" and isinstance(stats, dict):
            lines.extend(
                [
                    "重点地区：%s" % html.escape(" / ".join(stats.get("focus_regions", []))),
                    "重点商品：%s%s"
                    % (
                        stats.get("focused_products", 0),
                        "（每个地区每条线路最便宜的一档）"
                        if stats.get("lowest_tier_only")
                        else "",
                    ),
                    "当前有货：%s" % stats.get("focused_available", 0),
                    "全球地区：%s" % stats.get("global_regions", 0),
                    (
                        "已扫描：%s 个地区 / %s 个商品（只扫重点地区）"
                        % (stats.get("scanned_regions", 0), stats.get("global_products", 0))
                        if stats.get("focus_regions_only")
                        else "全球 Catalog 商品：%s" % stats.get("global_products", 0)
                    ),
                ]
            )
            if isinstance(route_state, dict):
                route_healthy = bool(route_state.get("last_success_at")) and not route_state.get(
                    "last_error"
                )
                lines.extend(
                    [
                        "Route Watch：%s"
                        % ("正常" if route_healthy else "异常或尚未完成首次检查"),
                        "线路节点：%s" % len(route_state.get("nodes", {})),
                        "最后线路检测：%s" % _time(route_state.get("last_success_at")),
                        "最近线路变化：%s" % _time(route_state.get("last_change_at")),
                    ]
                )
                if route_interval is not None:
                    lines.append("线路扫描间隔：%s" % format_duration(route_interval))
                lines.append(
                    "最近线路错误：%s"
                    % html.escape(str(route_state.get("last_error") or "无"))
                )
        else:
            lines.extend(
                [
                    "商品：%s" % len(provider_products),
                    "有货：%s" % provider_available,
                ]
            )
        if provider_intervals and name in provider_intervals:
            lines.append("扫描间隔：%s" % format_duration(provider_intervals[name]))
        lines.append("最近错误：%s" % html.escape(str(provider.get("last_error") or "无")))
    return "\n".join(lines)


def format_route_changes(changes: List[Any], operator_target_count: int) -> str:
    from .route_watch import premium_networks

    first = changes[0]
    node = first.node
    operator = first.target.get("operator")
    previous = first.previous
    current = first.current
    old_features = set(previous.get("features", []))
    new_features = set(current.get("features", []))
    feature_changes = ["+ %s" % item for item in sorted(new_features - old_features)]
    feature_changes.extend("- %s" % item for item in sorted(old_features - new_features))
    old_premium, new_premium = premium_networks(previous), premium_networks(current)
    if "CN2 GIA" in new_premium and "CN2 GT" in old_premium:
        feature_changes.insert(0, "CN2 半程（GT）→ 全程（GIA）")
    elif "CN2 GT" in new_premium and "CN2 GIA" in old_premium:
        feature_changes.insert(0, "CN2 全程（GIA）→ 半程（GT）")
    target_labels = "、".join(
        str(change.target.get("label") or change.target.get("ip")) for change in changes
    )
    lines = [
        "<b>🛣 Misaka 线路变化</b>",
        "",
        "节点：%s %s" % (html.escape(str(node.get("location"))), html.escape(str(node.get("level")))),
        "Test IPv4：%s%s" % (html.escape(str(node.get("test_ipv4"))), html.escape(_subnet_note(node))),
        "方向：%s" % html.escape(_direction(node)),
        "运营商：%s" % html.escape(_operator_name(operator)),
    ]
    if node.get("direction") == "inbound":
        lines.append("大陆测试点：%s" % html.escape(str(current.get("source_label") or "未知")))
    else:
        lines.append("目标：%s" % html.escape(target_labels))
    lines += [
        "",
        "原路径：%s" % html.escape(_route_path(previous)),
        "当前路径：%s" % html.escape(_route_path(current)),
        "精品线路：%s → %s"
        % (
            html.escape("、".join(premium_networks(previous)) or "无"),
            html.escape("、".join(premium_networks(current)) or "无"),
        ),
        "关键变化：%s" % html.escape("；".join(feature_changes) or "Transit ASN 路径改变"),
        "一致性：%d/%d 个%s目标确认变化"
        % (len(changes), max(operator_target_count, len(changes)), html.escape(_operator_name(operator))),
    ]
    old_rtt = previous.get("destination_rtt_ms")
    new_rtt = current.get("destination_rtt_ms")
    if old_rtt is not None or new_rtt is not None:
        lines.append("目标延迟：%s → %s" % (_rtt(old_rtt), _rtt(new_rtt)))
    lines.extend(
        ["", "⚠️ 检测到经两次连续测量确认的%s线路特征变化"
         % ("去程" if node.get("direction") == "inbound" else "回程")]
    )
    return "\n".join(lines)


ROUTE_REGION_NAMES = {"HK": "香港", "TW": "台湾", "JP": "日本"}


def _region_name(country: str) -> str:
    return ROUTE_REGION_NAMES.get(str(country).upper(), str(country))


def format_route_outage(
    last_success: Optional[str], error: Optional[str], failures: int, reminder: bool = False
) -> str:
    return "\n".join(
        [
            "<b>⚠️ Misaka 线路监控%s</b>" % ("仍然异常（提醒）" if reminder else "异常"),
            "",
            "连续失败：%d 轮" % failures,
            "上次成功：%s" % _time(last_success),
            "错误：%s" % html.escape((error or "未知")[:300]),
            "",
            "这期间港/台/日回程线路都没在测（库存监控不受影响）；恢复后会再通知。",
        ]
    )


def format_route_recovery(alerted_at: Optional[str]) -> str:
    return "\n".join(
        [
            "<b>✅ Misaka 线路监控已恢复</b>",
            "",
            "异常通知时间：%s" % _time(alerted_at),
            "恢复时间：%s" % _time(datetime.now(timezone.utc).isoformat()),
        ]
    )


def format_route_region_skipped(country: str, reason: str, since: Optional[str] = None) -> str:
    """``since`` set = a reminder that the region is still skipped."""
    title = "仍在暂停检测（提醒）" if since else "暂停检测"
    return "\n".join(
        [
            "<b>⚠️ Misaka 线路监控：%s%s</b>" % (html.escape(_region_name(country)), title),
            "",
        ]
        + (["暂停开始：%s" % _time(since)] if since else [])
        + [
            "原因：%s" % html.escape(reason[:300]),
            "",
            "ping.sx 测试点和 Misaka 官网测速 IP 连同一网段都不是、或者测试点本身测不了时，这个地区不测；"
            "其他地区照常检测，恢复后自动通知。",
        ]
    )


def format_route_region_subnet(country: str, entry: Dict[str, Any]) -> str:
    return "\n".join(
        [
            "<b>⚠️ Misaka 线路监控：%s先用旧测试点测</b>" % html.escape(_region_name(country)),
            "",
            "ping.sx 测试点 %s：%s"
            % (html.escape(str(entry.get("probe_id"))), html.escape(str(entry.get("probe_ipv4")))),
            "官网测速 IP：%s" % html.escape("、".join(entry.get("official") or []) or "无"),
            "",
            "两个 IP 在同一网段，应该是同一条线路换了机器，ping.sx 还没跟上。先从旧测试点接着测，"
            "这期间的线路变化消息会注明；ping.sx 换到官网 IP 后自动改测新的并通知。",
        ]
    )


def format_route_region_matched(
    country: str, entry: Dict[str, Any], node: Dict[str, Any]
) -> str:
    return "\n".join(
        [
            "<b>✅ Misaka 线路监控：%s的 ping.sx 测试点已换到官网 IP</b>"
            % html.escape(_region_name(country)),
            "",
            "原来测的：测试点 %s（%s）"
            % (html.escape(str(entry.get("probe_id"))), html.escape(str(entry.get("probe_ipv4")))),
            "现在测的：测试点 %s（%s），和官网一致"
            % (html.escape(str(node.get("id"))), html.escape(str(node.get("test_ipv4")))),
            "",
            "已恢复严格核对，以后从这个测试点测。",
        ]
    )


def format_route_region_fallback(country: str, entry: Dict[str, Any]) -> str:
    return "\n".join(
        [
            "<b>⚠️ Misaka 线路监控：%s改从大陆反向测</b>" % html.escape(_region_name(country)),
            "",
            "原因：%s" % html.escape(str(entry.get("reason") or "")[:300]),
            "现在测的：Misaka 官网测速 IP %s" % html.escape(str(entry.get("test_ipv4"))),
            "方向：去程（中国大陆 → Misaka），用 Globalping 的大陆电信/联通/移动测试点",
            "",
            "去程只看各运营商有没有走精品线路（CN2/9929/10099/CMIN2 等，电信分 CN2 半程 GT / 全程 GIA），有变化才通知；"
            "测试点换城市或个别轮次测不到不通知，连续 24 小时都测不成才通知；"
            "ping.sx 测试点恢复后自动改回回程并通知。",
        ]
    )


def format_route_globalping_outage(
    country: str, entry: Dict[str, Any], reminder: bool = False
) -> str:
    return "\n".join(
        [
            "<b>⚠️ Misaka 线路监控：%s去程%s</b>"
            % (html.escape(_region_name(country)), "仍然测不了（提醒）" if reminder else "一直测不了"),
            "",
            "开始：%s" % _time(entry.get("since")),
            "最近错误：%s" % html.escape(str(entry.get("last_error") or "未知")[:300]),
            "",
            "Globalping 上大陆电信/联通/移动的测试点都用不了；其他地区照常检测，恢复后会再通知。",
        ]
    )


def format_route_globalping_back(country: str, entry: Dict[str, Any]) -> str:
    return "\n".join(
        [
            "<b>✅ Misaka 线路监控：%s去程恢复检测</b>" % html.escape(_region_name(country)),
            "",
            "测不了开始：%s" % _time(entry.get("since")),
        ]
    )


def format_route_region_fallback_over(country: str, since: Optional[str]) -> str:
    return "\n".join(
        [
            "<b>✅ Misaka 线路监控：%s的 ping.sx 测试点恢复了</b>" % html.escape(_region_name(country)),
            "",
            "反向测开始：%s" % _time(since),
            "已改回回程（Misaka → 中国大陆）检测。",
        ]
    )


def format_route_latency(items: List[Any], threshold: float, confirm: int, low: bool) -> str:
    """``items``: (node, target, snapshot) of routes that crossed ``threshold``."""
    from .route_watch import premium_networks

    regions = "、".join(sorted({_region_name(str(node.get("country_code"))) for node, _t, _s in items}))
    if low:
        lines = ["<b>⚡ Misaka %s延迟低于 %.0f ms</b>" % (html.escape(regions), threshold), ""]
    else:
        lines = ["<b>Misaka %s延迟回到 %.0f ms 以上</b>" % (html.escape(regions), threshold), ""]
    for node, target, snapshot in items:
        lines.append("%s · %s：%s%s" % (
            html.escape(_operator_name(target.get("operator"))),
            html.escape(_direction(node).split("（")[0]),
            _rtt(snapshot.get("destination_rtt_ms")),
            "（连续 %d 次）" % confirm if low else "",
        ))
        if node.get("direction") == "inbound":
            lines.append("　大陆测试点：%s" % html.escape(str(snapshot.get("source_label") or "未知")))
        lines.append("　路径：%s" % html.escape(_route_path(snapshot)))
        lines.append("　精品线路：%s" % html.escape("、".join(premium_networks(snapshot)) or "无"))
    if low:
        lines.extend(["", "可能换成了全程优质线路（GIA），值得看看。"])
    return "\n".join(lines)


def _direction(node: Dict[str, Any]) -> str:
    if node.get("direction") == "inbound":
        return "去程（中国大陆 → Misaka，Globalping 大陆测试点）"
    return "回程（Misaka → 中国大陆）"


def _subnet_note(node: Dict[str, Any]) -> str:
    if not node.get("official_ipv4"):
        return ""
    return "（测试点 IP 和官网测速 IP %s 不一致，同一网段）" % "、".join(node["official_ipv4"])


def format_route_region_back(country: str, since: Optional[str]) -> str:
    return "\n".join(
        [
            "<b>✅ Misaka 线路监控：%s恢复检测</b>" % html.escape(_region_name(country)),
            "",
            "暂停开始：%s" % _time(since),
            "恢复时间：%s" % _time(datetime.now(timezone.utc).isoformat()),
        ]
    )


def format_route_status(
    route_state: Dict[str, Any], max_length: int = STOCK_MESSAGE_LIMIT
) -> List[str]:
    initialized = bool(route_state.get("initialized"))
    healthy = bool(route_state.get("last_success_at")) and not route_state.get("last_error")
    header = "\n".join(
        [
            "<b>🛣 Misaka 当前线路</b>",
            "",
            "状态：%s"
            % ("正常" if healthy else "异常或尚未完成首次检查"),
            "方向：回程（Misaka → 中国大陆）%s"
            % ("；%s改为去程（大陆 → Misaka）"
               % "、".join(_region_name(c) for c in sorted(route_state.get("fallback_regions") or {}))
               if route_state.get("fallback_regions") else ""),
            "基线：%s" % ("已建立" if initialized else "尚未建立"),
            "最后检测：%s" % _time(route_state.get("last_success_at")),
            "最近变化：%s" % _time(route_state.get("last_change_at")),
            "最近错误：%s" % html.escape(str(route_state.get("last_error") or "无")),
        ]
        + [
            "暂停检测：%s（%s 起）：%s"
            % (
                html.escape(_region_name(country)),
                _time(entry.get("since")),
                html.escape(str(entry.get("reason") or "")[:200]),
            )
            for country, entry in sorted((route_state.get("skipped_regions") or {}).items())
            if isinstance(entry, dict)
        ]
    )
    nodes = route_state.get("nodes", {})
    targets = route_state.get("targets", {})
    routes = route_state.get("routes", {})
    blocks = []
    if isinstance(nodes, dict) and isinstance(routes, dict):
        order = {"HK": 0, "TW": 1, "JP": 2}
        for node_id, node in sorted(
            nodes.items(),
            key=lambda item: (order.get(str(item[1].get("country_code")), 99), str(item[0])),
        ):
            lines = [
                "<b>%s · %s</b>%s"
                % (
                    html.escape(str(node.get("location"))),
                    html.escape(str(node.get("level"))),
                    "（暂停检测，下面是暂停前的结果）" if node.get("skipped") else "",
                ),
                "Test IPv4：%s%s"
                % (html.escape(str(node.get("test_ipv4"))), html.escape(_subnet_note(node))),
            ]
            if node.get("direction") == "inbound":
                lines.append("方向：%s" % html.escape(_direction(node)))
            if node.get("test_ipv6"):
                lines.append("Test IPv6（仅记录）：%s" % html.escape(str(node["test_ipv6"])))
            matching = [
                (key, value)
                for key, value in routes.items()
                if isinstance(value, dict) and str(value.get("node_id")) == str(node_id)
            ]
            for _key, route in sorted(
                matching,
                key=lambda item: str(
                    targets.get(str(item[1].get("target_id")), {}).get("operator", "")
                ),
            ):
                target = targets.get(str(route.get("target_id")), {})
                snapshot = route.get("current") or route.get("baseline") or {}
                lines.extend(
                    [
                        "",
                        "%s · %s"
                        % (
                            html.escape(_operator_name(target.get("operator"))),
                            html.escape(str(target.get("label") or target.get("ip") or "未知目标")),
                        ),
                        "ASN 路径：%s" % html.escape(_route_path(snapshot)),
                    ]
                    + (
                        ["大陆测试点：%s" % html.escape(str(snapshot.get("source_label") or "未知"))]
                        if node.get("direction") == "inbound"
                        else []
                    )
                    + [
                        "线路特征：%s"
                        % html.escape(" / ".join(snapshot.get("features", [])) or "未识别到已知特征"),
                        "目标 RTT：%s" % _rtt(snapshot.get("destination_rtt_ms")),
                    ]
                )
                candidate = route.get("candidate")
                if isinstance(candidate, dict):
                    lines.append(
                        "候选变化：%s/%s 次"
                        % (candidate.get("count", 0), 2)
                    )
            blocks.append("\n".join(lines))
    if not blocks:
        blocks = ["暂无已保存线路数据。"]
    expanded_blocks = []
    for block in blocks:
        part = ""
        for line in block.splitlines():
            candidate = "%s\n%s" % (part, line) if part else line
            if len(candidate) <= max_length:
                part = candidate
                continue
            if part:
                expanded_blocks.append(part)
            while len(line) > max_length:
                expanded_blocks.append(line[:max_length])
                line = line[max_length:]
            part = line
        if part:
            expanded_blocks.append(part)
    messages = []
    current = header
    for block in expanded_blocks:
        candidate = "%s\n\n%s" % (current, block)
        if len(candidate) <= max_length:
            current = candidate
            continue
        messages.append(current)
        current = block
    messages.append(current)
    return messages


def _route_path(snapshot: Dict[str, Any]) -> str:
    path = snapshot.get("normalized_asn_path", []) if isinstance(snapshot, dict) else []
    return " → ".join(str(item) for item in path) or "暂无"


def _operator_name(value: Any) -> str:
    return {
        "China Telecom": "中国电信",
        "China Unicom": "中国联通",
        "China Mobile": "中国移动",
    }.get(str(value), str(value or "未知"))


def _rtt(value: Any) -> str:
    return "%.2f ms" % float(value) if isinstance(value, (int, float)) else "暂无"


def _append(lines: List[str], label: str, value: Optional[str]) -> None:
    if value:
        lines.append("%s：%s" % (label, html.escape(str(value))))


def _shown(value: Optional[str]) -> str:
    return html.escape(str(value)) if value is not None else "未提供"


def _promotion_active(product: Optional[Product]) -> bool:
    if product is None:
        return False
    return any(
        getattr(product, field)
        for field in (
            "original_price",
            "sale_price",
            "discount_amount",
            "discount_percentage",
            "promotion",
        )
    )


def _promotion_heading(
    provider: str, product: Product, old: Optional[Product]
) -> str:
    before = _promotion_active(old)
    after = _promotion_active(product)
    if not before and after:
        action = "开始促销"
    elif before and not after:
        action = "促销结束"
    else:
        action = "折扣变化"
    return "🏷️ %s %s" % (provider, action)


def _cycle_label(value: str) -> str:
    return {
        "monthly": "月付",
        "semiannual": "半年付",
        "annual": "年付",
    }.get(value, value)


def _suspicious(product: Product, keywords: Iterable[str]) -> bool:
    haystack = "%s %s" % (product.name, product.metadata.get("description", ""))
    lowered = haystack.casefold()
    return any(str(keyword).casefold() in lowered for keyword in keywords)


def _time(value: Optional[str]) -> str:
    if not value:
        return "从未"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return html.escape(value)


def _is_stale(
    value: Optional[str], interval: int, now: Optional[datetime] = None
) -> bool:
    if not value:
        return True
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return True
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current.astimezone(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds() > 2 * interval


def _provider_name(value: str) -> str:
    return {
        "nexkr": "NexKr",
        "nnb": "NewNB",
        "dmit": "DMIT",
        "dmitnews": "DMIT 频道",
        "blossom": "Blossom Host",
        "boilcloud": "BOILCLOUD",
        "boilcloud_sale": "BOILCLOUD 活动",
        "cloudiplc": "CloudIPLC",
        "fachost": "FACHOST",
        "fachost_sale": "FACHOST 活动",
        "highend": "HighEnd",
        "leikwanhost": "LeiKwanHost",
        "liqunhuiju": "利群汇聚",
        "tcscloud": "TCSCloud",
        "vmsilo": "VMSILO",
        "misaka": "Misaka",
    }.get(value, value.title())
