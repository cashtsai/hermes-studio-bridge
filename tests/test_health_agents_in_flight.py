"""`/health?agents=1`:安全重啟要知道 CC / CX 在不在忙(2026-10-10 實害)。

機主 08:28 還在跑一個 CX 任務(rollout 顯示它正在執行 xcodebuild),08:31
照「安全重啟」動手 —— 因為 `bridge-safe-restart.sh` 只看 `turns_in_flight`
(**只數人格回合**),對 CC/CX 完全沒有概念。重啟清掉記憶體裡的 card digest,
重新播種只拿得到已落地的舊 turn,那段對話就從他視窗上消失,他看到的是
「指令跑一跑不見了」。

這裡釘住三件事:
 1. 預設 health **不付** CC 掃描的成本(看門狗每分鐘打一次)
 2. `?agents=1` 會回 CC(cc2)/CX 的忙碌數
 3. CC 問不到時回 **-1**(= 不確定),呼叫端必須當成「別重啟」,不是 0

2026-12-22(P6):CC 的 tmux lane 刪掉後,「CC 在不在忙」的唯一真相是 cc2
註冊表,所以這裡的斷言從 `cc` 改釘 `cc2`。`cc` 這個鍵**刻意留著回 0**
—— `bridge-safe-restart.sh` 讀 `a.get('cc', 0)`,留著才看得出「這條線是
0,不是沒問到」。
"""
import _isolation  # noqa: F401
import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="health-agents-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
os.environ["CC_SDK_PROVIDER"] = "1"
os.environ.setdefault("CC_SDK_STATE", os.path.join(_TMP, "cc-sdk-state.json"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import cc_sdk  # noqa: E402


class _FakeSess:
    def __init__(self, busy):
        self.busy = busy


class _FakeReg:
    def __init__(self, *busy_flags):
        self.sessions = {f"s{i}": _FakeSess(b)
                         for i, b in enumerate(busy_flags)}


class HealthAgentsInFlightTest(unittest.TestCase):
    def setUp(self):
        self.orig_turns = dict(getattr(bridge.CODEX_APP, "active_turns", {}) or {})

    def tearDown(self):
        bridge.CODEX_APP.active_turns = self.orig_turns

    def test_default_health_has_no_agent_scan(self):
        """看門狗那條路不該付掃描成本 —— 預設不帶這個欄位。

        註:registry() 的例外在 health 裡是被吞掉改回 -1 的,所以這裡**不能**
        靠丟例外來證明「沒掃」(會被靜靜接住、測試照樣綠)。改數呼叫次數。"""
        calls = []

        def counted():
            calls.append(1)
            return _FakeReg()

        with patch.object(cc_sdk, "registry", counted):
            out = asyncio.run(bridge.health())
        self.assertEqual(calls, [], "預設 health 不該去掃 CC")
        self.assertNotIn("agents_in_flight", out)
        self.assertIn("turns_in_flight", out)

    def test_agents_param_counts_busy_cc_and_cx(self):
        bridge.CODEX_APP.active_turns = {"t1": object(), "t2": object()}
        with patch.object(cc_sdk, "registry",
                          lambda: _FakeReg(True, False, True)):
            out = asyncio.run(bridge.health(agents=1))
        # ⚠️ **不要對這個 dict 做全等斷言**。provider 會增加,而
        # `scripts/bridge-safe-restart.sh` 正是靠這個端點判斷「現在有沒有回合
        # 在跑」—— 漏掉哪個 provider,重啟就會殺掉它進行中的回合。所以新
        # provider 出現在這裡是**對的**,全等斷言會把正確的擴充判成失敗。
        flight = out["agents_in_flight"]
        self.assertEqual(flight["cc2"], 2)
        self.assertEqual(flight["cx"], 2)
        self.assertIn("cc", flight, "cc 鍵不可拿掉 —— 重啟腳本還在讀它")
        self.assertEqual(flight["cc"], 0, "tmux lane 已刪,這條線恆為 0")

    def test_cc_failure_reports_unknown_not_zero(self):
        """問不到要回 -1。回 0 等於「沒人在忙」—— 那正是會害人重啟的謊。"""
        def boom():
            raise RuntimeError("註冊表問不到")

        bridge.CODEX_APP.active_turns = {}
        with patch.object(cc_sdk, "registry", boom):
            out = asyncio.run(bridge.health(agents=1))
        self.assertEqual(out["agents_in_flight"]["cc2"], -1)

    def test_restart_script_waits_on_agents(self):
        """腳本真的有用 ?agents=1,而且把 -1 當成不確定。"""
        sh = open(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "scripts/bridge-safe-restart.sh"),
            encoding="utf-8").read()
        self.assertIn("agents=1", sh, "腳本還在用不含 CC/CX 的舊 health")
        self.assertIn("agents_in_flight", sh)
        self.assertIn("cc2 == -1", sh, "CC 問不到時必須視為不確定,不可當 0")


if __name__ == "__main__":
    unittest.main()
