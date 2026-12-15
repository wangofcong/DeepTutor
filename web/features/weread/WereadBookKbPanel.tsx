"use client";

import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  BookOpen,
  Database,
  Loader2,
  Plus,
  RefreshCw,
  RotateCw,
  Trash2,
} from "lucide-react";

import {
  wereadBookKb,
  wereadCreateBookKb,
  wereadDeleteBookKb,
  wereadDeleteDiscussion,
  wereadListDiscussions,
  wereadRebuildBookKb,
  wereadSyncBookKb,
  wereadUpdateBookKbSettings,
  type WereadBookKb,
  type WereadDiscussion,
} from "@/lib/weread-api";
import { wereadErrorText } from "./errors";

/**
 * Per-book ``weread_book`` KB management panel.
 *
 * Shows the KB status, the source distribution (highlights / thoughts /
 * discussions / notes / documents), the auto-index-discussions toggle, and the
 * create / sync / rebuild / delete actions. Deleting only removes the local
 * index and ``data/knowledge_bases/<kb_id>/`` — the WeRead account, the
 * highlights and the shelf are untouched (design §12.2).
 */
function StatusPill({ status }: { status: string }) {
  const { t } = useTranslation();
  const palette: Record<string, string> = {
    ready: "bg-emerald-500/10 text-emerald-600",
    building: "bg-amber-500/10 text-amber-600",
    stale: "bg-red-500/10 text-red-600",
    error: "bg-red-500/10 text-red-600",
    disabled: "bg-[var(--muted)] text-[var(--muted-foreground)]",
    absent: "bg-[var(--muted)] text-[var(--muted-foreground)]",
  };
  const labels: Record<string, string> = {
    ready: "Ready",
    building: "Building…",
    stale: "Needs rebuild",
    error: "Error",
    disabled: "Disabled",
    absent: "Not created",
  };
  return (
    <span
      className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium ${
        palette[status] ?? palette.absent
      }`}
    >
      <Database size={10} aria-hidden="true" />
      {t(labels[status] ?? status)}
    </span>
  );
}

export function WereadBookKbPanel({
  bookId,
  bookTitle,
}: {
  bookId: string;
  bookTitle?: string;
}) {
  const { t } = useTranslation();
  const [kb, setKb] = useState<WereadBookKb | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<
    "create" | "sync" | "rebuild" | "delete" | "toggle" | null
  >(null);
  const [error, setError] = useState<string | null>(null);
  const [showDiscussions, setShowDiscussions] = useState(false);
  const [discussions, setDiscussions] = useState<WereadDiscussion[]>([]);
  const [discussionsLoading, setDiscussionsLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setKb(await wereadBookKb(bookId));
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setLoading(false);
    }
  }, [bookId]);

  useEffect(() => {
    void load();
  }, [load]);

  const loadDiscussions = useCallback(async () => {
    setDiscussionsLoading(true);
    setError(null);
    try {
      const page = await wereadListDiscussions({ book_id: bookId, limit: 20 });
      setDiscussions(page.discussions);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setDiscussionsLoading(false);
    }
  }, [bookId]);

  const run = useCallback(
    async (
      action: "create" | "sync" | "rebuild" | "delete" | "toggle",
      work: () => Promise<unknown>,
    ) => {
      setBusy(action);
      setError(null);
      try {
        await work();
        await load();
        if (action === "delete") setShowDiscussions(false);
      } catch (reason) {
        setError((reason as Error).message);
      } finally {
        setBusy(null);
      }
    },
    [load],
  );

  const handleCreate = () =>
    void run("create", () => wereadCreateBookKb(bookId));
  const handleSync = () =>
    void run("sync", () => wereadSyncBookKb(bookId));
  const handleRebuild = () =>
    void run("rebuild", () => wereadRebuildBookKb(bookId));
  const handleToggleAutoIndex = () =>
    void run("toggle", () =>
      wereadUpdateBookKbSettings(bookId, {
        auto_index_discussions: !(kb?.auto_index_discussions ?? true),
      }),
    );
  const handleDelete = () =>
    void run("delete", () => {
      const confirmed = window.confirm(
        t(
          "Delete the per-book knowledge base? Only the local index is removed — your WeRead highlights, thoughts and bookshelf are unaffected.",
        ),
      );
      if (!confirmed) return Promise.resolve();
      return wereadDeleteBookKb(bookId);
    });

  const handleDeleteDiscussion = async (discussionId: string) => {
    setError(null);
    try {
      await wereadDeleteDiscussion(discussionId);
      setDiscussions((rows) =>
        rows.filter((row) => row.discussion_id !== discussionId),
      );
      await load();
    } catch (reason) {
      setError((reason as Error).message);
    }
  };

  const counts = kb?.counts ?? {};
  const countEntries = [
    ["highlights", t("Highlights")],
    ["thoughts", t("Thoughts")],
    ["discussions", t("Discussions")],
    ["notes", t("Notes")],
    ["documents", t("Documents")],
  ] as const;

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--card)] p-4 dark:bg-[var(--popover)]">
      <div className="flex items-center gap-2">
        <div className="flex size-8 items-center justify-center rounded-lg bg-[var(--muted)] text-[var(--muted-foreground)]">
          <BookOpen size={15} />
        </div>
        <div className="min-w-0 flex-1">
          <p className="truncate text-[12.5px] font-semibold">
            {bookTitle ?? t("Per-book knowledge base")}
          </p>
          <p className="truncate text-[10.5px] text-[var(--muted-foreground)]">
            {kb?.kb_name ? t("Indexes your highlights, thoughts, discussions and notes") : t("Build a local knowledge base from your own selected passages.")}
          </p>
        </div>
        {loading ? (
          <Loader2 size={14} className="animate-spin text-[var(--muted-foreground)]" />
        ) : kb ? (
          <StatusPill status={kb.status} />
        ) : null}
      </div>

      {error && (
        <p className="mt-3 text-[11px] text-red-600">
          {wereadErrorText(t, error)}
        </p>
      )}

      {!loading && kb && kb.status !== "absent" && (
        <>
          <div className="mt-3 grid grid-cols-5 gap-2">
            {countEntries.map(([key, label]) => (
              <div
                key={key}
                className="rounded-lg border border-[var(--border)] px-2 py-1.5 text-center"
              >
                <p className="text-[13px] font-semibold tabular-nums">
                  {Number(counts[key] ?? 0)}
                </p>
                <p className="truncate text-[10px] text-[var(--muted-foreground)]">
                  {label}
                </p>
              </div>
            ))}
          </div>

          {kb.error && (
            <p className="mt-2 rounded-lg bg-red-500/10 px-2.5 py-1.5 text-[11px] text-red-600">
              {kb.error}
            </p>
          )}

          <div className="mt-3 flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={handleSync}
              disabled={busy !== null}
              className="flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
            >
              <RefreshCw size={12} className={busy === "sync" ? "animate-spin" : ""} />
              {t("Sync")}
            </button>
            <button
              type="button"
              onClick={handleRebuild}
              disabled={busy !== null}
              className="flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--muted-foreground)] hover:bg-[var(--muted)] disabled:opacity-50"
            >
              <RotateCw size={12} className={busy === "rebuild" ? "animate-spin" : ""} />
              {t("Rebuild")}
            </button>
            <button
              type="button"
              onClick={handleDelete}
              disabled={busy !== null}
              className="flex items-center gap-1.5 rounded-lg border border-[var(--border)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--destructive)] hover:bg-[var(--muted)] disabled:opacity-50"
            >
              <Trash2 size={12} className={busy === "delete" ? "animate-spin" : ""} />
              {t("Delete")}
            </button>
            <label className="ml-auto flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--muted-foreground)]">
              <input
                type="checkbox"
                checked={kb.auto_index_discussions ?? true}
                onChange={handleToggleAutoIndex}
                disabled={busy !== null}
                className="accent-[var(--primary)]"
              />
              {t("Index discussions")}
            </label>
          </div>

          <button
            type="button"
            onClick={() => {
              const next = !showDiscussions;
              setShowDiscussions(next);
              if (next && discussions.length === 0) void loadDiscussions();
            }}
            className="mt-2 text-[11px] font-medium text-[var(--primary)] hover:underline"
          >
            {showDiscussions ? t("Hide discussions") : t("Show discussions")}
          </button>
          {showDiscussions && (
            <div className="mt-2 space-y-1.5">
              {discussionsLoading ? (
                <div className="flex items-center gap-2 py-2 text-[11px] text-[var(--muted-foreground)]">
                  <Loader2 size={13} className="animate-spin" />
                  {t("Loading discussions…")}
                </div>
              ) : discussions.length === 0 ? (
                <p className="py-2 text-[11px] text-[var(--muted-foreground)]">
                  {t("No discussions yet.")}
                </p>
              ) : (
                discussions.map((row) => (
                  <div
                    key={row.discussion_id}
                    className="flex items-center gap-2 rounded-lg border border-[var(--border)] px-2.5 py-1.5"
                  >
                    <p className="min-w-0 flex-1 truncate text-[11.5px]">
                      {row.chapter_title ? `《${row.chapter_title}》·` : ""}
                      {row.question}
                    </p>
                    <button
                      type="button"
                      aria-label={t("Delete discussion")}
                      onClick={() => void handleDeleteDiscussion(row.discussion_id)}
                      className="shrink-0 text-[var(--muted-foreground)] hover:text-[var(--destructive)]"
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))
              )}
            </div>
          )}
        </>
      )}

      {!loading && kb && kb.status === "absent" && (
        <button
          type="button"
          onClick={handleCreate}
          disabled={busy !== null}
          className="mt-3 flex items-center gap-1.5 rounded-lg bg-[var(--primary)] px-3 py-1.5 text-[11px] font-medium text-[var(--primary-foreground)] disabled:opacity-50"
        >
          <Plus size={12} className={busy === "create" ? "animate-spin" : ""} />
          {t("Create book KB")}
        </button>
      )}

      {!loading && !kb && (
        <p className="mt-3 text-[11px] text-[var(--muted-foreground)]">
          {t("No knowledge base for this book yet.")}
        </p>
      )}
    </div>
  );
}
