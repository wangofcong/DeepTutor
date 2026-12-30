"use client";

// Shared state for the sidebar's two-level session folders.
//
// Both the folder section in the session list and the "Move to group" block
// of the conversation menu read from here, so a rename made in one surface
// shows up in the other the next time either mounts. Folder CRUD failures on
// a store without folder support (PocketBase) disable the feature instead of
// surfacing an error on every menu open.

import { useCallback, useEffect, useRef, useState } from "react";

import {
  listSessionFolders,
  type SessionFolder,
} from "@/lib/session-api";

export interface SessionFoldersState {
  folders: SessionFolder[];
  /** False when the store does not support folders — hide the UI entirely. */
  supported: boolean;
  refresh: () => Promise<void>;
}

export function useSessionFolders(): SessionFoldersState {
  const [folders, setFolders] = useState<SessionFolder[]>([]);
  const [supported, setSupported] = useState(true);
  const alive = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const list = await listSessionFolders();
      if (!alive.current) return;
      setFolders(list);
      setSupported(true);
    } catch {
      if (!alive.current) return;
      setFolders([]);
      setSupported(false);
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    // Mount fetch: the async refresh settles after paint, but the linter
    // cannot see through the awaited callback.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void refresh();
    return () => {
      alive.current = false;
    };
  }, [refresh]);

  return { folders, supported, refresh };
}

/** Primary groups in display order, with their secondary groups attached. */
export function buildFolderTree(folders: SessionFolder[]): {
  primaries: SessionFolder[];
  childrenByFolder: Map<string, SessionFolder[]>;
} {
  const primaries = folders.filter((folder) => folder.parent_id === null);
  const childrenByFolder = new Map<string, SessionFolder[]>();
  for (const folder of folders) {
    if (folder.parent_id === null) continue;
    const siblings = childrenByFolder.get(folder.parent_id) ?? [];
    siblings.push(folder);
    childrenByFolder.set(folder.parent_id, siblings);
  }
  return { primaries, childrenByFolder };
}

const FOLDER_COLLAPSED_KEY = "deeptutor.sidebar.folderCollapsed";

export function readFolderCollapsed(): string[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(FOLDER_COLLAPSED_KEY);
    const parsed = raw ? (JSON.parse(raw) as unknown) : [];
    return Array.isArray(parsed) ? parsed.filter((id) => typeof id === "string") : [];
  } catch {
    return [];
  }
}

export function writeFolderCollapsed(ids: string[]): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(FOLDER_COLLAPSED_KEY, JSON.stringify(ids));
  } catch {
    /* private mode etc. — collapse state just won't persist */
  }
}
