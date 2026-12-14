/**
 * Content script for「发送到 DeepTutor」— runs in the isolated world on
 * https://weread.qq.com/*.
 *
 * It captures a *user-copied* passage (the WeRead reader renders to canvas, so
 * DOM selection is usually empty — the `copy` event's clipboardData is the
 * reliable source, exactly like the M4 desktop bridge). Nothing is ever sent
 * automatically: the background/popup asks this script for the latest capture
 * only after the user explicitly clicks "发送到 DeepTutor".
 *
 * This script never injects into or modifies the weread.qq.com page (design
 * §6.4.3 / §6.4.4: 不注入/篡改微信读书页面). It only listens and reads.
 */
(function () {
  "use strict";

  // One-shot capture buffer. A copy replaces it; the background/popup drains
  // it when the user explicitly asks to send.
  let capture = { quote: "", url: "", chapterTitle: "", at: 0 };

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

  // Primary capture path: the user copies a passage (Ctrl+C / right-click
  // copy). clipboardData is readable from the isolated world on the `copy`
  // event, which the M4 desktop bridge proved works on the canvas reader.
  document.addEventListener("copy", (event) => {
    try {
      const text =
        event.clipboardData && event.clipboardData.getData("text/plain");
      if (text && text.trim()) {
        capture = {
          quote: text.trim(),
          url: location.href,
          chapterTitle: extractChapterTitle(document),
          at: Date.now(),
        };
      }
    } catch (_err) {
      // Ignore read failures; the user can copy again.
    }
  });

  // Fallback for browsers where a plain-text page selection exists (desktop
  // browsers render the book to canvas, but the shelf/TOC pages are DOM).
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

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message && message.type === "weread-get-capture") {
      const result = {
        ok: true,
        quote: capture.quote,
        url: capture.url,
        chapterTitle: capture.chapterTitle,
        hasCapture: !!capture.quote,
      };
      capture = { quote: "", url: "", chapterTitle: "", at: 0 };
      sendResponse(result);
    }
    return true;
  });
})();
