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
from pathlib import Path
import logging
from typing import Any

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
LOGIN_URL = f"{WEREAD_BASE}/web/login"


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
                "Playwright is not installed; run `python scripts/install_extras.py dev` "
                "or install the weread module requirements."
            ) from exc
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        try:
            self._context = await self._pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=True,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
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
        """Navigate to the WeRead login page; returns status + QR info."""
        await self.start()
        page = self._page
        try:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            # WeRead redirects signed-in users; give the QR a moment.
            await page.wait_for_timeout(1500)
        except Exception as exc:
            raise WereadLoginError(f"Failed to open WeRead login page: {exc}") from exc
        qr = await self._capture_qr()
        return {"status": "waiting", "qr": qr, "login_url": LOGIN_URL}

    async def _capture_qr(self) -> str | None:
        """Return a data-URL PNG of the QR area, or None if not available."""
        page = self._page
        if page is None:
            return None
        try:
            import base64

            png = await page.screenshot(type="png")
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
                if isinstance(payload, dict) and payload.get("user"):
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
]
