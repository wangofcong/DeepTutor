// Toolbar page for the WeRead capture bridge. A thin trusted client of the
// preload API: renders state pushed from the main process and forwards user
// clicks. All network, clipboard and weread.qq.com access stays in main.

(() => {
  const MESSAGES = {
    en: {
      book: 'WeRead',
      back: 'Back',
      forward: 'Forward',
      refresh: 'Reload',
      home: 'Home',
      clipboard: 'Read from Clipboard',
      send: 'Quote Selection',
      logout: 'Log out of WeRead',
      nothingCaptured: 'Select a passage in the reader, then click “Quote Selection”.',
      captured: 'Passage captured. Click “Quote Selection” to send it to DeepTutor.',
      clipboardEmpty: 'The clipboard is empty. Copy a passage first (Ctrl+C).',
      sent: 'Quoted into DeepTutor.',
      sendFailed: 'Failed to send the selection.',
      notReaderPage: 'This is not a WeRead reader page. Open a book to quote from it.',
      quoteTooLong: 'The passage is too long (over 2000 characters). Split it and try again.',
      backendUnavailable: 'DeepTutor is not ready yet. Try again in a moment.',
      profileCleared: 'WeRead session cleared. Log in again to continue reading.',
      logoutConfirm: 'Log out of WeRead and clear the reader session?',
      pageGone: 'The reader page stopped unexpectedly. Refresh to continue.',
      copiedClipboard: 'Read from clipboard. Click “Quote Selection” to send it.',
      close: 'Close reader',
      fullscreen: 'Fullscreen learning',
      exitFullscreen: 'Exit fullscreen learning',
    },
    zh: {
      book: '微信读书',
      back: '后退',
      forward: '前进',
      refresh: '刷新',
      home: '首页',
      clipboard: '从剪贴板读取',
      send: '引用选中文本',
      logout: '退出登录',
      nothingCaptured: '请先在阅读器中选中正文，再点击「引用选中文本」。',
      captured: '已捕获选中文本，点击「引用选中文本」发送到 DeepTutor。',
      clipboardEmpty: '剪贴板为空，请先复制一段正文（Ctrl+C）。',
      sent: '已引用到 DeepTutor。',
      sendFailed: '引用发送失败。',
      notReaderPage: '当前页面不是微信读书阅读页，请打开一本书后再引用。',
      quoteTooLong: '引用的段落过长（超过 2000 字），请分段后再引用。',
      backendUnavailable: 'DeepTutor 尚未就绪，请稍后重试。',
      profileCleared: '已清除微信读书会话，请重新登录继续阅读。',
      logoutConfirm: '退出微信读书并清除阅读器会话？',
      pageGone: '阅读器页面意外退出，请刷新继续。',
      copiedClipboard: '已从剪贴板读取，点击「引用选中文本」发送。',
      close: '关闭阅读器',
      fullscreen: '全屏学习',
      exitFullscreen: '退出全屏学习',
    },
  };

  let language = 'en';
  let state = { pending: null, current: {}, canGoBack: false, canGoForward: false };
  let toastTimer = null;
  let sending = false;

  const $ = id => document.getElementById(id);
  const els = {
    back: $('back'),
    forward: $('forward'),
    refresh: $('refresh'),
    home: $('home'),
    book: $('book'),
    chapter: $('chapter'),
    clipboard: $('clipboard'),
    send: $('send'),
    logout: $('logout'),
    fullscreen: $('fullscreen'),
    close: $('close'),
    toast: $('toast'),
  };

  const t = key => MESSAGES[language]?.[key] ?? MESSAGES.en[key] ?? key;

  function setTitle(button, key) {
    button.title = t(key);
    button.setAttribute('aria-label', t(key));
  }

  function applyState(next) {
    const languageChanged = Boolean(next.language && next.language !== language);
    if (next.language) language = next.language;
    if (next.theme) document.documentElement.dataset.theme = next.theme === 'dark' || next.theme === 'glass' ? 'dark' : 'light';
    state = { ...state, ...next };
    const { current, pending, canGoBack, canGoForward } = state;
    els.book.textContent = current?.bookTitle || t('book');
    els.chapter.textContent = current?.chapterTitle || '';
    els.back.disabled = !canGoBack;
    els.forward.disabled = !canGoForward;
    els.send.disabled = sending;
    els.close.hidden = !state.embedded;
    const canFullscreen = Boolean(state.embedded && typeof window.wereadBridge.toggleFullscreen === 'function');
    els.fullscreen.hidden = !canFullscreen;
    els.fullscreen.setAttribute('aria-pressed', state.fullscreen ? 'true' : 'false');
    els.fullscreen.title = t(state.fullscreen ? 'exitFullscreen' : 'fullscreen');
    els.fullscreen.setAttribute('aria-label', els.fullscreen.title);
    if (pending?.chapterTitle) els.chapter.textContent = pending.chapterTitle;
    if (languageChanged) translateStatic();
  }

  function showToast(message, error = false, duration = 4200) {
    els.toast.textContent = message;
    els.toast.classList.toggle('error', error);
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { els.toast.hidden = true; }, duration);
  }

  async function sendSelection() {
    if (sending) return;
    sending = true;
    els.send.disabled = true;
    try {
      const result = await window.wereadBridge.send();
      if (result?.ok) {
        showToast(t('sent'));
      } else {
        const code = result?.code || 'sendFailed';
        const message = code === 'http_error' || code === 'network_error'
          ? `${t('sendFailed')}${result?.message ? ` (${result.message})` : ''}`
          : t(code) || t('sendFailed');
        showToast(message, true);
      }
    } finally {
      sending = false;
      els.send.disabled = false;
    }
  }

  async function toggleFullscreen() {
    if (typeof window.wereadBridge.toggleFullscreen !== 'function') return;
    await window.wereadBridge.toggleFullscreen();
  }

  async function readClipboard() {
    const result = await window.wereadBridge.readClipboard();
    if (result?.ok) showToast(t('copiedClipboard'));
    else showToast(t('clipboardEmpty'), true);
  }

  async function logout() {
    if (!window.confirm(t('logoutConfirm'))) return;
    await window.wereadBridge.logout();
  }

  setTitle(els.back, 'back');
  setTitle(els.forward, 'forward');
  setTitle(els.refresh, 'refresh');
  setTitle(els.home, 'home');
  setTitle(els.clipboard, 'clipboard');
  setTitle(els.logout, 'logout');
  setTitle(els.close, 'close');
  els.close.hidden = true;

  els.back.addEventListener('click', () => void window.wereadBridge.back());
  els.forward.addEventListener('click', () => void window.wereadBridge.forward());
  els.refresh.addEventListener('click', () => void window.wereadBridge.refresh());
  els.home.addEventListener('click', () => void window.wereadBridge.home());
  els.send.addEventListener('click', () => void sendSelection());
  els.clipboard.addEventListener('click', () => void readClipboard());
  els.logout.addEventListener('click', () => void logout());
  els.close.addEventListener('click', () => void window.wereadBridge.close?.());
  els.fullscreen.addEventListener('click', () => void toggleFullscreen());

  // Keep the send label translated after a language change.
  function translateStatic() {
    els.send.textContent = t('send');
    els.clipboard.textContent = t('clipboard');
    els.logout.textContent = t('logout');
    setTitle(els.back, 'back');
    setTitle(els.forward, 'forward');
    setTitle(els.refresh, 'refresh');
    setTitle(els.home, 'home');
    setTitle(els.clipboard, 'clipboard');
    setTitle(els.logout, 'logout');
    setTitle(els.close, 'close');
    els.fullscreen.title = t(state.fullscreen ? 'exitFullscreen' : 'fullscreen');
    els.fullscreen.setAttribute('aria-label', els.fullscreen.title);
  }

  window.wereadBridge.onState(applyState);
  window.wereadBridge.init().then(next => { translateStatic(); applyState(next); });
  window.wereadBridge.status().then(next => { translateStatic(); applyState(next); });
})();
