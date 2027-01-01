"""Logged-out BOIL check of one exit of one account (user, 2027-01-01).

Was a one-off script per new exit (/root/boil-check-exits/b-<exit>-once.py).
Now tw_sub_refresh schedules it when an exit that follows its node
(``follow: node``) shows a new IP, and new exits are checked with it too:

- the IP BOIL sees through the exit (3 tries, 10 s apart) must be ``--ip``;
  otherwise it stops before any BOIL page;
- then the buyer's own ``check_exits`` with that exit's browser kind (B's
  backups: Camoufox with B's one identity): festive-offer page, Cloudflare's
  challenge in the browser, the cart page over HTTP.

No login, no account: own profile / port / clearance / cookie files under
``data/boil_exit_test``, so the running buyer is not touched. Skipped (and
set again 2 h later) while a BOIL alert window is open. The result goes to
Telegram either way and to data/boil_exit_test/results.jsonl.

``--schedule`` sets it up as a one-shot systemd timer instead (at ``--at``,
or at a random time 60-150 min from now, moved into the day 10:00-22:00).
"""
from __future__ import annotations

import argparse
import contextlib
import html
import io
import json
import logging
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

LOG = logging.getLogger("boil_exit_test")

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "data" / "boil_exit_test"
PYTHON = REPO / ".venv-fox" / "bin" / "python"  # Camoufox (B's backups, C/D/E) needs .venv-fox
DAY = (10, 22)  # tests only run between these hours (TW)


def pick_time(now: datetime, rng: random.Random = random) -> datetime:  # type: ignore[assignment]
    """60-150 min from now, inside DAY; else the next morning 10:00-12:00."""
    when = now + timedelta(minutes=rng.randint(60, 150), seconds=rng.randint(0, 59))
    if DAY[0] <= when.hour < DAY[1]:
        return when
    day = when.date() if when.hour < DAY[0] else when.date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, DAY[0]) + timedelta(minutes=rng.randint(0, 120),
                                                                      seconds=rng.randint(0, 59))


def schedule(account: str, exit_name: str, ip: str, when: Optional[datetime] = None) -> datetime:
    """One-shot systemd timer running this check at ``when`` (picked if None)."""
    when = when or pick_time(datetime.now())
    unit = "boil-exit-test-%s-%s-%s" % (account, exit_name, when.strftime("%m%d%H%M"))
    command = ["systemd-run", "--unit=%s" % unit, "--on-calendar=%s" % when.strftime("%Y-%m-%d %H:%M:%S"),
               "--timer-property=AccuracySec=1s", "--property=WorkingDirectory=%s" % REPO,
               "--property=EnvironmentFile=%s" % (REPO / ".env"),
               "--setenv=PLAYWRIGHT_BROWSERS_PATH=%s" % (REPO / ".playwright-browsers"),
               "--setenv=XDG_CACHE_HOME=/root/hen-stealth/home/.cache",
               "--property=RuntimeMaxSec=15min", "--property=MemoryMax=1500M",
               "/usr/bin/xvfb-run", "-a", "-s", "-screen 0 1920x1080x24",
               str(PYTHON), "-m", "watcher.boil_exit_test", "--account", account, "--exit", exit_name, "--ip", ip]
    subprocess.run(command, check=True, capture_output=True, text=True)
    LOG.info("scheduled %s at %s", unit, when)
    return when


def record(row: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "results.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def boil_ip(socks: str) -> str:
    """The IP BOIL's Cloudflare sees through ``socks`` (3 tries, "?" if none)."""
    for attempt in range(3):
        if attempt:
            time.sleep(10)
        out = subprocess.run(["curl", "-s", "-m", "20", "--socks5-hostname", socks,
                              "https://cloud.boil.network/cdn-cgi/trace"], capture_output=True, text=True).stdout
        ip = dict(line.split("=", 1) for line in out.splitlines() if "=" in line).get("ip")
        if ip:
            return ip
    return "?"


def run(account: str, exit_name: str, want_ip: str) -> int:
    os.chdir(REPO)
    from . import boil_autobuy as ba
    from .config import load_config, telegram_credentials
    from .fac_trigger import alert_every
    from .telegram import TelegramClient

    creds = telegram_credentials()
    tg = TelegramClient(creds["token"], creds["chat_id"])
    config = load_config("config.yaml")
    cfg = dict(config["boil_autobuy"])
    cfg.update((cfg.get("accounts") or {}).get(account) or {})
    label = str(cfg.get("label") or "%s号" % account.upper())
    exit_cfg = next((e for e in cfg.get("backup_exits") or [] if e.get("name") == exit_name), None)
    kind = "Camoufox" if (exit_cfg or {}).get("browser") == "camoufox" or cfg.get("order_mode") == "camoufox" \
        else "Chromium"
    head = "🔎 <b>[%s] 出口 %s 验证测试（%s，%s，不登录）</b>\n" % (label, exit_name, want_ip, kind)
    if alert_every(str(cfg.get("alert_file") or "data/autobuy/boil_alert.json")) is not None:
        when = schedule(account, exit_name, want_ip, datetime.now() + timedelta(hours=2))
        tg.send(head + "⏸ BOIL 提醒窗口开着（可能要开抢），这次没测，%s 再测。" % when.strftime("%m-%d %H:%M"))
        return 0
    tag = "%s-%s" % (account, exit_name)
    DATA.mkdir(parents=True, exist_ok=True)
    cfg.update(browser_profile=str(DATA / ("profile-%s" % tag)), browser_port=9294,
               clearance_file=str(DATA / ("clearance-%s.json" % tag)), debug_dir=str(DATA / "debug"),
               accounts={}, cookie_file=str(DATA / ("cookies-%s.json" % tag)),
               account_file=str(DATA / "no-account.env"),
               # the account's own Camoufox identity, not a new one for the test profile
               fox_identity_file=str(cfg.get("fox_identity_file") or "%s.fox.json" % cfg["browser_profile"]))
    config["boil_autobuy"] = cfg
    args = argparse.Namespace(no_notify=True, dry_run_url=None, check_login=False, tos_probe_url=None,
                              check_exits=True, account=None)
    out = io.StringIO()
    ip = "?"
    try:
        buyer = ba.BoilAutoBuyer(config, args)
        buyer.exits = [e for e in buyer.exits if e.name == exit_name]
        if len(buyer.exits) != 1:
            raise RuntimeError("%s has no exit %s in config.yaml" % (label, exit_name))
        if buyer.email:
            raise RuntimeError("must run logged out")
        ip = boil_ip(buyer.exits[0].proxy.split("://", 1)[-1])
        out.write("%s: BOIL 看到的 IP %s\n" % (exit_name, ip))
        if ip != want_ip:
            raise RuntimeError("出口 IP 是 %s，不是 %s：没打开 BOIL 页面就停了" % (ip, want_ip))
        with contextlib.redirect_stdout(out):
            rc = buyer.check_exits()
    except Exception as exc:  # reported anyway
        LOG.exception("check failed")
        rc = 1
        out.write("出错：%s\n" % exc)
    text = out.getvalue().strip()
    print(text)
    record({"t": datetime.now().isoformat(timespec="seconds"), "account": account, "exit": exit_name,
            "want_ip": want_ip, "ip": ip, "ok": rc == 0})
    tg.send(head + "%s\n%s" % (html.escape(text), "✅ 能打开活动页、过 Cloudflare 验证、进购物车页" if rc == 0
                               else "⚠️ 没通过，见上面；%s其他出口不受影响" % label))
    return rc


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--account", required=True, help="a key of boil_autobuy.accounts, e.g. b")
    parser.add_argument("--exit", required=True, dest="exit_name", help="one of that account's backup_exits")
    parser.add_argument("--ip", required=True, help="the IP the exit must leave through")
    parser.add_argument("--schedule", action="store_true", help="set up a one-shot timer instead of running")
    parser.add_argument("--at", help="with --schedule: 'YYYY-MM-DD HH:MM' (default: a random time)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.schedule:
        when = datetime.strptime(args.at, "%Y-%m-%d %H:%M") if args.at else None
        print(schedule(args.account, args.exit_name, args.ip, when))
        return 0
    return run(args.account, args.exit_name, args.ip)


if __name__ == "__main__":
    sys.exit(main())
