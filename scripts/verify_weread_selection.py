#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Verify the two prerequisites of the WeRead selection-based design.

The script is intentionally local-only and content-blind:

1. Copy test: after the user selects body text in the official reader and
   presses Ctrl+C, can the browser produce copied text?  It records DOM
   selection length, copy-event length/CJK count, and clipboard length/CJK
   count -- never the text itself.
2. Highlight test: after the user highlights a passage, which note endpoint
   returns the quote and a chapter identifier?  Verified answer:
   ``/web/book/bookmarklist`` returns ``markText`` + ``chapterUid``;
   ``/web/book/underlines`` returns only ranges + ``chapterUid`` (no quote).
   It records JSON field names, types and lengths only.

It reuses the QR-login helper from ``probe_weread_login.py``.  Run it on a
local desktop with a visible browser:

    python scripts/verify_weread_selection.py \
        --open-url 'https://weread.qq.com/web/reader/<book-id>' \
        --profile-dir /tmp/weread-verify-profile \
        --report /tmp/weread-selection-verify.json

The persistent profile contains login cookies.  It is kept when
``--profile-dir`` is supplied; delete it after verification.  The report is
0600 and contains no book text, quote text, cookie values, or user ids.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit

# The verification script is run directly from the repository; ``scripts`` is
# the script directory, so importing the sibling probe is safe and keeps the
# QR flow identical to the already validated probe.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

try:
    from probe_weread_login import WEREAD_ORIGIN, _safe_path, _wait_for_login
except ImportError:  # pragma: no cover - surfaced with a clear message in main
    WEREAD_ORIGIN = "https://weread.qq.com"
    _safe_path = None  # type: ignore[assignment]
    _wait_for_login = None  # type: ignore[assignment]

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover - handled in main
    async_playwright = None  # type: ignore[assignment]


CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
READER_PATH_RE = re.compile(r"/web/reader/([A-Za-z0-9_-]+)")
MIN_TEXT_CHARS = 10
MIN_CJK_CHARS = 5
MAX_FIELD_STATS = 600
MAX_CANDIDATES = 30

COPY_KEYS = {
    "quote",
    "text",
    "content",
    "abstract",
    "excerpt",
    "highlight",
    "mark",
    "note",
    "comment",
}
QUOTE_MARKERS = (
    "quote",
    "excerpt",
    "abstract",
    "highlight",
    "mark",
    "note",
)
CHAPTER_UID_KEYS = {"chapteruid", "chapter_uid"}
CHAPTER_ID_KEYS = {"chapterid", "chapter_id"}
CHAPTER_TITLE_HINTS = (
    "chaptername",
    "chaptertitle",
    "chapter_name",
    "chapter_title",
)
NOTE_ID_KEYS = {"noteid", "note_id", "bookmarkid", "bookmark_id"}
BOOK_ID_KEYS = {"bookid", "book_id"}

NOTES_ENDPOINTS = {
    "underlines": "/web/book/underlines",
    "bookmarklist": "/web/book/bookmarklist",
    "review_list": "/web/review/list",
}
READINFO_ENDPOINT = "/web/book/readInfo"
SAFE_QUERY_KEYS = {
    "bookId",
    "book_id",
    "chapterUid",
    "chapter_id",
    "syncKey",
    "sync_key",
    "listType",
    "listMode",
    "mine",
}

# Installed in every document before the page script runs.  We capture the
# text that the browser is about to place on the clipboard, but store only
# counts.  It never prints or persists the copied text.
COPY_INIT_SCRIPT = r"""
(() => {
  if (window.__wereadVerifyCopyInstalled) return;
  window.__wereadVerifyCopyInstalled = true;
  window.__wereadVerifyCopyStats = [];

  const countCjk = (text) => {
    let count = 0;
    for (const ch of text) {
      if (/[㐀-䶿一-鿿豈-﫿]/.test(ch)) count++;
    }
    return count;
  };
  const countLines = (text) => {
    if (!text) return 0;
    return text.split(/\r?\n/).length;
  };
  const makeStats = (text, source, trusted) => ({
    chars: text ? text.length : 0,
    cjk: text ? countCjk(text) : 0,
    lines: text ? countLines(text) : 0,
    source: source,
    trusted: Boolean(trusted),
    at: Date.now(),
  });

  window.addEventListener('copy', (event) => {
    let clipboardText = '';
    try {
      if (event.clipboardData) {
        clipboardText = event.clipboardData.getData('text/plain') || '';
      }
    } catch (error) {}
    let selectionText = '';
    try {
      const selection = window.getSelection();
      selectionText = selection ? selection.toString() : '';
    } catch (error) {}
    const text = clipboardText || selectionText;
    window.__wereadVerifyCopyStats.push(
      makeStats(text, clipboardText ? 'clipboardData' : 'selection', event.isTrusted)
    );
  }, true);
})();
"""

COPY_INSTALL_SCRIPT = r"""
(() => {
  if (window.__wereadVerifyCopyInstalled) return true;
  window.__wereadVerifyCopyInstalled = true;
  window.__wereadVerifyCopyStats = [];
  const countCjk = (text) => {
    let count = 0;
    for (const ch of text) {
      if (/[㐀-䶿一-鿿豈-﫿]/.test(ch)) count++;
    }
    return count;
  };
  const countLines = (text) => {
    if (!text) return 0;
    return text.split(/\r?\n/).length;
  };
  window.addEventListener('copy', (event) => {
    let clipboardText = '';
    try {
      if (event.clipboardData) {
        clipboardText = event.clipboardData.getData('text/plain') || '';
      }
    } catch (error) {}
    let selectionText = '';
    try {
      const selection = window.getSelection();
      selectionText = selection ? selection.toString() : '';
    } catch (error) {}
    const text = clipboardText || selectionText;
    window.__wereadVerifyCopyStats.push({
      chars: text.length,
      cjk: countCjk(text),
      lines: countLines(text),
      source: clipboardText ? 'clipboardData' : 'selection',
      trusted: Boolean(event.isTrusted),
      at: Date.now(),
    });
  }, true);
  return true;
})();
"""


def _text_stats(text: str | None) -> dict[str, Any]:
    """Return counts only; the caller must not persist the input text."""
    if text is None:
        return {
            "readable": False,
            "chars": 0,
            "cjk": 0,
            "lines": 0,
            "sha8": None,
        }
    cjk = len(CJK_RE.findall(text))
    lines = len(text.splitlines()) if text else 0
    # FNV-1a is enough to detect "clipboard changed"; it is not a secret.
    value = 0x811C9DC5
    for char in text:
        value ^= ord(char)
        value = (value * 0x01000193) & 0xFFFFFFFF
    return {
        "readable": True,
        "chars": len(text),
        "cjk": cjk,
        "lines": lines,
        "sha8": f"{value:08x}",
    }


def _stats_ok(stats: dict[str, Any]) -> bool:
    return (
        int(stats.get("chars") or 0) >= MIN_TEXT_CHARS
        and int(stats.get("cjk") or 0) >= MIN_CJK_CHARS
    )


def _leaf_key(path: str) -> str:
    # Path may contain list indices such as ``updated[0]/chapterUid``.
    leaf = path.rsplit("/", 1)[-1]
    leaf = leaf.split("[", 1)[0]
    return leaf.strip().lower()


def _shape(value: Any, depth: int = 0) -> Any:
    """Return a content-free JSON shape."""
    if depth > 3:
        return "<depth-limit>"
    if isinstance(value, dict):
        return {
            "<object>": {
                str(key)[:80]: _shape(item, depth + 1)
                for key, item in list(value.items())[:30]
            }
        }
    if isinstance(value, list):
        return {
            "<list>": len(value),
            "items": [_shape(value[0], depth + 1)] if value else [],
        }
    if isinstance(value, str):
        return f"<str:{len(value)}>"
    if value is None:
        return "<null>"
    if isinstance(value, bool):
        return "<bool>"
    if isinstance(value, (int, float)):
        return f"<{type(value).__name__}>"
    return f"<{type(value).__name__}>"


def _summarize_payload(data: Any) -> dict[str, Any]:
    """Summarize a notes payload without retaining scalar values.

    Keys, value types, string lengths and CJK counts are safe to persist for
    schema analysis; quote text and user notes are not.
    """
    stats: dict[str, Any] = {
        "top_keys": [],
        "shape": None,
        "field_stats": [],
        "list_lengths": [],
        "quote_candidates": [],
        "quote_field_names": [],
        "chapter_uid_fields": [],
        "chapter_id_fields": [],
        "chapter_title_fields": [],
        "note_id_fields": [],
        "book_id_fields": [],
        "quote_found": False,
        "chapter_uid_found": False,
        "chapter_id_found": False,
        "chapter_title_found": False,
        "chapter_field_found": False,
        "note_id_found": False,
        "book_id_found": False,
        "item_count": 0,
    }
    if isinstance(data, dict):
        stats["top_keys"] = sorted(str(key)[:80] for key in list(data)[:40])
    stats["shape"] = _shape(data)
    counter = [0]

    def add_field(path: str, key: Any, value: Any) -> None:
        if counter[0] >= MAX_FIELD_STATS:
            return
        counter[0] += 1
        leaf = _leaf_key(path)
        key_text = str(key)[:80]
        if isinstance(value, str):
            text_stats = _text_stats(value)
            stats["field_stats"].append(
                {
                    "path": path[:180],
                    "key": key_text,
                    "type": "str",
                    "chars": text_stats["chars"],
                    "cjk": text_stats["cjk"],
                    "lines": text_stats["lines"],
                }
            )
            if (
                leaf in COPY_KEYS or any(marker in leaf for marker in QUOTE_MARKERS)
            ) and text_stats["chars"] >= MIN_TEXT_CHARS and text_stats["cjk"] >= MIN_CJK_CHARS:
                if len(stats["quote_candidates"]) < MAX_CANDIDATES:
                    stats["quote_candidates"].append(
                        {
                            "path": path[:180],
                            "key": key_text,
                            "chars": text_stats["chars"],
                            "cjk": text_stats["cjk"],
                        }
                    )
            if leaf in CHAPTER_UID_KEYS and text_stats["chars"] > 0:
                stats["chapter_uid_fields"].append(
                    {"path": path[:180], "key": key_text, "type": "str", "chars": text_stats["chars"]}
                )
            if leaf in CHAPTER_ID_KEYS and text_stats["chars"] > 0:
                stats["chapter_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": "str", "chars": text_stats["chars"]}
                )
            if any(hint in leaf for hint in CHAPTER_TITLE_HINTS) and text_stats["cjk"] >= 2:
                stats["chapter_title_fields"].append(
                    {"path": path[:180], "key": key_text, "type": "str", "chars": text_stats["chars"]}
                )
            if leaf in NOTE_ID_KEYS and text_stats["chars"] > 0:
                stats["note_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": "str", "chars": text_stats["chars"]}
                )
            if leaf in BOOK_ID_KEYS and text_stats["chars"] > 0:
                stats["book_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": "str", "chars": text_stats["chars"]}
                )
            return

        if isinstance(value, (int, float, bool)) or value is None:
            stats["field_stats"].append(
                {
                    "path": path[:180],
                    "key": key_text,
                    "type": type(value).__name__,
                    "nonempty": bool(value),
                }
            )
            if leaf in CHAPTER_UID_KEYS:
                stats["chapter_uid_fields"].append(
                    {"path": path[:180], "key": key_text, "type": type(value).__name__}
                )
            if leaf in CHAPTER_ID_KEYS:
                stats["chapter_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": type(value).__name__}
                )
            if leaf in NOTE_ID_KEYS:
                stats["note_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": type(value).__name__}
                )
            if leaf in BOOK_ID_KEYS:
                stats["book_id_fields"].append(
                    {"path": path[:180], "key": key_text, "type": type(value).__name__}
                )
            return

        if isinstance(value, list):
            stats["list_lengths"].append({"path": path[:180], "len": len(value)})
            for index, item in enumerate(value[:20]):
                walk(item, f"{path}[{index}]", depth=1)
            return

        if isinstance(value, dict):
            walk(value, path, depth=1)

    def walk(value: Any, path: str, depth: int = 0) -> None:
        if depth > 6 or counter[0] >= MAX_FIELD_STATS:
            return
        if isinstance(value, dict):
            for key, item in list(value.items())[:60]:
                child = f"{path}/{key}" if path else str(key)
                add_field(child, key, item)
        elif isinstance(value, list):
            stats["list_lengths"].append({"path": path[:180] or "<root>", "len": len(value)})
            for index, item in enumerate(value[:20]):
                walk(item, f"{path}[{index}]", depth + 1)
        else:
            add_field(path or "<root>", path or "<root>", value)

    walk(data, "")
    primary_counts: list[int] = []
    if isinstance(data, dict):
        for key in ("updated", "underlines", "reviews", "removed"):
            value = data.get(key)
            if isinstance(value, list):
                primary_counts.append(len(value))
    stats["item_count"] = (
        max(primary_counts)
        if primary_counts
        else max(
            [int(row.get("len") or 0) for row in stats["list_lengths"]] or [0]
        )
    )
    stats["quote_field_names"] = sorted(
        {row["key"] for row in stats["quote_candidates"]}
    )
    stats["chapter_uid_field_names"] = sorted(
        {row.get("key") for row in stats["chapter_uid_fields"]}
    )
    stats["chapter_id_field_names"] = sorted(
        {row.get("key") for row in stats["chapter_id_fields"]}
    )
    stats["chapter_title_field_names"] = sorted(
        {row.get("key") for row in stats["chapter_title_fields"]}
    )
    stats["note_id_field_names"] = sorted(
        {row.get("key") for row in stats["note_id_fields"]}
    )
    stats["chapter_uid_found"] = bool(stats["chapter_uid_fields"])
    stats["chapter_id_found"] = bool(stats["chapter_id_fields"])
    stats["chapter_title_found"] = bool(stats["chapter_title_fields"])
    stats["chapter_field_found"] = (
        stats["chapter_uid_found"]
        or stats["chapter_id_found"]
        or stats["chapter_title_found"]
    )
    stats["quote_found"] = bool(stats["quote_candidates"])
    stats["note_id_found"] = bool(stats["note_id_fields"])
    stats["book_id_found"] = bool(stats["book_id_fields"])
    return stats


def _notes_kind(url: str) -> str | None:
    try:
        path = urlsplit(url).path.rstrip("/")
    except ValueError:
        return None
    for kind, endpoint in NOTES_ENDPOINTS.items():
        if path == endpoint or path.endswith(endpoint):
            return kind
    return None


def _book_id_from_url(url: str) -> str | None:
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    match = READER_PATH_RE.search(path)
    return match.group(1) if match else None


def _validate_weread_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "weread.qq.com":
        raise ValueError("URL 必须是 https://weread.qq.com/... 的微信读书地址")
    return url


def _ensure_outside_repo(path: Path, label: str) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    resolved = path.expanduser().resolve()
    if resolved == repo_root or repo_root in resolved.parents:
        raise ValueError(f"{label} 不能指向仓库内目录：{resolved}")


async def _prompt(message: str) -> None:
    try:
        await asyncio.to_thread(input, message)
    except (EOFError, KeyboardInterrupt):
        print("\n（未等待手动确认，继续。）")


async def _install_copy_listener(page: Any) -> None:
    try:
        await page.evaluate(COPY_INSTALL_SCRIPT)
    except Exception as exc:
        print(f"  复制监听安装失败：{type(exc).__name__}")


async def _selection_stats(page: Any) -> dict[str, Any]:
    try:
        return await page.evaluate(
            """() => {
                const text = (() => {
                    try {
                        const selection = window.getSelection();
                        return selection ? selection.toString() : '';
                    } catch (error) { return ''; }
                })();
                let ranges = 0;
                let rects = 0;
                try {
                    const selection = window.getSelection();
                    if (selection) {
                        ranges = selection.rangeCount;
                        for (let i = 0; i < ranges; i++) {
                            rects += selection.getRangeAt(i).getClientRects().length;
                        }
                    }
                } catch (error) {}
                let cjk = 0;
                for (const ch of text) {
                    if (/[㐀-䶿一-鿿豈-﫿]/.test(ch)) cjk++;
                }
                return {
                    chars: text.length,
                    cjk: cjk,
                    lines: text ? text.split(/\\r?\\n/).length : 0,
                    ranges: ranges,
                    rects: rects,
                };
            }"""
        )
    except Exception as exc:
        return {
            "chars": 0,
            "cjk": 0,
            "lines": 0,
            "ranges": 0,
            "rects": 0,
            "error": type(exc).__name__,
        }


async def _copy_events(page: Any) -> list[dict[str, Any]]:
    """Collect copy stats from the main frame and any child frames."""
    events: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    frames = list(getattr(page, "frames", []) or [page])
    for frame in frames:
        try:
            frame_events = await frame.evaluate("window.__wereadVerifyCopyStats || []")
        except Exception:
            continue
        if not isinstance(frame_events, list):
            continue
        for event in frame_events:
            if not isinstance(event, dict):
                continue
            signature = (
                event.get("at"),
                event.get("chars"),
                event.get("cjk"),
                event.get("source"),
            )
            if signature in seen:
                continue
            seen.add(signature)
            events.append(event)
    return events


async def _clipboard_via_page(page: Any, *, focus: bool) -> dict[str, Any]:
    script = """async () => {
        try {
            const text = await navigator.clipboard.readText();
            let cjk = 0;
            for (const ch of text) {
                if (/[\\u3400-\\u4DBF\\u4E00-\\u9FFF\\uF900-\\uFAFF]/.test(ch)) cjk++;
            }
            let hash = 2166136261;
            for (let i = 0; i < text.length; i++) {
                hash ^= text.charCodeAt(i);
                hash = Math.imul(hash, 16777619);
            }
            return {
                ok: true,
                chars: text.length,
                cjk: cjk,
                lines: text ? text.split(/\\r?\\n/).length : 0,
                sha8: (hash >>> 0).toString(16).padStart(8, '0'),
            };
        } catch (error) {
            return {ok: false, error: String(error && error.name || error)};
        }
    }"""
    attempts = 1 if not focus else 2
    for attempt in range(attempts):
        if attempt:
            try:
                await page.bring_to_front()
                await asyncio.sleep(0.2)
            except Exception:
                pass
        try:
            result = await page.evaluate(script)
            if isinstance(result, dict) and result.get("ok"):
                return {
                    "readable": True,
                    "chars": int(result.get("chars") or 0),
                    "cjk": int(result.get("cjk") or 0),
                    "lines": int(result.get("lines") or 0),
                    "sha8": result.get("sha8"),
                    "via": "navigator.clipboard",
                }
        except Exception:
            continue
    return {
        "readable": False,
        "chars": 0,
        "cjk": 0,
        "lines": 0,
        "sha8": None,
        "via": None,
    }


def _clipboard_via_os() -> str | None:
    commands: list[list[str]] = []
    if sys.platform.startswith("linux"):
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.append(["wl-paste"])
        if os.environ.get("DISPLAY"):
            commands.append(["xclip", "-selection", "clipboard", "-o"])
            commands.append(["xsel", "--clipboard", "--output"])
    elif sys.platform == "darwin":
        commands.append(["pbpaste"])
    elif sys.platform.startswith("win"):
        commands.append(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Clipboard -Raw",
            ]
        )
    for command in commands:
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 and result.stdout:
            return result.stdout
    return None


async def _clipboard_stats(page: Any, *, focus: bool) -> dict[str, Any]:
    stats = await _clipboard_via_page(page, focus=focus)
    if stats.get("readable"):
        return stats
    text = await asyncio.to_thread(_clipboard_via_os)
    if text is not None:
        os_stats = _text_stats(text)
        os_stats["via"] = "os"
        return os_stats
    return stats


async def _chapter_title_stats(page: Any) -> dict[str, Any]:
    try:
        return await page.evaluate(
            """() => {
                const selectors = [
                    '.renderTargetPageInfo_header_chapterTitle',
                    '[class*="chapterTitle"]',
                    '[class*="chapter_title"]',
                ];
                for (const selector of selectors) {
                    const element = document.querySelector(selector);
                    if (!element) continue;
                    const text = (element.innerText || '').trim();
                    if (!text) continue;
                    let cjk = 0;
                    for (const ch of text) {
                        if (/[\\u3400-\\u4DBF\\u4E00-\\u9FFF\\uF900-\\uFAFF]/.test(ch)) cjk++;
                    }
                    return {chars: text.length, cjk: cjk, selector: selector};
                }
                return {chars: 0, cjk: 0, selector: null};
            }"""
        )
    except Exception as exc:
        return {"chars": 0, "cjk": 0, "selector": None, "error": type(exc).__name__}


def _safe_query(url: str) -> dict[str, str]:
    """Return only known-safe query values (book/chapter/sync ids, not secrets)."""
    try:
        query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    except ValueError:
        return {}
    return {key: value for key, value in query.items() if key in SAFE_QUERY_KEYS}


def _book_id_path_score(path: str) -> int:
    lowered = path.lower()
    if "bookinfo/bookid" in lowered or "bookinfo/book_id" in lowered:
        return 0
    if lowered in {"bookid", "book_id", "book/bookid", "book/book_id"}:
        return 1
    if "updated[0]/bookid" in lowered or "updated[0]/book_id" in lowered:
        return 2
    if "chapters[0]/bookid" in lowered or "chapters[0]/book_id" in lowered:
        return 3
    return 4


def _extract_book_id(data: Any) -> str | None:
    """Find the API book id without retaining any other scalar value."""
    if not isinstance(data, (dict, list)):
        return None
    candidates: list[tuple[int, str]] = []

    def walk(value: Any, path: str, depth: int = 0) -> None:
        if depth > 5 or len(candidates) >= 30:
            return
        if isinstance(value, dict):
            for key, item in list(value.items())[:60]:
                child = f"{path}/{key}" if path else str(key)
                if key.lower() in BOOK_ID_KEYS and isinstance(item, (str, int)):
                    text = str(item)
                    if text:
                        candidates.append((_book_id_path_score(child), text))
                walk(item, child, depth + 1)
        elif isinstance(value, list):
            for index, item in enumerate(value[:10]):
                walk(item, f"{path}[{index}]", depth + 1)

    walk(data, "")
    if not candidates:
        return None
    return min(candidates, key=lambda row: row[0])[1]


def _is_readinfo_url(url: str) -> bool:
    try:
        return urlsplit(url).path.rstrip("/") == READINFO_ENDPOINT
    except ValueError:
        return False


async def _capture_readinfo_response(
    response: Any,
    resolved: dict[str, Any],
) -> None:
    if not _is_readinfo_url(response.url):
        return
    query_id = _safe_query(response.url).get("bookId") or _safe_query(
        response.url
    ).get("book_id")
    if query_id:
        resolved["value"] = query_id
        resolved["source"] = "readInfo_query"
    try:
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type.lower():
            return
        data = await response.json()
    except Exception:
        return
    value = _extract_book_id(data)
    if value:
        resolved["value"] = value
        resolved["source"] = "readInfo"


async def _capture_notes_response(
    response: Any,
    captures: list[dict[str, Any]],
    resolved: dict[str, Any],
) -> None:
    kind = _notes_kind(response.url)
    if kind is None:
        return
    record: dict[str, Any] = {
        "kind": kind,
        "source": "auto",
        "path": _safe_path(response.url) if _safe_path else urlsplit(response.url).path,
        "query": _safe_query(response.url),
        "query_keys": sorted(_safe_query(response.url)),
        "status": response.status,
        "content_type": response.headers.get("content-type", ""),
        "body_size": None,
        "summary": None,
        "raw_url": response.url,
        "error": None,
    }
    try:
        body = await response.body()
        record["body_size"] = len(body)
        text = body.decode("utf-8", errors="replace")
        if "json" not in record["content_type"].lower() and not text.lstrip().startswith(("{", "[")):
            record["error"] = "not_json"
        else:
            data = json.loads(text)
            record["summary"] = _summarize_payload(data)
            if resolved.get("value") is None and kind == "bookmarklist":
                value = _extract_book_id(data)
                if value:
                    resolved["value"] = value
                    resolved["source"] = "bookmarklist"
    except Exception as exc:
        record["error"] = type(exc).__name__
    captures.append(record)


async def _fetch_notes_json(page: Any, url: str) -> dict[str, Any]:
    absolute = url if url.startswith(WEREAD_ORIGIN) else urljoin(WEREAD_ORIGIN, url)
    result = await page.evaluate(
        """async (url) => {
            try {
                const response = await fetch(url, {credentials: 'include', cache: 'no-store'});
                const contentType = response.headers.get('content-type') || '';
                const text = await response.text();
                let data = null;
                let parseError = null;
                const trimmed = text.trimStart();
                if (contentType.toLowerCase().includes('json') || trimmed.startsWith('{') || trimmed.startsWith('[')) {
                    try { data = JSON.parse(text); } catch (error) { parseError = String(error && error.name || error); }
                }
                return {
                    status: response.status,
                    contentType: contentType,
                    bodySize: text.length,
                    data: data,
                    parseError: parseError,
                };
            } catch (error) {
                return {status: 0, contentType: '', bodySize: 0, data: null, error: String(error && error.name || error)};
            }
        }""",
        absolute,
    )
    if not isinstance(result, dict):
        return {"status": 0, "content_type": "", "body_size": 0, "summary": None, "error": "bad_result"}
    summary = None
    if isinstance(result.get("data"), (dict, list)):
        summary = _summarize_payload(result["data"])
    return {
        "status": int(result.get("status") or 0),
        "content_type": str(result.get("contentType") or ""),
        "body_size": int(result.get("bodySize") or 0),
        "summary": summary,
        "error": result.get("error") or result.get("parseError"),
    }


def _record_book_id(record: dict[str, Any]) -> str | None:
    raw_url = record.get("raw_url")
    if not raw_url:
        return None
    try:
        query = dict(parse_qsl(urlsplit(str(raw_url)).query, keep_blank_values=True))
    except ValueError:
        return None
    return query.get("bookId") or query.get("book_id")


def _record_matches_book(record: dict[str, Any], book_id: str) -> bool:
    record_book_id = _record_book_id(record)
    return record_book_id is None or record_book_id == book_id


def _notes_fetch_url(kind: str, book_id: str, captures: list[dict[str, Any]]) -> str:
    for record in reversed(captures):
        if (
            record.get("kind") == kind
            and record.get("raw_url")
            and _record_matches_book(record, book_id)
        ):
            return str(record["raw_url"])
    endpoint = NOTES_ENDPOINTS[kind]
    params: dict[str, str] = {"bookId": book_id}
    if kind == "bookmarklist":
        params["syncKey"] = "0"
    elif kind == "review_list":
        params.update(
            {"listType": "11", "listMode": "3", "syncKey": "0", "mine": "1"}
        )
    return f"{WEREAD_ORIGIN}{endpoint}?{urlencode(params)}"


def _analyze_notes_record(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    summary = record.get("summary") or {}
    result = {
        "source": record.get("source"),
        "path": record.get("path"),
        "query": record.get("query") or {},
        "query_keys": record.get("query_keys") or [],
        "status": record.get("status"),
        "content_type": record.get("content_type"),
        "body_size": record.get("body_size"),
        "error": record.get("error"),
        "item_count": summary.get("item_count", 0),
        "top_keys": summary.get("top_keys", []),
        "quote_found": bool(summary.get("quote_found")),
        "quote_field_names": summary.get("quote_field_names", []),
        "chapter_uid_found": bool(summary.get("chapter_uid_found")),
        "chapter_uid_field_names": sorted(
            {row.get("key") for row in summary.get("chapter_uid_fields", [])}
        ),
        "chapter_id_found": bool(summary.get("chapter_id_found")),
        "chapter_id_field_names": sorted(
            {row.get("key") for row in summary.get("chapter_id_fields", [])}
        ),
        "chapter_title_found": bool(summary.get("chapter_title_found")),
        "chapter_title_field_names": sorted(
            {row.get("key") for row in summary.get("chapter_title_fields", [])}
        ),
        "note_id_found": bool(summary.get("note_id_found")),
        "note_id_field_names": sorted(
            {row.get("key") for row in summary.get("note_id_fields", [])}
        ),
        "book_id_found": bool(summary.get("book_id_found")),
        "chapter_field_found": bool(summary.get("chapter_field_found")),
        "summary": summary,
    }
    result["strict_ok"] = bool(
        200 <= int(result["status"] or 0) < 300
        and result["quote_found"]
        and result["chapter_uid_found"]
    )
    result["usable_ok"] = bool(
        200 <= int(result["status"] or 0) < 300
        and result["quote_found"]
        and (
            result["chapter_uid_found"]
            or result["chapter_id_found"]
            or result["chapter_title_found"]
        )
    )
    return result


def _best_notes_record(
    kind: str,
    auto_records: list[dict[str, Any]],
    explicit: dict[str, Any] | None,
    book_id: str,
) -> dict[str, Any] | None:
    candidates = [
        record
        for record in auto_records
        if record.get("kind") == kind and _record_matches_book(record, book_id)
    ]
    if explicit is not None:
        expected_keys = ["bookId", "syncKey"]
        if kind == "review_list":
            expected_keys.extend(["listType", "listMode", "mine"])
        elif kind == "underlines":
            expected_keys = ["bookId"]
        candidates.append(
            {
                "kind": kind,
                "source": "fetch",
                "path": NOTES_ENDPOINTS[kind],
                "query": {},
                "query_keys": expected_keys,
                "status": explicit.get("status"),
                "content_type": explicit.get("content_type"),
                "body_size": explicit.get("body_size"),
                "summary": explicit.get("summary"),
                "raw_url": None,
                "error": explicit.get("error"),
            }
        )
    if not candidates:
        return None

    def score(record: dict[str, Any]) -> tuple[int, int, int, int, int]:
        summary = record.get("summary") or {}
        status_ok = 1 if 200 <= int(record.get("status") or 0) < 300 else 0
        strict = 1 if summary.get("quote_found") and summary.get("chapter_uid_found") else 0
        usable = 1 if summary.get("quote_found") and summary.get("chapter_field_found") else 0
        quote = 1 if summary.get("quote_found") else 0
        return (strict, usable, quote, status_ok, int(summary.get("item_count") or 0))

    return max(candidates, key=score)


async def _run_copy_test(page: Any) -> dict[str, Any]:
    print()
    print("=== 测试 1/2：选中正文 + Ctrl+C ===")
    print("请在脚本当前打开的微信读书阅读页中，用鼠标选中一段正文（建议 20 字以上），")
    print("按 Ctrl+C 复制；然后回到终端按 Enter。")
    print("注意：脚本只记录字符数/中文数/是否变化，不保存复制内容。")
    await page.bring_to_front()
    await _install_copy_listener(page)
    selection_before = await _selection_stats(page)
    clipboard_before = await _clipboard_stats(page, focus=True)
    await _prompt("完成复制后按 Enter...")

    events = await _copy_events(page)
    auto_copy = False
    if not events:
        # If the user's Ctrl+C did not reach the page, try the same shortcut
        # through Playwright while the selection is still present.  This is a
        # diagnostic fallback, not the primary test.
        auto_copy = True
        try:
            await page.bring_to_front()
            await page.keyboard.press("Control+C")
            await asyncio.sleep(0.4)
            events = await _copy_events(page)
        except Exception:
            pass

    await asyncio.sleep(0.2)
    selection_after = await _selection_stats(page)
    clipboard_after = await _clipboard_stats(page, focus=True)
    changed = bool(
        clipboard_after.get("readable")
        and (
            not clipboard_before.get("readable")
            or clipboard_after.get("sha8") != clipboard_before.get("sha8")
        )
    )
    selection_ok = _stats_ok(selection_after) or _stats_ok(selection_before)
    copy_event_ok = any(_stats_ok(event) for event in events if isinstance(event, dict))
    clipboard_ok = bool(_stats_ok(clipboard_after) and changed)
    copy_ok = bool(copy_event_ok or clipboard_ok)
    channels: list[str] = []
    if selection_ok:
        channels.append("dom_selection")
    if copy_event_ok:
        channels.append("copy_event")
    if clipboard_ok:
        channels.append("clipboard")
    return {
        "selection_before": selection_before,
        "selection_after": selection_after,
        "copy_events": events,
        "clipboard_before": clipboard_before,
        "clipboard_after": clipboard_after,
        "clipboard_changed": changed,
        "auto_copy_attempted": auto_copy,
        "selection_ok": selection_ok,
        "copy_event_ok": copy_event_ok,
        "clipboard_ok": clipboard_ok,
        "copy_ok": copy_ok,
        "channels": channels,
    }


async def _run_highlight_test(
    page: Any,
    book_id: str,
    captures: list[dict[str, Any]],
    capture_tasks: set[asyncio.Task[Any]],
    verbose: bool,
) -> dict[str, Any]:
    print()
    print("=== 测试 2/2：划线同步 ===")
    print("请回到同一个微信读书阅读页，选中一段正文并点击工具栏的“划线”（高亮）。")
    print("完成后回到终端按 Enter。")
    print("注意：脚本只报告接口字段名/长度，不保存划线原文。")
    await _prompt("完成划线后按 Enter...")
    await asyncio.sleep(1.5)
    pending = list(capture_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    explicit: dict[str, dict[str, Any]] = {}
    for kind in NOTES_ENDPOINTS:
        url = _notes_fetch_url(kind, book_id, captures)
        try:
            explicit[kind] = await _fetch_notes_json(page, url)
        except Exception as exc:
            explicit[kind] = {
                "status": 0,
                "content_type": "",
                "body_size": 0,
                "summary": None,
                "error": type(exc).__name__,
            }

    result: dict[str, Any] = {
        "auto_capture_count": len(captures),
        "notes": {},
        "primary_endpoint": "bookmarklist",
        "highlight_ok": False,
        "strict_ok": False,
    }
    for kind in NOTES_ENDPOINTS:
        chosen = _best_notes_record(kind, captures, explicit.get(kind), book_id)
        result["notes"][kind] = _analyze_notes_record(chosen)
    # The quote-bearing highlight source is /web/book/bookmarklist.  The
    # /web/book/underlines endpoint only exposes chapterUid + ranges
    # (range/count/score/type), so it can support anchoring but cannot supply
    # the selected text.  Verdict therefore follows bookmarklist.
    bookmarklist = result["notes"].get("bookmarklist") or {}
    underlines = result["notes"].get("underlines") or {}
    result["highlight_ok"] = bool(bookmarklist.get("usable_ok"))
    result["strict_ok"] = bool(bookmarklist.get("strict_ok"))
    result["bookmarklist_quote_ok"] = bool(bookmarklist.get("quote_found"))
    result["bookmarklist_chapter_uid_ok"] = bool(
        bookmarklist.get("chapter_uid_found")
    )
    result["underlines_range_ok"] = bool(
        (underlines.get("chapter_uid_found") or underlines.get("chapter_field_found"))
        and int(underlines.get("item_count") or 0) > 0
    )
    result["underlines_quote_found"] = bool(underlines.get("quote_found"))
    result["supporting_endpoints_usable"] = any(
        bool((analyzed or {}).get("usable_ok"))
        for kind, analyzed in result["notes"].items()
        if kind not in {"bookmarklist", "underlines"}
    )
    result["quote_found"] = bool(bookmarklist.get("quote_found"))
    result["chapter_uid_found"] = bool(bookmarklist.get("chapter_uid_found"))
    result["chapter_id_found"] = bool(bookmarklist.get("chapter_id_found"))
    result["chapter_title_found"] = bool(bookmarklist.get("chapter_title_found"))
    result["chapter_field_found"] = bool(bookmarklist.get("chapter_field_found"))
    result["note_id_found"] = bool(bookmarklist.get("note_id_found"))

    for kind, analyzed in result["notes"].items():
        if analyzed is None:
            print(f"  {kind}: 无响应")
            continue
        print(
            f"  {kind}: source={analyzed['source']} status={analyzed['status']} "
            f"items={analyzed['item_count']} quote={analyzed['quote_found']} "
            f"chapterUid={analyzed['chapter_uid_found']} "
            f"chapterId={analyzed['chapter_id_found']} "
            f"chapterTitle={analyzed['chapter_title_found']}"
        )
        if verbose:
            print(f"    query={analyzed.get('query')}")
            print(f"    top_keys={analyzed['top_keys']}")
            print(f"    quote_fields={analyzed['quote_field_names']}")
            print(f"    chapter_uid_fields={analyzed['chapter_uid_field_names']}")
            print(f"    chapter_id_fields={analyzed['chapter_id_field_names']}")
            print(f"    summary={json.dumps(analyzed['summary'], ensure_ascii=False)[:2000]}")
    print(
        "  -> 主数据源=bookmarklist "
        f"quote_ok={result['bookmarklist_quote_ok']} "
        f"chapterUid_ok={result['bookmarklist_chapter_uid_ok']} "
        f"underlines_range_ok={result['underlines_range_ok']} "
        f"underlines_quote={result['underlines_quote_found']}"
    )
    return result


def _verdict(copy_result: dict[str, Any], highlight_result: dict[str, Any]) -> dict[str, Any]:
    copy_skipped = bool(copy_result.get("skipped"))
    copy_ok = bool(copy_result.get("copy_ok"))
    selection_ok = bool(copy_result.get("selection_ok"))
    highlight_ok = bool(highlight_result.get("highlight_ok"))
    strict_ok = bool(highlight_result.get("strict_ok"))
    channels = {
        "paste": copy_ok,
        "desktop_browser_selection": selection_ok or copy_ok,
        "highlight_sync": highlight_ok,
        "highlight_sync_strict_chapter_uid": strict_ok,
    }
    if copy_skipped and strict_ok:
        status = "highlight_ok_copy_skipped"
        summary = (
            "划线同步通过（bookmarklist quote + chapterUid）；"
            "复制测试本次跳过，请结合上一次 copy 报告判断。"
        )
    elif copy_skipped and highlight_ok:
        status = "highlight_partial_copy_skipped"
        summary = "划线 quote 可用但缺少 chapterUid；复制测试本次跳过。"
    elif copy_skipped:
        status = "copy_skipped_highlight_not_verified"
        summary = "复制与划线本次均未验证；请重跑完整脚本。"
    elif copy_ok and strict_ok:
        status = "copy_and_highlight_ok"
        summary = (
            "复制与划线同步均通过；粘贴、内置浏览器和划线同步均可行。"
            "划线 quote/chapterUid 来自 /web/book/bookmarklist，"
            "/web/book/underlines 仅提供 range。"
        )
    elif copy_ok and highlight_ok:
        status = "copy_ok_highlight_partial"
        summary = "复制通过；划线 quote 可用但缺少 chapterUid（实现时仍需章节映射）。"
    elif copy_ok:
        status = "copy_only"
        summary = "复制通过；划线接口未返回可用的 quote + 章节字段，划线同步暂不可用。"
    elif selection_ok and strict_ok:
        status = "selection_and_highlight_ok"
        summary = "DOM 选中可用但 Ctrl+C 未复制；划线同步通过。桌面内置浏览器可用选中捕获，网页粘贴需手工复制。"
    elif selection_ok:
        status = "selection_only"
        summary = "DOM 选中可用但 Ctrl+C 未复制；划线同步字段不完整。桌面内置浏览器可捕获选中，网页粘贴需手工。"
    elif strict_ok:
        status = "highlight_only"
        summary = "划线同步通过（bookmarklist）；复制/选中被 canvas 拦截，划线同步成为主通道。"
    elif highlight_ok:
        status = "highlight_partial_only"
        summary = "划线接口可用但不满足严格字段；复制/选中也不可用。"
    else:
        status = "both_blocked"
        summary = "复制/选中与划线同步均未通过；只能手工粘贴/键入，或需要重新评估。"
    return {
        "status": status,
        "summary": summary,
        "copy_ok": copy_ok,
        "selection_ok": selection_ok,
        "highlight_ok": highlight_ok,
        "highlight_strict_ok": strict_ok,
        "channels": channels,
    }


def _print_report_summary(report: dict[str, Any], report_path: Path) -> None:
    copy_result = report.get("copy_test") or {}
    highlight_result = report.get("highlight_test") or {}
    verdict = report.get("verdict") or {}
    print()
    print("=== 验证结果（不含正文） ===")
    if copy_result.get("skipped"):
        print("复制测试: 已跳过")
    else:
        print("复制测试:")
        print(
            f"  DOM 选中: chars={copy_result.get('selection_after', {}).get('chars')} "
            f"cjk={copy_result.get('selection_after', {}).get('cjk')} "
            f"rects={copy_result.get('selection_after', {}).get('rects')}"
        )
        events = copy_result.get("copy_events") or []
        print(f"  copy 事件: n={len(events)}")
        for event in events[:3]:
            print(
                f"    - chars={event.get('chars')} cjk={event.get('cjk')} "
                f"lines={event.get('lines')} source={event.get('source')} "
                f"trusted={event.get('trusted')}"
            )
        after = copy_result.get("clipboard_after") or {}
        print(
            f"  剪贴板: readable={after.get('readable')} chars={after.get('chars')} "
            f"cjk={after.get('cjk')} changed={copy_result.get('clipboard_changed')} "
            f"via={after.get('via')}"
        )
        print(
            f"  -> selection_ok={copy_result.get('selection_ok')} "
            f"copy_event_ok={copy_result.get('copy_event_ok')} "
            f"clipboard_ok={copy_result.get('clipboard_ok')} "
            f"copy_ok={copy_result.get('copy_ok')}"
        )
    if highlight_result.get("skipped"):
        print("划线测试: 已跳过")
    else:
        print("划线测试:")
        for kind, analyzed in (highlight_result.get("notes") or {}).items():
            if not analyzed:
                print(f"  {kind}: 无响应")
                continue
            print(
                f"  {kind}: source={analyzed.get('source')} "
                f"query={analyzed.get('query')} "
                f"status={analyzed.get('status')} items={analyzed.get('item_count')} "
                f"quote={analyzed.get('quote_found')} "
                f"chapterUid={analyzed.get('chapter_uid_found')} "
                f"chapterId={analyzed.get('chapter_id_found')} "
                f"chapterTitle={analyzed.get('chapter_title_found')}"
            )
            print(
                f"    quote_fields={analyzed.get('quote_field_names')} "
                f"chapter_uid_fields={analyzed.get('chapter_uid_field_names')} "
                f"chapter_id_fields={analyzed.get('chapter_id_field_names')} "
                f"chapter_title_fields={analyzed.get('chapter_title_field_names')}"
            )
        print(
            f"  -> highlight_ok={highlight_result.get('highlight_ok')} "
            f"strict_chapter_uid={highlight_result.get('strict_ok')} "
            f"primary={highlight_result.get('primary_endpoint')} "
            f"underlines_range_ok={highlight_result.get('underlines_range_ok')}"
        )
    print()
    print(f"VERDICT: {verdict.get('status')}")
    print(verdict.get("summary") or "")
    print(f"脱敏报告: {report_path}")
    print("提示：报告和浏览器 profile 都只留在本机；验证完成后请删除。")


async def _wait_for_api_book_id(
    resolved: dict[str, Any],
    captures: list[dict[str, Any]],
    timeout: float = 20.0,
) -> str | None:
    """Wait for the numeric API book id used by the notes endpoints.

    The reader URL carries the public ``web_book_id`` (24 alphanumeric
    characters), while note APIs expect the numeric ``api_book_id`` seen in
    ``/web/book/readInfo`` and the reader's own API requests.  Resolve it from
    the response body first, then from a captured notes request query.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = resolved.get("value")
        if value:
            return str(value)
        for record in reversed(captures):
            value = _record_book_id(record)
            if value:
                resolved["value"] = value
                resolved["source"] = "captured_query"
                return value
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(0.5)


async def _find_reader_page(context: Any, preferred: Any) -> Any:
    candidates = []
    for page in context.pages:
        try:
            if "/web/reader/" in page.url:
                candidates.append(page)
        except Exception:
            continue
    if preferred is not None:
        try:
            if "/web/reader/" in preferred.url:
                candidates.insert(0, preferred)
        except Exception:
            pass
    return candidates[0] if candidates else preferred


async def _verify(args: argparse.Namespace) -> int:
    if async_playwright is None:
        print("缺少 playwright。请先安装：")
        print("  python -m pip install playwright")
        print("  python -m playwright install chromium")
        return 2
    if _wait_for_login is None or _safe_path is None:
        print("无法导入 scripts/probe_weread_login.py；请在仓库根目录运行本脚本。")
        return 2

    report_path = (
        Path(args.report).expanduser().resolve()
        if args.report
        else Path(tempfile.gettempdir()) / "weread-selection-verify.json"
    )
    _ensure_outside_repo(report_path, "--report")

    if args.profile_dir:
        profile_dir = Path(args.profile_dir).expanduser().resolve()
        _ensure_outside_repo(profile_dir, "--profile-dir")
        try:
            profile_dir.mkdir(parents=True, exist_ok=True)
            profile_dir.chmod(0o700)
        except OSError as exc:
            print(f"无法创建 --profile-dir：{type(exc).__name__}")
            return 2
        keep_profile = not args.cleanup_profile
    else:
        profile_dir = Path(tempfile.mkdtemp(prefix="weread-verify-"))
        keep_profile = False

    context: Any = None
    exit_code = 1
    captures: list[dict[str, Any]] = []
    capture_tasks: set[asyncio.Task[Any]] = set()
    resolved_api_book_id: dict[str, Any] = {"value": None, "source": None}
    login_info: dict[str, Any] | None = None
    cookie_names: list[str] = []
    copy_result: dict[str, Any] = {"skipped": True}
    highlight_result: dict[str, Any] = {"skipped": True}
    reader_page: Any = None
    reader_record: dict[str, Any] = {}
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

            try:
                await context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin=WEREAD_ORIGIN,
                )
            except Exception as exc:
                print(
                    "警告：无法授予剪贴板权限"
                    f"（{type(exc).__name__}）；将使用 copy 事件/系统剪贴板回退。"
                )
            await context.add_init_script(COPY_INIT_SCRIPT)

            def on_response(response: Any) -> None:
                if _is_readinfo_url(response.url):
                    task = asyncio.create_task(
                        _capture_readinfo_response(response, resolved_api_book_id)
                    )
                elif _notes_kind(response.url) is not None:
                    task = asyncio.create_task(
                        _capture_notes_response(
                            response,
                            captures,
                            resolved_api_book_id,
                        )
                    )
                else:
                    return
                capture_tasks.add(task)
                task.add_done_callback(capture_tasks.discard)

            context.on("response", on_response)
            page = context.pages[0] if context.pages else await context.new_page()
            print("[1/3] 打开微信读书登录页...")
            await page.goto(WEREAD_ORIGIN, wait_until="domcontentloaded", timeout=30_000)
            if args.headless:
                print("警告：headless 模式无法人工选中/复制；复制测试结果可能不可用。")
            print("请用手机微信扫描浏览器中的二维码并确认登录（如未显示，请点击页面上的登录入口）。")
            login_info, cookie_names = await _wait_for_login(page, context, args.timeout)
            if login_info is None:
                print(f"登录未在 {args.timeout}s 内完成。")
                exit_code = 2
                return exit_code
            print(
                "登录成功："
                f"userInfo status={login_info.get('status')} "
                f"keys={login_info.get('keys') or []}"
            )
            print(f"会话 Cookie 名称（仅名称）：{cookie_names}")
            print()

            if args.open_url:
                open_url = _validate_weread_url(args.open_url.strip())
                print(f"[2/3] 自动打开阅读页: {_safe_path(open_url)}")
                try:
                    await page.goto(open_url, wait_until="domcontentloaded", timeout=30_000)
                except Exception as exc:
                    print(f"自动打开失败（{type(exc).__name__}）；请在浏览器中手动打开书。")
                await asyncio.sleep(3.0)
                reader_page = page
            else:
                await page.goto(f"{WEREAD_ORIGIN}/web/shelf", wait_until="domcontentloaded")
                print("[2/3] 请在浏览器中打开一本书并进入正文页，然后回到终端按 Enter。")
                await _prompt("打开书的正文页后按 Enter...")
                reader_page = await _find_reader_page(context, page)

            for attempt in range(3):
                reader_page = await _find_reader_page(context, reader_page or page)
                if reader_page is not None:
                    try:
                        book_id = _book_id_from_url(reader_page.url)
                    except Exception:
                        book_id = None
                    if book_id:
                        break
                print("未识别到阅读页 URL（/web/reader/<book-id>）。")
                if attempt < 2:
                    print("请在浏览器中打开一本书的正文页，然后回到终端按 Enter。")
                    await _prompt("打开书的正文页后按 Enter...")
            else:
                print("无法识别 book_id；请用 --open-url 传入阅读页地址。")
                exit_code = 2
                return exit_code

            web_book_id = book_id
            try:
                await reader_page.bring_to_front()
            except Exception:
                pass
            reader_record = {
                "path": _safe_path(reader_page.url),
                "book_id_present": True,
                "web_book_id_present": bool(web_book_id),
                "api_book_id_present": False,
                "id_model": "web_book_id_in_url_api_book_id_in_requests",
                "chapter_title": await _chapter_title_stats(reader_page),
            }
            print(f"[3/3] 阅读页: {reader_record['path']}")
            print(
                f"      章节标题: chars={reader_record['chapter_title'].get('chars')} "
                f"cjk={reader_record['chapter_title'].get('cjk')} "
                f"selector={reader_record['chapter_title'].get('selector')}"
            )

            if not args.skip_copy:
                try:
                    copy_result = await _run_copy_test(reader_page)
                except Exception as exc:
                    copy_result = {
                        "skipped": False,
                        "error": type(exc).__name__,
                        "selection_ok": False,
                        "copy_event_ok": False,
                        "clipboard_ok": False,
                        "copy_ok": False,
                        "channels": [],
                    }
                    print(f"复制测试失败：{type(exc).__name__}")
            api_book_id = await _wait_for_api_book_id(
                resolved_api_book_id,
                captures,
                timeout=10.0,
            )
            reader_record["api_book_id_present"] = bool(api_book_id)
            reader_record["api_book_id_source"] = resolved_api_book_id.get("source")
            if api_book_id:
                print(
                    "      API bookId 已解析："
                    f"source={resolved_api_book_id.get('source')} "
                    f"numeric={api_book_id.isdigit()}"
                )
            else:
                print(
                    "      警告：未能解析 API bookId（阅读页未出现 readInfo / "
                    "bookmarklist 请求）；划线测试可能无法调用接口。"
                )

            if not args.skip_highlight and api_book_id:
                try:
                    highlight_result = await _run_highlight_test(
                        reader_page,
                        str(api_book_id),
                        captures,
                        capture_tasks,
                        args.verbose,
                    )
                except Exception as exc:
                    highlight_result = {
                        "skipped": False,
                        "error": type(exc).__name__,
                        "notes": {},
                        "highlight_ok": False,
                        "strict_ok": False,
                    }
                    print(f"划线测试失败：{type(exc).__name__}")
            elif not args.skip_highlight:
                highlight_result = {
                    "skipped": False,
                    "error": "api_book_id_missing",
                    "notes": {},
                    "highlight_ok": False,
                    "strict_ok": False,
                }
                print("划线测试未运行：缺少 API bookId。")

            report = {
                "tool": "verify_weread_selection",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "login": {
                    "ok": True,
                    "userinfo_status": login_info.get("status"),
                    "userinfo_keys": login_info.get("keys") or [],
                    "cookie_names": cookie_names,
                },
                "reader": reader_record,
                "copy_test": copy_result,
                "highlight_test": highlight_result,
                "verdict": _verdict(copy_result, highlight_result),
                "notes": [
                    "No book text, quote text, cookie values, or user ids are stored in this report.",
                    "Delete the report and browser profile after verification.",
                ],
            }
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                report_path.chmod(0o600)
            except OSError:
                pass
            _print_report_summary(report, report_path)
            verdict = report["verdict"]
            if copy_result.get("skipped") or highlight_result.get("skipped"):
                exit_code = 0
            else:
                exit_code = 0 if verdict.get("status") == "copy_and_highlight_ok" else 1
            return exit_code
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if not keep_profile:
            shutil.rmtree(profile_dir, ignore_errors=True)
        else:
            print(f"浏览器 profile 已保留（内含登录态）：{profile_dir}")
            print(f"验证完成后删除：rm -rf {profile_dir}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify WeRead selection copy and highlight-sync APIs locally.",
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
        help="run headless (copy/selection tests require a visible browser)",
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
        help="optional WeRead reader URL, e.g. https://weread.qq.com/web/reader/<book-id>",
    )
    parser.add_argument(
        "--profile-dir",
        default="",
        help="persistent browser profile directory outside the repo (kept for reuse)",
    )
    parser.add_argument(
        "--cleanup-profile",
        action="store_true",
        help="delete the supplied --profile-dir on exit",
    )
    parser.add_argument(
        "--report",
        default="",
        help="path for the sanitized JSON report (default: <tmp>/weread-selection-verify.json)",
    )
    parser.add_argument(
        "--skip-copy",
        action="store_true",
        help="skip the interactive copy test",
    )
    parser.add_argument(
        "--skip-highlight",
        action="store_true",
        help="skip the interactive highlight test",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print field summaries while running",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        return asyncio.run(_verify(args))
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as exc:
        message = str(exc)
        print(f"验证失败：{type(exc).__name__}: {message}")
        if "Executable doesn't exist" in message or "playwright install" in message:
            print("请先安装浏览器：python -m playwright install chromium")
        elif "display" in message.lower() or "xserver" in message.lower():
            print("当前环境没有图形显示；请在本地桌面运行。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
