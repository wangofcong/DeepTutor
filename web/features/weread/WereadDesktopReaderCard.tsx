"use client";

import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { MonitorSmartphone } from "lucide-react";

import {
  wereadGetSettings,
  wereadUpdateSettings,
} from "@/lib/weread-api";
import { getDesktopWeread } from "@/lib/desktop-weread";
import { wereadErrorText } from "./errors";

/**
 * Toggle for the desktop app's embedded WeRead browser panel. The setting is
 * stored on the backend (`desktop_bridge_enabled`) and read by the desktop
 * shell when opening the panel; the web UI only edits the switch.
 */
export function WereadDesktopReaderCard() {
  const { t } = useTranslation();
  const [enabled, setEnabled] = useState(true);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isDesktop, setIsDesktop] = useState(false);

  useEffect(() => {
    setIsDesktop(Boolean(getDesktopWeread()));
    let cancelled = false;
    void (async () => {
      try {
        const settings = await wereadGetSettings();
        if (!cancelled) setEnabled(settings.desktop_bridge_enabled !== false);
      } catch (reason) {
        if (!cancelled) setError((reason as Error).message);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const toggle = async () => {
    setSaving(true);
    setError(null);
    try {
      const settings = await wereadUpdateSettings({
        desktop_bridge_enabled: !enabled,
      });
      setEnabled(settings.desktop_bridge_enabled !== false);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <MonitorSmartphone size={15} className="text-[var(--muted-foreground)]" />
        <p className="text-[12.5px] font-semibold">
          {t("Desktop WeRead reader")}
        </p>
      </div>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "Read WeRead inside the desktop app and quote selected passages without switching windows.",
        )}
      </p>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "Uses a built-in browser limited to weread.qq.com; sign in to WeRead there separately.",
        )}
      </p>
      {loading ? (
        <p className="mt-2 text-[11px] text-[var(--muted-foreground)]">
          {t("Loading…")}
        </p>
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void toggle()}
            disabled={saving}
            className="rounded-lg border border-[var(--border)] px-3 py-2 text-[11px] font-medium hover:bg-[var(--muted)] disabled:opacity-50"
          >
            {saving
              ? t("Saving…")
              : enabled
                ? t("Disable desktop reader")
                : t("Enable desktop reader")}
          </button>
          <span className="text-[11px] text-[var(--muted-foreground)]">
            {enabled ? t("Reader enabled") : t("Reader disabled")}
          </span>
          {!isDesktop && (
            <span className="text-[11px] text-[var(--muted-foreground)]">
              {t("Only applies to the Open DeepTutor desktop app.")}
            </span>
          )}
        </div>
      )}
      {error && (
        <p className="mt-2 text-[11px] text-red-600">
          {wereadErrorText(t, error)}
        </p>
      )}
    </div>
  );
}
