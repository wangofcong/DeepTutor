"use client";

import { BookOpen } from "lucide-react";
import { useTranslation } from "react-i18next";

/**
 * Provenance badge for a WeRead selection-only material: a small pill naming
 * where the material came from, shown beside the title in the library so the
 * reader knows this is a quote collection, not an uploaded file.
 */
export function WereadBookBadge({ className = "" }: { className?: string }) {
  const { t } = useTranslation();
  return (
    <span
      className={`inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-px text-[10px] font-medium text-[var(--muted-foreground)] ring-1 ring-inset ring-[var(--border)] ${className}`}
    >
      <BookOpen size={10} aria-hidden="true" />
      {t("WeRead")}
    </span>
  );
}
