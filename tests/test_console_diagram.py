"""圖表／數學式的資產守門(工單 #30 P3-3)。

這一檔盯的是「**上線那天才會發現**」的那幾件事:

1. **兩支程式庫真的在 repo 裡**。CSP 的 script-src 鎖 'self',掛 CDN 會被擋;
   console 也可能在離線/內網開。漏掉的症狀是「圖就是不出來,主控台一條 404」
   —— 開發機有瀏覽器快取時完全看不出來。
2. **KaTeX 的字型是平的**。bridge 的遠端白名單 regex 是
   `/console/static/[\\w.-]+`(**不含斜線**)—— 字型留在 `fonts/` 子目錄的話,
   本機看起來一切正常,一經 relay 就整頁數學式變成方塊。
3. **mermaid 那支是自足的 UMD**,沒有動態 import 去抓分片(ESM 版會,而
   分片同樣在子目錄 → 同第 2 點的坑)。
4. **惰性載入**:3 MB 不該在每次開頁時付,也刻意不進 service worker 的
   precache 名單。
5. **退路是原樣純文字**:兩支 loader 失敗時都 resolve(null),不是 reject。
"""
import _isolation  # noqa: F401
from pathlib import Path
import re
import shutil
import subprocess
import unittest

_CONSOLE = Path(__file__).resolve().parent.parent / "static" / "console"
_MERMAID = _CONSOLE / "mermaid.min.js"
_KATEX_JS = _CONSOLE / "katex.min.js"
_KATEX_CSS = _CONSOLE / "katex.min.css"

#: bridge.py `_console_remote_allowed` 的白名單形狀。遠端範圍取不到子目錄,
#: 所以 static/console 底下每一個被瀏覽器抓的檔名都必須長這樣。
_REMOTE_NAME = re.compile(r"^[\w.-]+$")


def _app() -> str:
    return (_CONSOLE / "app.js").read_text(encoding="utf-8")


def _body(source: str, start: str, end: str) -> str:
    a = source.index(start)
    b = source.index(end, a)
    return source[a:b]


def _code_only(body: str) -> str:
    """把 `//` 註解剝掉。註解裡本來就會出現「不是 reject(…」這種字 ——
    拿註解當程式碼來斷言會紅在一個根本不存在的問題上。"""
    return "\n".join(line.split("//")[0] for line in body.splitlines())


class DiagramAssetTests(unittest.TestCase):
    def test_libraries_are_vendored(self):
        self.assertTrue(_MERMAID.is_file(), "mermaid.min.js 不在 repo 裡")
        self.assertTrue(_KATEX_JS.is_file(), "katex.min.js 不在 repo 裡")
        self.assertTrue(_KATEX_CSS.is_file(), "katex.min.css 不在 repo 裡")
        # 太小 = 只抓到錯誤頁(cdnjs 對不存在的檔回 HTTP 200 + 18 bytes 的
        # "resource not found" —— 這一包就是這樣踩過一次)。
        self.assertGreater(_MERMAID.stat().st_size, 1_000_000)
        self.assertLess(_MERMAID.stat().st_size, 5_000_000)
        self.assertGreater(_KATEX_JS.stat().st_size, 150_000)
        self.assertLess(_KATEX_JS.stat().st_size, 600_000)
        self.assertGreater(_KATEX_CSS.stat().st_size, 10_000)

    def test_license_and_provenance_recorded(self):
        for name, needle in (("mermaid-LICENSE.txt", "mermaid v"),
                             ("katex-LICENSE.txt", "KaTeX v")):
            with self.subTest(file=name):
                lic = _CONSOLE / name
                self.assertTrue(lic.is_file(), f"缺 {name}")
                text = lic.read_text(encoding="utf-8")
                self.assertIn("MIT", text)
                self.assertIn(needle, text, "沒記下版本")
                self.assertRegex(text, r"SHA-256[:：]?\s*\n?\s*[0-9a-f]{16,64}",
                                 "沒記下來源雜湊")

    def test_katex_css_modification_is_documented(self):
        """css 被我們改過(拍平字型路徑、砍掉 woff/ttf 退路)。改過的上游檔
        **一定**要在授權檔裡寫明改了什麼 —— 否則下一個人升級時會直接覆蓋掉。"""
        text = (_CONSOLE / "katex-LICENSE.txt").read_text(encoding="utf-8")
        self.assertIn("已修改", text)
        self.assertIn("fonts/", text, "沒寫明拍平了哪一段路徑")

    def test_katex_fonts_are_flat_and_complete(self):
        css = _KATEX_CSS.read_text(encoding="utf-8")
        self.assertNotIn("url(fonts/", css,
                         "字型還指著子目錄 —— 遠端範圍取不到(白名單 regex 不含斜線)")
        wanted = sorted(set(re.findall(r"url\((KaTeX_[\w-]+\.woff2)\)", css)))
        self.assertEqual(len(wanted), 20, f"css 參照的字型數不對:{len(wanted)}")
        for name in wanted:
            with self.subTest(font=name):
                font = _CONSOLE / name
                self.assertTrue(font.is_file(), f"css 要 {name} 但 repo 裡沒有")
                self.assertEqual(font.read_bytes()[:4], b"wOF2", "不是 woff2 檔")
        # woff/ttf 退路砍掉了(省 ~0.6 MB;woff2 所有支援 console 的瀏覽器都吃)
        self.assertNotIn(".ttf)", css)
        self.assertNotIn(".woff)", css)

    def test_every_console_asset_name_is_reachable_remotely(self):
        """遠端白名單只放行 `[\\w.-]+` —— 任何子目錄或怪字元的資產,
        本機好好的、一經 relay 就 404。"""
        for path in sorted(_CONSOLE.iterdir()):
            if path.name.startswith("__"):
                continue            # 測試樣本目錄,不是出貨資產
            with self.subTest(name=path.name):
                self.assertTrue(path.is_file(), f"{path.name} 是目錄 —— 遠端取不到")
                self.assertRegex(path.name, _REMOTE_NAME)

    def test_mermaid_bundle_is_self_contained(self):
        text = _MERMAID.read_text(encoding="utf-8", errors="replace")
        self.assertIn("globalThis.mermaid", text, "這支不是會掛上全域的 UMD 版")
        self.assertEqual(re.findall(r'import\("\./', text), [],
                         "有動態 import 相對路徑 → 會去抓子目錄的分片")
        self.assertEqual(re.findall(r"\./chunks/", text), [],
                         "引到 ./chunks/ 分片 —— 那是 ESM 版,遠端範圍取不到")

    def test_loaded_from_same_origin_and_lazily(self):
        app = _app()
        self.assertIn('"/console/static/mermaid.min.js"', app)
        self.assertIn('"/console/static/katex.min.js"', app)
        self.assertIn('"/console/static/katex.min.css"', app)
        html = (_CONSOLE / "index.html").read_text(encoding="utf-8")
        for name in ("mermaid.min.js", "katex.min.js", "katex.min.css"):
            with self.subTest(asset=name):
                # 掛在 index.html = 每次開頁都付。必須惰性。
                self.assertNotIn(name, html)

    def test_not_precached_but_cached_after_first_use(self):
        """開頁成本零、離線仍可用 —— 兩者都要,靠的是 cache-on-first-use。

        2026-12-23 改:原本只是「不 precache」,代價是離線時圖表與數學式
        **永遠**退回純文字(即使上線時已經看過一百張圖)。現在第一次真的用到
        才下載,下載成功就留在 SHELL 快取裡,之後含離線都從快取拿。
        """
        sw = (_CONSOLE / "sw.js").read_text(encoding="utf-8")
        assets = _body(sw, "const ASSETS", "].map(")
        for name in ("mermaid.min.js", "katex.min.js"):
            with self.subTest(asset=name):
                self.assertNotIn(name, assets,
                                 "進了 precache → 每個人一開 console 就先付 3 MB")
        lazy = _body(sw, "const LAZY_ASSETS", "function isLazyAsset")
        for name in ("mermaid.min.js", "katex.min.js", "katex.min.css"):
            with self.subTest(lazy=name):
                self.assertIn(name, lazy, "沒被 cache-on-first-use 收進去")
        self.assertIn("KaTeX_", lazy, "20 支字型沒被涵蓋 → 離線時數學式變方塊")
        # 真的有寫進快取,不只是比對路徑而已。
        self.assertIn("cache.put(req, res.clone())", sw)
        # 只留成功的回應 —— 把 404 寫進快取等於把壞掉的狀態變成永久的。
        self.assertIn("res.ok", sw)
        # 放在 SHELL 快取 → 版號一跳,上游檔跟著失效重抓(否則升級 mermaid
        # 之後舊使用者會永遠拿到舊的那支,而且完全沒有徵兆)。
        version = re.search(r"pocket-console-shell-v(\d+)", sw)
        self.assertIsNotNone(version)
        self.assertGreaterEqual(int(version[1]), 34,
                                "sw 的快取行為改了但 SHELL 版號沒動")

    def test_loaders_degrade_to_plain_text(self):
        """載不到就 resolve(null)、不是 reject —— 呼叫端不該為了「圖畫不出來」
        寫一條錯誤處理路徑,它本來就該什麼都不做。"""
        app = _app()
        for fn, end in (("function loadMermaid(", "function mermaidInit("),
                        ("function loadKatex(", "// 界定符四組")):
            with self.subTest(loader=fn):
                body = _body(app, fn, end)
                self.assertIn("resolve(null)", body)
                self.assertNotIn("reject(", _code_only(body))

    def test_mermaid_runs_in_strict_mode(self):
        """圖的原始碼是 agent 吐的文字。strict 以外的 securityLevel 會放行
        圖裡的 HTML 標籤 —— 那等於把 XSS 的門開在卡片流裡。"""
        app = _app()
        self.assertIn('securityLevel: "strict"', app)
        self.assertNotIn('securityLevel: "loose"', app)
        self.assertNotIn("securityLevel: \"antiscript\"", app)

    def test_katex_does_not_trust_input(self):
        """KaTeX 的 trust:true 會放行 \\href/\\url —— 同樣是 agent 吐的文字。"""
        app = _app()
        self.assertNotIn("trust: true", app)
        self.assertNotIn("trust:true", app)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_math_delimiters(self):
        result = subprocess.run(
            [shutil.which("node"), "--test",
             str(Path(__file__).with_name("console_math.test.cjs"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
