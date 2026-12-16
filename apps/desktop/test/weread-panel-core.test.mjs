import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {
  computePanelBounds,
  fullPanelBounds,
  normalizeProxyConfig,
  normalizeWereadCookies,
  readerUrlFor,
  splitPanelBounds,
  toElectronCookie,
  wereadCookiePath,
} from '../weread-bridge/panel-core.mjs';

const READER_URL = 'https://weread.qq.com/web/reader/77c32940813abc1c9g011757';

test('readerUrlFor prefers a valid weread url, then a reader id', () => {
  assert.equal(readerUrlFor(READER_URL, ''), READER_URL);
  assert.equal(
    readerUrlFor('', '77c32940813abc1c9g011757'),
    'https://weread.qq.com/web/reader/77c32940813abc1c9g011757',
  );
  assert.equal(
    readerUrlFor('https://evil.com/web/reader/77c32940813abc1c9g011757', ''),
    'https://weread.qq.com/web/reader/77c32940813abc1c9g011757',
  );
  assert.equal(readerUrlFor('', 'short'), 'https://weread.qq.com');
  assert.equal(readerUrlFor('https://evil.com/', ''), 'https://weread.qq.com');
});

test('computePanelBounds scales CSS pixels by zoom and offsets the header', () => {
  const bounds = computePanelBounds(
    { x: 100, y: 50, width: 500, height: 400 },
    { zoomFactor: 1.25, offsetY: 38, containerWidth: 1400, containerHeight: 900 },
  );
  assert.deepEqual(bounds, { x: 125, y: 101, width: 625, height: 500 });
});

test('computePanelBounds clamps to the host content area', () => {
  const bounds = computePanelBounds(
    { x: 900, y: 700, width: 500, height: 400 },
    { zoomFactor: 1, offsetY: 38, containerWidth: 1200, containerHeight: 800 },
  );
  assert.deepEqual(bounds, { x: 700, y: 400, width: 500, height: 400 });

  const oversize = computePanelBounds(
    { x: 0, y: -20, width: 2000, height: 2000 },
    { zoomFactor: 1, offsetY: 38, containerWidth: 1200, containerHeight: 800 },
  );
  assert.deepEqual(oversize, { x: 0, y: 38, width: 1200, height: 762 });
});

test('computePanelBounds rejects tiny, invalid or unmeasured rectangles', () => {
  assert.equal(computePanelBounds({ x: 0, y: 0, width: 20, height: 20 }, {
    containerWidth: 1200, containerHeight: 800,
  }), null);
  assert.equal(computePanelBounds(null, { containerWidth: 1200, containerHeight: 800 }), null);
  assert.equal(computePanelBounds({ x: 0, y: 0, width: 500, height: 400 }, {
    containerWidth: 0, containerHeight: 800,
  }), null);
  assert.equal(computePanelBounds({ x: 0, y: 0, width: 500, height: 400 }, {
    containerWidth: 200, containerHeight: 800,
  }), null);
});

test('fullPanelBounds fills the content area below the header', () => {
  assert.deepEqual(
    fullPanelBounds({ containerWidth: 1200, containerHeight: 800, offsetY: 38 }),
    { x: 0, y: 38, width: 1200, height: 762 },
  );
});

test('splitPanelBounds separates toolbar and reader content', () => {
  assert.deepEqual(splitPanelBounds({ x: 10, y: 20, width: 500, height: 400 }), {
    toolbar: { x: 10, y: 20, width: 500, height: 48 },
    content: { x: 10, y: 68, width: 500, height: 352 },
  });
  assert.equal(splitPanelBounds(null), null);
});

test('normalizeProxyConfig accepts http(s) hosts and drops credentials', () => {
  assert.deepEqual(normalizeProxyConfig(''), { mode: 'system' });
  assert.deepEqual(normalizeProxyConfig('127.0.0.1:7897'), {
    proxyRules: 'http://127.0.0.1:7897',
    proxyBypassRules: '<local>',
  });
  assert.deepEqual(normalizeProxyConfig('http://user:secret@127.0.0.1:7897/path'), {
    proxyRules: 'http://127.0.0.1:7897',
    proxyBypassRules: '<local>',
  });
  assert.deepEqual(normalizeProxyConfig('ftp://127.0.0.1:21'), { mode: 'system' });
  assert.deepEqual(normalizeProxyConfig('not a url'), { mode: 'system' });
});

test('wereadCookiePath resolves the desktop local-admin cookie jar', () => {
  const root = '/tmp/deeptutor-home';
  assert.equal(
    wereadCookiePath(root),
    path.join(
      root,
      'data',
      'system',
      'user-secrets',
      'local-admin',
      'weread',
      'local-admin',
      'cookies.json',
    ),
  );
  assert.equal(wereadCookiePath(''), null);
  assert.equal(wereadCookiePath(root, '../escape'), null);
});

test('toElectronCookie converts WeRead Playwright cookies only', () => {
  assert.deepEqual(
    toElectronCookie({
      name: 'wr_skey',
      value: 'secret-value',
      domain: '.weread.qq.com',
      path: '/',
      expires: 1893456000,
      httpOnly: true,
      secure: true,
      sameSite: 'Lax',
    }),
    {
      url: 'https://weread.qq.com/',
      name: 'wr_skey',
      value: 'secret-value',
      path: '/',
      secure: true,
      httpOnly: true,
      sameSite: 'lax',
      domain: '.weread.qq.com',
      expirationDate: 1893456000,
    },
  );
  assert.equal(
    toElectronCookie({ name: 'a', value: 'b', domain: 'evil.com' }),
    null,
  );
  assert.equal(
    toElectronCookie({ name: 'a', value: 'b', domain: 'weread.qq.com.evil.com' }),
    null,
  );
  assert.equal(
    toElectronCookie({ name: '', value: 'b', domain: 'weread.qq.com' }),
    null,
  );
});

test('normalizeWereadCookies filters and dedupes domain/path/name', () => {
  const normalized = normalizeWereadCookies([
    { name: 'a', value: '1', domain: '.weread.qq.com', path: '/' },
    { name: 'a', value: '2', domain: '.weread.qq.com', path: '/' },
    { name: 'b', value: '3', domain: 'weread.qq.com', path: '/web' },
    { name: 'c', value: '4', domain: 'other.example', path: '/' },
    null,
  ]);
  assert.equal(normalized.length, 2);
  assert.equal(normalized.find(c => c.name === 'a').value, '2');
  assert.equal(normalized.find(c => c.name === 'a').domain, '.weread.qq.com');
  assert.equal(normalized.find(c => c.name === 'b').domain, undefined);
  assert.deepEqual(normalizeWereadCookies('nope'), []);
});
