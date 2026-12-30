"use client";

// Name prompt for session folders — the in-app replacement for
// window.prompt, whose native browser dialog has nothing to do with the
// app's design. Renders in the shared ConfirmDialog chrome (title + close
// in the card top, right-aligned plain cancel + filled action) so creating
// or renaming a group reads like every other app dialog.
//
// The wrapper lifts the dialog above the row menus (z-[100]) and stops
// mousedown/keydown from reaching the document, so opening it from an open
// conversation menu keeps that menu from closing underneath it.

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { ConfirmDialog } from "@/components/ui/ConfirmDialog";

export function FolderNameDialog({
  heading,
  initialName = "",
  submitLabel,
  open,
  onClose,
  onSubmit,
}: {
  heading: string;
  initialName?: string;
  submitLabel?: string;
  open: boolean;
  onClose: () => void;
  /** Receives the trimmed name; reject (throw) to keep the dialog open. */
  onSubmit: (name: string) => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement>(null);
  const [name, setName] = useState(initialName);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      setName(initialName);
      setError("");
      // Focus after the dialog mounts.
      requestAnimationFrame(() => inputRef.current?.select());
    }
  }, [initialName, open]);

  if (!open) return null;

  const submit = async () => {
    const trimmed = name.trim();
    if (!trimmed || working) return;
    setWorking(true);
    setError("");
    try {
      await onSubmit(trimmed);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setWorking(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-[120]"
      onMouseDown={(event) => event.stopPropagation()}
      onKeyDown={(event) => {
        if (event.key === "Escape") event.stopPropagation();
      }}
    >
      <ConfirmDialog
        open={open}
        title={heading}
        confirmLabel={submitLabel ?? t("Save")}
        busy={working}
        onConfirm={() => void submit()}
        onCancel={() => {
          if (!working) onClose();
        }}
      >
        <input
          ref={inputRef}
          value={name}
          onChange={(event) => setName(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              void submit();
            }
          }}
          placeholder={t("Group name")}
          maxLength={100}
          className="w-full rounded-lg border border-[var(--border)] bg-[var(--background)] px-3 py-2 text-[13px] text-[var(--foreground)] outline-none focus:border-[var(--ring)]"
        />
        {error ? (
          <p className="mt-2 text-xs text-[var(--destructive)]">{error}</p>
        ) : null}
      </ConfirmDialog>
    </div>
  );
}
