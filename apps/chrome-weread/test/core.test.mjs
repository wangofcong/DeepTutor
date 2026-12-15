/**
 * Unit tests for apps/chrome-weread/src/core.js (pure helpers + API calls).
 *
 * Run: `node --test test/core.test.mjs`  (Node 22 LTS)
 * The API-client branches are exercised against a local `node:http` stub so no
 * real backend is needed.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const Core = require("../src/core.js");

// -- URL / payload helpers -------------------------------------------------

test("isWereadUrl accepts weread.qq.com https URLs", () => {
  assert.equal(Core.isWereadUrl("https://weread.qq.com/web/reader/abc123456789012345678901"), true);
  assert.equal(Core.isWereadUrl("https://weread.qq.com/web/bookDetail/abc123456789012345678901"), true);
});

test("isWereadUrl rejects non-weread and non-https URLs", () => {
  assert.equal(Core.isWereadUrl("https://evil.com/web/reader/abc123456789012345678901"), false);
  assert.equal(Core.isWereadUrl("http://weread.qq.com/web/reader/abc123456789012345678901"), false);
  assert.equal(Core.isWereadUrl(""), false);
  assert.equal(Core.isWereadUrl("not a url"), false);
});

test("parseBookId extracts the 24-char web_book_id from reader URLs", () => {
  assert.equal(
    Core.parseBookId("https://weread.qq.com/web/reader/abc123456789012345678901"),
    "abc123456789012345678901"
  );
  assert.equal(
    Core.parseBookId("https://weread.qq.com/web/reader/abc123456789012345678901?k=1#x"),
    "abc123456789012345678901"
  );
});

test("parseBookId handles bookDetail and appReader URLs", () => {
  assert.equal(
    Core.parseBookId("https://weread.qq.com/web/bookDetail/abc123456789012345678901"),
    "abc123456789012345678901"
  );
  assert.equal(
    Core.parseBookId("https://weread.qq.com/web/appReader/abc123456789012345678901"),
    "abc123456789012345678901"
  );
});

test("parseBookId returns null for non-book pages", () => {
  assert.equal(Core.parseBookId("https://weread.qq.com/"), null);
  assert.equal(Core.parseBookId("https://weread.qq.com/web/shelf"), null);
  assert.equal(Core.parseBookId("https://weread.qq.com/web/search"), null);
  assert.equal(Core.parseBookId("https://weread.qq.com/web/login"), null);
  assert.equal(Core.parseBookId("https://example.com/web/reader/abc123456789012345678901"), null);
});

test("sanitizeQuote trims and caps at 2000 chars", () => {
  assert.equal(Core.sanitizeQuote("  hello  "), "hello");
  assert.equal(Core.sanitizeQuote(""), "");
  const long = "字".repeat(3000);
  const capped = Core.sanitizeQuote(long);
  assert.equal(capped.length, Core.MAX_QUOTE_CHARS);
  assert.equal(capped.length, 2000);
});

test("isLoopbackHost recognizes loopback hosts", () => {
  assert.equal(Core.isLoopbackHost("localhost"), true);
  assert.equal(Core.isLoopbackHost("127.0.0.1"), true);
  assert.equal(Core.isLoopbackHost("::1"), true);
  assert.equal(Core.isLoopbackHost("[::1]"), true);
  assert.equal(Core.isLoopbackHost("192.168.1.10"), false);
  assert.equal(Core.isLoopbackHost("nas.local"), false);
});

test("hostPatternForUrl derives a port-less match pattern per host", () => {
  assert.equal(
    Core.hostPatternForUrl("http://192.168.1.10:8001"),
    "http://192.168.1.10/*"
  );
  assert.equal(
    Core.hostPatternForUrl("https://nas.local:8001/base"),
    "https://nas.local/*"
  );
  assert.equal(
    Core.hostPatternForUrl("http://127.0.0.1:8001"),
    "http://127.0.0.1/*"
  );
  assert.equal(Core.hostPatternForUrl("not a url"), null);
  assert.equal(Core.hostPatternForUrl("ftp://x/"), null);
  assert.equal(Core.hostPatternForUrl(""), null);
});

test("buildSelectionPayload produces the backend contract", () => {
  const payload = Core.buildSelectionPayload({
    quote: " 一段选中的文字 ",
    url: "https://weread.qq.com/web/reader/abc123456789012345678901",
    chapterTitle: " 第一章 ",
    note: "",
  });
  assert.deepEqual(payload, {
    quote: "一段选中的文字",
    book_id: "abc123456789012345678901",
    chapter_id: "",
    chapter_title: "第一章",
    note: "",
    source: "extension",
    source_url: "https://weread.qq.com/web/reader/abc123456789012345678901",
  });
});

test("buildSelectionPayload leaves book_id empty when the URL is not a book", () => {
  const payload = Core.buildSelectionPayload({
    quote: "x",
    url: "https://weread.qq.com/web/shelf",
  });
  assert.equal(payload.book_id, "");
});

// -- API client against a local stub ---------------------------------------

async function withServer(handler, fn) {
  const server = createServer((req, res) => handler(req, res));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    await fn(base);
  } finally {
    server.close();
  }
}

const json = (res, status, body) => {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
};

test("sendSelection POSTs with the device-key header and returns the body", async () => {
  await withServer(
    (req, res) => {
      let raw = "";
      req.on("data", (chunk) => (raw += chunk));
      req.on("end", () => {
        const body = JSON.parse(raw);
        assert.equal(req.method, "POST");
        assert.equal(req.url, "/api/weread/extension/selections");
        assert.equal(req.headers["x-weread-device-key"], "dev-key");
        assert.equal(body.source, "extension");
        assert.equal(body.book_id, "abc123456789012345678901");
        json(res, 200, { book_id: body.book_id, deduped: false });
      });
    },
    async (base) => {
      const result = await Core.sendSelection(
        base,
        "dev-key",
        Core.buildSelectionPayload({
          quote: "hi",
          url: "https://weread.qq.com/web/reader/abc123456789012345678901",
        })
      );
      assert.equal(result.book_id, "abc123456789012345678901");
      assert.equal(result.deduped, false);
    }
  );
});

test("sendSelection maps 401 to a thrown error with status/code", async () => {
  await withServer(
    (req, res) => json(res, 401, { detail: "weread_extension_unauthorized" }),
    async (base) => {
      await assert.rejects(
        Core.sendSelection(base, "bad", { quote: "x" }),
        (error) => {
          assert.equal(error.status, 401);
          assert.equal(error.code, null);
          assert.match(error.message, /weread_extension_unauthorized/);
          return true;
        }
      );
    }
  );
});

test("sendSelection maps 422 fix_quote details to error.code", async () => {
  await withServer(
    (req, res) =>
      json(res, 422, { detail: { code: "fix_quote", message: "quote must not be empty" } }),
    async (base) => {
      await assert.rejects(
        Core.sendSelection(base, "dev", { quote: "" }),
        (error) => {
          assert.equal(error.status, 422);
          assert.equal(error.code, "fix_quote");
          assert.equal(error.message, "quote must not be empty");
          return true;
        }
      );
    }
  );
});

test("pair exchanges a token for a device key", async () => {
  await withServer(
    (req, res) => {
      let raw = "";
      req.on("data", (chunk) => (raw += chunk));
      req.on("end", () => {
        const body = JSON.parse(raw);
        assert.equal(req.method, "POST");
        assert.equal(req.url, "/api/weread/extension/pair");
        assert.equal(body.token, "one-time");
        assert.equal(body.device_name, "My Chrome");
        json(res, 200, { ok: true, device_key: "dev-key", device_id: "wxd_x", account_id: "u1" });
      });
    },
    async (base) => {
      const result = await Core.pair(base, "one-time", "My Chrome");
      assert.equal(result.device_key, "dev-key");
      assert.equal(result.account_id, "u1");
    }
  );
});

test("checkStatus and unpair use the device-key header", async () => {
  await withServer(
    (req, res) => {
      if (req.method === "GET" && req.url === "/api/weread/extension/status") {
        assert.equal(req.headers["x-weread-device-key"], "dev-key");
        json(res, 200, { ok: true, account_id: "u1" });
        return;
      }
      if (req.method === "DELETE" && req.url === "/api/weread/extension/devices") {
        assert.equal(req.headers["x-weread-device-key"], "dev-key");
        json(res, 200, { ok: true, device_id: "wxd_x" });
        return;
      }
      json(res, 404, { detail: "not_found" });
    },
    async (base) => {
      const status = await Core.checkStatus(base, "dev-key");
      assert.equal(status.ok, true);
      assert.equal(status.account_id, "u1");
      const unpaired = await Core.unpair(base, "dev-key");
      assert.equal(unpaired.ok, true);
    }
  );
});

test("sendSelection normalizes trailing slashes on the base URL", async () => {
  await withServer(
    (req, res) => {
      assert.equal(req.url, "/api/weread/extension/selections");
      json(res, 200, { ok: true });
    },
    async (base) => {
      const result = await Core.sendSelection(`${base}/`, "dev", { quote: "x" });
      assert.equal(result.ok, true);
    }
  );
});

test("MIN_AUTO_SEND_CHARS gates copy-then-auto-send thresholds", () => {
  assert.equal(Core.MIN_AUTO_SEND_CHARS, 15);
});

test("deleteSelection DELETEs the selection with the device-key header", async () => {
  await withServer(
    (req, res) => {
      assert.equal(req.method, "DELETE");
      assert.equal(req.url, "/api/weread/extension/selections/sel_abc");
      assert.equal(req.headers["x-weread-device-key"], "dev-key");
      json(res, 200, { ok: true, selection_id: "sel_abc" });
    },
    async (base) => {
      const result = await Core.deleteSelection(base, "dev-key", "sel_abc");
      assert.equal(result.ok, true);
      assert.equal(result.selection_id, "sel_abc");
    }
  );
});

test("deleteSelection rejects a missing selection id", async () => {
  await assert.rejects(
    Core.deleteSelection("http://127.0.0.1:8001", "dev", ""),
    /missing selection_id/
  );
});

test("deleteSelection encodes the id and maps 404 to error.status", async () => {
  await withServer(
    (req, res) => json(res, 404, { detail: "selection_not_found" }),
    async (base) => {
      await assert.rejects(
        Core.deleteSelection(base, "dev", "sel/odd"),
        (error) => {
          assert.equal(error.status, 404);
          assert.match(error.message, /selection_not_found/);
          return true;
        }
      );
    }
  );
});
