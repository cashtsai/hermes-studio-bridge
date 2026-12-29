// 左上角的「Pocket」必須是品牌字標正本圖檔,不是用系統字體打出來的字。
//
// 2026-12-29 機主回報:console 左上角的 logo「要跟營運中心一樣也用正確的,
// 而不是現在這樣打字」。原本的 markup 是:
//
//     <span>Pocket <span class="brand-dim">Console</span></span>
//
// 也就是拿 font-weight:700 的系統字體冒充字標。P o c k e t 這六個字母是**鎖定的
// 品牌字標**(單一來源 pocket-font/seed,pocket-brand 只是副本),用別的字體打出來
// 就是最直接的一種漂移 —— 而且是每個開 console 的人第一眼就會看到的那一個。
//
// 這個 repo 的 console 測試都走 node:vm 手搭 harness,沒有 jsdom,所以量不到幾何。
// 這裡改驗四件**改壞了不會有任何徵兆**的事:
//
//  1. markup 裡不能再有打出來的「Pocket」文字節點,而且要有帶 alt 的字標圖。
//     (只驗「有 img」不夠 —— 圖加上去、舊的字忘了刪,畫面會出現兩個 Pocket。)
//  2. 圖檔要真的在。靜態目錄是整個 mount 的,沒有白名單會擋,所以檔案不在
//     就是 404 破圖,而 HTML 本身完全合法,沒有任何東西會報錯。
//  3. sha256 要對得上正本。這一條擋的是「有人塞了一張自己做的圖」——
//     那在畫面上看起來「差不多」,但品牌就是在這種「差不多」裡爛掉的。
//  4. HTML 宣告的 width/height 比例必須符合 PNG 真實尺寸。比例寫錯而沒有
//     object-fit:contain 兜著的話,字標會被**壓扁**,而那看起來像設計決定。
//  5. sw.js 的 precache 表要收它。字標不是裝飾、是品牌本身,離線時掉成破圖
//     比沒有更糟 —— 而這正是「線上測都好、離線才壞」的那一類漏洞。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const CONSOLE_DIR = path.join(__dirname, '../static/console');
const WORDMARK = 'wordmark-red.png';
// 與 admin.pocketone.app(pocket-ops public/brand/wordmark-red.png)同一份檔案。
// 要換字標就一起換、一起改這個常數 —— 刻意讓它必須是個有意識的動作。
const WORDMARK_SHA256 = 'e59204d1c64d748e30e64129c330eabe436faf83e50e46bde8723f0360cad452';

function read(name) {
  return fs.readFileSync(path.join(CONSOLE_DIR, name), 'utf8');
}

// PNG 的 IHDR 永遠是第一個 chunk:8 bytes 簽章 + 4 長度 + 4 型別,寬高各 4 bytes 大端序。
function pngSize(buffer) {
  assert.equal(buffer.subarray(1, 4).toString('latin1'), 'PNG', '不是 PNG');
  assert.equal(buffer.subarray(12, 16).toString('latin1'), 'IHDR', '第一個 chunk 不是 IHDR');
  return {width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20)};
}

function brandBlock() {
  const html = read('index.html');
  const start = html.indexOf('<div class="brand">');
  assert.ok(start >= 0, '找不到 <div class="brand">');
  const end = html.indexOf('</div>', start);
  assert.ok(end > start, '品牌區塊沒有收尾');
  return html.slice(start, end);
}

test('品牌列用字標圖檔,不用打出來的字', () => {
  const block = brandBlock();

  const img = block.match(/<img[^>]*class="brand-mark"[^>]*>/);
  assert.ok(img, '品牌列沒有 class="brand-mark" 的圖');
  assert.match(img[0], new RegExp(`src="/console/static/${WORDMARK}"`), '字標的 src 不對');
  assert.match(img[0], /alt="Pocket"/, '字標要有 alt="Pocket",不然讀螢幕的人聽不到品牌');

  // 把所有標籤拿掉,剩下的就是真的會被「讀成字」的內容。
  const text = block.replace(/<[^>]*>/g, ' ').replace(/<!--[\s\S]*?-->/g, ' ');
  assert.doesNotMatch(text, /Pocket/,
    '品牌列仍然有打出來的 Pocket 文字 —— 圖加了但舊的字沒刪,畫面會有兩個');
  // 「Console」是產品名,本來就該是字(跟營運中心的「營運中心」同一個位置)。
  assert.match(text, /Console/, '產品名 Console 不該一起被刪掉');

  // 2026-12-29:機主指示「一致吧,不用特別有小圖示」。營運中心是「字標 + 產品名」
  // 兩件,這裡跟齊。
  //
  // 驗「圖只有一張」而不是「字串裡沒有 icon-192」—— 後者第一版就被自己的
  // **註解**咬到了(本檔的註解正好要解釋 icon-192 沒有退役,於是 doesNotMatch
  // 永遠成立不了)。同一個坑今天踩第二次:註解是字串的一部分,對原始 markup 做
  // 關鍵字比對,遲早會把說明文字當成畫面內容。要驗元素就驗元素。
  const markup = block.replace(/<!--[\s\S]*?-->/g, ' ');
  assert.equal((markup.match(/<img\b/g) || []).length, 1,
    '品牌列的圖片不只一張 —— 小圖示又回來了');
  assert.match(markup, /class="brand-mark"/, '唯一那張圖不是字標');
  assert.doesNotMatch(markup, /brand-ico/, '品牌列又出現小圖示了');
});

test('字標圖檔在,而且是正本那一份', () => {
  const file = path.join(CONSOLE_DIR, WORDMARK);
  assert.ok(fs.existsSync(file), `${WORDMARK} 不在 static/console/ —— 線上會是 404 破圖`);
  const buffer = fs.readFileSync(file);
  const sha = require('node:crypto').createHash('sha256').update(buffer).digest('hex');
  assert.equal(sha, WORDMARK_SHA256,
    '字標不是正本。要換就連同 pocket-ops public/brand/wordmark-red.png 一起換');
});

test('HTML 宣告的尺寸符合圖的真實比例,字標不會被壓扁', () => {
  const {width, height} = pngSize(fs.readFileSync(path.join(CONSOLE_DIR, WORDMARK)));
  const found = brandBlock().match(/<img[^>]*class="brand-mark"[^>]*>/);
  assert.ok(found, '品牌列沒有 class="brand-mark" 的圖,無從比對尺寸');
  const img = found[0];
  const declared = {
    width: Number(img.match(/\bwidth="(\d+)"/)[1]),
    height: Number(img.match(/\bheight="(\d+)"/)[1]),
  };
  const real = width / height, shown = declared.width / declared.height;
  assert.ok(Math.abs(real - shown) / real < 0.02,
    `宣告比例 ${shown.toFixed(3)} 與真實比例 ${real.toFixed(3)} 差超過 2%,字標會變形`);
});

test('字標進了 service worker 的 precache 表,離線不會破圖', () => {
  const sw = read('sw.js');
  const assets = sw.slice(sw.indexOf('const ASSETS'), sw.indexOf('.map(name =>'));
  assert.match(assets, new RegExp(`"${WORDMARK}"`),
    `${WORDMARK} 沒進 ASSETS —— 線上看起來一切正常,離線才會發現左上角是破圖`);
  // 2026-12-29 品牌列不再引用 icon-192.png,但它**沒有退役** —— PWA 的安裝圖示
  // 還在用。這條擋的是「品牌列不用了就順手從 precache 清掉」,那會讓離線安裝
  // 的圖示變破圖,而且是在別的地方壞、很難回推到這次改動。
  assert.match(assets, /"icon-192\.png"/,
    'icon-192.png 被從 precache 移除了 —— 品牌列不用它,但 PWA 安裝圖示還在用');
});

// 反向對照:證明上面那幾條的「機制」本身是對的,而不是正則寫錯所以永遠通過。
// 這條**刻意不讀出貨檔案** —— 它必須在改壞與改好兩種狀態下都通過,否則它就
// 只是第四個會一起紅的測試,而不是對照組。
test('反向對照:判斷機制本身可信', () => {
  // ① 剝標籤真的會留下文字、拿掉標籤名。這是「不能有打出來的 Pocket」的地基:
  //    地基若壞(例如正則把整段吃光),那條會變成恆真。
  const strip = s => s.replace(/<[^>]*>/g, ' ');
  assert.match(strip('<span>Pocket <span class="brand-dim">Console</span></span>'), /Pocket/);
  assert.doesNotMatch(strip('<img class="brand-mark" alt="Pocket">'), /brand-mark/);
  // ② 但 alt 裡的字會被一起剝掉 —— 所以「圖的 alt」要另外用 img 標籤本身驗,
  //    不能指望剝完文字還看得到。這就是上面分成兩段斷言的原因。
  assert.doesNotMatch(strip('<img alt="Pocket">'), /Pocket/);
  // ③ PNG 尺寸是真的從 IHDR 讀出來的:手搭一個 1×1 的最小 PNG 驗解析器。
  const ihdr = Buffer.alloc(24);
  Buffer.from('\x89PNG\r\n\x1a\n', 'latin1').copy(ihdr, 0);
  Buffer.from('IHDR', 'latin1').copy(ihdr, 12);
  ihdr.writeUInt32BE(2446, 16); ihdr.writeUInt32BE(592, 20);
  assert.deepEqual(pngSize(ihdr), {width: 2446, height: 592});
  // ④ sha256 常數長度對,否則比對會永遠失敗(或被誤改成空字串後永遠跳過)。
  assert.equal(WORDMARK_SHA256.length, 64);
});
