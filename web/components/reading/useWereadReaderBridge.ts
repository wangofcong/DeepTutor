"use client";

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { TFunction } from "i18next";

import { elementBounds, getDesktopWeread } from "@/lib/desktop-weread";
import { parseWereadUrl } from "@/lib/weread-api";
import type { MaterialDetail } from "@/lib/reading-api";
import { READER_ASK_EVENT } from "./reading-actions-context";

/**
 * Drives the desktop shell's WeRead reader overlay from the reading pane.
 *
 * Only the Open DeepTutor desktop app installs `window.desktopWeread`; in a
 * browser `available` stays false and the pane offers a plain link instead.
 * The overlay is a native panel laid over the reader body — this hook keeps
 * its bounds in sync with the DOM region it covers, closes it when the open
 * material changes, and forwards passages quoted from the native toolbar into
 * the reader's ask flow.
 */
export interface UseWereadReaderBridgeOptions {
  material: MaterialDetail | null;
  readerBodyRef: RefObject<HTMLDivElement | null>;
  currentLocator: number;
  onError: (message: string) => void;
  t: TFunction;
}

export interface WereadReaderBridge {
  available: boolean;
  open: boolean;
  opening: boolean;
  openReader: () => Promise<void>;
  closeReader: () => void;
}

export function useWereadReaderBridge({
  material,
  readerBodyRef,
  currentLocator,
  onError,
  t,
}: UseWereadReaderBridgeOptions): WereadReaderBridge {
  const urlRef = useRef<string | null>(null);
  const [available, setAvailable] = useState(false);
  const [open, setOpen] = useState(false);
  const [opening, setOpening] = useState(false);

  useEffect(() => {
    const bridge = getDesktopWeread();
    if (!bridge) return;
    setAvailable(true);
    let active = true;
    bridge.onState((state) => {
      if (!active) return;
      if (!state?.open) {
        setOpen(false);
        setOpening(false);
      }
    });
    return () => {
      active = false;
      bridge.offState();
      bridge.offQuoted?.();
      void bridge.close().catch(() => {});
    };
  }, []);

  // A passage quoted from the native reader's toolbar lands in the reading
  // companion exactly like a selection made in the page.
  useEffect(() => {
    const bridge = getDesktopWeread();
    if (!bridge?.onQuoted) return;
    bridge.onQuoted((quoted) => {
      const quote = String(quoted?.quote ?? "").trim();
      if (!quote) return;
      window.dispatchEvent(
        new CustomEvent(READER_ASK_EVENT, {
          detail: {
            quote,
            locator: currentLocator,
            unit: material?.unit,
          },
        }),
      );
    });
    return () => bridge.offQuoted?.();
  }, [currentLocator, material?.unit]);

  const closeReader = useCallback(() => {
    setOpen(false);
    urlRef.current = null;
    const bridge = getDesktopWeread();
    if (bridge) void bridge.close().catch(() => {});
  }, []);

  useEffect(() => {
    if (!open) return;
    const bridge = getDesktopWeread();
    const element = readerBodyRef.current;
    if (!bridge || !element) return;
    const sync = () => {
      const bounds = elementBounds(element);
      if (bounds) bridge.setBounds(bounds);
    };
    let frame = 0;
    let settleFrame = 0;
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        sync();
        // Layout transitions (fullscreen learning, panel toggles, companion
        // resizing) can settle a frame later; re-measure after paint so the
        // native reader never covers the AI companion column.
        cancelAnimationFrame(settleFrame);
        settleFrame = requestAnimationFrame(sync);
      });
    };
    sync();
    const observer =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(schedule);
    observer?.observe(element);
    const desk = element.closest<HTMLElement>("[data-reading-workspace]");
    const mutations =
      typeof MutationObserver === "undefined" || !desk
        ? null
        : new MutationObserver(schedule);
    if (mutations && desk) {
      mutations.observe(desk, {
        attributes: true,
        attributeFilter: ["data-learning", "class", "style"],
        subtree: true,
      });
    }
    window.addEventListener("resize", schedule);
    window.addEventListener("dt:reading-layout", schedule);
    return () => {
      cancelAnimationFrame(frame);
      cancelAnimationFrame(settleFrame);
      observer?.disconnect();
      mutations?.disconnect();
      window.removeEventListener("resize", schedule);
      window.removeEventListener("dt:reading-layout", schedule);
    };
  }, [open, readerBodyRef]);

  useEffect(() => {
    if (!open) return;
    if (
      material?.source_kind === "weread" &&
      material.source_url &&
      material.source_url === urlRef.current
    ) {
      return;
    }
    closeReader();
  }, [closeReader, open, material]);

  const openReader = useCallback(async () => {
    if (opening || !material?.source_url) return;
    const bridge = getDesktopWeread();
    if (!bridge) return;
    const bounds = elementBounds(readerBodyRef.current);
    if (!bounds) {
      onError(t("Could not open the embedded WeRead reader."));
      return;
    }
    setOpening(true);
    try {
      const result = await bridge.open({
        url: material.source_url,
        bookId: parseWereadUrl(material.source_url) ?? undefined,
        bounds,
      });
      if (!result?.ok) {
        onError(
          result?.error === "desktop_bridge_disabled"
            ? t("The desktop WeRead reader is disabled. Enable it in WeRead settings.")
            : t("Could not open the embedded WeRead reader."),
        );
        setOpen(false);
        urlRef.current = null;
        return;
      }
      urlRef.current = material.source_url;
      const desk = readerBodyRef.current?.closest<HTMLElement>("[data-reading-workspace]");
      bridge.setFullscreen?.(desk?.getAttribute("data-learning") === "true");
      setOpen(true);
    } catch {
      onError(t("Could not open the embedded WeRead reader."));
    } finally {
      setOpening(false);
    }
  }, [material, onError, readerBodyRef, t, opening]);

  return { available, open, opening, openReader, closeReader };
}
