// 第二包的前端邏輯守門(工單 #30 P2-1/P2-3/P2-4)。載入 static/console/app.js
// 的出貨真函式,不重打一份。
//
// 盯的是三件**改壞了也看不出來**的事:
//  1. `normDir`:workdir 對位。同一個專案在不同列上可能一個帶結尾斜線、一個
//     不帶,不正規化就會各自落在不同資料夾,而使用者看不出為什麼。
//  2. `tplApply` 的取代範圍:它只能換掉「觸發選單的那一段」,不是整個輸入框
//     —— 使用者可能已經打了前文,`/` 只是在句中另起一行叫出來的。
//  3. `exportMarkdown` 的誠實面:匯出的是**已載入的範圍**。沒有把這件事寫進
//     檔案的話,使用者會把手上這份當成完整備份。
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

// ───────────────────────── normDir(P2-1)─────────────────────────
{
  const c = vm.createContext({});
  vm.runInContext(section('function normDir(', 'function autoAssignFolders('), c);

  test('normDir:結尾斜線與大小寫都不影響對位', () => {
    // 路徑用 `/Users/you/…` 這個佔位寫法 —— tests/test_no_private_infra_leak.py
    // 擋的是 `/Users/<任何人名>` 的形狀(連外部貢獻者貼自己的除錯輸出都擋)。
    assert.equal(c.normDir('/Users/you/apps/Pocket/'), '/users/you/apps/pocket');
    assert.equal(c.normDir('/Users/you/apps/Pocket'), '/users/you/apps/pocket');
    assert.equal(c.normDir('/a///'), '/a');
  });

  test('normDir:空值不炸', () => {
    for (const v of [null, undefined, '']) assert.equal(c.normDir(v), '');
  });
}

// ───────────────────────── tplApply(P2-3)─────────────────────────
function tplHarness(value, caret) {
  const input = {
    value, selectionStart: caret, selectionEnd: caret,
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
    focus() {},
  };
  const exposed = {};
  const c = vm.createContext({
    $: () => input,
    state: {current: null},
    autosize: () => {},
    draftFor: () => ({}),
    document: {createElement: () => ({append(){}, addEventListener(){}, classList:{add(){},remove(){},toggle(){}}, setAttribute(){}})},
    foldSearchText: (x) => String(x || '').toLowerCase(),
    prefs: {templates: [], limits: {}},
    prefsReady: true,
    toast: () => {},
    __expose: (o) => Object.assign(exposed, o),
  });
  vm.runInContext(section('const PLACEHOLDER_RE =', 'function openTplManage(') +
    '\n__expose({ PLACEHOLDER_RE });', c);
  return {c, input, exposed};
}

test('tplApply:行首觸發 → 整行換成模板,游標選取第一個佔位符', () => {
  const h = tplHarness('/rev', 4);
  h.c.tplApply({id: 't1', title: 'R', body: 'review {{檔案}} 的 {{面向}}'});
  assert.equal(h.input.value, 'review {{檔案}} 的 {{面向}}');
  assert.equal(h.input.value.slice(h.input.selectionStart, h.input.selectionEnd), '{{檔案}}');
});

test('tplApply:句中另起一行觸發 → 只換那一行,前文留著', () => {
  const h = tplHarness('前面這段要留著\n/rev', '前面這段要留著\n/rev'.length);
  h.c.tplApply({id: 't1', title: 'R', body: 'review {{檔案}}'});
  assert.equal(h.input.value, '前面這段要留著\nreview {{檔案}}');
  assert.equal(h.input.value.slice(h.input.selectionStart, h.input.selectionEnd), '{{檔案}}');
});

test('tplApply:游標之後的文字不被吃掉', () => {
  const h = tplHarness('/rev 後面這段也要留著', 4);
  h.c.tplApply({id: 't1', title: 'R', body: 'review {{檔案}}'});
  assert.equal(h.input.value, 'review {{檔案}} 後面這段也要留著');
});

test('tplApply:沒有佔位符 → 游標落在模板結尾(不是選取整段)', () => {
  const h = tplHarness('/x', 2);
  h.c.tplApply({id: 't1', title: 'X', body: '沒有變數的模板'});
  assert.equal(h.input.selectionStart, '沒有變數的模板'.length);
  assert.equal(h.input.selectionStart, h.input.selectionEnd);
});

test('tplNextPlaceholder:從游標之後找下一個,找不到回 false', () => {
  const h = tplHarness('a {{一}} b {{二}} c', 0);
  assert.equal(h.c.tplNextPlaceholder(), true);
  assert.equal(h.input.value.slice(h.input.selectionStart, h.input.selectionEnd), '{{一}}');
  assert.equal(h.c.tplNextPlaceholder(), true);
  assert.equal(h.input.value.slice(h.input.selectionStart, h.input.selectionEnd), '{{二}}');
  assert.equal(h.c.tplNextPlaceholder(), false, 'Tab 要能跳出輸入框,不准永遠吃掉');
});

test('PLACEHOLDER_RE:不跨行、不吃巢狀括號', () => {
  const re = () => new RegExp(tplHarness('', 0).exposed.PLACEHOLDER_RE.source);
  assert.match('{{ok}}', re());
  assert.doesNotMatch('{{跨\n行}}', re());
  assert.doesNotMatch('{{}}', re(), '空佔位符沒有意義');
});

// ───────────────────────── exportMarkdown(P2-4)─────────────────────────
function exportHarness(cards, olderCursor) {
  const clicked = {name: null, parts: null};
  const c = vm.createContext({
    orderedCards: () => cards,
    cardText: (x) => x.body?.text || '',
    activityTime: (v) => (typeof v === 'number' ? v * 1000 : 0),
    olderCursor,
    state: {current: 'cc2:main', host: 'mac-studio'},
    toast: () => {},
    URL: {createObjectURL: () => 'blob:x', revokeObjectURL: () => {}},
    Blob: function (parts) { clicked.parts = parts; },
    setTimeout: () => {},
    document: {
      createElement: () => ({
        set download(v) { clicked.name = v; }, get download() { return clicked.name; },
        href: '', click() {}, remove() {},
      }),
      body: {appendChild() {}},
    },
  });
  // clipText 是同檔的出貨 helper(code-point 安全的截斷)—— 帶真的那份進來,
  // 檔名那條測試才驗得到真東西,不是驗一個替身。
  vm.runInContext(section('function clipText(', 'function esc(s)'), c);
  vm.runInContext(section('function exportMarkdown(', '// ───────────────────────── P1:深連結'), c);
  return {c, clicked};
}

const CARDS = [
  {id: 'c1', role: 'user', ts: 1, body: {text: '請改 bridge.py'}},
  {id: 'c2', role: 'assistant', ts: 2, body: {text: '改好了'}},
];

test('匯出:角色標記與內容都在', () => {
  const h = exportHarness(CARDS, null);
  h.c.exportMarkdown({title: 'Pocket-Main'});
  const md = h.clicked.parts[0];
  assert.match(md, /^# Pocket-Main/);
  assert.match(md, /## 我/);
  assert.match(md, /## Pocket-Main/);
  assert.match(md, /請改 bridge\.py/);
  assert.match(md, /改好了/);
});

test('匯出:還有更早的訊息沒載入時必須講明白', () => {
  const h = exportHarness(CARDS, 'cursor-abc');
  h.c.exportMarkdown({title: 'X'});
  const md = h.clicked.parts[0];
  assert.match(md, /更早的訊息還沒載入/,
    '不講的話使用者會把這份當成完整備份');
  assert.match(md, /已載入的 2 則訊息/);
});

test('匯出:已到開頭時說已到開頭', () => {
  const h = exportHarness(CARDS, null);
  h.c.exportMarkdown({title: 'X'});
  assert.match(h.clicked.parts[0], /已到對話開頭/);
});

test('匯出:沒有文字內容的卡不留空白(明說它是附件/視覺卡)', () => {
  const h = exportHarness([{id: 'c1', role: 'user', ts: 1, body: {}}], null);
  h.c.exportMarkdown({title: 'X'});
  assert.match(h.clicked.parts[0], /沒有可匯出的文字內容/);
});

test('匯出:空對話不產生檔案', () => {
  const h = exportHarness([], null);
  h.c.exportMarkdown({title: 'X'});
  assert.equal(h.clicked.parts, null);
});

test('匯出:檔名保留中文、去掉會惹事的字元', () => {
  const h = exportHarness(CARDS, null);
  h.c.exportMarkdown({title: '潘天晴/../etc 的 筆記'});
  assert.ok(!h.clicked.name.includes('/'), h.clicked.name);
  assert.ok(!h.clicked.name.includes('..'), h.clicked.name);
  assert.match(h.clicked.name, /潘天晴/);
  assert.match(h.clicked.name, /\.md$/);
});

test('匯出:檔名裡的 emoji 不會被切成半個', () => {
  const h = exportHarness(CARDS, null);
  h.c.exportMarkdown({title: '🐙'.repeat(80)});
  assert.ok(!h.clicked.name.includes('\ufffd'), h.clicked.name);
  assert.ok(!h.clicked.name.includes('…'), '檔名不該帶省略號:' + h.clicked.name);
});
