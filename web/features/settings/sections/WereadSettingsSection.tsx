"use client";

import { useCallback, useState } from "react";
import { useTranslation } from "react-i18next";
import { Database } from "lucide-react";

import { WereadAccountCard } from "@/features/weread/WereadAccountCard";
import { WereadDesktopReaderCard } from "@/features/weread/WereadDesktopReaderCard";
import { WereadNetworkCard } from "@/features/weread/WereadNetworkCard";
import { WereadShelfPanel } from "@/features/weread/WereadShelfPanel";
import { WereadRecentSelections } from "@/features/weread/WereadRecentSelections";
import { WereadSelectionComposer } from "@/features/weread/WereadSelectionComposer";
import { WereadBookKbPicker } from "@/features/weread/WereadBookKbPicker";
import { SettingsPageHeader } from "@/components/settings/shared";

/**
 * WeRead companion settings page: connect the account, browse the synced
 * shelf, and quote selected passages into the chat.
 *
 * Everything reads the local store through the backend router — no cookies,
 * no chapter text, no ``POST /web/book/read``.
 */
export default function WereadSettingsPage() {
  const { t } = useTranslation();
  const [kbPicked, setKbPicked] = useState<string[]>([]);
  const toggleKb = useCallback((ref: string) => {
    setKbPicked((rows) =>
      rows.includes(ref) ? rows.filter((row) => row !== ref) : [...rows, ref],
    );
  }, []);
  return (
    <div>
      <SettingsPageHeader
        title={t("WeRead")}
        description={t(
          "Connect your WeChat Reading account to quote your highlights and discuss them with DeepTutor.",
        )}
      />
      <div className="mt-5 space-y-5">
        <WereadAccountCard />
        <WereadDesktopReaderCard />
        <WereadNetworkCard />
        <WereadShelfPanel />
        <WereadRecentSelections />
        <WereadSelectionComposer />
        <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
          <div className="flex items-center gap-2">
            <Database size={15} className="text-[var(--muted-foreground)]" />
            <p className="text-[12.5px] font-semibold">
              {t("WeRead book knowledge bases")}
            </p>
          </div>
          <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
            {t(
              "A per-book knowledge base indexes only your own highlights, thoughts, discussions and notes.",
            )}
          </p>
          <div className="mt-2 border-t border-[var(--border)]">
            <WereadBookKbPicker selected={kbPicked} onToggle={toggleKb} />
          </div>
        </div>
      </div>
    </div>
  );
}
