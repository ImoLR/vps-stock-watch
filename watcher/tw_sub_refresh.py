"""Keep BOIL account B's exit (the "61 IP" node of the TW campus VLESS
subscription) working (user, 2026-12-17).

The subscription changes under us: on 2026-12-17 the entry server's address
changed (45.78.30.28 -> 156.224.29.157) while the node (same UUID and path)
stayed, so the tunnel reset every connection until the config was updated.
Every run (a systemd timer) fetches the subscription, finds the node, and
puts any changed entry address / UUID / path / SNI into the xray config of
``boil-exit-tw61`` (backup first, restarted, tested). The exit is tested via
1.1.1.1, never BOIL (account B is dormant: no BOIL requests). If the node is
gone or no longer leaves via the wanted IP, the other nodes are tried one at
a time (a few seconds apart) for one that does, and the tunnel moves to it.
Telegram: a summary in the morning run, a message when something was
changed. A failed run (the subscription can't be fetched or is empty, the
new config is refused, the exit doesn't work, a crash) is sent at once, even
at night, again every ``problem_repeat_hours`` while it lasts, and once more
when it works again (2026-12-21..26 it crashed every run for five days and
nobody heard: the user wants every failure told). Each fetch is logged to
history.jsonl so we learn when the subscription changes.

``backups`` (user, 2026-12-31): B's backup exit, another node of the same
subscription on its own IP (TANet nodes until 2027-01-01), is kept the
same way from the same fetch: changed fields applied, a node gone or off
its IP replaced by another node on that IP, failures told (B can still buy
through the main exit then).

``follow: node`` on a backup (user, 2027-01-01): that exit stays on its node
whatever IP it gets. Since 2027-01-01 B has two such backups, TW-26021
(60.249.1.53 HiNet, :1093) and TW-22524 (124.218.128.141 AS9922, :1103),
picked from a full scan after three TANet nodes failed. An IP that was
tested fine is left alone while it holds (only the usual 1.1.1.1 trace each
run); a new IP is told on Telegram and a logged-out BOIL check of it is
scheduled (watcher.boil_exit_test); the node is kept either way. A node
gone from the subscription is told, never swapped for another by itself.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import logging
import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import load_config, telegram_credentials
from .telegram import TelegramClient, TelegramError

LOG = logging.getLogger("tw_sub_refresh")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "data_dir": "data/tw_sub",          # sub.url (0600), copies, history, state
    "node": "TW-4789",                  # the node in use at first
    "want_ip": "61.61.100.10",
    "xray": "/usr/local/bin/xray",
    "xray_config": "/etc/boil-exit-tw61/config.json",
    "outbound_tag": "tw4789",
    "socks": "127.0.0.1:1092",
    "unit": "boil-exit-tw61.service",
    "scan_gap_seconds": 3,
    "scan_port": 23000,
    "summary_hours": [9],               # the run in this hour (TW) sends the daily summary
    "quiet_hours": [0, 1, 2, 3, 4, 5, 6, 7, 8],  # no Telegram, log only
    "keep_copies": 30,
    "problem_repeat_hours": 12,         # a lasting failure is told again this often
    "expire_warn_days": 3,              # the subscription ends within this: say so
    # More exits kept from the same subscription, each its own outbound in the
    # same xray config: [{name, label, node, want_ip, outbound_tag, socks,
    # follow}]; ``name`` is the exit's name in boil_autobuy's backup_exits.
    "backups": [],
    "test_account": "b",                # whose exits these are (boil_autobuy.accounts), for the BOIL check
}

MAIN_TAIL = "修好之前 B 号抢不了。"


def parse_sub(raw: str) -> List[Dict[str, str]]:
    """Direct VLESS nodes of the subscription (the ·CDN copies share the UUID)."""
    nodes = []
    for line in raw.split():
        url = urllib.parse.urlsplit(line)
        name = urllib.parse.unquote(url.fragment)
        if url.scheme != "vless" or url.port != 443 or name.endswith("·CDN"):
            continue
        query = {key: values[0] for key, values in urllib.parse.parse_qs(url.query).items()}
        nodes.append({"name": name, "address": url.hostname or "", "uuid": url.username or "",
                      "sni": query.get("sni", ""), "fp": query.get("fp", "chrome"),
                      "path": query.get("path", ""), "host": query.get("host", "")})
    return nodes


def find_node(nodes: List[Dict[str, str]], name: str) -> Optional[Dict[str, str]]:
    """The node whose name carries ``name`` as a whole tag (TW-4789, not TW-47890)."""
    for node in nodes:
        rest = node["name"].split(name, 1)
        if len(rest) == 2 and not rest[1][:1].isdigit():
            return node
    return None


def outbound_of(node: Dict[str, str], tag: str) -> Dict[str, Any]:
    return {"tag": tag, "protocol": "vless",
            "settings": {"vnext": [{"address": node["address"], "port": 443,
                                    "users": [{"id": node["uuid"], "encryption": "none"}]}]},
            "streamSettings": {"network": "ws", "security": "tls",
                               "tlsSettings": {"serverName": node["sni"], "fingerprint": node["fp"]},
                               "wsSettings": {"path": node["path"], "headers": {"Host": node["host"]}}}}


def node_in_config(config: Dict[str, Any], tag: str) -> Dict[str, str]:
    """The fields of outbound ``tag`` in the xray config, as parse_sub gives them."""
    out = next(item for item in config["outbounds"] if item.get("tag") == tag)
    server = out["settings"]["vnext"][0]
    stream = out["streamSettings"]
    return {"address": server["address"], "uuid": server["users"][0]["id"],
            "sni": stream["tlsSettings"].get("serverName", ""), "fp": stream["tlsSettings"].get("fingerprint", "chrome"),
            "path": stream["wsSettings"].get("path", ""), "host": (stream["wsSettings"].get("headers") or {}).get("Host", "")}


def differences(old: Dict[str, str], new: Dict[str, str]) -> List[str]:
    """Changed fields, the UUID never shown in full."""
    changed = []
    for key in ("address", "uuid", "path", "sni", "host", "fp"):
        if old.get(key) != new.get(key):
            if key == "uuid":
                changed.append("UUID")
            else:
                changed.append("%s %s → %s" % (key, old.get(key), new.get(key)))
    return changed


def trace(socks: str, timeout: int = 20) -> str:
    """The IP 1.1.1.1 sees through the SOCKS port ("" when it fails)."""
    done = subprocess.run(["curl", "-s", "-m", str(timeout), "--socks5-hostname", socks,
                           "https://1.1.1.1/cdn-cgi/trace"], capture_output=True, text=True)
    for line in done.stdout.splitlines():
        if line.startswith("ip="):
            return line[3:].strip()
    return ""


class Refresher:
    def __init__(self, cfg: Dict[str, Any], telegram: Optional[TelegramClient]):
        self.cfg = cfg
        self.telegram = telegram
        self.dir = Path(cfg["data_dir"])
        self.state_path = self.dir / "state.json"
        try:
            self.state = json.loads(self.state_path.read_text("utf-8"))
        except (OSError, ValueError):
            self.state = {}
        self.hour = datetime.now().hour
        self.quiet = self.hour in [int(h) for h in cfg["quiet_hours"]]

    def notify(self, text: str, urgent: bool = False) -> None:
        LOG.info("notify: %s", text.replace("\n", " | "))
        if self.telegram is None or (self.quiet and not urgent):
            return
        try:
            self.telegram.send(text)
        except TelegramError:
            LOG.exception("Telegram notification failed")

    def fetch(self) -> tuple:
        url = (self.dir / "sub.url").read_text("utf-8").strip()
        request = urllib.request.Request(url, headers={"User-Agent": "v2rayN/7.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            info = response.headers.get("subscription-userinfo") or ""
            raw = base64.b64decode(response.read()).decode()
        copy = self.dir / ("sub-%s.txt" % datetime.now().strftime("%Y%m%d-%H%M"))
        copy.write_text(raw, "utf-8")
        os.chmod(copy, 0o600)
        for old in sorted(self.dir.glob("sub-*.txt"))[:-int(self.cfg["keep_copies"])]:
            old.unlink()
        return raw, info

    def apply(self, node: Dict[str, str], tag: Optional[str] = None) -> None:
        """Put ``node`` into the tunnel's outbound ``tag`` (backup, test, restart)."""
        tag = tag or str(self.cfg["outbound_tag"])
        path = Path(self.cfg["xray_config"])
        config = json.loads(path.read_text("utf-8"))
        config["outbounds"] = [outbound_of(node, tag) if item.get("tag") == tag
                               else item for item in config["outbounds"]]
        shutil.copy2(path, path.with_name("%s.bak-%s" % (path.name, datetime.now().strftime("%Y%m%d-%H%M%S"))))
        # xray picks the format by the extension: "config.new" was refused
        # ("Failed to get format") on every change 2026-12-21..26.
        tmp = path.with_name("%s.new.json" % path.stem)
        tmp.write_text(json.dumps(config, indent=2), "utf-8")
        os.chmod(tmp, 0o600)
        check = subprocess.run([self.cfg["xray"], "run", "-test", "-c", str(tmp)], capture_output=True, text=True)
        if check.returncode != 0:
            tmp.unlink()
            raise RuntimeError("xray rejects the new config: %s" % (check.stdout + check.stderr)[-300:])
        os.replace(str(tmp), str(path))
        subprocess.run(["systemctl", "restart", self.cfg["unit"]], check=True)
        time.sleep(2)

    def scan_for(self, nodes: List[Dict[str, str]], want: str, known_names: Optional[List[str]] = None) -> tuple:
        """Each node, one at a time, through a temporary xray: the first that
        leaves via ``want``, and every IP seen (for the message)."""
        port = int(self.cfg["scan_port"])
        config_path = self.dir / "scan.json"
        seen: Dict[str, List[str]] = {}
        # Nodes seen on that IP before go first.
        known = set(self.state.get("known_names") if known_names is None else known_names)
        order = sorted(nodes, key=lambda node: node["name"] not in known)
        for node in order:
            config = {"log": {"loglevel": "error"},
                      "inbounds": [{"tag": "in", "listen": "127.0.0.1", "port": port, "protocol": "socks"}],
                      "outbounds": [outbound_of(node, "out")]}
            config_path.write_text(json.dumps(config), "utf-8")
            os.chmod(config_path, 0o600)
            xray = subprocess.Popen([self.cfg["xray"], "run", "-c", str(config_path)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                time.sleep(1.5)
                ip = trace("127.0.0.1:%d" % port)
            finally:
                xray.terminate()
                xray.wait(10)
            seen.setdefault(ip or "无响应", []).append(node["name"])
            LOG.info("scan: %s -> %s", node["name"], ip or "-")
            if ip == want:
                config_path.unlink()
                return node, seen
            time.sleep(float(self.cfg["scan_gap_seconds"]))
        config_path.unlink()
        return None, seen

    def run(self) -> int:
        """One check; any failure is told (see problem)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            code, problem = self.check()
        except Exception as exc:
            LOG.exception("the check failed")
            code, problem = 1, "检查程序出错：%s: %s\n%s" % (type(exc).__name__, str(exc)[:300], MAIN_TAIL)
        self.problem(problem)
        return code

    def problem(self, text: str) -> None:
        """Tell a failure at once (night too), the same one again only every
        problem_repeat_hours, and when it is over."""
        old, told = str(self.state.get("problem") or ""), float(self.state.get("problem_told") or 0)
        now = time.time()
        if text:
            if text != old or now - told >= float(self.cfg["problem_repeat_hours"]) * 3600:
                since = self.state.get("problem_since") if text == old else None
                self.notify("⚠️ <b>B号出口（台湾校园订阅）有问题</b>\n%s%s"
                            % (html.escape(text), "\n（从 %s 起一直这样）" % since if since else ""), urgent=True)
                self.state["problem_told"] = now
            if text != old:
                self.state["problem_since"] = datetime.now().strftime("%m-%d %H:%M")
            self.state["problem"] = text
        elif old:
            self.notify("✅ <b>B号出口恢复正常</b>（%s 起的问题：%s）"
                        % (html.escape(str(self.state.get("problem_since") or "?")), html.escape(old[:200])),
                        urgent=True)
            for key in ("problem", "problem_told", "problem_since"):
                self.state.pop(key, None)
        else:
            return
        self.save()

    def lines(self) -> List[Dict[str, Any]]:
        """The exits kept from the subscription: the main one, then the backups."""
        main = {"key": "", "label": "", "node": self.cfg["node"], "want_ip": self.cfg["want_ip"],
                "outbound_tag": self.cfg["outbound_tag"], "socks": self.cfg["socks"]}
        backups = [dict(item, key=str(item["name"]), label=str(item.get("label") or "备用"))
                   for item in self.cfg.get("backups") or []]
        return [main] + backups

    def line_state(self, line: Dict[str, Any]) -> Dict[str, Any]:
        """Where a line keeps node / known_names / last_ok (the main one at the top, as before)."""
        if not line["key"]:
            return self.state
        return self.state.setdefault("backups", {}).setdefault(line["key"], {})

    def check(self) -> tuple:
        """(exit code, problem text or "")."""
        name = str(self.state.get("node") or self.cfg["node"])
        entry: Dict[str, Any] = {"t": datetime.now().isoformat(timespec="seconds"), "node": name}
        try:
            raw, info = self.fetch()
        except Exception as exc:
            LOG.exception("cannot fetch the subscription")
            entry["error"] = str(exc)[:200]
            self.log(entry)
            return 1, ("订阅拉不下来：%s\n多次都这样的话，订阅地址可能失效了，要找朋友要新的订阅地址"
                       "（放进 %s/sub.url）。\n%s" % (str(exc)[:200], self.cfg["data_dir"], MAIN_TAIL))
        nodes = parse_sub(raw)
        sub_hash = hashlib.sha256(raw.encode()).hexdigest()[:12]
        entry.update(nodes=len(nodes), entries=sorted({n["address"] for n in nodes}), hash=sub_hash,
                     sub_changed=sub_hash != self.state.get("hash"), userinfo=info)
        if not nodes:
            self.log(entry)
            return 1, ("订阅拉下来了，但里面一个节点都没有（订阅过期或流量用完？%s）\n要找朋友要新的订阅地址。\n%s"
                       % (self.usage(info).strip() or "没有流量信息", MAIN_TAIL))
        news: List[str] = []
        problems: List[str] = []
        status: List[str] = []
        main_ok = all_ok = True
        failed = False  # a new config refused: exit code 1, as before
        # Another line's current node is never taken over by a scan.
        taken = {str(self.line_state(line).get("node") or line["node"]) for line in self.lines()}
        for line in self.lines():
            result = self.check_line(line, nodes, taken)
            if line["key"]:
                entry.setdefault("backups", {})[line["key"]] = result["entry"]
            else:
                entry.update(result["entry"])
            taken.add(result["name"])
            prefix = "%s " % line["label"] if line["label"] else ""
            news += ["%s%s" % (prefix, text) for text in result["news"]]
            if result["problem"]:
                problems.append("%s%s" % (prefix, result["problem"]))
            status.append("%s%s → %s %s" % (prefix, result["name"], result["ip"] or "不通", "✓" if result["ok"] else "✗"))
            all_ok = all_ok and result["ok"]
            failed = failed or result["failed"]
            main_ok = main_ok and (result["ok"] or bool(line["key"]))
        self.state.update(hash=sub_hash, entries=entry["entries"])
        self.save()
        self.log(entry)
        used = self.usage(info)
        if news:
            self.notify("🔧 <b>B号出口（台湾校园订阅）</b>\n%s\n现在：%s%s"
                        % ("\n".join(html.escape(n) for n in news), html.escape("；".join(status)), used))
        elif self.hour in [int(h) for h in self.cfg["summary_hours"]]:
            self.notify("📡 <b>B号出口每日检查</b>：%s\n过去 24 小时：%s%s"
                        % (html.escape("；".join(status)), html.escape(self.day_changes()), used))
        problem = "\n".join(problems)
        if problem:
            problem += "\n" + (MAIN_TAIL if not main_ok else "主出口正常，B 号照常能抢，只是暂时没有备用。")
        warn = "\n".join(text for text in (self.expire_warning(info), self.quota_warning(info)) if text)
        if warn:
            problem = "%s\n%s" % (problem, warn) if problem else warn
        return (1 if failed else 0 if all_ok else 2), problem

    def check_line(self, line: Dict[str, Any], nodes: List[Dict[str, str]], taken: set) -> Dict[str, Any]:
        """Keep one exit on its node and IP: {name, ip, ok, failed, news, problem, entry}."""
        want, tag = str(line["want_ip"]), str(line["outbound_tag"])
        state = self.line_state(line)
        name = str(state.get("node") or line["node"])
        entry: Dict[str, Any] = {"node": name}
        node = find_node(nodes, name)
        config = json.loads(Path(self.cfg["xray_config"]).read_text("utf-8"))
        current = node_in_config(config, tag)
        news: List[str] = []
        problem = ""
        out = {"name": name, "ip": "", "ok": False, "failed": False, "news": news, "problem": "", "entry": entry}
        if node is not None:
            changed = differences(current, node)
            entry["changed"] = changed
            if changed:
                try:
                    self.apply(node, tag)
                except Exception as exc:
                    entry["error"] = str(exc)[:300]
                    out["failed"] = True
                    out["problem"] = "订阅里 %s 的%s变了，但新配置没能换上：%s" % (name, "、".join(changed), str(exc)[:300])
                    return out
                news.append("订阅里 %s 的%s变了，已更新隧道配置并重启。" % (name, "、".join(changed)))
        ip = trace(str(line["socks"]))
        entry["ip"] = ip
        if line.get("follow") == "node":
            return self.follow_node(line, state, node, name, ip, out)
        if node is None or ip != want:
            why = ("%s 不在订阅里了" % name if node is None else
                   "%s 现在出口是 %s，不是 %s" % (name, ip or "（不通）", want))
            LOG.warning("%s: looking for another node on %s", why, want)
            found, seen = self.scan_for([n for n in nodes if n["name"] != name and
                                         not any(find_node([n], t) for t in taken)],
                                        want, list(state.get("known_names") or []))
            entry["scan"] = {ip_: len(names) for ip_, names in seen.items()}
            if found is not None:
                self.apply(found, tag)
                ip = trace(str(line["socks"]))
                entry.update(moved_to=found["name"], ip=ip)
                news.append("%s，B号%s出口已换到 %s（%s）。" % (why, line["label"], found["name"], ip or "测试不通"))
                name = found["name"]
            else:
                top = sorted(seen.items(), key=lambda item: -len(item[1]))[:6]
                problem = ("%s；订阅里也没有出口是 %s 的节点（%d 个都试了）。\n看到的 IP：%s\n"
                           "可能要找朋友问问那个节点 / 要新的订阅地址。"
                           % (why, want, len(nodes) - (node is not None),
                              "、".join("%s×%d" % (k, len(v)) for k, v in top)))
        state["node"] = name
        if ip == want:
            state["known_names"] = sorted(set(state.get("known_names") or []) | {name})
            state["last_ok"] = datetime.now().isoformat(timespec="seconds")
        elif not problem:
            problem = "出口测试不通过：%s → %s（应该是 %s）" % (name, ip or "不通", want)
        out.update(name=name, ip=ip, ok=ip == want, problem="" if ip == want else problem)
        return out

    def follow_node(self, line: Dict[str, Any], state: Dict[str, Any], node: Optional[Dict[str, str]],
                    name: str, ip: str, out: Dict[str, Any]) -> Dict[str, Any]:
        """A line that stays on its node (``follow: node``): a new IP is told
        and gets a BOIL check scheduled; the node is never swapped by itself."""
        known = str(state.get("ip") or line["want_ip"])
        state["node"] = name
        if node is None:
            out.update(ip=ip, problem="%s 不在订阅里了（这条备用跟着节点走，不会自己换别的节点；要重新挑一个）" % name)
            return out
        if not ip:
            out["problem"] = "出口测试不通过：%s → 不通（上次是 %s）" % (name, known)
            return out
        if ip != known:
            try:
                when = self.schedule_test(line, ip).strftime("%m-%d %H:%M")
                test = "已安排 %s 测一次 BOIL（不登录），结果另发" % when
            except Exception as exc:
                LOG.exception("cannot schedule the BOIL check")
                test = "⚠️ 自动安排 BOIL 测试失败（%s），要手动测" % str(exc)[:120]
            out["news"].append("%s 的出口 IP 变了：%s → %s（节点照常用）；%s。" % (name, known, ip, test))
            out["entry"]["ip_changed"] = [known, ip]
            state.setdefault("ips", []).append({"t": datetime.now().isoformat(timespec="seconds"), "ip": ip})
        state["ip"] = ip
        state["last_ok"] = datetime.now().isoformat(timespec="seconds")
        out.update(ip=ip, ok=True)
        return out

    def schedule_test(self, line: Dict[str, Any], ip: str) -> datetime:
        from .boil_exit_test import schedule
        return schedule(str(self.cfg["test_account"]), str(line["name"]), ip)

    def expire_warning(self, info: str) -> str:
        """Text when the subscription ends within expire_warn_days."""
        fields = dict(part.strip().split("=", 1) for part in info.split(";") if "=" in part)
        try:
            expire = int(fields["expire"])
        except (KeyError, ValueError):
            return ""
        left = expire - time.time()
        if expire <= 0 or left > float(self.cfg["expire_warn_days"]) * 86400:
            return ""
        # Same text every run (no "days left"), so it is not sent again each time.
        return "订阅%s %s 到期，要找朋友续或要新的订阅地址。" % (
            "已经在" if left <= 0 else "将在", datetime.fromtimestamp(expire).strftime("%Y-%m-%d %H:%M"))

    @staticmethod
    def quota_warning(info: str) -> str:
        """Text when over 90% of the subscription's traffic is used (same text each run)."""
        fields = dict(part.strip().split("=", 1) for part in info.split(";") if "=" in part)
        try:
            used = int(fields.get("upload", 0)) + int(fields.get("download", 0))
            total = int(fields["total"])
        except (KeyError, ValueError):
            return ""
        if not total or used / total <= 0.9:
            return ""
        return "订阅流量快用完了（超过 90%%，共 %.0f GB），用完 B 号出口就断：要找朋友加流量或要新的订阅地址。" % (total / 2 ** 30)

    @staticmethod
    def usage(info: str) -> str:
        fields = dict(part.strip().split("=", 1) for part in info.split(";") if "=" in part)
        try:
            used = (int(fields.get("upload", 0)) + int(fields.get("download", 0))) / 2 ** 30
            total = int(fields["total"]) / 2 ** 30
        except (KeyError, ValueError):
            return ""
        return "\n订阅流量：已用 %.2f / %.0f GB%s" % (used, total, "（快用完了！）" if total and used / total > 0.9 else "")

    def day_changes(self) -> str:
        """When the subscription and the node changed in the last 24 h."""
        lines = []
        cutoff = time.time() - 24 * 3600
        try:
            rows = [json.loads(line) for line in (self.dir / "history.jsonl").read_text("utf-8").splitlines()]
        except (OSError, ValueError):
            rows = []
        for row in rows:
            try:
                at = datetime.fromisoformat(row["t"])
            except (KeyError, ValueError):
                continue
            if at.timestamp() < cutoff:
                continue
            moves = []
            for label, part in [("", row)] + [("备用 ", part) for part in (row.get("backups") or {}).values()]:
                if part.get("changed") or part.get("moved_to") or part.get("ip_changed"):
                    moves.append("%s%s" % (label, "；".join(part.get("changed") or [])
                                           or ("换到 %s" % part["moved_to"] if part.get("moved_to") else
                                               "%s IP %s → %s" % (part.get("node"), *part["ip_changed"]))))
            if moves:
                lines.append("%s %s" % (at.strftime("%m-%d %H:%M"), "；".join(moves)))
            elif row.get("sub_changed"):
                lines.append("%s 订阅内容变了（这个节点没变）" % at.strftime("%m-%d %H:%M"))
        return "\n" + "\n".join(lines) if lines else "订阅和节点都没变"

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False), "utf-8")
        os.chmod(self.state_path, 0o600)

    def log(self, entry: Dict[str, Any]) -> None:
        with (self.dir / "history.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--no-notify", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = dict(DEFAULTS)
    cfg.update(load_config(args.config).get("tw_sub_refresh") or {})
    if not cfg["enabled"]:
        LOG.info("tw_sub_refresh is disabled in the config")
        return 0
    telegram = None
    credentials = telegram_credentials()
    if credentials["token"] and credentials["chat_id"] and not args.no_notify:
        telegram = TelegramClient(credentials["token"], credentials["chat_id"])
    return Refresher(cfg, telegram).run()


if __name__ == "__main__":
    raise SystemExit(main())
