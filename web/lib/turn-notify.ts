/**
 * Turn-completion awareness while the page is not the foreground tab.
 *
 * Two channels, both fired when a turn's ``done`` event arrives:
 * - a document.title flash ("✅ … / ⚠️ …" alternating with the real title)
 *   until the tab is focused again;
 * - a system notification through the service worker (or the page-level
 *   Notification API as fallback), so a backgrounded tab still surfaces
 *   completion even without a push subscription.
 */

let flashTimer: ReturnType<typeof setInterval> | null = null;
let flashOriginalTitle: string | null = null;

function stopTitleFlash(): void {
  if (flashTimer !== null) {
    clearInterval(flashTimer);
    flashTimer = null;
  }
  if (flashOriginalTitle !== null) {
    document.title = flashOriginalTitle;
    flashOriginalTitle = null;
  }
}

function startTitleFlash(icon: string): void {
  if (typeof document === "undefined") return;
  if (flashTimer !== null) return; // already flashing for an earlier turn
  flashOriginalTitle = document.title;
  let showIcon = true;
  flashTimer = setInterval(() => {
    if (document.visibilityState === "visible") {
      stopTitleFlash();
      return;
    }
    document.title = showIcon ? `${icon} ${flashOriginalTitle ?? ""}` : String(flashOriginalTitle);
    showIcon = !showIcon;
  }, 1200);
  // Focus/visibility is the definitive stop signal.
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.visibilityState === "visible") stopTitleFlash();
    },
    { once: true },
  );
}

function showSystemNotification(title: string, body: string, url: string): void {
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  const options: NotificationOptions = {
    body,
    tag: `deeptutor:${url}`,
    data: { url },
  };
  if (typeof navigator !== "undefined" && navigator.serviceWorker) {
    void navigator.serviceWorker
      .getRegistration()
      .then((registration) => {
        if (registration) {
          void registration.showNotification(title, options);
        } else {
          new Notification(title, options);
        }
      })
      .catch(() => {
        new Notification(title, options);
      });
  } else {
    new Notification(title, options);
  }
}

/**
 * Called when a turn's done event arrives. Safe to call unconditionally —
 * everything inside is a no-op unless the tab is hidden.
 */
export function notifyTurnFinished(
  status: string,
  label: string,
  sessionUrl: string,
): void {
  if (typeof document === "undefined") return;
  if (document.visibilityState === "visible") return;
  const completed = status === "completed";
  const icon = completed ? "✅" : "⚠️";
  startTitleFlash(icon);
  showSystemNotification(
    completed ? `✅ ${label || "DeepTutor"}` : `⚠️ ${label || "DeepTutor"}`,
    completed ? label : status,
    sessionUrl,
  );
}
