// Preload for the embedded WeRead reader's weread.qq.com `WebContentsView`
// (and its child frames). Exposes nothing to the page — no `contextBridge`
// call, no privileged surface. In the isolated world it only observes the
// page's shared DOM to report minimal capture data to the main process
// (design §6.4.3):
//
// * `copy` events: `clipboardData.getData("text/plain")` is the primary
//   capture path when the page handles copying itself.
// * selection tracking: WeRead renders chapters in the page (and can host the
//   text in a child frame). Reporting the DOM selection as soon as it is made
//   keeps the passage available even when clicking the toolbar moves focus and
//   clears the page selection.
// * chapter title: the reader's own `.renderTargetPageInfo_header_chapterTitle`
//   element (fallbacks: any `chapterTitle` / `chapter_title` class).
// * current context (URL + chapter title) pushed to the toolbar whenever it
//   changes; the SPA reader changes chapters without a page load.
//
// The numeric `api_book_id` is parsed in the main process from the
// `readInfo` response body via CDP — the isolated world cannot intercept the
// page's own network, and the page itself is never modified. Nothing is sent
// to DeepTutor from here; the main process only stores the capture until the
// user explicitly clicks a send control.

const { ipcRenderer } = require('electron');

const CONTEXT_CHANNEL = 'weread-bridge:context';
const CAPTURE_CHANNEL = 'weread-bridge:capture';
const SELECTION_CHANNEL = 'weread-bridge:selection';
const COPY_REQUEST_CHANNEL = 'weread-bridge:copy-request';

const IS_MAIN_FRAME = (() => {
  try { return window.top === window; } catch { return false; }
})();

const CHAPTER_SELECTORS = [
  '.renderTargetPageInfo_header_chapterTitle',
  '[class*="chapterTitle"]',
  '[class*="chapter_title"]',
];

function readChapterTitle() {
  for (const selector of CHAPTER_SELECTORS) {
    const node = document.querySelector(selector);
    if (!node) continue;
    const text = (node.innerText || '').trim();
    if (text) return text;
  }
  return '';
}

function frameUrl() {
  try { return String(location.href || ''); } catch { return ''; }
}

let lastChapter = '';
let lastUrl = '';

function reportContext() {
  if (!IS_MAIN_FRAME) return;
  const url = frameUrl();
  if (!url || !url.startsWith('https://weread.qq.com/')) return;
  const chapterTitle = readChapterTitle();
  if (chapterTitle === lastChapter && url === lastUrl) return;
  lastChapter = chapterTitle;
  lastUrl = url;
  ipcRenderer.send(CONTEXT_CHANNEL, { url, chapterTitle });
}

// Capture path: the page's `copy` event, read synchronously. Listen on
// `window` after the page is ready so WeRead's own handler has already filled
// `clipboardData` before this isolated-world listener reads it.
let lastCaptured = { quote: '', at: 0 };
let cachedSelection = { quote: '', url: '' };
let lastReportedSelection = { quote: '', url: '' };
let selectionTimer = null;

function readSelectedText() {
  try {
    const selected = String(window.getSelection && window.getSelection().toString() || '').trim();
    if (selected) return selected;
  } catch { /* selection API unavailable */ }
  return '';
}

function rememberSelection(quote) {
  const text = String(quote ?? '').trim();
  if (!text) return;
  cachedSelection = { quote: text, url: frameUrl() };
}

function emitCapture(quote, source, { force = false } = {}) {
  const text = String(quote ?? '').trim();
  if (!text) return false;
  const now = Date.now();
  if (!force && text === lastCaptured.quote && now - lastCaptured.at < 800) return true;
  lastCaptured = { quote: text, at: now };
  rememberSelection(text);
  ipcRenderer.send(CAPTURE_CHANNEL, {
    quote: text,
    url: frameUrl(),
    chapterTitle: readChapterTitle(),
    source,
  });
  return true;
}

function reportSelection() {
  const url = frameUrl();
  const quote = readSelectedText();
  if (!quote) {
    // Blur (for example clicking the toolbar) can clear the page selection;
    // keep the cached passage in that case. Only an in-page deselect clears it.
    let focused = false;
    try { focused = Boolean(document.hasFocus && document.hasFocus()); } catch { /* ignore */ }
    if (focused && lastReportedSelection.quote) {
      lastReportedSelection = { quote: '', url };
      cachedSelection = { quote: '', url };
      ipcRenderer.send(SELECTION_CHANNEL, { quote: '', url, chapterTitle: readChapterTitle() });
    }
    return;
  }
  if (quote === lastReportedSelection.quote && url === lastReportedSelection.url) return;
  lastReportedSelection = { quote, url };
  rememberSelection(quote);
  ipcRenderer.send(SELECTION_CHANNEL, { quote, url, chapterTitle: readChapterTitle() });
}

function scheduleSelectionReport(delay = 120) {
  if (selectionTimer) clearTimeout(selectionTimer);
  selectionTimer = setTimeout(() => {
    selectionTimer = null;
    reportSelection();
  }, delay);
}

function handleCopy(event) {
  try {
    const fromEvent = String(event.clipboardData && event.clipboardData.getData('text/plain') || '').trim();
    const quote = fromEvent || readSelectedText();
    if (quote) rememberSelection(quote);
    emitCapture(quote, fromEvent ? 'copy' : 'selection');
  } catch { /* copy interception is best-effort */ }
}

function installCopyCapture() {
  if (window.__deepTutorWereadCopyCapture) return;
  window.__deepTutorWereadCopyCapture = true;
  // Bubble phase on document and window: same-node listeners run in
  // registration order, and window runs after document. The dedupe in
  // emitCapture keeps a single copy from reporting twice.
  document.addEventListener('copy', handleCopy);
  window.addEventListener('copy', handleCopy);
  document.addEventListener('selectionchange', () => scheduleSelectionReport(140));
  document.addEventListener('mouseup', () => scheduleSelectionReport(0), true);
  document.addEventListener('keyup', () => scheduleSelectionReport(0), true);
}

// Main process asks every frame to copy/report the current selection when the
// user clicks "Quote Selection" without pressing Ctrl+C first.
ipcRenderer.on(COPY_REQUEST_CHANNEL, () => {
  try {
    const current = readSelectedText();
    const cached = cachedSelection.url === frameUrl() ? cachedSelection.quote : '';
    const selected = current || cached;
    if (selected) emitCapture(selected, 'selection', { force: true });
  } catch { /* ignore */ }
  try {
    document.execCommand('copy');
  } catch { /* execCommand unavailable */ }
});

window.addEventListener('DOMContentLoaded', () => {
  installCopyCapture();
  reportContext();
});
if (document.readyState !== 'loading') installCopyCapture();
window.addEventListener('load', installCopyCapture);
window.addEventListener('pageshow', () => setTimeout(reportContext, 0));
setInterval(reportContext, 2500);
