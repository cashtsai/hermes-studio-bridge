"""語法上色的資產守門(工單 #30 P1-4)。

這一檔盯的是「**上線那天才會發現**」的那幾件事:

1. **程式庫真的在 repo 裡**。CSP 的 script-src 鎖 'self',掛 CDN 會被擋;而
   console 也可能在離線/內網開。漏掉這個檔的症狀是上線後「程式碼就是不上色,
   主控台一條 404」—— 開發機有瀏覽器快取時完全看不出來。
2. **沒有任何 CDN 連結偷偷留著**。
3. **離線名單帶到它**,而且 service worker 的 SHELL 版本有跟著動 —— 不動的話
   舊使用者的 sw 不會重抓資產清單。
4. **交辦單點名的十二種語言都在這份 bundle 裡**。
"""
import _isolation  # noqa: F401
from pathlib import Path
import re
import shutil
import subprocess
import unittest

_CONSOLE = Path(__file__).resolve().parent.parent / "static" / "console"
_HLJS = _CONSOLE / "highlight.min.js"

#: 交辦單 §2 P1-4 點名的語言。html 走 hljs 的 xml 文法(它註冊 html 別名)。
_WANTED = {"javascript": "JavaScript", "typescript": "TypeScript",
           "python": "Python", "swift": "Swift", "kotlin": "Kotlin",
           "bash": "Bash", "json": "JSON", "yaml": "YAML",
           "html": "HTML via XML", "css": "CSS", "sql": "SQL", "diff": "Diff"}


class HighlightAssetTests(unittest.TestCase):
    def test_library_is_vendored(self):
        self.assertTrue(_HLJS.is_file(), "highlight.min.js 不在 repo 裡")
        # 127 KB 上下。太小 = 只抓到錯誤頁或 LFS 指標;太大 = 抓錯檔。
        self.assertGreater(_HLJS.stat().st_size, 80_000)
        self.assertLess(_HLJS.stat().st_size, 400_000)

    def test_license_and_provenance_recorded(self):
        lic = _CONSOLE / "highlight-LICENSE.txt"
        self.assertTrue(lic.is_file(), "缺授權/來源紀錄")
        text = lic.read_text(encoding="utf-8")
        self.assertIn("BSD 3-Clause", text)
        self.assertRegex(text, r"SHA-256:\s*[0-9a-f]{64}", "沒記下來源雜湊")
        self.assertRegex(text, r"highlight\.js v\d+\.\d+\.\d+", "沒記下版本")

    def test_no_cdn_references_anywhere_in_console(self):
        """掛 CDN 會被 CSP 擋 —— 而且是**上線到 relay 之後**才擋,本機直連看不出來。"""
        bad = re.compile(r"https?://[^\s\"']*(cdn|unpkg|jsdelivr|cdnjs)[^\s\"']*",
                         re.IGNORECASE)
        for path in sorted(_CONSOLE.glob("*.js")) + sorted(_CONSOLE.glob("*.html")) \
                + sorted(_CONSOLE.glob("*.css")):
            if path.name == "highlight.min.js":
                continue          # 上游檔原封不動(裡面沒有載入用的 URL)
            with self.subTest(file=path.name):
                hits = [m for m in bad.findall(path.read_text(encoding="utf-8"))]
                self.assertEqual(hits, [], f"{path.name} 指到 CDN")

    def test_vendored_file_has_no_loader_urls(self):
        """上游 min 檔本身不該在執行期去抓東西。"""
        text = _HLJS.read_text(encoding="utf-8", errors="replace")
        self.assertNotIn("cdn.jsdelivr", text)
        self.assertNotIn("unpkg.com", text)

    def test_every_requested_language_is_in_the_bundle(self):
        text = _HLJS.read_text(encoding="utf-8", errors="replace")
        for lang, display in _WANTED.items():
            with self.subTest(language=lang):
                # bundle 裡每個文法都以 `name:"<Display>"` 註冊
                # bundle 把 XML 文法註冊成 `name:"HTML, XML"`,html 是它的別名
                needle = 'name:"HTML, XML"' if lang == "html" else \
                    'name:"%s"' % {"javascript": "JavaScript", "typescript": "TypeScript",
                                   "python": "Python", "swift": "Swift",
                                   "kotlin": "Kotlin", "bash": "Bash", "json": "JSON",
                                   "yaml": "YAML", "css": "CSS", "sql": "SQL",
                                   "diff": "Diff"}[lang]
                self.assertIn(needle, text, f"bundle 缺 {display}")

    def test_offline_asset_list_includes_it_and_shell_version_moved(self):
        sw = (_CONSOLE / "sw.js").read_text(encoding="utf-8")
        self.assertIn('"highlight.min.js"', sw,
                      "沒進離線名單 —— 斷網當下才第一次去拉 127 KB 必然失敗")
        version = re.search(r'pocket-console-shell-v(\d+)', sw)
        self.assertIsNotNone(version)
        self.assertGreaterEqual(int(version[1]), 33,
                                "資產清單改了但 SHELL 版本沒動 → 舊 sw 不會重抓")

    def test_loaded_from_same_origin_and_lazily(self):
        app = (_CONSOLE / "app.js").read_text(encoding="utf-8")
        self.assertIn('"/console/static/highlight.min.js"', app)
        # <script src> 掛在 index.html = 每次開頁都付 127 KB。必須是惰性。
        self.assertNotIn("highlight.min.js",
                         (_CONSOLE / "index.html").read_text(encoding="utf-8"))

    def test_theme_colors_defined_for_all_three_themes(self):
        """三個主題都要有自己的 --code-* —— 缺一個的症狀是「深色主題配淺色
        程式碼字」,而那只有切到那個主題才看得到。"""
        css = (_CONSOLE / "style.css").read_text(encoding="utf-8")
        for role in ("key", "str", "num", "com", "fn", "type", "meta"):
            with self.subTest(role=role):
                self.assertEqual(len(re.findall(r"--code-%s:" % role, css)), 3,
                                 f"--code-{role} 不是三個主題各一份")
        self.assertIn(".hljs-keyword", css, "沒有把 hljs 類別對到語意色")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_md_emits_language_class(self):
        result = subprocess.run(
            [shutil.which("node"), "--test",
             str(Path(__file__).with_name("console_code_lang.test.cjs"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
