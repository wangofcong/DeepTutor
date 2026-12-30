import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { researchContinuationSnapshot } from "../features/chat/model/research-continuation";

const oldSelection = { profile_id: "llm-profile-default", model_id: "llm-model-default" };
const currentSelection = { profile_id: "llm-profile-doubao", model_id: "llm-model-doubao" };

test("outline confirmation keeps the current model, not the stale snapshot", () => {
  const original = {
    content: "技术类量化因子有哪些",
    capability: "deep_research",
    enabledTools: ["web_search"],
    knowledgeBases: [],
    language: "en",
    llmSelection: oldSelection,
    attachments: [{ type: "file", filename: "notes.pdf" }],
  };
  const config = { mode: "learning_path", depth: "deep", confirmed_outline: [] };
  const next = researchContinuationSnapshot(original, "topic", config, currentSelection, "zh");

  assert.ok(next);
  assert.deepEqual(next.llmSelection, currentSelection);
  assert.equal(next.language, "zh");
  assert.equal(next.content, "topic");
  assert.deepEqual(next.attachments, original.attachments);
  assert.equal(next.capability, "deep_research");
  assert.deepEqual(next.config, config);
});

test("no snapshot means no request snapshot override", () => {
  assert.equal(
    researchContinuationSnapshot(undefined, "topic", {}, currentSelection, "zh"),
    undefined,
  );
});

test("every outline continuation surface passes the live selection and language", () => {
  for (const relative of [
    "hooks/useResearchOutlineContinuation.ts",
    "features/chat/components/ChatWorkspace.tsx",
  ]) {
    const source = fs.readFileSync(path.resolve(process.cwd(), relative), "utf8");
    assert.match(source, /researchContinuationSnapshot\(/);
    assert.match(source, /state\.llmSelection/);
    assert.match(source, /state\.language/);
  }
});
