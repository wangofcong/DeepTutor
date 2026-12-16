// Preload for the embedded panel's weread.qq.com `WebContentsView`. Exposes nothing to the
// page — no `contextBridge` call, no privileged surface. In the isolated
// world it only observes the page's shared DOM to report minimal capture data
// to the main process (design §6.4.3):
//
// * `copy` events: `clipboardData.getData("text/plain")` is the primary
//   capture path — WeRead's reader keeps DOM selection empty, so
//   `window.getSelection()` is never used.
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

let lastChapter = '';
let lastUrl = '';

function reportContext() {
  const url = location.href;
  if (!url || !url.startsWith('https://weread.qq.com/')) return;
  const chapterTitle = readChapterTitle();
  if (chapterTitle === lastChapter && url === lastUrl) return;
  lastChapter = chapterTitle;
  lastUrl = url;
  ipcRenderer.send('weread-panel:context', { url, chapterTitle });
}

// Primary capture path: the page's `copy` event, read synchronously. WeRead's
// reader writes the selected passage into `event.clipboardData` in its own
// listener; preload scripts run before page scripts, so a document-level
// bubble listener registered here would run first and see empty clipboardData.
// Listening on `window` (the last bubble target) after the page is ready lets
// the page populate the clipboard first.
let lastCaptured = { quote: '', at: 0 };

function readSelectedText() {
  try {
    const selected = String(window.getSelection && window.getSelection().toString() || '').trim();
    if (selected) return selected;
  } catch { /* selection API unavailable */ }
  return '';
}

function emitCapture(quote, source) {
  const text = String(quote ?? '').trim();
  if (!text) return false;
  const now = Date.now();
  if (text === lastCaptured.quote && now - lastCaptured.at < 800) return true;
  lastCaptured = { quote: text, at: now };
  ipcRenderer.send('weread-panel:capture', {
    quote: text,
    url: location.href,
    chapterTitle: readChapterTitle(),
    source,
  });
  return true;
}

function handleCopy(event) {
  try {
    const fromEvent = String(event.clipboardData && event.clipboardData.getData('text/plain') || '').trim();
    const quote = fromEvent || readSelectedText();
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
}

// Main process asks the page to copy the current selection when the user clicks
// "Quote Selection" without pressing Ctrl+C first.
ipcRenderer.on('weread-panel:copy-request', () => {
  try {
    const selected = readSelectedText();
    if (selected) emitCapture(selected, 'selection');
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
