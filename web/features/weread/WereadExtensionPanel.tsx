"use client";

import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Check, Copy, KeyRound, Puzzle, Trash2, X } from "lucide-react";

import {
  wereadCreateExtensionToken,
  wereadListExtensionDevices,
  wereadRevokeAllExtensionDevices,
  wereadRevokeExtensionDevice,
  wereadUpdateSettings,
  type WereadExtensionDevice,
} from "@/lib/weread-api";
import { copyText } from "@/lib/clipboard";
import { wereadErrorText } from "./errors";

interface Props {
  /** Mirrors status.capabilities.extension — the opt-in runtime gate. */
  extensionEnabled: boolean;
  /** Refresh the account status after the opt-in flag flips. */
  onEnabled?: () => void | Promise<void>;
}

/**
 * Chrome extension pairing panel (M5-1「发送到 DeepTutor」).
 *
 * Shows the opt-in state, issues a one-time pairing token (returned once, kept
 * in local component state only — the backend stores just its hash), and lists
 * paired devices so the user can revoke them. Device keys never appear here.
 */
export function WereadExtensionPanel({
  extensionEnabled,
  onEnabled,
}: Props) {
  const { t } = useTranslation();
  const [token, setToken] = useState<string | null>(null);
  const [expiresIn, setExpiresIn] = useState(0);
  const [copied, setCopied] = useState(false);
  const [devices, setDevices] = useState<WereadExtensionDevice[]>([]);
  const [busy, setBusy] = useState<
    "token" | "revoke" | "revokeAll" | "enable" | null
  >(null);
  const [error, setError] = useState<string | null>(null);

  const loadDevices = useCallback(async () => {
    try {
      setDevices((await wereadListExtensionDevices()).devices);
    } catch (reason) {
      setError((reason as Error).message);
    }
  }, []);

  useEffect(() => {
    if (extensionEnabled) void loadDevices();
  }, [extensionEnabled, loadDevices]);

  const handleEnable = async () => {
    setBusy("enable");
    setError(null);
    try {
      await wereadUpdateSettings({ extension_enabled: true });
      await onEnabled?.();
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const handleGenerate = async () => {
    setBusy("token");
    setError(null);
    try {
      const result = await wereadCreateExtensionToken();
      setToken(result.token);
      setExpiresIn(result.expires_in);
      setCopied(false);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const handleCopy = async () => {
    if (!token) return;
    try {
      await copyText(token);
      setCopied(true);
      setError(null);
      window.setTimeout(() => setCopied(false), 2000);
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : "";
      setError(
        /clipboard is not available/i.test(message)
          ? t("The clipboard is not available in this browser.")
          : t("Copy failed."),
      );
    }
  };

  const handleRevoke = async (deviceId: string) => {
    setBusy("revoke");
    setError(null);
    try {
      await wereadRevokeExtensionDevice(deviceId);
      await loadDevices();
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const handleRevokeAll = async () => {
    setBusy("revokeAll");
    setError(null);
    try {
      await wereadRevokeAllExtensionDevices();
      await loadDevices();
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (!extensionEnabled) {
    return (
      <div className="mt-4 rounded-lg border border-dashed border-[var(--border)] p-3">
        <div className="flex items-center gap-2 text-[12px] font-medium">
          <Puzzle size={14} className="text-[var(--muted-foreground)]" />
          {t("Chrome extension")}
        </div>
        <div className="mt-1 flex items-start justify-between gap-3">
          <p className="text-[11px] text-[var(--muted-foreground)]">
            {t("Chrome extension is disabled.")}
          </p>
          <button
            type="button"
            onClick={handleEnable}
            disabled={busy !== null}
            className="flex shrink-0 items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium hover:bg-[var(--muted)] disabled:opacity-50"
          >
            <Puzzle size={12} />
            {busy === "enable" ? t("Enabling…") : t("Enable extension")}
          </button>
        </div>
        {error && (
          <p className="mt-2 text-[11px] text-red-600">
            {wereadErrorText(t, error)}
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="mt-4 rounded-lg border border-[var(--border)] p-3">
      <div className="flex items-center gap-2 text-[12px] font-medium">
        <Puzzle size={14} className="text-[var(--muted-foreground)]" />
        {t("Chrome extension")}
      </div>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "Send a WeRead passage to the local DeepTutor from the Chrome extension.",
        )}
      </p>

      {token ? (
        <div className="mt-3">
          <p className="text-[11px] font-medium">{t("One-time token")}</p>
          <div className="mt-1 flex items-center gap-2">
            <input
              readOnly
              value={token}
              className="w-full rounded-lg border border-[var(--border)] bg-[var(--muted)] px-2.5 py-1.5 font-mono text-[11px]"
            />
            <button
              type="button"
              onClick={handleCopy}
              className="flex shrink-0 items-center gap-1 rounded-lg border border-[var(--border)] px-2 py-1.5 text-[11px] font-medium hover:bg-[var(--muted)]"
            >
              {copied ? <Check size={12} /> : <Copy size={12} />}
              {copied ? t("Token copied.") : t("Copy")}
            </button>
            <button
              type="button"
              onClick={() => {
                setToken(null);
                setExpiresIn(0);
              }}
              className="flex shrink-0 items-center rounded-lg border border-[var(--border)] px-2 py-1.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)]"
              aria-label={t("Discard")}
            >
              <X size={12} />
            </button>
          </div>
          <p className="mt-1 text-[10px] text-[var(--muted-foreground)]">
            {t("This token is single-use and expires in 10 minutes.")}
          </p>
        </div>
      ) : (
        <button
          type="button"
          onClick={handleGenerate}
          disabled={busy !== null}
          className="mt-3 flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium hover:bg-[var(--muted)] disabled:opacity-50"
        >
          <KeyRound size={12} />
          {busy === "token" ? t("Generating…") : t("Generate pairing token")}
        </button>
      )}

      <div className="mt-4 flex items-center justify-between">
        <span className="text-[11px] font-medium">{t("Paired devices")}</span>
        {devices.length > 0 && (
          <button
            type="button"
            onClick={handleRevokeAll}
            disabled={busy !== null}
            className="flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-red-600 hover:bg-[var(--muted)] disabled:opacity-50"
          >
            <Trash2 size={12} />
            {t("Revoke all")}
          </button>
        )}
      </div>

      {devices.length === 0 ? (
        <p className="mt-1.5 text-[11px] text-[var(--muted-foreground)]">
          {t("No paired devices yet.")}
        </p>
      ) : (
        <ul className="mt-1.5 space-y-1">
          {devices.map((device) => {
            const revoked = device.revoked_at > 0;
            return (
              <li
                key={device.device_id}
                className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-[11px]"
              >
                <div className="min-w-0">
                  <span className={revoked ? "line-through opacity-60" : ""}>
                    {device.device_name || "Chrome"}
                  </span>
                  <span className="ml-2 text-[10px] text-[var(--muted-foreground)]">
                    {new Date(device.created_at * 1000).toLocaleString()}
                  </span>
                  {revoked && (
                    <span className="ml-2 text-[10px] text-red-600">
                      {t("Revoked")}
                    </span>
                  )}
                </div>
                {!revoked && (
                  <button
                    type="button"
                    onClick={() => handleRevoke(device.device_id)}
                    disabled={busy !== null}
                    className="flex items-center gap-1 rounded-lg px-2 py-1 font-medium text-red-600 hover:bg-[var(--muted)] disabled:opacity-50"
                  >
                    <Trash2 size={11} />
                    {t("Revoke")}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {error && (
        <p className="mt-2 text-[11px] text-red-600">
          {wereadErrorText(t, error)}
        </p>
      )}
    </div>
  );
}
