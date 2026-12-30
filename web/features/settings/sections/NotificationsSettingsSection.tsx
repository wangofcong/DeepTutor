"use client";

import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  SettingRow,
  SettingSection,
  SettingsPageHeader,
} from "@/components/settings/shared";
import { Toggle } from "@/components/settings/Toggle";
import {
  isPushSubscribed,
  pushSupportReason,
  subscribeToPush,
  unsubscribeFromPush,
  type PushSupportReason,
} from "@/lib/push";

const SUPPORT_HINTS: Record<PushSupportReason | "backend" | "sw", string> = {
  insecure: "Push notifications need HTTPS (or localhost).",
  unsupported:
    "This browser cannot receive push notifications. iOS Safari requires the app to be added to the home screen first.",
  denied:
    "Notification permission was denied. Re-enable it in the browser's site settings first.",
  backend: "The notification service could not be reached. Is the backend running?",
  sw: "Could not enable push notifications in this browser.",
};

export default function NotificationsSettingsSection() {
  const { t } = useTranslation();
  const [subscribed, setSubscribed] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [hint, setHint] = useState<string>("");

  useEffect(() => {
    let cancelled = false;
    void isPushSubscribed().then((value) => {
      if (!cancelled) setSubscribed(value);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleToggle = useCallback(
    async (next: boolean) => {
      setBusy(true);
      setHint("");
      try {
        if (next) {
          const result = await subscribeToPush();
          if (result.ok) {
            setSubscribed(true);
          } else {
            setSubscribed(false);
            setHint(t(SUPPORT_HINTS[result.reason]));
          }
        } else {
          await unsubscribeFromPush();
          setSubscribed(false);
        }
      } finally {
        setBusy(false);
      }
    },
    [t],
  );

  const unsupported = typeof window === "undefined" ? null : pushSupportReason();

  return (
    <div>
      <SettingsPageHeader
        title={t("Notifications")}
        description={t("Know when a long turn finishes, even with DeepTutor in the background")}
      />
      <SettingSection title={t("Turn completion")}>
        <SettingRow
          title={t("Push notifications")}
          description={t(
            "Receive a system notification when a turn completes while no DeepTutor tab is in the foreground. iOS Safari requires the app to be added to the home screen first.",
          )}
          control={
            <Toggle
              checked={subscribed === true}
              onChange={(next) => void handleToggle(next)}
              disabled={busy || subscribed === null}
            />
          }
        />
        <SettingRow
          title={t("In-page signal")}
          description={t(
            "When a turn finishes in a backgrounded tab, the tab title flashes with a ✅/⚠️ marker. No setup needed.",
          )}
          control={
            <span className="text-[12px] text-[var(--muted-foreground)]">{t("Always on")}</span>
          }
        />
        {unsupported ? (
          <p className="pb-3 text-[13px] text-[var(--muted-foreground)]">
            {t(SUPPORT_HINTS[unsupported])}
          </p>
        ) : null}
        {hint ? (
          <p className="pb-3 text-[13px] text-[var(--muted-foreground)]">{hint}</p>
        ) : null}
      </SettingSection>
    </div>
  );
}
