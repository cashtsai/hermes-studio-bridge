// console 的「本機佇列」：忙碌時押在這一端，看得見、取消得掉。
//
// 機主 2027-01-02 回報：「排入佇列都不知道啥時才會真的排進去，然後正在佇列的
// 訊息也看不見」。以前 console 只有一種行為 —— POST 出去、bridge 回 `queued`，
// 訊息已經在主機手上：看不見，也取消不掉。App 的 CC / CX 走的是另一條路
// （StudioSendLedger 的 `.queuedLocal`），這批測試釘的就是那條路被搬過來之後的
// 契約。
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

// localStorage 替身。`store` 可以共用，用來測「重新整理之後押件還在」。
function fakeStorage(store = new Map(), opts = {}) {
  return {
    store,
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => {
      if (opts.full) throw new Error('QuotaExceededError');
      store.set(k, String(v));
    },
    removeItem: (k) => { store.delete(k); },
  };
}

function queueCtx(storage = fakeStorage(), stateOverride = {}) {
  const ctx = {
    localStorage: storage,
    state: Object.assign({current: 's1', busy: false, phase: 'idle', statusMeta: {}},
                         stateOverride),
  };
  const c = vm.createContext(ctx);
  vm.runInContext(section('const QUEUE_KEY =', 'function renderQueue('), c);
  // `function` 宣告會掛到 context 物件上，`const` / `let` 不會（它們進的是
  // 共用的 global lexical environment）。要斷言資料結構就得自己橋出來。
  vm.runInContext(
    'globalThis.holdQueues = holdQueues;' +
    'globalThis.QUEUE_MAX = QUEUE_MAX;' +
    'globalThis.QUEUE_KEY = QUEUE_KEY;' +
    'globalThis.QUEUE_TEXT_MAX = QUEUE_TEXT_MAX;', c);
  return c;
}
const item = (cid, content) => ({cid, content, at: 0});

// ── 押不押得住 ───────────────────────────────────────────────────
// 「什麼時候押」這條判斷要跟畫面上的忙碌狀態同一份，否則又會變成「看起來在忙
// 但其實直送」那種對不起來的體感。
test('忙碌中：押在本機（這才有取消的餘地）', () => {
  const c = queueCtx(fakeStorage(), {busy: true});
  assert.equal(c.shouldHold('s1', false), true);
});

test('閒置中：不押，直送（押了反而多一段沒必要的延遲）', () => {
  const c = queueCtx(fakeStorage(), {busy: false, phase: 'idle'});
  assert.equal(c.shouldHold('s1', false), false);
});

test('主機已排隊（phase=queued）：也押 —— 對使用者是同一件事', () => {
  const c = queueCtx(fakeStorage(), {busy: false, phase: 'queued'});
  assert.equal(c.shouldHold('s1', false), true);
});

test('帶附件：不押。附件是 data URL（單檔可到 8MB），押著就得進 localStorage', () => {
  const c = queueCtx(fakeStorage(), {busy: true});
  assert.equal(c.shouldHold('s1', true), false);
});

test('被別人佔用（locked）：不押，維持既有的鎖定語意', () => {
  const c = queueCtx(fakeStorage(), {busy: true, statusMeta: {locked: true}});
  assert.equal(c.shouldHold('s1', false), false);
});

test('不是當前這條：不押 —— 別條的忙碌狀態這裡看不到，押了就放不出去', () => {
  const c = queueCtx(fakeStorage(), {busy: true});
  assert.equal(c.shouldHold('s2', false), false);
});

// ── 看得見、取消得掉 ─────────────────────────────────────────────
test('押件依入列順序排好（畫面列出來的就是會送出去的順序）', () => {
  const c = queueCtx();
  c.holdMessage('s1', item('a', '第一則'));
  c.holdMessage('s1', item('b', '第二則'));
  c.holdMessage('s1', item('c', '第三則'));
  // Array.from 是為了把 vm realm 的陣列搬回這一邊 —— 跨 realm 的 Array 原型
  // 不同，deepStrictEqual 會因為「結構一樣但不是同一個 Array」而紅。
  assert.deepEqual(Array.from(c.queueFor('s1'), x => x.content), ['第一則', '第二則', '第三則']);
  assert.equal(c.queueDepth('s1'), 3);
});

test('取消單則：只拿掉那一則，其餘順序不變', () => {
  const c = queueCtx();
  ['a', 'b', 'c'].forEach((k, i) => c.holdMessage('s1', item(k, '第' + i)));
  assert.equal(c.cancelQueued('s1', 'b'), 1);
  assert.deepEqual(Array.from(c.queueFor('s1'), x => x.cid), ['a', 'c']);
});

test('取消不存在的 cid：回 0，呼叫端才不會謊報「已取消」', () => {
  const c = queueCtx();
  c.holdMessage('s1', item('a', 'x'));
  assert.equal(c.cancelQueued('s1', 'nope'), 0);
  assert.equal(c.queueDepth('s1'), 1);
});

test('全部取消：回實際則數並清空', () => {
  const c = queueCtx();
  ['a', 'b'].forEach(k => c.holdMessage('s1', item(k, k)));
  assert.equal(c.cancelQueued('s1'), 2);
  assert.equal(c.queueDepth('s1'), 0);
});

test('取消只動那一條 session，不會波及別條', () => {
  const c = queueCtx();
  c.holdMessage('s1', item('a', 'x'));
  c.holdMessage('s2', item('b', 'y'));
  c.cancelQueued('s1');
  assert.equal(c.queueDepth('s1'), 0);
  assert.equal(c.queueDepth('s2'), 1);
});

test('放行是先進先出（順序顛倒過就等於把話講反）', () => {
  const c = queueCtx();
  ['a', 'b'].forEach(k => c.holdMessage('s1', item(k, k)));
  assert.equal(c.takeNextQueued('s1').cid, 'a');
  assert.equal(c.takeNextQueued('s1').cid, 'b');
  assert.equal(c.takeNextQueued('s1'), null);
});

// ── 押不住的時候要講出來 ─────────────────────────────────────────
// 回 false 是契約的一部分：呼叫端靠它退回「直送主機佇列」並出提示。靜默吃掉
// 使用者打的字，正是這次要修掉的那個坑的近親。
test('到上限：holdMessage 回 false（呼叫端才能退回直送，不會靜默吃掉）', () => {
  const c = queueCtx();
  for (let i = 0; i < c.QUEUE_MAX; i++) assert.equal(c.holdMessage('s1', item('k' + i, 'x')), true);
  assert.equal(c.holdMessage('s1', item('overflow', 'x')), false);
  assert.equal(c.queueDepth('s1'), c.QUEUE_MAX);
});

test('單則太長：不押（localStorage 配額），一樣回 false', () => {
  const c = queueCtx();
  assert.equal(c.holdMessage('s1', item('a', 'x'.repeat(c.QUEUE_TEXT_MAX + 1))), false);
  assert.equal(c.queueDepth('s1'), 0);
});

// ── 持久化 ───────────────────────────────────────────────────────
test('重新整理之後押件還在（打好的字不該因為重整就人間蒸發）', () => {
  const store = new Map();
  const c1 = queueCtx(fakeStorage(store));
  c1.holdMessage('s1', item('a', '還沒送的那則'));
  assert.ok(store.get('pocket-console-queue'));

  const c2 = queueCtx(fakeStorage(store));     // 模擬重新載入
  assert.deepEqual(Array.from(c2.queueFor('s1'), x => x.content), ['還沒送的那則']);
});

test('清空到零則時把 key 移掉，不留空殼', () => {
  const store = new Map();
  const c = queueCtx(fakeStorage(store));
  c.holdMessage('s1', item('a', 'x'));
  c.cancelQueued('s1');
  assert.equal(store.has('pocket-console-queue'), false);
});

test('壞掉的快取 = 沒有佇列，不會讓 console 開不起來', () => {
  const store = new Map([['pocket-console-queue', '{這不是 JSON']]);
  const c = queueCtx(fakeStorage(store));
  assert.equal(c.queueDepth('s1'), 0);
});

test('快取裡混進不合格的項（缺 cid / content）會被濾掉，不會變成送不出去的幽靈', () => {
  const store = new Map([['pocket-console-queue',
    JSON.stringify({s1: [{cid: 'a', content: '好的'}, {cid: 'b'}, {content: '沒有 cid'}, null]})]]);
  const c = queueCtx(fakeStorage(store));
  assert.deepEqual(Array.from(c.queueFor('s1'), x => x.cid), ['a']);
});

test('localStorage 寫不進去（配額滿／隱私模式）：押件仍在記憶體，功能照舊', () => {
  const c = queueCtx(fakeStorage(new Map(), {full: true}));
  assert.equal(c.holdMessage('s1', item('a', 'x')), true);
  assert.equal(c.queueDepth('s1'), 1);
});

// ── 人話 ─────────────────────────────────────────────────────────
// 機主的原話是「不知道啥時才會真的排進去」，所以這句話必須回答「什麼時候送」，
// 光說「排隊中」等於沒回答。
test('佇列文案回答「什麼時候送出去」，不是只說有東西在排', () => {
  assert.match(queueCtx().queueLabel(1), /執行完/);
  assert.match(queueCtx().queueLabel(3), /執行完/);
});

test('佇列文案帶得出則數，單數複數不同句', () => {
  const c = queueCtx();
  assert.match(c.queueLabel(3), /3 則/);
  assert.notEqual(c.queueLabel(1), c.queueLabel(3));
});

test('空佇列沒有文案（不該有一條空的提示列賴在輸入框上面）', () => {
  assert.equal(queueCtx().queueLabel(0), '');
});
