// 左側工作階段清單的「次序與篩選」四處邏輯不一致（機主 2026-12-31 回報
// 「工作階段列表的工作邏輯還是有點奇怪」，2027-01-01 修）。
//
// 跑的是出貨的那份 app.js 本體（vm 載入原始碼區段），不是複製一份邏輯來測 ——
// 複製一份就只是在測那份複製品。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/console/app.js'), 'utf8');

function section(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `source section: ${start}`);
  return source.slice(a, b);
}

// 與 console_delivery_sort 同一個載入手法（同一段原始碼，同樣的替身）。
// `doc` 有給的話就放進去當 document —— 只有「焦點」那條路徑需要它。
function listCtx(doc) {
  const ctx = {
    actionable: s => s.status === 'awaiting',
    activityTime: n => Number(n) || 0,
    listActivity: new Map(),
    state: {listFilter: 'all', listQuery: ''},
    sessionUnread: () => false,
    workMatches: () => true,
  };
  if (doc) ctx.document = doc;
  const c = vm.createContext(ctx);
  vm.runInContext(section('function sessionRank(', 'function renderSessions('), c);
  // `function` 宣告會掛到 context 物件上，`const` / `let` 不會（它們進的是
  // 共用的 global lexical environment）。要斷言資料結構就得自己橋出來。
  vm.runInContext(
    'globalThis.freshOrder = freshOrder;' +
    'globalThis.sessionOrder = sessionOrder;' +
    'globalThis.PROVIDER_NAV = PROVIDER_NAV;' +
    'globalThis.PROVIDER_ORDER = PROVIDER_ORDER;', c);
  return c;
}
const row = (id, status, last_event_at = 0) => ({id, status, last_event_at});

// 正式路徑（renderSessions）算 ranks 的方式,測試要照同一套算,否則測的是
// 另一條路徑。
const ranksFor = (c, rows, now) => new Map(rows.map(s => [s.id, c.stickyRank(s, now)]));

// ── ④ 排序與篩選必須看同一份緊急度 ────────────────────────────────
// 以前篩選用生的 sessionRank、排序用帶 15 秒遲滯的 stickyRank。後果:開著
// 「需要我」時,剛降級的那列**位置還在上面、人卻已經被濾掉**,消失的時機
// 跟看起來該消失的時機差 15 秒。
test('需要我：剛降級的列在遲滯期內，排序與篩選的判定一致（不會位置還在卻被濾掉）', () => {
  const c = listCtx();
  c.state.listFilter = 'attn';
  const s = row('a', 'awaiting');           // rank 0 = 需要我
  assert.equal(c.stickyRank(s, 0), 0);

  const demoted = row('a', 'idle');         // 真實狀態已降級
  // 生的判定說「不是 0」—— 這就是舊篩選看到的東西。
  assert.notEqual(c.sessionRank(demoted), 0);
  // 但排序用的（遲滯中）仍然是 0。
  const ranks = ranksFor(c, [demoted], 5000);
  assert.equal(ranks.get('a'), 0);
  // 關鍵斷言:篩選吃的是同一份 → 還看得到，與它的位置一致。
  assert.equal(c.sessionVisible(demoted, ranks), true);

  // 遲滯過了，兩者必須「一起」改變，不是差 15 秒。
  const after = ranksFor(c, [demoted], 20000);
  assert.equal(after.get('a'), 2);
  assert.equal(c.sessionVisible(demoted, after), false);
});

test('需要我：本來就不緊急的列照樣濾掉（上一條不是把篩選整個放行）', () => {
  const c = listCtx();
  c.state.listFilter = 'attn';
  const s = row('calm', 'idle');
  const ranks = ranksFor(c, [s], 0);
  assert.equal(c.sessionVisible(s, ranks), false);
});

// ── ① 次序新鮮度：不在游標底下重排，而不是永遠不重排 ──────────────
test('收到新活動後，沒人在操作清單時次序會更新（修好「永遠停在開頁當下」）', () => {
  const c = listCtx();
  const items = [row('old', 'idle', 5), row('fresh', 'idle', 1)];
  const r0 = ranksFor(c, items, 0);
  assert.deepEqual(Array.from(c.sortSessions(items, 0, r0), s => s.id), ['old', 'fresh']);

  // 伺服器回報 fresh 剛有新活動（loadSessions 會寫進 freshOrder）。
  c.freshOrder.set('fresh', 99);
  const idle = {matches: () => false, contains: () => false};
  assert.equal(c.commitOrderIfIdle(idle), true, '沒人操作 → 應該要套用');
  assert.deepEqual(Array.from(c.sortSessions(items, 1000, r0), s => s.id), ['fresh', 'old']);
});

test('游標停在清單上時不重排 —— 2026-11-13「執行中跑上去又跑下來」的保護沒被拆掉', () => {
  // 清單元素回報 :hover 命中。
  const hovered = {matches: sel => sel === ':hover', contains: () => false};
  const c = listCtx();
  const items = [row('old', 'idle', 5), row('fresh', 'idle', 1)];
  const r0 = ranksFor(c, items, 0);
  c.sortSessions(items, 0, r0);

  c.freshOrder.set('fresh', 99);
  assert.equal(c.listInteracting(hovered), true);
  assert.equal(c.commitOrderIfIdle(hovered), false, '手在清單上 → 不准動');
  assert.deepEqual(Array.from(c.sortSessions(items, 1000, r0), s => s.id), ['old', 'fresh'],
    '游標在上面時列不該被抽走');
});

test('焦點在清單內也算正在操作（鍵盤操作的人不該被抽走）', () => {
  const focused = {matches: () => false, contains: el => el === 'the-row'};
  const c = listCtx({activeElement: 'the-row'});
  assert.equal(c.listInteracting(focused), true);
  c.freshOrder.set('x', 1);
  assert.equal(c.commitOrderIfIdle(focused), false);
});

test('清單元素不存在時不當成「正在操作」（否則次序會永遠凍住）', () => {
  const c = listCtx();
  assert.equal(c.listInteracting(null), false);
  assert.equal(c.listInteracting(undefined), false);
});

test('沒有變動時 commit 回傳 false（避免白重畫一次清單）', () => {
  const c = listCtx();
  const idle = {matches: () => false, contains: () => false};
  const items = [row('a', 'idle', 7)];
  c.sortSessions(items, 0, ranksFor(c, items, 0));
  c.freshOrder.set('a', 7);                    // 與已套用的值相同
  assert.equal(c.commitOrderIfIdle(idle), false);
});

// ── ②③ 群組順序必須固定，且與有沒有在篩選無關 ────────────────────
test('群組順序照固定表，不跟資料到達順序走（修 ③：第五個以後的工具會飄）', () => {
  const c = listCtx();
  // 故意用亂序插入，模擬 API 回傳順序變動。
  const byProv = new Map([['grok', []], ['codex', []], ['hermes', []],
                          ['openclaw', []], ['gemini', []], ['claude_code', []],
                          ['opencode', []]]);
  assert.deepEqual(Array.from(c.orderProviderGroups(byProv).keys()),
    ['hermes', 'claude_code', 'codex', 'gemini', 'openclaw', 'grok', 'opencode']);
});

test('有篩選時（沒有預置四個常駐工具）群組順序仍然一樣（修 ②：一按篩選整排洗牌）', () => {
  const c = listCtx();
  // 篩選路徑不預置，只有命中的群組 —— 相對順序必須與未篩選時一致。
  const filtered = new Map([['codex', []], ['hermes', []]]);
  assert.deepEqual(Array.from(c.orderProviderGroups(filtered).keys()),
    ['hermes', 'codex']);
});

test('表外的未知來源排到最後並按名字排序（次序完全確定，不留飄動空間）', () => {
  const c = listCtx();
  const byProv = new Map([['zzz_unknown', []], ['codex', []], ['aaa_unknown', []]]);
  assert.deepEqual(Array.from(c.orderProviderGroups(byProv).keys()),
    ['codex', 'aaa_unknown', 'zzz_unknown']);
});

// ── 「剛完成」層：對齊 App 的 InboxDoneTracker ─────────────────────
// 機主 2027-01-02：「執行中的時候會跑到最上面，結果執行完的時候他的排序會跑到
// 原本的地方」。App（SettleLifecycle.swift）的語意是「進行中 → 閒置 = 剛完成，
// 浮回一般層頂部帶完成標記」。
test('執行完不會掉回原本的位置，而是排在同一層的前面（對齊 App）', () => {
  const c = listCtx();
  // 兩條 idle，old 的活動時間比較新 → 平常 old 在前。
  const old_ = row('old', 'idle', 9);
  const ran = row('ran', 'idle', 1);
  const base = ranksFor(c, [old_, ran], 0);
  assert.deepEqual(Array.from(c.sortSessions([old_, ran], 0, base, new Set()), s => s.id),
    ['old', 'ran'], '前提:沒有完成標記時 ran 排在後面');

  // ran 跑過一輪（busy → idle）。
  c.updateDoneTracker(new Set(['ran']), 1000);
  const done = c.updateDoneTracker(new Set(), 2000);
  assert.deepEqual(Array.from(done), ['ran']);

  assert.deepEqual(Array.from(c.sortSessions([old_, ran], 2000, base, done), s => s.id),
    ['ran', 'old'], '剛完成的要排到同層前面，不是掉回原位');
});

test('「剛完成」不會蓋過真正在等你的（它只在同一層內生效）', () => {
  const c = listCtx();
  const waiting = row('waiting', 'awaiting');     // rank 0 = 需要你
  const ran = row('ran', 'idle', 1);              // rank 2
  const ranks = ranksFor(c, [waiting, ran], 0);
  c.updateDoneTracker(new Set(['ran']), 1000);
  const done = c.updateDoneTracker(new Set(), 2000);
  assert.deepEqual(Array.from(c.sortSessions([ran, waiting], 2000, ranks, done), s => s.id),
    ['waiting', 'ran'], '需要你永遠在剛完成之前');
});

test('完成標記 10 分鐘後自己過期（不會永遠掛在那裡）', () => {
  const c = listCtx();
  c.updateDoneTracker(new Set(['a']), 0);
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(), 1000)), ['a']);
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(), 1000 + 599999)), ['a']);
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(), 1000 + 600000)), [],
    '到 10 分鐘就過期');
});

test('打開該對話就清掉完成標記（同 App 的 markSeen）', () => {
  const c = listCtx();
  c.updateDoneTracker(new Set(['a']), 0);
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(), 1000)), ['a']);
  c.markDoneSeen('a');
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(), 2000)), []);
});

test('一直在跑的不算剛完成（只有 busy→idle 的那一刻才算）', () => {
  const c = listCtx();
  c.updateDoneTracker(new Set(['a']), 0);
  assert.deepEqual(Array.from(c.updateDoneTracker(new Set(['a']), 1000)), [],
    '還在跑 → 不該有完成標記');
});

test('固定表涵蓋 PROVIDER_NAV 的每一個來源（新增 provider 時不會悄悄變成「未知」墊底）', () => {
  const c = listCtx();
  for (const key of Object.keys(c.PROVIDER_NAV)) {
    assert.notEqual(c.providerSortKey(key), c.PROVIDER_ORDER.length,
      `PROVIDER_ORDER 漏了 ${key} —— 它會被當未知來源丟到最後`);
  }
});
