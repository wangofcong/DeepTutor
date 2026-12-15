"""WeRead browser-assisted QR login and HTTP session management.

Login is a *browser-assisted* flow (``login_mode=browser_qr``): a Playwright
Chromium context is launched with a persistent profile under the owner-private
secrets dir; the user scans the QR with their WeChat app; the manager polls the
login status until ``/api/userInfo`` answers 200, then persists the cookies so
read-only endpoints can be replayed over a plain ``httpx`` client
(``session_mode=http_session``).

Security invariants (docs/微信读书/微信读书集成设计.md §6.3, §13.1):

* credentials / profile live in ``get_owner_secrets_dir()/weread/<account_id>/``
  with 0700 perms and are never returned by any API or logged;
* ``POST /web/book/read`` is a progress *write* and must never be replayed;
* logout deletes the profile and cookies.

Playwright is imported lazily so the rest of the module works without it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import logging
from typing import Any
from urllib.parse import urlsplit

from deeptutor.multi_user.paths import get_owner_secrets_dir

logger = logging.getLogger(__name__)

# Endpoints that may be replayed over the HTTP session (read-only). Progress
# writes are excluded forever.
READONLY_ENDPOINTS = (
    "/web/shelf",
    "/web/book/outline",
    "/web/book/bookmarklist",
    "/web/book/underlines",
    "/web/book/readInfo",
    "/web/review/list",
    "/web/book/readinfo",
)

# Progress write — never call, never replay.
NEVER_REPLAY_ENDPOINTS = ("/web/book/read",)

WEREAD_BASE = "https://weread.qq.com"
# The site no longer serves ``/web/login`` (it 404s). The landing page is the
# entry point and the "登录" header link opens the QR modal in place.
LOGIN_URL = WEREAD_BASE

_PROXY_ENV_KEYS = (
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
)


def _configured_proxy() -> str:
    """The ``browser_proxy`` runtime setting, if the operator set one."""
    try:
        from deeptutor.weread.settings import load_settings

        value = load_settings(create_if_missing=False).get("browser_proxy")
    except Exception:  # pragma: no cover - settings must never break login
        logger.debug("could not read the WeRead browser proxy setting", exc_info=True)
        return ""
    return str(value or "").strip()


def _proxy_url() -> str | None:
    """Resolve the outbound proxy shared by the browser and the replay client.

    Priority: the explicit ``browser_proxy`` setting (editable from the WeRead
    settings UI, no restart needed), then the standard proxy environment.
    """
    raw = _configured_proxy()
    if not raw:
        raw = next((os.environ[key] for key in _PROXY_ENV_KEYS if os.environ.get(key)), "")
    raw = raw.strip()
    if not raw:
        return None
    # Accept ``127.0.0.1:7897`` as well as a full URL.
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    if not parts.scheme or not parts.hostname:
        logger.warning("ignoring invalid WeRead browser proxy: %r", raw)
        return None
    return raw


def _proxy_settings() -> dict[str, str] | None:
    """Playwright ``proxy`` options for the QR login browser.

    Chromium ignores the ``http_proxy``/``https_proxy`` environment variables on
    Linux, so a backend behind a local proxy (Clash etc.) would otherwise fail
    with ``net::ERR_CONNECTION_CLOSED`` while ``httpx`` calls succeed. Passing
    the resolved proxy explicitly keeps the browser and the HTTP replay on one
    network path.
    """
    raw = _proxy_url()
    if not raw:
        return None
    parts = urlsplit(raw)
    default_port = {"http": 80, "https": 443, "socks5": 1080, "socks4": 1080}.get(
        parts.scheme, 80
    )
    proxy = {
        "server": f"{parts.scheme}://{parts.hostname}:{parts.port or default_port}",
    }
    if parts.username:
        proxy["username"] = parts.username
    if parts.password:
        proxy["password"] = parts.password
    return proxy


def account_dir(account_id: str) -> Path:
    """Owner-private directory for one WeRead account's profile + cookies."""
    root = get_owner_secrets_dir() / "weread" / account_id
    root.mkdir(parents=True, exist_ok=True)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


class WereadLoginError(RuntimeError):
    pass


def extract_user_info(payload: Any) -> dict[str, Any]:
    """Return the user object from a ``/api/userInfo`` payload.

    WeRead returns the user fields at the top level (``name``, ``userVid``,
    …); older responses wrapped them under ``{"user": {...}}``. Accept both so
    a logged-in session is never mistaken for a pending scan.
    """
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("user")
    if isinstance(nested, dict) and nested:
        return nested
    if payload.get("name") or payload.get("nickName") or payload.get("userVid"):
        return payload
    return {}


class BrowserSessionManager:
    """Owns the persistent Chromium profile and the cookie jar for one account.

    ``start()`` launches the browser context lazily; ``qr_image_png()`` captures
    the QR page; ``poll_login()`` waits for the user to scan; ``http_client()``
    replays read-only requests over httpx with the saved cookies.
    """

    def __init__(self, account_id: str, *, profile_dir: Path | None = None):
        self.account_id = account_id
        self.base_dir = profile_dir or account_dir(account_id)
        self.profile_dir = self.base_dir / "profile"
        self.cookies_path = self.base_dir / "cookies.json"
        self._pw = None
        self._context = None
        self._page = None

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Launch a persistent Chromium context (visible, for the QR scan)."""
        if self._context is not None:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover - playwright is optional
            raise WereadLoginError(
                "Playwright is not installed; install the weread module requirements, "
                "then run `python -m playwright install chromium`."
            ) from exc
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        try:
            options: dict[str, Any] = {
                "headless": True,
                "viewport": {"width": 1280, "height": 900},
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            proxy = _proxy_settings()
            if proxy:
                options["proxy"] = proxy
            self._context = await self._pw.chromium.launch_persistent_context(
                str(self.profile_dir), **options
            )
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
            detail = str(exc).lower()
            if "executable doesn't exist" in detail or "playwright install" in detail:
                raise WereadLoginError(
                    "Playwright Chromium is not installed; run "
                    "`python -m playwright install chromium`."
                ) from exc
            raise WereadLoginError(f"Failed to launch Chromium: {exc}") from exc
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()

    async def stop(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None

    # -- QR login flow -------------------------------------------------------

    async def open_login(self) -> dict[str, Any]:
        """Open the WeRead landing page and the in-place QR login modal."""
        await self.start()
        page = self._page
        try:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            # The landing page renders the header/login entry asynchronously.
            await page.wait_for_timeout(1000)
        except Exception as exc:
            raise WereadLoginError(f"Failed to open WeRead login page: {exc}") from exc
        # A persistent profile may already hold a signed-in session; never show
        # the logged-in homepage as if it were a QR code.
        user_info = await self._check_user_info()
        if user_info:
            await self._save_cookies()
            return {
                "status": "confirmed",
                "qr": None,
                "login_url": LOGIN_URL,
                "user_info": user_info,
            }
        qr = await self._open_qr_modal()
        return {"status": "waiting", "qr": qr, "login_url": LOGIN_URL}

    async def _open_qr_modal(self) -> str | None:
        """Click the header "登录" link and return the QR data-URL.

        The QR lives in ``img.wr_login_modal_qr_img`` as a ``data:image/png``
        URL, so no browser screenshot is needed. If the site changes that
        selector, ``_capture_qr`` falls back to an element screenshot.
        """
        page = self._page
        if page is None:
            return None
        qr_image = page.locator("img.wr_login_modal_qr_img")
        if await qr_image.count() == 0:
            login_link = page.locator(
                "a.wr_index_page_top_section_header_action_link", has_text="登录"
            )
            try:
                if await login_link.count():
                    await login_link.first.click(timeout=5000)
                else:
                    await page.get_by_text("登录", exact=True).first.click(timeout=5000)
            except Exception:
                # Already signed in (no login entry) or the entry moved; the
                # status poll still confirms a live session, so fall through.
                logger.debug("could not click the WeRead login entry", exc_info=True)
        try:
            await qr_image.first.wait_for(state="visible", timeout=10000)
            src = await qr_image.first.get_attribute("src")
            if src and src.startswith("data:image"):
                return src
        except Exception:
            logger.debug("could not read the WeRead QR image", exc_info=True)
        return await self._capture_qr()

    async def _capture_qr(self) -> str | None:
        """Fallback: return a data-URL PNG of the QR modal wrapper only."""
        page = self._page
        if page is None:
            return None
        try:
            import base64

            wrapper = page.locator(".wr_login_modal_qr_wrapper_container")
            if await wrapper.count() == 0:
                return None
            png = await wrapper.first.screenshot(type="png")
            return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        except Exception:
            logger.debug("could not capture QR image", exc_info=True)
            return None

    async def poll_login(self, *, timeout_seconds: float = 180.0) -> dict[str, Any]:
        """Poll until the account is signed in or the flow fails.

        Returns one of ``waiting / scanned / confirming / confirmed / expired /
        error``. On ``confirmed`` the cookie jar is saved for the http session.
        """
        import time

        page = self._page
        deadline = time.monotonic() + timeout_seconds
        last_state = "waiting"
        while time.monotonic() < deadline:
            user_info = await self._check_user_info()
            if user_info:
                await self._save_cookies()
                return {"status": "confirmed", "user_info": user_info}
            state = await self._read_login_state()
            if state and state != last_state:
                last_state = state
            await page.wait_for_timeout(1500) if page else None
        return {"status": "expired", "last_state": last_state}

    async def check_once(self) -> dict[str, Any]:
        """One non-blocking status check: ``waiting`` or ``confirmed``.

        Returns ``confirmed`` (and persists the cookie jar) as soon as
        ``/api/userInfo`` answers with a user; otherwise ``waiting``. Callers
        (the HTTP QR-poll endpoint) re-check on their own cadence instead of
        holding a long poll.
        """
        user_info = await self._check_user_info()
        if user_info:
            await self._save_cookies()
            return {"status": "confirmed", "user_info": user_info}
        return {"status": "waiting"}

    async def _read_login_state(self) -> str:
        """Best-effort QR page state (waiting / scanned / confirming)."""
        page = self._page
        if page is None:
            return "waiting"
        try:
            url = page.url
            if "login" not in url and "weread.qq.com" in url:
                # Redirected away from login usually means signed in.
                info = await self._check_user_info()
                return "confirming" if info else "waiting"
        except Exception:
            pass
        return "waiting"

    async def _check_user_info(self) -> dict[str, Any] | None:
        """Query ``/api/userInfo`` and return the payload, or None when unsigned."""
        try:
            from playwright.async_api import TimeoutError as _TimeoutError
        except ImportError:
            _TimeoutError = Exception
        page = self._page
        if page is None:
            return None
        try:
            response = await page.request.get(
                f"{WEREAD_BASE}/api/userInfo", timeout=10000
            )
            if response.status == 200:
                payload = await response.json()
                if extract_user_info(payload):
                    return payload
        except Exception:
            logger.debug("userInfo poll failed", exc_info=True)
        return None

    # -- http session -----------------------------------------------------

    async def _save_cookies(self) -> None:
        if self._context is None:
            return
        cookies = await self._context.cookies()
        self.cookies_path.parent.mkdir(parents=True, exist_ok=True)
        self.cookies_path.write_text(json.dumps(cookies), encoding="utf-8")
        try:
            self.cookies_path.chmod(0o600)
        except OSError:
            pass

    def has_saved_session(self) -> bool:
        return self.cookies_path.exists()

    def _load_cookies(self) -> list[dict[str, Any]]:
        if not self.cookies_path.exists():
            return []
        try:
            return json.loads(self.cookies_path.read_text(encoding="utf-8"))
        except Exception:
            return []

    async def http_client(self) -> Any:
        """An ``httpx.AsyncClient`` that replays the saved read-only session."""
        import httpx

        cookies = {c["name"]: c["value"] for c in self._load_cookies() if c.get("domain")}
        proxy = _proxy_url()
        # ``httpx`` needs the socks extra for socks proxies; the login browser
        # supports them directly, so only hand HTTP(S) URLs to the replay client.
        if proxy and not proxy.lower().startswith(("http://", "https://")):
            proxy = None
        client = httpx.AsyncClient(
            base_url=WEREAD_BASE,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                ),
                "Referer": WEREAD_BASE,
            },
            cookies=cookies,
            proxy=proxy,
            follow_redirects=True,
            timeout=20.0,
        )
        return client

    # -- logout -----------------------------------------------------------

    async def logout(self) -> None:
        """Close the browser and delete the profile + cookie jar."""
        await self.stop()
        import shutil

        if self.profile_dir.exists():
            shutil.rmtree(self.profile_dir, ignore_errors=True)
        if self.cookies_path.exists():
            self.cookies_path.unlink(missing_ok=True)


__all__ = [
    "BrowserSessionManager",
    "NEVER_REPLAY_ENDPOINTS",
    "READONLY_ENDPOINTS",
    "WEREAD_BASE",
    "account_dir",
    "extract_user_info",
]
