/**
 * WereadCore — shared pure helpers for the「发送到 DeepTutor」Chrome extension.
 *
 * This file is a plain UMD module so it runs in three places:
 *  - the MV3 service worker (classic) via `importScripts("core.js")`,
 *  - the content script (isolated world) as a declared script,
 *  - Node's test runner via `require("./core.js")`.
 *
 * It deliberately holds no chrome.* APIs and no DOM access, so every branch
 * is testable with `node:test`. The book id comes from the page URL only —
 * this is the *web_book_id* (page/material identity). The numeric api_book_id
 * is never guessed here; the backend resolves or skips it (dual-ID rule).
 */
(function (root, factory) {
  if (typeof module !== "undefined" && module.exports) {
    module.exports = factory();
  } else {
    root.WereadCore = factory();
  }
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const DEFAULT_BASE_URL = "http://127.0.0.1:8001";
  const MAX_QUOTE_CHARS = 2000;
  // Auto-send only fires when the captured passage is at least this long —
  // short copies (a single word, an id…) are almost never an intended send.
  const MIN_AUTO_SEND_CHARS = 15;

  // Known non-id path segments in weread.qq.com reader/book URLs.
  const _NON_ID_SEGMENTS = new Set([
    "web",
    "reader",
    "bookDetail",
    "appReader",
    "shelf",
    "notes",
    "review",
    "booklist",
    "browse",
    "search",
    "login",
    "settings",
    "share",
  ]);

  function isWereadUrl(url) {
    if (!url) return false;
    try {
      const parsed = new URL(url);
      return parsed.protocol === "https:" && parsed.hostname === "weread.qq.com";
    } catch (_err) {
      return false;
    }
  }

  /**
   * Extract the 24-character web_book_id from a weread.qq.com URL.
   * Reader URLs look like `https://weread.qq.com/web/reader/<id>`.
   * Returns null when the URL is not a book page (shelf, search, login…).
   */
  function parseBookId(url) {
    if (!isWereadUrl(url)) return null;
    let path = "/";
    try {
      path = new URL(url).pathname;
    } catch (_err) {
      return null;
    }
    const segments = path.split("/").filter(Boolean);
    // Prefer the canonical 24-char id; fall back to a plausible alphanumeric
    // book id segment (some older books use shorter ids).
    for (const segment of segments) {
      if (/^[A-Za-z0-9]{24}$/.test(segment)) return segment;
    }
    for (let i = segments.length - 1; i >= 0; i--) {
      const segment = segments[i];
      if (
        /^[A-Za-z0-9]{8,32}$/.test(segment) &&
        !_NON_ID_SEGMENTS.has(segment)
      ) {
        return segment;
      }
    }
    return null;
  }

  /** Trim and cap the quote to the backend's MAX_QUOTE_CHARS (2000). */
  function sanitizeQuote(text) {
    const value = String(text || "").trim();
    return value.slice(0, MAX_QUOTE_CHARS);
  }

  /** True when the host is loopback (already covered by ``host_permissions``). */
  function isLoopbackHost(hostname) {
    const host = String(hostname || "").replace(/^\[|\]$/g, "").toLowerCase();
    return host === "localhost" || host === "127.0.0.1" || host === "::1";
  }

  /**
   * Chrome match pattern for the *host* of a base URL, in the form
   * ``<scheme>://<hostname>/*``. Match patterns carry no port, so ``:8001`` is
   * dropped. Used by the options page to request a runtime host permission for
   * a non-loopback (LAN) backend; loopback hosts already have it. Returns null
   * for an unparseable or non-http(s) URL.
   */
  function hostPatternForUrl(baseUrl) {
    try {
      const url = new URL(String(baseUrl || ""));
      const scheme = url.protocol; // "http:" | "https:"
      if (scheme !== "http:" && scheme !== "https:") return null;
      if (!url.hostname) return null;
      return `${scheme}//${url.hostname}/*`;
    } catch (_err) {
      return null;
    }
  }

  /**
   * Build the selection payload the backend's SelectionIngestService expects.
   * `source` is forced to "extension" client-side too (the backend enforces it
   * again — a hostile client cannot spoof another source).
   */
  function buildSelectionPayload({ quote, url, chapterTitle, note }) {
    return {
      quote: sanitizeQuote(quote || ""),
      book_id: parseBookId(url || "") || "",
      chapter_id: "",
      chapter_title: String(chapterTitle || "").trim(),
      note: String(note || "").trim(),
      source: "extension",
      source_url: String(url || "").trim(),
    };
  }

  function _trimBase(baseUrl) {
    return String(baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, "");
  }

  async function _request(baseUrl, path, { method = "GET", deviceKey, body }) {
    const headers = {};
    if (deviceKey) headers["X-Weread-Device-Key"] = deviceKey;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(`${_trimBase(baseUrl)}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    let data = null;
    const text = await response.text();
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_err) {
        data = { raw: text };
      }
    }
    if (!response.ok) {
      const detail = data && data.detail;
      const message =
        typeof detail === "string"
          ? detail
          : detail && detail.message
            ? detail.message
            : detail && typeof detail === "object"
              ? JSON.stringify(detail)
              : `HTTP ${response.status}`;
      const error = new Error(message);
      error.status = response.status;
      error.code = detail && typeof detail === "object" ? detail.code : null;
      throw error;
    }
    return data;
  }

  /** POST a selected passage; throws on non-2xx with `.status` / `.code`. */
  function sendSelection(baseUrl, deviceKey, payload) {
    return _request(baseUrl, "/api/weread/extension/selections", {
      method: "POST",
      deviceKey,
      body: payload,
    });
  }

  /** Exchange a one-time token for a persistent device key. */
  function pair(baseUrl, token, deviceName) {
    return _request(baseUrl, "/api/weread/extension/pair", {
      method: "POST",
      body: {
        token: String(token || "").trim(),
        device_name: String(deviceName || "Chrome").trim() || "Chrome",
      },
    });
  }

  /** Check a stored device key still works. */
  function checkStatus(baseUrl, deviceKey) {
    return _request(baseUrl, "/api/weread/extension/status", {
      method: "GET",
      deviceKey,
    });
  }

  /** Revoke the caller's own device (unpair). */
  function unpair(baseUrl, deviceKey) {
    return _request(baseUrl, "/api/weread/extension/devices", {
      method: "DELETE",
      deviceKey,
    });
  }

  /** Delete a previously sent selection (undo). Owner-checked by the backend. */
  async function deleteSelection(baseUrl, deviceKey, selectionId) {
    const id = String(selectionId || "").trim();
    if (!id) throw new Error("missing selection_id");
    return _request(
      baseUrl,
      `/api/weread/extension/selections/${encodeURIComponent(id)}`,
      {
        method: "DELETE",
        deviceKey,
      }
    );
  }

  return {
    DEFAULT_BASE_URL,
    MAX_QUOTE_CHARS,
    MIN_AUTO_SEND_CHARS,
    isWereadUrl,
    parseBookId,
    sanitizeQuote,
    isLoopbackHost,
    hostPatternForUrl,
    buildSelectionPayload,
    sendSelection,
    pair,
    checkStatus,
    unpair,
    deleteSelection,
  };
});
