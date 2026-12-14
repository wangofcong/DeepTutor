/**
 * Options page logic — pair with a one-time token, verify, or unpair.
 * Uses WereadCore (loaded by the extension's default CSP from options.html via
 * a classic <script> tag added below; the page itself has no chrome API
 * beyond storage).
 */
(function () {
  "use strict";

  const STORAGE_KEYS = {
    baseUrl: "dtWereadBaseUrl",
    deviceKey: "dtWereadDeviceKey",
    accountId: "dtWereadAccountId",
    username: "dtWereadUsername",
    deviceName: "dtWereadDeviceName",
  };

  const baseUrlInput = document.getElementById("baseUrl");
  const tokenInput = document.getElementById("token");
  const deviceNameInput = document.getElementById("deviceName");
  const pairBtn = document.getElementById("pairBtn");
  const checkBtn = document.getElementById("checkBtn");
  const unpairBtn = document.getElementById("unpairBtn");
  const statusEl = document.getElementById("status");

  async function loadConfig() {
    const stored = await chrome.storage.local.get(STORAGE_KEYS);
    return {
      baseUrl: stored[STORAGE_KEYS.baseUrl] || WereadCore.DEFAULT_BASE_URL,
      deviceKey: stored[STORAGE_KEYS.deviceKey] || "",
      accountId: stored[STORAGE_KEYS.accountId] || "",
      username: stored[STORAGE_KEYS.username] || "",
    };
  }

  function setStatus(message, kind) {
    statusEl.textContent = message;
    statusEl.className = kind || "";
  }

  function busy(button, disabled) {
    [pairBtn, checkBtn, unpairBtn].forEach((btn) => {
      btn.disabled = disabled;
    });
    if (!disabled) button.disabled = false;
  }

  chrome.storage.local.get(STORAGE_KEYS, (stored) => {
    baseUrlInput.value = stored[STORAGE_KEYS.baseUrl] || WereadCore.DEFAULT_BASE_URL;
    deviceNameInput.value = stored[STORAGE_KEYS.deviceName] || "Chrome";
  });

  pairBtn.addEventListener("click", async () => {
    const baseUrl = baseUrlInput.value.trim();
    const token = tokenInput.value.trim();
    if (!token) {
      setStatus("请先输入一次性配对令牌。", "err");
      return;
    }
    busy(pairBtn, true);
    setStatus("正在配对…");
    try {
      const result = await WereadCore.pair(
        baseUrl,
        token,
        deviceNameInput.value.trim()
      );
      await chrome.storage.local.set({
        [STORAGE_KEYS.baseUrl]: baseUrl,
        [STORAGE_KEYS.deviceKey]: result.device_key,
        [STORAGE_KEYS.accountId]: result.account_id,
        [STORAGE_KEYS.username]: result.username || "",
      });
      setStatus(
        `配对成功。\n账号：${result.account_id}\n设备：${result.device_id}\n现在可以到微信读书复制文字并右键发送了。`,
        "ok"
      );
      tokenInput.value = "";
    } catch (error) {
      setStatus(`配对失败：${error.message || String(error)}`, "err");
    } finally {
      busy(pairBtn, false);
    }
  });

  checkBtn.addEventListener("click", async () => {
    const config = await loadConfig();
    if (!config.deviceKey) {
      setStatus("尚未配对。请先输入令牌并点击「配对」。", "err");
      return;
    }
    busy(checkBtn, true);
    try {
      const result = await WereadCore.checkStatus(
        config.baseUrl,
        config.deviceKey
      );
      setStatus(
        `状态正常。\n账号：${result.account_id}\n用户：${result.username || "-"}\n地址：${config.baseUrl}`,
        "ok"
      );
    } catch (error) {
      setStatus(
        error.status === 401
          ? "设备密钥已失效（已撤销或后端已登出）。请重新生成令牌并配对。"
          : `无法连接 DeepTutor：${error.message || String(error)}`,
        "err"
      );
    } finally {
      busy(checkBtn, false);
    }
  });

  unpairBtn.addEventListener("click", async () => {
    const config = await loadConfig();
    if (!config.deviceKey) {
      setStatus("尚未配对。", "err");
      return;
    }
    busy(unpairBtn, true);
    try {
      await WereadCore.unpair(config.baseUrl, config.deviceKey);
      await chrome.storage.local.remove(Object.values(STORAGE_KEYS));
      setStatus("已取消配对，设备密钥已撤销。", "ok");
    } catch (error) {
      // Even if the backend is unreachable, forget the local key so the
      // extension stops sending; the server-side revocation (if any) can be
      // done in the DeepTutor UI.
      await chrome.storage.local.remove(Object.values(STORAGE_KEYS));
      setStatus(
        `本地密钥已清除（远端撤销失败：${error.message || String(error)}）。可以在 DeepTutor 网页里撤销该设备。`,
        "ok"
      );
    } finally {
      busy(unpairBtn, false);
    }
  });
})();
