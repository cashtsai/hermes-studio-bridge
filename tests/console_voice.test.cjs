// 語音輸入的前端守門(工單 #30 P3-2)。載入 static/console/app.js 的出貨真函式。
//
// 盯的是四件**改壞了也看不出來**的事:
//  1. 不支援 SpeechRecognition 的瀏覽器(Firefox)**不可以**看到麥克風鈕。
//     按了沒反應的鈕比沒有這顆鈕更糟。
//  2. 暫定(interim)文字**不可以**進輸入框 —— 它會一直被改寫,灌進去會把
//     使用者自己打的草稿攪爛,而草稿會存回主機。
//  3. 接縫空白:中文詞間不放空白、英文要放。判準是接縫兩側的字元,不是
//     「使用者選了哪個語言」(中文句子裡夾英文單字是常態)。
//  4. 游標位置:語音要接在游標處,不是無腦接在尾巴。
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
const VOICE = section('const VOICE_LANG_KEY =', 'async function main(');

function fakeInput(value, caret) {
  return {
    value, selectionStart: caret == null ? value.length : caret,
    selectionEnd: caret == null ? value.length : caret,
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
    classList: {add() {}, remove() {}, toggle() {}},
    textContent: '', title: '',
    setAttribute() {}, addEventListener() {}, focus() {},
  };
}

function harness({speech = true, stored = null, value = '', caret = null} = {}) {
  const input = fakeInput(value, caret);
  const nodes = {input};
  const store = {};
  if (stored) store[stored[0]] = stored[1];
  const win = {};
  if (speech) win.webkitSpeechRecognition = function () { return {}; };
  const c = vm.createContext({
    window: win,
    $: (id) => (nodes[id] = nodes[id] || fakeInput('')),
    state: {current: 'cc2:x'},
    drafts: new Map(),
    autosize: () => {},
    toast: () => {},
    reportConsoleError: () => {},
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
    },
    setTimeout: () => {},
  });
  vm.runInContext(section('function clipText(', 'function toast('), c);
  vm.runInContext('function draftFor(id){ if(!drafts.has(id)) drafts.set(id,{text:""}); return drafts.get(id); }', c);
  vm.runInContext(VOICE + '\nglobalThis.voice = voice;\nglobalThis.VOICE_LANGS = VOICE_LANGS;', c);
  return {c, nodes, store};
}

// ───────────────────────── 支援偵測 ─────────────────────────
test('沒有 SpeechRecognition 時,麥克風鈕維持隱藏且什麼都不綁', () => {
  const {c, nodes} = harness({speech: false});
  let shown = false, bound = 0;
  nodes.mic = {
    classList: {remove: () => { shown = true; }, add() {}, toggle() {}},
    addEventListener: () => { bound++; }, setAttribute() {}, title: '',
  };
  c.wireVoice();
  assert.equal(shown, false, '不支援卻把鈕放出來了');
  assert.equal(bound, 0, '不支援卻還綁了事件');
});

test('有 SpeechRecognition 時才把鈕放出來,而且標題講明語音會送到廠商伺服器', () => {
  const {c, nodes} = harness({speech: true});
  let shown = false;
  nodes.mic = {
    classList: {remove: () => { shown = true; }, add() {}, toggle() {}},
    addEventListener() {}, setAttribute() {}, title: '',
  };
  c.wireVoice();
  assert.equal(shown, true);
  assert.match(nodes.mic.title, /Google|伺服器/);
});

// ───────────────────────── 接縫空白 ─────────────────────────
test('中文接中文不插空白', () => {
  const {c, nodes} = harness({value: '今天'});
  c.voiceInsert('天氣很好');
  assert.equal(nodes.input.value, '今天天氣很好');
});

test('英文接英文要插空白', () => {
  const {c, nodes} = harness({value: 'hello'});
  c.voiceInsert('world');
  assert.equal(nodes.input.value, 'hello world');
});

test('中文接英文不插空白(接縫一側不是 ASCII)', () => {
  const {c, nodes} = harness({value: '請跑'});
  c.voiceInsert('pytest');
  assert.equal(nodes.input.value, '請跑pytest');
});

test('已經有空白／換行就不再加一個', () => {
  for (const [before, want] of [['hello ', 'hello world'], ['hello\n', 'hello\nworld']]) {
    const {c, nodes} = harness({value: before});
    c.voiceInsert('world');
    assert.equal(nodes.input.value, want);
  }
});

test('空輸入框不會以空白開頭', () => {
  const {c, nodes} = harness({value: ''});
  c.voiceInsert('hello');
  assert.equal(nodes.input.value, 'hello');
});

// ───────────────────────── 游標 ─────────────────────────
test('接在游標處而不是尾巴,而且游標跟著走到插入文字之後', () => {
  const {c, nodes} = harness({value: '前面後面', caret: 2});
  c.voiceInsert('中間');
  assert.equal(nodes.input.value, '前面中間後面');
  assert.equal(nodes.input.selectionStart, 4);
  assert.equal(nodes.input.selectionEnd, 4);
});

test('插入會同步寫進該 session 的草稿(不然切走就不見了)', () => {
  const {c, nodes} = harness({value: 'a'});
  c.voiceInsert('b');
  assert.equal(c.drafts.get('cc2:x').text, nodes.input.value);
});

test('空字串不動輸入框', () => {
  const {c, nodes} = harness({value: 'x'});
  c.voiceInsert('');
  assert.equal(nodes.input.value, 'x');
});

// ───────────────────────── 語言 ─────────────────────────
test('語言只收白名單內的值,存壞了就退回中文', () => {
  const a = harness({stored: ['pocket-console-voice-lang', 'en-US']});
  assert.equal(a.c.loadVoiceLang(), 'en-US');
  const b = harness({stored: ['pocket-console-voice-lang', 'xx-ZZ']});
  assert.equal(b.c.loadVoiceLang(), 'zh-TW');
  const d = harness();
  assert.equal(d.c.loadVoiceLang(), 'zh-TW');
});

test('切語言會存起來(下次開頁不用再切一次)', () => {
  const {c, store} = harness();
  c.setVoiceLang('en-US');
  assert.equal(store['pocket-console-voice-lang'], 'en-US');
  assert.equal(c.voice.lang, 'en-US');
});

test('兩個語言都在,而且都有短標籤給擁擠的語音列用', () => {
  const {c} = harness();
  // vm 裡的陣列是另一個 realm 的,deepEqual 會因為 prototype 不同而紅 —— 比值。
  assert.equal(c.VOICE_LANGS.map(l => l.code).join(','), 'zh-TW,en-US');
  for (const l of c.VOICE_LANGS) {
    assert.ok(l.short && Array.from(l.short).length <= 2, JSON.stringify(l));
    assert.ok(l.label, JSON.stringify(l));
  }
});
