/**
 * Resolve the reply language for a turn from the conversation's live settings.
 *
 * A replayed request snapshot carries the turn's context, but its ``language``
 * was captured when that turn first ran. Using it on Resend / outline
 * continuation would silently keep an old account default (for example English
 * after the account switched to Chinese). The durable per-conversation
 * selector and the current account response language always win.
 */
export interface GenerationLanguageSession {
  sessionId?: string | null;
  replyLanguageOverride?: string | null;
}

export interface GenerationLanguageSnapshot {
  language?: string | null;
  replyLanguageOverride?: string | null;
}

export function currentGenerationLanguage(
  session: GenerationLanguageSession,
  replaySnapshot: GenerationLanguageSnapshot | null | undefined,
  storedResponseLanguage: string,
): { language: string; replyLanguageOverride: string | null } {
  // An existing session's server-side selector is authoritative even when it
  // is null (the user cleared it back to the account default). Only an unsaved
  // draft, which has no server preference yet, may carry the selector on the
  // pending snapshot.
  const override =
    session.replyLanguageOverride ??
    (!session.sessionId ? (replaySnapshot?.replyLanguageOverride ?? null) : null);
  return {
    language: override ?? storedResponseLanguage,
    replyLanguageOverride: override,
  };
}
