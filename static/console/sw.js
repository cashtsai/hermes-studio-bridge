// The same /console URL can return a private login challenge or a workbench.
// Never cache navigations (including query strings), even for offline launch.
const SHELL = "pocket-console-shell-v33";   // v33:highlight.min.js 進離線名單
const ASSETS = ["style.css", "interaction.css", "JetBrainsMono-Regular.woff2", "JetBrainsMono-SemiBold.woff2",
  "sse.js", "md.js", "app.js", "report-reader.js", "transcript.js", "filebrowser.js", "changes.js",
  "terminal.js", "memory.js", "ops.js", "icon-192.png",
  // 語法上色是惰性載入的,但**離線時**更需要它已經在快取裡 —— 斷網當下才
  // 第一次去拉 127 KB 必然失敗,程式碼就只剩純文字。
  "highlight.min.js"].map(name => "/console/static/" + name);
// ⚠️ mermaid.min.js(2.5 MB)與 katex.min.js + 20 支字型(約 0.55 MB)**刻意
// 不進這張表**(工單 #30 P3-3):precache 發生在 install,等於每個人一開
// console 就先付 3 MB —— 而絕大多數對話裡一張圖一條公式都沒有。
// 代價寫清楚:**離線時圖表與數學式會退回純文字**。那正是它們設計好的退路
// (見 app.js 的 renderDiagrams / renderMath),不是漏掉。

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
  }
});
