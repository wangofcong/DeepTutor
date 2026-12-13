"use client";

import { useTranslation } from "react-i18next";

import { WereadAccountCard } from "@/features/weread/WereadAccountCard";
import { WereadShelfPanel } from "@/features/weread/WereadShelfPanel";
import { WereadRecentSelections } from "@/features/weread/WereadRecentSelections";
import { WereadSelectionComposer } from "@/features/weread/WereadSelectionComposer";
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
        <WereadShelfPanel />
        <WereadRecentSelections />
        <WereadSelectionComposer />
      </div>
    </div>
  );
}
