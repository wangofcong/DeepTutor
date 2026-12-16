// Pure helpers for the embedded WeRead reader panel. No Electron imports so
// the desktop test suite can cover layout, URL and proxy normalization with
// plain `node --test`.

import path from 'node:path';
import { WEREAD_ORIGIN, isWereadUrl, webBookIdFromUrl } from './bridge-core.mjs';

export const PANEL_TOOLBAR_HEIGHT = 48;
export const PANEL_MIN_WIDTH = 260;
export const PANEL_MIN_HEIGHT = 160;

const READER_ID = /^[0-9a-zA-Z]{24}$/;

/**
 * Resolve the page to open in the embedded reader. A valid weread.qq.com URL
 * wins; otherwise a 24-char reader id (or one extracted from a URL) opens that
 * book's reader; no id opens the WeRead home page.
 */
export function readerUrlFor(url, bookId) {
  if (isWereadUrl(url)) return url;
  const rawId = String(bookId ?? '').trim();
  const extracted = typeof url === 'string'
    ? /\/web\/reader\/([0-9a-zA-Z]{24})/.exec(url)?.[1]
    : null;
  const id = READER_ID.test(rawId) ? rawId : extracted ?? webBookIdFromUrl(url);
  return id ? `${WEREAD_ORIGIN}/web/reader/${id}` : WEREAD_ORIGIN;
}

/**
 * Convert a renderer CSS rectangle to DIP bounds inside the host window's
 * content view. `zoomFactor` is the main content view's zoom (CSS px × zoom =
 * DIP); `offsetY` is the Windows header height above the content view. The
 * result is clamped to the window so a stale or bogus rectangle can never move
 * a native view off-screen.
 */
export function computePanelBounds(rect, {
  zoomFactor = 1,
  offsetX = 0,
  offsetY = 0,
  containerWidth,
  containerHeight,
  minWidth = PANEL_MIN_WIDTH,
  minHeight = PANEL_MIN_HEIGHT,
} = {}) {
  const x = Number(rect?.x);
  const y = Number(rect?.y);
  const rawWidth = Number(rect?.width);
  const rawHeight = Number(rect?.height);
  if (![x, y, rawWidth, rawHeight].every(Number.isFinite)) return null;
  const widthLimit = Number(containerWidth);
  const heightLimit = Number(containerHeight);
  if (!Number.isFinite(widthLimit) || widthLimit <= 0 || !Number.isFinite(heightLimit) || heightLimit <= 0) {
    return null;
  }
  const z = Number(zoomFactor);
  const scale = Number.isFinite(z) && z > 0 ? z : 1;
  const leftOffset = Number.isFinite(offsetX) ? offsetX : 0;
  const topOffset = Number.isFinite(offsetY) ? offsetY : 0;
  let width = Math.round(rawWidth * scale);
  let height = Math.round(rawHeight * scale);
  if (width < minWidth || height < minHeight) return null;
  const availableHeight = Math.max(0, heightLimit - topOffset);
  if (availableHeight < minHeight) return null;
  width = Math.min(width, Math.round(widthLimit));
  height = Math.min(height, Math.round(availableHeight));
  if (width < minWidth || height < minHeight) return null;
  const desiredX = Math.round(x * scale + leftOffset);
  const desiredY = Math.round(y * scale + topOffset);
  return {
    x: Math.max(0, Math.min(desiredX, Math.round(widthLimit) - width)),
    y: Math.max(topOffset, Math.min(desiredY, Math.round(heightLimit) - height)),
    width,
    height,
  };
}

/** The full content area below the Windows header, used when opened from the menu. */
export function fullPanelBounds({
  containerWidth,
  containerHeight,
  offsetY = 0,
} = {}) {
  return computePanelBounds(
    {
      x: 0,
      y: 0,
      width: Number(containerWidth),
      height: Math.max(0, Number(containerHeight) - Number(offsetY || 0)),
    },
    {
      offsetY,
      containerWidth,
      containerHeight,
      minWidth: 1,
      minHeight: 1,
    },
  );
}

/** Split the panel rectangle into its toolbar strip and reader content below it. */
export function splitPanelBounds(panel, toolbarHeight = PANEL_TOOLBAR_HEIGHT) {
  if (!panel) return null;
  const height = Math.max(0, Math.round(panel.height));
  const toolbar = Math.min(Math.max(0, Math.round(toolbarHeight)), height);
  return {
    toolbar: { x: panel.x, y: panel.y, width: panel.width, height: toolbar },
    content: {
      x: panel.x,
      y: panel.y + toolbar,
      width: panel.width,
      height: height - toolbar,
    },
  };
}

/**
 * Normalize the backend's `browser_proxy` setting into an Electron
 * `session.setProxy` config. Only HTTP(S) proxies are accepted (matching the
 * backend validator); credentials and paths are dropped so nothing secret is
 * copied into Chromium's proxy configuration.
 */
export function normalizeProxyConfig(value) {
  const text = String(value ?? '').trim();
  if (!text) return { mode: 'system' };
  const candidate = /^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : `http://${text}`;
  try {
    const url = new URL(candidate);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return { mode: 'system' };
    if (!url.hostname) return { mode: 'system' };
    return {
      proxyRules: `${url.protocol}//${url.host}`,
      proxyBypassRules: '<local>',
    };
  } catch {
    return { mode: 'system' };
  }
}

export const WEREAD_ACCOUNT_ID = 'local-admin';

/**
 * Path of the backend's saved Playwright cookie jar for the local desktop
 * account. The desktop app and its bundled core share one runtime home, so the
 * embedded reader can reuse the QR-login session without any cookie ever
 * crossing the HTTP API. Returns null for an empty runtime home or a bogus
 * account id.
 */
export function wereadCookiePath(runtimeHome, accountId = WEREAD_ACCOUNT_ID) {
  const root = String(runtimeHome ?? '').trim();
  const account = String(accountId ?? '').trim();
  if (!root || !/^[A-Za-z0-9_-]+$/.test(account)) return null;
  return path.join(
    root,
    'data',
    'system',
    'user-secrets',
    account,
    'weread',
    account,
    'cookies.json',
  );
}

/** Only cookies for weread.qq.com (host or subdomain) may enter the partition. */
export function isWereadCookieDomain(domain) {
  const value = String(domain ?? '').trim().toLowerCase();
  return value === 'weread.qq.com' || value.endsWith('.weread.qq.com');
}

function electronSameSite(value) {
  const raw = String(value ?? '').trim().toLowerCase();
  if (raw === 'strict') return 'strict';
  if (raw === 'lax') return 'lax';
  if (raw === 'none' || raw === 'no_restriction') return 'no_restriction';
  return 'unspecified';
}

/**
 * Convert one Playwright cookie into an Electron `cookies.set` record.
 * Invalid or non-WeRead cookies are dropped; values are never logged.
 */
export function toElectronCookie(cookie) {
  if (!cookie || typeof cookie !== 'object') return null;
  const name = typeof cookie.name === 'string' ? cookie.name : '';
  const value = typeof cookie.value === 'string' ? cookie.value : '';
  const rawDomain = String(cookie.domain ?? '').trim().toLowerCase();
  if (!name || !value || !isWereadCookieDomain(rawDomain)) return null;
  const host = rawDomain.replace(/^\.+/, '');
  if (!host || host.includes('..') || host.endsWith('.')) return null;
  const pathValue =
    typeof cookie.path === 'string' && cookie.path.startsWith('/')
      ? cookie.path
      : '/';
  const sameSite = electronSameSite(cookie.sameSite);
  const secure = cookie.secure !== false || sameSite === 'no_restriction';
  const record = {
    url: `${secure ? 'https' : 'http'}://${host}${pathValue}`,
    name,
    value,
    path: pathValue,
    secure,
    httpOnly: Boolean(cookie.httpOnly),
    sameSite,
  };
  // A leading dot marks a domain cookie; host-only cookies omit `domain` so
  // Electron keeps them host-only.
  if (rawDomain.startsWith('.')) record.domain = `.${host}`;
  const expires = Number(cookie.expires);
  if (Number.isFinite(expires) && expires > 0) record.expirationDate = expires;
  return record;
}

/** Normalize a Playwright cookie list, deduping by domain/name/path. */
export function normalizeWereadCookies(cookies) {
  if (!Array.isArray(cookies)) return [];
  const byKey = new Map();
  for (const cookie of cookies) {
    const record = toElectronCookie(cookie);
    if (!record) continue;
    const domain = record.domain ?? new URL(record.url).hostname;
    byKey.set(`${domain}\n${record.path}\n${record.name}`, record);
  }
  return [...byKey.values()];
}
