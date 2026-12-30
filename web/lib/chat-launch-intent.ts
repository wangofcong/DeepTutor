/**
 * The `/chat` launch-URL contract — both ends in one place.
 *
 * Capability shortcuts can open `/chat` with query parameters that set up the
 * composer before the learner types.
 *
 * Parsing is deliberately dependency-free: tool names are returned verbatim
 * and validated by the caller against its own tool registry.
 */

/** Composer setup requested by the URL that opened `/chat`. */
export interface ChatLaunchIntent {
  /** Capability to activate. `""` means plain chat; `null` means unspecified. */
  capability: string | null;
  /** Raw `tool` values — the caller filters these against its registry. */
  tools: string[];
  /** Sidebar group the conversation started from this launch files itself
   *  under. The session only exists after the first turn, so the caller
   *  holds this until a server session binds. */
  folderId: string | null;
}

const EMPTY_INTENT: ChatLaunchIntent = {
  capability: null,
  tools: [],
  folderId: null,
};

/** Read the launch intent out of a `location.search` string. */
export function readChatLaunchIntent(search: string): ChatLaunchIntent {
  if (!search) return { ...EMPTY_INTENT };
  const params = new URLSearchParams(search);
  const capability = params.get("capability");
  const folder = params.get("folder");
  return {
    capability: capability === null ? null : capability.trim(),
    tools: params.getAll("tool").map((tool) => tool.trim()),
    folderId: folder === null ? null : folder.trim() || null,
  };
}
