import { apiFetch, apiUrl } from "@/lib/api";

/**
 * WeRead companion integration client (see deeptutor/api/routers/weread.py).
 *
 * The backend always injects ``account_id`` from the authenticated user; this
 * module never sends one. Wire shapes mirror the router responses. Quotes are
 * the user's own selected passages — the API never returns chapter text, and
 * ``POST /web/book/read`` is never called server-side.
 */

const BASE = "/api/weread";

export interface WereadStatus {
  /** Runtime opt-in (design §16); login/sync are refused while false. */
  enabled: boolean;
  state: "unbound" | "ok" | "expired" | "degraded";
  session_mode: string;
  content_mode: string;
  account: { display_name: string; remote_user_hint: string; status: string };
  capabilities: Record<string, boolean>;
  stats: { books: number };
}

export interface WereadBook {
  book_id: string;
  api_book_id: string;
  title: string;
  author: string;
  cover_url: string;
  category: string;
  status: string;
  progress_percent: number;
  last_read_at: number;
  web_url: string;
  material_id: string;
  book_kb_id: string;
  chapter_count?: number;
  synced_at?: number;
}

export interface WereadChapter {
  chapter_id: string;
  chapter_index: number;
  title: string;
  level: number;
  word_count: number;
  parent_id: string;
}

export interface WereadSelection {
  selection_id: string;
  account_id: string;
  book_id: string;
  chapter_id: string;
  chapter_title: string;
  quote: string;
  quote_hash: string;
  note: string;
  source: string;
  source_url: string;
  note_id: string;
  locator: string;
  range: string;
  color: string;
  created_at: number;
  updated_at: number;
}

export interface WereadBookKb {
  book_kb_id: string | null;
  kb_id?: string;
  kb_name?: string;
  web_book_id?: string;
  title?: string;
  status: string;
  counts: Record<string, number>;
  last_indexed_at: number;
  auto_index_discussions?: boolean;
  error?: string;
}

export interface WereadDiscussion {
  discussion_id: string;
  account_id: string;
  web_book_id: string;
  chapter_id: string;
  chapter_title: string;
  question: string;
  answer: string;
  created_at: number;
}

export interface WereadBookKbPage {
  book_kbs: WereadBookKb[];
  count: number;
}

export interface WereadShelfPage {
  books: WereadBook[];
  cursor: string;
  total: number;
  content_mode: string;
}

export interface WereadLoginStart {
  challenge_id: string;
  status: string;
  qr: string | null;
  login_url: string;
  content_mode: string;
}

export interface WereadLoginPoll {
  status: "waiting" | "scanned" | "probing" | "confirmed" | "expired" | "denied" | "error";
  detail?: string;
  content_mode?: string;
}

export interface WereadCoverage {
  toc_count: number;
  selection_count: number;
}

async function parse<T>(path: string, init: RequestInit, fallback: string): Promise<T> {
  const res = await apiFetch(apiUrl(`${BASE}${path}`), init);
  if (!res.ok) {
    const body = await res.text();
    let message = fallback;
    try {
      const detail = JSON.parse(body);
      message = detail?.message || detail?.detail || fallback;
    } catch {
      message = body || fallback;
    }
    throw new Error(message);
  }
  return (await res.json()) as T;
}

function get<T>(path: string, fallback = "Request failed"): Promise<T> {
  return parse<T>(path, { method: "GET", cache: "no-store" }, fallback);
}

function post<T>(path: string, body?: unknown, fallback = "Request failed"): Promise<T> {
  return parse<T>(
    path,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    fallback,
  );
}

function del<T>(path: string, fallback = "Request failed"): Promise<T> {
  return parse<T>(path, { method: "DELETE" }, fallback);
}

function put<T>(path: string, body?: unknown, fallback = "Request failed"): Promise<T> {
  return parse<T>(
    path,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    fallback,
  );
}

function patch<T>(path: string, body?: unknown, fallback = "Request failed"): Promise<T> {
  return parse<T>(
    path,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    fallback,
  );
}

export interface WereadSettings {
  enabled: boolean;
  login_mode: string;
  /** HTTP(S) proxy for the QR login browser; empty uses the backend env. */
  browser_proxy: string;
  session_mode: string;
  content_mode: string;
  selection_max_chars: number;
  notes_sync_interval_seconds: number;
  book_kb_enabled: boolean;
  book_kb_auto_create: boolean;
  book_kb_auto_index_discussions: boolean;
  book_kb_rag_provider: string;
  book_kb_retrieval_top_k: number;
  book_kb_discussion_max_chars: number;
  desktop_bridge_enabled: boolean;
  extension_enabled: boolean;
  retention_days: number;
  log_content: boolean;
}

export function wereadStatus(): Promise<WereadStatus> {
  return get("/status", "Failed to read WeRead status");
}

export function wereadGetSettings(): Promise<WereadSettings> {
  return get("/settings", "Failed to read WeRead settings");
}

export function wereadUpdateSettings(
  patch: Partial<WereadSettings>,
): Promise<WereadSettings> {
  return put("/settings", patch, "Failed to update WeRead settings");
}

export function wereadStartLogin(): Promise<WereadLoginStart> {
  return post("/login/qr", undefined, "Failed to start WeRead login");
}

export function wereadPollLogin(challengeId: string): Promise<WereadLoginPoll> {
  return get(`/login/qr/${encodeURIComponent(challengeId)}`, "Login check failed");
}

export function wereadLogout(): Promise<{ ok: boolean }> {
  return post("/logout", undefined, "Failed to log out of WeRead");
}

export function wereadShelf(params: {
  query?: string;
  status?: string;
  cursor?: string;
  limit?: number;
} = {}): Promise<WereadShelfPage> {
  const search = new URLSearchParams();
  if (params.query) search.set("query", params.query);
  if (params.status) search.set("status", params.status);
  if (params.cursor) search.set("cursor", params.cursor);
  if (params.limit) search.set("limit", String(params.limit));
  const query = search.toString();
  return get(`/shelf${query ? `?${query}` : ""}`, "Failed to load the WeRead shelf");
}

export function wereadSyncShelf(): Promise<{ ok: boolean; count: number }> {
  return post("/shelf/sync", undefined, "Failed to sync the WeRead shelf");
}

export function wereadSyncBook(webBookId: string): Promise<{
  ok: boolean;
  toc: { ok: boolean; count: number };
  notes: { ok: boolean };
}> {
  return post(`/shelf/sync/${encodeURIComponent(webBookId)}`, undefined, "Failed to sync the book");
}

export function wereadBook(bookId: string): Promise<{
  book: WereadBook;
  book_kb: WereadBookKb;
}> {
  return get(`/books/${encodeURIComponent(bookId)}`, "Failed to load the book");
}

export function wereadBookToc(bookId: string): Promise<{
  chapters: WereadChapter[];
  count: number;
}> {
  return get(`/books/${encodeURIComponent(bookId)}/toc`, "Failed to load the table of contents");
}

export function wereadOpenBook(
  bookId: string,
  workspaceId?: string,
): Promise<{
  material: string;
  workspace: { workspace_id: string; active_material_id: string };
}> {
  return post(
    `/books/${encodeURIComponent(bookId)}/open`,
    { workspace_id: workspaceId ?? "" },
    "Failed to open the book",
  );
}

export function wereadCoverage(bookId: string): Promise<WereadCoverage> {
  return get(`/books/${encodeURIComponent(bookId)}/coverage`, "Failed to read coverage");
}

export function wereadBookSelections(
  bookId: string,
  limit = 50,
): Promise<{ selections: WereadSelection[]; count: number }> {
  return get(
    `/books/${encodeURIComponent(bookId)}/selections?limit=${limit}`,
    "Failed to load selections",
  );
}

export function wereadCreateSelection(payload: {
  quote: string;
  book_id: string;
  chapter_id?: string;
  chapter_title?: string;
  note?: string;
  source?: string;
  source_url?: string;
}): Promise<{
  selection_id: string;
  material_id: string;
  book_id: string;
  chapter_id: string;
  quote_hash: string;
  deduped: boolean;
}> {
  return post("/selections", payload, "Failed to submit the selected passage");
}

export function wereadListSelections(params: {
  book_id?: string;
  chapter_id?: string;
  source?: string;
  limit?: number;
} = {}): Promise<{ selections: WereadSelection[]; count: number }> {
  const search = new URLSearchParams();
  if (params.book_id) search.set("book_id", params.book_id);
  if (params.chapter_id) search.set("chapter_id", params.chapter_id);
  if (params.source) search.set("source", params.source);
  if (params.limit) search.set("limit", String(params.limit));
  const query = search.toString();
  return get(`/selections${query ? `?${query}` : ""}`, "Failed to load selections");
}

export function wereadDeleteSelection(selectionId: string): Promise<{ ok: boolean }> {
  return del(`/selections/${encodeURIComponent(selectionId)}`, "Failed to delete the selection");
}

export function wereadBookKb(bookId: string): Promise<WereadBookKb> {
  return get(`/books/${encodeURIComponent(bookId)}/kb`, "Failed to read the book KB");
}

export function wereadCreateBookKb(bookId: string): Promise<WereadBookKb> {
  return post(
    `/books/${encodeURIComponent(bookId)}/kb`,
    undefined,
    "Failed to create the book KB",
  );
}

export function wereadSyncBookKb(bookId: string): Promise<WereadBookKb> {
  return post(
    `/books/${encodeURIComponent(bookId)}/kb/sync`,
    undefined,
    "Failed to sync the book KB",
  );
}

export function wereadRebuildBookKb(bookId: string): Promise<WereadBookKb> {
  return post(
    `/books/${encodeURIComponent(bookId)}/kb/rebuild`,
    undefined,
    "Failed to rebuild the book KB",
  );
}

export function wereadUpdateBookKbSettings(
  bookId: string,
  settings: { auto_index_discussions?: boolean },
): Promise<WereadBookKb> {
  return patch(
    `/books/${encodeURIComponent(bookId)}/kb`,
    settings,
    "Failed to update the book KB settings",
  );
}

export function wereadDeleteBookKb(bookId: string): Promise<{
  ok: boolean;
  book_kb_id: string | null;
  status: string;
}> {
  return del(
    `/books/${encodeURIComponent(bookId)}/kb`,
    "Failed to delete the book KB",
  );
}

export function wereadListBookKbs(): Promise<WereadBookKbPage> {
  return get("/book-kbs", "Failed to list the book KBs");
}

export function wereadListDiscussions(params: {
  book_id?: string;
  limit?: number;
} = {}): Promise<{ discussions: WereadDiscussion[]; count: number }> {
  const search = new URLSearchParams();
  if (params.book_id) search.set("book_id", params.book_id);
  if (params.limit) search.set("limit", String(params.limit));
  const query = search.toString();
  return get(`/discussions${query ? `?${query}` : ""}`, "Failed to load discussions");
}

export function wereadDeleteDiscussion(discussionId: string): Promise<{ ok: boolean }> {
  return del(`/discussions/${encodeURIComponent(discussionId)}`, "Failed to delete the discussion");
}

/** Extract a 24-char WeRead reader URL id from a pasted weread.qq.com link. */
export function parseWereadUrl(input: string): string | null {
  const match = String(input || "").match(
    /weread\.qq\.com\/web\/reader\/([0-9a-zA-Z]{24})/,
  );
  return match ? match[1] : null;
}

// -- Chrome extension pairing (M5-1) ----------------------------------------

export interface WereadExtensionDevice {
  device_id: string;
  account_id: string;
  username: string;
  device_name: string;
  created_at: number;
  last_used_at: number;
  revoked_at: number;
}

export interface WereadExtensionToken {
  token: string;
  expires_in: number;
  content_mode: string;
}

export function wereadCreateExtensionToken(): Promise<WereadExtensionToken> {
  return post(
    "/extension/tokens",
    undefined,
    "Failed to create the Chrome extension token",
  );
}

export function wereadListExtensionDevices(): Promise<{
  devices: WereadExtensionDevice[];
  count: number;
}> {
  return get("/extension/devices", "Failed to list extension devices");
}

export function wereadRevokeExtensionDevice(deviceId: string): Promise<{
  ok: boolean;
  device_id: string;
}> {
  return del(
    `/extension/devices/${encodeURIComponent(deviceId)}`,
    "Failed to revoke the extension device",
  );
}

export function wereadRevokeAllExtensionDevices(): Promise<{
  ok: boolean;
}> {
  return del("/extension/devices", "Failed to revoke extension devices");
}
