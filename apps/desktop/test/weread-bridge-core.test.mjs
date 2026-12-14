import test from 'node:test';
import assert from 'node:assert/strict';
import {
  WEREAD_ORIGIN,
  isWereadUrl,
  webBookIdFromUrl,
  isReadInfoUrl,
  parseApiBookIdFromQuery,
  parseApiBookIdFromBody,
  parseApiBookId,
  buildSelectionPayload,
} from '../weread-bridge/bridge-core.mjs';

const READER_URL = 'https://weread.qq.com/web/reader/77c32940813abc1c9g011757';

test('weread whitelist accepts only https weread.qq.com', () => {
  assert.equal(isWereadUrl(READER_URL), true);
  assert.equal(isWereadUrl('https://weread.qq.com/'), true);
  assert.equal(isWereadUrl('https://weread.qq.com'), true);
  assert.equal(isWereadUrl('http://weread.qq.com/web/reader/x'), false);
  assert.equal(isWereadUrl('https://sub.weread.qq.com/'), false);
  assert.equal(isWereadUrl('https://weread.qq.com.evil.com/'), false);
  assert.equal(isWereadUrl('https://weread.qq.com@evil.com/'), false);
  assert.equal(isWereadUrl('file:///tmp/x'), false);
  assert.equal(isWereadUrl('not a url'), false);
  assert.equal(isWereadUrl(''), false);
});

test('web_book_id is the 24-char reader url id', () => {
  assert.equal(webBookIdFromUrl(READER_URL), '77c32940813abc1c9g011757');
  assert.equal(webBookIdFromUrl('https://weread.qq.com/web/reader/short'), null);
  assert.equal(webBookIdFromUrl('https://weread.qq.com/web/book/123'), null);
  assert.equal(webBookIdFromUrl('https://other.com/web/reader/77c32940813abc1c9g011757'), null);
});

test('readInfo detection matches the endpoint path only', () => {
  assert.equal(isReadInfoUrl('https://weread.qq.com/web/book/readInfo?bookId=123&a=b'), true);
  assert.equal(isReadInfoUrl('https://weread.qq.com/web/book/readInfo'), true);
  assert.equal(isReadInfoUrl('https://weread.qq.com/web/book/readInfo/'), true);
  assert.equal(isReadInfoUrl('https://weread.qq.com/web/book/outline'), false);
});

test('api_book_id parsed from the readInfo query', () => {
  assert.equal(parseApiBookIdFromQuery('https://weread.qq.com/web/book/readInfo?bookId=123456'), '123456');
  assert.equal(parseApiBookIdFromQuery('https://weread.qq.com/web/book/readInfo?book_id=7'), '7');
  assert.equal(parseApiBookIdFromQuery('https://weread.qq.com/web/book/readInfo?bookId=abc'), null);
  assert.equal(parseApiBookIdFromQuery('https://weread.qq.com/web/book/readInfo'), null);
});

test('api_book_id parsed from a JSON body, preferring bookInfo.bookId', () => {
  assert.equal(parseApiBookIdFromBody({ bookInfo: { bookId: 123456 } }), '123456');
  assert.equal(parseApiBookIdFromBody({ bookInfo: { bookId: '123456' } }), '123456');
  assert.equal(
    parseApiBookIdFromBody({ code: 0, bookInfo: { bookId: 9, title: 'x' }, misc: { bookId: 999 } }),
    '9',
  );
  assert.equal(parseApiBookIdFromBody({ chapters: [{ bookId: 5 }] }), '5');
  assert.equal(parseApiBookIdFromBody({ bookInfo: { bookId: 'abc' } }), null);
  assert.equal(parseApiBookIdFromBody(null), null);
  assert.equal(parseApiBookIdFromBody('not json'), null);
});

test('parseApiBookId prefers the body over the query', () => {
  assert.equal(
    parseApiBookId('https://weread.qq.com/web/book/readInfo?bookId=1', { bookInfo: { bookId: 2 } }),
    '2',
  );
  assert.equal(
    parseApiBookId('https://weread.qq.com/web/book/readInfo?bookId=1', {}),
    '1',
  );
});

test('buildSelectionPayload maps a capture to the /selections payload', () => {
  const payload = buildSelectionPayload({
    quote: '  一段选中的文字  ',
    url: READER_URL,
    chapterTitle: '第一章',
    apiBookId: '123456',
  });
  assert.deepEqual(payload, {
    quote: '一段选中的文字',
    book_id: '77c32940813abc1c9g011757',
    chapter_title: '第一章',
    source: 'desktop_browser',
    source_url: READER_URL,
    api_book_id: '123456',
  });
});

test('buildSelectionPayload drops bad book ids and non-numeric api ids', () => {
  const payload = buildSelectionPayload({
    quote: 'x',
    url: 'https://weread.qq.com/web/book/123',
    chapterTitle: '',
    apiBookId: 'abc',
  });
  assert.equal(payload.book_id, '');
  assert.equal(payload.source_url, 'https://weread.qq.com/web/book/123');
  assert.equal(payload.api_book_id, undefined);
});

test('buildSelectionPayload keeps source_url only for weread.qq.com', () => {
  const payload = buildSelectionPayload({
    quote: 'x',
    url: 'https://evil.com/web/reader/77c32940813abc1c9g011757',
    chapterTitle: '',
    apiBookId: null,
  });
  assert.equal(payload.book_id, '');
  assert.equal(payload.source_url, '');
});
