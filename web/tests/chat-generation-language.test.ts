import assert from "node:assert/strict";
import test from "node:test";

import { currentGenerationLanguage } from "../features/chat/model/generation-language";

test("a replay uses the current account language, not the stale snapshot", () => {
  const current = currentGenerationLanguage(
    { sessionId: "s1", replyLanguageOverride: null },
    { language: "en" },
    "zh",
  );
  assert.deepEqual(current, { language: "zh", replyLanguageOverride: null });
});

test("an explicit conversation selector wins over the account default and snapshot", () => {
  const current = currentGenerationLanguage(
    { sessionId: "s1", replyLanguageOverride: "ja" },
    { language: "en", replyLanguageOverride: "fr" },
    "zh",
  );
  assert.deepEqual(current, { language: "ja", replyLanguageOverride: "ja" });
});

test("an existing session exposes its cleared selector instead of reviving the snapshot's", () => {
  const current = currentGenerationLanguage(
    { sessionId: "s1", replyLanguageOverride: null },
    { language: "en", replyLanguageOverride: "fr" },
    "zh",
  );
  assert.deepEqual(current, { language: "zh", replyLanguageOverride: null });
});

test("an unsaved draft may still restore its pending selector from the snapshot", () => {
  const current = currentGenerationLanguage(
    { sessionId: null, replyLanguageOverride: null },
    { language: "en", replyLanguageOverride: "fr" },
    "zh",
  );
  assert.deepEqual(current, { language: "fr", replyLanguageOverride: "fr" });
});
