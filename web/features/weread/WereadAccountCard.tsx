"use client";

import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { BookOpen, LogOut, RefreshCw, ScanLine } from "lucide-react";

import {
  wereadLogout,
  wereadStatus,
  wereadSyncShelf,
  type WereadStatus,
} from "@/lib/weread-api";
import { WereadLoginDialog } from "./WereadLoginDialog";
import { WereadExtensionPanel } from "./WereadExtensionPanel";

/**
 * Connection card for the WeRead companion: shows account state and drives the
 * QR login flow. Credentials never leave the backend — this card only shows
 * status and the login/logout buttons.
 */
export function WereadAccountCard() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<WereadStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<"login" | "logout" | "sync" | null>(null);
  const [showLogin, setShowLogin] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setStatus(await wereadStatus());
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const state = status?.state ?? "unbound";
  const bound = state === "ok";

  const handleLogout = async () => {
    setBusy("logout");
    setError(null);
    try {
      await wereadLogout();
      await refresh();
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const handleSync = async () => {
    setBusy("sync");
    setError(null);
    try {
      await wereadSyncShelf();
      await refresh();
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-3">
        <div className="flex size-10 items-center justify-center rounded-lg bg-[var(--muted)] text-[var(--muted-foreground)]">
          <BookOpen size={18} />
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-semibold">
              {t("WeRead")}
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                bound
                  ? "bg-emerald-500/10 text-emerald-600"
                  : "bg-[var(--muted)] text-[var(--muted-foreground)]"
              }`}
            >
              {bound
                ? t("Connected")
                : state === "expired"
                  ? t("Session expired")
                  : t("Not connected")}
            </span>
          </div>
          <p className="mt-0.5 truncate text-[11px] text-[var(--muted-foreground)]">
            {bound && status?.account?.display_name
              ? status.account.display_name
              : t("Scan a QR code to read your bookshelf and highlighted passages.")}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {bound ? (
            <>
              <button
                type="button"
                onClick={handleSync}
                disabled={busy === "sync"}
                className="flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
              >
                <RefreshCw
                  size={12}
                  className={busy === "sync" ? "animate-spin" : ""}
                />
                {t("Sync shelf")}
              </button>
              <button
                type="button"
                onClick={handleLogout}
                disabled={busy === "logout"}
                className="flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
              >
                <LogOut size={12} />
                {t("Log out")}
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={() => setShowLogin(true)}
              className="flex items-center gap-1.5 rounded-lg bg-[var(--primary)] px-3 py-1.5 text-[11px] font-medium text-[var(--primary-foreground)]"
            >
              <ScanLine size={12} />
              {t("Connect")}
            </button>
          )}
        </div>
      </div>
      {error && (
        <p className="mt-3 text-[11px] text-red-600">{error}</p>
      )}
      {loading && (
        <p className="mt-3 text-[11px] text-[var(--muted-foreground)]">
          {t("Loading…")}
        </p>
      )}

      <WereadExtensionPanel
        extensionEnabled={Boolean(status?.capabilities?.extension)}
      />

      {showLogin && (
        <WereadLoginDialog
          onClose={() => setShowLogin(false)}
          onConfirmed={async () => {
            setShowLogin(false);
            await refresh();
          }}
        />
      )}
    </div>
  );
}
