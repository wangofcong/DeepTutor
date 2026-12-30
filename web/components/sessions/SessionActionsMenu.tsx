"use client";

/**
 * The actions one conversation offers, wherever it is offered from: its row
 * in a session list, or the chat header's "⋯". Both render these items so a
 * conversation reads the same from either side; each caller owns its own
 * floating surface and adds what only it can do (``extra``, ``footer``).
 */

import type { ReactNode } from "react";
import { useState } from "react";
import { createPortal } from "react-dom";
import {
  Archive,
  ArchiveRestore,
  Check,
  Folder,
  FolderOpen,
  Plus,
  Pencil,
  Pin,
  PinOff,
  Trash2,
  type LucideIcon,
} from "lucide-react";
import { useTranslation } from "react-i18next";

import {
  createSessionFolder,
  setSessionFolder,
  type SessionOrganizationPatch,
  type SessionSummary,
} from "@/lib/session-api";
import { useSessionFolders } from "@/hooks/useSessionFolders";
import { FolderNameDialog } from "@/components/sessions/FolderNameDialog";
import type { ChatWorkspaceRegistration } from "@/lib/workspaces-api";

/** The floating card both surfaces draw these items on. */
export const SESSION_MENU_SURFACE =
  "fixed z-[100] w-60 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--popover)] p-2 text-[12px] shadow-xl";

export const SESSION_MENU_WIDTH = 240;

export function SessionMenuItem({
  icon: Icon,
  label,
  checked = false,
  danger = false,
  disabled = false,
  onClick,
}: {
  icon?: LucideIcon;
  label: string;
  checked?: boolean;
  danger?: boolean;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      role="menuitem"
      disabled={disabled}
      onClick={onClick}
      className={`flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-[var(--muted)] disabled:opacity-50 ${
        danger ? "text-[var(--destructive)]" : "text-[var(--foreground)]"
      }`}
    >
      {Icon ? (
        <Icon size={13} strokeWidth={1.7} />
      ) : (
        <span className="w-3" />
      )}
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {checked ? <Check size={12} /> : null}
    </button>
  );
}

export function SessionMenuDivider() {
  return <div className="my-1 border-t border-[var(--border)]/70" />;
}

export function SessionMenuCaption({ children }: { children: ReactNode }) {
  return (
    <div className="px-2 py-1 text-[10px] font-medium uppercase tracking-wide text-[var(--muted-foreground)]/65">
      {children}
    </div>
  );
}

/** What the menu reads of a conversation: a list row has it, and so does the
 *  detail an organization write returns. */
export type SessionMenuTarget = Pick<
  SessionSummary,
  "session_id" | "preferences" | "status" | "content_workspace_id" | "folder_id"
>;

export function SessionActionsMenuItems({
  session,
  workspaces,
  live = false,
  moving = false,
  renaming = false,
  onRename,
  onOrganize,
  onMoveWorkspace,
  onDelete,
  onDone,
  extra,
  footer,
}: {
  session: SessionMenuTarget;
  workspaces: ChatWorkspaceRegistration[];
  /** A turn is streaming: the conversation cannot change stores mid-turn. */
  live?: boolean;
  /** A workspace move is already in flight. */
  moving?: boolean;
  /** The title is being edited right now. */
  renaming?: boolean;
  onRename: () => void;
  onOrganize: (patch: SessionOrganizationPatch) => void;
  onMoveWorkspace: (workspaceId: string | null) => void;
  onDelete: () => void;
  /** Close the menu once an action is taken. */
  onDone: () => void;
  /** Caller-specific actions, after pin / archive. */
  extra?: ReactNode;
  /** Caller-specific actions, just above delete. */
  footer?: ReactNode;
}) {
  const { t } = useTranslation();
  const archived = Boolean(session.preferences?.archived);
  const pinned = Boolean(session.preferences?.pinned);
  // Same reading as ``sessionWorkspaceId``: the store a row was read from
  // wins over a preference that may predate a move.
  const workspaceId =
    session.content_workspace_id ?? session.preferences?.workspace_id ?? "";
  const running = live || session.status === "running";
  // Close first: delete asks for confirmation, and that dialog should not
  // sit on top of a menu still hanging open behind it.
  const act = (run: () => void) => () => {
    onDone();
    run();
  };
  // Two-level folders: primary groups hold secondary groups hold
  // conversations. Fetches on mount (menus mount on open), so the list is
  // always current as of the moment the menu appeared.
  const { folders, supported: foldersSupported, refresh: refreshFolders } =
    useSessionFolders();
  const currentFolderId = session.folder_id ?? null;
  const moveToFolder = (folderId: string | null) => {
    void setSessionFolder(session.session_id, folderId)
      .then(() => refreshFolders())
      .catch(() => {});
  };
  // "New group…" opens the in-app name dialog on top of the still-open menu
  // (the dialog stops mousedown/Escape from reaching the menu's outside-
  // close handlers) and files the conversation into the created folder.
  const [newGroupOpen, setNewGroupOpen] = useState(false);
  const newFolderAndFile = async (name: string) => {
    const folder = await createSessionFolder(name);
    await setSessionFolder(session.session_id, folder.id);
    await refreshFolders();
  };

  return (
    <>
      <SessionMenuItem
        icon={renaming ? Check : Pencil}
        label={t("Rename chat")}
        onClick={act(onRename)}
      />
      <SessionMenuItem
        icon={pinned ? PinOff : Pin}
        label={pinned ? t("Unpin") : t("Pin")}
        onClick={act(() => onOrganize({ pinned: !pinned }))}
      />
      <SessionMenuItem
        icon={archived ? ArchiveRestore : Archive}
        label={archived ? t("Restore from archive") : t("Archive")}
        onClick={act(() => onOrganize({ archived: !archived }))}
      />
      {foldersSupported ? (
        <>
          <SessionMenuDivider />
          <SessionMenuCaption>{t("Move to group")}</SessionMenuCaption>
          <SessionMenuItem
            icon={FolderOpen}
            label={t("No group")}
            disabled={running}
            checked={!currentFolderId}
            onClick={act(() => moveToFolder(null))}
          />
          {folders
            .filter((folder) => folder.parent_id === null)
            .map((primary) => (
              <div key={primary.id}>
                <SessionMenuItem
                  icon={Folder}
                  label={primary.name}
                  disabled={running}
                  checked={currentFolderId === primary.id}
                  onClick={act(() => moveToFolder(primary.id))}
                />
                {folders
                  .filter((child) => child.parent_id === primary.id)
                  .map((child) => (
                    <div key={child.id} className="ml-4">
                      <SessionMenuItem
                        icon={Folder}
                        label={child.name}
                        disabled={running}
                        checked={currentFolderId === child.id}
                        onClick={act(() => moveToFolder(child.id))}
                      />
                    </div>
                  ))}
              </div>
            ))}
          <SessionMenuItem
            icon={Plus}
            label={t("New group…")}
            disabled={running}
            onClick={() => setNewGroupOpen(true)}
          />
          {typeof document !== "undefined"
            ? createPortal(
                <FolderNameDialog
                  open={newGroupOpen}
                  heading={t("New group")}
                  submitLabel={t("Create")}
                  onClose={() => setNewGroupOpen(false)}
                  onSubmit={newFolderAndFile}
                />,
                document.body,
              )
            : null}
        </>
      ) : null}
      {extra}
      {/* Filing a conversation from the list it is filed in. Archived
          workspaces are left out: they keep the conversations they have and
          stop taking new ones. */}
      {workspaceId ||
      workspaces.some(
        (workspace) => workspace.kind === "workspace" && !workspace.archived,
      ) ? (
        <>
          <SessionMenuDivider />
          <SessionMenuCaption>{t("Move to workspace")}</SessionMenuCaption>
          <SessionMenuItem
            icon={FolderOpen}
            label={t("General workspace")}
            disabled={moving || running}
            checked={!workspaceId}
            onClick={act(() => onMoveWorkspace(null))}
          />
          <div>
            {workspaces
              .filter(
                (workspace) =>
                  workspace.kind === "workspace" &&
                  (!workspace.archived ||
                    workspace.workspace_id === workspaceId),
              )
              .map((workspace) => (
                <SessionMenuItem
                  key={workspace.workspace_id}
                  icon={Folder}
                  label={workspace.display_name}
                  disabled={
                    moving ||
                    workspace.archived ||
                    workspace.status !== "ready" ||
                    running
                  }
                  checked={workspaceId === workspace.workspace_id}
                  onClick={act(() => onMoveWorkspace(workspace.workspace_id))}
                />
              ))}
          </div>
        </>
      ) : null}
      {footer}
      <SessionMenuDivider />
      <SessionMenuItem
        icon={Trash2}
        label={t("Delete chat")}
        danger
        onClick={act(onDelete)}
      />
    </>
  );
}
