"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { ExternalLink, Loader2, X } from "lucide-react";

import {
  wereadPollLogin,
  wereadStartLogin,
  type WereadLoginPoll,
} from "@/lib/weread-api";
import { wereadErrorText } from "./errors";

type PollState = "starting" | "waiting" | "confirmed" | "expired" | "error";

const POLL_INTERVAL_MS = 2000;

/**
 * Browser-assisted QR login dialog. Shows the QR data-URL and polls the
 * backend until the user scans it with WeChat. Cookies and profile never
 * appear here — the backend holds them.
 *
 * Rendered conditionally by the parent, so the component mounts fresh for
 * every login attempt and starts the flow in a mount effect.
 */
export function WereadLoginDialog({
  onClose,
  onConfirmed,
}: {
  onClose: () => void;
  onConfirmed: () => void;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<PollState>("starting");
  const [qr, setQr] = useState<string | null>(null);
  const [loginUrl, setLoginUrl] = useState("");
  const [detail, setDetail] = useState("");
  const [challengeId, setChallengeId] = useState("");
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const onConfirmedRef = useRef(onConfirmed);
  useEffect(() => {
    onConfirmedRef.current = onConfirmed;
  }, [onConfirmed]);

  // Start the login once, on mount.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const started = await wereadStartLogin();
        if (cancelled) return;
        if (started.status === "confirmed") {
          // The persistent login profile was already signed in.
          setState("confirmed");
          void onConfirmedRef.current();
          return;
        }
        setQr(started.qr ?? null);
        setLoginUrl(started.login_url);
        setChallengeId(started.challenge_id);
        setState("waiting");
      } catch (reason) {
        if (cancelled) return;
        setDetail((reason as Error).message);
        setState("error");
      }
    })();
    return () => {
      cancelled = true;
      if (timer.current) clearInterval(timer.current);
    };
  }, []);

  // Poll the login status while waiting for the scan.
  useEffect(() => {
    if (state !== "waiting" || !challengeId) return;
    if (timer.current) clearInterval(timer.current);
    timer.current = setInterval(async () => {
      try {
        const poll: WereadLoginPoll = await wereadPollLogin(challengeId);
        if (poll.status === "confirmed") {
          if (timer.current) clearInterval(timer.current);
          setState("confirmed");
          onConfirmed();
          return;
        }
        if (poll.status === "expired" || poll.status === "error") {
          if (timer.current) clearInterval(timer.current);
          setState(poll.status);
          setDetail(poll.detail ?? "");
        }
      } catch (reason) {
        if (timer.current) clearInterval(timer.current);
        setDetail((reason as Error).message);
        setState("error");
      }
    }, POLL_INTERVAL_MS);
    return () => {
      if (timer.current) clearInterval(timer.current);
    };
  }, [state, challengeId, onConfirmed]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  return (
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-[var(--overlay)] p-4"
      role="dialog"
      aria-modal="true"
      aria-label={t("Sign in to WeRead")}
    >
      <div className="w-full max-w-sm rounded-xl border border-[var(--border)] bg-[var(--card)] p-5 shadow-lg dark:bg-[var(--popover)]">
        <div className="flex items-start justify-between">
          <h2 className="font-serif text-[16px] font-semibold">
            {t("Sign in to WeRead")}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label={t("Close")}
            className="flex size-7 items-center justify-center rounded-lg text-[var(--muted-foreground)] hover:bg-[var(--muted)]"
          >
            <X size={14} />
          </button>
        </div>
        <p className="mt-1.5 text-[11px] text-[var(--muted-foreground)]">
          {t(
            "Scan the QR code with WeChat to sign in. Your browser session stays on this device.",
          )}
        </p>

        <div className="mt-4 flex items-center justify-center">
          {state === "starting" || (!qr && state !== "error") ? (
            <div className="flex size-48 items-center justify-center rounded-xl border border-dashed border-[var(--border)]">
              <Loader2 size={20} className="animate-spin text-[var(--muted-foreground)]" />
            </div>
          ) : state === "error" ? (
            <div className="flex size-48 flex-col items-center justify-center rounded-xl border border-dashed border-[var(--border)] text-center">
              <p className="px-4 text-[11px] text-red-600">
                {detail
                  ? wereadErrorText(t, detail)
                  : t("Failed to start login.")}
              </p>
            </div>
          ) : qr ? (
            <div className="size-48 overflow-hidden rounded-xl border border-[var(--border)]">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={qr} alt={t("WeRead login QR code")} className="size-full object-contain" />
            </div>
          ) : null}
        </div>

        <div className="mt-4 flex flex-col items-center gap-2 text-[11px] text-[var(--muted-foreground)]">
          {state === "waiting" && qr && (
            <p className="animate-pulse">{t("Waiting for the scan…")}</p>
          )}
          {state === "confirmed" && (
            <p className="text-emerald-600">{t("Signed in.")}</p>
          )}
          {state === "expired" && <p>{t("The QR code expired. Try again.")}</p>}
          {loginUrl && (
            <a
              href={loginUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 font-medium text-[var(--primary)] hover:underline"
            >
              {t("Open the login page")}
              <ExternalLink size={10} />
            </a>
          )}
        </div>
      </div>
    </div>
  );
}
