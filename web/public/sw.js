/*
 * DeepTutor Web Push service worker.
 *
 * Lives only to receive push messages and show system notifications while
 * no DeepTutor tab is open (backgrounded phone, closed laptop tab). Page-open
 * notification paths do not go through here.
 */

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_err) {
    payload = { body: event.data ? event.data.text() : "" };
  }
  const title = payload.title || "DeepTutor";
  event.waitUntil(
    self.registration.showNotification(title, {
      body: payload.body || "",
      tag: payload.tag || "deeptutor-turn",
      // Same tag replaces the previous notification instead of stacking.
      renotify: Boolean(payload.tag),
      icon: "/logo-ver2.png",
      badge: "/favicon-32x32.png",
      data: { url: payload.url || "/chat" },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL(
    (event.notification.data && event.notification.data.url) || "/chat",
    self.location.origin,
  ).toString();
  event.waitUntil(
    (async () => {
      const clientList = await self.clients.matchAll({
        type: "window",
        includeUncontrolled: true,
      });
      for (const client of clientList) {
        if (client.url === target) {
          await client.focus();
          return;
        }
      }
      // An open DeepTutor tab on another route navigates instead of spawning
      // a duplicate window.
      for (const client of clientList) {
        if (client.url.startsWith(self.location.origin)) {
          await client.navigate(target).catch(() => undefined);
          await client.focus();
          return;
        }
      }
      await self.clients.openWindow(target);
    })(),
  );
});
