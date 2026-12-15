/**
 * Content script for「发送到 DeepTutor」— runs in the isolated world on
 * https://weread.qq.com/*.
 *
 * It captures a *user-copied* passage (the WeRead reader renders to canvas, so
 * DOM selection is usually empty — the `copy` event's clipboardData is the
 * reliable source, exactly like the M4 desktop bridge). Nothing is ever sent
 * without an explicit user action: right-click / popup (manual), the **Alt+S
 * shortcut** (default on), or the optional **copy-then-auto-send** toggle
 * (default off) which fires after a short debounce. The capture buffer is
 * one-shot — drained on send — so two triggers can never double-send.
 *
 * This script never injects into or modifies the weread.qq.com page (design
 * §6.4.3 / §6.4.4: 不注入/篡改微信读书页面). It only listens and reads.
 */
(function () {
  "use strict";

  const CAPTURE_TTL_MS = 10 * 60 * 1000; // stale captures expire after 10 min
  const AUTO_SEND_DELAY_MS = 1200; // debounce so the final passage wins
  const SEND_MESSAGE = { type: "weread-send-capture" };

  // One-shot capture buffer. A copy replaces it; the background drains it when
  // the user explicitly sends (shortcut, auto-send, right-click or popup).
  let capture = { quote: "", url: "", chapterTitle: "", at: 0 };

  // Feature toggles, mirrored from chrome.storage.local (options page).
  let settings = { shortcutSend: true, autoSend: false };
  let autoSendTimer = null;

  chrome.storage.local.get(
    { dtWereadShortcutSend: true, dtWereadAutoSend: false },
    (stored) => {
      settings.shortcutSend = stored.dtWereadShortcutSend !== false;
      settings.autoSend = stored.dtWereadAutoSend === true;
    }
  );
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (changes.dtWereadShortcutSend) {
      settings.shortcutSend = changes.dtWereadShortcutSend.newValue !== false;
    }
    if (changes.dtWereadAutoSend) {
      settings.autoSend = changes.dtWereadAutoSend.newValue === true;
    }
  });

  function extractChapterTitle(doc) {
    const primary = doc.querySelector(
      ".renderTargetPageInfo_header_chapterTitle"
    );
    if (primary && primary.textContent && primary.textContent.trim()) {
      return primary.textContent.trim();
    }
    const fallback = doc.querySelector(
      '[class*="chapterTitle"], [class*="chapter_title"]'
    );
    if (fallback && fallback.textContent && fallback.textContent.trim()) {
      return fallback.textContent.trim();
    }
    return "";
  }

  function isCaptureFresh() {
    return Date.now() - capture.at <= CAPTURE_TTL_MS;
  }

  function recordCapture(quote, doc) {
    if (!quote || !quote.trim()) return;
    capture = {
      quote: quote.trim(),
      url: location.href,
      chapterTitle: extractChapterTitle(doc),
      at: Date.now(),
    };
    if (settings.autoSend) scheduleAutoSend();
  }

  function scheduleAutoSend() {
    clearTimeout(autoSendTimer);
    autoSendTimer = setTimeout(() => {
      if (
        settings.autoSend &&
        capture.quote &&
        capture.quote.length >= WereadCore.MIN_AUTO_SEND_CHARS &&
        isCaptureFresh()
      ) {
        sendCapture();
      }
    }, AUTO_SEND_DELAY_MS);
  }

  function sendCapture() {
    // The background drains the one-shot buffer, so a second trigger (e.g. a
    // shortcut right after an auto-send) finds nothing and becomes a no-op.
    try {
      // Consume the response promise so a fire-and-forget message never trips
      // "The message port closed before a response was received".
      Promise.resolve(chrome.runtime.sendMessage(SEND_MESSAGE)).catch(() => {});
    } catch (_err) {
      /* service worker may be gone; a manual send will retry */
    }
  }

  // Primary capture path: the user copies a passage (Ctrl+C / right-click
  // copy). clipboardData is readable from the isolated world on the `copy`
  // event, which the M4 desktop bridge proved works on the canvas reader.
  document.addEventListener("copy", (event) => {
    try {
      const text =
        event.clipboardData && event.clipboardData.getData("text/plain");
      if (text && text.trim()) {
        recordCapture(text, document);
      }
    } catch (_err) {
      // Ignore read failures; the user can copy again.
    }
  });

  // Fallback for browsers where a plain-text page selection exists (desktop
  // browsers render the book to canvas, but the shelf/TOC pages are DOM).
  // Selection alone never auto-sends — the user must still press Alt+S (or
  // send manually) so a mid-drag selection is not pushed accidentally.
  document.addEventListener("mouseup", () => {
    const selection = window.getSelection ? String(window.getSelection()) : "";
    if (selection && selection.trim()) {
      capture = {
        quote: selection.trim(),
        url: location.href,
        chapterTitle: extractChapterTitle(document),
        at: Date.now(),
      };
    }
  });

  // Auto-copy settle: give the page's own `copy` handler time to fill the
  // clipboard from its internal selection before we drain the capture.
  const AUTO_COPY_SETTLE_MS = 150;

  // Shortcut trigger: Alt+S (no ctrl/meta/shift). Only listens — never
  // preventDefault, never touches the page.
  document.addEventListener("keydown", (event) => {
    if (!settings.shortcutSend) return;
    if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.code !== "KeyS" && event.key !== "s" && event.key !== "S") return;
    clearTimeout(autoSendTimer); // explicit send beats a pending auto-send

    if (capture.quote && isCaptureFresh()) {
      sendCapture();
      return;
    }

    // No fresh capture: the user selected text but did not copy. The reader
    // renders to canvas, so the selection is not in the DOM — but the page
    // intercepts `copy` and fills clipboardData from its own selection state
    // (that is why Ctrl+C works there with an empty DOM selection). Trigger
    // that same path so Alt+S becomes: select + auto-copy + send.
    try {
      document.execCommand("copy");
    } catch (_err) {
      // execCommand unsupported/blocked — falls through to the hint below.
    }
    setTimeout(() => sendCapture(), AUTO_COPY_SETTLE_MS);
  });

  function captureView(fresh) {
    return {
      ok: true,
      quote: fresh ? capture.quote : "",
      url: fresh ? capture.url : "",
      chapterTitle: fresh ? capture.chapterTitle : "",
      hasCapture: fresh && !!capture.quote,
    };
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message && message.type === "weread-get-capture") {
      // Drain (one-shot): the caller takes the capture and it is cleared.
      const result = captureView(isCaptureFresh());
      capture = { quote: "", url: "", chapterTitle: "", at: 0 };
      sendResponse(result);
      return false;
    }
    if (message && message.type === "weread-peek-capture") {
      // Preview only — leaves the one-shot buffer intact for the actual send.
      sendResponse(captureView(isCaptureFresh()));
      return false;
    }
    return true;
  });
})();
