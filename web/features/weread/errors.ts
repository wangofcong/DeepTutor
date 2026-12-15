/**
 * Translate the WeRead router's machine-readable ``detail`` codes.
 *
 * The backend deliberately returns stable codes (``weread_disabled``,
 * ``unbound``, …) rather than localized prose, and the API client surfaces
 * ``detail`` verbatim. Rendering that verbatim leaks a code into the dialog
 * (the reported "weread_disabled" bug), so every WeRead surface funnels its
 * error through here. Unknown codes and free-form upstream failures fall
 * through unchanged.
 */
const WEREAD_ERROR_KEYS: Record<string, string> = {
  weread_disabled: "WeRead is turned off. Turn it on in Settings first.",
  weread_extension_disabled: "The Chrome extension bridge is turned off.",
  weread_extension_unauthorized: "The Chrome extension is not authorized.",
  weread_extension_token_invalid:
    "The pairing token is invalid, expired, or already used.",
  unbound: "Connect your WeRead account first.",
  expired: "Your WeRead session expired. Sign in again.",
  degraded: "WeRead is temporarily unavailable. Try again later.",
  book_not_found: "Book not found.",
  selection_not_found: "Selection not found.",
  book_kb_not_found: "The book knowledge base was not found.",
  discussion_not_found: "The discussion was not found.",
  extension_device_not_found: "The extension device was not found.",
  challenge_mismatch: "This login attempt is no longer valid. Close and try again.",
  login_start_failed: "The WeRead login page could not be opened. Try again.",
  sync_failed: "WeRead sync failed. Try again.",
  shelf_sync_failed: "Syncing the shelf failed. Try again.",
  book_sync_failed: "Syncing the book failed. Try again.",
  open_failed: "This book could not be opened. Try again.",
  book_kb_create_failed: "The book knowledge base could not be created.",
  book_kb_index_failed: "Indexing the book knowledge base failed.",
  settings_save_failed: "Failed to update WeRead settings.",
  id_unresolved:
    "This book could not be matched to WeRead. Open it in WeRead, then sync again.",
};

export function wereadErrorText(
  t: (key: string) => string,
  reason: unknown,
): string {
  const message = reason instanceof Error ? reason.message : String(reason ?? "");
  // ``login_start_failed`` wraps the browser/network exception; point at the
  // actual cause instead of a generic "try again" (Chromium missing vs the
  // backend having no route to weread.qq.com are very different fixes).
  if (message.startsWith("login_start_failed")) {
    if (/Playwright (?:is not installed|Chromium is not installed)|Failed to launch Chromium/i.test(message)) {
      return t(
        "The backend could not start a browser for WeRead login. Install Playwright Chromium and retry.",
      );
    }
    if (/net::ERR_|Failed to open WeRead login page/i.test(message)) {
      return t(
        "The backend could not reach weread.qq.com. Set the login browser proxy in WeRead settings or check the backend's network, then retry.",
      );
    }
  }
  const code = message.split(":")[0]?.trim() ?? "";
  const key = WEREAD_ERROR_KEYS[message] ?? WEREAD_ERROR_KEYS[code];
  return key ? t(key) : message;
}
