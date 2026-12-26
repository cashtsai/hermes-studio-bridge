// 卡片流裡的放行卡(2026-12-26)。跑的是**出貨的那份 transcript.js / app.js**
// (vm 抽段執行,不重寫一份),所以測試不會跟實作漂開。
//
// 病徵:機主在 POCKET CONSOLE 上看到 CX 的「🔐 cua_repl 需要你的確認」,
// 但沒有任何可以按的鍵,只能回手機 App 點。bridge 的 approval 卡 body 本來
// 就帶 options,手機版照著畫按鈕;console 這邊沒有 approval 分支,一路掉到
// cardText → 只吐 fallback_text,選項被靜默丟掉。
//
// 釘住的四件事:
//   1. 有選項就要有鍵,而且 identity(approval_id / 題號)全部寫在卡片上 ——
//      不向 `/app/v2/sessions` 借,那條路斷掉正是這顆鍵存在的理由。
//   2. 已決的卡不准還留著能按的鍵(別的端答掉 → 這裡按下去只會吃 409)。
//   3. 複選題不在卡片上成交(單鍵即送會把使用者勾的其他項 toggle 掉),
//      要**明講**去哪裡答,不是畫一顆會答錯的鍵。
//   4. 標題/選項是資料不是 HTML。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function read(name) {
  return fs.readFileSync(path.join(__dirname, "../static/console", name), "utf8");
}
function section(source, start, end, label) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `source section: ${label}`);
  return source.slice(a, b);
}

const app = read("app.js");
const transcript = read("transcript.js");
const ctx = vm.createContext({
  // 卡片渲染只讀這兩顆外部狀態:誰已經被答掉了、現在有沒有決定在途。
  resolvedApprovals: new Set(),
  deciding: new Set(),
  state: { current: "codex:t-9" },
});
// 依賴的樣式/標籤函式取自出貨的 app.js,不在測試裡複製一份語意。
vm.runInContext(section(app, "const APPROVAL_ICON =", "const APPROVAL_MAX_OPTS", "icons"), ctx);
vm.runInContext(section(app, "function approvalOptionLabel(", "// 複選的勾選狀態", "labels"), ctx);
vm.runInContext(section(app, "function esc(s)", "function toast(", "esc"), ctx);
vm.runInContext(section(transcript, "const APPROVAL_CARD_DONE =",
                        "// 一張步驟卡", "approvalCardHtml"), ctx);

const QUESTION = {
  id: "card-cx-appr-codex-abc", kind: "approval", final: false,
  body: {
    approval_id: "codex-abc", kind: "question", q_index: 0, q_total: 1,
    title: "cua_repl 需要你的確認", detail: "允許執行?",
    options: [{ key: "approve", label: "允許", style: "primary" },
              { key: "deny", label: "拒絕", style: "danger" }],
    fallback_text: "🔐 cua_repl 需要你的確認",
  },
};

test("有選項就畫得出鍵,且 identity 寫在卡片上", () => {
  const html = ctx.approvalCardHtml(QUESTION);
  assert.match(html, /data-approval="codex-abc"/);
  assert.match(html, /data-qindex="0"/);
  assert.match(html, /data-approve-key="approve"/);
  assert.match(html, /data-approve-key="deny"/);
  assert.match(html, /允許/);
  assert.match(html, /拒絕/);
  // 拒絕鍵要**一眼認得出來**(ap-danger),不能跟允許只差一點色溫。
  assert.match(html, /class="ap-btn ap-no ap-danger" data-approve-key="deny"/);
});

test("detail 要顯示 —— 不顯示就是盲簽", () => {
  assert.match(ctx.approvalCardHtml(QUESTION), /<pre class="ap-detail">允許執行\?<\/pre>/);
});

test("題號只有多題才畫", () => {
  assert.doesNotMatch(ctx.approvalCardHtml(QUESTION), /題<\/span>/);
  const multi = { ...QUESTION, body: { ...QUESTION.body, q_index: 1, q_total: 3 } };
  assert.match(ctx.approvalCardHtml(multi), /第 2\/3 題/);
});

test("已決的卡沒有鍵(bridge 送 options:[] + resolved)", () => {
  const done = { ...QUESTION, body: { ...QUESTION.body, options: [], resolved: "approved" } };
  const html = ctx.approvalCardHtml(done);
  assert.doesNotMatch(html, /data-approve-key/);
  assert.match(html, /已允許/);
});

test("別的端先答掉 → 這裡也不准再留鍵", () => {
  ctx.resolvedApprovals.add("codex-abc");
  try {
    assert.doesNotMatch(ctx.approvalCardHtml(QUESTION), /data-approve-key/);
  } finally {
    ctx.resolvedApprovals.delete("codex-abc");
  }
});

test("決定在途時整排停用,連點不會送出兩個決定", () => {
  ctx.deciding.add("codex:t-9");
  try {
    assert.match(ctx.approvalCardHtml(QUESTION), /<button type="button" disabled/);
  } finally {
    ctx.deciding.delete("codex:t-9");
  }
});

test("複選題不在卡片上成交,但要講清楚去哪裡答", () => {
  const multi = { ...QUESTION, body: { ...QUESTION.body, multiselect: true } };
  const html = ctx.approvalCardHtml(multi);
  assert.doesNotMatch(html, /data-approve-key/);
  assert.match(html, /複選/);
});

test("沒有選項的核准不假裝有鍵", () => {
  const bare = { ...QUESTION, body: { ...QUESTION.body, options: [] } };
  const html = ctx.approvalCardHtml(bare);
  assert.doesNotMatch(html, /data-approve-key/);
  assert.match(html, /App 作答/);
});

test("標題與選項是資料,不是 HTML", () => {
  const evil = {
    ...QUESTION,
    body: {
      ...QUESTION.body,
      title: '<img src=x onerror="alert(1)">',
      detail: "<script>bad()</script>",
      options: [{ key: '"><b>k', label: "<i>點我</i>", style: "primary" }],
    },
  };
  const html = ctx.approvalCardHtml(evil);
  assert.doesNotMatch(html, /<img /);
  assert.doesNotMatch(html, /<script>/);
  assert.doesNotMatch(html, /<i>/);
  assert.match(html, /&lt;img /);
});
