import test from "node:test";
import assert from "node:assert/strict";

import { readChatLaunchIntent } from "../lib/chat-launch-intent";

test("an absent capability stays unspecified, an empty one means plain chat", () => {
  assert.equal(readChatLaunchIntent("?tool=web_search").capability, null);
  assert.equal(readChatLaunchIntent("?capability=").capability, "");
});

test("tools are collected verbatim for the caller to validate", () => {
  assert.deepEqual(
    readChatLaunchIntent("?tool=web_search&tool=+reason+").tools,
    ["web_search", "reason"],
  );
});

test("an empty search has no launch intent", () => {
  assert.deepEqual(readChatLaunchIntent(""), {
    capability: null,
    tools: [],
    folderId: null,
  });
});

test("a folder id rides along for the group-filed launch", () => {
  assert.equal(
    readChatLaunchIntent("?folder=fl_123").folderId,
    "fl_123",
  );
  // An empty value is no intent at all, not the empty-string group.
  assert.equal(readChatLaunchIntent("?folder=").folderId, null);
  assert.equal(readChatLaunchIntent("?capability=").folderId, null);
});
