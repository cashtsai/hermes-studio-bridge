"""CC input 的冪等閘門:同一則訊息不准被送出兩次。

2026-10-25 機主實機:同一則訊息送出兩次(畫面兩顆一樣的泡泡)。bridge 日誌實證
同一則 POST /ccsessions/{name}/input 來自**兩個不同來源位址**(tailnet 100.x 與
IPv6 公網各一次)—— 人在移動、手機換網的瞬間新舊兩條連線各送了一次。

persona(_APP_TURN_INFLIGHT)與 CX(_CX_INPUT_INFLIGHT)早就有這層閘門,CC 一直
沒有:它收了 client_id 卻只拿去餵 input.accepted 卡片。CC 的送出是**真的執行一
次指令**(cc2 能跑 shell),重送比重複顯示嚴重得多。

⚠️ P6(2026-12-22):受測對象從 `_cc_input_core`(tmux 貼字的冪等外殼,已刪)
改成 `_cc2_input_core`。閘門本身**一模一樣**(同一個 `_CC_INPUT_INFLIGHT`、同
一組 claim/replay/settle),所以這五條契約一條都沒放掉 —— 換的只是它外面包的是
`sess.submit()` 而不是 `_cc_paste_text()`。

釘住的契約:
  1. 同 client_id 的第二次請求 **不再送出**,回放第一次的結果。
  2. 沒帶 client_id → 不擋(去重要有鍵才做得到),維持原行為。
  3. 不同 client_id / 不同 session → 各自獨立,不互相擋。
  4. 第一次**失敗**要釋放 claim —— 失敗時 app 會照指示重送,不釋放的話那次
     重送會被自己擋整整一個 TTL(永遠送不進去)。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須第一個 import
import asyncio
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge  # noqa: E402


class _FakeSession:
    """只長出 `_cc2_input_core` 會碰到的那一個面:`submit`。"""

    def __init__(self, behaviour):
        self._behaviour = behaviour

    async def submit(self, content, attachments=None, client_id=""):
        return await self._behaviour(content, client_id)


class _FakeRegistry:
    def __init__(self, behaviour):
        self._behaviour = behaviour

    def get(self, _name):
        return _FakeSession(self._behaviour)


class CCInputDedupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bridge._CC_INPUT_INFLIGHT.clear()

    def _reg(self, behaviour):
        return patch.object(bridge.cc_sdk, "registry",
                            lambda: _FakeRegistry(behaviour))

    async def _send(self, name, body):
        return await bridge._cc2_input_core(name, f"cc2:{name}", dict(body))

    async def test_duplicate_client_id_submits_only_once(self):
        """核心:換網雙送的情境 —— 第二次必須不送出。"""
        calls = []

        async def behaviour(content, _cid):
            calls.append(content)
            return {"delivery": "accepted"}

        body = {"text": "可以更新", "client_id": "abc-123"}
        with self._reg(behaviour):
            r1 = await self._send("probe", body)
            r2 = await self._send("probe", body)

        self.assertEqual(len(calls), 1, f"同一則只該送一次,實際 {len(calls)} 次")
        self.assertTrue(r1.get("ok"))
        self.assertEqual(r2.get("delivery"), "accepted", "第二次應回放第一次的結果")

    async def test_concurrent_duplicates_submit_only_once(self):
        """兩條連線**同時**送達(換網當下就是這樣),不是一前一後。"""
        calls = []

        async def behaviour(content, _cid):
            calls.append(content)
            await asyncio.sleep(0.05)      # 模擬 SDK 往返
            return {"delivery": "accepted"}

        body = {"text": "可以更新", "client_id": "same-key"}
        with self._reg(behaviour):
            r1, r2 = await asyncio.gather(self._send("probe", body),
                                          self._send("probe", body))

        self.assertEqual(len(calls), 1, f"併發重複只該送一次,實際 {len(calls)} 次")
        self.assertTrue(r1.get("ok") or r2.get("ok"))

    async def test_without_client_id_is_not_blocked(self):
        """沒帶鍵就無從去重 —— 維持原行為,不能把正常送出擋掉。"""
        calls = []

        async def behaviour(content, _cid):
            calls.append(content)
            return {}

        with self._reg(behaviour):
            await self._send("probe", {"text": "一"})
            await self._send("probe", {"text": "二"})
        self.assertEqual(len(calls), 2)

    async def test_different_keys_and_sessions_are_independent(self):
        calls = []

        async def behaviour(content, cid):
            calls.append(cid)
            return {}

        with self._reg(behaviour):
            await self._send("a", {"text": "x", "client_id": "k1"})
            await self._send("a", {"text": "x", "client_id": "k2"})
            await self._send("b", {"text": "x", "client_id": "k1"})
        self.assertEqual(len(calls), 3, "不同鍵/不同 session 不該互相擋")

    async def test_failure_releases_claim_so_retry_can_get_through(self):
        """第一次失敗之後,app 照指示重送 —— 那次重送必須進得來。"""
        calls = []

        async def behaviour(_content, _cid):
            calls.append(1)
            if len(calls) == 1:
                raise bridge.http_err(409, "CC2_SUBMIT_FAILED", "nope", "請重送")
            return {"delivery": "accepted"}

        body = {"text": "重送測試", "client_id": "retry-key"}
        with self._reg(behaviour):
            with self.assertRaises(bridge.BridgeError):
                await self._send("probe", body)
            r = await self._send("probe", body)   # 同鍵重送
        self.assertEqual(len(calls), 2, "失敗後的重送必須真的進得去")
        self.assertTrue(r.get("ok"))


if __name__ == "__main__":
    unittest.main()
