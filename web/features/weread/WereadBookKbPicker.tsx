"use client";

import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { BookOpen, Check, Loader2 } from "lucide-react";

import { wereadListBookKbs, type WereadBookKb } from "@/lib/weread-api";
import { wereadErrorText } from "./errors";

/**
 * WeRead per-book KB picker.
 *
 * Lists every book that has a ``weread_book`` KB (books without one do not
 * appear), grouped into "this book" vs "other books" when a ``currentBookId``
 * is given. Toggling selects the KB's registered name — the same ref the
 * composer's knowledge selector stores.
 */
const STATUS_DOT: Record<string, string> = {
  ready: "bg-emerald-500",
  building: "bg-amber-500",
  stale: "bg-red-500",
  error: "bg-red-500",
  disabled: "bg-[var(--muted-foreground)]",
  absent: "bg-[var(--muted-foreground)]",
};

const STATUS_LABEL: Record<string, string> = {
  ready: "Ready",
  building: "Building…",
  stale: "Needs rebuild",
  error: "Error",
  disabled: "Disabled",
  absent: "Not created",
};

function KbRow({
  kb,
  active,
  onToggle,
}: {
  kb: WereadBookKb;
  active: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  const title = kb.title || (kb.kb_name ? kb.kb_name.replace(/^《|》$/g, "") : "") || kb.kb_id || "";
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onToggle}
      className={`flex w-full items-center gap-2.5 px-3 py-2 text-left transition-colors active:bg-[var(--muted)]/70 ${
        active ? "bg-[var(--primary)]/[0.06]" : "hover:bg-[var(--muted)]/45"
      }`}
    >
      <BookOpen
        size={15}
        strokeWidth={1.7}
        className={`shrink-0 ${active ? "text-[var(--primary)]" : "text-[var(--muted-foreground)]"}`}
      />
      <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-[var(--foreground)]">
        {title}
      </span>
      <span
        title={t(STATUS_LABEL[kb.status] ?? kb.status)}
        className={`size-1.5 shrink-0 rounded-full ${STATUS_DOT[kb.status] ?? STATUS_DOT.absent}`}
        aria-hidden="true"
      />
      {active && (
        <Check size={14} strokeWidth={2} className="shrink-0 text-[var(--primary)]" />
      )}
    </button>
  );
}

export function WereadBookKbPicker({
  currentBookId,
  selected,
  onToggle,
}: {
  /** Web book id of the book being read, to split "this book" / "other books". */
  currentBookId?: string;
  selected: string[];
  onToggle: (kbRef: string) => void;
}) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<WereadBookKb[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    void wereadListBookKbs()
      .then((page) => {
        if (alive) setRows(page.book_kbs);
      })
      .catch((reason) => {
        if (alive) setError((reason as Error).message);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const { thisBook, otherBooks } = useMemo(() => {
    const thisBook: WereadBookKb[] = [];
    const otherBooks: WereadBookKb[] = [];
    for (const row of rows) {
      if (currentBookId && row.web_book_id === currentBookId) thisBook.push(row);
      else otherBooks.push(row);
    }
    return { thisBook, otherBooks };
  }, [rows, currentBookId]);

  if (loading) {
    return (
      <div className="flex items-center gap-2 px-3 py-4 text-[11px] text-[var(--muted-foreground)]">
        <Loader2 size={13} className="animate-spin" />
        {t("Loading book knowledge bases…")}
      </div>
    );
  }

  if (error) {
    return (
      <p className="px-3 py-3 text-[11px] text-red-600">
        {wereadErrorText(t, error)}
      </p>
    );
  }

  if (rows.length === 0) {
    return (
      <p className="px-3 py-4 text-center text-[11px] text-[var(--muted-foreground)]">
        {t("No book knowledge bases yet. Quote passages from a book to build one.")}
      </p>
    );
  }

  const renderGroup = (group: WereadBookKb[], label: string) => {
    if (group.length === 0) return null;
    return (
      <>
        <p className="px-3 pb-1 pt-2 text-[10px] font-semibold uppercase tracking-wide text-[var(--muted-foreground)]">
          {label}
        </p>
        {group.map((row) => {
          const ref = row.book_kb_id ?? row.kb_id ?? "";
          const active = selected.includes(ref);
          return (
            <KbRow
              key={ref}
              kb={row}
              active={active}
              onToggle={() => onToggle(ref)}
            />
          );
        })}
      </>
    );
  };

  return (
    <div className="py-1">
      {currentBookId && renderGroup(thisBook, t("WeRead · This book"))}
      {renderGroup(otherBooks, currentBookId ? t("WeRead · Other books") : t("WeRead · Books"))}
    </div>
  );
}
