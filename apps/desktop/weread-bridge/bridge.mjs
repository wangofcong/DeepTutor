// WeRead desktop capture bridge (M4). Opens an independent window whose top
// toolbar is a trusted local page and whose content is a `WebContentsView`
// restricted to `https://weread.qq.com` (design §6.4.3, §11.5).
//
// Capture flow: the user selects text and copies (Ctrl+C). The weread view's
// preload listens to the page `copy` event (`clipboardData.getData`) — DOM
// selection is empty on WeRead, so it is never used — and reports the quote,
// current URL, chapter title and the `api_book_id` parsed from `readInfo`
// responses. The bridge only stores it; nothing is sent until the user clicks
// "Quote Selection" (toolbar) or the "Send to DeepTutor" context-menu item.
// The clipboard fallback reads the system clipboard only on an explicit click.
//
// Security: the weread view has `nodeIntegration` off, `contextIsolation` on,
// `sandbox` on, its own persistent partition (`persist:weread`), a preload that
// exposes nothing to the page, and navigation whitelisted to `weread.qq.com`.
// Logging out of the DeepTutor WeRead account clears the partition storage
// once (bound → unbound transition), so the reader profile does not linger.

import { BrowserWindow, WebContentsView, Menu, clipboard, ipcMain, screen, session, shell } from 'electron';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  WEREAD_ORIGIN,
  WEREAD_PARTITION,
  isWereadUrl,
  webBookIdFromUrl,
  buildSelectionPayload,
  isReadInfoUrl,
  parseApiBookId,
} from './bridge-core.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const TOOLBAR_HEIGHT = 48;
const ACCOUNT_POLL_MS = 5000;
const BACKEND_TIMEOUT_MS = 6000;

function numeric(value) {
  return /^[0-9]+$/.test(String(value ?? '').trim()) ? String(value).trim() : null;
}

export class WereadBridge {
  constructor({ backendURL, language = 'en', theme = 'light' }) {
    this.backendURL = backendURL;
    this.language = language;
    this.theme = theme;
    this.window = null;
    this.view = null;
    this._debuggerCleanup = null;
    this.lastCapture = null; // { quote, url, chapterTitle, apiBookId }
    this.lastSelection = null;
    this.lastContext = { url: '', chapterTitle: '', bookId: null };
    this.bookTitle = '';
    this.lastApiBookId = '';
    this.wasBound = false;
    this._captureWaiter = null;
    this._autoCopying = false;
    this.accountTimer = null;
    this.titleTimer = null;
    this.disposed = false;
    this._ipcEntries = [];
  }

  isOpen() {
    return Boolean(this.window && !this.window.isDestroyed());
  }

  focus() {
    if (this.isOpen()) {
      if (this.window.isMinimized()) this.window.restore();
      this.window.show();
      this.window.focus();
    }
  }

  open() {
    if (this.isOpen()) return;
    const workArea = screen.getPrimaryDisplay().workArea;
    this.window = new BrowserWindow({
      title: 'WeRead',
      width: Math.min(1180, Math.round(workArea.width * 0.8)),
      height: Math.min(820, Math.round(workArea.height * 0.82)),
      minWidth: 640,
      minHeight: 420,
      backgroundColor: '#f7f7f8',
      webPreferences: {
        preload: path.join(HERE, 'toolbar-preload.cjs'),
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        webSecurity: true,
      },
    });
    const view = new WebContentsView({
      webPreferences: {
        preload: path.join(HERE, 'bridge-preload.cjs'),
        partition: WEREAD_PARTITION,
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        nodeIntegrationInSubFrames: true,
        webSecurity: true,
      },
    });
    this.view = view;
    this.window.contentView.addChildView(view);
    this._layout();
    this.window.on('resize', () => this._layout());
    this.window.on('closed', () => this.dispose());
    this._wireToolbar();
    this._wireWereadView();
    this._registerIpc();
    void this.window.loadFile(path.join(HERE, 'index.html'));
    void view.webContents.loadURL(WEREAD_ORIGIN).catch(() => {});
    this._startAccountPolling();
  }

  // -- layout --------------------------------------------------------------

  _layout() {
    if (!this.isOpen() || !this.view) return;
    const bounds = this.window.getContentBounds();
    const y = Math.min(TOOLBAR_HEIGHT, Math.max(0, bounds.height));
    this.view.setBounds({
      x: 0,
      y,
      width: Math.max(0, bounds.width),
      height: Math.max(0, bounds.height - y),
    });
  }

  // -- wiring --------------------------------------------------------------

  _wireToolbar() {
    const toolbar = this.window.webContents;
    toolbar.on('will-navigate', event => event.preventDefault());
    toolbar.setWindowOpenHandler(() => ({ action: 'deny' }));
  }

  _wireWereadView() {
    const content = this.view.webContents;
    const restrict = (event, target) => {
      if (!isWereadUrl(target)) {
        event.preventDefault();
        if (/^https?:/.test(target)) void shell.openExternal(target);
      }
    };
    content.on('will-navigate', (event, url) => restrict(event, url));
    content.on('will-redirect', (event, url) => restrict(event, url));
    content.on('will-attach-webview', event => event.preventDefault());
    content.setWindowOpenHandler(({ url }) => {
      if (isWereadUrl(url)) {
        void content.loadURL(url).catch(() => {});
      } else if (/^https?:/.test(url)) {
        void shell.openExternal(url);
      }
      return { action: 'deny' };
    });
    const pushNav = () => {
      const url = content.getURL();
      if (isWereadUrl(url)) this._setContext({ url, chapterTitle: this.lastContext.chapterTitle });
      else this._pushState();
    };
    content.on('did-navigate', pushNav);
    content.on('did-navigate-in-page', pushNav);
    content.on('render-process-gone', () => this._pushState({ toast: 'page_gone' }));
    this._attachReadInfoObserver(content);
    content.on('context-menu', (_event, params) => {
      const menu = Menu.buildFromTemplate([
        {
          label: this.language.startsWith('zh') ? '发送到 DeepTutor' : 'Send to DeepTutor',
          enabled: true,
          click: () => void this._sendFromMain(),
        },
        { type: 'separator' },
        { role: 'copy' },
        { role: 'paste' },
      ]);
      menu.popup({ window: this.window });
    });
  }

  // The reader only exposes the numeric api_book_id inside the `readInfo`
  // response body, and the weread view's preload cannot intercept the page's
  // own network (contextIsolation keeps worlds separate, and the page must
  // stay untouched). The main process observes the body through the CDP
  // debugger instead — no injection, no page modification.
  _attachReadInfoObserver(content) {
    const handled = new Set();
    const onMessage = (_event, method, params) => {
      if (method !== 'Network.responseReceived') return;
      const url = params?.response?.url ?? '';
      if (!isReadInfoUrl(url)) return;
      const requestId = params.requestId;
      if (handled.has(requestId)) return;
      handled.add(requestId);
      content.debugger
        .sendCommand('Network.getResponseBody', { requestId })
        .then(({ body, base64Encoded }) => {
          if (base64Encoded) body = Buffer.from(body, 'base64').toString('utf8');
          let data;
          try {
            data = JSON.parse(body);
          } catch { /* not a JSON body */ }
          if (!data) return;
          const id = parseApiBookId(url, data);
          if (id) this._setApiBookId(id);
        })
        .catch(() => {});
    };
    try {
      content.debugger.attach('1.3');
      content.debugger.on('message', onMessage);
      void content.debugger.sendCommand('Network.enable').catch(() => {});
      this._debuggerCleanup = () => {
        content.debugger.removeListener('message', onMessage);
        try {
          content.debugger.detach();
        } catch { /* debugger already detached */ }
      };
    } catch { /* another debugger is attached; the toolbar still works */ }
  }

  _setApiBookId(id) {
    const numericId = numeric(id);
    if (!numericId || numericId === this.lastApiBookId) return;
    this.lastApiBookId = numericId;
    if (this.lastCapture) this.lastCapture.apiBookId = numericId;
    this._pushState();
  }

  _registerIpc() {
    const toolbar = event => {
      if (event.sender !== this.window?.webContents || event.senderFrame !== this.window.webContents.mainFrame) {
        throw new Error('Untrusted WeRead toolbar IPC caller');
      }
    };
    const weread = event => {
      if (event.sender !== this.view?.webContents) throw new Error('Untrusted WeRead view IPC caller');
    };
    const addOn = (channel, guard, handler) => {
      const wrapped = (event, ...args) => {
        guard(event);
        handler(...args);
      };
      ipcMain.on(channel, wrapped);
      this._ipcEntries.push([channel, 'on', wrapped]);
    };
    const addHandle = (channel, guard, handler) => {
      const wrapped = (event, ...args) => {
        guard(event);
        return handler(...args);
      };
      ipcMain.handle(channel, wrapped);
      this._ipcEntries.push([channel, 'handle', wrapped]);
    };

    addOn('weread-bridge:capture', weread, capture => {
      this._recordCapture(capture, { notify: !this._autoCopying });
    });
    addOn('weread-bridge:selection', weread, selection => {
      this._recordSelection(selection);
    });
    addOn('weread-bridge:context', weread, ctx => {
      this._setContext({
        url: isWereadUrl(ctx?.url) ? ctx.url : this.lastContext.url,
        chapterTitle: String(ctx?.chapterTitle ?? '').trim(),
      });
    });

    addHandle('weread-bridge:init', toolbar, () => this.snapshot());
    addHandle('weread-bridge:status', toolbar, () => this.snapshot());
    addHandle('weread-bridge:back', toolbar, () => {
      const content = this.view?.webContents;
      try {
        if (content && !content.isDestroyed() && content.navigationHistory.canGoBack()) {
          content.navigationHistory.goBack();
        }
      } catch { /* navigation unavailable */ }
      return true;
    });
    addHandle('weread-bridge:forward', toolbar, () => {
      const content = this.view?.webContents;
      try {
        if (content && !content.isDestroyed() && content.navigationHistory.canGoForward()) {
          content.navigationHistory.goForward();
        }
      } catch { /* navigation unavailable */ }
      return true;
    });
    addHandle('weread-bridge:refresh', toolbar, () => {
      const content = this.view?.webContents;
      if (content && !content.isDestroyed()) content.reload();
      return true;
    });
    addHandle('weread-bridge:home', toolbar, () => {
      const content = this.view?.webContents;
      if (content && !content.isDestroyed()) void content.loadURL(WEREAD_ORIGIN).catch(() => {});
      return true;
    });
    addHandle('weread-bridge:send', toolbar, () => this._sendFromMain());
    addHandle('weread-bridge:read-clipboard', toolbar, () => {
      const quote = clipboard.readText().trim();
      if (!quote) return { ok: false, code: 'clipboard_empty' };
      const url = this.view?.webContents.getURL() ?? '';
      this.lastCapture = {
        quote,
        url: isWereadUrl(url) ? url : this.lastContext.url,
        chapterTitle: this.lastContext.chapterTitle,
        apiBookId: this.lastApiBookId,
        source: 'clipboard',
      };
      this._pushState();
      return { ok: true, quote };
    });
    addHandle('weread-bridge:logout', toolbar, () => this._clearProfile());
    addHandle('weread-bridge:open-external', toolbar, (target) => {
      const url = String(target ?? '');
      if (/^https?:/.test(url) && !isWereadUrl(url)) void shell.openExternal(url);
      return true;
    });
  }

  // -- capture / send ------------------------------------------------------

  _recordSelection(selection) {
    const quote = String(selection?.quote ?? '').trim();
    if (!quote) {
      if (selection && Object.prototype.hasOwnProperty.call(selection, 'quote')) {
        this.lastSelection = null;
      }
      return;
    }
    const url = isWereadUrl(selection?.url) ? selection.url : this.lastContext.url;
    const chapterTitle = String(selection?.chapterTitle ?? '').trim() || this.lastContext.chapterTitle;
    this.lastSelection = {
      quote,
      url,
      chapterTitle,
      apiBookId: this.lastApiBookId,
      at: Date.now(),
    };
  }

  _recordCapture(capture, { notify = true } = {}) {
    const quote = String(capture?.quote ?? '').trim();
    if (!quote) return null;
    const recorded = {
      quote,
      url: isWereadUrl(capture?.url) ? capture.url : this.lastContext.url,
      chapterTitle: String(capture?.chapterTitle ?? '').trim() || this.lastContext.chapterTitle,
      apiBookId: this.lastApiBookId,
      source: capture?.source === 'clipboard' ? 'clipboard' : 'copy',
    };
    this.lastCapture = recorded;
    this.lastSelection = { ...recorded, at: Date.now() };
    if (notify) this._pushState({ toast: 'captured' });
    else this._pushState();
    this._resolveCaptureWaiter(recorded);
    return recorded;
  }

  _selectionFallback() {
    const cached = this.lastSelection;
    if (!cached?.quote) return null;
    if (Date.now() - Number(cached.at || 0) > 5 * 60 * 1000) return null;
    if (cached.url && this.lastContext.url && cached.url !== this.lastContext.url) return null;
    const recorded = {
      quote: cached.quote,
      url: cached.url || this.lastContext.url,
      chapterTitle: cached.chapterTitle || this.lastContext.chapterTitle,
      apiBookId: this.lastApiBookId || cached.apiBookId,
      source: 'copy',
    };
    this.lastCapture = recorded;
    return recorded;
  }

  _sendToReaderFrames(channel) {
    const content = this.view?.webContents;
    if (!content || content.isDestroyed()) return;
    try {
      const frames = content.mainFrame?.framesInSubtree ?? [content.mainFrame];
      for (const frame of frames) {
        try { frame.send(channel); } catch { /* frame went away */ }
      }
    } catch {
      try { content.send(channel); } catch { /* view went away */ }
    }
  }

  _requestFrameCopy() {
    const content = this.view?.webContents;
    if (!content || content.isDestroyed()) return;
    this._sendToReaderFrames('weread-bridge:copy-request');
    try {
      const frames = content.mainFrame?.framesInSubtree ?? [content.mainFrame];
      for (const frame of frames) {
        try {
          if (typeof frame?.executeJavaScript === 'function') {
            // A user gesture lets the page's own copy handler run even when
            // the toolbar click moved focus away from the reader view.
            void frame.executeJavaScript("document.execCommand('copy')", true).catch(() => {});
          }
        } catch { /* frame went away */ }
      }
    } catch { /* frame enumeration unavailable */ }
  }

  _waitForCapture(timeoutMs = 450) {
    if (this._captureWaiter) {
      clearTimeout(this._captureWaiter.timer);
      this._captureWaiter.resolve(null);
      this._captureWaiter = null;
    }
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        if (this._captureWaiter?.timer === timer) {
          this._captureWaiter = null;
          resolve(null);
        }
      }, timeoutMs);
      this._captureWaiter = { resolve, timer };
    });
  }

  _resolveCaptureWaiter(capture) {
    const waiter = this._captureWaiter;
    if (!waiter) return;
    this._captureWaiter = null;
    clearTimeout(waiter.timer);
    waiter.resolve(capture);
  }

  async _copyCurrentSelection() {
    const content = this.view?.webContents;
    if (!content || content.isDestroyed()) return null;
    const previousClipboard = clipboard.readText();
    const wait = this._waitForCapture(600);
    this._autoCopying = true;
    let fallbackTimer = null;
    try {
      try { content.focus(); } catch { /* focus is best-effort */ }
      try {
        content.copy();
      } catch { /* editing command unavailable */ }
      fallbackTimer = setTimeout(() => {
        this._requestFrameCopy();
      }, 80);
      let captured = await wait;
      clearTimeout(fallbackTimer);
      if (!captured) {
        await new Promise(resolve => setTimeout(resolve, 100));
        if (!this.disposed && this.view && !this.view.webContents.isDestroyed()) {
          const after = clipboard.readText().trim();
          if (after && after !== previousClipboard.trim()) {
            const url = this.view.webContents.getURL();
            captured = this._recordCapture(
              {
                quote: after,
                url,
                chapterTitle: this.lastContext.chapterTitle,
              },
              { notify: false },
            );
          }
        }
      }
      return captured;
    } finally {
      clearTimeout(fallbackTimer);
      this._autoCopying = false;
    }
  }

  async _sendFromMain() {
    let capture = null;
    if (this.lastCapture && this.lastCapture.source === 'clipboard') {
      capture = this.lastCapture;
    } else {
      capture = await this._copyCurrentSelection();
      if (!capture) capture = this._selectionFallback();
    }
    if (!capture) return { ok: false, code: 'nothing_captured' };
    const payload = buildSelectionPayload(capture);
    if (!payload.book_id) return { ok: false, code: 'not_reader_page' };
    if (payload.quote.length > 2000) return { ok: false, code: 'quote_too_long' };
    if (!this.backendURL) return { ok: false, code: 'backend_unavailable' };
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
      const response = await fetch(`${this.backendURL}/api/weread/selections`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      clearTimeout(timer);
      if (!response.ok) {
        let message = `HTTP ${response.status}`;
        try {
          const detail = await response.json();
          message = detail?.detail?.message || detail?.detail || detail?.message || message;
        } catch { /* keep the status line */ }
        return { ok: false, code: 'http_error', message };
      }
      const result = await response.json();
      const sent = { quote: payload.quote };
      this.lastCapture = null;
      this.lastSelection = null;
      this._pushState({ sent });
      return { ok: true, result, sent };
    } catch (error) {
      return { ok: false, code: 'network_error', message: String(error?.message ?? error) };
    }
  }

  async _clearProfile() {
    try {
      await session.fromPartition(WEREAD_PARTITION).clearStorageData({
        storages: ['cookies', 'localstorage', 'cache'],
      });
    } catch { /* partition may already be gone */ }
    this.wasBound = false;
    const content = this.view?.webContents;
    if (content && !content.isDestroyed()) void content.loadURL(WEREAD_ORIGIN).catch(() => {});
    this._pushState({ toast: 'profile_cleared' });
    return { ok: true };
  }

  // -- context / state -----------------------------------------------------

  _setContext(next) {
    const url = isWereadUrl(next.url) ? next.url : this.lastContext.url;
    const chapterTitle = String(next.chapterTitle ?? '').trim();
    const bookId = webBookIdFromUrl(url) ?? null;
    const previous = this.lastContext;
    const changed = url !== previous.url || chapterTitle !== previous.chapterTitle || bookId !== previous.bookId;
    if (url !== previous.url || (chapterTitle && chapterTitle !== previous.chapterTitle)) {
      this.lastSelection = null;
    }
    this.lastContext = { url, chapterTitle, bookId };
    if (bookId !== previous.bookId) this._lookupBookTitle(bookId);
    if (changed) this._pushState();
  }

  async _lookupBookTitle(bookId) {
    if (!bookId || !this.backendURL) return;
    clearTimeout(this.titleTimer);
    this.titleTimer = setTimeout(async () => {
      try {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
        const response = await fetch(`${this.backendURL}/api/weread/books/${encodeURIComponent(bookId)}`, {
          signal: controller.signal,
        });
        clearTimeout(timer);
        if (response.ok) {
          const body = await response.json();
          const title = String(body?.book?.title ?? '').trim();
          if (title) {
            this.bookTitle = title;
            this._pushState();
          }
        }
      } catch { /* unsynced book or backend not ready — chapter title still shows */ }
    }, 350);
  }

  snapshot(extra = {}) {
    const content = this.view?.webContents;
    let canGoBack = false;
    let canGoForward = false;
    if (content && !content.isDestroyed()) {
      try {
        canGoBack = content.navigationHistory.canGoBack();
        canGoForward = content.navigationHistory.canGoForward();
      } catch { /* history unavailable */ }
    }
    return {
      pending: this.lastCapture
        ? {
            quote: this.lastCapture.quote,
            chapterTitle: this.lastCapture.chapterTitle,
            apiBookId: this.lastCapture.apiBookId,
          }
        : null,
      current: {
        url: this.lastContext.url,
        bookId: this.lastContext.bookId,
        bookTitle: this.bookTitle,
        chapterTitle: this.lastContext.chapterTitle,
      },
      canGoBack,
      canGoForward,
      backendURL: this.backendURL,
      language: this.language,
      theme: this.theme,
      accountBound: this.wasBound,
      ...extra,
    };
  }

  _pushState(extra = {}) {
    if (!this.isOpen()) return;
    const content = this.window.webContents;
    if (content.isDestroyed()) return;
    content.send('weread-bridge:state', this.snapshot(extra));
  }

  // -- account profile cleanup ---------------------------------------------

  _startAccountPolling() {
    if (this.accountTimer) clearInterval(this.accountTimer);
    this.accountTimer = setInterval(() => void this._pollAccount(), ACCOUNT_POLL_MS);
    void this._pollAccount();
  }

  async _pollAccount() {
    if (this.disposed || !this.backendURL) return;
    let state = null;
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
      const response = await fetch(`${this.backendURL}/api/weread/status`, {
        signal: controller.signal,
      });
      clearTimeout(timer);
      if (response.ok) state = (await response.json())?.state ?? null;
    } catch { /* backend not ready yet */ }
    if (state === 'unbound') {
      // Explicit logout (or account deletion): clear the reader profile once.
      if (this.wasBound) await this._clearProfile();
    } else if (state === 'ok' || state === 'expired' || state === 'degraded') {
      if (!this.wasBound) {
        this.wasBound = true;
        this._pushState();
      }
    }
    // Any other state (backend restarting, feature disabled with an error) is
    // treated as unknown and never clears the reader session on its own.
  }

  // -- teardown ------------------------------------------------------------

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    clearInterval(this.accountTimer);
    this.accountTimer = null;
    clearTimeout(this.titleTimer);
    this.titleTimer = null;
    this._debuggerCleanup?.();
    this._debuggerCleanup = null;
    if (this._captureWaiter) {
      clearTimeout(this._captureWaiter.timer);
      this._captureWaiter.resolve(null);
      this._captureWaiter = null;
    }
    for (const [channel, kind, wrapped] of this._ipcEntries) {
      try {
        if (kind === 'handle') ipcMain.removeHandler(channel);
        else ipcMain.removeListener(channel, wrapped);
      } catch { /* listener already gone */ }
    }
    this._ipcEntries = [];
    if (this.view && !this.view.webContents.isDestroyed()) {
      try {
        if (this.window && !this.window.isDestroyed()) this.window.contentView.removeChildView(this.view);
      } catch { /* window gone */ }
      this.view.webContents.close();
    }
    this.view = null;
    this.window = null;
    this.lastCapture = null;
    this.lastContext = { url: '', chapterTitle: '', bookId: null };
  }
}
