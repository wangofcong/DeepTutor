/**
 * Popup logic. Previews the latest capture (peek — non-draining), sends it via
 * the background, and offers an undo button for the most recent send.
 */
(function () {
  "use strict";

  const quoteEl = document.getElementById("quote");
  const sendBtn = document.getElementById("sendBtn");
  const settingsBtn = document.getElementById("settingsBtn");
  const statusEl = document.getElementById("status");
  const recentEl = document.getElementById("recent");
  const recentQuoteEl = document.getElementById("recentQuote");
  const undoBtn = document.getElementById("undoBtn");
  const LAST_SENT_KEY = "dtWereadLastSent";

  function setStatus(message, kind) {
    statusEl.textContent = message;
    statusEl.className = kind || "";
  }

  function askActiveTabForCapture(peek) {
    return new Promise((resolve) => {
      chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
        const tab = tabs && tabs[0];
        if (!tab || tab.id == null) {
          resolve({ unreachable: true });
          return;
        }
        chrome.tabs.sendMessage(
          tab.id,
          { type: peek ? "weread-peek-capture" : "weread-get-capture" },
          (response) => {
            if (chrome.runtime.lastError || !response) {
              // No content script in this tab: not a WeRead page, or the
              // extension was reloaded/updated after the tab was opened.
              resolve({ unreachable: true });
              return;
            }
            resolve(response.ok ? response : null);
          }
        );
      });
    });
  }

  function renderLastSent(lastSent) {
    if (lastSent && lastSent.selection_id) {
      recentQuoteEl.textContent = `最近已发送：${lastSent.quote || "…"}`;
      recentEl.classList.remove("hidden");
    } else {
      recentEl.classList.add("hidden");
    }
  }

  (async () => {
    // Peek (not drain) so the actual send still finds the capture.
    const capture = await askActiveTabForCapture(true);
    if (capture && capture.unreachable) {
      quoteEl.textContent =
        "未连接到微信读书页面：请确认当前标签是 weread.qq.com；若扩展刚更新/重载，请刷新微信读书页面（F5）后再试。";
      sendBtn.disabled = true;
    } else if (capture && capture.hasCapture) {
      quoteEl.textContent = capture.quote;
      sendBtn.disabled = false;
    } else {
      quoteEl.textContent = "（未检测到选中内容）请在微信读书阅读页选中文字，按 Alt+S（自动复制并发送）。";
      sendBtn.disabled = true;
    }
    const stored = await chrome.storage.local.get(LAST_SENT_KEY);
    renderLastSent(stored[LAST_SENT_KEY]);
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
          setStatus("已发送到 DeepTutor（通知可撤销）。", "ok");
          quoteEl.textContent = "（已发送）";
          sendBtn.disabled = false;
          // Show the undo surface for the just-sent selection.
          chrome.storage.local.get(LAST_SENT_KEY, (stored) => {
            renderLastSent(stored[LAST_SENT_KEY]);
          });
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

  undoBtn.addEventListener("click", () => {
    undoBtn.disabled = true;
    chrome.runtime.sendMessage({ type: "weread-undo-send" }, (response) => {
      if (chrome.runtime.lastError) {
        setStatus(`撤销失败：${chrome.runtime.lastError.message || ""}`, "err");
        undoBtn.disabled = false;
        return;
      }
      if (response && response.ok) {
        setStatus("已撤销最近一次发送。", "ok");
        renderLastSent(null);
      } else {
        setStatus(
          `撤销失败：${(response && response.error) || "未知错误"}`,
          "err"
        );
        renderLastSent(null);
        undoBtn.disabled = false;
      }
    });
  });

  settingsBtn.addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
  });
})();
