// Pure helpers for the embedded WeRead reader panel. No Electron imports so
// the desktop test suite can cover layout, URL and proxy normalization with
// plain `node --test`.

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
