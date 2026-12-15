"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslation } from "react-i18next";
import { Loader2, MessageCircle, RefreshCw, Sparkles } from "lucide-react";

import { scopedUrl } from "@/lib/workspace-scope";
import { setPendingWereadTurn } from "@/lib/pending-prompt";
import { formatRelativeTime } from "@/lib/relative-time";
import {
  wereadListSelections,
  wereadShelf,
  type WereadBook,
  type WereadSelection,
} from "@/lib/weread-api";
import { wereadErrorText } from "./errors";

/**
 * The user's most recent highlighted passages, each with a one-click
 * "discuss this passage" action. The action hands the passage to a chat turn:
 * the quote rides as an attachment chip, its ``selection_id`` rides the turn's
 * config, and a starter question prefills the composer — the weread capability
 * then seeds exactly that passage (never chapter text).
 */
export function WereadRecentSelections() {
  const { t, i18n } = useTranslation();
  const router = useRouter();
  const [selections, setSelections] = useState<WereadSelection[]>([]);
  const [books, setBooks] = useState<WereadBook[]>([]);
  const [bookFilter, setBookFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [discussing, setDiscussing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (bookId = "") => {
    setLoading(true);
    setError(null);
    try {
      const page = await wereadListSelections({
        book_id: bookId || undefined,
        limit: 20,
      });
      setSelections(page.selections);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  // Shelf titles power the filter dropdown and the quote-chip label; fetched
  // once on mount (local store, cheap) and kept for the panel's lifetime.
  useEffect(() => {
    void wereadShelf({ limit: 50 })
      .then((page) => setBooks(page.books))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const titleByBookId = useMemo(() => {
    const map = new Map<string, string>();
    for (const book of books) map.set(book.book_id, book.title);
    return map;
  }, [books]);

  const handleFilterChange = (bookId: string) => {
    setBookFilter(bookId);
    void load(bookId);
  };

  const handleDiscuss = (sel: WereadSelection) => {
    setDiscussing(sel.selection_id);
    setPendingWereadTurn({
      selectionId: sel.selection_id,
      quote: sel.quote,
      bookTitle: titleByBookId.get(sel.book_id) || "",
      chapterTitle: sel.chapter_title || "",
    });
    router.push(scopedUrl("/chat"));
  };

  const locale = i18n.language || "en";

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <Sparkles
          size={14}
          className="text-[var(--muted-foreground)]"
        />
        <h3 className="text-[13px] font-semibold">{t("Recent selections")}</h3>
        <div className="ml-auto flex items-center gap-2">
          <select
            value={bookFilter}
            onChange={(event) => handleFilterChange(event.target.value)}
            className="h-8 rounded-lg border border-[var(--border)] bg-[var(--background)] px-2 text-[11px] text-[var(--muted-foreground)] outline-none focus:border-[var(--ring)]"
            aria-label={t("Filter by book")}
          >
            <option value="">{t("All books")}</option>
            {books.map((book) => (
              <option key={book.book_id} value={book.book_id}>
                {book.title}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => void load(bookFilter)}
            disabled={loading}
            className="flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
          >
            <RefreshCw size={12} className={loading ? "animate-spin" : ""} />
            {t("Refresh")}
          </button>
        </div>
      </div>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "Your recent highlighted passages. Click one to discuss it with DeepTutor.",
        )}
      </p>

      {error && (
        <p className="mt-3 text-[11px] text-red-600">
          {wereadErrorText(t, error)}
        </p>
      )}

      <div className="mt-3 space-y-2">
        {loading && selections.length === 0 ? (
          <div className="flex items-center gap-2 py-4 text-[11px] text-[var(--muted-foreground)]">
            <Loader2 size={14} className="animate-spin" />
            {t("Loading your highlighted passages…")}
          </div>
        ) : selections.length === 0 ? (
          <p className="py-4 text-center text-[11px] text-[var(--muted-foreground)]">
            {t(
              "No highlighted passages yet. Quote one from the shelf or from WeRead.",
            )}
          </p>
        ) : (
          selections.map((sel) => (
            <div
              key={sel.selection_id}
              className="rounded-lg border border-[var(--border)] p-2.5"
            >
              <p className="line-clamp-3 whitespace-pre-line text-[12.5px] leading-relaxed">
                {sel.quote}
              </p>
              <div className="mt-1.5 flex items-center gap-2 text-[10.5px] text-[var(--muted-foreground)]">
                <span className="truncate">
                  {titleByBookId.get(sel.book_id) || ""}
                  {sel.chapter_title ? ` · ${sel.chapter_title}` : ""}
                </span>
                <span className="shrink-0">
                  {formatRelativeTime(sel.created_at || 0, locale)}
                </span>
              </div>
              <div className="mt-2 flex items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={() => handleDiscuss(sel)}
                  disabled={discussing === sel.selection_id}
                  className="flex items-center gap-1.5 rounded-lg bg-[var(--primary)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                >
                  {discussing === sel.selection_id ? (
                    <Loader2 size={12} className="animate-spin" />
                  ) : (
                    <MessageCircle size={12} />
                  )}
                  {t("Discuss this passage")}
                </button>
              </div>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
