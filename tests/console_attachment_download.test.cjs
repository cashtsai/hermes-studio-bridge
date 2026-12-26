const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/console/app.js"), "utf8");
const start = source.indexOf("function attachmentRequestUrl(");
const end = source.indexOf("async function copyText(", start);
assert.ok(start > 0 && end > start);
const mid = "med_" + "a".repeat(32);
const original = "/app/v2/artifacts/" + mid;

function setup() {
  const requests = [], downloads = [], errors = [];
  const ctx = vm.createContext({
    state: { current: "codex:hello world" },
    borrowed: () => true,
    api: async (url, options) => {
      requests.push({ url, options });
      return { ok: true, blob: async () => Buffer.from("zip") };
    },
    URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
    document: {
      body: { append: () => {} },
      createElement: () => ({ click() { downloads.push(this.download); }, remove() {} }),
    },
    setTimeout: (fn) => fn(),
    toast: (message) => errors.push(message),
  });
  vm.runInContext(source.slice(start, end), ctx);
  return { ctx, requests, downloads, errors };
}

test("borrowed downloads and images use a session-scoped endpoint", async () => {
  const { ctx, requests, downloads } = setup();
  await ctx.downloadAttachment(original, "campaign.zip");
  await ctx.mediaBlobUrl(original);
  assert.equal(requests.length, 2);
  for (const req of requests) {
    assert.equal(req.url, "/app/v2/sessions/codex%3Ahello%20world/attachments?media_id=" + mid);
    assert.equal(req.options.cache, "no-store");
  }
  assert.deepEqual(downloads, ["campaign.zip"]);
});

test("downloads revalidate access even after image cache is warm", async () => {
  const { ctx, requests } = setup();
  await ctx.mediaBlobUrl(original);
  await ctx.mediaBlobUrl(original);
  await ctx.downloadAttachment(original, "campaign.zip");
  await ctx.downloadAttachment(original, "campaign.zip");
  assert.equal(requests.length, 3);
});

test("image cache cannot carry a grant across sessions", async () => {
  const { ctx, requests } = setup();
  await ctx.mediaBlobUrl(original);
  ctx.state.current = "codex:other";
  await ctx.mediaBlobUrl(original);
  assert.equal(requests.length, 2);
  assert.match(requests[1].url, /codex%3Aother/);
});

test("untrusted URL and missing session never send a request", async () => {
  const { ctx, requests } = setup();
  for (const bad of ["https://evil.test/file", "//evil.test/file", original + "/../../file", original + "?token=x"]) {
    await ctx.downloadAttachment(bad, "x");
  }
  ctx.state.current = null;
  await ctx.downloadAttachment(original, "x");
  assert.equal(requests.length, 0);
});

test("local clients retain existing artifact endpoint", () => {
  const { ctx } = setup();
  ctx.borrowed = () => false;
  assert.equal(ctx.attachmentRequestUrl(original), original);
});

test("denied response does not create a download", async () => {
  const { ctx, downloads, errors } = setup();
  ctx.api = async () => ({ ok: false, status: 403 });
  await ctx.downloadAttachment(original, "campaign.zip");
  assert.equal(downloads.length, 0);
  assert.match(errors[0], /403/);
});
