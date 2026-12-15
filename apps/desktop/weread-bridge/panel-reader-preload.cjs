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

// Primary capture path: the page's `copy` event, read synchronously.
document.addEventListener('copy', event => {
  try {
    const quote = String(event.clipboardData && event.clipboardData.getData('text/plain') || '').trim();
    if (!quote) return;
    ipcRenderer.send('weread-panel:capture', {
      quote,
      url: location.href,
      chapterTitle: readChapterTitle(),
    });
  } catch { /* copy interception is best-effort */ }
});

window.addEventListener('DOMContentLoaded', reportContext);
window.addEventListener('pageshow', () => setTimeout(reportContext, 0));
setInterval(reportContext, 2500);
