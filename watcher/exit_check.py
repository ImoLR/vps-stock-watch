"""Daily check of every SOCKS exit (user, 2026-12-26).

Most exits change their IP at 04:00 (TW); this runs after that (a systemd
timer, 06:10). On 2026-12-26 a BOIL sale signal found account B's exit tw61
dead for days: its xray port still answered, so the buyer's port check saw
nothing. Here each exit gets one real HTTPS request through the tunnel, to
Cloudflare's trace page (never a BOIL page: the accounts are dormant):

- BOIL buy exits (accounts A-E, from ``boil_autobuy``) and the DMIT exits:
  https://challenges.cloudflare.com/cdn-cgi/trace (their keys allow it);
  the buy lines must leave over IPv4 (an IPv6 relay over IPv6), fixed-IP
  exits on their IP, and no two BOIL accounts on one IP.
- BOIL probe exits (``boilcloud_sale``): their keys allow only
  cloud.boil.network, so its trace page (logged out, as the probes are).

One request per exit, one at a time, a second apart (~30 requests a day).
A failure is checked again after ``recheck_minutes``; still failing ->
Telegram (at once, even early in the morning). All good: only logged. The
results go to ``state_file``; a crash of the check itself is sent too.
"""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import logging
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import load_config, telegram_credentials
from .telegram import TelegramClient, TelegramError

LOG = logging.getLogger("exit_check")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "state_file": "data/exit_check.json",
    "recheck_minutes": 5,
    "gap_seconds": 1.0,
    "timeout_seconds": 15,
    "trace_url": "https://challenges.cloudflare.com/cdn-cgi/trace",
    "boil_trace_url": "https://cloud.boil.network/cdn-cgi/trace",
    "expect_ip": {},                   # exit name -> its fixed IP
}


def port_of(proxy: str) -> str:
    return proxy.rsplit(":", 1)[-1]


def collect(config: Dict[str, Any], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every exit once (by local port): name, proxy, group, url, owner (the
    BOIL account it belongs to, for the shared-IP check), family wanted."""
    exits: List[Dict[str, Any]] = []
    seen: set = set()

    def add(name: str, proxy: str, group: str, url: str, owner: str = "", family: str = "") -> None:
        if not proxy or port_of(proxy) in seen:
            return
        seen.add(port_of(proxy))
        exits.append({"name": str(name), "proxy": proxy, "group": group, "url": url,
                      "owner": owner, "family": family})

    boil = config.get("boil_autobuy") or {}
    if boil.get("enabled", True) and boil.get("proxy"):
        accounts = [("a", boil)] + [(key, dict(boil, **(acct or {})))
                                    for key, acct in (boil.get("accounts") or {}).items()]
        for key, acct in accounts:
            label = str(acct.get("label") or ("A号" if key == "a" else key.upper() + "号"))
            add(acct.get("exit_name") or "main", str(acct.get("proxy") or ""), "BOIL %s" % label,
                cfg["trace_url"], key, "ipv4")
            for item in acct.get("backup_exits") or []:
                add(item["name"], str(item.get("proxy") or ""), "BOIL %s" % label, cfg["trace_url"], key,
                    str(item.get("family") or "ipv4"))
    dmit = config.get("dmit_autobuy") or {}
    if dmit.get("enabled"):
        add("dmit-egress", str(dmit.get("proxy") or ""), "DMIT", cfg["trace_url"])
        for item in list(dmit.get("probe_exits") or []) + list(dmit.get("probe_standby") or []):
            add(item["name"], str(item.get("proxy") or ""), "DMIT 探测", cfg["trace_url"])
    for provider in config.get("providers") or []:
        if not provider.get("enabled"):
            continue
        if provider.get("type") == "boilcloud_sale":
            for item in list(provider.get("probe_exits") or []) + list(provider.get("probe_standby") or []):
                add(item["name"], str(item.get("proxy") or ""), "BOIL 探测", cfg["boil_trace_url"])
        elif provider.get("proxy"):
            add(provider["name"], str(provider["proxy"]), "监控 %s" % provider["name"], cfg["trace_url"])
    return exits


def trace(proxy: str, url: str, timeout: float) -> Dict[str, str]:
    """ip / loc as Cloudflare sees them through ``proxy`` ({} when it fails,
    with "error" set)."""
    socks = proxy.split("://", 1)[-1]
    done = subprocess.run(["curl", "-sS", "-m", str(int(timeout)), "--socks5-hostname", socks, url],
                          capture_output=True, text=True)
    fields = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    if not fields.get("ip"):
        return {"error": (done.stderr.strip() or "curl exit %d" % done.returncode)[-160:]}
    return {"ip": fields["ip"], "loc": fields.get("loc", "")}


def problems_of(exit_: Dict[str, Any], seen: Dict[str, str], cfg: Dict[str, Any]) -> List[str]:
    """What is wrong with one exit's result (empty: fine)."""
    if not seen.get("ip"):
        return ["不通（%s）" % seen.get("error", "?")]
    out = []
    ip = ipaddress.ip_address(seen["ip"])
    family = exit_.get("family")
    if family == "ipv4" and ip.version != 4:
        out.append("走了 IPv6（%s），抢购线只能走 IPv4" % seen["ip"])
    if family == "ipv6" and ip.version != 6:
        out.append("IPv6 出口却走了 IPv4（%s）" % seen["ip"])
    want = (cfg.get("expect_ip") or {}).get(exit_["name"])
    if want and seen["ip"] != str(want):
        out.append("IP 是 %s，应该是 %s" % (seen["ip"], want))
    return out


def followed_ips(config: Dict[str, Any]) -> Dict[str, str]:
    """IPs of the TW sub exits that follow their node (``follow: node`` in
    tw_sub_refresh, user 2027-01-01): the IP that refresh last saw, not a
    fixed one (it may change; the refresh tells that and has it tested)."""
    sub = config.get("tw_sub_refresh") or {}
    lines = [item for item in sub.get("backups") or [] if item.get("follow") == "node"]
    try:
        state = json.loads((Path(str(sub.get("data_dir") or "data/tw_sub")) / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        state = {}
    return {str(item["name"]): str(((state.get("backups") or {}).get(item["name"]) or {}).get("ip")
                                   or item["want_ip"]) for item in lines}


class ExitCheck:
    def __init__(self, config: Dict[str, Any], cfg: Dict[str, Any], telegram: Optional[TelegramClient]):
        self.cfg = cfg
        self.telegram = telegram
        self.exits = collect(config, cfg)

    def notify(self, text: str) -> None:
        LOG.info("notify: %s", text.replace("\n", " | "))
        if self.telegram is None:
            return
        try:
            self.telegram.send(text)
        except TelegramError:
            LOG.exception("Telegram notification failed")

    def look(self, exits: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
        results = {}
        for i, exit_ in enumerate(exits):
            if i:
                time.sleep(float(self.cfg["gap_seconds"]))
            results[exit_["proxy"]] = seen = trace(exit_["proxy"], exit_["url"], float(self.cfg["timeout_seconds"]))
            LOG.info("%s %s (%s): %s", exit_["group"], exit_["name"], port_of(exit_["proxy"]),
                     seen.get("ip") and "%s %s" % (seen["ip"], seen.get("loc", "")) or seen.get("error"))
        return results

    def shared(self, results: Dict[str, Dict[str, str]]) -> List[str]:
        """BOIL accounts that leave through the same IP (never allowed)."""
        owners: Dict[str, Dict[str, List[str]]] = {}
        for exit_ in self.exits:
            ip = results.get(exit_["proxy"], {}).get("ip")
            if exit_["owner"] and ip:
                owners.setdefault(ip, {}).setdefault(exit_["owner"], []).append(exit_["name"])
        return ["%s 被几个号同时用：%s" % (ip, "；".join("%s号 %s" % (o.upper(), "、".join(n)) for o, n in by.items()))
                for ip, by in owners.items() if len(by) > 1]

    def run(self) -> int:
        LOG.info("checking %d exits", len(self.exits))
        results = self.look(self.exits)
        bad = [e for e in self.exits if problems_of(e, results[e["proxy"]], self.cfg)]
        if bad:
            # Right after 04:00 a tunnel may still be reconnecting: look again once.
            LOG.warning("%d exits failed, again in %g min: %s", len(bad), float(self.cfg["recheck_minutes"]),
                        ", ".join(e["name"] for e in bad))
            time.sleep(float(self.cfg["recheck_minutes"]) * 60)
            results.update(self.look(bad))
        lines = []
        for exit_ in self.exits:
            for problem in problems_of(exit_, results[exit_["proxy"]], self.cfg):
                lines.append("• %s %s（%s）：%s" % (exit_["group"], exit_["name"], port_of(exit_["proxy"]), problem))
        lines += ["• %s" % text for text in self.shared(results)]
        state = {"t": datetime.now().isoformat(timespec="seconds"), "problems": lines,
                 "exits": [dict(e, **results[e["proxy"]]) for e in self.exits]}
        path = Path(self.cfg["state_file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
        if not lines:
            LOG.info("all %d exits fine", len(self.exits))
            return 0
        self.notify("⚠️ <b>每日出口检查：%d 个问题</b>（共查 %d 个出口，%g 分钟后又查了一次）\n%s"
                    % (len(lines), len(self.exits), float(self.cfg["recheck_minutes"]),
                       html.escape("\n".join(lines))))
        return 2


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--list", action="store_true", help="print the exits it would check and stop")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config(args.config)
    cfg = dict(DEFAULTS)
    cfg.update(config.get("exit_check") or {})
    cfg["expect_ip"] = dict(cfg.get("expect_ip") or {}, **followed_ips(config))
    if not cfg["enabled"]:
        LOG.info("exit_check is disabled in the config")
        return 0
    telegram = None
    credentials = telegram_credentials()
    if credentials["token"] and credentials["chat_id"] and not args.no_notify:
        telegram = TelegramClient(credentials["token"], credentials["chat_id"])
    check = ExitCheck(config, cfg, telegram)
    if args.list:
        for exit_ in check.exits:
            print("%-14s %-16s %-6s %-5s %s" % (exit_["group"], exit_["name"], port_of(exit_["proxy"]),
                                                exit_["family"] or "-", exit_["url"]))
        return 0
    try:
        return check.run()
    except Exception as exc:
        LOG.exception("the exit check failed")
        check.notify("⚠️ <b>每日出口检查程序出错</b>\n%s: %s"
                     % (html.escape(type(exc).__name__), html.escape(str(exc)[:300])))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
