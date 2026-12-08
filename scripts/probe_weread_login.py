#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Probe a real WeRead web session without leaking credentials.

This script answers the two questions the design document leaves open:

1. After a real QR login, can the browser session read the shelf, a book,
   and a chapter?
2. Can the same complete cookie jar be replayed from a clean ``httpx``
   client, or does the integration need a persistent browser session?

It runs entirely on the user's machine.  A headed Chromium window opens on
weread.qq.com, the user scans the WeChat OAuth QR code, then navigates to the
shelf, opens one book and reads one chapter.  The script records only API
paths, status codes, top-level JSON key names and response-body sizes/hashes.
When the official reader page is open it also reports rendered-text counts
(characters, block counts, tag/class names), never the text itself.  It never
prints cookie values, response bodies, book text or user identifiers.

Install the probe-only dependencies in the same environment used to run it:

    python -m pip install playwright httpx
    python -m playwright install chromium

Usage:

    python scripts/probe_weread_login.py
    python scripts/probe_weread_login.py --browser chrome
    python scripts/probe_weread_login.py --report /tmp/weread-probe.json
    python scripts/probe_weread_login.py --verbose

The temporary browser profile is deleted on exit.  Do not run this against a
shared or unattended server, and never paste the cookie jar into chat, an
issue, or the repository.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

try:
    import httpx
except ImportError:  # pragma: no cover - handled with a clear message below
    httpx = None  # type: ignore[assignment]

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover - handled with a clear message below
    async_playwright = None  # type: ignore[assignment]


WEREAD_ORIGIN = "https://weread.qq.com"
USERINFO_URL = f"{WEREAD_ORIGIN}/api/userInfo"
MAX_BODY_BYTES = 2_000_000
MAX_DUMP_BYTES = 5_000_000
AUTH_COOKIE_NAMES = {"wr_skey", "wr_rt"}
MUTATION_HINTS = (
    "login",
    "logout",
    "auth/",
    "pay",
    "purchase",
    "buy",
    "order",
    "delete",
    "remove",
    "update",
    "save",
    "add",
    "share",
    "comment",
    "like",
    "follow",
    "upload",
    "submit",
    "dismiss",
    "sync",
)
READ_POST_HINTS = (
    "info",
    "list",
    "get",
    "read",
    "chapter",
    "shelf",
    "notes",
    "search",
    "detail",
)
SKIP_REPLAY_HEADERS = {
    "cookie",
    "authorization",
    "proxy-authorization",
    "host",
    "content-length",
    "connection",
    "accept-encoding",
}


@dataclass
class CapturedCall:
    method: str
    url: str
    status: int
    content_type: str
    resource_type: str
    json_keys: list[str] = field(default_factory=list)
    request_headers: dict[str, str] = field(default_factory=dict)
    post_data: str | None = None
    request_content_type: str = ""
    body_size: int | None = None
    post_body: bytes | None = None
    post_size: int | None = None
    body_sha256: str | None = None
    dump_path: str | None = None


def _safe_path(url: str) -> str:
    """Return a shareable path with opaque path ids replaced."""
    path = urlsplit(url).path
    segments = [segment for segment in path.split("/") if segment]
    safe: list[str] = []
    for segment in segments:
        if segment.isdigit() or (len(segment) >= 12 and any(ch.isdigit() for ch in segment)):
            safe.append("<id>")
        else:
            safe.append(segment)
    return "/" + "/".join(safe)


def _query_keys(url: str) -> list[str]:
    return sorted({key for key, _value in parse_qsl(urlsplit(url).query, keep_blank_values=True)})


def _json_keys(data: Any) -> list[str]:
    if isinstance(data, dict):
        return sorted(str(key) for key in data)[:40]
    if isinstance(data, list):
        return ["<list>"]
    return []


def _json_keys_from_bytes(body: bytes, content_type: str) -> list[str]:
    if "json" not in content_type.lower():
        return []
    if len(body) > MAX_BODY_BYTES:
        return ["<body-too-large>"]
    try:
        return _json_keys(json.loads(body.decode("utf-8", errors="replace")))
    except Exception:
        return []


def _schema_matches(
    browser_keys: list[str],
    replay_keys: list[str],
    browser_content_type: str,
    replay_content_type: str,
) -> bool:
    browser_main = browser_content_type.split(";")[0].strip().lower()
    replay_main = replay_content_type.split(";")[0].strip().lower()
    if browser_main and replay_main and browser_main != replay_main:
        # JSON variants are compatible; an HTML 200 is not a data endpoint.
        if not ("json" in browser_main and "json" in replay_main):
            return False
    if "json" in browser_content_type.lower() and "json" not in replay_content_type.lower():
        return False
    if browser_keys == ["<body-too-large>"] or replay_keys == ["<body-too-large>"]:
        return True
    if browser_keys and not replay_keys:
        return False
    if browser_keys and replay_keys and set(browser_keys) != set(replay_keys):
        return False
    return True


def _setdefault_header(headers: dict[str, str], name: str, value: str) -> None:
    if not any(existing.lower() == name.lower() for existing in headers):
        headers[name] = value


def _replay_headers(call: CapturedCall, user_agent: str) -> dict[str, str]:
    headers = {
        key: value
        for key, value in call.request_headers.items()
        if key.lower() not in SKIP_REPLAY_HEADERS and key.lower() != "user-agent"
    }
    # Playwright reports lowercase header names; replace the UA instead of
    # leaving both ``user-agent`` and ``User-Agent`` for httpx to merge.
    headers["User-Agent"] = user_agent
    _setdefault_header(headers, "Accept", "application/json, text/plain, */*")
    _setdefault_header(headers, "Referer", f"{WEREAD_ORIGIN}/")
    _setdefault_header(headers, "Origin", WEREAD_ORIGIN)
    if (call.post_body or call.post_data) and call.method.upper() != "GET":
        _setdefault_header(
            headers,
            "Content-Type",
            call.request_content_type or "application/json",
        )
    return headers


def _build_cookie_jar(cookies: list[dict[str, Any]]) -> Any:
    jar = httpx.Cookies()
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        domain = str(cookie.get("domain") or "weread.qq.com").lstrip(".")
        if not name or not domain.endswith("qq.com"):
            continue
        jar.set(
            name,
            value,
            domain=domain,
            path=str(cookie.get("path") or "/"),
        )
    return jar


def _is_replayable(call: CapturedCall) -> bool:
    if not 200 <= call.status < 300:
        return False
    path = urlsplit(call.url).path.lower().rstrip("/")
    # This endpoint reports reading progress; do not replay a write.
    if path.endswith("/web/book/read"):
        return False
    if any(hint in path for hint in MUTATION_HINTS):
        return False
    if call.method.upper() == "GET":
        return True
    if call.method.upper() == "POST":
        # A POST without its captured body cannot be faithfully replayed;
        # otherwise an empty body could still receive a 200 text response
        # and be mistaken for real chapter content.
        if not (call.post_body or call.post_data):
            return False
        return any(hint in path for hint in READ_POST_HINTS)
    return False


def _probe_kind(url: str) -> str:
    path = urlsplit(url).path.lower()
    if "userinfo" in path:
        return "auth"
    if "shelf" in path:
        return "shelf"
    if "chapter" in path or "read" in path:
        return "chapter"
    if "book/info" in path or "/book/" in path or "bookdetail" in path:
        return "book"
    if "notes" in path or "review" in path:
        return "notes"
    return "other"


def _priority(call: CapturedCall) -> tuple[int, str]:
    kind = _probe_kind(call.url)
    rank = {"auth": 0, "shelf": 1, "book": 2, "chapter": 3, "notes": 4}.get(kind, 9)
    return rank, _safe_path(call.url)


def _dedupe(calls: list[CapturedCall]) -> list[CapturedCall]:
    seen: set[tuple[str, str]] = set()
    unique: list[CapturedCall] = []
    for call in calls:
        key = (call.method.upper(), call.url)
        if key in seen:
            continue
        seen.add(key)
        unique.append(call)
    return unique


async def _capture_response(
    response: Any,
    captured: list[CapturedCall],
    tasks: set[asyncio.Task[None]],
    verbose: bool,
    dump_dir: Path | None = None,
) -> None:
    try:
        request = response.request
        parsed = urlsplit(response.url)
        path = parsed.path
        host = (parsed.hostname or "").lower()
        if "/sentry/" in path:
            return
        if request.method.upper() == "OPTIONS":
            return
        # WeRead's web reader uses /web/book/... endpoints, not only /api/.
        # Keep document navigations out; they are HTML pages, not data APIs.
        if "/api/" not in path and "/web/" not in path:
            return
        if "/web/" in path and host != "weread.qq.com":
            return
        if request.resource_type not in ("xhr", "fetch", "other"):
            return
        content_type = response.headers.get("content-type", "")
        content_length = response.headers.get("content-length", "")
        try:
            body_size = int(content_length) if content_length else None
        except ValueError:
            body_size = None
        json_keys: list[str] = []
        body_sha256: str | None = None
        body: bytes | None = None
        lowered_type = content_type.lower()
        if "json" in lowered_type:
            if body_size is not None and body_size > MAX_BODY_BYTES:
                json_keys = ["<body-too-large>"]
            else:
                try:
                    body = await response.body()
                    if body_size is None:
                        body_size = len(body)
                    json_keys = _json_keys_from_bytes(body, content_type)
                except Exception:
                    json_keys = []
        elif 200 <= response.status < 300 and lowered_type.startswith(
            ("text/plain", "application/octet-stream")
        ):
            # Chapter bodies are text/plain encrypted segments, not JSON.
            # Record only size and hash so a replay can prove it fetched
            # the same payload without storing the payload itself.
            if body_size is None or body_size <= MAX_BODY_BYTES:
                try:
                    body = await response.body()
                    # Use the decoded body length, not Content-Length, so it
                    # is comparable with httpx's decoded response.content.
                    body_size = len(body)
                    if len(body) <= MAX_BODY_BYTES:
                        body_sha256 = hashlib.sha256(body).hexdigest()
                except Exception:
                    body_sha256 = None
        dump_path: str | None = None
        if (
            dump_dir is not None
            and body is not None
            and 200 <= response.status < 300
            and _is_chapter_content_url(response.url)
            and len(body) <= MAX_DUMP_BYTES
        ):
            body_sha256 = body_sha256 or hashlib.sha256(body).hexdigest()
            dump_path = _dump_chapter_file(dump_dir, response.url, body, body_sha256)
        post_data = request.post_data
        post_body: bytes | None = None
        try:
            post_body = request.post_data_buffer
        except Exception:
            post_body = None
        if post_body is None and post_data:
            post_body = post_data.encode("utf-8")
        post_size = len(post_body) if post_body else 0
        call = CapturedCall(
            method=request.method,
            url=response.url,
            status=response.status,
            content_type=content_type,
            resource_type=request.resource_type,
            json_keys=json_keys,
            request_headers=dict(request.headers),
            post_data=post_data,
            request_content_type=request.headers.get("content-type", ""),
            body_size=body_size,
            post_body=post_body,
            post_size=post_size,
            body_sha256=body_sha256,
            dump_path=dump_path,
        )
        captured.append(call)
        if verbose:
            print(f"  [capture] {call.method} {_safe_path(call.url)} -> {call.status}")
    except Exception:
        # A browser event must never break the probe.
        return


def _capture_request(
    request: Any,
    observed: list[dict[str, Any]],
    verbose: bool,
) -> None:
    """Record every non-static request, even if it is outside /api/."""
    try:
        url = request.url
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            return
        if request.resource_type not in ("xhr", "fetch", "other", "document"):
            return
        if request.method.upper() == "OPTIONS":
            return
        path = urlsplit(url).path
        if "/sentry/" in path:
            return
        host = (urlsplit(url).hostname or "").lower()
        content_path = any(
            segment in path
            for segment in ("/book/", "/chapter/", "/reader/", "/shelf", "/review/", "/notes/")
        )
        if not content_path:
            if host != "weread.qq.com":
                return
            if not (path.startswith("/web/") or path.startswith("/api/")):
                return
        row = {
            "method": request.method,
            "host": (urlsplit(url).hostname or "").lower(),
            "path": _safe_path(url),
            "query_keys": _query_keys(url),
            "resource_type": request.resource_type,
            "kind": _probe_kind(url),
        }
        observed.append(row)
        if verbose:
            print(
                f"  [request] {row['method']} {row['host']}{row['path']} "
                f"({row['resource_type']}, {row['kind']})"
            )
    except Exception:
        # A browser event must never break the probe.
        return


def _attach_capture(
    page: Any,
    captured: list[CapturedCall],
    observed: list[dict[str, Any]],
    tasks: set[asyncio.Task[None]],
    verbose: bool,
    dump_dir: Path | None = None,
) -> None:
    def on_request(request: Any) -> None:
        _capture_request(request, observed, verbose)

    def on_response(response: Any) -> None:
        task = asyncio.create_task(
            _capture_response(response, captured, tasks, verbose, dump_dir)
        )
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    page.on("request", on_request)
    page.on("response", on_response)


def _attach_context_capture(
    context: Any,
    captured: list[CapturedCall],
    observed: list[dict[str, Any]],
    tasks: set[asyncio.Task[None]],
    verbose: bool,
    dump_dir: Path | None = None,
) -> None:
    """Attach to every page, including tabs opened by the book/shelf UI."""
    attached: list[Any] = []

    def attach(page: Any) -> None:
        if any(existing is page for existing in attached):
            return
        attached.append(page)
        _attach_capture(page, captured, observed, tasks, verbose, dump_dir)
        if verbose:
            print(f"  [page] 开始监听页面: {page.url or 'about:blank'}")

    for existing in context.pages:
        attach(existing)
    context.on("page", attach)


def _is_chapter_content_url(url: str) -> bool:
    path = urlsplit(url).path.lower().rstrip("/")
    return path.endswith("/book/chapter") or "/book/chapter/" in path


def _dump_chapter_file(dump_dir: Path, url: str, body: bytes, sha256: str) -> str:
    """Write one chapter body to a local 0600 file; return its filename."""
    leaf = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1] or "chapter"
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in leaf)
    filename = f"chapter_{safe}_{sha256[:8]}.bin"
    file_path = dump_dir / filename
    if not file_path.exists():
        file_path.write_bytes(body)
        try:
            file_path.chmod(0o600)
        except OSError:
            pass
    return filename


def _is_chapter_content_path(path: str) -> bool:
    path = path.lower().rstrip("/")
    return path.endswith("/book/chapter") or "/book/chapter/" in path


def _has_chapter_content_capture(captured: list[CapturedCall]) -> bool:
    return any(_is_chapter_content_url(call.url) for call in captured)


def _reader_page(context: Any) -> Any:
    """Return the page that shows the official reader, not the shelf tab."""
    for open_page in context.pages:
        try:
            if "/web/reader/" in urlsplit(open_page.url).path:
                return open_page
        except Exception:
            continue
    return context.pages[-1] if context.pages else None


async def _collect_render_stats(page: Any) -> dict[str, Any]:
    """Measure rendered text without reading or printing its content.

    Cover/flyleaf/intro dialogs also contain text nodes, so counts are split
    into rendered (not display:none/hidden) and viewport-visible buckets.
    The reader may put chapter text inside open shadow roots or same-origin
    iframes, so the walker traverses those too.  Only counts, frame paths and
    tag/class names are returned.
    """
    try:
        return await page.evaluate(
            """() => {
                const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
                const cls = (el) => String((el && el.className) || '').slice(0, 80);
                const isRendered = (el, win) => {
                    if (!el || !el.getClientRects().length) return false;
                    if (typeof el.checkVisibility === 'function') {
                        return el.checkVisibility({
                            checkOpacity: true,
                            checkVisibilityCSS: true,
                        });
                    }
                    const style = win.getComputedStyle(el);
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && Number(style.opacity || '1') > 0;
                };
                const inViewport = (el, win) => {
                    const rect = el.getBoundingClientRect();
                    return rect.bottom > 0
                        && rect.top < win.innerHeight
                        && rect.right > 0
                        && rect.left < win.innerWidth;
                };

                const roots = [];
                const frames = [];
                const shadowRows = [];
                const canvasRows = [];
                const customElements = new Set();
                const seenDocs = new Set();
                const queue = [{
                    doc: document,
                    kind: 'main',
                    label: 'main',
                    gate: true,
                    win: window,
                }];

                while (queue.length) {
                    const item = queue.shift();
                    const doc = item.doc;
                    if (!doc || seenDocs.has(doc)) continue;
                    seenDocs.add(doc);
                    const win = item.win || window;
                    const stats = {
                        kind: item.kind,
                        label: item.label,
                        body_text_chars: doc.body
                            ? String(doc.body.innerText || '').length
                            : 0,
                        rendered_blocks: 0,
                        rendered_chars: 0,
                        visible_blocks: 0,
                        visible_chars: 0,
                        top_rendered: [],
                        top_visible: [],
                    };

                    try {
                        // ShadowRoot has no createTreeWalker(); use its
                        // ownerDocument and pass the shadow root as the root.
                        const walkerDoc = doc.createTreeWalker
                            ? doc
                            : (doc.ownerDocument || document);
                        const walker = walkerDoc.createTreeWalker(
                            doc.body || doc,
                            NodeFilter.SHOW_TEXT
                        );
                        while (walker.nextNode()) {
                            const node = walker.currentNode;
                            const text = String(node.nodeValue || '').trim();
                            if (text.length < 20) continue;
                            const parent = node.parentElement;
                            if (!parent || skip.has(parent.tagName)
                                || !isRendered(parent, win)) {
                                continue;
                            }
                            const row = {
                                tag: parent.tagName,
                                cls: cls(parent),
                                len: text.length,
                            };
                            stats.rendered_blocks += 1;
                            stats.rendered_chars += text.length;
                            stats.top_rendered.push(row);
                            if (item.gate && inViewport(parent, win)) {
                                stats.visible_blocks += 1;
                                stats.visible_chars += text.length;
                                stats.top_visible.push(row);
                            }
                        }
                        stats.top_rendered.sort((a, b) => b.len - a.len);
                        stats.top_visible.sort((a, b) => b.len - a.len);
                    } catch (err) {
                        stats.walk_error = String(err && err.name || 'Error');
                    }
                    roots.push(stats);

                    let elements = [];
                    try { elements = doc.querySelectorAll('*'); } catch (err) {}
                    for (const el of elements) {
                        const tag = String(el.tagName || '');
                        if (tag.includes('-')) customElements.add(tag);
                        if (el.shadowRoot) {
                            shadowRows.push({host: tag, cls: cls(el)});
                            queue.push({
                                doc: el.shadowRoot,
                                kind: 'shadow',
                                label: (tag + '.' + cls(el)).slice(0, 100),
                                gate: item.gate && isRendered(el, win),
                                win: win,
                            });
                        }
                        if (tag === 'IFRAME') {
                            let src = '';
                            try { src = String(el.src || ''); } catch (err) {}
                            let path = src;
                            try {
                                const u = new URL(src);
                                path = u.origin + u.pathname;
                            } catch (err) {}
                            let child = null;
                            try { child = el.contentDocument; } catch (err) {
                                child = null;
                            }
                            const frameGate = item.gate
                                && isRendered(el, win)
                                && inViewport(el, win);
                            if (child) {
                                frames.push({path: path.slice(0, 160), accessible: true});
                                queue.push({
                                    doc: child,
                                    kind: 'frame',
                                    label: path.slice(0, 100) || 'iframe',
                                    gate: frameGate,
                                    win: child.defaultView || win,
                                });
                            } else {
                                frames.push({path: path.slice(0, 160), accessible: false});
                            }
                        }
                        if (tag === 'CANVAS') {
                            const rect = el.getBoundingClientRect();
                            canvasRows.push({
                                w: Number(el.width) || 0,
                                h: Number(el.height) || 0,
                                css_w: Math.round(rect.width),
                                css_h: Math.round(rect.height),
                                visible: item.gate
                                    && isRendered(el, win)
                                    && inViewport(el, win),
                            });
                        }
                    }
                }

                const layers = [];
                const points = [
                    [innerWidth / 2, innerHeight / 2],
                    [innerWidth / 2, innerHeight * 0.25],
                    [innerWidth / 2, innerHeight * 0.75],
                ];
                for (const [x, y] of points) {
                    try {
                        const els = document.elementsFromPoint(x, y) || [];
                        layers.push(els.slice(0, 8).map((el) => ({
                            tag: el.tagName,
                            cls: cls(el),
                        })));
                    } catch (err) {}
                }

                const sum = (key) => roots.reduce((acc, row) => acc + row[key], 0);
                const flatten = (key) => roots.flatMap((row) =>
                    row[key].map((block) => ({...block, root: row.label}))
                ).sort((a, b) => b.len - a.len);
                return {
                    body_text_chars: String(document.body.innerText || '').length,
                    rendered_blocks: sum('rendered_blocks'),
                    rendered_chars: sum('rendered_chars'),
                    visible_blocks: sum('visible_blocks'),
                    visible_chars: sum('visible_chars'),
                    top_rendered: flatten('top_rendered').slice(0, 8),
                    top_visible: flatten('top_visible').slice(0, 8),
                    roots,
                    frames: frames.slice(0, 20),
                    shadow_roots: shadowRows.slice(0, 20),
                    canvas: canvasRows.slice(0, 20),
                    custom_elements: Array.from(customElements).slice(0, 30),
                    layers,
                    viewport: {
                        width: window.innerWidth,
                        height: window.innerHeight,
                    },
                };
            }"""
        )
    except Exception as exc:
        return {"error": type(exc).__name__}


async def _wait_for_render_stats(page: Any, timeout: float = 10.0) -> dict[str, Any]:
    """Wait until chapter text is actually visible in the viewport."""
    deadline = time.monotonic() + timeout
    stats: dict[str, Any] = {}
    while time.monotonic() < deadline:
        stats = await _collect_render_stats(page)
        if stats.get("error") or stats.get("visible_chars", 0) >= 200:
            return stats
        await asyncio.sleep(1.0)
    return stats


COVER_CLASS_MARKERS = (
    "bookintro",
    "coverpage",
    "flyleaf",
    "introdialog",
    "book_detail",
)


def _looks_like_cover(stats: dict[str, Any]) -> bool:
    """Detect the book cover/flyleaf/intro view, which is not chapter text.

    Only treat the view as cover when a cover-marked block is the largest
    visible block; an intro dialog can remain visible next to real chapter text.
    """
    cover_lens: list[int] = []
    other_lens: list[int] = []
    for block in stats.get("top_visible") or []:
        cls = str(block.get("cls") or "").lower()
        if any(marker in cls for marker in COVER_CLASS_MARKERS):
            cover_lens.append(int(block.get("len") or 0))
        else:
            other_lens.append(int(block.get("len") or 0))
    if not cover_lens:
        return False
    return max(cover_lens) > max(other_lens, default=0)


def _render_ok(stats: dict[str, Any]) -> bool:
    if stats.get("error"):
        return False
    return stats.get("visible_chars", 0) >= 200 and not _looks_like_cover(stats)


async def _dump_rendered_sample(
    page: Any,
    dump_dir: Path,
    max_chars: int = 30_000,
) -> dict[str, Any] | None:
    """Save the largest visible text block locally for structural analysis."""
    try:
        block = await page.evaluate(
            """(maxChars) => {
                const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
                const cls = (el) => String((el && el.className) || '').slice(0, 80);
                const isRendered = (el, win) => {
                    if (!el || !el.getClientRects().length) return false;
                    if (typeof el.checkVisibility === 'function') {
                        return el.checkVisibility({
                            checkOpacity: true,
                            checkVisibilityCSS: true,
                        });
                    }
                    const style = win.getComputedStyle(el);
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && Number(style.opacity || '1') > 0;
                };
                const inViewport = (el, win) => {
                    const rect = el.getBoundingClientRect();
                    return rect.bottom > 0
                        && rect.top < win.innerHeight
                        && rect.right > 0
                        && rect.left < win.innerWidth;
                };

                let best = null;
                const seenDocs = new Set();
                const queue = [{
                    doc: document,
                    label: 'main',
                    gate: true,
                    win: window,
                }];
                const selector = [
                    'div', 'p', 'article', 'section', 'pre', 'span',
                    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
                    'li', 'blockquote',
                ].join(',');

                while (queue.length) {
                    const item = queue.shift();
                    const doc = item.doc;
                    if (!doc || seenDocs.has(doc)) continue;
                    seenDocs.add(doc);
                    const win = item.win || window;

                    let elements = [];
                    try { elements = doc.querySelectorAll(selector); } catch (err) {}
                    for (const el of elements) {
                        if (skip.has(el.tagName)) continue;
                        if (!isRendered(el, win)) continue;
                        if (!item.gate || !inViewport(el, win)) continue;
                        const text = String(el.innerText || '');
                        if (text.length < 200) continue;
                        if (!best || text.length > best.total) {
                            best = {
                                tag: el.tagName,
                                cls: cls(el),
                                root: item.label,
                                text: text.slice(0, maxChars),
                                total: text.length,
                            };
                        }
                    }

                    try {
                        for (const el of doc.querySelectorAll('*')) {
                            if (el.shadowRoot) {
                                queue.push({
                                    doc: el.shadowRoot,
                                    label: (el.tagName + '.' + cls(el)).slice(0, 100),
                                    gate: item.gate && isRendered(el, win),
                                    win: win,
                                });
                            }
                            if (el.tagName === 'IFRAME') {
                                let child = null;
                                try { child = el.contentDocument; } catch (err) {
                                    child = null;
                                }
                                if (child) {
                                    queue.push({
                                        doc: child,
                                        label: 'iframe',
                                        gate: item.gate
                                            && isRendered(el, win)
                                            && inViewport(el, win),
                                        win: child.defaultView || win,
                                    });
                                }
                            }
                        }
                    } catch (err) {}
                }
                return best;
            }""",
            max_chars,
        )
    except Exception as exc:
        return {"error": type(exc).__name__}
    if not block or not block.get("text"):
        return None
    path = dump_dir / "rendered_largest_visible.txt"
    path.write_text(block["text"], encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return {
        "file": path.name,
        "tag": block.get("tag"),
        "cls": block.get("cls"),
        "root": block.get("root"),
        "chars": len(block["text"]),
        "total_chars": block.get("total"),
    }


def _dedupe_observed(observed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    rows: list[dict[str, Any]] = []
    for row in observed:
        key = (
            row.get("method"),
            row.get("host"),
            row.get("path"),
            tuple(row.get("query_keys") or []),
            row.get("resource_type"),
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    return rows


async def _read_userinfo(page: Any) -> dict[str, Any]:
    try:
        return await page.evaluate(
            """async () => {
                try {
                    const response = await fetch('/api/userInfo', {
                        credentials: 'include',
                        cache: 'no-store',
                    });
                    let keys = [];
                    let ok = false;
                    try {
                        const payload = await response.json();
                        if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
                            keys = Object.keys(payload).slice(0, 40);
                            ok = Boolean(
                                payload.user || payload.userInfo || payload.name
                                || payload.nickname || payload.vid
                                || payload.succeed === true || payload.succeed === 1
                            );
                        }
                    } catch (error) {}
                    return { status: response.status, keys, ok };
                } catch (error) {
                    return { status: 0, keys: [], ok: false, error: String(error) };
                }
            }"""
        )
    except Exception as exc:
        return {"status": 0, "keys": [], "ok": False, "error": type(exc).__name__}


async def _wait_for_login(
    page: Any,
    context: Any,
    timeout_seconds: int,
) -> tuple[dict[str, Any] | None, list[str]]:
    deadline = time.monotonic() + timeout_seconds
    last_signature: tuple[Any, ...] | None = None
    cookie_names: list[str] = []
    while time.monotonic() < deadline:
        if page.is_closed():
            return None, cookie_names
        try:
            cookies = await context.cookies()
            cookie_names = sorted({str(cookie.get("name") or "") for cookie in cookies})
        except Exception:
            cookies = []
        info = await _read_userinfo(page)
        has_auth_cookie = bool(set(cookie_names) & AUTH_COOKIE_NAMES)
        signature = (info.get("status"), tuple(info.get("keys") or []), tuple(cookie_names))
        if signature != last_signature:
            print(
                "  等待扫码... "
                f"userInfo={info.get('status')} "
                f"keys={info.get('keys') or []} "
                f"cookies={cookie_names}"
            )
            last_signature = signature
        if info.get("status") == 200 and (info.get("ok") or has_auth_cookie):
            return info, cookie_names
        await asyncio.sleep(2)
    return None, cookie_names


def _replay_sync(
    calls: list[CapturedCall],
    cookies: list[dict[str, Any]],
    user_agent: str,
) -> list[dict[str, Any]]:
    assert httpx is not None
    results: list[dict[str, Any]] = []
    jar = _build_cookie_jar(cookies)
    with httpx.Client(
        cookies=jar,
        timeout=httpx.Timeout(20.0),
        follow_redirects=False,
    ) as client:
        for call in calls:
            headers = _replay_headers(call, user_agent)
            content = call.post_body
            if content is None and call.post_data:
                content = call.post_data.encode("utf-8")
            try:
                response = client.request(
                    call.method,
                    call.url,
                    headers=headers,
                    content=content,
                )
                replay_content_type = response.headers.get("content-type", "")
                json_keys = _json_keys_from_bytes(response.content, replay_content_type)
                schema_ok = _schema_matches(
                    call.json_keys,
                    json_keys,
                    call.content_type,
                    replay_content_type,
                )
                replay_body_sha256 = (
                    hashlib.sha256(response.content).hexdigest() if response.content else None
                )
                body_size_match: bool | None = None
                body_sha256_match: bool | None = None
                non_json_text = "json" not in call.content_type.lower()
                if (
                    non_json_text
                    and call.body_sha256 is not None
                    and call.body_size is not None
                    and call.body_size > 0
                ):
                    body_size_match = len(response.content) == call.body_size
                if non_json_text and call.body_sha256 and replay_body_sha256:
                    body_sha256_match = call.body_sha256 == replay_body_sha256
                body_ok = (
                    body_size_match is True and bool(response.content)
                    if body_size_match is not None
                    else True
                )
                if call.body_size is not None and call.body_size > 0 and not response.content:
                    body_ok = False
                ok = (
                    response.status_code == call.status
                    and 200 <= response.status_code < 300
                    and schema_ok
                    and body_ok
                )
                results.append(
                    {
                        "method": call.method,
                        "path": _safe_path(call.url),
                        "query_keys": _query_keys(call.url),
                        "browser_status": call.status,
                        "replay_status": response.status_code,
                        "browser_content_type": call.content_type,
                        "replay_content_type": replay_content_type,
                        "json_keys": json_keys,
                        "browser_body_size": call.body_size,
                        "replay_body_size": len(response.content),
                        "browser_body_sha256": call.body_sha256,
                        "replay_body_sha256": replay_body_sha256,
                        "body_size_match": body_size_match,
                        "body_sha256_match": body_sha256_match,
                        "has_post_data": bool(content),
                        "post_size": call.post_size,
                        "ok": ok,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "method": call.method,
                        "path": _safe_path(call.url),
                        "query_keys": _query_keys(call.url),
                        "browser_status": call.status,
                        "replay_status": None,
                        "json_keys": [],
                        "browser_body_size": call.body_size,
                        "replay_body_size": None,
                        "browser_body_sha256": call.body_sha256,
                        "replay_body_sha256": None,
                        "body_size_match": None,
                        "body_sha256_match": None,
                        "has_post_data": bool(content),
                        "post_size": call.post_size,
                        "ok": False,
                        "error": type(exc).__name__,
                    }
                )
    return results


def _browser_rows(calls: list[CapturedCall]) -> list[dict[str, Any]]:
    rows = []
    for call in calls:
        rows.append(
            {
                "method": call.method,
                "path": _safe_path(call.url),
                "query_keys": _query_keys(call.url),
                "status": call.status,
                "json_keys": call.json_keys,
                "kind": _probe_kind(call.url),
                "body_size": call.body_size,
                "body_sha256": call.body_sha256,
                "has_post_data": bool(call.post_body or call.post_data),
                "post_size": call.post_size,
            }
        )
    return rows


def _verdict(replay_rows: list[dict[str, Any]], captured: list[CapturedCall]) -> dict[str, Any]:
    coverage = {_probe_kind(call.url) for call in captured}
    has_chapter_content = any(_is_chapter_content_url(call.url) for call in captured)
    if not replay_rows:
        return {
            "coverage": sorted(coverage),
            "critical_replay_ok": None,
            "http_session_ok": None,
            "session_mode": "inconclusive",
            "note": (
                "没有可重放的只读请求；请确认已捕获 /web/book/chapter 正文接口。"
                if not has_chapter_content
                else "捕获了正文接口，但没有可重放的只读正文请求。"
            ),
        }
    critical = [
        row
        for row in replay_rows
        if _probe_kind(row["path"]) in {"auth", "shelf", "book", "chapter"}
    ]
    content_rows = [row for row in replay_rows if _is_chapter_content_path(row["path"])]
    replay_ok = bool(critical) and all(row.get("ok") for row in critical)
    content_replay_ok = bool(content_rows) and all(row.get("ok") for row in content_rows)
    if not has_chapter_content:
        session_mode = "inconclusive"
        http_session_ok: bool | None = None
    elif not content_rows:
        session_mode = "inconclusive"
        http_session_ok = None
    elif replay_ok and content_replay_ok:
        session_mode = "http_session"
        http_session_ok = True
    else:
        session_mode = "browser_session"
        http_session_ok = False
    return {
        "coverage": sorted(coverage),
        "critical_replay_ok": replay_ok,
        "http_session_ok": http_session_ok,
        "session_mode": session_mode,
        "note": (
            "未捕获实际正文接口 /web/book/chapter；请在登录后打开一本书并进入第一章再重跑。"
            if not has_chapter_content
            else (
                "已捕获正文接口，但没有可重放的正文只读请求；无法判定纯 HTTP 会话。"
                if not content_rows
                else "以 browser_status 与 replay_status 一致且为 2xx 判定。"
            )
        ),
    }


async def _probe(args: argparse.Namespace) -> int:
    if async_playwright is None:
        print("缺少 playwright。请先安装：")
        print("  python -m pip install playwright")
        print("  python -m playwright install chromium")
        return 2
    if httpx is None:
        print("缺少 httpx。请先安装：python -m pip install httpx")
        return 2

    dump_dir: Path | None = None
    if args.dump_bodies:
        dump_dir = Path(args.dump_bodies).expanduser().resolve()
        repo_root = Path(__file__).resolve().parent.parent
        if dump_dir == repo_root or repo_root in dump_dir.parents:
            print("--dump-bodies 不能指向仓库内目录；请使用 /tmp 等仓库外路径。")
            return 2
        try:
            dump_dir.mkdir(parents=True, exist_ok=True)
            dump_dir.chmod(0o700)
        except OSError as exc:
            print(f"无法创建 --dump-bodies 目录：{type(exc).__name__}")
            return 2
        print(f"正文分段将保存到（仅本机，分析后删除）: {dump_dir}")

    profile_dir = Path(tempfile.mkdtemp(prefix="weread-probe-"))
    context: Any = None
    captured: list[CapturedCall] = []
    observed: list[dict[str, Any]] = []
    tasks: set[asyncio.Task[None]] = set()
    exit_code = 1
    try:
        async with async_playwright() as playwright:
            launch_kwargs: dict[str, Any] = {
                "headless": args.headless,
                "viewport": {"width": 1280, "height": 900},
                "locale": "zh-CN",
            }
            if args.browser == "chrome":
                launch_kwargs["channel"] = "chrome"
            try:
                context = await playwright.chromium.launch_persistent_context(
                    str(profile_dir),
                    **launch_kwargs,
                )
            except Exception as exc:
                if args.browser == "chrome":
                    print(f"无法启动 Chrome（{type(exc).__name__}），回退到 Playwright Chromium。")
                    launch_kwargs.pop("channel", None)
                    context = await playwright.chromium.launch_persistent_context(
                        str(profile_dir),
                        **launch_kwargs,
                    )
                else:
                    raise

            page = context.pages[0] if context.pages else await context.new_page()
            _attach_context_capture(
                context, captured, observed, tasks, args.verbose, dump_dir
            )
            print("[1/3] 打开微信读书登录页...")
            await page.goto(WEREAD_ORIGIN, wait_until="domcontentloaded", timeout=30_000)
            if args.headless:
                print("警告：headless 模式下微信 OAuth 二维码可能无法显示或扫码；本地验证建议 headed。")
            print("请用手机微信扫描浏览器中的二维码并确认登录（如未显示，请点击页面上的登录入口）。")

            login_info, cookie_names = await _wait_for_login(page, context, args.timeout)
            if login_info is None:
                print(f"登录未在 {args.timeout}s 内完成。")
                print("如果浏览器仍显示二维码，可增大 --timeout 后重试。")
                exit_code = 2
                return exit_code

            print(
                "登录成功："
                f"userInfo status={login_info.get('status')} "
                f"keys={login_info.get('keys') or []}"
            )
            print(f"会话 Cookie 名称（仅名称）：{cookie_names}")
            print()
            if not args.headless:
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
            if args.open_url:
                print("[2/3] 登录成功，将自动打开指定阅读页并等待书/章节请求。")
            else:
                print(
                    "[2/3] 请在脚本打开的浏览器窗口中进入『书架』，"
                    "打开任意一本书，并进入第一章。"
                )
                print("      注意：脚本不会自动点击书架或打开书，需要你在浏览器里手动操作。")
                print("      脚本会监听所有标签页；完成后回到终端按 Enter。")

            if args.open_url:
                open_url = args.open_url.strip()
                parsed_open = urlsplit(open_url)
                if parsed_open.scheme != "https" or parsed_open.hostname != "weread.qq.com":
                    print("--open-url 必须是 https://weread.qq.com/... 的阅读页地址。")
                    exit_code = 2
                    return exit_code
                print(f"      自动打开阅读页: {parsed_open.hostname}{_safe_path(open_url)}")
                try:
                    await page.goto(open_url, wait_until="domcontentloaded", timeout=30_000)
                except Exception as exc:
                    print(f"      自动打开失败（{type(exc).__name__}）；请手动在浏览器中打开书。")
                for _ in range(30):
                    if _has_chapter_content_capture(captured):
                        break
                    await asyncio.sleep(1.0)

            if _has_chapter_content_capture(captured):
                print("      已捕获正文接口 /web/book/chapter，继续。")
            else:
                if args.open_url:
                    print(
                        "      自动打开后仍未捕获正文接口 /web/book/chapter；"
                        "可手动进入书架/打开书，然后按 Enter。"
                    )
                for attempt in range(2):
                    if attempt == 0:
                        prompt = "按 Enter 继续..."
                    else:
                        prompt = (
                            "仍未捕获正文接口 /web/book/chapter。"
                            "打开书并进入第一章后，按 Enter 重试..."
                        )
                    try:
                        await asyncio.to_thread(input, prompt)
                    except (EOFError, KeyboardInterrupt):
                        print("\n继续（未等待手动确认）。")
                        break
                    await asyncio.sleep(2.0)
                    if _has_chapter_content_capture(captured):
                        break
                    if attempt == 0:
                        print("警告：仍未捕获到正文接口 /web/book/chapter。")
                        print(
                            "      请确认在同一个浏览器窗口中：进入『书架』→ 打开一本书 → "
                            "等待正文出现。"
                        )
                        print("      如果书在新标签页打开，脚本也会监听该标签页。")
                        print(
                            "      如确实无法打开书，可直接按 Enter 跳过"
                            "（本次结论会标记 inconclusive）。"
                        )

            # Let late chapter responses and body readers finish before
            # building the replay candidate list.
            await asyncio.sleep(1.5)
            for _ in range(2):
                pending = list(tasks)
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.sleep(0.5)

            unique = _dedupe(captured)
            unique.sort(key=_priority)
            browser_rows = _browser_rows(unique)
            observed_unique = _dedupe_observed(observed)
            print()
            print(
                f"[3/3] 捕获 {len(unique)} 条 API/阅读器请求；"
                f"观察到 {len(observed_unique)} 条非静态网络请求。"
            )
            print("浏览器页面:")
            for open_page in context.pages:
                try:
                    parsed_page = urlsplit(open_page.url)
                    print(f"  - {parsed_page.hostname or ''}{_safe_path(open_page.url)}")
                except Exception:
                    print("  - <无法读取页面 URL>")
            if dump_dir is not None:
                dumped: list[dict[str, Any]] = []
                seen_files: set[str] = set()
                for call in unique:
                    if not call.dump_path or call.dump_path in seen_files:
                        continue
                    seen_files.add(call.dump_path)
                    dumped.append(
                        {
                            "method": call.method,
                            "path": _safe_path(call.url),
                            "status": call.status,
                            "content_type": call.content_type,
                            "body_size": call.body_size,
                            "body_sha256": call.body_sha256,
                            "file": call.dump_path,
                        }
                    )
                manifest_path = dump_dir / "manifest.json"
                manifest_path.write_text(
                    json.dumps(dumped, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                try:
                    manifest_path.chmod(0o600)
                except OSError:
                    pass
                print(
                    f"正文分段已保存（仅本机，分析后删除）: {dump_dir}"
                    f"（{len(dumped)} 个文件）"
                )
            if not _has_chapter_content_capture(unique):
                print(
                    "警告：未捕获到正文接口 /web/book/chapter；"
                    "请在登录后打开一本书并进入第一章，再重跑。"
                )
                interesting = [
                    row
                    for row in observed_unique
                    if row["kind"] in {"book", "chapter", "shelf"}
                    or (
                        row["resource_type"] in {"xhr", "fetch"}
                        and "/api/" not in row["path"]
                    )
                ]
                if interesting:
                    print("以下请求被观察到，但没有进入 /api/ 捕获范围：")
                    for row in interesting[:30]:
                        print(
                            f"  {row['method']} {row['host']}{row['path']} "
                            f"({row['resource_type']}, {row['kind']})"
                        )
                else:
                    print(
                        "未观察到书架/书/章节相关的请求；"
                        "请确认操作的是脚本打开的那个浏览器窗口。"
                    )

            replay_rows: list[dict[str, Any]] = []
            if args.skip_replay:
                print("已跳过纯 HTTP 重放（--skip-replay）。")
            else:
                candidates = [call for call in unique if _is_replayable(call)]
                candidates = candidates[: args.max_replay]
                if not candidates:
                    print("没有可重放的只读 API 请求。")
                else:
                    print(f"用干净 httpx 客户端重放 {len(candidates)} 条请求...")
                    user_agent = await page.evaluate("navigator.userAgent")
                    cookies = await context.cookies()
                    replay_rows = await asyncio.to_thread(
                        _replay_sync,
                        candidates,
                        cookies,
                        user_agent,
                    )

            # Measure the official reader's rendered text (counts only, never
            # the text itself) so P1 can decide http_direct vs browser_render.
            render_page = _reader_page(context)
            render_stats = (
                await _wait_for_render_stats(render_page)
                if render_page is not None
                else {"error": "no_page"}
            )
            for _ in range(2):
                if _render_ok(render_stats) or render_stats.get("error"):
                    break
                print("      当前阅读页没有可见正文，可能停留在封面/简介/扉页。")
                print(
                    "      请在浏览器中点击『开始阅读』或翻到正文，"
                    "确认正文出现在屏幕上，然后按 Enter。"
                )
                try:
                    await asyncio.to_thread(input, "按 Enter 重新统计...")
                except (EOFError, KeyboardInterrupt):
                    print("\n继续（未等待手动确认）。")
                    break
                render_page = _reader_page(context) or render_page
                render_stats = await _wait_for_render_stats(render_page)

            render_sample = None
            if dump_dir is not None and _render_ok(render_stats) and render_page is not None:
                render_sample = await _dump_rendered_sample(render_page, dump_dir)

            verdict = _verdict(replay_rows, unique)
            report = {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "login": {
                    "userinfo_status": login_info.get("status"),
                    "userinfo_keys": login_info.get("keys") or [],
                    "cookie_names": cookie_names,
                },
                "browser_api": browser_rows,
                "observed": observed_unique,
                "replay": replay_rows,
                "render": render_stats,
                "render_ok": _render_ok(render_stats),
                "render_sample": render_sample,
                "verdict": verdict,
            }

            print()
            print("=== 浏览器内 API ===")
            for row in browser_rows:
                print(f"{row['method']} {row['path']} -> {row['status']} keys={row['json_keys']}")
            print()
            print("=== 纯 HTTP 重放 ===")
            if not replay_rows:
                print("（无结果）")
            for row in replay_rows:
                error_suffix = f" error={row['error']}" if row.get("error") else ""
                body_suffix = ""
                if row.get("body_size_match") is not None:
                    body_suffix = (
                        f" body={row['browser_body_size']}/{row['replay_body_size']}"
                        f" size_match={row['body_size_match']}"
                    )
                    if row.get("body_sha256_match") is not None:
                        body_suffix += f" sha_match={row['body_sha256_match']}"
                print(
                    f"{row['method']} {row['path']} -> "
                    f"browser {row['browser_status']} / replay {row['replay_status']} "
                    f"ok={row['ok']} keys={row['json_keys']}{body_suffix}{error_suffix}"
                )
            print()
            print("=== 阅读器渲染统计（不输出正文） ===")
            if render_stats.get("error"):
                print(f"（无法读取：{render_stats['error']}）")
            else:
                print(
                    f"视口内可见文本 {render_stats.get('visible_chars', 0)} 字符"
                    f"（{render_stats.get('visible_blocks', 0)} 个长文本块）；"
                    f"DOM 内已渲染文本 {render_stats.get('rendered_chars', 0)} 字符；"
                    f"body.innerText {render_stats.get('body_text_chars', 0)} 字符"
                )
                roots = render_stats.get("roots") or []
                frames = render_stats.get("frames") or []
                shadow_rows = render_stats.get("shadow_roots") or []
                canvases = render_stats.get("canvas") or []
                if roots:
                    print(
                        f"扫描根节点 {len(roots)} 个："
                        f"shadow={len(shadow_rows)}，iframe={len(frames)}，"
                        f"canvas={len(canvases)}"
                    )
                    for row in roots[:6]:
                        print(
                            f"  {row['kind']} {row['label']}: "
                            f"rendered={row['rendered_chars']} chars / "
                            f"visible={row['visible_chars']} chars"
                        )
                if frames:
                    for frame in frames[:5]:
                        print(
                            f"  iframe {frame.get('path', '')} "
                            f"accessible={frame.get('accessible')}"
                        )
                if canvases:
                    for canvas in canvases[:5]:
                        print(
                            f"  canvas {canvas.get('w')}x{canvas.get('h')} "
                            f"css={canvas.get('css_w')}x{canvas.get('css_h')} "
                            f"visible={canvas.get('visible')}"
                        )
                custom_elements = render_stats.get("custom_elements") or []
                if custom_elements:
                    print(f"custom elements: {', '.join(custom_elements[:15])}")
                layers = render_stats.get("layers") or []
                for index, layer in enumerate(layers[:2]):
                    names = [
                        f"{item.get('tag')}.{item.get('cls')}"
                        if item.get("cls")
                        else str(item.get("tag"))
                        for item in layer[:8]
                    ]
                    print(f"layer[{index}] @viewport: {', '.join(names)}")
                top_visible = render_stats.get("top_visible") or []
                if top_visible:
                    print("视口内最大文本块:")
                    for block in top_visible[:5]:
                        cls = f".{block['cls']}" if block.get("cls") else ""
                        root = block.get("root")
                        root_suffix = f" [{root}]" if root and root != "main" else ""
                        print(f"  {block['tag']}{cls}{root_suffix} -> {block['len']} chars")
                else:
                    print("视口内没有 ≥20 字符的文本块；DOM 内最大文本块:")
                    for block in (render_stats.get("top_rendered") or [])[:5]:
                        cls = f".{block['cls']}" if block.get("cls") else ""
                        root = block.get("root")
                        root_suffix = f" [{root}]" if root and root != "main" else ""
                        print(f"  {block['tag']}{cls}{root_suffix} -> {block['len']} chars")
                print(f"正文可见性判定: {_render_ok(render_stats)}")
            if render_sample:
                cls = f".{render_sample['cls']}" if render_sample.get("cls") else ""
                print(
                    f"渲染正文样本已保存: {dump_dir / render_sample['file']} "
                    f"({render_sample['chars']} chars; "
                    f"{render_sample['tag']}{cls})"
                )
            elif dump_dir is not None:
                print("未保存渲染正文样本：当前视口内没有判定为正文的文本。")
            if dump_dir is not None:
                print(
                    "提示：dump 目录含正文数据，仅限本机分析；"
                    "完成后请删除，不要提交或粘贴。"
                )
            print()
            print("=== 结论 ===")
            print(f"覆盖范围: {verdict['coverage']}")
            print(f"纯 HTTP 重放: {verdict['http_session_ok']}")
            print(f"建议 session_mode: {verdict['session_mode']}")
            print(verdict["note"])

            if args.report:
                report_path = Path(args.report).expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(report, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                print(f"脱敏报告已写入: {report_path}")

            exit_code = 0
            return exit_code
    finally:
        for task in list(tasks):
            task.cancel()
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        try:
            shutil.rmtree(profile_dir, ignore_errors=False)
        except Exception:
            print(f"警告：临时浏览器 profile 未能删除，请手动删除：{profile_dir}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe a real WeRead session and test clean HTTP replay.",
    )
    parser.add_argument(
        "--browser",
        choices=("chromium", "chrome"),
        default="chromium",
        help="browser to launch; chrome uses an installed Google Chrome",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="run headless (not recommended: the OAuth QR may not render)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="seconds to wait for the QR login (default: 300)",
    )
    parser.add_argument(
        "--open-url",
        default="",
        help=(
            "optional WeRead reader URL to open automatically after login, "
            "e.g. https://weread.qq.com/web/reader/<book-id>"
        ),
    )
    parser.add_argument(
        "--max-replay",
        type=int,
        default=20,
        help="maximum read-only API calls to replay (default: 20)",
    )
    parser.add_argument(
        "--skip-replay",
        action="store_true",
        help="only capture browser API calls; do not replay them",
    )
    parser.add_argument(
        "--report",
        default="",
        help="optional path for the sanitized JSON report",
    )
    parser.add_argument(
        "--dump-bodies",
        default="",
        metavar="DIR",
        help=(
            "save chapter response bodies to a local directory outside the repo "
            "for structural analysis (0600; delete after use, never commit)"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print each captured API path as it arrives",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        return asyncio.run(_probe(args))
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as exc:
        message = str(exc)
        print(f"探针失败：{type(exc).__name__}: {message}")
        if "Executable doesn't exist" in message or "playwright install" in message:
            print("请先安装浏览器：python -m playwright install chromium")
        elif "display" in message.lower() or "xserver" in message.lower():
            print("当前环境没有图形显示；请在本地桌面运行，或使用 --headless（不推荐）。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
