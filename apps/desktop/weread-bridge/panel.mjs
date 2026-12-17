// Embedded WeRead reader panel for the desktop main window.
//
// Unlike the standalone WereadBridge window, this panel lives inside the main
// window as two WebContentsViews (a trusted toolbar strip + the reader) sized
// over the center document area by the React reader. It reuses the same
// capture flow (bridge-preload.cjs), whitelist (`https://weread.qq.com`),
// persistent profile and CDP readInfo observer. Closing the panel hides it
// and returns focus to the main DeepTutor content view.

import { WebContentsView, Menu, clipboard, ipcMain, session, shell } from 'electron';
import { readFile, stat } from 'node:fs/promises';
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
import {
  WEREAD_ACCOUNT_ID,
  computePanelBounds,
  fullPanelBounds,
  splitPanelBounds,
  normalizeProxyConfig,
  normalizeWereadCookies,
  readerUrlFor,
  wereadCookiePath,
} from './panel-core.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ACCOUNT_POLL_MS = 5000;
const PROXY_TIMEOUT_MS = 2500;
const BACKEND_TIMEOUT_MS = 6000;

function numeric(value) {
  return /^[0-9]+$/.test(String(value ?? '').trim()) ? String(value).trim() : null;
}

function cleanBounds(bounds) {
  if (!bounds || typeof bounds !== 'object') return null;
  const next = {
    x: Number(bounds.x),
    y: Number(bounds.y),
    width: Number(bounds.width),
    height: Number(bounds.height),
  };
  return [next.x, next.y, next.width, next.height].every(Number.isFinite) ? next : null;
}

export class WereadPanel {
  constructor({
    hostWindow,
    backendURL,
    language = 'en',
    theme = 'light',
    headerHeight = 0,
    runtimeHome = '',
    accountId = WEREAD_ACCOUNT_ID,
    getMainContents = () => null,
  }) {
    this.hostWindow = hostWindow;
    this.backendURL = backendURL;
    this.language = language;
    this.theme = theme;
    this.headerHeight = Number.isFinite(headerHeight) ? headerHeight : 0;
    this.runtimeHome = typeof runtimeHome === 'string' ? runtimeHome : '';
    this.accountId = typeof accountId === 'string' && accountId ? accountId : WEREAD_ACCOUNT_ID;
    this.getMainContents = getMainContents;

    this.toolbarView = null;
    this.view = null;
    this.visible = false;
    this.bounds = null;
    this.zoomFactor = 1;
    this.panelBounds = null;
    this._proxyKey = '';
    this.desktopBridgeEnabled = true;
    this._debuggerCleanup = null;
    this.lastCapture = null;
    this.lastSelection = null;
    this.lastContext = { url: '', chapterTitle: '', bookId: null };
    this.bookTitle = '';
    this.lastApiBookId = '';
    this.wasBound = false;
    this._cookieSignature = '';
    this._cookieSyncPromise = null;
    this._captureWaiter = null;
    this._autoCopying = false;
    this.fullscreenActive = false;
    this.accountTimer = null;
    this.titleTimer = null;
    this.disposed = false;
    this._ipcEntries = [];
  }

  isVisible() {
    return Boolean(this.visible && this.view && !this.view.webContents.isDestroyed());
  }

  focus() {
    if (!this.isVisible()) return;
    try {
      this.view.webContents.focus();
    } catch { /* focus is best-effort */ }
  }

  updatePreferences({ language, theme } = {}) {
    if (typeof language === 'string' && language) this.language = language;
    if (typeof theme === 'string' && theme) this.theme = theme;
    this._pushState();
  }

  setBackendURL(backendURL) {
    if (typeof backendURL === 'string' && backendURL && backendURL !== this.backendURL) {
      this.backendURL = backendURL;
      this._proxyKey = '';
      this._pushState();
    }
  }

  // -- lifecycle -----------------------------------------------------------

  async open({ url = '', bookId = '', bounds, zoomFactor } = {}) {
    if (this.disposed) throw new Error('WeRead reader panel is disposed');
    if (!this.hostWindow || this.hostWindow.isDestroyed()) throw new Error('Host window is not available');
    this._ensureViews();

    if (bounds !== undefined) this.bounds = cleanBounds(bounds);
    const nextZoom = Number(zoomFactor);
    if (Number.isFinite(nextZoom) && nextZoom > 0) this.zoomFactor = nextZoom;

    await this._applyProxy();
    if (this.disposed || !this.view || !this.toolbarView) return { ok: false, error: 'unavailable' };
    if (this.desktopBridgeEnabled === false) return { ok: false, error: 'desktop_bridge_disabled' };
    const cookiesChanged = await this._syncBackendCookies();
    if (this.disposed || !this.view || !this.toolbarView) return { ok: false, error: 'unavailable' };

    const target = readerUrlFor(url, bookId);
    const content = this.view.webContents;
    const requestedPage = Boolean(isWereadUrl(url) || String(bookId ?? '').trim());
    const current = content.getURL();
    let loadTarget = null;
    if (!isWereadUrl(current)) loadTarget = target;
    else if (requestedPage && current !== target) loadTarget = target;
    else if (cookiesChanged) loadTarget = current;
    if (loadTarget) {
      void content.loadURL(loadTarget).catch(() => {});
    }

    this._raiseViews();
    this.visible = true;
    this._applyLayout();
    this._startAccountPolling();
    this._pushState();
    this._notifyMain(true);
    if (content.getURL()) content.focus();
    return { ok: true };
  }

  setBounds(rawBounds, zoomFactor) {
    if (this.disposed) return;
    const bounds = cleanBounds(rawBounds);
    if (bounds) this.bounds = bounds;
    const nextZoom = Number(zoomFactor);
    if (Number.isFinite(nextZoom) && nextZoom > 0) this.zoomFactor = nextZoom;
    if (this.visible) this._applyLayout();
  }

  relayout() {
    if (!this.disposed && this.visible) this._applyLayout();
  }

  hide() {
    if (this.disposed) return;
    const wasVisible = this.visible;
    const wasOpenBounds = this.bounds;
    this.visible = false;
    this.bounds = null;
    this.panelBounds = null;
    this._stopAccountPolling();
    this._setViewVisibility(false);
    if (wasVisible || wasOpenBounds) this._notifyMain(false);
    const main = this._getMain();
    if (main) {
      try { main.focus(); } catch { /* focusing the page is best-effort */ }
    }
  }

  // -- views / layout ------------------------------------------------------

  _getMain() {
    try {
      const contents = this.getMainContents?.();
      return contents && !contents.isDestroyed?.() ? contents : null;
    } catch {
      return null;
    }
  }

  _ensureViews() {
    if (this.toolbarView && this.view) return;
    this.toolbarView = new WebContentsView({
      webPreferences: {
        preload: path.join(HERE, 'panel-toolbar-preload.cjs'),
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        webSecurity: true,
      },
    });
    this.view = new WebContentsView({
      webPreferences: {
        preload: path.join(HERE, 'panel-reader-preload.cjs'),
        partition: WEREAD_PARTITION,
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        nodeIntegrationInSubFrames: true,
        webSecurity: true,
      },
    });
    this._setViewVisibility(false);
    this._wireToolbar();
    this._wireWereadView();
    this._registerIpc();
    void this.toolbarView.webContents.loadFile(path.join(HERE, 'index.html')).catch(() => {});
  }

  _raiseViews() {
    if (!this.hostWindow || this.hostWindow.isDestroyed()) return;
    const container = this.hostWindow.contentView;
    for (const child of [this.toolbarView, this.view]) {
      if (!child) continue;
      try { container.removeChildView(child); } catch { /* not attached yet */ }
      try { container.addChildView(child); } catch { /* window closing */ }
    }
  }

  _setViewVisibility(visible) {
    for (const child of [this.toolbarView, this.view]) {
      if (!child) continue;
      try { child.setVisible(visible); } catch { /* view disposed */ }
    }
  }

  _applyLayout() {
    if (this.disposed || !this.visible) return;
    if (!this.hostWindow || this.hostWindow.isDestroyed() || !this.toolbarView || !this.view) return;
    let contentBounds;
    try {
      contentBounds = this.hostWindow.getContentBounds();
    } catch {
      return;
    }
    const context = {
      zoomFactor: this.zoomFactor,
      offsetY: this.headerHeight,
      containerWidth: contentBounds.width,
      containerHeight: contentBounds.height,
    };
    const panel = this.bounds
      ? computePanelBounds(this.bounds, context)
      : fullPanelBounds(context);
    this.panelBounds = panel;
    if (!panel) {
      this._setViewVisibility(false);
      return;
    }
    const split = splitPanelBounds(panel);
    if (!split) {
      this._setViewVisibility(false);
      return;
    }
    try {
      this.toolbarView.setBounds(split.toolbar);
      this.view.setBounds(split.content);
      this._setViewVisibility(true);
    } catch {
      this._setViewVisibility(false);
    }
  }

  // -- wiring --------------------------------------------------------------

  _wireToolbar() {
    const toolbar = this.toolbarView.webContents;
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
    content.on('before-input-event', (event, input) => {
      if (input?.type === 'keyDown' && input.key === 'Escape' && this.fullscreenActive) {
        event.preventDefault();
        this._requestToggleFullscreen();
      }
    });
    this._attachReadInfoObserver(content);
    content.on('context-menu', (_event, params) => {
      if (!this.hostWindow || this.hostWindow.isDestroyed()) return;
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
      menu.popup({ window: this.hostWindow });
    });
  }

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
      if (
        event.sender !== this.toolbarView?.webContents
        || event.senderFrame !== this.toolbarView.webContents.mainFrame
      ) {
        throw new Error('Untrusted WeRead panel toolbar IPC caller');
      }
    };
    const weread = event => {
      if (event.sender !== this.view?.webContents) throw new Error('Untrusted WeRead panel view IPC caller');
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

    addOn('weread-panel:capture', weread, capture => {
      this._recordCapture(capture, { notify: !this._autoCopying });
    });
    addOn('weread-panel:selection', weread, selection => {
      this._recordSelection(selection);
    });
    addOn('weread-panel:context', weread, ctx => {
      this._setContext({
        url: isWereadUrl(ctx?.url) ? ctx.url : this.lastContext.url,
        chapterTitle: String(ctx?.chapterTitle ?? '').trim(),
      });
    });

    addHandle('weread-panel:init', toolbar, () => this.snapshot());
    addHandle('weread-panel:status', toolbar, () => this.snapshot());
    addHandle('weread-panel:back', toolbar, () => {
      const content = this.view?.webContents;
      try {
        if (content && !content.isDestroyed() && content.navigationHistory.canGoBack()) {
          content.navigationHistory.goBack();
        }
      } catch { /* navigation unavailable */ }
      return true;
    });
    addHandle('weread-panel:forward', toolbar, () => {
      const content = this.view?.webContents;
      try {
        if (content && !content.isDestroyed() && content.navigationHistory.canGoForward()) {
          content.navigationHistory.goForward();
        }
      } catch { /* navigation unavailable */ }
      return true;
    });
    addHandle('weread-panel:refresh', toolbar, () => {
      const content = this.view?.webContents;
      if (content && !content.isDestroyed()) content.reload();
      return true;
    });
    addHandle('weread-panel:home', toolbar, () => {
      const content = this.view?.webContents;
      if (content && !content.isDestroyed()) void content.loadURL(WEREAD_ORIGIN).catch(() => {});
      return true;
    });
    addHandle('weread-panel:send', toolbar, () => this._sendFromMain());
    addHandle('weread-panel:read-clipboard', toolbar, () => {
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
    addHandle('weread-panel:logout', toolbar, () => this._clearProfile({ notifyBackend: true }));
    addHandle('weread-panel:close', toolbar, () => {
      this.hide();
      return { ok: true };
    });
    addHandle('weread-panel:open-external', toolbar, (target) => {
      const url = String(target ?? '');
      if (/^https?:/.test(url) && !isWereadUrl(url)) void shell.openExternal(url);
      return true;
    });
    addHandle('weread-panel:toggle-fullscreen', toolbar, () => {
      const requested = this._requestToggleFullscreen();
      return { ok: requested };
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
    this._sendToReaderFrames('weread-panel:copy-request');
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

  // Ask the reader page to run its own copy handler for the current selection.
  // WeRead's reader renders to canvas and only exposes the selected passage
  // through the page's `copy` event, so clicking "Quote Selection" triggers
  // that same path instead of requiring a manual Ctrl+C. A preload fallback
  // runs `execCommand('copy')`, and the clipboard diff covers the case where
  // the page wrote the selection but the event listener did not observe it.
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
      this._notifyMainEvent('desktop-weread:quoted', {
        selectionId: String(result?.selection_id ?? ''),
        quote: payload.quote,
        bookId: payload.book_id,
        chapterTitle: payload.chapter_title,
      });
      return { ok: true, result, sent };
    } catch (error) {
      return { ok: false, code: 'network_error', message: String(error?.message ?? error) };
    }
  }

  async _clearProfile({ notifyBackend = false } = {}) {
    if (notifyBackend && this.backendURL) {
      try {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
        await fetch(`${this.backendURL}/api/weread/logout`, {
          method: 'POST',
          signal: controller.signal,
        });
        clearTimeout(timer);
      } catch { /* clearing the local reader session still proceeds */ }
    }
    try {
      await session.fromPartition(WEREAD_PARTITION).clearStorageData({
        storages: ['cookies', 'localstorage', 'cache'],
      });
    } catch { /* partition may already be gone */ }
    this.wasBound = false;
    this._cookieSignature = '';
    this.lastCapture = null;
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
      embedded: true,
      fullscreen: Boolean(this.fullscreenActive),
      ...extra,
    };
  }

  _pushState(extra = {}) {
    if (this.disposed) return;
    const toolbar = this.toolbarView?.webContents;
    if (!toolbar || toolbar.isDestroyed()) return;
    toolbar.send('weread-panel:state', this.snapshot(extra));
  }

  _notifyMain(open, extra = {}) {
    const main = this._getMain();
    if (!main) return;
    try {
      main.send('desktop-weread:state', {
        open: Boolean(open),
        embedded: true,
        url: this.lastContext.url,
        bookId: this.lastContext.bookId,
        bookTitle: this.bookTitle,
        chapterTitle: this.lastContext.chapterTitle,
        ...extra,
      });
    } catch { /* main content went away */ }
  }

  _notifyMainEvent(channel, payload) {
    const main = this._getMain();
    if (!main) return;
    try {
      main.send(channel, payload);
    } catch { /* main content went away */ }
  }

  setFullscreenActive(active) {
    const next = active === true;
    if (next === this.fullscreenActive) return;
    this.fullscreenActive = next;
    this._pushState();
  }

  _requestToggleFullscreen() {
    const main = this._getMain();
    if (!main) return false;
    try {
      main.send('desktop-weread:command', { type: 'toggle-fullscreen' });
      return true;
    } catch {
      return false;
    }
  }

  // -- proxy ---------------------------------------------------------------

  async _applyProxy() {
    if (!this.backendURL) return;
    let value = '';
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), PROXY_TIMEOUT_MS);
      const response = await fetch(`${this.backendURL}/api/weread/settings`, {
        signal: controller.signal,
      });
      clearTimeout(timer);
      if (response.ok) {
        const body = await response.json();
        value = String(body?.browser_proxy ?? '');
        this.desktopBridgeEnabled = body?.desktop_bridge_enabled !== false;
      }
    } catch { /* backend not ready or timed out: keep the current proxy */ return; }
    if (this.disposed) return;
    const config = normalizeProxyConfig(value);
    const key = JSON.stringify(config);
    if (key === this._proxyKey) return;
    try {
      await session.fromPartition(WEREAD_PARTITION).setProxy(config);
      this._proxyKey = key;
    } catch { /* leave Chromium's default proxy config in place */ }
  }

  // -- account profile cleanup ---------------------------------------------

  _startAccountPolling() {
    if (this.accountTimer) clearInterval(this.accountTimer);
    this.accountTimer = setInterval(() => void this._pollAccount(), ACCOUNT_POLL_MS);
    void this._pollAccount();
  }

  _stopAccountPolling() {
    if (this.accountTimer) clearInterval(this.accountTimer);
    this.accountTimer = null;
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
      const changed = await this._syncBackendCookies();
      if (changed && this.view && !this.view.webContents.isDestroyed()) {
        const current = this.view.webContents.getURL();
        if (isWereadUrl(current)) {
          void this.view.webContents.loadURL(current).catch(() => {});
        }
      }
      if (!this.wasBound) {
        this.wasBound = true;
        this._pushState();
      }
    }
  }

  // -- backend cookie sync -------------------------------------------------

  _backendCookiePath() {
    return wereadCookiePath(this.runtimeHome, this.accountId);
  }

  _syncBackendCookies() {
    if (this._cookieSyncPromise) return this._cookieSyncPromise;
    this._cookieSyncPromise = this._doSyncBackendCookies()
      .catch(() => false)
      .finally(() => { this._cookieSyncPromise = null; });
    return this._cookieSyncPromise;
  }

  async _doSyncBackendCookies() {
    const cookiePath = this._backendCookiePath();
    if (!cookiePath) return false;
    let info;
    try {
      info = await stat(cookiePath);
    } catch {
      return false;
    }
    if (!info.isFile() || info.size <= 0 || info.size > 2 * 1024 * 1024) return false;
    const signature = `${info.mtimeMs}:${info.size}`;
    if (signature === this._cookieSignature) return false;
    let parsed;
    try {
      parsed = JSON.parse(await readFile(cookiePath, 'utf8'));
    } catch {
      return false;
    }
    const cookies = normalizeWereadCookies(parsed);
    if (!cookies.length) return false;
    try {
      const ses = session.fromPartition(WEREAD_PARTITION);
      await ses.clearStorageData({ storages: ['cookies'] });
      for (const cookie of cookies) await ses.cookies.set(cookie);
      try { await ses.cookies.flushStore(); } catch { /* best effort */ }
    } catch {
      return false;
    }
    if (this.disposed) return false;
    this._cookieSignature = signature;
    return true;
  }

  // -- teardown ------------------------------------------------------------

  dispose() {
    if (this.disposed) return;
    const wasVisible = this.visible;
    this.disposed = true;
    if (wasVisible) this._notifyMain(false);
    this.visible = false;
    this.bounds = null;
    this._stopAccountPolling();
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
    const hostAlive = this.hostWindow && !this.hostWindow.isDestroyed();
    for (const child of [this.toolbarView, this.view]) {
      if (!child) continue;
      try {
        if (hostAlive) this.hostWindow.contentView.removeChildView(child);
      } catch { /* window or view gone */ }
      try {
        if (!child.webContents.isDestroyed()) child.webContents.close();
      } catch { /* already closed */ }
    }
    this.toolbarView = null;
    this.view = null;
    this.lastCapture = null;
    this.lastContext = { url: '', chapterTitle: '', bookId: null };
  }
}
