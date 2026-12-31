"""`/app/v2/agents` 的 Hermes 閘 —— 沒裝 Hermes 的主機不該宣稱自己有。

## 這支存在的理由

`/app/v2/agents` 裡每一個 provider 都有 `X.configured()` 閘(openclaw /
gemini / grok / opencode / muse / cc2),**只有 hermes 是無條件寫死的**。
於是任何沒裝 Hermes 的主機都會對 app 宣稱自己有 Hermes:

- 既有的 OpenClaw 檔雲端龍蝦(`_CLOUD_TIERS` 的 2gb/4gb/8gb)
- 精簡安裝的 BYO 機器(install-ubuntu.sh 的 `POCKET_INSTALL_HERMES` 預設 0)
- 2026-12-31 新增的 bridge 檔「乙案」機器(兩個 runtime 都不裝,給 FLiPER)

使用者在 app 上看得到那一列、點得進去、然後回合壞掉。`_host_capabilities()`
的檔頭把這件事講得很清楚:「給 app 依能力顯示/隱藏功能,而不是讓不支援的
功能看起來像壞掉」—— 這份清單一直沒遵守那條。

**判準刻意沿用 `_host_capabilities()` 已經在用的那一個**
(`os.path.exists(HERMES_BIN)`),不另外發明:同一台機器上 `/health` 的
capabilities 與這份清單必須說同一句話。所以這裡也一併斷言兩者一致 ——
那正是這個 bug 的形狀(兩個地方各自回答同一個問題,答案不一樣)。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import os
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(bridge.app)
AUTH = {"Authorization": f"Bearer {os.environ['BRIDGE_TOKEN']}"}


def _providers() -> list[str]:
    r = client.get("/app/v2/agents", headers=AUTH)
    assert r.status_code == 200, r.text
    return [a["provider"] for a in r.json()["agents"]]


class TestHermesGate(unittest.TestCase):
    """`HERMES_BIN` 是 bridge 的模組全域,而這條路由在**請求當下**才讀它,
    所以 `patch.object(bridge, "HERMES_BIN", ...)` 有效。

    刻意不在模組頂層設 `HERMES_BIN` env:bridge.py 在 import 當下就把它算成
    常數了,模組頂層設 env 一律太晚(這是本 repo 測試跨檔汙染最常見的一種,
    見 tests/_isolation.py)。要改就改模組常數本身,而且要還原。
    """

    def test_absent_hermes_is_silently_omitted(self):
        with patch.object(bridge, "HERMES_BIN", "/nonexistent/hermes-definitely-not-here"):
            provs = _providers()
        self.assertNotIn("hermes", provs)

    def test_present_hermes_is_listed(self):
        # 拿一個一定存在的檔當替身 —— 這條路由只做存在性檢查,不 spawn。
        with patch.object(bridge, "HERMES_BIN", os.path.abspath(bridge.__file__)):
            provs = _providers()
        self.assertIn("hermes", provs)

    def test_agrees_with_host_capabilities(self):
        """兩個地方回答同一個問題,答案必須一樣 —— 這就是本 bug 的形狀。"""
        for fake, expected in ((os.path.abspath(bridge.__file__), True),
                               ("/nonexistent/hermes-definitely-not-here", False)):
            with self.subTest(hermes_bin=expected):
                with patch.object(bridge, "HERMES_BIN", fake):
                    caps = bridge._host_capabilities()
                    listed = "hermes" in _providers()
                self.assertEqual(caps["hermes"], expected)
                self.assertEqual(listed, expected)

    def test_gate_does_not_touch_the_other_hardcoded_two(self):
        """CC / Codex 照舊無條件在列 —— 安裝器對這兩支是預設全裝
        (`POCKET_INSTALL_CLAUDE`/`POCKET_INSTALL_CODEX` 預設 1),而且
        `auth.connected` 另有登入指引卡的語意。這次**只**動 hermes,
        不要順手把範圍擴大到沒驗證過的地方。"""
        with patch.object(bridge, "HERMES_BIN", "/nonexistent/hermes-definitely-not-here"):
            provs = _providers()
        self.assertIn("claude_code", provs)
        self.assertIn("codex", provs)


if __name__ == "__main__":
    unittest.main()
