"use client";

// Name prompt for session folders — the in-app replacement for
// window.prompt, whose native browser dialog has nothing to do with the
// app's design.
//
// The wrapper lifts the dialog above the row menus (z-[100]) and stops
// mousedown/keydown from reaching the document, so opening it from an open
// conversation menu keeps that menu from closing underneath it.

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";

import Modal from "@/components/common/Modal";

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

  const submit = async (event: FormEvent) => {
    event.preventDefault();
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
      <Modal
        isOpen={open}
        onClose={onClose}
        title={heading}
        width="sm"
        closeOnBackdrop={!working}
      >
        <form
          onSubmit={(event) => void submit(event)}
          className="flex flex-col gap-3 p-4"
        >
          <input
            ref={inputRef}
            value={name}
            autoFocus
            onChange={(event) => setName(event.target.value)}
            placeholder={t("Group name")}
            maxLength={100}
            className="w-full rounded-lg border border-[var(--border)] bg-[var(--background)] px-3 py-2 text-[13px] text-[var(--foreground)] outline-none focus:border-[var(--ring)]"
          />
          {error ? (
            <p className="text-xs text-[var(--destructive)]">{error}</p>
          ) : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={working}
              className="rounded-lg px-3 py-1.5 text-[12.5px] text-[var(--muted-foreground)] transition-colors hover:bg-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-50"
            >
              {t("Cancel")}
            </button>
            <button
              type="submit"
              disabled={working || !name.trim()}
              className="rounded-lg bg-[var(--primary)] px-3 py-1.5 text-[12.5px] font-medium text-[var(--primary-foreground)] transition-opacity hover:opacity-90 disabled:opacity-50"
            >
              {submitLabel ?? t("Save")}
            </button>
          </div>
        </form>
      </Modal>
    </div>
  );
}
