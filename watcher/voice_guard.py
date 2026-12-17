"""Voice service off while a BOIL sale runs (user, 2026-12-17).

newbox104 also runs a speech-to-text service (``stt-gw``, about 2 GB). The
BOIL buyers' browsers need that memory during a sale, so it is stopped when
a sale may start and started again once the sale is over. Telegram is told
both times. Nothing here touches BOIL or the buyers; it only reads the
shared alert windows (fac_trigger) and the buyers' status files.

When the voice goes off: a new sale signal, i.e. an alert window starts
(announcement, target card without stock ...) or a buyer arms a link.

When the sale is over (whether we got anything or not):
- no buyer is placing an order, and
- if a link was armed in this sale: no buyer holds one any more (each was
  bought, or dropped after the 60 s sold-out rush, or the buyer is done);
  if none ever was (an announcement only): every alert window has ended;
- or at the latest ``max_minutes`` after the voice went off (an order in
  progress gets ``order_grace_minutes`` more).

A signal already seen in this sale does not stop the voice again; a new one
after the sale (the next hourly release, a link posted again) does.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .config import load_config, telegram_credentials
from .telegram import TelegramClient, TelegramError

LOG = logging.getLogger("voice_guard")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "unit": "stt-gw.service",
    "label": "语音服务",
    # At most this long off; an order in progress gets the grace on top.
    "max_minutes": 15,
    "order_grace_minutes": 3,
    "alert_file": "data/autobuy/boil_alert.json",
    "status_dir": "data/autobuy",
    # Status files of the BOIL buyers: <status_dir>/<prefix>*.json.
    "status_prefix": "boil",
    # A status file older than this belongs to a buyer that is not running.
    "stale_seconds": 120,
    "state_file": "data/autobuy/voice_guard.json",
    "poll_seconds": 1.0,
}


def read_signals(cfg: Dict[str, Any], now: float) -> Tuple[Set[str], Set[str], bool]:
    """(alert windows running now, links armed by running buyers, any buyer
    placing an order). Windows are ``window:<reason>@<start>``, links
    ``link:<buyer>:<url>``."""
    windows: Set[str] = set()
    try:
        data = json.loads(Path(cfg["alert_file"]).read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    for item in data.get("windows") or []:
        try:
            if float(item["start"]) <= now < float(item["end"]):
                windows.add("window:%s@%d" % (item.get("reason"), int(float(item["start"]))))
        except (KeyError, TypeError, ValueError):
            continue
    links: Set[str] = set()
    ordering = False
    for path in sorted(Path(cfg["status_dir"]).glob("%s*.json" % cfg["status_prefix"])):
        try:
            status = json.loads(path.read_text("utf-8"))
            updated = datetime.fromisoformat(str(status["updated_at"])).timestamp()
        except (OSError, ValueError, KeyError, TypeError):
            continue  # not a buyer's status file (the alert file) or unreadable
        if now - updated > float(cfg["stale_seconds"]) or status.get("state") not in ("watching", "ordering"):
            continue  # not running, or paused (done or stopped from Telegram)
        name = str(status.get("name") or path.stem)
        links.update("link:%s:%s" % (name, url) for url in status.get("armed") or [])
        ordering = ordering or status.get("state") == "ordering"
    return windows, links, ordering


def signal_text(keys: Set[str]) -> str:
    links = sorted(key.split(":", 2)[2] for key in keys if key.startswith("link:"))
    if links:
        return "收到抢购链接 %s" % links[0]
    reasons = sorted(key[len("window:"):].rsplit("@", 1)[0] for key in keys if key.startswith("window:"))
    return "警戒窗口 %s" % "、".join(reasons)


class VoiceGuard:
    def __init__(self, cfg: Dict[str, Any], telegram: Optional[TelegramClient] = None,
                 run: Callable[..., Any] = subprocess.run):
        self.cfg = cfg
        self.telegram = telegram
        self.run_cmd = run
        self.state_path = Path(cfg["state_file"])
        self.state = self.load()
        self.stopping = False

    # -- persisted state -----------------------------------------------------
    def load(self) -> Dict[str, Any]:
        """``off``: we turned the voice off at ``since`` (``ours``: it was
        running then, so it is ours to start again); ``seen``: the signals of
        this sale; ``linked``: a link was armed in it."""
        try:
            data = json.loads(self.state_path.read_text("utf-8"))
        except (OSError, ValueError):
            data = {}
        return {"off": bool(data.get("off")), "ours": bool(data.get("ours")),
                "since": float(data.get("since") or 0), "seen": list(data.get("seen") or []),
                "linked": bool(data.get("linked"))}

    def save(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False), "utf-8")
            os.replace(str(tmp), str(self.state_path))
        except OSError:
            LOG.exception("cannot save %s", self.state_path)

    # -- the unit --------------------------------------------------------------
    def systemctl(self, *args: str) -> Tuple[int, str]:
        try:
            done = self.run_cmd(["systemctl", *args, str(self.cfg["unit"])],
                                capture_output=True, text=True, timeout=60)
            return done.returncode, (done.stdout or "").strip() or (done.stderr or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            return -1, str(exc)

    def running(self) -> bool:
        return self.systemctl("is-active")[1] == "active"

    def notify(self, text: str) -> None:
        LOG.info("notify: %s", text.replace("\n", " | "))
        if self.telegram is None:
            return
        try:
            self.telegram.send(text)
        except TelegramError:
            LOG.exception("Telegram notification failed")

    def voice_off(self, why: str, now: float) -> None:
        ours = self.running()
        if ours:
            code, out = self.systemctl("stop")
            if code != 0:
                self.notify("⚠️ <b>%s停不下来</b>（BOIL 可能要开抢：%s）\n%s" % (
                    html.escape(self.cfg["label"]), html.escape(why), html.escape(out[:300])))
                ours = False
            else:
                self.notify("🔇 <b>%s先停了</b>（BOIL 可能要开抢：%s）\n给抢购的浏览器腾内存；抢购结束（没货后再盯 1 分钟）"
                            "就开回来，最多停 %g 分钟。" % (html.escape(self.cfg["label"]), html.escape(why),
                                                   float(self.cfg["max_minutes"])))
        else:
            LOG.info("%s is not running; a sale started (%s), nothing to stop", self.cfg["unit"], why)
        self.state.update(off=True, ours=ours, since=now)

    def voice_on(self, why: str, now: float) -> None:
        if self.state["ours"]:
            code, out = self.systemctl("start")
            minutes = (now - self.state["since"]) / 60
            if code != 0:
                self.notify("⚠️ <b>%s开不回来</b>（%s）\n%s\n请手动 <code>systemctl start %s</code>" % (
                    html.escape(self.cfg["label"]), html.escape(why), html.escape(out[:300]),
                    html.escape(self.cfg["unit"])))
            else:
                self.notify("🔊 <b>%s开回来了</b>（%s，停了 %.1f 分钟）" % (
                    html.escape(self.cfg["label"]), html.escape(why), minutes))
        self.state.update(off=False, ours=False)

    # -- one step --------------------------------------------------------------
    def step(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        windows, links, ordering = read_signals(self.cfg, now)
        keys = windows | links
        state = self.state
        if not state["off"]:
            new = keys - set(state["seen"])
            state["seen"] = sorted(keys)  # a signal gone and back later is new again
            if new:
                state["linked"] = bool(links)
                self.voice_off(signal_text(new), now)
                self.save()
            return
        state["seen"] = sorted(set(state["seen"]) | keys)
        state["linked"] = state["linked"] or bool(links)
        over = not ordering and not (links if state["linked"] else windows)
        why = "抢购结束"
        if not over:
            age = now - state["since"]
            limit = float(self.cfg["max_minutes"]) * 60
            grace = float(self.cfg["order_grace_minutes"]) * 60
            if age >= limit and (not ordering or age >= limit + grace):
                over, why = True, "到了 %g 分钟上限" % float(self.cfg["max_minutes"])
        if over:
            self.voice_on(why, now)
            state["seen"] = sorted(keys)
            self.save()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        if self.state["off"]:
            LOG.info("restarted during a sale (voice off since %s): carrying on",
                     time.strftime("%H:%M:%S", time.localtime(self.state["since"])))
        else:
            # Signals already running at start (a restart mid-window) do not stop the voice.
            windows, links, _ = read_signals(self.cfg, time.time())
            self.state["seen"] = sorted(windows | links)
            self.save()
        LOG.info("watching BOIL sale signals for %s (at most %g min off)", self.cfg["unit"],
                 float(self.cfg["max_minutes"]))
        try:
            while not self.stopping:
                try:
                    self.step()
                except Exception:
                    LOG.exception("voice guard step failed")
                time.sleep(float(self.cfg["poll_seconds"]))
        finally:
            # Nobody starts the voice again once this process is gone.
            if self.state["off"]:
                self.voice_on("守护进程退出", time.time())
                self.save()
        return 0

    def _on_signal(self, signum, frame) -> None:  # noqa: ANN001
        self.stopping = True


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
    cfg = dict(DEFAULTS)
    cfg.update(load_config(args.config).get("voice_guard") or {})
    if not cfg["enabled"]:
        LOG.info("voice_guard is disabled in the config")
        return 0
    telegram = None
    credentials = telegram_credentials()
    if credentials["token"] and credentials["chat_id"] and not args.no_notify:
        telegram = TelegramClient(credentials["token"], credentials["chat_id"])
    return VoiceGuard(cfg, telegram).run()


if __name__ == "__main__":
    raise SystemExit(main())
