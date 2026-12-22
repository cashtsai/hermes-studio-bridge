"""缺 tmux 的行為(乾淨 Mac 預設沒有 tmux)。

背景:tmux 以前扛著兩件事 —— CC session(原生管理層)與**終端機持久化**。
缺 tmux 時 `create_subprocess_exec` 丟 FileNotFoundError、沒人接,所有碰 tmux 的
端點都跟著炸,而且錯誤不透明。

P6(2026-12-22)之後 **CC 那半不再碰 tmux**(cc2 的 session 是 bridge 行程內的
SDK client),所以原本的 424 TMUX_MISSING 前置檢查、`_cc_native` 的註冊/ensure
那幾條契約全部隨那層一起退役。留下來的是**終端機持久化**那條路徑 ——
`app_v1_terminal` 仍然用具名 tmux session 做跨連線存活,所以「缺 tmux 要降級、
不要炸」這個契約比以前更重要:它現在是唯一的 tmux 使用者。

釘住的契約:
  1. `_tmux_run` 找不到 tmux → 回 rc=127,**不丟例外**。
     (P6:`_tmux_run_stdin` 隨 CC 貼字層刪除、`_tmux_capture_cached` 隨
      pane 擷取層刪除 —— 原本第 2 條「沒自己接例外的呼叫者也要降級」已經
      沒有對象可測了。降級本身就住在 `_tmux_run` 裡,由這條直接釘住。)
  2. 「tmux 沒裝」的事件只記一次,不隨每次輪詢刷 log。
  3. `_tmux_installed()` 探針認得「路徑不存在」與「存在且可執行」。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(見 tests/_isolation.py)
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

MISSING = "/nonexistent/path/to/tmux"


class TmuxMissingBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bridge._TMUX_MISSING_LOGGED[0] = False
        self._p = patch.object(bridge, "TMUX_BIN", MISSING)
        self._p.start()
        self.addCleanup(self._p.stop)


class TmuxRunDegradesTest(TmuxMissingBase):
    async def test_run_returns_127_instead_of_raising(self):
        rc, out, err = await bridge._tmux_run("list-sessions")
        self.assertEqual(rc, 127)
        self.assertEqual(out, "")
        self.assertIn("tmux", err)

    async def test_missing_event_logged_only_once(self):
        events = []
        with patch.object(bridge, "_log_event", lambda e, **f: events.append(e)):
            for _ in range(5):
                await bridge._tmux_run("list-sessions")
        self.assertEqual(events.count("tmux_missing"), 1)

    def test_installed_probe(self):
        self.assertFalse(bridge._tmux_installed())
        with patch.object(bridge, "TMUX_BIN", "/bin/ls"):   # 任何存在且可執行的絕對路徑
            self.assertTrue(bridge._tmux_installed())


class TerminalStillDegradesTest(TmuxMissingBase):
    """終端機持久化是 P6 之後唯一的 tmux 使用者 —— 缺 tmux 要**回 False**,
    不是 raise。`_tmux_alive` 自己有 try/except,但它的降級值要是「不在」,
    否則 `app_v1_terminal` 會把一個不存在的 session 當成還活著去 attach。"""

    async def test_alive_is_false_when_tmux_missing(self):
        self.assertFalse(await bridge._tmux_alive("no-such-session-xyz"))


if __name__ == "__main__":
    unittest.main()
