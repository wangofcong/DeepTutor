"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslation } from "react-i18next";
import { BookOpen, ChevronDown, RefreshCw, Search, Loader2 } from "lucide-react";

import Tooltip from "@/shared/ui/Tooltip";
import { READING_MATERIALS } from "@/lib/learning-routes";
import {
  wereadOpenBook,
  wereadShelf,
  wereadSyncShelf,
  type WereadBook,
} from "@/lib/weread-api";
import { WereadBookKbPanel } from "./WereadBookKbPanel";
import { wereadErrorText } from "./errors";

/**
 * The user's WeRead bookshelf. Open a book by creating/activating its
 * selection-only reading material and jumping into the reading library.
 */
export function WereadShelfPanel() {
  const { t } = useTranslation();
  const router = useRouter();
  const [books, setBooks] = useState<WereadBook[]>([]);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [opening, setOpening] = useState<string | null>(null);
  const [expandedKb, setExpandedKb] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (search = "") => {
    setLoading(true);
    setError(null);
    try {
      const page = await wereadShelf({ query: search, limit: 50 });
      setBooks(page.books);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSync = async () => {
    setSyncing(true);
    setError(null);
    try {
      await wereadSyncShelf();
      await load(query);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setSyncing(false);
    }
  };

  const handleOpen = async (book: WereadBook) => {
    setOpening(book.book_id);
    setError(null);
    try {
      const result = await wereadOpenBook(book.book_id);
      const materialId = result.material;
      // Jump into the reading library, selecting the material by id.
      router.push(`${READING_MATERIALS}?material=${encodeURIComponent(materialId)}`);
    } catch (reason) {
      setError((reason as Error).message);
      setOpening(null);
    }
  };

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <div className="relative flex-1">
          <Search
            size={13}
            className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-[var(--muted-foreground)]"
          />
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") void load(query);
            }}
            placeholder={t("Search your bookshelf")}
            className="h-9 w-full rounded-lg border border-[var(--border)] bg-[var(--background)] pl-9 pr-3 text-[12.5px] outline-none placeholder:text-[var(--muted-foreground)] focus:border-[var(--ring)]"
          />
        </div>
        <button
          type="button"
          onClick={handleSync}
          disabled={syncing}
          className="flex h-9 items-center gap-1.5 rounded-lg border border-[var(--border)] px-3 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
        >
          <RefreshCw size={12} className={syncing ? "animate-spin" : ""} />
          {t("Sync")}
        </button>
      </div>

      {error && (
        <p className="mt-3 text-[11px] text-red-600">
          {wereadErrorText(t, error)}
        </p>
      )}

      <div className="mt-3 space-y-2">
        {loading ? (
          <div className="flex items-center gap-2 py-4 text-[11px] text-[var(--muted-foreground)]">
            <Loader2 size={14} className="animate-spin" />
            {t("Loading your bookshelf…")}
          </div>
        ) : books.length === 0 ? (
          <p className="py-4 text-center text-[11px] text-[var(--muted-foreground)]">
            {query
              ? t("No books match your search.")
              : t("Your bookshelf is empty. Sync it from WeRead.")}
          </p>
        ) : (
          books.map((book) => (
            <div
              key={book.book_id}
              className="rounded-lg border border-[var(--border)] p-2.5"
            >
              <div className="flex items-center gap-3">
              {book.cover_url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img
                  src={book.cover_url}
                  alt={book.title}
                  className="size-12 shrink-0 rounded object-cover"
                />
              ) : (
                <div className="flex size-12 shrink-0 items-center justify-center rounded bg-[var(--muted)] text-[var(--muted-foreground)]">
                  <BookOpen size={18} />
                </div>
              )}
              <div className="min-w-0 flex-1">
                <p className="truncate text-[12.5px] font-semibold">{book.title}</p>
                <p className="truncate text-[11px] text-[var(--muted-foreground)]">
                  {book.author}
                </p>
              </div>
              <button
                type="button"
                onClick={() => void handleOpen(book)}
                disabled={opening === book.book_id}
                className="shrink-0 rounded-lg bg-[var(--primary)] px-3 py-1.5 text-[11px] font-medium text-[var(--primary-foreground)] disabled:opacity-50"
              >
                {opening === book.book_id ? t("Opening…") : t("Open")}
              </button>
              <Tooltip label={t("Per-book knowledge base")} side="bottom">
                <button
                  type="button"
                  onClick={() =>
                    setExpandedKb((id) => (id === book.book_id ? null : book.book_id))
                  }
                  aria-expanded={expandedKb === book.book_id}
                  aria-label={t("Per-book knowledge base")}
                  className={`shrink-0 rounded-lg border px-2 py-1.5 text-[11px] font-medium disabled:opacity-50 ${
                    expandedKb === book.book_id
                      ? "border-[var(--primary)] text-[var(--primary)]"
                      : "border-[var(--border)] text-[var(--muted-foreground)] hover:bg-[var(--muted)]"
                  }`}
                >
                  <ChevronDown
                    size={12}
                    className={`transition-transform ${expandedKb === book.book_id ? "rotate-180" : ""}`}
                  />
                </button>
              </Tooltip>
              </div>
              {expandedKb === book.book_id && (
                <div className="px-1 pb-1 pt-2">
                  <WereadBookKbPanel bookId={book.book_id} bookTitle={book.title} />
                </div>
              )}
            </div>
          ))
        )}
      </div>
    </div>
  );
}
