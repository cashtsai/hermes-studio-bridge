// md.js 的程式碼區塊必須帶 `language-*` class(工單 #30 P1-4),而且那個 class
// 是**白名單**出來的,不是轉義出來的 —— class 屬性是語法上色程式庫唯一看得到
// 的訊號,寧可某個冷門語言標記被忽略(退回純文字,照樣看得懂),也不要讓任何
// 一個字元有機會從 class 屬性裡跑出來。
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const md = require(path.join(__dirname, '../static/console/md.js'));

const block = (src) => md.render(src);

test('已知語言 → language-xxx', () => {
  const html = block('```python\nprint(1)\n```');
  assert.ok(html.includes('<code class="language-python">'), html);
  assert.ok(html.includes('print(1)'), html);
});

test('大寫語言標記折成小寫(class 要穩定)', () => {
  assert.ok(block('```Python\nx\n```').includes('class="language-python"'));
});

test('交辦單點名的十二種語言都吐得出 class', () => {
  for (const lang of ['javascript','typescript','python','swift','kotlin','bash',
                      'json','yaml','html','css','sql','diff']) {
    assert.ok(block('```' + lang + '\nx\n```').includes('class="language-' + lang + '"'), lang);
  }
});

test('沒有語言標記 → 不加 class(不要硬猜)', () => {
  const html = block('```\nplain\n```');
  assert.ok(html.includes('<code>plain'), html);
  assert.ok(!html.includes('language-'), html);
});

test('怪形狀的語言標記一律不當 class', () => {
  // 這些都該**只**出現在可見的語言標籤(已 esc)裡,絕不出現在 class 屬性
  for (const bad of ['"x', 'x"onload=y', '../x', '<script>', '1lang', '-x']) {
    const html = block('```' + bad + '\nz\n```');
    assert.ok(!/class="language-/.test(html), bad + ' → ' + html);
    assert.ok(!html.includes('<code class'), bad + ' → ' + html);
  }
});

test('語言標籤本身仍然被跳脫(顯示用)', () => {
  const html = block('```<img src=x onerror=1>\nz\n```');
  assert.ok(!html.includes('<img'), html);
  assert.ok(html.includes('&lt;img'), html);
});

test('程式碼內容永遠是跳脫過的純文字(上色是加分項,不是顯示前提)', () => {
  const html = block('```javascript\nconst a = "<b>";\n```');
  assert.ok(html.includes('&lt;b&gt;'), html);
  assert.ok(!html.includes('<b>'), html);
});

test('圍欄的語言標記在第一個空白就被截斷(解析器層,不是 class 層)', () => {
  // ```a b → 語言是 "a"。這件事發生在 md.js 的圍欄正則(`[^`\s]*`),比 class
  // 白名單更早一層 —— 記在這裡是為了下次有人看到 `language-a` 時不會以為是
  // 白名單漏了。
  const html = block('```a b\nz\n```');
  assert.ok(html.includes('class="language-a"'), html);
});
