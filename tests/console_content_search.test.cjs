// P1-1 對話內容搜尋的前端守門(工單 #30)。載入 static/console/app.js 的出貨
// 真函式,不重打一份 —— 重打的那份永遠會與出貨版本分岔。
//
// 盯兩件會安靜壞掉的事:
//  1. **高亮不能把片段變成注入點**。片段來自對話內容(使用者與 agent 寫的字),
//     裡面出現 `<script>` 是日常,不是攻擊才有。highlightSnippet 回的是要塞進
//     innerHTML 的字串,所以每一段都必須 esc 過。
//  2. **摺疊索引不能拿回原文切**(NFKD 會改變長度)。對不上就不要畫 mark,
//     寧可少一層高亮也不要吐出半個字或錯位的標記。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/console/app.js'), 'utf8');
const a = source.indexOf('function highlightSnippet(');
const b = source.indexOf('const CONTENT_SOURCE_NOTE');
assert.ok(a >= 0 && b > a, 'source section highlightSnippet');
const c = vm.createContext({});
// esc 是同檔的出貨函式,照原樣帶進來(不是自己另寫一個寬鬆版)。
const escAt = source.indexOf('function esc(s)');
assert.ok(escAt >= 0, 'source section esc');
vm.runInContext(source.slice(escAt, source.indexOf('\n', source.indexOf('}', escAt))) , c);
vm.runInContext(source.slice(a, b), c);

test('命中的詞被 <mark> 包起來', () => {
  assert.equal(c.highlightSnippet('改一下 bridge.py 好嗎', ['bridge.py']),
    '改一下 <mark>bridge.py</mark> 好嗎');
});

test('大小寫不敏感', () => {
  assert.equal(c.highlightSnippet('Pocket 很好', ['pocket']),
    '<mark>Pocket</mark> 很好');
});

test('多個詞都會被標起來', () => {
  const out = c.highlightSnippet('先 build 再 ship', ['build', 'ship']);
  assert.equal(out, '先 <mark>build</mark> 再 <mark>ship</mark>');
});

test('HTML 一律被跳脫 —— 片段是對話內容,不是樣板', () => {
  const out = c.highlightSnippet('<script>alert(1)</script> needle', ['needle']);
  assert.ok(!out.includes('<script>'), out);
  assert.ok(out.includes('&lt;script&gt;'), out);
  assert.ok(out.includes('<mark>needle</mark>'), out);
});

test('命中的詞本身含 HTML 也要被跳脫', () => {
  const out = c.highlightSnippet('看 <b>粗體</b> 這段', ['<b>']);
  assert.ok(!out.includes('<b>粗'), out);
  assert.ok(out.includes('<mark>&lt;b&gt;</mark>'), out);
});

test('正則特殊字元當成字面,不當成 pattern', () => {
  // 沒跳脫的話 `a.c` 會配到 "abc",使用者會看到標錯位置的高亮。
  assert.equal(c.highlightSnippet('abc', ['a.c']), 'abc');
  assert.equal(c.highlightSnippet('a.c', ['a.c']), '<mark>a.c</mark>');
  // 單獨的 `(` 會讓 RegExp 建構失敗 → 必須退回純跳脫而不是整個炸掉
  assert.equal(c.highlightSnippet('x(y', ['(']), 'x<mark>(</mark>y');
});

test('沒有詞 / 空片段都不炸', () => {
  assert.equal(c.highlightSnippet('abc', []), 'abc');
  assert.equal(c.highlightSnippet('abc', null), 'abc');
  assert.equal(c.highlightSnippet(null, ['x']), '');
  assert.equal(c.highlightSnippet('abc', ['']), 'abc');
});

test('摺疊後才相等的字(全形/濁音)標不到就不標,不准切壞原文', () => {
  // 後端的 terms 是摺疊過的;原文對不上時只要求「原文完整保留」。
  const out = c.highlightSnippet('ＰＯＣＫＥＴ 很好', ['pocket']);
  assert.ok(out.includes('ＰＯＣＫＥＴ'), out);
  assert.ok(!out.includes('\u3099'), out);
});
