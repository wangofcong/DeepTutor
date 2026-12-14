// Pure helpers for the WeRead capture bridge. No Electron imports, so the
// desktop test suite can run them with plain `node --test` and the shell can
// unit-test URL whitelisting, id parsing and payload building without a window.
//
// Security invariants (design §6.4.3, §13.1):
// * the whitelist is exactly `https://weread.qq.com` (host match, https only);
// * `web_book_id` comes from the reader URL and is used for page/material
//   identity only — never against note endpoints;
// * `api_book_id` must be a numeric string parsed from `/web/book/readInfo`;
// * the quote is the user's own selected passage, trimmed of edge whitespace.

export const WEREAD_ORIGIN = 'https://weread.qq.com';
export const WEREAD_HOST = 'weread.qq.com';
export const WEREAD_PARTITION = 'persist:weread';
export const READINFO_ENDPOINT = '/web/book/readInfo';
export const MAX_QUOTE_CHARS = 2000;

const READER_PATH = /^\/web\/reader\/([0-9a-zA-Z]{24})/;
const NUMERIC = /^[0-9]+$/;

/** True only for `https://weread.qq.com/...` (host exact, https, any path). */
export function isWereadUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && url.hostname === WEREAD_HOST;
  } catch {
    return false;
  }
}

/** Reader URL only (`https://weread.qq.com/...` with a path). */
export function isWereadReaderUrl(value) {
  return isWereadUrl(value) && value.length > `${WEREAD_ORIGIN}/`.length;
}

/** 24-char `web_book_id` from a `https://weread.qq.com/web/reader/<id>` URL. */
export function webBookIdFromUrl(value) {
  if (!isWereadUrl(value)) return null;
  try {
    const match = READER_PATH.exec(new URL(value).pathname);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/** True when the URL is the reader's `readInfo` endpoint. */
export function isReadInfoUrl(value) {
  try {
    return new URL(value).pathname.replace(/\/+$/, '') === READINFO_ENDPOINT;
  } catch {
    return false;
  }
}

/** Numeric `api_book_id` carried in a `readInfo` query string. */
export function parseApiBookIdFromQuery(value) {
  try {
    const query = new URL(value).searchParams;
    const id = query.get('bookId') || query.get('book_id') || '';
    return NUMERIC.test(id) ? id : null;
  } catch {
    return null;
  }
}

/** Numeric `api_book_id` found in a JSON response body (prefers `bookInfo.bookId`). */
export function parseApiBookIdFromBody(data) {
  let best = null;
  let bestDepth = Infinity;
  const visit = (value, path, depth) => {
    if (depth >= bestDepth || depth > 4 || path.length >= 40) return;
    if (Array.isArray(value)) {
      for (let index = 0; index < Math.min(value.length, 10); index += 1) {
        visit(value[index], `${path}[${index}]`, depth + 1);
      }
      return;
    }
    if (value && typeof value === 'object') {
      for (const key of Object.keys(value).slice(0, 60)) {
        const child = value[key];
        if (/^(bookid|book_id)$/i.test(key) && (typeof child === 'string' || typeof child === 'number')) {
          const text = String(child);
          if (NUMERIC.test(text) && depth < bestDepth) {
            bestDepth = depth;
            best = text;
          }
        }
        visit(child, `${path}/${key}`, depth + 1);
      }
    }
  };
  visit(data, '', 0);
  return best;
}

/** Body-first `api_book_id` resolution for a `readInfo` request+response. */
export function parseApiBookId(rawUrl, body) {
  return parseApiBookIdFromBody(body) ?? parseApiBookIdFromQuery(rawUrl);
}

/** Build the local `/api/weread/selections` payload from a captured passage. */
export function buildSelectionPayload({ quote, url, chapterTitle, apiBookId }) {
  const payload = {
    quote: String(quote ?? '').trim(),
    book_id: webBookIdFromUrl(url) ?? '',
    chapter_title: String(chapterTitle ?? '').trim(),
    source: 'desktop_browser',
    source_url: isWereadUrl(url) ? url : '',
  };
  const numericId = String(apiBookId ?? '').trim();
  if (NUMERIC.test(numericId)) payload.api_book_id = numericId;
  return payload;
}

export { NUMERIC };
