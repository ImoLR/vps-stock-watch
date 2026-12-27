from __future__ import annotations

import argparse
import logging
import re
import signal
import sys
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .autobuy_status import (
    LIVE_STATES,
    MAX_INTERVAL as MAX_AUTOBUY_INTERVAL,
    MIN_INTERVAL as MIN_AUTOBUY_INTERVAL,
    Control,
    configured_interval,
    effective_state,
    format_autobuy_status,
    load_statuses,
)
from .config import load_config, telegram_credentials
from .isolated_scan import fetch_products_isolated, terminate_active_scans
from .models import Product
from .providers import build_provider
from .providers.base import BaseProvider
from .quiet_hours import in_quiet_hours, parse_quiet_hours
from .route_watch import (
    MisakaRouteWatcher,
    RouteStateStore,
    RouteWatchScheduler,
)
from .state import StateStore
from .telegram import (
    AUTOBUY_CALLBACK,
    AUTOBUY_INTERVAL_PREFIX,
    AUTOBUY_START_CONFIRM_PREFIX,
    AUTOBUY_START_PREFIX,
    AUTOBUY_STOP_PREFIX,
    BOT_COMMANDS,
    INTERVAL_BACK_CALLBACK,
    INTERVAL_MENU_CALLBACK,
    INTERVAL_PROVIDER_PREFIX,
    ROUTE_BACK_CALLBACK,
    ROUTE_STATUS_CALLBACK,
    STATUS_BACK_CALLBACK,
    STOCK_MENU_CALLBACK,
    STOCK_PROVIDER_PREFIX,
    TelegramClient,
    TelegramError,
    format_change,
    format_interval_invalid,
    format_interval_menu,
    format_interval_prompt,
    format_interval_success,
    format_provider_outage,
    format_provider_recovery,
    format_status,
    format_route_status,
    format_stock_menu,
    format_stock_provider,
    interval_menu_markup,
    parse_interval,
    stock_menu_markup,
    stock_provider_markup,
    status_menu_markup,
    autobuy_confirm_markup,
    autobuy_markup,
    format_autobuy_interval_prompt,
    format_autobuy_start_confirm,
    route_status_markup,
)


LOG = logging.getLogger(__name__)
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 86400


class WatcherApp:
    def __init__(self, config: Dict[str, Any], notifications: bool = True):
        self.config = config
        self.store = StateStore(config["state_path"])
        self.providers: List[BaseProvider] = [
            build_provider(item)
            for item in config["providers"]
            if item.get("enabled", True)
        ]
        if not self.providers:
            raise ValueError("no enabled providers")
        for provider in self.providers:
            parse_quiet_hours(provider.config.get("quiet_hours"))  # a typo fails at start
            saved = self.store.data["providers"].get(provider.name)
            if saved and saved.get("initialized"):
                provider.restore_state(deepcopy(saved))
        credentials = telegram_credentials()
        self.telegram: Optional[TelegramClient] = None
        if notifications:
            if not credentials["token"] or not credentials["chat_id"]:
                raise ValueError(
                    "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required; use --no-notify for local checks"
                )
            self.telegram = TelegramClient(credentials["token"], credentials["chat_id"])
        for provider in self.providers:
            provider.notify = (
                lambda message, name=provider.name: self._send_text(message, "provider=%s notice" % name)
            )
        self.default_interval = int(config["poll_interval_seconds"])
        self.suspicious_keywords = config.get(
            "suspicious_keywords", ["test", "beta", "internal", "do not buy", "测试"]
        )
        self.stopping = False
        self._lock = threading.RLock()
        self._telegram_lock = threading.Lock()
        self._clock = time.monotonic
        self._next_due = {provider.name: 0.0 for provider in self.providers}
        self._running = set()
        # Providers resting in their quiet_hours (logged once on the way in and out).
        self._quiet = set()
        self._provider_threads: Dict[str, threading.Thread] = {}
        self._pending_interval_provider: Optional[str] = None
        # Auto-buyer waiting for a typed poll interval (separate from providers:
        # "nexkr" is both a provider and a buyer name).
        self._pending_autobuy_interval: Optional[str] = None
        route_config = config.get("route_watch")
        self.route_config: Optional[Dict[str, Any]] = (
            route_config
            if isinstance(route_config, dict) and route_config.get("enabled", False)
            else None
        )
        self.route_store: Optional[RouteStateStore] = None
        self.route_scheduler: Optional[RouteWatchScheduler] = None
        if self.route_config:
            self.route_store = RouteStateStore(str(self.route_config["state_path"]))
            route_telegram = None
            if notifications and credentials["token"] and credentials["chat_id"]:
                route_telegram = TelegramClient(
                    credentials["token"], credentials["chat_id"]
                )
            route_watcher = MisakaRouteWatcher(
                self.route_config,
                self.route_store,
                notify=(
                    (lambda message: route_telegram.send(message))
                    if route_telegram
                    else None
                ),
            )
            self.route_scheduler = RouteWatchScheduler(
                route_watcher, self.route_config
            )

    def run_once(self) -> bool:
        success = True
        for provider in self.providers:
            success = self.check(provider) and success
        self.poll_commands()
        return success

    def run_forever(self) -> None:
        self.configure_bot_commands()
        if self.route_scheduler:
            self.route_scheduler.start()
        try:
            while not self.stopping:
                self.run_scheduled_step()
                self.poll_commands()
                time.sleep(2)
        finally:
            if self.route_scheduler:
                self.route_scheduler.stop()
            terminate_active_scans()
            self.wait_for_provider_workers(timeout=5)

    def configure_bot_commands(self) -> None:
        if not self.telegram:
            return
        try:
            with self._telegram_lock:
                self.telegram.set_commands(BOT_COMMANDS)
            LOG.info("configured Telegram bot commands")
        except TelegramError as exc:
            LOG.warning("cannot configure Telegram bot commands: %s", exc)

    def run_scheduled_step(self, now: Optional[float] = None) -> None:
        current = self._clock() if now is None else now
        for provider in self.providers:
            # No request in the quiet hours; the next round is due when they end.
            spec = provider.config.get("quiet_hours")
            quiet = in_quiet_hours(spec)
            if quiet != (provider.name in self._quiet):
                if quiet:
                    self._quiet.add(provider.name)
                    LOG.info("provider=%s quiet hours %s (Taiwan): paused", provider.name, spec)
                else:
                    self._quiet.discard(provider.name)
                    LOG.info("provider=%s quiet hours over: resumed", provider.name)
            if quiet:
                continue
            with self._lock:
                if (
                    current < self._next_due[provider.name]
                    or provider.name in self._running
                ):
                    continue
                self._running.add(provider.name)
                thread = threading.Thread(
                    target=self._run_provider_worker,
                    args=(provider,),
                    name="provider-%s" % provider.name,
                    daemon=True,
                )
                self._provider_threads[provider.name] = thread
            try:
                thread.start()
            except Exception:
                with self._lock:
                    self._running.discard(provider.name)
                    self._provider_threads.pop(provider.name, None)
                raise

    def _run_provider_worker(self, provider: BaseProvider) -> None:
        try:
            ok = self.check(provider)
            with self._lock:
                failures = int(
                    self.store.provider(provider.name).get("consecutive_failures", 0)
                )
                normal = self.provider_interval(provider.name)
                if ok:
                    delay = normal
                else:
                    delay = self._failure_delay(provider, failures, normal)
                self._schedule(provider.name, delay)
                self.store.save()
        except Exception:
            LOG.exception("provider=%s scheduler worker failed", provider.name)
        finally:
            with self._lock:
                self._running.discard(provider.name)
                self._provider_threads.pop(provider.name, None)

    def wait_for_provider_workers(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                threads = list(self._provider_threads.values())
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in threads:
                thread.join(timeout=min(remaining, 0.1))

    @staticmethod
    def _failure_delay(provider: BaseProvider, failures: int, normal: int) -> int:
        """Return a bounded provider-specific retry delay after a failed scan."""
        retry_base = max(
            MIN_SCAN_INTERVAL,
            int(provider.config.get("failure_retry_seconds", normal)),
        )
        maximum = max(
            retry_base,
            int(provider.config.get("max_backoff_seconds", 1800)),
        )
        exponent = max(0, min(int(failures) - 1, 6))
        return min(maximum, retry_base * (2 ** exponent))

    def provider_interval(self, name: str) -> int:
        with self._lock:
            configured = next(
                (
                    item.config.get("interval_seconds", self.default_interval)
                    for item in self.providers
                    if item.name == name
                ),
                self.default_interval,
            )
            override = self.store.provider_intervals().get(name)
            if (
                isinstance(override, int)
                and not isinstance(override, bool)
                and MIN_SCAN_INTERVAL <= override <= MAX_SCAN_INTERVAL
            ):
                return override
            return max(MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, int(configured)))

    def provider_intervals(self) -> Dict[str, int]:
        return {provider.name: self.provider_interval(provider.name) for provider in self.providers}

    def set_provider_interval(self, name: str, seconds: int) -> None:
        if name not in {provider.name for provider in self.providers}:
            raise ValueError("unknown provider")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int)
            or not MIN_SCAN_INTERVAL <= seconds <= MAX_SCAN_INTERVAL
        ):
            raise ValueError("interval is outside the allowed range")
        with self._lock:
            self.store.set_provider_interval(name, seconds)
            self._schedule(name, seconds)
            self.store.save()

    def _schedule(self, name: str, delay: int) -> None:
        with self._lock:
            self._next_due[name] = self._clock() + delay
            self.store.provider(name)["next_check_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=delay)
            ).isoformat().replace("+00:00", "Z")

    def check(self, provider: BaseProvider) -> bool:
        LOG.debug("checking provider=%s", provider.name)
        try:
            products = self._fetch_products(provider)
            with self._lock:
                previous_state = deepcopy(self.store.provider(provider.name))
            products = provider.fill_snapshot(products, previous_state)
            provider.validate_snapshot(products, previous_state)
            additional_changes = provider.additional_changes(products, previous_state)
            with self._lock:
                first_run, changes = self.store.record_success(provider.name, products)
                entry = self.store.provider(provider.name)
                outage_alerted_at = entry.pop("outage_alerted_at", None)
                entry.pop("outage_reminded_at", None)
                provider.update_state_after_success(entry, products)
                if not first_run:
                    changes.extend(additional_changes)
                self.store.save()
            if outage_alerted_at:
                self._send_text(
                    format_provider_recovery(provider.name, outage_alerted_at),
                    "recovery provider=%s" % provider.name,
                )
            # Unchanged scans are the common case; keep them out of the journal.
            LOG.log(
                logging.INFO if first_run or changes else logging.DEBUG,
                "provider=%s success products=%d baseline=%s changes=%d",
                provider.name,
                len(products),
                first_run,
                len(changes),
            )
            if first_run:
                return True
            for change in changes:
                if not provider.should_notify(change):
                    LOG.info(
                        "notification suppressed provider=%s product=%s change=%s",
                        provider.name,
                        change.product.key,
                        change.type.value,
                    )
                    continue
                message = format_change(change, self.suspicious_keywords)
                if self.telegram:
                    try:
                        with self._telegram_lock:
                            self.telegram.send(message)
                    except TelegramError:
                        LOG.exception("notification failed provider=%s product=%s", provider.name, change.product.key)
                        continue
                    with self._lock:
                        self.store.increment_notifications()
                        self.store.save()
                else:
                    LOG.info("notification disabled: %s", message.replace("\n", " | "))
            return True
        except Exception as exc:
            LOG.exception("provider=%s check failed", provider.name)
            with self._lock:
                self.store.record_failure(
                    provider.name, "%s: %s" % (type(exc).__name__, exc)
                )
                entry = self.store.provider(provider.name)
                alert = self._outage_due(entry)
                reminder = not alert and self._outage_reminder_due(entry)
                if alert:
                    entry["outage_alerted_at"] = alert
                if reminder:
                    entry["outage_reminded_at"] = reminder
                self.store.save()
            if alert or reminder:
                self._send_text(
                    format_provider_outage(
                        provider.name, entry.get("last_success_at"), entry["last_error"],
                        reminder=bool(reminder),
                    ),
                    "outage provider=%s" % provider.name,
                )
            return False

    def _outage_reminder_due(self, entry: Dict[str, Any]) -> Optional[str]:
        """An outage already told is told again every outage_repeat_hours
        while it lasts (user, 2026-12-27: one TG is easy to miss)."""
        told = entry.get("outage_reminded_at") or entry.get("outage_alerted_at")
        if not told:
            return None
        now = datetime.now(timezone.utc)
        since = datetime.fromisoformat(str(told).replace("Z", "+00:00"))
        if (now - since).total_seconds() < float(self.config.get("outage_repeat_hours", 12)) * 3600:
            return None
        return now.isoformat().replace("+00:00", "Z")

    def _outage_due(self, entry: Dict[str, Any]) -> Optional[str]:
        """Return the alert timestamp when a provider has been down long enough.

        One alert per outage: ``outage_alerted_at`` stays set until the next
        successful scan, which then sends the recovery message.
        """
        if entry.get("outage_alerted_at") or int(entry.get("consecutive_failures", 0)) < 3:
            return None
        threshold = int(self.config.get("outage_alert_after_seconds", 3600))
        now = datetime.now(timezone.utc)
        last_success = entry.get("last_success_at")
        if last_success:
            since = datetime.fromisoformat(last_success.replace("Z", "+00:00"))
            if (now - since).total_seconds() < threshold:
                return None
        return now.isoformat().replace("+00:00", "Z")

    def _send_text(self, message: str, label: str) -> None:
        if not self.telegram:
            LOG.info("notification disabled: %s", message.replace("\n", " | "))
            return
        try:
            with self._telegram_lock:
                self.telegram.send(message)
        except TelegramError:
            LOG.exception("notification failed %s", label)
            return
        with self._lock:
            self.store.increment_notifications()
            self.store.save()

    @staticmethod
    def _fetch_products(provider: BaseProvider) -> List[Product]:
        if provider.config.get("isolate_process", False):
            return fetch_products_isolated(provider.config)
        return provider.fetch_products()

    def poll_commands(self) -> None:
        if not self.telegram:
            return
        with self._lock:
            offset = int(self.store.data.get("telegram_update_offset", 0))
        try:
            with self._telegram_lock:
                updates = self.telegram.commands(offset)
        except TelegramError as exc:
            LOG.warning("cannot poll Telegram commands: %s", exc)
            return
        for update in updates:
            update_id = int(update.get("update_id", 0))
            try:
                self.process_update(update)
            except TelegramError as exc:
                LOG.warning("cannot process Telegram update: %s", exc)
            finally:
                with self._lock:
                    self.store.data["telegram_update_offset"] = max(
                        int(self.store.data.get("telegram_update_offset", 0)),
                        update_id + 1,
                    )
                    self.store.save()

    def process_update(self, update: Dict[str, Any]) -> None:
        if not self.telegram:
            return
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            self._process_callback(callback)
            return

        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat_id = str((message.get("chat") or {}).get("id", ""))
        user_id = str((message.get("from") or {}).get("id", ""))
        text = str(message.get("text", "")).strip()
        command = text.split("@", 1)[0].strip().lower()
        if command.startswith("/"):
            self._pending_autobuy_interval = None
        elif self._authorized(chat_id, user_id) and self._pending_autobuy_interval:
            self._autobuy_interval_input(text)
            return
        if self._authorized(chat_id, user_id) and command == "/status":
            self._pending_interval_provider = None
            self.send_status_menu()
            LOG.info("answered Telegram /status")
            return
        if self._authorized(chat_id, user_id) and command == "/stock":
            self._pending_interval_provider = None
            self.send_stock_menu(refresh_disk=True)
            LOG.info("answered Telegram /stock from state")
            return
        if self._authorized(chat_id, user_id) and command == "/autobuy":
            self._pending_interval_provider = None
            self.send_autobuy_status()
            LOG.info("answered Telegram /autobuy")
            return
        if not self._authorized(chat_id, user_id) or not self._pending_interval_provider:
            return
        if text.casefold() == "取消".casefold():
            self._pending_interval_provider = None
            self._send_interval_menu()
            return
        seconds = parse_interval(text)
        if seconds is None or not MIN_SCAN_INTERVAL <= seconds <= MAX_SCAN_INTERVAL:
            self._send_telegram(format_interval_invalid(MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL))
            return
        name = self._pending_interval_provider
        old = self.provider_interval(name)
        self.set_provider_interval(name, seconds)
        self._pending_interval_provider = None
        LOG.info("provider interval updated provider=%s old=%d new=%d", name, old, seconds)
        self._send_telegram(format_interval_success(name, old, seconds))
        self._send_interval_menu()

    def _process_callback(self, callback: Dict[str, Any]) -> None:
        if not self.telegram:
            return
        callback_id = str(callback.get("id", ""))
        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        user_id = str((callback.get("from") or {}).get("id", ""))
        if not self._authorized(chat_id, user_id):
            with self._telegram_lock:
                self.telegram.answer_callback(callback_id, "无权限", show_alert=True)
            return
        with self._telegram_lock:
            self.telegram.answer_callback(callback_id)
        data = str(callback.get("data", ""))
        if not data.startswith(AUTOBUY_INTERVAL_PREFIX):
            self._pending_autobuy_interval = None
        if data.startswith("autobuy:") and data != AUTOBUY_CALLBACK:
            self._pending_interval_provider = None
            self._autobuy_callback(data)
        elif data == INTERVAL_MENU_CALLBACK:
            self._pending_interval_provider = None
            self._send_interval_menu()
        elif data == INTERVAL_BACK_CALLBACK:
            self._pending_interval_provider = None
            self.send_status_menu()
        elif data in (ROUTE_BACK_CALLBACK, STATUS_BACK_CALLBACK):
            self._pending_interval_provider = None
            self.send_status_menu()
        elif data == AUTOBUY_CALLBACK:
            self._pending_interval_provider = None
            self.send_autobuy_status()
            LOG.info("answered Telegram auto-buy status")
        elif data == ROUTE_STATUS_CALLBACK and self.route_store:
            self._pending_interval_provider = None
            self.send_route_status(refresh_disk=True)
            LOG.info("answered Telegram Misaka route status from state")
        elif data.startswith(INTERVAL_PROVIDER_PREFIX):
            name = data[len(INTERVAL_PROVIDER_PREFIX):]
            if name not in {provider.name for provider in self.providers}:
                return
            self._pending_interval_provider = name
            self._send_telegram(
                format_interval_prompt(
                    name,
                    self.provider_interval(name),
                    MIN_SCAN_INTERVAL,
                    MAX_SCAN_INTERVAL,
                )
            )
        elif data == STOCK_MENU_CALLBACK:
            self._pending_interval_provider = None
            self.send_stock_menu(refresh_disk=True)
            LOG.info("refreshed Telegram /stock menu from state")
        elif data.startswith(STOCK_PROVIDER_PREFIX):
            match = re.fullmatch(r"stock:provider:([a-z0-9_-]+):([0-9]+)", data)
            if not match:
                return
            name, page_text = match.groups()
            if name not in {provider.name for provider in self.providers}:
                return
            self._pending_interval_provider = None
            self.send_stock_provider(name, int(page_text), refresh_disk=True)
            LOG.info(
                "answered Telegram /stock provider=%s legacy_page=%s from state",
                name,
                page_text,
            )

    def _authorized(self, chat_id: str, user_id: str) -> bool:
        if not self.telegram:
            return False
        return bool(chat_id) and chat_id == self.telegram.chat_id and user_id == self.telegram.chat_id

    def send_status_menu(self) -> None:
        route_state = self._route_state(refresh_disk=True)
        with self._lock:
            state = self.store.snapshot()
            intervals = self.provider_intervals()
        self._send_telegram(
            format_status(
                state,
                intervals,
                route_state=route_state,
                route_interval=(
                    int(self.route_config.get("interval_seconds", 7200))
                    if self.route_config
                    else None
                ),
                enabled=[provider.name for provider in self.providers],
            ),
            status_menu_markup(route_enabled=bool(self.route_config)),
        )

    def _autobuy_dir(self) -> str:
        return str(self.config.get("autobuy_status_dir") or "data/autobuy")

    def send_autobuy_status(self) -> None:
        statuses = load_statuses(self._autobuy_dir())
        self._send_telegram(format_autobuy_status(statuses), autobuy_markup(statuses))

    def _live_buyer(self, name: str) -> Optional[Dict[str, Any]]:
        """The status of a running buyer, or None (unknown name or dead process)."""
        for status in load_statuses(self._autobuy_dir()):
            if status.get("name") == name and effective_state(status) in LIVE_STATES:
                return status
        return None

    def _autobuy_callback(self, data: str) -> None:
        match = re.fullmatch(r"autobuy:(start|start!|stop|interval):([a-z0-9_-]+)", data)
        if not match:
            return
        action, name = match.groups()
        status = self._live_buyer(name)
        if status is None:
            self._send_telegram("⚠️ 这个抢购程序的进程没有在运行，无法操作。")
            self.send_autobuy_status()
            return
        control = Control(self._autobuy_dir(), name)
        if action == "interval":
            self._pending_autobuy_interval = name
            self._send_telegram(
                format_autobuy_interval_prompt(
                    status, configured_interval(status), MIN_AUTOBUY_INTERVAL, MAX_AUTOBUY_INTERVAL
                )
            )
            return
        if action == "start" and status.get("result"):
            # Starting again after a purchase buys another one; ask first.
            self._send_telegram(format_autobuy_start_confirm(status), autobuy_confirm_markup(name))
            return
        if action == "stop":
            control.set(True, "在 Telegram 手动停止")
        else:
            control.set(False)
        LOG.info("auto-buyer %s: %s from Telegram", name, action)
        self.send_autobuy_status()

    def _autobuy_interval_input(self, text: str) -> None:
        name = self._pending_autobuy_interval or ""
        if text.casefold() == "取消".casefold():
            self._pending_autobuy_interval = None
            self.send_autobuy_status()
            return
        if not re.fullmatch(r"[0-9]+", text) or not (
            MIN_AUTOBUY_INTERVAL <= int(text) <= MAX_AUTOBUY_INTERVAL
        ):
            self._send_telegram(
                "请输入 %d–%d 的整数秒数，或发送“取消”。"
                % (MIN_AUTOBUY_INTERVAL, MAX_AUTOBUY_INTERVAL)
            )
            return
        Control(self._autobuy_dir(), name).set_interval(int(text))
        self._pending_autobuy_interval = None
        LOG.info("auto-buyer %s interval set to %ss from Telegram", name, text)
        self._send_telegram("✅ 已设置为每 %s 秒，下一轮生效。" % text)
        self.send_autobuy_status()

    def send_route_status(self, refresh_disk: bool = False) -> None:
        route_state = self._route_state(refresh_disk)
        if route_state is None:
            return
        messages = format_route_status(route_state)
        for index, text in enumerate(messages):
            markup = route_status_markup() if index == len(messages) - 1 else None
            self._send_telegram(text, markup)

    def _route_state(self, refresh_disk: bool) -> Optional[Dict[str, Any]]:
        if not self.route_store or not self.route_config:
            return None
        if refresh_disk:
            return RouteStateStore(str(self.route_config["state_path"])).snapshot()
        return self.route_store.snapshot()

    def send_stock_menu(self, refresh_disk: bool = False) -> None:
        state = self._stock_state(refresh_disk)
        names = [provider.name for provider in self.providers]
        self._send_telegram(
            format_stock_menu(state, names),
            stock_menu_markup(state, names),
        )

    def send_stock_provider(
        self, name: str, page: int = 0, refresh_disk: bool = False
    ) -> None:
        state = self._stock_state(refresh_disk)
        messages = format_stock_provider(
            state,
            name,
            self.provider_interval(name),
        )
        for index, text in enumerate(messages):
            markup = stock_provider_markup() if index == len(messages) - 1 else None
            self._send_telegram(text, markup)

    def _stock_state(self, refresh_disk: bool) -> Dict[str, Any]:
        if refresh_disk:
            return StateStore(str(self.store.path)).snapshot()
        with self._lock:
            return self.store.snapshot()

    def _send_interval_menu(self) -> None:
        names = [provider.name for provider in self.providers]
        self._send_telegram(
            format_interval_menu(self.provider_intervals(), names),
            interval_menu_markup(names),
        )

    def _send_telegram(
        self, text: str, reply_markup: Optional[Dict[str, Any]] = None
    ) -> None:
        if not self.telegram:
            return
        with self._telegram_lock:
            self.telegram.send(text, reply_markup=reply_markup)
        with self._lock:
            self.store.increment_notifications()
            self.store.save()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="VPS/IDC catalog and stock watcher")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--once", action="store_true", help="check each enabled provider once")
    parser.add_argument("--no-notify", action="store_true", help="do not call Telegram")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # urllib3's DEBUG request lines contain the Telegram token in the URL path.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        app = WatcherApp(load_config(args.config), notifications=not args.no_notify)
    except Exception as exc:
        LOG.error("startup failed: %s", exc)
        return 2

    def stop(_signum: int, _frame: Any) -> None:
        app.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if args.once:
        return 0 if app.run_once() else 1
    app.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
