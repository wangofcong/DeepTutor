import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BRIDGE_DIR = path.resolve(HERE, '../weread-bridge');

function eventTarget() {
  const listeners = new Map();
  return {
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    dispatchEvent(type, event = {}) {
      for (const handler of listeners.get(type) ?? []) handler(event);
    },
  };
}

function loadPreload(file, prefix) {
  const sent = [];
  const handlers = new Map();
  const doc = eventTarget();
  const win = eventTarget();
  win.top = win;
  const state = {
    url: 'https://weread.qq.com/web/reader/77c32940813abc1c9g011757',
    selection: '',
    focused: true,
    execCommandCalls: 0,
    chapterTitle: '第23章 转型的中国',
  };
  const document = {
    ...doc,
    readyState: 'complete',
    hasFocus: () => state.focused,
    execCommand: command => {
      if (command === 'copy') state.execCommandCalls += 1;
      return true;
    },
    querySelector: selector => {
      if (!selector.includes('chapterTitle')) return null;
      return { innerText: state.chapterTitle };
    },
  };
  win.getSelection = () => ({ toString: () => state.selection });
  const context = {
    window: win,
    document,
    location: { get href() { return state.url; } },
    ipcRenderer: {
      send: (channel, payload) => sent.push({ channel, payload }),
      on: (channel, handler) => handlers.set(channel, handler),
    },
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    console,
  };
  context.require = name => {
    if (name !== 'electron') throw new Error(`unexpected require: ${name}`);
    return { ipcRenderer: context.ipcRenderer };
  };
  const code = readFileSync(path.join(BRIDGE_DIR, file), 'utf8');
  vm.runInNewContext(code, context, { filename: file });
  return { sent, handlers, win, doc, state, prefix };
}

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

for (const [file, prefix] of [
  ['panel-reader-preload.cjs', 'weread-panel'],
  ['bridge-preload.cjs', 'weread-bridge'],
]) {
  test(`${file}: reports a selection before the toolbar steals focus and reuses it on copy-request`, async () => {
    const ctx = loadPreload(file, prefix);
    ctx.state.selection = '他不但1978年改善了中日关系，成为第一个访问日本的中国领导人';
    ctx.doc.dispatchEvent('mouseup');
    await delay(20);
    const selection = ctx.sent.find(item => item.channel === `${prefix}:selection`);
    assert.ok(selection, 'selection should be reported on mouseup');
    assert.equal(selection.payload.quote, ctx.state.selection);
    assert.equal(selection.payload.url, ctx.state.url);

    // Clicking the toolbar can clear the page selection (blur) before the main
    // process handles the click. The cached passage must still be captured.
    ctx.state.selection = '';
    ctx.state.focused = false;
    ctx.handlers.get(`${prefix}:copy-request`)();
    const capture = ctx.sent.find(item => item.channel === `${prefix}:capture`);
    assert.ok(capture, 'copy-request should capture the cached selection');
    assert.equal(capture.payload.quote, '他不但1978年改善了中日关系，成为第一个访问日本的中国领导人');
    assert.equal(capture.payload.source, 'selection');
    assert.equal(ctx.state.execCommandCalls, 1);
  });

  test(`${file}: captures clipboard text from the page copy event`, async () => {
    const ctx = loadPreload(file, prefix);
    const event = {
      clipboardData: { getData: type => (type === 'text/plain' ? '  选中的正文  ' : '') },
    };
    ctx.doc.dispatchEvent('copy', event);
    ctx.win.dispatchEvent('copy', event);
    const captures = ctx.sent.filter(item => item.channel === `${prefix}:capture`);
    assert.equal(captures.length, 1, 'document + window listeners should dedupe one copy');
    assert.equal(captures[0].payload.quote, '选中的正文');
    assert.equal(captures[0].payload.source, 'copy');
  });

  test(`${file}: an in-page deselect clears the cached selection`, async () => {
    const ctx = loadPreload(file, prefix);
    ctx.state.selection = '第一段选中文字';
    ctx.doc.dispatchEvent('mouseup');
    await delay(20);
    ctx.state.selection = '';
    ctx.state.focused = true;
    ctx.doc.dispatchEvent('selectionchange');
    await delay(180);
    const cleared = ctx.sent
      .filter(item => item.channel === `${prefix}:selection`)
      .at(-1);
    assert.equal(cleared?.payload.quote, '');
    ctx.handlers.get(`${prefix}:copy-request`)();
    assert.equal(
      ctx.sent.filter(item => item.channel === `${prefix}:capture`).length,
      0,
      'a cleared selection must not be sent later',
    );
  });
}

test('reader preloads only report context from the main frame', async () => {
  const ctx = loadPreload('panel-reader-preload.cjs', 'weread-panel');
  // Re-evaluate with window.top pointing at a different object (subframe).
  const sent = [];
  const doc = eventTarget();
  const win = eventTarget();
  win.top = {};
  win.getSelection = () => ({ toString: () => '' });
  const document = {
    ...doc,
    readyState: 'complete',
    hasFocus: () => true,
    querySelector: () => null,
    execCommand: () => true,
  };
  const context = {
    window: win,
    document,
    location: { href: 'https://weread.qq.com/web/reader/77c32940813abc1c9g011757' },
    ipcRenderer: { send: (channel, payload) => sent.push({ channel, payload }), on: () => {} },
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    console,
  };
  context.require = () => ({ ipcRenderer: context.ipcRenderer });
  vm.runInNewContext(
    readFileSync(path.join(BRIDGE_DIR, 'panel-reader-preload.cjs'), 'utf8'),
    context,
    { filename: 'panel-reader-preload.cjs' },
  );
  win.dispatchEvent('load');
  await delay(10);
  assert.equal(sent.filter(item => item.channel === 'weread-panel:context').length, 0);
  assert.ok(ctx);
});
