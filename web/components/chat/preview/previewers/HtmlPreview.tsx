"use client";

import nextDynamic from "next/dynamic";
import { useState } from "react";
import { Code2, Loader2, Globe } from "lucide-react";
import { useTranslation } from "react-i18next";

import { useTextSource } from "./useTextSource";

const RichCodeBlock = nextDynamic(
  () => import("@/components/common/RichCodeBlock"),
  { ssr: false },
);

/**
 * Rendered HTML preview for model-generated documents (report pages,
 * letters, printable one-pagers — the deliverables the document skills
 * produce).
 *
 * The document renders inside a sandboxed iframe: `allow-scripts` +
 * `allow-popups` let self-contained docs run their own inline scripts, but
 * the absence of `allow-same-origin` keeps that script in an opaque origin —
 * it can never reach the app's cookies, storage, or API. Generated HTML is
 * untrusted content; it renders, it does not get to act as us.
 *
 * A "Show source" toggle keeps the old source view reachable, since a
 * document that renders blank under a stricter sandbox is otherwise
 * indistinguishable from a broken one.
 */
export default function HtmlPreview({
  url,
  filename,
}: {
  url: string;
  filename: string;
}) {
  const { t } = useTranslation();
  const state = useTextSource(url);
  // Resetting on url change keeps the toggle per-document: a freshly fetched
  // document always starts rendered, without a setState-in-effect cycle.
  const [toggled, setToggled] = useState<string | null>(null);
  const showSource = toggled === url;
  const setShowSource = (value: boolean) => setToggled(value ? url : null);

  if (state.kind === "loading") {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-[12px] text-[var(--muted-foreground)]">
        <Loader2 size={14} className="animate-spin" />
        <span>{t("Loading preview…")}</span>
      </div>
    );
  }

  if (state.kind === "error") {
    return (
      <div className="flex h-full items-center justify-center px-6 text-center text-[12px] text-[var(--muted-foreground)]">
        {state.message}
      </div>
    );
  }

  return (
    <div className="relative h-full">
      <div className="absolute right-2 top-2 z-10 flex items-center gap-1 rounded-lg border border-[var(--border)]/60 bg-[var(--popover)]/95 p-0.5 shadow-sm backdrop-blur-sm">
        <button
          type="button"
          onClick={() => setShowSource(false)}
          aria-pressed={!showSource}
          className={`flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
            showSource
              ? "text-[var(--muted-foreground)] hover:text-[var(--foreground)]"
              : "bg-[var(--foreground)] text-[var(--background)]"
          }`}
        >
          <Globe size={11} />
          {t("Rendered")}
        </button>
        <button
          type="button"
          onClick={() => setShowSource(true)}
          aria-pressed={showSource}
          className={`flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
            showSource
              ? "bg-[var(--foreground)] text-[var(--background)]"
              : "text-[var(--muted-foreground)] hover:text-[var(--foreground)]"
          }`}
        >
          <Code2 size={11} />
          {t("Show source")}
        </button>
      </div>

      {showSource ? (
        <div className="h-full overflow-y-auto pt-10">
          <RichCodeBlock raw={state.text} lang="html" />
        </div>
      ) : (
        // The white plate is intentional: a generated document owns its own
        // palette and should not inherit the app's dark background mid-page.
        <iframe
          title={filename}
          srcDoc={state.text}
          sandbox="allow-scripts allow-popups allow-forms"
          className="h-full w-full border-0 bg-white"
        />
      )}
    </div>
  );
}
