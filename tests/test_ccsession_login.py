"""`POST /ccsessions/{name}/login`:P6 之後這支只剩一個誠實的 409。

原本它是「把 `/login` 打進 Claude Code 的 TUI」—— 走 `ccsess login` 送按鍵進
tmux pane。SDK 後端沒有可以打字的 TUI,那套機制在它身上不存在。

為什麼**不刪掉這條路由**:舊版 app 還會打它。拿掉就變 404「session 不存在」
—— 使用者看到的是「我明明在列表上看得到它」,而真正該講的是「這台要在主機上
完成授權」。409 + 指路是唯一能讓人動得了手的回應。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

_TMP = tempfile.mkdtemp(prefix="cc-login-canon-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class TestCCSessionLogin(unittest.IsolatedAsyncioTestCase):
    async def _login(self, name):
        with patch.object(bridge, "_check_auth"):
            with self.assertRaises(Exception) as raised:
                await bridge.cc_session_login(name, Mock())
        return raised.exception

    async def test_login_is_an_actionable_409_not_a_misleading_404(self):
        exc = await self._login("Ops")
        self.assertEqual(getattr(exc, "status_code", None), 409,
                         "404 會讓 app 以為 session 不存在(它明明在列表上)")
        detail = str(getattr(exc, "detail", exc))
        self.assertIn("setup-token", detail, "要指路到主機上真的做得到的那條")

    async def test_unknown_session_gets_the_same_answer(self):
        """名字存不存在都一樣 409:這支端點對 SDK 後端**整個**不適用,
        不需要先查 registry 才能回答(查了反而多一條會壞的路)。"""
        exc = await self._login("never-existed")
        self.assertEqual(getattr(exc, "status_code", None), 409)


if __name__ == "__main__":
    unittest.main()
