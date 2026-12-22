"""Camoufox (a Firefox build that hides automation) for the BOIL buyers'
``order_mode: camoufox`` (user, 2026-12-15: account C, and every account
added later; A and B stay as they are).

Same shape as ``fac_autobuy.ChromeSession`` (``start``, ``stop``,
``running``, ``page``), so the buyer drives either one the same way.

One fixed identity per account: Camoufox draws a new fingerprint (OS, screen,
fonts, user agent ...) at each launch, but Cloudflare's cf_clearance is tied
to the user agent, and one account should look like one device. So the
launch options are drawn once and saved (``identity_file``, 0600); every later
start of that account (the clearance browser and the buy browser alike)
reuses them, only the proxy changes with the exit.

Camoufox and its Playwright live in their own venv (.venv-fox: camoufox
0.5.9 wants Playwright 1.62, the Chromium buyers stay on 1.60), and the
browser itself under ``XDG_CACHE_HOME``/camoufox (see deploy/boil-autobuy-c.service).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

LOG = logging.getLogger("boil_autobuy")


def _own_env(identity: Dict[str, Any]) -> Dict[str, Any]:
    """Only Camoufox's own variables are kept: launch_options() copies the
    whole environment of the moment (the display, its X auth file, the bot
    token ...), which must come from the process at each start instead."""
    out = dict(identity)
    out["env"] = {key: value for key, value in (identity.get("env") or {}).items()
                  if key.startswith("CAMOU_") or key == "FONTCONFIG_FILE"}
    return out


def _save(path: Path, identity: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(identity), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def new_identity(os_name: str, locale: str, timezone: str) -> Dict[str, Any]:
    """Launch options for a new identity (drawn once per account)."""
    from camoufox import DefaultAddons
    from camoufox.utils import launch_options

    options = launch_options(
        os=os_name,
        locale=locale,
        config={"timezone": timezone},
        humanize=True,
        block_webrtc=True,
        disable_coop=True,
        # Names resolve at the exit: the PQS key only lets cloud.boil.network
        # and challenges.cloudflare.com through, by name.
        firefox_user_prefs={"network.proxy.socks_remote_dns": True},
        exclude_addons=[DefaultAddons.UBO],
        i_know_what_im_doing=True,
        headless=False,  # headed on the service's xvfb display
    )
    return _own_env(json.loads(json.dumps(options, default=str)))


def load_identity(path: Path, os_name: str, locale: str, timezone: str) -> Dict[str, Any]:
    try:
        identity = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        identity = None
    if identity is not None:
        own = _own_env(identity)
        if own != identity:  # saved by the first version, with the whole environment
            _save(path, own)
            LOG.info("Camoufox identity %s: other environment variables dropped", path)
        return own
    identity = new_identity(os_name, locale, timezone)
    _save(path, identity)
    LOG.info("new Camoufox identity saved to %s", path)
    return identity


def _config(identity: Dict[str, Any]) -> Dict[str, Any]:
    """The identity's Camoufox config (split over CAMOU_CONFIG_1, _2 ...)."""
    env = identity.get("env") or {}
    raw = "".join(str(env[key]) for key in sorted(
        (k for k in env if k.startswith("CAMOU_CONFIG_")), key=lambda k: int(k.rsplit("_", 1)[1])))
    try:
        return dict(json.loads(raw))
    except (ValueError, TypeError):
        return {}


def with_config(identity: Dict[str, Any], **values: Any) -> Dict[str, Any]:
    """A copy of ``identity`` with these config keys set (same fingerprint)."""
    config = _config(identity)
    config.update(values)
    raw = json.dumps(config, separators=(",", ":"))
    env = {k: v for k, v in (identity.get("env") or {}).items() if not k.startswith("CAMOU_CONFIG_")}
    for i in range(0, len(raw), 32767):  # Camoufox's own chunk size on Linux
        env["CAMOU_CONFIG_%d" % (i // 32767 + 1)] = raw[i:i + 32767]
    return dict(identity, env=env)


def user_agent(identity: Dict[str, Any]) -> str:
    """The user agent the identity sends."""
    return str(_config(identity).get("navigator.userAgent") or "")


class FoxSession:
    """A Camoufox with a persistent profile on the current DISPLAY."""

    def __init__(self, profile_dir: str, identity_file: str, proxy: str = "",
                 os_name: str = "windows", locale: str = "zh-TW", timezone: str = "Asia/Taipei",
                 humanize_seconds: float = 0.0, playwright: Any = None):
        self.profile_dir = Path(profile_dir)
        self.identity_file = Path(identity_file)
        self.proxy = proxy
        self.os_name, self.locale, self.timezone = os_name, locale, timezone
        # Longest human-like mouse movement before a click (Camoufox's default 1.5 s).
        self.humanize_seconds = humanize_seconds
        # One Playwright per thread: two browsers driven from one thread share
        # one (``playwright``, started and stopped by its owner).
        self._shared = playwright
        self._playwright: Any = None
        self.context: Any = None
        self.page: Any = None
        self.browser = None  # (ChromeSession has one; the buyer only uses it for Chromium)

    @property
    def running(self) -> bool:
        try:
            return self.page is not None and not self.page.is_closed()
        except Exception:
            return False

    def start(self) -> None:
        if self.running:
            return
        self.stop()
        from camoufox.sync_api import NewBrowser
        from playwright.sync_api import sync_playwright

        self.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        options = dict(load_identity(self.identity_file, self.os_name, self.locale, self.timezone))
        if self.humanize_seconds > 0:
            options = with_config(options, **{"humanize": True, "humanize:maxTime": float(self.humanize_seconds)})
        options["env"] = {**os.environ, **options["env"]}  # this process's display, X auth ...
        options["user_data_dir"] = str(self.profile_dir.resolve())
        if self.proxy:
            options["proxy"] = {"server": self.proxy}
        LOG.info("starting Camoufox (profile %s)", self.profile_dir)
        started = time.monotonic()
        self._playwright = self._shared or sync_playwright().start()
        try:
            self.context = NewBrowser(self._playwright, from_options=options, persistent_context=True, headless=False)
            pages = self.context.pages
            self.page = pages[0] if pages else self.context.new_page()
            for extra in pages[1:]:
                try:
                    extra.close()
                except Exception:
                    pass
        except BaseException:
            self.stop()
            raise
        self.page.set_default_timeout(30000)
        self.page.on("dialog", lambda dialog: dialog.accept())
        LOG.info("Camoufox up in %.1fs", time.monotonic() - started)

    def stop(self) -> None:
        if self.context is not None:
            try:
                self.context.close()  # flushes the profile's cookies
            except Exception:
                pass
        if self._playwright is not None and self._shared is None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._playwright = self.context = self.page = None


VERIFY_BUTTON = re.compile(r"verify you are human|確認您是真人|确认您是真人|驗證您是人類|验证您是人类", re.I)


def _turnstile_box(page: Any) -> Optional[Dict[str, float]]:
    frame = next((f for f in page.frames if "challenges.cloudflare.com" in (f.url or "")), None)
    if frame is None:
        return None
    try:
        box = frame.frame_element().bounding_box()
    except Exception:
        return None
    return box if box and box["width"] >= 20 else None


def _verify_button_box(page: Any) -> Optional[Dict[str, float]]:
    """Cloudflare's plain "Verify you are human" button, shown on the check
    page instead of the box (dmit.io 2026-12-22 12:31: never clicked, 92 s lost)."""
    try:
        button = page.get_by_role("button", name=VERIFY_BUTTON).first
        return button.bounding_box(timeout=1000) if button.count() else None
    except Exception:
        return None


def click_turnstile(page: Any, move: bool = False, button: bool = False) -> bool:
    """Click Cloudflare's Turnstile box if one is on the page (Camoufox, like
    the FAC buyer's Chromium since 2026-12-07, sometimes has to tick it).
    ``move``: glide the mouse there first, as the FAC buyer does (plain
    Chromium; Camoufox moves it like a person by itself). ``button``: with no
    box, click the check page's "Verify you are human" button instead (DMIT).
    True if clicked."""
    box = _turnstile_box(page)
    what = "Turnstile box"
    if box is not None:
        x, y = box["x"] + 30, box["y"] + box["height"] / 2
    elif button and (box := _verify_button_box(page)) is not None:
        what = "\"Verify you are human\" button"
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    else:
        return False
    if move:
        page.mouse.move(x - 120, y - 60)
        page.mouse.move(x, y, steps=12)
        time.sleep(0.3)
    page.mouse.click(x, y)
    LOG.info("clicked the %s", what)
    return True


class TurnstileClicker:
    """While a challenge page stays up: a click after ``first`` s, then at
    most every ``every`` s, ``limit`` clicks in all."""

    def __init__(self, first: float = 4.0, every: float = 10.0, limit: int = 3, move: bool = False,
                 button: bool = False):
        self.started = time.monotonic()
        self.first, self.every, self.limit, self.move, self.button = first, every, limit, move, button
        self.clicks = 0
        self.last: Optional[float] = None

    def maybe(self, page: Any) -> None:
        now = time.monotonic()
        if self.clicks >= self.limit or now - self.started < self.first:
            return
        if self.last is not None and now - self.last < self.every:
            return
        try:
            if click_turnstile(page, self.move, self.button):
                self.clicks += 1
                self.last = now
        except Exception:
            LOG.debug("Turnstile click failed", exc_info=True)
