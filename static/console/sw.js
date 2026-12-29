// The same /console URL can return a private login challenge or a workbench.
// Never cache navigations (including query strings), even for offline launch.
const SHELL = "pocket-console-shell-v35";   // v35:品牌字標改用正本圖檔(見下方 wordmark-red.png)
const ASSETS = ["style.css", "interaction.css", "JetBrainsMono-Regular.woff2", "JetBrainsMono-SemiBold.woff2",
  "sse.js", "md.js", "app.js", "report-reader.js", "transcript.js", "filebrowser.js", "changes.js",
  // wordmark-red.png 是左上角的品牌字標。**非進 precache 不可**:它不是裝飾,
  // 是品牌本身,離線時掉成破圖比沒有更糟。而版號必須同時跳 —— style.css 也在
  // 這張表裡,`addAll` 的 fetch 會走 HTTP 快取,版號不動就可能拿到舊的那份 CSS,
  // 結果是「圖換了、排版規則沒換」,而且沒有任何徵兆。
  "terminal.js", "memory.js", "ops.js", "icon-192.png", "wordmark-red.png",
  // 語法上色是惰性載入的,但**離線時**更需要它已經在快取裡 —— 斷網當下才
  // 第一次去拉 127 KB 必然失敗,程式碼就只剩純文字。
  "highlight.min.js"].map(name => "/console/static/" + name);
// ── 惰性資產:用過一次就留著(2026-12-23)───────────────────────────────
// mermaid.min.js(2.5 MB)與 katex.min.js + css + 20 支字型(約 0.55 MB)
// **刻意不進上面那張 precache 表**:precache 發生在 install,收進去等於每個人
// 一開 console 就先付 3 MB —— 而絕大多數對話裡一張圖一條公式都沒有。
//
// 但「不 precache」原本的代價是**離線時圖表與數學式永遠退回純文字**,即使你
// 上線時已經看過一百張圖。那個取捨沒必要存在:改成 **cache-on-first-use**
// —— 第一次真的用到才下載(上線時),下載成功就寫進同一個 SHELL 快取,之後
// (含離線)一律從快取拿。開頁成本仍然是零,離線可用性只落後「第一次使用」
// 一步。
//
// 放在 SHELL 這個快取而不是另開一個,是為了讓 activate 的清理邏輯順便管到它:
// SHELL 版號一跳,這些上游檔也跟著失效重抓(否則升級 mermaid 之後,舊使用者
// 會永遠拿到舊的那支 —— 而且完全沒有徵兆)。
const LAZY_ASSETS = ["mermaid.min.js", "katex.min.js", "katex.min.css"]
  .map(name => "/console/static/" + name);
// 字型有 20 支且會隨 KaTeX 升級增減,用形狀比對而不是逐一列舉。
const LAZY_FONT = /^\/console\/static\/KaTeX_[\w-]+\.woff2$/;
function isLazyAsset(pathname) {
  return LAZY_ASSETS.includes(pathname) || LAZY_FONT.test(pathname);
}

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys
    .filter(key => key.startsWith("pocket-console-shell-") && key !== SHELL)
    .map(key => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (req.mode === "navigate" && url.pathname === "/console") {
    e.respondWith(fetch(req).catch(() => new Response("離線中。請連上網路再開啟 Pocket。", {
      status: 503, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
    })));
  } else if (!url.search && ASSETS.includes(url.pathname)) {
    e.respondWith(fetch(req).catch(() => caches.open(SHELL).then(cache => cache.match(req))));
  } else if (!url.search && isLazyAsset(url.pathname)) {
    // cache-first:這些是版號固定的第三方檔,失效靠 SHELL 版號跳(見上面)。
    // 網路也拿不到時就讓它失敗 —— app.js 的 loader 收到 error 會 resolve(null),
    // 畫面原樣留純文字,那是設計好的退路。
    e.respondWith(caches.open(SHELL).then(async (cache) => {
      const hit = await cache.match(req);
      if (hit) return hit;
      const res = await fetch(req);
      // 只留成功的回應。把 404/500 寫進快取等於把壞掉的狀態變成永久的。
      if (res && res.ok) await cache.put(req, res.clone());
      return res;
    }));
  }
});
