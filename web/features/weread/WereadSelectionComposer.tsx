"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { Check, Loader2, Quote, X } from "lucide-react";

import {
  parseWereadUrl,
  wereadBookToc,
  wereadCreateSelection,
  wereadShelf,
  type WereadBook,
  type WereadChapter,
} from "@/lib/weread-api";
import { wereadErrorText } from "./errors";

const MAX_QUOTE_CHARS = 2000;

/**
 * Paste a passage from WeRead and turn it into a quoted reference the chat can
 * discuss. The book/chapter are picked here (or parsed from a reader URL) —
 * the DOM selection is never read.
 */
export function WereadSelectionComposer() {
  const { t } = useTranslation();
  const [quote, setQuote] = useState("");
  const [note, setNote] = useState("");
  const [books, setBooks] = useState<WereadBook[]>([]);
  const [bookId, setBookId] = useState("");
  const [chapters, setChapters] = useState<WereadChapter[]>([]);
  const [chapterId, setChapterId] = useState("");
  const [loadingBooks, setLoadingBooks] = useState(true);
  const [loadingChapters, setLoadingChapters] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    void wereadShelf({ limit: 50 })
      .then((page) => setBooks(page.books))
      .catch((reason) =>
        setMessage({ tone: "err", text: (reason as Error).message }),
      )
      .finally(() => setLoadingBooks(false));
  }, []);

  useEffect(() => {
    if (!bookId) {
      setChapters([]);
      setChapterId("");
      return;
    }
    setLoadingChapters(true);
    void wereadBookToc(bookId)
      .then((data) => {
        setChapters(data.chapters);
        if (data.chapters.length === 1) setChapterId(data.chapters[0].chapter_id);
      })
      .catch((reason) =>
        setMessage({ tone: "err", text: (reason as Error).message }),
      )
      .finally(() => setLoadingChapters(false));
  }, [bookId]);

  const quoteCount = useMemo(() => quote.length, [quote]);

  const handleUrlPaste = useCallback(
    (raw: string) => {
      const bookIdFromUrl = parseWereadUrl(raw);
      if (bookIdFromUrl) {
        setBookId(bookIdFromUrl);
        return bookIdFromUrl;
      }
      return "";
    },
    [],
  );

  const handleQuoteChange = (value: string) => {
    // A pasted reader URL sets the book instead of being treated as a quote.
    const parsedBook = handleUrlPaste(value);
    if (parsedBook && value.trim().length < 60) {
      setQuote("");
      return;
    }
    if (value.length > MAX_QUOTE_CHARS) value = value.slice(0, MAX_QUOTE_CHARS);
    setQuote(value);
  };

  const submit = async () => {
    setMessage(null);
    const cleaned = quote.trim();
    if (!cleaned) {
      setMessage({ tone: "err", text: t("Paste a passage first.") });
      return;
    }
    if (!bookId) {
      setMessage({ tone: "err", text: t("Choose the book.") });
      return;
    }
    setSubmitting(true);
    try {
      const chapter = chapters.find((c) => c.chapter_id === chapterId);
      const result = await wereadCreateSelection({
        quote: cleaned,
        book_id: bookId,
        chapter_id: chapterId || undefined,
        chapter_title: chapter?.title || undefined,
        note: note.trim() || undefined,
        source: "clipboard",
        source_url: `https://weread.qq.com/web/reader/${bookId}`,
      });
      setMessage({
        tone: "ok",
        text: result.deduped
          ? t("This passage was already quoted.")
          : t("Passage quoted."),
      });
      setQuote("");
      setNote("");
    } catch (reason) {
      setMessage({ tone: "err", text: (reason as Error).message });
    } finally {
      setSubmitting(false);
    }
  };

  const selectedBook = books.find((b) => b.book_id === bookId);
  const selectedChapter = chapters.find((c) => c.chapter_id === chapterId);

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <Quote size={14} className="text-[var(--muted-foreground)]" />
        <h3 className="text-[13px] font-semibold">
          {t("Quote a passage")}
        </h3>
      </div>
      <p className="mt-1 text-[11px] text-[var(--muted-foreground)]">
        {t(
          "Paste text you selected in WeRead, or a reader link — the chapter is picked from the table of contents.",
        )}
      </p>

      <textarea
        value={quote}
        onChange={(event) => handleQuoteChange(event.target.value)}
        placeholder={t("Paste the highlighted passage here…")}
        rows={4}
        className="mt-3 w-full resize-none rounded-lg border border-[var(--border)] bg-[var(--background)] px-3 py-2.5 text-[12.5px] outline-none placeholder:text-[var(--muted-foreground)] focus:border-[var(--ring)]"
      />
      <div className="mt-1 flex items-center justify-between text-[10.5px] text-[var(--muted-foreground)]">
        <span>
          {quoteCount}/{MAX_QUOTE_CHARS}
        </span>
      </div>

      <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label className="block text-[11px] text-[var(--muted-foreground)]">
          {t("Book")}
          <select
            value={bookId}
            onChange={(event) => setBookId(event.target.value)}
            disabled={loadingBooks}
            className="mt-1 h-9 w-full rounded-lg border border-[var(--border)] bg-[var(--background)] px-2.5 text-[12px] outline-none focus:border-[var(--ring)] disabled:opacity-50"
          >
            <option value="">
              {loadingBooks ? t("Loading…") : t("Choose a book")}
            </option>
            {books.map((book) => (
              <option key={book.book_id} value={book.book_id}>
                {book.title}
              </option>
            ))}
          </select>
        </label>

        <label className="block text-[11px] text-[var(--muted-foreground)]">
          {t("Chapter")}
          <select
            value={chapterId}
            onChange={(event) => setChapterId(event.target.value)}
            disabled={!bookId || loadingChapters}
            className="mt-1 h-9 w-full rounded-lg border border-[var(--border)] bg-[var(--background)] px-2.5 text-[12px] outline-none focus:border-[var(--ring)] disabled:opacity-50"
          >
            <option value="">
              {loadingChapters ? t("Loading…") : t("Choose a chapter")}
            </option>
            {chapters.map((chapter) => (
              <option key={chapter.chapter_id} value={chapter.chapter_id}>
                {chapter.title || t("Untitled chapter")}
              </option>
            ))}
          </select>
        </label>
      </div>

      <input
        value={note}
        onChange={(event) => setNote(event.target.value)}
        placeholder={t("Optional note")}
        className="mt-3 h-9 w-full rounded-lg border border-[var(--border)] bg-[var(--background)] px-3 text-[12px] outline-none placeholder:text-[var(--muted-foreground)] focus:border-[var(--ring)]"
      />

      {message && (
        <p
          className={`mt-3 text-[11px] ${
            message.tone === "ok" ? "text-emerald-600" : "text-red-600"
          }`}
        >
          {message.tone === "err" ? wereadErrorText(t, message.text) : message.text}
        </p>
      )}

      <div className="mt-3 flex items-center justify-between gap-2">
        {(selectedBook || selectedChapter) && (
          <span className="inline-flex max-w-[60%] items-center gap-1.5 rounded-full bg-[var(--muted)] px-2.5 py-1 text-[10.5px] text-[var(--muted-foreground)]">
            {selectedBook?.title}
            {selectedChapter ? ` · ${selectedChapter.title}` : ""}
            <button
              type="button"
              onClick={() => {
                setBookId("");
                setChapterId("");
              }}
              aria-label={t("Remove quote reference")}
              className="text-[var(--muted-foreground)] hover:text-[var(--foreground)]"
            >
              <X size={10} />
            </button>
          </span>
        )}
        <button
          type="button"
          onClick={() => void submit()}
          disabled={submitting || !quote.trim() || !bookId}
          className="flex items-center gap-1.5 rounded-lg bg-[var(--primary)] px-3.5 py-2 text-[12px] font-medium text-[var(--primary-foreground)] disabled:opacity-50"
        >
          {submitting ? (
            <Loader2 size={13} className="animate-spin" />
          ) : (
            <Check size={13} />
          )}
          {t("Quote it")}
        </button>
      </div>
    </div>
  );
}
