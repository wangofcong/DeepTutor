/**
 * Web Push client plumbing: service-worker registration, browser
 * subscription, and backend registration bookkeeping.
 *
 * The subscription lifecycle is intentionally reflected in backend state:
 * "notifications on" == a stored subscription for this browser. No extra
 * toggle persistence is needed beyond the subscription itself.
 */

const SERVICE_WORKER_PATH = "/sw.js";

export type PushSupportReason =
  | "insecure" // http:// (except localhost) — push API unavailable
  | "unsupported" // no PushManager (old browser / iOS Safari tab not added to home screen)
  | "denied"; // Notification.permission === "denied"

export type PushSubscribeResult =
  | { ok: true }
  | { ok: false; reason: PushSupportReason | "backend" | "sw" };

function urlBase64ToUint8Array(base64String: string): Uint8Array {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(base64);
  const output = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

export function pushSupportReason(): PushSupportReason | null {
  if (typeof window === "undefined") return "unsupported";
  if (!("serviceWorker" in navigator)) return "unsupported";
  if (!("PushManager" in window)) return "unsupported";
  if (typeof Notification === "undefined") return "unsupported";
  // iOS Safari only exposes push for installed (home-screen) PWAs.
  if (!window.isSecureContext && window.location.hostname !== "localhost") {
    return "insecure";
  }
  if (Notification.permission === "denied") return "denied";
  return null;
}

export async function registerPushServiceWorker(): Promise<ServiceWorkerRegistration | null> {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return null;
  try {
    return await navigator.serviceWorker.register(SERVICE_WORKER_PATH, { scope: "/" });
  } catch {
    return null;
  }
}

export async function isPushSubscribed(): Promise<boolean> {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return false;
  try {
    const registration = await navigator.serviceWorker.getRegistration();
    const subscription = await registration?.pushManager.getSubscription();
    return Boolean(subscription);
  } catch {
    return false;
  }
}

export async function subscribeToPush(): Promise<PushSubscribeResult> {
  const unsupported = pushSupportReason();
  if (unsupported) return { ok: false, reason: unsupported };

  const permission = await Notification.requestPermission();
  if (permission !== "granted") {
    return { ok: false, reason: permission === "denied" ? "denied" : "sw" };
  }

  const registration = await registerPushServiceWorker();
  if (!registration) return { ok: false, reason: "sw" };
  if (!registration.pushManager) return { ok: false, reason: "unsupported" };

  let vapidPublicKey: string;
  try {
    const response = await fetch("/api/push/vapid-public-key");
    if (!response.ok) return { ok: false, reason: "backend" };
    vapidPublicKey = (await response.json()).public_key;
  } catch {
    return { ok: false, reason: "backend" };
  }

  try {
    let subscription = await registration.pushManager.getSubscription();
    if (!subscription) {
      subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidPublicKey) as BufferSource,
      });
    }
    const json = subscription.toJSON();
    const response = await fetch("/api/push/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint: json.endpoint, keys: json.keys }),
    });
    if (!response.ok) return { ok: false, reason: "backend" };
    return { ok: true };
  } catch {
    return { ok: false, reason: "unsupported" };
  }
}

export async function unsubscribeFromPush(): Promise<boolean> {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return false;
  try {
    const registration = await navigator.serviceWorker.getRegistration();
    const subscription = await registration?.pushManager.getSubscription();
    if (!subscription) return true;
    await fetch("/api/push/unsubscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint: subscription.endpoint }),
    });
    await subscription.unsubscribe();
    return true;
  } catch {
    return false;
  }
}
