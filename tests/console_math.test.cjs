// 數學界定符的前端守門(工單 #30 P3-3)。載入 static/console/app.js 的出貨
// 真 regex,不重打一份。
//
// 盯的是三件**改壞了就會天天誤判**的事:
//  1. **金額不是公式**。「這台 $1,200 美元」「差價 $3」在工單與對話裡天天出現,
//     把它們當成 LaTeX 會把整句話吃掉變成亂碼 —— 而且是永久性的(原文不見了)。
//  2. `$$` 一定要比 `$` 先比到,否則顯示模式的式子會被拆成兩個空公式。
//  3. 程式碼區塊裡的 `$PATH`、連結文字裡的 `$` 一律不碰(MATH_SKIP)。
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
const c = vm.createContext({});
vm.runInContext(section('const MATH_RE =', 'function mathNode(') +
  '\nglobalThis.MATH_RE = MATH_RE; globalThis.MATH_HINT = MATH_HINT;' +
  '\nglobalThis.MATH_SKIP = MATH_SKIP; globalThis.MATH_NUMERIC = MATH_NUMERIC;', c);

// 把一段文字拆成「會被當成公式的片段」—— 與 app.js 的 mathReplaceTextNode
// 同一套判準(含金額剔除),但不需要 DOM。
function formulas(text) {
  const re = new RegExp(c.MATH_RE.source, 'g');
  const out = [];
  let m;
  while ((m = re.exec(text))) {
    const tex = (m[1] ?? m[2] ?? m[3] ?? m[4] ?? '').trim();
    const display = m[1] != null || m[2] != null;
    if (!tex || (!display && c.MATH_NUMERIC.test(tex))) continue;
    out.push({tex, display});
  }
  return out;
}

// ───────────────────────── 金額不是公式 ─────────────────────────
test('單一金額不會被當成公式', () => {
  assert.deepEqual(formulas('這台機器 $1,200 美元').length, 0);
  assert.deepEqual(formulas('月費 $29 起').length, 0);
});

test('兩個金額之間不會被吃成一條公式', () => {
  // `$5 and $10`:收尾的 `$` 前面是空白 → 本來就不該成立
  assert.deepEqual(formulas('costs $5 and $10 total').length, 0);
  assert.deepEqual(formulas('從 $3 漲到 $7').length, 0);
});

test('純數字的「公式」一律剔除(那是帳單不是數學)', () => {
  assert.deepEqual(formulas('$1,200$').length, 0);
  assert.deepEqual(formulas('$42$').length, 0);
});

test('真的公式還是認得出來', () => {
  const f = formulas('當 $x^2 + y^2 = r^2$ 時');
  assert.equal(f.length, 1);
  assert.equal(f[0].tex, 'x^2 + y^2 = r^2');
  assert.equal(f[0].display, false);
});

// ───────────────────────── 界定符優先序 ─────────────────────────
test('$$…$$ 先於 $…$,而且是顯示模式', () => {
  const f = formulas('看這個 $$E = mc^2$$ 很美');
  assert.equal(f.length, 1);
  assert.equal(f[0].tex, 'E = mc^2');
  assert.equal(f[0].display, true);
});

test('\\[…\\] 是顯示模式、\\(…\\) 是行內模式', () => {
  const block = formulas('\\[ a^2 \\]');
  assert.equal(block.length, 1);
  assert.equal(block[0].display, true);
  assert.equal(block[0].tex, 'a^2');
  const inline = formulas('前 \\( b_1 \\) 後');
  assert.equal(inline.length, 1);
  assert.equal(inline[0].display, false);
  assert.equal(inline[0].tex, 'b_1');
});

test('一段話裡的多條公式都抓得到,順序不亂', () => {
  const f = formulas('$a$ 與 $b$ 以及 $$c$$');
  assert.equal(f.length, 3);
  assert.deepEqual(f.map(x => x.tex).join(','), 'a,b,c');
  assert.equal(f[2].display, true);
});

// ───────────────────────── 邊界 ─────────────────────────
test('行內公式不跨行(換行就不算)', () => {
  assert.deepEqual(formulas('$a\nb$').length, 0);
});

test('空公式不算', () => {
  assert.deepEqual(formulas('$$ $$').length, 0);
  assert.deepEqual(formulas('$ $').length, 0);
});

test('孤零零一個錢字號不會炸也不會配對', () => {
  assert.deepEqual(formulas('只有一個 $ 符號').length, 0);
  assert.deepEqual(formulas('$').length, 0);
});

// ───────────────────────── 預篩 ─────────────────────────
test('MATH_HINT:沒有界定符的文字不該觸發 275 KB 下載', () => {
  assert.equal(c.MATH_HINT.test('今天天氣很好,沒有任何公式'), false);
  assert.equal(c.MATH_HINT.test('純文字 with english'), false);
  assert.equal(c.MATH_HINT.test('有 $x$ 公式'), true);
  assert.equal(c.MATH_HINT.test('有 $$x$$ 公式'), true);
  assert.equal(c.MATH_HINT.test('有 \\(x\\) 公式'), true);
});

test('MATH_HINT:只有金額時雖然會觸發下載,但不會產生公式', () => {
  // 預篩寧可寬一點(多載一次 KaTeX),判準嚴在 formulas 那一層。
  assert.equal(c.MATH_HINT.test('要 $1,200'), true);
  assert.deepEqual(formulas('要 $1,200').length, 0);
});

// ───────────────────────── 不碰的標籤 ─────────────────────────
test('程式碼、連結、搜尋命中標記都在不碰名單裡', () => {
  for (const tag of ['CODE', 'PRE', 'A', 'MARK', 'TEXTAREA', 'SCRIPT', 'STYLE']) {
    assert.equal(c.MATH_SKIP.has(tag), true, tag + ' 不在 MATH_SKIP');
  }
});
