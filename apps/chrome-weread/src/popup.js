/**
 * Popup logic. Reads the latest capture from the active tab's content script
 * (one-shot) and, on click, asks the background to send it.
 */
(function () {
  "use strict";

  const quoteEl = document.getElementById("quote");
  const sendBtn = document.getElementById("sendBtn");
  const settingsBtn = document.getElementById("settingsBtn");
  const statusEl = document.getElementById("status");

  function setStatus(message, kind) {
    statusEl.textContent = message;
    statusEl.className = kind || "";
  }

  function askActiveTabForCapture() {
    return new Promise((resolve) => {
      chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
        const tab = tabs && tabs[0];
        if (!tab || tab.id == null) {
          resolve(null);
          return;
        }
        chrome.tabs.sendMessage(
          tab.id,
          { type: "weread-get-capture" },
          (response) => {
            if (chrome.runtime.lastError) {
              resolve(null);
              return;
            }
            resolve(response && response.ok ? response : null);
          }
        );
      });
    });
  }

  (async () => {
    const capture = await askActiveTabForCapture();
    if (capture && capture.hasCapture) {
      quoteEl.textContent = capture.quote;
      sendBtn.disabled = false;
    } else {
      quoteEl.textContent = "（未检测到复制内容）请在微信读书阅读页复制选中文字。";
      sendBtn.disabled = true;
    }
  })();

  sendBtn.addEventListener("click", () => {
    setStatus("发送中…");
    sendBtn.disabled = true;
    chrome.runtime.sendMessage(
      { type: "weread-popup-send" },
      (response) => {
        if (chrome.runtime.lastError) {
          setStatus(`发送失败：${chrome.runtime.lastError.message || ""}`, "err");
          sendBtn.disabled = false;
          return;
        }
        if (response && response.ok) {
          setStatus("已发送到 DeepTutor。", "ok");
          quoteEl.textContent = "（已发送）";
        } else {
          setStatus(
            `发送失败：${(response && response.error) || "未知错误"}`,
            "err"
          );
          sendBtn.disabled = false;
        }
      }
    );
  });

  settingsBtn.addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
  });
})();
