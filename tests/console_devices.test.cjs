// 裝置／憑證面板的前端守門(工單 #30 P3-1)。載入 static/console/app.js 的
// 出貨真函式,不重打一份。
//
// 盯的是三件**改壞了也看不出來**的事:
//  1. 「哪一列是我自己」。按錯那一列就是把自己鎖在門外,所以 is_current 一定
//     要在畫面上現形,而且**只有**那一列會現形。
//  2. 撤銷自己的按鈕**不會直接送出**:它只攤開後果。後果三句(會登出／要重掃
//     QR／不可復原)缺一不可 —— 少講一句就是在沒資訊的情況下做不可逆決定。
//  3. UA 是別人送的字串,整串會進 title 屬性 → 一定要 esc。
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

function harness() {
  const body = {html: ''};
  const c = vm.createContext({
    $: (id) => (id === 'devices-body'
      ? {set innerHTML(v) { body.html = v; }, get innerHTML() { return body.html; }}
      : null),
    apiJSON: async () => ({devices: []}),
    api: async () => ({ok: true, status: 200, json: async () => ({revoked: 1})}),
    toast: () => {},
    state: {token: 't'},
    location: {replace() {}},
    localStorage: {setItem() {}, removeItem() {}},
    sessionStorage: {removeItem() {}},
    LOGOUT_EVENT: 'x', TOKEN_KEY: 'y',
    // 語音同意列的兩個協作者住在 app.js 的另一段(P3-2)。預設「這個瀏覽器
    // 沒有語音辨識」→ 整列不出現,大部分斷言不必理會它;要測那一列的
    // 測試自己覆寫。
    speechCtor: () => null,
    voiceConsented: () => false,
  });
  // esc / clipText 是出貨真函式,一起載進來(別在測試裡重打一份轉義器 ——
  // 重打的那份不會跟著被改壞)。
  vm.runInContext(section('function clipText(', 'function toast('), c);
  // `const devicesPanel` 是語彙宣告,不會自動變成 context 的屬性 —— 要測
  // 「面板處於某個狀態時畫出什麼」就得自己把它接出來。
  vm.runInContext(section('const devicesPanel =', 'function wireDevicesPanel(') +
                  '\nglobalThis.devicesPanel = devicesPanel;', c);
  return {c, body};
}

const BASE = {
  id: 'ab12cd34', name: 'Console', platform: 'macos', created: 1766000000,
  last_seen: 1766400000, user_agent: 'Mozilla/5.0 (Macintosh) Chrome/131.0 Safari/537.36',
};

// ───────────────────────── 自己那一列 ─────────────────────────
test('is_current 的那一列會被標出來,其餘不會', () => {
  const {c} = harness();
  const mine = c.deviceRowHtml({...BASE, is_current: true});
  const other = c.deviceRowHtml({...BASE, id: 'ff00', is_current: false});
  assert.match(mine, /dev-row-me/);
  assert.match(mine, /這台電腦/);
  assert.doesNotMatch(other, /dev-row-me/);
  assert.doesNotMatch(other, /這台電腦/);
});

test('自己那一列的撤銷鈕帶 data-dev-self(不會直接送出)', () => {
  const {c} = harness();
  const mine = c.deviceRowHtml({...BASE, is_current: true});
  assert.match(mine, /data-dev-self="1"/);
  // 攤開確認之前,**不存在**真正送出的那顆鈕
  assert.doesNotMatch(mine, /data-dev-confirm/);
  const other = c.deviceRowHtml({...BASE, id: 'ff00'});
  assert.doesNotMatch(other, /data-dev-self/);
  assert.match(other, /data-dev-revoke="ff00"/);
});

test('攤開確認時後果三句都在,且只攤開被點的那一列', () => {
  const {c} = harness();
  c.devicesPanel.confirmSelf = BASE.id;
  const mine = c.deviceRowHtml({...BASE, is_current: true});
  assert.match(mine, /立刻登出/);          // 會登出
  assert.match(mine, /無法復原/);          // 不可復原
  assert.match(mine, /重新掃/);            // 要重掃 QR
  assert.match(mine, /data-dev-confirm="ab12cd34"/);
  // 同一個 confirmSelf 不該讓**別人**那一列也攤開
  const other = c.deviceRowHtml({...BASE, id: 'ff00', is_current: false});
  assert.doesNotMatch(other, /data-dev-confirm/);
});

test('confirmSelf 指向別人的 id 時,自己這一列不會誤攤開', () => {
  const {c} = harness();
  c.devicesPanel.confirmSelf = 'ff00';
  const mine = c.deviceRowHtml({...BASE, is_current: true});
  assert.doesNotMatch(mine, /data-dev-confirm/);
});

// ───────────────────────── 轉義 ─────────────────────────
test('名稱與 UA 裡的 HTML 一律被轉義', () => {
  const {c} = harness();
  const html = c.deviceRowHtml({
    ...BASE, name: '<img src=x onerror=alert(1)>',
    user_agent: '"><script>alert(1)</script>',
  });
  assert.doesNotMatch(html, /<img/);
  assert.doesNotMatch(html, /<script/);
  assert.match(html, /&lt;img/);
  // UA 進的是 title 屬性 —— 引號沒轉義就等於跳出屬性
  assert.doesNotMatch(html, /title="">/);
});

test('scope 文字也走轉義與截斷', () => {
  const {c} = harness();
  const html = c.deviceRowHtml({...BASE, scope: '<b>'.repeat(20)});
  assert.doesNotMatch(html, /<b>/);
});

// ───────────────────────── UA 標籤 ─────────────────────────
test('deviceUaLabel:由窄到寬比對,Edge 不會被認成 Chrome', () => {
  const {c} = harness();
  assert.equal(c.deviceUaLabel(
    'Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    // 版號刻意不寫成四段式 —— 四段數字的形狀會被洩漏守門當成公網 IPv4。
    'Chrome/131.0 Safari/537.36 Edg/131.0'), 'Windows · Edge');
  assert.equal(c.deviceUaLabel(
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 ' +
    '(KHTML, like Gecko) Version/17.0 Safari/605.1.15'), 'Mac · Safari');
  assert.equal(c.deviceUaLabel(
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Safari/604.1'), 'iOS · Safari');
});

test('deviceUaLabel:認不出來就留(截短的)原字串,不是空字串', () => {
  const {c} = harness();
  const odd = c.deviceUaLabel('curl/8.4.0');
  assert.ok(odd.startsWith('curl/8.4.0'), odd);
  assert.equal(c.deviceUaLabel(''), '');
  assert.equal(c.deviceUaLabel(null), '');
});

test('deviceUaLabel:超長 UA 被截,且不切半個 emoji', () => {
  const {c} = harness();
  const out = c.deviceUaLabel('🙂'.repeat(60));
  assert.ok(Array.from(out).length <= 32, out);
  assert.ok(!/\uD83D(?!\uDE42)/.test(out), '切出半個 surrogate pair');
});

// ───────────────────────── 時間 ─────────────────────────
test('deviceAgo:沒有時戳寫「—」而不是 1970', () => {
  const {c} = harness();
  assert.equal(c.deviceAgo(0), '—');
  assert.equal(c.deviceAgo(null), '—');
  assert.equal(c.deviceWhen(0), '');
});

test('deviceAgo:未來時戳不會印出負數', () => {
  const {c} = harness();
  assert.equal(c.deviceAgo(Date.now() / 1000 + 9999), '剛剛');
});

// ───────────────────────── 空清單 ─────────────────────────
test('沒有任何憑證時說得出「為什麼可能是空的」', () => {
  const {c, body} = harness();
  c.devicesPanel.status = 'ready';
  c.devicesPanel.rows = [];
  c.renderDevicesPanel();
  assert.match(body.html, /沒有任何已配對/);
  assert.match(body.html, /BRIDGE_TOKEN/);     // 主 token 進來時自己本來就不在表裡
});

// ───────────────────────── 語音同意列 ─────────────────────────
test('瀏覽器沒有語音辨識時,同意列整列不出現', () => {
  const {c} = harness();
  assert.equal(c.voiceConsentRowHtml(), '');
});

test('有語音辨識但還沒同意:列出現、但沒有「取消同意」可按', () => {
  const {c} = harness();
  c.speechCtor = () => function () {};
  const html = c.voiceConsentRowHtml();
  assert.match(html, /語音輸入/);
  assert.match(html, /未同意/);
  assert.match(html, /會先問你一次/);
  assert.doesNotMatch(html, /data-voice-revoke/);
});

test('同意過之後:列講明音訊會送到哪裡,而且撤回得了', () => {
  const {c} = harness();
  c.speechCtor = () => function () {};
  c.voiceConsented = () => true;
  const html = c.voiceConsentRowHtml();
  assert.match(html, /已同意外送/);
  assert.match(html, /Google|伺服器/);
  assert.match(html, /data-voice-revoke="1"/);
});

test('讀取失敗時面板說失敗,不是裝成空清單', () => {
  const {c, body} = harness();
  c.devicesPanel.status = 'error';
  c.devicesPanel.error = '403';
  c.renderDevicesPanel();
  assert.match(body.html, /讀取失敗/);
  assert.match(body.html, /403/);
});
