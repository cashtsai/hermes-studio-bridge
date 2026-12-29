// 頂列的高度與品牌列排版。Run with node --test and Playwright installed.
// 只連本機 loopback fixture,不碰任何 production cookie / session / provider。
//
// 2026-12-29 機主指示兩件事:
//   ①「一致吧,不用特別有小圖示」—— 品牌列跟營運中心一樣只有「字標 + 產品名」
//   ②「最上面那排選單的高度可以參考營運中心做一樣」
//
// 對照來源是 pocket-ops public/departments.css 的 .app-header:
//     桌機          height:72px; padding:0 26px
//     ≤600px        height:62px; padding:0 16px
// 兩邊都是 box-sizing:border-box,所以那邊的 height 和這裡的 min-height 是
// 同一個總高(含 1px 底線)。下面那兩個常數就是從那裡抄來的。
//
// **這支刻意量幾何,不量 class。** 上一刀(console_brand_wordmark.test.cjs)能驗的
// 只有「HTML/CSS 檔案裡寫了什麼」—— 那證明不了瀏覽器算出來是幾 px。高度這種東西
// 只要有人在別處補一條 padding 或 line-height,檔案看起來沒變、畫面就變了。
const test = require("node:test");
const assert = require("node:assert/strict");
const {workstation} = require("./fixtures/workstation.cjs");

const OPS_HEADER_TALL = 72;   // 營運中心桌機
const OPS_HEADER_SHORT = 62;  // 營運中心 ≤600px
const OPS_PAD_INLINE = 26;    // 營運中心桌機左右內距
const THEMES = ["pocket", "white", "dark"];

function box(page, selector) {
  return page.locator(selector).evaluate(el => {
    const r = el.getBoundingClientRect();
    return {top: r.top, left: r.left, width: r.width, height: r.height};
  });
}

test("頂列高度與營運中心一致,而且三個主題都一樣高", async t => {
  const {page} = await workstation(t, false, {isolated: true, viewport: {width: 1366, height: 768}});
  await page.locator("#topbar").waitFor();

  const heights = {};
  for (const theme of THEMES) {
    await page.evaluate(id => {document.documentElement.dataset.theme = id;}, theme);
    heights[theme] = (await box(page, "#topbar")).height;
    assert.equal(heights[theme], OPS_HEADER_TALL,
      `${theme} 主題的頂列是 ${heights[theme]}px,營運中心是 ${OPS_HEADER_TALL}px`);
  }
  // 這條是這次改動真正的回歸守門:pocket 主題以前刻意比另外兩個矮
  // (padding 7px vs 10px)。高度要「一樣」就不能只對其中一個主題成立。
  assert.equal(new Set(Object.values(heights)).size, 1,
    `三個主題的頂列高度不一致:${JSON.stringify(heights)}`);
});

test("品牌列只有字標一張圖,沒有小圖示,而且大小與營運中心相同", async t => {
  const {page} = await workstation(t, false, {isolated: true, viewport: {width: 1366, height: 768}});
  await page.locator(".brand-mark").waitFor();

  // ① 品牌列裡只有一張圖 —— 小圖示拿掉了,而且沒有人又加回來。
  assert.equal(await page.locator(".brand img").count(), 1, "品牌列的圖片不只一張");
  assert.equal(await page.locator(".brand .brand-ico").count(), 0, "小圖示又出現了");

  // ② 字標實際畫出來的尺寸。營運中心把 2446×592 放進 112×36 + object-fit:contain,
  //    寬度先滿,所以實際是 112 × 27.1。這裡要畫出同一個大小。
  const mark = await box(page, ".brand-mark");
  assert.ok(Math.abs(mark.width - 112) <= 2, `字標寬 ${mark.width}px,應該 ≈112px`);
  assert.ok(Math.abs(mark.height - 27) <= 2, `字標高 ${mark.height}px,應該 ≈27px`);
  // 比例沒被壓扁(object-fit:contain 在不在)。
  assert.ok(Math.abs(mark.width / mark.height - 2446 / 592) < 0.1,
    `字標被壓扁了:${mark.width}×${mark.height}`);

  // ③ 左右內距跟齊營運中心的 26px。
  assert.ok(Math.abs(mark.left - OPS_PAD_INLINE) <= 1,
    `字標左緣在 ${mark.left}px,營運中心的內距是 ${OPS_PAD_INLINE}px`);

  // ④ 字標要垂直置中在頂列裡,不能貼著上緣或下緣。
  const bar = await box(page, "#topbar");
  const drift = Math.abs((mark.top + mark.height / 2) - (bar.top + bar.height / 2));
  assert.ok(drift <= 1.5, `字標沒有垂直置中,中心差 ${drift.toFixed(2)}px`);
});

test("窄螢幕:頂列不低於營運中心的 62px,而且允許換行長高", async t => {
  // 760px 以下 #mode-nav 整排會掉到第二行,所以這裡用的是 min-height 不是 height。
  // 寫死 height 的話第二行會被壓出去 —— 這條就是在守那件事。
  const {page} = await workstation(t, false, {isolated: true, viewport: {width: 390, height: 844}});
  await page.locator("#topbar").waitFor();

  const bar = await box(page, "#topbar");
  assert.ok(bar.height >= OPS_HEADER_SHORT,
    `窄螢幕頂列只有 ${bar.height}px,低於營運中心的 ${OPS_HEADER_SHORT}px`);

  // 換行之後,模式列必須真的在第二行(在品牌列下面),而不是被壓到看不見。
  const brand = await box(page, ".brand"), nav = await box(page, "#mode-nav");
  assert.ok(nav.top >= brand.top + brand.height - 1,
    `模式列沒有掉到第二行(brand底 ${brand.top + brand.height}, nav頂 ${nav.top})`);
  assert.ok(nav.height > 0, "模式列被壓成 0 高");

  // 窄螢幕的字標縮到 22px(對應營運中心 ≤600px 的 90×30 框 → 實際 90×21.8)。
  const mark = await box(page, ".brand-mark");
  assert.ok(Math.abs(mark.height - 22) <= 2, `窄螢幕字標高 ${mark.height}px,應該 ≈22px`);
  assert.ok(mark.left >= 15, `字標左緣 ${mark.left}px,窄螢幕內距應該 ≈16px`);

  // 整列不准橫向溢出。
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
    "390px 下頁面橫向溢出");
});
