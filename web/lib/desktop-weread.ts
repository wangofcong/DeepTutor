/**
 * Narrow bridge to the desktop shell's embedded WeRead reader panel.
 *
 * Only the Open DeepTutor desktop app installs `window.desktopWeread` (via
 * `apps/desktop/src/content-preload.cjs`). In a regular browser this module
 * reports `null` and callers fall back to opening weread.qq.com in a new tab.
 */

export interface DesktopWereadBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface DesktopWereadState {
  open: boolean;
  embedded?: boolean;
  url?: string;
  bookId?: string | null;
  bookTitle?: string;
  chapterTitle?: string;
  fullscreen?: boolean;
}

export interface DesktopWereadCommand {
  type: "toggle-fullscreen";
}

export interface DesktopWereadQuoted {
  selectionId?: string;
  quote: string;
  bookId?: string;
  chapterTitle?: string;
}

export interface DesktopWereadOpenResult {
  ok: boolean;
  error?: string;
}

export interface DesktopWereadBridge {
  available: true;
  open(options: {
    url?: string;
    bookId?: string;
    bounds?: DesktopWereadBounds;
  }): Promise<DesktopWereadOpenResult>;
  setBounds(bounds: DesktopWereadBounds): void;
  close(): Promise<{ ok: boolean }>;
  status(): Promise<DesktopWereadState>;
  setFullscreen?(active: boolean): Promise<{ ok: boolean }>;
  onState(callback: (state: DesktopWereadState) => void): void;
  offState(): void;
  onCommand?(callback: (command: DesktopWereadCommand) => void): void;
  offCommand?(): void;
  onQuoted?(callback: (selection: DesktopWereadQuoted) => void): void;
  offQuoted?(): void;
}

declare global {
  interface Window {
    desktopWeread?: DesktopWereadBridge;
  }
}

/** The embedded reader bridge, or null in a browser / unsupported shell. */
export function getDesktopWeread(): DesktopWereadBridge | null {
  if (typeof window === "undefined") return null;
  const bridge = window.desktopWeread;
  return bridge && bridge.available === true ? bridge : null;
}

/** Measure an element's viewport rectangle for native overlay bounds. */
export function elementBounds(element: HTMLElement | null): DesktopWereadBounds | null {
  if (!element) return null;
  const rect = element.getBoundingClientRect();
  if (![rect.left, rect.top, rect.width, rect.height].every(Number.isFinite)) {
    return null;
  }
  if (rect.width <= 0 || rect.height <= 0) return null;
  return { x: rect.left, y: rect.top, width: rect.width, height: rect.height };
}
