from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import tempfile
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import dns.resolver
import requests
import websocket


PING_SX_API = "https://public-us-pingsx.api.clonoth.com/v2"
PING_SX_WS = "wss://public-us-pingsx.api.clonoth.com/v2/probe/ws"
MISAKA_CATALOG_API = "https://api.misaka.io/mc2"
PING_SX_ORIGIN = "https://misaka.ping.sx"
GLOBALPING_API = "https://api.globalping.io/v1"
# China Telecom's CN2 backbone hops (59.43.0.0/16) are not announced, so
# Cymru has no origin for them; on a Globalping (CN -> Misaka) path they
# are CN2 (AS4809).
CN2_BACKBONE = ipaddress.ip_network("59.43.0.0/16")
# ChinaNet's 163 backbone; before CN2 on a 去程 it means CN2 GT (半程).
CHINANET_BACKBONE = ipaddress.ip_network("202.97.0.0/16")
# Carrier premium networks, half or full premium alike. A confirmed route
# change is only sent to Telegram when the old or the new path uses one of
# these; other changes just move the baseline. CN2 GIA and CN2 GT share
# AS4809 and are not told apart.
PREMIUM_NETWORKS = {
    "AS4809": "CN2",
    "AS23764": "CTG",
    "AS9929": "9929",
    "AS10099": "10099",
    "AS58807": "CMIN2",
}
LOG = logging.getLogger(__name__)


class RouteWatchError(RuntimeError):
    pass


class RegionSkipped(RouteWatchError):
    """One focus region fails its checks; the others are still measured."""


@dataclass
class RouteChange:
    route_key: str
    node: Dict[str, Any]
    target: Dict[str, Any]
    previous: Dict[str, Any]
    current: Dict[str, Any]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def empty_route_state() -> Dict[str, Any]:
    now = utc_now()
    return {
        "version": 1,
        "created_at": now,
        "updated_at": now,
        "initialized": False,
        "last_check_at": None,
        "last_success_at": None,
        "last_change_at": None,
        "last_error": None,
        "consecutive_failures": 0,
        "outage_alerted_at": None,
        "outage_reminded_at": None,
        "skipped_regions": {},
        "subnet_regions": {},
        "fallback_regions": {},
        "globalping_outage": {},
        "nodes": {},
        "targets": {},
        "routes": {},
        "asn_cache": {},
        "asn_org_cache": {},
        "last_cycle_stats": {},
    }


class RouteStateStore:
    """Atomic, independent state file so route work never races stock state."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.data = self._load()

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return empty_route_state()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError) as exc:
            raise RuntimeError("cannot load route state %s: %s" % (self.path, exc))
        if not isinstance(value, dict) or value.get("version") != 1:
            raise RuntimeError("unsupported route state format in %s" % self.path)
        defaults = empty_route_state()
        for key, default in defaults.items():
            value.setdefault(key, default)
        return value

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["updated_at"] = utc_now()
        fd, temporary = tempfile.mkstemp(
            prefix=".%s." % self.path.name,
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def snapshot(self) -> Dict[str, Any]:
        return deepcopy(self.data)

    def record_failure(
        self, error: str, raw_attempts: Optional[Dict[str, Any]] = None
    ) -> None:
        self.data["last_check_at"] = utc_now()
        self.data["last_error"] = error[:1000]
        self.data["consecutive_failures"] = int(
            self.data.get("consecutive_failures", 0)
        ) + 1
        if raw_attempts:
            # Diagnostic evidence is deliberately separate from confirmed routes.
            # A partial/unenriched attempt must never replace a route baseline.
            self.data["last_failed_raw_attempts"] = deepcopy(raw_attempts)
        self.save()


class CymruASNResolver:
    """Team Cymru DNS enrichment with a persistent caller-owned cache."""

    def __init__(self, timeout: float = 5.0):
        self.resolver = dns.resolver.Resolver()
        self.resolver.lifetime = timeout
        self.resolver.timeout = timeout

    def enrich(
        self,
        ip: str,
        cache: Dict[str, Any],
        org_cache: Dict[str, Any],
    ) -> Optional[Dict[str, str]]:
        if ip in cache:
            value = cache[ip]
            return dict(value) if isinstance(value, dict) else None
        address = ipaddress.ip_address(ip)
        if address.version != 4 or not address.is_global:
            cache[ip] = None
            return None
        query = "%s.origin.asn.cymru.com" % ".".join(reversed(ip.split(".")))
        records = self._txt(query)
        candidates = []
        for record in records:
            fields = [item.strip() for item in record.split("|")]
            if len(fields) < 2:
                continue
            try:
                asn = int(fields[0].split()[0])
                network = ipaddress.ip_network(fields[1], strict=False)
            except (ValueError, IndexError):
                continue
            candidates.append((network.prefixlen, asn, str(network)))
        if not candidates:
            raise RouteWatchError("ASN lookup returned no usable origin for %s" % ip)
        _prefix_length, asn, prefix = max(candidates)
        key = str(asn)
        organization = org_cache.get(key)
        if not isinstance(organization, str):
            organization = self._asn_name(asn)
            org_cache[key] = organization
        result = {
            "asn": "AS%d" % asn,
            "asn_number": str(asn),
            "asn_org": organization,
            "prefix": prefix,
        }
        cache[ip] = result
        return dict(result)

    def _asn_name(self, asn: int) -> str:
        records = self._txt("AS%d.asn.cymru.com" % asn)
        if not records:
            return ""
        fields = [item.strip() for item in records[0].split("|")]
        return fields[4] if len(fields) >= 5 else ""

    def _txt(self, query: str) -> List[str]:
        try:
            answers = self.resolver.resolve(query, "TXT")
        except Exception as exc:
            raise RouteWatchError(
                "ASN DNS lookup failed for %s (%s)" % (query, type(exc).__name__)
            ) from None
        return [
            b"".join(getattr(answer, "strings", ())).decode("utf-8", "replace")
            for answer in answers
        ]


class MisakaRouteWatcher:
    def __init__(
        self,
        config: Dict[str, Any],
        store: RouteStateStore,
        notify: Optional[Callable[[str], None]] = None,
        asn_resolver: Optional[CymruASNResolver] = None,
    ):
        self.config = config
        self.store = store
        self.notify = notify
        self.session = requests.Session()
        self.asn_resolver = asn_resolver or CymruASNResolver(
            float(config.get("asn_timeout_seconds", 5))
        )
        self.request_count = 0
        # Focus regions left out of this cycle by discover_nodes: country -> reason.
        self.skipped_regions: Dict[str, str] = {}
        # Focus regions measured from a probe whose IP is only in the same
        # subnet as Misaka's speedtest IP: country -> {probe_ipv4, official}.
        self.subnet_regions: Dict[str, Dict[str, Any]] = {}
        # Focus regions measured through Globalping (CN -> Misaka) because
        # their ping.sx probe could not: country -> {reason, test_ipv4}.
        self.fallback_regions: Dict[str, Dict[str, Any]] = {}
        # Fallback regions Globalping could not measure this cycle: country -> error.
        self.globalping_failed: Dict[str, str] = {}
        self.region_map: Dict[str, Any] = {}
        self.directory: Dict[str, Any] = {}
        self._cycle_lock = threading.Lock()

    def run_cycle(self) -> bool:
        if not self._cycle_lock.acquire(blocking=False):
            LOG.warning("Misaka Route Watch skipped overlapping cycle")
            return False
        try:
            return self._run_cycle_locked()
        finally:
            self._cycle_lock.release()

    def _run_cycle_locked(self) -> bool:
        started = time.monotonic()
        self.request_count = 0
        raw_attempts: Dict[str, Any] = {}
        self.skipped_regions = {}
        self.subnet_regions = {}
        self.fallback_regions = {}
        self.globalping_failed = {}
        try:
            nodes = self.discover_nodes()
            targets = self._targets()
            cache = deepcopy(self.store.data.get("asn_cache", {}))
            org_cache = deepcopy(self.store.data.get("asn_org_cache", {}))
            snapshots: Dict[str, Dict[str, Any]] = {}
            measured = []
            for node in nodes:
                node_snapshots = {}
                try:
                    for target in targets:
                        raw = self.measure(node, target)
                        raw_attempts[self.route_key(node, target)] = raw
                        snapshot = self.enrich_and_normalize(
                            raw, node, target, cache, org_cache
                        )
                        node_snapshots[self.route_key(node, target)] = snapshot
                except RouteWatchError as exc:
                    # A probe that cannot measure only skips its region: TW 232
                    # on 12-07 (subnet fallback, ping.sx fails the task at once),
                    # and again from 12-23 when Misaka listed .130 as a speedtest
                    # again; the old raise stopped JP + HK for 4 days (12-27).
                    country = str(node.get("country_code"))
                    LOG.warning("Misaka Route Watch skipped %s: %s", country, exc)
                    self.subnet_regions.pop(country, None)
                    if node.get("official_ipv4"):
                        reason = (
                            "old probe %s (%s) cannot measure (%s); Misaka speedtest IPv4 is %s"
                            % (
                                node.get("id"),
                                node.get("test_ipv4"),
                                exc,
                                ", ".join(node["official_ipv4"]),
                            )
                        )
                    else:
                        reason = "probe %s (%s) cannot measure (%s)" % (
                            node.get("id"),
                            node.get("test_ipv4"),
                            exc,
                        )
                    self.skipped_regions[country] = reason
                    continue
                snapshots.update(node_snapshots)
                measured.append(node)
            for country in self._globalping_regions():
                if country not in self.skipped_regions:
                    continue
                try:
                    node, node_snapshots = self.measure_globalping(
                        country, targets, cache, org_cache, raw_attempts
                    )
                except RouteWatchError as exc:
                    LOG.warning("Misaka Route Watch Globalping %s failed: %s", country, exc)
                    previous = (self.store.data.get("fallback_regions") or {}).get(country)
                    if previous:
                        # Already on Globalping: one cycle without a probe is
                        # quiet; TG only after outage_alert_hours (user, 2027-01-01).
                        self.skipped_regions.pop(country)
                        self.fallback_regions[country] = {
                            key: value for key, value in previous.items() if key != "since"
                        }
                        self.globalping_failed[country] = str(exc)
                        continue
                    self.skipped_regions[country] = "%s; Globalping 反向也测不了：%s" % (
                        self.skipped_regions[country], exc,
                    )
                    continue
                snapshots.update(node_snapshots)
                measured.append(node)
                self.fallback_regions[country] = {
                    "reason": self.skipped_regions.pop(country),
                    "test_ipv4": node["test_ipv4"],
                }
            if not measured:
                raise RouteWatchError(
                    "no Misaka region could be measured: %s"
                    % "; ".join("%s: %s" % item for item in self.skipped_regions.items())
                )
            nodes = measured
            previous_skipped = dict(self.store.data.get("skipped_regions") or {})
            previous_subnet = dict(self.store.data.get("subnet_regions") or {})
            previous_fallback = dict(self.store.data.get("fallback_regions") or {})
            outage_alerted_at = self.store.data.get("outage_alerted_at")
            changes = self._record_success(
                nodes, targets, snapshots, cache, org_cache, time.monotonic() - started
            )
            from .telegram import (
                format_route_recovery,
                format_route_region_back,
                format_route_region_fallback,
                format_route_region_fallback_over,
                format_route_region_matched,
                format_route_region_skipped,
                format_route_region_subnet,
            )

            messages = []
            if outage_alerted_at:
                messages.append(format_route_recovery(outage_alerted_at))
            skipped = self.store.data.get("skipped_regions") or {}
            subnet = self.store.data.get("subnet_regions") or {}
            fallback = self.store.data.get("fallback_regions") or {}
            repeat = float(self.config.get("alert_repeat_hours", 12)) * 3600
            for country, entry in skipped.items():
                if country not in previous_skipped:
                    messages.append(format_route_region_skipped(country, entry["reason"]))
                elif _age(entry.get("reminded_at") or entry.get("since")) >= repeat:
                    # Still skipped: told again every alert_repeat_hours (user, 12-27).
                    messages.append(
                        format_route_region_skipped(country, entry["reason"], entry.get("since"))
                    )
                    entry["reminded_at"] = utc_now()
                    self.store.save()
            for country, entry in subnet.items():
                if country not in previous_subnet:
                    messages.append(format_route_region_subnet(country, entry))
            for country, entry in fallback.items():
                if country not in previous_fallback:
                    messages.append(format_route_region_fallback(country, entry))
            for country, entry in previous_skipped.items():
                # Back on the subnet or Globalping fallback: the message above says so.
                if country not in skipped and country not in subnet and country not in fallback:
                    messages.append(format_route_region_back(country, entry.get("since")))
            for country, entry in previous_fallback.items():
                # Skipped again: the skip message says so.
                if country not in fallback and country not in skipped:
                    messages.append(format_route_region_fallback_over(country, entry.get("since")))
            for country, entry in previous_subnet.items():
                if country in subnet or country in skipped:
                    continue
                matched = next(
                    (item for item in nodes if item.get("country_code") == country), None
                )
                if matched:
                    messages.append(format_route_region_matched(country, entry, matched))
            messages.extend(self._change_messages(changes, targets))
            messages.extend(self._latency_messages())
            messages.extend(self._globalping_outage_messages())
            for message in messages:
                self._send(message)
            LOG.info(
                "Misaka Route Watch success nodes=%d targets=%d routes=%d baseline=%s changes=%d requests=%d duration=%.3fs",
                len(nodes),
                len(targets),
                len(snapshots),
                self.store.data.get("last_cycle_stats", {}).get("baseline"),
                len(changes),
                self.request_count,
                time.monotonic() - started,
            )
            return True
        except Exception as exc:
            LOG.exception("Misaka Route Watch failed")
            self.store.record_failure(
                "%s: %s" % (type(exc).__name__, exc), raw_attempts
            )
            # Like a stock provider's outage alert: one TG per outage, after
            # a few failed cycles in a row so one DNS timeout stays quiet.
            data = self.store.data
            from .telegram import format_route_outage

            if not data.get("outage_alerted_at") and int(
                data.get("consecutive_failures", 0)
            ) >= int(self.config.get("failure_alert_after", 3)):
                data["outage_alerted_at"] = utc_now()
                self.store.save()
                self._send(
                    format_route_outage(
                        data.get("last_success_at"),
                        data.get("last_error"),
                        int(data["consecutive_failures"]),
                    )
                )
            elif data.get("outage_alerted_at") and _age(
                data.get("outage_reminded_at") or data.get("outage_alerted_at")
            ) >= float(self.config.get("alert_repeat_hours", 12)) * 3600:
                # 12-23..27 one TG, then 4 silent days: remind while it lasts.
                data["outage_reminded_at"] = utc_now()
                self.store.save()
                self._send(
                    format_route_outage(
                        data.get("last_success_at"),
                        data.get("last_error"),
                        int(data["consecutive_failures"]),
                        reminder=True,
                    )
                )
            return False

    def _send(self, message: str) -> None:
        if not self.notify:
            LOG.info("Misaka Route Watch notification disabled: %s", message.replace("\n", " | "))
            return
        try:
            self.notify(message)
        except Exception:
            LOG.exception("Misaka Route Watch Telegram notification failed")

    def discover_nodes(self) -> List[Dict[str, Any]]:
        directory_url = str(
            self.config.get(
                "directory_url", PING_SX_API + "/probe/lg/misaka"
            )
        )
        directory = self._get_json(directory_url)
        if (
            not isinstance(directory, dict)
            or directory.get("slug") != "misaka"
            or not isinstance(directory.get("probes"), list)
        ):
            raise RouteWatchError("Misaka probe directory schema changed")
        self.directory = directory
        api_base = str(
            self.config.get("catalog_api_base", MISAKA_CATALOG_API)
        ).rstrip("/")
        regions = self._get_json(api_base + "/regions")
        if not isinstance(regions, list):
            raise RouteWatchError("Misaka region catalog schema changed")
        region_map = {
            str(item.get("country_code", "")).upper(): item
            for item in regions
            if isinstance(item, dict)
        }
        self.region_map = region_map
        focus = [str(value).upper() for value in self.config.get("focus_regions", [])]
        if not focus:
            focus = ["HK", "TW", "JP"]
        selected = []
        self.skipped_regions = {}
        self.subnet_regions = {}
        for country in focus:
            try:
                selected.append(self._discover_region(directory, region_map, country))
            except RegionSkipped as exc:
                # One region failing its checks (e.g. Misaka renumbered its
                # speedtest IP before ping.sx followed) must not stop the
                # others; it is skipped and reported.
                LOG.warning("Misaka Route Watch skipped %s: %s", country, exc)
                self.skipped_regions[country] = str(exc)
        if not selected:
            raise RouteWatchError(
                "no Misaka region passed its checks: %s"
                % "; ".join("%s: %s" % item for item in self.skipped_regions.items())
            )
        return selected

    def _discover_region(
        self,
        directory: Dict[str, Any],
        region_map: Dict[str, Any],
        country: str,
    ) -> Dict[str, Any]:
        choices = [
            item
            for item in directory["probes"]
            if isinstance(item, dict)
            and str(item.get("country", "")).upper() == country
            and item.get("ipv4") is True
            and str(item.get("description") or "").strip()
        ]
        if not choices:
            raise RegionSkipped("Misaka has no labeled IPv4 line probe for %s" % country)
        chosen = max(choices, key=self._level_rank)
        region = region_map.get(country)
        if not isinstance(region, dict):
            raise RegionSkipped("Misaka region API is missing %s" % country)
        hostname = str(chosen.get("test_ipv4") or "").strip()
        if not hostname:
            raise RegionSkipped("Misaka probe %s has no Test IPv4" % chosen.get("id"))
        try:
            ipv4 = socket.gethostbyname(hostname)
        except OSError:
            raise RegionSkipped("cannot resolve Misaka Test IPv4 %s" % hostname) from None
        level = str(chosen.get("description")).strip()
        ipv6 = self._matching_speedtest(region, level, ipv4, 6)
        official_ipv4 = self._matching_speedtest(region, level, ipv4, 4)
        subnet_note = None
        if official_ipv4 != ipv4:
            officials = self._speedtest_ipv4s(region, level)
            if not self._same_subnet(ipv4, officials):
                raise RegionSkipped(
                    "probe %s (%s) does not match Misaka %s %s speedtest IPv4 (%s)"
                    % (chosen.get("id"), ipv4, country, level, ", ".join(officials) or "none")
                )
            # User, 2026-12-07: Misaka moved its TW speedtest to another host
            # in the same subnet before ping.sx followed. Same line, so keep
            # measuring from the probe (marked) until ping.sx catches up.
            subnet_note = {
                "probe_id": str(chosen.get("id")),
                "probe_ipv4": ipv4,
                "official": officials,
            }
            self.subnet_regions[country] = subnet_note
            LOG.warning(
                "Misaka Route Watch %s probe %s (%s) is only in the subnet of the speedtest IPv4 (%s)",
                country, chosen.get("id"), ipv4, ", ".join(officials),
            )
        node = {
            "id": str(chosen["id"]),
            "probe_id": int(chosen["id"]),
            "slug": str(chosen.get("slug") or ""),
            "country_code": country,
            "location": str(chosen.get("location") or region.get("name") or country),
            "level": level,
            "test_ipv4_hostname": hostname,
            "test_ipv4": ipv4,
            "test_ipv6": ipv6,
            "ipv6_discovered_only": True,
            "node_type": "line",
            "classification_evidence": "labeled probe routing profile matched region speedtests",
            "region_id": str(region.get("id") or ""),
            "link": str(chosen.get("link") or ""),
        }
        if subnet_note:
            node["classification_evidence"] = "probe IPv4 in the same subnet as the region speedtest"
            node["official_ipv4"] = list(subnet_note["official"])
        return node

    def _same_subnet(self, ipv4: str, officials: List[str]) -> bool:
        prefix = int(self.config.get("subnet_fallback_prefix", 24))
        if prefix <= 0:
            return False
        try:
            network = ipaddress.ip_network("%s/%d" % (ipv4, prefix), strict=False)
            return any(ipaddress.ip_address(item) in network for item in officials)
        except ValueError:
            return False

    @staticmethod
    def _speedtest_ipv4s(region: Dict[str, Any], level: str) -> List[str]:
        speedtests = region.get("speedtests")
        if not isinstance(speedtests, list):
            return []
        return [
            str(_url_address(str(item.get("url") or "")))
            for item in speedtests
            if isinstance(item, dict) and item.get("label") == "%s (IPv4)" % level
        ]

    @staticmethod
    def _level_rank(probe: Dict[str, Any]) -> Tuple[int, str]:
        level = str(probe.get("description") or "").strip().casefold()
        score = {
            "premium plus": 400,
            "premium": 300,
            "pro": 200,
            "standard": 100,
            "economy": 50,
        }.get(level, 10)
        return score, level

    @staticmethod
    def _matching_speedtest(
        region: Dict[str, Any], level: str, ipv4: str, version: int
    ) -> Optional[str]:
        speedtests = region.get("speedtests")
        if not isinstance(speedtests, list):
            return None
        pending_match = False
        for item in speedtests:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "")
            address = _url_address(str(item.get("url") or ""))
            if label == "%s (IPv4)" % level:
                pending_match = address == ipv4
                if version == 4 and pending_match:
                    return address
            elif label == "%s (IPv6)" % level and pending_match:
                return address if version == 6 else ipv4
            elif label.endswith("(IPv4)"):
                pending_match = False
        return None

    def _targets(self) -> List[Dict[str, Any]]:
        values = self.config.get("targets")
        if not isinstance(values, list) or not values:
            raise RouteWatchError("Route Watch has no mainland targets")
        targets = []
        seen = set()
        for value in values:
            if not isinstance(value, dict):
                raise RouteWatchError("Route Watch target must be an object")
            target_id = str(value.get("id") or "").strip()
            operator = str(value.get("operator") or "").strip()
            address = str(value.get("ip") or "").strip()
            if not target_id or target_id in seen or not operator:
                raise RouteWatchError("Route Watch target has an invalid ID/operator")
            seen.add(target_id)
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError:
                raise RouteWatchError("Route Watch target %s has invalid IP" % target_id) from None
            if parsed.version != 4 or not parsed.is_global:
                raise RouteWatchError("Route Watch target %s is not public IPv4" % target_id)
            target = dict(value)
            target.update({"id": target_id, "operator": operator, "ip": address})
            targets.append(target)
        return targets

    def measure(
        self, node: Dict[str, Any], target: Dict[str, Any]
    ) -> Dict[str, Any]:
        self.request_count += 1
        timeout = float(self.config.get("measurement_timeout_seconds", 120))
        headers = [
            "User-Agent: Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36",
            "Cache-Control: no-cache",
            "Pragma: no-cache",
        ]
        try:
            ws = websocket.create_connection(
                str(self.config.get("websocket_url", PING_SX_WS)),
                origin=str(self.config.get("origin", PING_SX_ORIGIN)),
                header=headers,
                timeout=min(timeout, 20),
            )
        except Exception as exc:
            raise RouteWatchError(
                "Misaka LG WebSocket failed (%s)" % type(exc).__name__
            ) from None
        report: Optional[Dict[str, Any]] = None
        task_id: Optional[str] = None
        hops: Dict[int, Dict[str, Any]] = {}
        complete = False
        deadline = time.monotonic() + timeout
        try:
            handshake = ws.recv()
            if not isinstance(handshake, str) or not handshake.startswith("./"):
                raise RouteWatchError("Misaka LG session handshake missing")
            request = {
                "type": "lg",
                "tool": "mtr",
                "provider": "misaka",
                "options": {
                    "target": target["ip"],
                    "version": "ipv4",
                    "port": 443,
                    "probe": str(node["probe_id"]),
                    "remote_dns": True,
                    "recursive_bit": True,
                    "query_type": "A",
                    "nameserver": "",
                    "nameserver_port": 53,
                    "server_type": "udp",
                },
            }
            ws.send(json.dumps(request, separators=(",", ":")))
            while time.monotonic() < deadline:
                ws.settimeout(max(0.5, min(10.0, deadline - time.monotonic())))
                try:
                    message = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(message, str):
                    continue
                if message.startswith("{"):
                    value = json.loads(message)
                    if not value.get("created") or not isinstance(value.get("tasks"), list):
                        raise RouteWatchError(
                            "Misaka LG rejected route request: %s"
                            % str(value.get("message") or "unknown error")
                        )
                    tasks = value["tasks"]
                    if len(tasks) != 1 or str(tasks[0].get("probe_id")) != str(node["probe_id"]):
                        raise RouteWatchError("Misaka LG returned the wrong source probe")
                    report = value
                    task_id = str(tasks[0]["id"])
                    continue
                if task_id and message == "M/%s/C" % task_id:
                    complete = True
                    break
                if task_id and message == "M/%s/F" % task_id:
                    raise RouteWatchError(
                        "Misaka LG probe %s failed the MTR task" % node["probe_id"]
                    )
                if task_id and message.startswith("M/%s/" % task_id):
                    self._parse_mtr_frame(message, task_id, hops)
        finally:
            ws.close()
        if not report or not complete:
            raise RouteWatchError("Misaka LG MTR did not complete")
        raw_hops = [hops[index] for index in sorted(hops)]
        destination_reached = any(hop.get("ip") == target["ip"] for hop in raw_hops)
        if not destination_reached:
            raise RouteWatchError(
                "Misaka LG did not reach destination %s" % target["ip"]
            )
        return {
            "report_id": str(report.get("id")),
            "created_at": report.get("created_at"),
            "source_probe_id": str(node["probe_id"]),
            "destination": target["ip"],
            "raw_hops": raw_hops,
            "destination_reached": True,
        }

    @staticmethod
    def _parse_mtr_frame(
        message: str, task_id: str, hops: Dict[int, Dict[str, Any]]
    ) -> None:
        body = message[len("M/%s/" % task_id) :]
        parts = body.split("/", 3)
        if len(parts) < 2 or not parts[0].isdigit():
            return
        position = int(parts[0])
        hop = hops.setdefault(
            position,
            {"hop": position, "ip": None, "ptr": None, "location": None, "samples": []},
        )
        action = parts[1]
        if action == "X":
            hop["samples"].append(None)
        elif action == "P" and len(parts) >= 4:
            try:
                hop["samples"].append(round(float(parts[2]) / 1000.0, 3))
            except ValueError:
                pass
        elif action == "H" and len(parts) >= 3:
            address = parts[2]
            if len(parts) == 3:
                hop["ip"] = address
            elif hop.get("ip") == address:
                key, separator, value = parts[3].partition("=")
                if separator and key == "ptr":
                    hop["ptr"] = value
                elif separator and key == "loc":
                    hop["location"] = value

    def enrich_and_normalize(
        self,
        raw: Dict[str, Any],
        node: Dict[str, Any],
        target: Dict[str, Any],
        cache: Dict[str, Any],
        org_cache: Dict[str, Any],
    ) -> Dict[str, Any]:
        enriched = []
        public = 0
        enriched_count = 0
        globalping = node.get("source") == "globalping"
        for raw_hop in raw["raw_hops"]:
            hop = dict(raw_hop)
            gp_asns = hop.pop("gp_asn", None) or []
            samples = [value for value in hop.get("samples", []) if isinstance(value, (int, float))]
            hop["rtt_avg_ms"] = round(sum(samples) / len(samples), 2) if samples else None
            address = hop.get("ip")
            if address and _public_ipv4(address):
                public += 1
                if globalping:
                    value = self._globalping_asn(address, gp_asns, cache, org_cache)
                else:
                    value = self.asn_resolver.enrich(address, cache, org_cache)
                if value:
                    hop.update(value)
                    enriched_count += 1
            enriched.append(hop)
        minimum_ratio = float(self.config.get("minimum_asn_enrichment_ratio", 0.6))
        if not public or enriched_count / public < minimum_ratio:
            raise RouteWatchError(
                "ASN enrichment incomplete (%d/%d hops)" % (enriched_count, public)
            )
        path = normalized_asn_path(enriched)
        if len(path) < 2:
            raise RouteWatchError("normalized ASN path is too short")
        destination_hop = next(
            (item for item in reversed(enriched) if item.get("ip") == target["ip"]),
            None,
        )
        expected_asn = str(target.get("expected_asn") or "")
        expected_prefix = str(target.get("expected_prefix") or "")
        if not destination_hop:
            raise RouteWatchError("destination hop disappeared during normalization")
        if expected_asn and destination_hop.get("asn") != expected_asn:
            raise RouteWatchError(
                "target %s ASN changed: expected %s, got %s"
                % (target["id"], expected_asn, destination_hop.get("asn"))
            )
        if expected_prefix and destination_hop.get("prefix") != expected_prefix:
            raise RouteWatchError(
                "target %s prefix changed: expected %s, got %s"
                % (target["id"], expected_prefix, destination_hop.get("prefix"))
            )
        return {
            "measured_at": utc_now(),
            "report_id": raw.get("report_id"),
            "source_probe_id": raw.get("source_probe_id"),
            "source_label": raw.get("source_label"),
            "destination_reached": True,
            "raw_hops": enriched,
            "normalized_asn_path": path,
            "fingerprint": ">".join(path),
            "features": route_features(path),
            "destination_rtt_ms": destination_hop.get("rtt_avg_ms"),
            "asn_enriched_hops": enriched_count,
            "public_hops": public,
        }

    def _record_success(
        self,
        nodes: List[Dict[str, Any]],
        targets: List[Dict[str, Any]],
        snapshots: Dict[str, Dict[str, Any]],
        cache: Dict[str, Any],
        org_cache: Dict[str, Any],
        duration: float,
    ) -> List[RouteChange]:
        now = utc_now()
        previous = self.store.snapshot()
        updated = deepcopy(previous)
        first_run = not bool(previous.get("initialized"))
        changes = []
        routes = updated.setdefault("routes", {})
        node_map = {str(item["id"]): item for item in nodes}
        target_map = {str(item["id"]): item for item in targets}
        for key, snapshot in snapshots.items():
            node_id, target_id = key.split(":", 1)
            entry = deepcopy(routes.get(key, {}))
            baseline = entry.get("baseline")
            entry.update(
                {
                    "node_id": node_id,
                    "target_id": target_id,
                    "last_success_at": now,
                    "current": snapshot,
                }
            )
            # Globalping 去程 (user, 2027-01-01): only whether the carrier
            # uses a premium line counts, so a probe in another city (the
            # volunteer probes come and go) keeps the baseline.
            premium_only = node_map[node_id].get("source") == "globalping"
            compare = str(snapshot.get("fingerprint"))
            base_compare = str((baseline or {}).get("fingerprint"))
            if premium_only and isinstance(baseline, dict):
                compare, base_compare = _premium_keys(snapshot, baseline)
            if first_run or not isinstance(baseline, dict):
                entry["baseline"] = snapshot
                entry["candidate"] = None
            elif not premium_only and str(baseline.get("source_probe_id")) != str(
                snapshot.get("source_probe_id")
            ):
                # Another source probe: another start point, so a new baseline.
                LOG.info(
                    "Misaka Route Watch new baseline route=%s source %s -> %s",
                    key, baseline.get("source_probe_id"), snapshot.get("source_probe_id"),
                )
                entry["baseline"] = snapshot
                entry["candidate"] = None
            elif compare == base_compare:
                if premium_only and (
                    "CN2" not in premium_networks(snapshot)
                    or "CN2" in premium_networks(baseline)
                ):
                    # Same premium lines: the latest path is the one shown
                    # later, unless it left GT/GIA undecided and the old one did not.
                    entry["baseline"] = snapshot
                entry["candidate"] = None
            else:
                candidate = entry.get("candidate")
                if (
                    isinstance(candidate, dict)
                    and candidate.get("fingerprint") == compare
                ):
                    count = int(candidate.get("count", 0)) + 1
                    candidate.update(
                        {"count": count, "snapshot": snapshot, "last_seen_at": now}
                    )
                else:
                    candidate = {
                        "fingerprint": compare,
                        "count": 1,
                        "snapshot": snapshot,
                        "first_seen_at": now,
                        "last_seen_at": now,
                    }
                if int(candidate["count"]) >= int(
                    self.config.get("confirmation_count", 2)
                ):
                    changes.append(
                        RouteChange(
                            route_key=key,
                            node=node_map[node_id],
                            target=target_map[target_id],
                            previous=baseline,
                            current=snapshot,
                        )
                    )
                    entry["baseline"] = snapshot
                    entry["candidate"] = None
                    entry["last_change_at"] = now
                    updated["last_change_at"] = now
                else:
                    entry["candidate"] = candidate
            routes[key] = entry
        old_skipped = previous.get("skipped_regions") or {}
        skipped = {
            country: {
                "reason": reason,
                "since": (old_skipped.get(country) or {}).get("since") or now,
                "reminded_at": (old_skipped.get(country) or {}).get("reminded_at"),
            }
            for country, reason in self.skipped_regions.items()
        }
        old_fallback = previous.get("fallback_regions") or {}
        fallback = {
            country: dict(
                note, since=(old_fallback.get(country) or {}).get("since") or now
            )
            for country, note in self.fallback_regions.items()
        }
        # A skipped region's node stays listed (marked) so the status shows it.
        old_nodes = previous.get("nodes") or {}
        for node_id, node in old_nodes.items():
            if not isinstance(node, dict) or node_id in node_map:
                continue
            if node.get("country_code") in skipped:
                node_map[node_id] = dict(node, skipped=True)
            elif (
                node.get("source") == "globalping"
                and node.get("country_code") in self.globalping_failed
            ):
                # Not measured this cycle only; its routes keep their baselines.
                node_map[node_id] = node
        old_subnet = previous.get("subnet_regions") or {}
        subnet = {
            country: dict(
                note, since=(old_subnet.get(country) or {}).get("since") or now
            )
            for country, note in self.subnet_regions.items()
        }
        updated.update(
            {
                "initialized": True,
                "last_check_at": now,
                "last_success_at": now,
                "last_error": None,
                "consecutive_failures": 0,
                "outage_alerted_at": None,
                "outage_reminded_at": None,
                "skipped_regions": skipped,
                "subnet_regions": subnet,
                "fallback_regions": fallback,
                "nodes": node_map,
                "targets": target_map,
                "routes": routes,
                "asn_cache": cache,
                "asn_org_cache": org_cache,
                "last_cycle_stats": {
                    "nodes": len(nodes),
                    "targets": len(targets),
                    "routes": len(snapshots),
                    "requests": self.request_count,
                    "duration_seconds": round(duration, 3),
                    "baseline": first_run,
                    "changes": len(changes),
                },
            }
        )
        self.store.data = updated
        self.store.save()
        return changes

    def _change_messages(
        self, changes: List[RouteChange], targets: List[Dict[str, Any]]
    ) -> List[str]:
        notable = []
        for change in changes:
            if premium_networks(change.previous) or premium_networks(change.current):
                notable.append(change)
            else:
                LOG.info(
                    "Misaka Route Watch change not notified (no premium network) "
                    "route=%s path=%s -> %s",
                    change.route_key,
                    change.previous.get("fingerprint"),
                    change.current.get("fingerprint"),
                )
        if not notable:
            return []
        from .telegram import format_route_changes

        groups: Dict[Tuple[str, str], List[RouteChange]] = {}
        for change in notable:
            groups.setdefault(
                (str(change.node["id"]), str(change.target["operator"])), []
            ).append(change)
        messages = []
        for (_node_id, operator), group in groups.items():
            total = sum(1 for target in targets if target["operator"] == operator)
            messages.append(format_route_changes(group, total))
        return messages

    def _latency_messages(self) -> List[str]:
        """Low-latency alert (user, 2026-12-27): when a route of a watched
        region drops below ``threshold_ms`` for ``confirmation_count``
        measurements in a row, tell it once (the line may have become full
        GIA/CTG without the ASN path showing it); tell again when it is back
        above. HK is already under 100 ms on plain lines, so TW only."""
        config = self.config.get("latency_alert") or {}
        regions = {str(value).upper() for value in config.get("regions") or []}
        if not regions:
            return []
        threshold = float(config.get("threshold_ms", 100))
        confirm = int(config.get("confirmation_count", 2))
        nodes = self.store.data.get("nodes") or {}
        targets = self.store.data.get("targets") or {}
        low: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = []
        back: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = []
        for _key, route in sorted((self.store.data.get("routes") or {}).items()):
            node = nodes.get(str(route.get("node_id"))) or {}
            snapshot = route.get("current") or {}
            if node.get("skipped") or str(node.get("country_code")) not in regions:
                continue
            if route.get("last_success_at") != self.store.data.get("last_success_at"):
                continue  # not measured this cycle
            target = targets.get(str(route.get("target_id"))) or {}
            state = route.setdefault("low_latency", {"count": 0, "alerted_at": None})
            rtt = snapshot.get("destination_rtt_ms")
            if isinstance(rtt, (int, float)) and rtt < threshold:
                state["count"] = int(state.get("count", 0)) + 1
                if state["count"] >= confirm and not state.get("alerted_at"):
                    state["alerted_at"] = utc_now()
                    low.append((node, target, snapshot))
            else:
                if state.get("alerted_at"):
                    back.append((node, target, snapshot))
                state.update({"count": 0, "alerted_at": None})
        self.store.save()
        from .telegram import format_route_latency

        messages = []
        if low:
            messages.append(format_route_latency(low, threshold, confirm, low=True))
        if back:
            messages.append(format_route_latency(back, threshold, confirm, low=False))
        return messages

    def _globalping_outage_messages(self) -> List[str]:
        """A Globalping region no carrier could be measured in for
        ``globalping.outage_alert_hours`` (user, 2027-01-01: single cycles
        without a probe stay quiet): TG once, every alert_repeat_hours
        while it lasts, and once when it is measured again."""
        from .telegram import format_route_globalping_back, format_route_globalping_outage

        config = self.config.get("globalping") or {}
        after = float(config.get("outage_alert_hours", 24)) * 3600
        repeat = float(self.config.get("alert_repeat_hours", 12)) * 3600
        data = self.store.data
        old = data.get("globalping_outage") or {}
        state: Dict[str, Dict[str, Any]] = {}
        messages = []
        now = utc_now()
        for country, error in self.globalping_failed.items():
            entry = dict(old.get(country) or {"since": now})
            entry["last_error"] = error
            if not entry.get("alerted_at"):
                if _age(entry["since"]) >= after:
                    entry["alerted_at"] = now
                    messages.append(format_route_globalping_outage(country, entry))
            elif _age(entry.get("reminded_at") or entry["alerted_at"]) >= repeat:
                entry["reminded_at"] = now
                messages.append(format_route_globalping_outage(country, entry, reminder=True))
            state[country] = entry
        for country, entry in old.items():
            if country not in state and entry.get("alerted_at") and country in self.fallback_regions:
                messages.append(format_route_globalping_back(country, entry))
        data["globalping_outage"] = state
        self.store.save()
        return messages

    def _globalping_regions(self) -> List[str]:
        config = self.config.get("globalping") or {}
        return [str(value).upper() for value in config.get("regions") or []]

    def measure_globalping(
        self,
        country: str,
        targets: List[Dict[str, Any]],
        cache: Dict[str, Any],
        org_cache: Dict[str, Any],
        raw_attempts: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
        """Measure a region the other way round (user, 2026-12-27).

        ping.sx's TW probes stopped running MTR, so a Globalping probe of
        each target's carrier in mainland China traces to Misaka's official
        speedtest IPv4 of the region (去程, CN -> Misaka). The IP is read from
        the Misaka site every cycle like the ping.sx probe IP.
        """
        region = self.region_map.get(country)
        if not isinstance(region, dict):
            raise RouteWatchError("Misaka region API is missing %s" % country)
        levels = [
            str(item.get("label"))[: -len(" (IPv4)")]
            for item in region.get("speedtests") or []
            if isinstance(item, dict) and str(item.get("label") or "").endswith(" (IPv4)")
        ]
        if not levels:
            raise RouteWatchError("Misaka lists no IPv4 speedtest for %s" % country)
        level = max(levels, key=lambda value: self._level_rank({"description": value}))
        officials = [ip for ip in self._speedtest_ipv4s(region, level) if ip]
        node_id = "gp-%s" % country
        old_node = (self.store.data.get("nodes") or {}).get(node_id) or {}
        probes = [
            item
            for item in self.directory.get("probes") or []
            if isinstance(item, dict) and str(item.get("country", "")).upper() == country
        ]
        probe_ips = set()
        for item in probes:
            try:
                probe_ips.add(socket.gethostbyname(str(item.get("test_ipv4") or "")))
            except (OSError, UnicodeError):
                pass
        if old_node.get("test_ipv4") in officials:
            # Same official IP as last time keeps the baselines comparable.
            address = str(old_node["test_ipv4"])
        else:
            # Prefer a speedtest host that is not one of the broken ping.sx probes.
            address = ([ip for ip in officials if ip not in probe_ips] or officials)[0]
        node = {
            "id": node_id,
            "probe_id": None,
            "source": "globalping",
            "direction": "inbound",
            "country_code": country,
            "location": str(
                (probes[0].get("location") if probes else None) or region.get("name") or country
            ),
            "level": level,
            "test_ipv4": address,
            "official_ipv4_all": officials,
            "node_type": "globalping",
            "classification_evidence": "Misaka official speedtest IPv4, traced from Globalping mainland probes",
            "region_id": str(region.get("id") or ""),
        }
        snapshots: Dict[str, Dict[str, Any]] = {}
        errors = []
        spacing = float((self.config.get("globalping") or {}).get("request_spacing_seconds", 5))
        for index, target in enumerate(targets):
            if index:
                time.sleep(spacing)
            key = self.route_key(node, target)
            inbound = {
                "id": target["id"],
                "operator": target["operator"],
                "label": target.get("label"),
                "ip": address,
            }
            try:
                raw = self.measure_globalping_route(node, target)
                raw_attempts[key] = raw
                snapshots[key] = self.enrich_and_normalize(raw, node, inbound, cache, org_cache)
            except RouteWatchError as exc:
                # One carrier without a usable probe this cycle waits for the
                # next one; the others still count (user, 2027-01-01).
                LOG.warning("Misaka Route Watch Globalping %s skipped %s: %s", country, target["id"], exc)
                errors.append("%s: %s" % (target["id"], exc))
        if not snapshots:
            raise RouteWatchError("; ".join(errors) or "no target")
        return node, snapshots

    def measure_globalping_route(
        self, node: Dict[str, Any], target: Dict[str, Any]
    ) -> Dict[str, Any]:
        config = self.config.get("globalping") or {}
        api = str(config.get("api", GLOBALPING_API)).rstrip("/")
        sources = (config.get("sources") or {}).get(target["id"]) or []
        if not sources:
            raise RouteWatchError("no Globalping source for target %s" % target["id"])
        previous = (
            ((self.store.data.get("routes") or {}).get(self.route_key(node, target)) or {}).get(
                "current"
            )
            or {}
        )
        # The same probe as last time when it is still online (Globalping
        # reuses the probes of a measurement ID), else the configured filters.
        choices: List[Any] = []
        if previous.get("report_id"):
            choices.append(str(previous["report_id"]))
        choices.extend([dict(spec, limit=1)] for spec in sources)
        allowed = {int(spec["asn"]) for spec in sources if spec.get("asn")}
        last_error = "no probe"
        for locations in choices:
            self.request_count += 1
            body = {
                "type": "mtr",
                "target": node["test_ipv4"],
                "locations": locations,
                "measurementOptions": {"protocol": "ICMP", "packets": 3},
            }
            try:
                response = self.session.post(
                    api + "/measurements",
                    json=body,
                    timeout=float(self.config.get("directory_timeout_seconds", 20)),
                )
            except requests.RequestException as exc:
                raise RouteWatchError("Globalping request failed (%s)" % type(exc).__name__) from None
            if response.status_code in (400, 404, 422):
                # No such probe online (or an expired measurement ID): next choice.
                last_error = "HTTP %d %s" % (response.status_code, response.text[:120])
                continue
            if response.status_code >= 400:
                raise RouteWatchError(
                    "Globalping HTTP %d: %s" % (response.status_code, response.text[:160])
                )
            measurement_id = str(response.json().get("id") or "")
            if not measurement_id:
                raise RouteWatchError("Globalping returned no measurement ID")
            result = self._globalping_result(api, measurement_id)
            probe = result.get("probe") or {}
            if allowed and int(probe.get("asn") or 0) not in allowed:
                last_error = "probe AS%s is not the target's carrier" % probe.get("asn")
                continue
            body_result = result.get("result") or {}
            if body_result.get("status") != "finished":
                # A reused measurement ID is accepted (202) even when its probe
                # went offline; the result then says "offline": next choice
                # (12-28..29 the three reused probes went offline one by one).
                last_error = "MTR %s from AS%s %s" % (
                    body_result.get("status"), probe.get("asn"), probe.get("city"),
                )
                continue
            raw_hops = []
            for position, hop in enumerate(body_result.get("hops") or [], 1):
                raw_hops.append(
                    {
                        "hop": position,
                        "ip": hop.get("resolvedAddress"),
                        "ptr": hop.get("resolvedHostname"),
                        "location": None,
                        "samples": [
                            item.get("rtt")
                            for item in hop.get("timings") or []
                            if isinstance(item, dict)
                        ],
                        "gp_asn": [int(value) for value in hop.get("asn") or [] if str(value).isdigit()],
                    }
                )
            if not any(hop.get("ip") == node["test_ipv4"] for hop in raw_hops):
                # 12-30 Guilin: one probe's trace stopped short; try the next.
                last_error = "MTR from AS%s %s did not reach %s" % (
                    probe.get("asn"), probe.get("city"), node["test_ipv4"],
                )
                continue
            label = "AS%s %s %s" % (probe.get("asn"), probe.get("network") or "", probe.get("city") or "")
            return {
                "report_id": measurement_id,
                "created_at": utc_now(),
                "source_probe_id": "globalping:%s:%s:%s"
                % (probe.get("asn"), probe.get("city"), probe.get("network")),
                "source_label": " ".join(label.split()),
                "destination": node["test_ipv4"],
                "raw_hops": raw_hops,
                "destination_reached": True,
            }
        raise RouteWatchError(
            "no Globalping %s probe for %s (%s)" % (target["operator"], target["id"], last_error)
        )

    def _globalping_result(self, api: str, measurement_id: str) -> Dict[str, Any]:
        config = self.config.get("globalping") or {}
        poll = max(3.0, float(config.get("poll_seconds", 4)))
        deadline = time.monotonic() + float(self.config.get("measurement_timeout_seconds", 120))
        while time.monotonic() < deadline:
            time.sleep(poll)
            try:
                response = self.session.get(
                    "%s/measurements/%s" % (api, measurement_id),
                    timeout=float(self.config.get("directory_timeout_seconds", 20)),
                )
            except requests.RequestException as exc:
                raise RouteWatchError("Globalping request failed (%s)" % type(exc).__name__) from None
            if response.status_code >= 400:
                raise RouteWatchError("Globalping HTTP %d for the result" % response.status_code)
            value = response.json()
            if value.get("status") == "in-progress":
                continue
            results = value.get("results") or []
            if len(results) != 1:
                raise RouteWatchError("Globalping returned %d results" % len(results))
            return results[0]
        raise RouteWatchError("Globalping MTR did not finish in time")

    def _globalping_asn(
        self,
        address: str,
        gp_asns: List[int],
        cache: Dict[str, Any],
        org_cache: Dict[str, Any],
    ) -> Optional[Dict[str, str]]:
        if ipaddress.ip_address(address) in CN2_BACKBONE:
            return {"asn": "AS4809", "asn_number": "4809", "asn_org": "CN2 (59.43/16)", "prefix": str(CN2_BACKBONE)}
        try:
            value = self.asn_resolver.enrich(address, cache, org_cache)
        except RouteWatchError:
            value = None
        if value or not gp_asns:
            return value
        # Cymru has no origin (unannounced hop): Globalping's own ASN.
        return {"asn": "AS%d" % gp_asns[0], "asn_number": str(gp_asns[0]), "asn_org": "", "prefix": ""}

    @staticmethod
    def route_key(node: Dict[str, Any], target: Dict[str, Any]) -> str:
        return "%s:%s" % (node["id"], target["id"])

    def _get_json(self, url: str) -> Any:
        self.request_count += 1
        try:
            response = self.session.get(
                url, timeout=float(self.config.get("directory_timeout_seconds", 20))
            )
        except requests.RequestException as exc:
            raise RouteWatchError(
                "Route Watch request failed (%s)" % type(exc).__name__
            ) from None
        if response.status_code >= 400:
            raise RouteWatchError("Route Watch HTTP %d for %s" % (response.status_code, url))
        try:
            return response.json()
        except ValueError:
            raise RouteWatchError("Route Watch returned invalid JSON for %s" % url) from None


class RouteWatchScheduler:
    def __init__(self, watcher: MisakaRouteWatcher, config: Dict[str, Any]):
        self.watcher = watcher
        self.config = config
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.run_forever,
            name="misaka-route-watch",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def run_forever(self) -> None:
        delay = 0.0
        while not self._stop.wait(delay):
            ok = self.watcher.run_cycle()
            interval = max(60, int(self.config.get("interval_seconds", 7200)))
            failures = int(self.watcher.store.data.get("consecutive_failures", 0))
            if ok:
                delay = float(interval)
            else:
                maximum = max(interval, int(self.config.get("max_backoff_seconds", 7200)))
                delay = float(min(maximum, interval * (2 ** min(max(0, failures - 1), 4))))


def normalized_asn_path(hops: Iterable[Dict[str, Any]]) -> List[str]:
    result = []
    for hop in hops:
        asn = hop.get("asn")
        if not isinstance(asn, str) or not asn.startswith("AS"):
            continue
        if not result or result[-1] != asn:
            result.append(asn)
    return result


def premium_networks(snapshot: Dict[str, Any]) -> List[str]:
    path = snapshot.get("normalized_asn_path") if isinstance(snapshot, dict) else None
    values = set(path) if isinstance(path, list) else set()
    labels = [label for asn, label in PREMIUM_NETWORKS.items() if asn in values]
    if "CN2" in labels and str(snapshot.get("source_probe_id") or "").startswith("globalping:"):
        # 去程 only: GT vs GIA (user, 2027-01-01); "CN2" = could not tell.
        labels[labels.index("CN2")] = _cn2_kind(snapshot) or "CN2"
    return labels


def _cn2_kind(snapshot: Dict[str, Any]) -> Optional[str]:
    """CN2 on a Globalping 去程 (user, 2027-01-01: full GIA is premium,
    half CN2 is not). From a mainland 163 probe, the 163 backbone
    (202.97/16) before the first 59.43 hop is CN2 GT (半程); straight from
    the province into 59.43 is CN2 GIA (全程). A silent hop right before
    59.43 can hide a 202.97 hop (12-31 Dongguan), so that is None."""
    hops = snapshot.get("raw_hops") or []
    first = next(
        (
            index
            for index, hop in enumerate(hops)
            if _in_network(hop.get("ip"), CN2_BACKBONE)
        ),
        None,
    )
    if first is None:
        return None
    before = hops[:first]
    if any(_in_network(hop.get("ip"), CHINANET_BACKBONE) for hop in before):
        return "CN2 GT"
    gap = []
    for hop in reversed(before):
        if hop.get("ip") and _public_ipv4(str(hop["ip"])):
            break
        gap.append(hop)
    if any(not hop.get("ip") for hop in gap) or len(gap) == len(before):
        return None
    return "CN2 GIA"


def _premium_keys(current: Dict[str, Any], baseline: Dict[str, Any]) -> Tuple[str, str]:
    """Premium-line sets of a Globalping route; an undecided CN2 takes the
    other side's GT/GIA reading, so a silent hop is never a change."""
    values = [premium_networks(current), premium_networks(baseline)]
    for side, other in ((0, 1), (1, 0)):
        known = [item for item in values[other] if item in ("CN2 GT", "CN2 GIA")]
        if known:
            values[side] = [known[0] if item == "CN2" else item for item in values[side]]
    return "premium:" + ",".join(values[0]), "premium:" + ",".join(values[1])


def _in_network(value: Any, network: Any) -> bool:
    try:
        return ipaddress.ip_address(str(value)) in network
    except ValueError:
        return False


def route_features(path: Iterable[str]) -> List[str]:
    values = set(path)
    mapping = list(PREMIUM_NETWORKS.items()) + [
        ("AS58453", "CMI"),
        ("AS4134", "China Telecom"),
        ("AS4837", "China Unicom"),
        ("AS4808", "China Unicom"),
        ("AS9808", "China Mobile"),
        ("AS56040", "China Mobile"),
        ("AS2914", "NTT"),
        ("AS3491", "PCCW"),
        ("AS174", "Cogent"),
        ("AS1299", "Arelion"),
        ("AS3257", "GTT"),
        ("AS917", "Misaka"),
    ]
    result = []
    for asn, feature in mapping:
        if asn in values and feature not in result:
            result.append(feature)
    return result


def _url_address(value: str) -> Optional[str]:
    try:
        return urlparse(value).hostname
    except ValueError:
        return None


def _public_ipv4(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.version == 4 and address.is_global


def _age(stamp: Optional[str]) -> float:
    """Seconds since an ISO UTC stamp; 0 when unknown."""
    if not stamp:
        return 0.0
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - then).total_seconds()
