/**
 * MV3 classic service worker for「发送到 DeepTutor」.
 *
 * - Registers a right-click menu "发送到 DeepTutor" on weread.qq.com.
 * - Sends via one shared path (sendActiveTab): context menu, popup, the Alt+S
 *   shortcut and the optional copy-then-auto-send trigger all funnel here.
 * - On success it records the last sent selection and shows a "已发送 · 点此
 *   撤销" notification; clicking that notification (or the popup's undo button)
 *   deletes the selection on the backend (owner-checked).
 * - The device key and base URL live in chrome.storage.local; the user pairs
 *   them on the options page with a one-time token issued by the DeepTutor UI.
 */
importScripts("core.js");

const MENU_ID = "weread-send-to-deeptutor";
const STORAGE_KEYS = {
  baseUrl: "dtWereadBaseUrl",
  deviceKey: "dtWereadDeviceKey",
  accountId: "dtWereadAccountId",
  username: "dtWereadUsername",
};
const LAST_SENT_KEY = "dtWereadLastSent";

// Throttle repeated "action needed" notices so a keypress burst doesn't spam.
const NOTICE_THROTTLE_MS = 60 * 1000;
let lastNoticeAt = 0;
let undoNotificationId = null;

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: MENU_ID,
    title: "发送到 DeepTutor",
    contexts: ["page", "selection"],
    documentUrlPatterns: ["https://weread.qq.com/*"],
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === MENU_ID && tab && tab.id != null) {
    sendActiveTab(tab.id);
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message && message.type === "weread-popup-send") {
    chrome.tabs.query(
      { active: true, currentWindow: true },
      (tabs) => {
        const tab = tabs && tabs[0];
        if (!tab || tab.id == null) {
          sendResponse({ ok: false, error: "no_active_tab" });
          return;
        }
        sendActiveTab(tab.id)
          .then((result) => sendResponse(result))
          .catch((error) =>
            sendResponse({ ok: false, error: error.message || String(error) })
          );
      }
    );
    return true; // async sendResponse
  }

  // Content-script trigger: Alt+S shortcut or copy-then-auto-send. On
  // non-reading pages (no book id) skip silently — the user did not
  // explicitly invoke this, so don't nag.
  if (message && message.type === "weread-send-capture") {
    const tabId = sender && sender.tab && sender.tab.id;
    if (tabId == null) {
      sendResponse({ ok: false, error: "no_tab" });
      return false;
    }
    sendActiveTab(tabId, { silentNoBook: true })
      .then((result) => sendResponse(result))
      .catch((error) =>
        sendResponse({ ok: false, error: error.message || String(error) })
      );
    return true; // async sendResponse
  }

  // Popup「撤销最近一次」button.
  if (message && message.type === "weread-undo-send") {
    undoLastSend()
      .then((result) => sendResponse(result))
      .catch((error) =>
        sendResponse({ ok: false, error: error.message || String(error) })
      );
    return true; // async sendResponse
  }

  return undefined;
});

// Clicking the "已发送 · 点此撤销" notification undoes the last send.
chrome.notifications.onClicked.addListener((notificationId) => {
  if (undoNotificationId && notificationId === undoNotificationId) {
    undoLastSend();
  }
});

async function loadConfig() {
  const stored = await chrome.storage.local.get(STORAGE_KEYS);
  return {
    baseUrl: stored[STORAGE_KEYS.baseUrl] || WereadCore.DEFAULT_BASE_URL,
    deviceKey: stored[STORAGE_KEYS.deviceKey] || "",
    accountId: stored[STORAGE_KEYS.accountId] || "",
  };
}

async function askCapture(tabId) {
  try {
    const response = await chrome.tabs.sendMessage(tabId, {
      type: "weread-get-capture",
    });
    return response && response.ok ? response : null;
  } catch (_err) {
    // No content script in this tab: not WeRead, or the tab predates the
    // extension being loaded/reloaded — the popup tells the user to refresh.
    return "unreachable";
  }
}

async function sendActiveTab(tabId, { silentNoBook = false } = {}) {
  const { baseUrl, deviceKey } = await loadConfig();
  if (!deviceKey) {
    if (notifyThrottled()) {
      notify("未配对", "请先打开扩展设置，输入 DeepTutor 生成的一次性令牌。");
    }
    return { ok: false, error: "not_paired" };
  }

  const capture = await askCapture(tabId);
  if (capture === "unreachable") {
    if (notifyThrottled()) {
      notify(
        "无法连接微信读书页面",
        "若扩展刚更新/重载，请刷新微信读书页面（F5）后重试。"
      );
    }
    return { ok: false, error: "content_unreachable" };
  }
  if (!capture || !capture.hasCapture || !capture.quote) {
    if (notifyThrottled()) {
      notify(
        "没有可发送的内容",
        "请先在微信读书阅读页复制选中的文字，再发送（Alt+S / 右键 / 插件图标）。"
      );
    }
    return { ok: false, error: "no_capture" };
  }
  if (!WereadCore.isWereadUrl(capture.url)) {
    if (notifyThrottled()) {
      notify("仅支持微信读书", "请在微信读书页面上使用。");
    }
    return { ok: false, error: "not_weread" };
  }

  const payload = WereadCore.buildSelectionPayload(capture);
  if (!payload.book_id) {
    if (!silentNoBook) {
      notify("无法识别书籍", "当前页面不是阅读页，请打开一本书后重试。");
    }
    return { ok: false, error: "no_book_id" };
  }

  try {
    const result = await WereadCore.sendSelection(baseUrl, deviceKey, payload);
    await recordSent(baseUrl, deviceKey, result, capture.quote);
    return { ok: true, result };
  } catch (error) {
    if (notifyThrottled()) {
      notify(
        "发送失败",
        error.status === 401
          ? "设备密钥已失效，请在扩展设置里重新配对。"
          : error.message || String(error)
      );
    }
    return { ok: false, error: error.message || String(error) };
  }
}

/** Remember the sent selection for undo and surface a "点此撤销" notice. */
async function recordSent(baseUrl, deviceKey, result, quote) {
  const selectionId = (result && result.selection_id) || "";
  if (!selectionId) return;
  const lastSent = {
    selection_id: selectionId,
    baseUrl,
    deviceKey,
    quote: String(quote || "").slice(0, 60),
    at: Date.now(),
  };
  await chrome.storage.local.set({ [LAST_SENT_KEY]: lastSent });
  const deduped = !!(result && result.deduped);
  showUndoNotification(
    deduped ? "这段文字之前已发送过 · 点此撤销" : "选中片段已保存 · 点此撤销"
  );
}

function showUndoNotification(message) {
  clearUndoNotification();
  chrome.notifications.create(
    {
      type: "basic",
      iconUrl: "icons/icon128.png",
      title: "已发送到 DeepTutor",
      message,
      priority: 1,
    },
    (notificationId) => {
      if (notificationId) undoNotificationId = notificationId;
    }
  );
}

function clearUndoNotification() {
  if (undoNotificationId) {
    chrome.notifications.clear(undoNotificationId, () => {});
    undoNotificationId = null;
  }
}

/** Undo the most recent send via the backend's owner-checked delete endpoint. */
async function undoLastSend() {
  const stored = await chrome.storage.local.get(LAST_SENT_KEY);
  const lastSent = stored[LAST_SENT_KEY];
  if (!lastSent || !lastSent.selection_id) {
    clearUndoNotification();
    return { ok: false, error: "nothing_to_undo" };
  }
  const baseUrl = lastSent.baseUrl || (await loadConfig()).baseUrl;
  const deviceKey = lastSent.deviceKey || (await loadConfig()).deviceKey;
  const selectionId = lastSent.selection_id;
  try {
    await WereadCore.deleteSelection(baseUrl, deviceKey, selectionId);
  } catch (error) {
    // Already deleted (404) or the device key is invalid (401) — the local
    // record is stale either way; drop it so the UI doesn't offer a dead undo.
    await chrome.storage.local.remove(LAST_SENT_KEY);
    clearUndoNotification();
    if (notifyThrottled()) {
      notify(
        "撤销失败",
        error.status === 404
          ? "这条选中片段已不存在（可能已在网页端删除）。"
          : error.status === 401
            ? "设备密钥已失效，请重新配对。"
            : error.message || String(error)
      );
    }
    return { ok: false, error: error.message || String(error), cleared: true };
  }
  await chrome.storage.local.remove(LAST_SENT_KEY);
  clearUndoNotification();
  notify("已撤销", "最近发送的选中片段已从 DeepTutor 删除。");
  return { ok: true, selection_id: selectionId };
}

function notifyThrottled() {
  const now = Date.now();
  if (now - lastNoticeAt < NOTICE_THROTTLE_MS) return false;
  lastNoticeAt = now;
  return true;
}

function notify(title, message) {
  try {
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icons/icon128.png",
      title,
      message,
      priority: 1,
    });
  } catch (_err) {
    // Notifications permission missing — silently fall back to badge.
    try {
      chrome.action.setBadgeText({ text: "!" });
    } catch (_err2) {
      /* no-op */
    }
  }
}
