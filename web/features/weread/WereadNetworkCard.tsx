"use client";

import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Globe } from "lucide-react";

import {
  wereadGetSettings,
  wereadUpdateSettings,
} from "@/lib/weread-api";
import { inputClass } from "@/components/settings/shared";
import { wereadErrorText } from "./errors";

/**
 * Outbound proxy used by the backend's QR login browser.
 *
 * The browser runs on the backend host, not in this tab, so a proxy configured
 * in the desktop browser does not apply. Chromium on Linux also ignores the
 * usual ``HTTPS_PROXY`` variables unless Playwright receives them explicitly;
 * this setting is the no-restart way to point login at a local Clash/V2Ray.
 */
export function WereadNetworkCard() {
  const { t } = useTranslation();
  const [proxy, setProxy] = useState("");
  const [saved, setSaved] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ok, setOk] = useState(false);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const settings = await wereadGetSettings();
        if (cancelled) return;
        setProxy(settings.browser_proxy ?? "");
        setSaved(settings.browser_proxy ?? "");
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

  const dirty = proxy.trim() !== saved;
  const handleSave = async () => {
    setSaving(true);
    setError(null);
    setOk(false);
    try {
      const settings = await wereadUpdateSettings({ browser_proxy: proxy.trim() });
      const next = settings.browser_proxy ?? "";
      setProxy(next);
      setSaved(next);
      setOk(true);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <Globe size={15} className="text-[var(--muted-foreground)]" />
        <p className="text-[12.5px] font-semibold">
          {t("Login browser proxy")}
        </p>
      </div>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "If the backend cannot reach weread.qq.com directly, set the HTTP proxy used by the QR login browser. Leave blank to use HTTPS_PROXY / HTTP_PROXY from the backend environment.",
        )}
      </p>
      {loading ? (
        <p className="mt-2 text-[11px] text-[var(--muted-foreground)]">
          {t("Loading…")}
        </p>
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <input
            className={`${inputClass} w-[320px] max-w-full`}
            placeholder={t("e.g. http://127.0.0.1:7897")}
            value={proxy}
            disabled={saving}
            onChange={(event) => {
              setProxy(event.target.value);
              setOk(false);
            }}
            aria-label={t("Login browser proxy")}
          />
          <button
            type="button"
            onClick={() => void handleSave()}
            disabled={saving || !dirty}
            className="rounded-lg bg-[var(--primary)] px-3 py-2 text-[11px] font-medium text-[var(--primary-foreground)] disabled:opacity-50"
          >
            {saving ? t("Saving…") : t("Save proxy")}
          </button>
          {ok && (
            <span className="text-[11px] text-emerald-600">
              {t("Saved. The next login will use it.")}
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
