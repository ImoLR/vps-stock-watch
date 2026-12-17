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
changed or is broken (night runs only log). Each fetch is logged to
history.jsonl so we learn when the subscription changes.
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
}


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

    def apply(self, node: Dict[str, str]) -> None:
        """Put ``node`` into the tunnel's outbound (backup, test, restart)."""
        path = Path(self.cfg["xray_config"])
        config = json.loads(path.read_text("utf-8"))
        config["outbounds"] = [outbound_of(node, self.cfg["outbound_tag"]) if item.get("tag") == self.cfg["outbound_tag"]
                               else item for item in config["outbounds"]]
        shutil.copy2(path, path.with_name("%s.bak-%s" % (path.name, datetime.now().strftime("%Y%m%d-%H%M%S"))))
        tmp = path.with_suffix(".new")
        tmp.write_text(json.dumps(config, indent=2), "utf-8")
        os.chmod(tmp, 0o600)
        check = subprocess.run([self.cfg["xray"], "run", "-test", "-c", str(tmp)], capture_output=True, text=True)
        if check.returncode != 0:
            tmp.unlink()
            raise RuntimeError("xray rejects the new config: %s" % (check.stdout + check.stderr)[-300:])
        os.replace(str(tmp), str(path))
        subprocess.run(["systemctl", "restart", self.cfg["unit"]], check=True)
        time.sleep(2)

    def scan_for(self, nodes: List[Dict[str, str]], want: str) -> tuple:
        """Each node, one at a time, through a temporary xray: the first that
        leaves via ``want``, and every IP seen (for the message)."""
        port = int(self.cfg["scan_port"])
        config_path = self.dir / "scan.json"
        seen: Dict[str, List[str]] = {}
        # Nodes seen on that IP before go first.
        known = set(self.state.get("known_names") or [])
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
        self.dir.mkdir(parents=True, exist_ok=True)
        want, tag = str(self.cfg["want_ip"]), str(self.cfg["outbound_tag"])
        name = str(self.state.get("node") or self.cfg["node"])
        entry: Dict[str, Any] = {"t": datetime.now().isoformat(timespec="seconds"), "node": name}
        try:
            raw, info = self.fetch()
        except Exception as exc:
            LOG.exception("cannot fetch the subscription")
            entry["error"] = str(exc)[:200]
            self.log(entry)
            self.notify("⚠️ <b>B号出口：订阅拉不下来</b>\n%s" % html.escape(str(exc)[:200]))
            return 1
        nodes = parse_sub(raw)
        sub_hash = hashlib.sha256(raw.encode()).hexdigest()[:12]
        entry.update(nodes=len(nodes), entries=sorted({n["address"] for n in nodes}), hash=sub_hash,
                     sub_changed=sub_hash != self.state.get("hash"), userinfo=info)
        node = find_node(nodes, name)
        config = json.loads(Path(self.cfg["xray_config"]).read_text("utf-8"))
        current = node_in_config(config, tag)
        news: List[str] = []
        if node is not None:
            changed = differences(current, node)
            entry["changed"] = changed
            if changed:
                self.apply(node)
                news.append("订阅里 %s 的%s变了，已更新隧道配置并重启。" % (name, "、".join(changed)))
        ip = trace(self.cfg["socks"])
        entry["ip"] = ip
        if node is None or ip != want:
            why = ("%s 不在订阅里了" % name if node is None else
                   "%s 现在出口是 %s，不是 %s" % (name, ip or "（不通）", want))
            LOG.warning("%s: looking for another node on %s", why, want)
            found, seen = self.scan_for([n for n in nodes if n["name"] != name], want)
            entry["scan"] = {ip_: len(names) for ip_, names in seen.items()}
            if found is not None:
                self.apply(found)
                ip = trace(self.cfg["socks"])
                entry.update(moved_to=found["name"], ip=ip)
                news.append("%s，B号出口已换到 %s（%s）。" % (why, found["name"], ip or "测试不通"))
                name = found["name"]
            else:
                top = sorted(seen.items(), key=lambda item: -len(item[1]))[:6]
                self.notify("⚠️ <b>B号出口不能用：%s</b>\n订阅里也没有出口是 %s 的节点（%d 个都试了）。B 号现在抢不了。\n"
                            "看到的 IP：%s" % (html.escape(why), want, len(nodes) - (node is not None),
                                              html.escape("、".join("%s×%d" % (k, len(v)) for k, v in top))),
                            urgent=True)
        self.state.update(node=name, hash=sub_hash, entries=entry["entries"])
        if ip == want:
            self.state["known_names"] = sorted(set(self.state.get("known_names") or []) | {name})
            self.state["last_ok"] = entry["t"]
        self.save()
        self.log(entry)
        used = self.usage(info)
        if news:
            self.notify("🔧 <b>B号出口（台湾校园订阅）</b>\n%s\n现在：%s → %s %s%s"
                        % ("\n".join(html.escape(n) for n in news), html.escape(name), html.escape(ip or "不通"),
                           "✓" if ip == want else "✗", used))
        elif self.hour in [int(h) for h in self.cfg["summary_hours"]]:
            self.notify("📡 <b>B号出口每日检查</b>：%s → %s %s\n过去 24 小时：%s%s"
                        % (html.escape(name), html.escape(ip or "不通"), "✓" if ip == want else "✗",
                           html.escape(self.day_changes()), used))
        return 0 if ip == want else 2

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
            if row.get("changed") or row.get("moved_to"):
                lines.append("%s %s" % (at.strftime("%m-%d %H:%M"), "；".join(row.get("changed") or [])
                                        or "换到 %s" % row.get("moved_to")))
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
