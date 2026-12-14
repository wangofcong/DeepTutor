/**
 * MV3 classic service worker for「发送到 DeepTutor」.
 *
 * - Registers a right-click menu "发送到 DeepTutor" on weread.qq.com.
 * - On click (or from the popup), asks the content script for the latest
 *   user-copied passage, then POSTs it to the local DeepTutor backend with
 *   the stored device key. Nothing is sent automatically.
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

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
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
  return undefined;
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
    // Content script not injected (e.g. page loaded before the extension).
    return null;
  }
}

async function sendActiveTab(tabId) {
  const { baseUrl, deviceKey } = await loadConfig();
  if (!deviceKey) {
    notify("未配对", "请先打开扩展设置，输入 DeepTutor 生成的一次性令牌。");
    return { ok: false, error: "not_paired" };
  }

  const capture = await askCapture(tabId);
  if (!capture || !capture.hasCapture || !capture.quote) {
    notify(
      "没有可发送的内容",
      "请先在微信读书阅读页复制选中的文字，再右键“发送到 DeepTutor”。"
    );
    return { ok: false, error: "no_capture" };
  }
  if (!WereadCore.isWereadUrl(capture.url)) {
    notify("仅支持微信读书", "请在微信读书页面上使用。");
    return { ok: false, error: "not_weread" };
  }

  const payload = WereadCore.buildSelectionPayload(capture);
  if (!payload.book_id) {
    notify("无法识别书籍", "当前页面不是阅读页，请打开一本书后重试。");
    return { ok: false, error: "no_book_id" };
  }

  try {
    const result = await WereadCore.sendSelection(baseUrl, deviceKey, payload);
    notify(
      "已发送到 DeepTutor",
      result && result.deduped
        ? "这段文字之前已经发送过。"
        : "选中片段已保存，可以在 DeepTutor 里讨论它。"
    );
    return { ok: true, result };
  } catch (error) {
    notify(
      "发送失败",
      error.status === 401
        ? "设备密钥已失效，请在扩展设置里重新配对。"
        : error.message || String(error)
    );
    return { ok: false, error: error.message || String(error) };
  }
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
