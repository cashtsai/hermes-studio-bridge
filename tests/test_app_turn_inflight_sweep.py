"""in-flight claim 的 TTL 不准把**還在跑**的回合掃掉。

## 為什麼要這條(2109bda 記下的那條 TOCTOU 的真正缺口)

重送冪等有兩層:

- 已完成 → `_canon_reply_for_client` 撈到回覆就重播;
- 進行中 → `_APP_TURN_INFLIGHT[(session, client_id)]` 讓重試**附掛**到同一個
  回合,不重跑(side effects 不准重放:工具不准再跑、行事曆不准再建一次)。

第二層的 claim 帶一個 `ts`,是**認領時**的時戳、從不更新,而掃描是
`now - ts > 600 → pop`。所以一個跑超過 600 秒的回合(工具鏈長一點就會)
會在還活著的時候被沒收 claim。那一刻進來的重試:

- 附掛不到(claim 沒了),
- canonical 也撈不到(回覆還沒落地,收尾才寫),

→ **整個回合重跑一次**。這正是冪等要擋的事。

2109bda 的 commit 當時推測這條要靠「DB 層唯一約束」修。查下來那個方向是錯
的,理由寫在 `_canon_reply_for_client` 的 docstring 裡(鍵本來就不唯一;
最窄的部分索引會讓 `INSERT OR REPLACE` 安靜刪掉舊列、留下 event_log 懸空
引用;而且約束治不了「回合跑兩次」)。真正的缺口是這條 TTL,修法是:
**任務還活著的 claim 不准回收。**

TTL 原本的用途(清掉沒人收尾的殘渣)照舊:認領後還沒掛上任務就炸的、
以及任務早已結束的,過期就收。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="inflight-sweep-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class AppTurnInflightSweepTest(unittest.TestCase):

    def setUp(self):
        self._saved = dict(bridge._APP_TURN_INFLIGHT)
        bridge._APP_TURN_INFLIGHT.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        bridge._APP_TURN_INFLIGHT.clear()
        bridge._APP_TURN_INFLIGHT.update(self._saved)

    @staticmethod
    def _run(coro):
        return asyncio.run(asyncio.wait_for(coro, timeout=30))

    def test_live_task_claim_survives_expiry(self):
        """跑超過 TTL 的回合 → claim 必須留著(否則重試會重跑整個回合)。"""
        async def scenario():
            started = asyncio.Event()

            async def long_turn():
                started.set()
                await asyncio.sleep(30)          # 測試不會真的等到

            task = asyncio.create_task(long_turn())
            await started.wait()
            try:
                expired_ts = -(bridge._APP_TURN_INFLIGHT_TTL + 60.0)
                bridge._APP_TURN_INFLIGHT[("xcash", "cid-long")] = {
                    "ts": expired_ts, "wall": 0.0, "task": task, "state": {}}
                swept = bridge._app_turn_inflight_sweep(0.0)
                return swept, ("xcash", "cid-long") in bridge._APP_TURN_INFLIGHT
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        swept, still_there = self._run(scenario())
        self.assertEqual(swept, 0, "還在跑的 claim 被掃掉了")
        self.assertTrue(still_there,
                        "claim 不見了 → 同 client_id 的重試會重跑整個回合")

    def test_live_task_claim_is_released_past_the_hard_ceiling(self):
        """硬上限:超過 `_APP_TURN_INFLIGHT_HARD_TTL` 還活著 → 放掉 claim。

        不設上限的話,一個**卡死**的回合會讓使用者永遠重送不了(靜默卡住比
        重跑更難查)。正常長回合遠低於 40 分鐘,碰到這條基本上就是卡死了。
        """
        async def scenario():
            started = asyncio.Event()

            async def wedged_turn():
                started.set()
                await asyncio.sleep(60)

            task = asyncio.create_task(wedged_turn())
            await started.wait()
            try:
                bridge._APP_TURN_INFLIGHT[("xcash", "cid-wedged")] = {
                    "ts": -(bridge._APP_TURN_INFLIGHT_HARD_TTL + 60.0),
                    "wall": 0.0, "task": task, "state": {}}
                swept = bridge._app_turn_inflight_sweep(0.0)
                return swept, ("xcash", "cid-wedged") in bridge._APP_TURN_INFLIGHT
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        swept, still_there = self._run(scenario())
        self.assertEqual(swept, 1, "卡死的回合必須放掉 claim")
        self.assertFalse(still_there)
        self.assertGreater(bridge._APP_TURN_INFLIGHT_HARD_TTL,
                           bridge._APP_TURN_INFLIGHT_TTL,
                           "硬上限比普通 TTL 還短的話,那條「活任務留著」等於沒寫")

    def test_finished_task_claim_is_swept_when_expired(self):
        """TTL 原本的用途不准退化:任務結束 + 過期 → 照收。"""
        async def scenario():
            async def quick():
                return None
            task = asyncio.create_task(quick())
            await task
            expired_ts = -(bridge._APP_TURN_INFLIGHT_TTL + 60.0)
            bridge._APP_TURN_INFLIGHT[("xcash", "cid-done")] = {
                "ts": expired_ts, "wall": 0.0, "task": task, "state": {}}
            swept = bridge._app_turn_inflight_sweep(0.0)
            return swept, ("xcash", "cid-done") in bridge._APP_TURN_INFLIGHT

        swept, still_there = self._run(scenario())
        self.assertEqual(swept, 1)
        self.assertFalse(still_there)

    def test_unlaunched_claim_is_swept_when_expired(self):
        """認領後還沒掛上任務(task=None)+ 過期 → 照收,否則殘渣會卡死重試。"""
        bridge._APP_TURN_INFLIGHT[("xcash", "cid-orphan")] = {
            "ts": -(bridge._APP_TURN_INFLIGHT_TTL + 60.0),
            "wall": 0.0, "task": None, "state": None}
        self.assertEqual(bridge._app_turn_inflight_sweep(0.0), 1)
        self.assertNotIn(("xcash", "cid-orphan"), bridge._APP_TURN_INFLIGHT)

    def test_fresh_claims_are_never_swept(self):
        """沒過期的一律留著(不管有沒有任務)。"""
        bridge._APP_TURN_INFLIGHT[("xcash", "cid-fresh")] = {
            "ts": 0.0, "wall": 0.0, "task": None, "state": None}
        self.assertEqual(bridge._app_turn_inflight_sweep(1.0), 0)
        self.assertIn(("xcash", "cid-fresh"), bridge._APP_TURN_INFLIGHT)

    def test_both_entry_points_use_the_shared_sweep(self):
        """v1 `/app/v1/messages` 與 v2 input 兩條都要走同一支 —— 其中一條留著
        舊的 inline 掃描,等於這條債只還了一半(而且沒人看得出來)。"""
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        inline_pops = []
        shared_calls = []

        class Visitor(ast.NodeVisitor):
            def __init__(self):
                self.fn = None

            def visit_FunctionDef(self, node):
                prev, self.fn = self.fn, node.name
                self.generic_visit(node)
                self.fn = prev

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, node):
                name = getattr(node.func, "id", None)
                if name == "_app_turn_inflight_sweep" \
                        and self.fn != "_app_turn_inflight_sweep":
                    shared_calls.append(self.fn)
                src = ast.unparse(node)
                if src.startswith("_APP_TURN_INFLIGHT.pop") \
                        and self.fn != "_app_turn_inflight_sweep":
                    inline_pops.append((node.lineno, self.fn))
                self.generic_visit(node)

        Visitor().visit(tree)
        self.assertEqual(len(shared_calls), 2,
                         f"預期 v1 + v2 兩個呼叫點,實際:{shared_calls}")
        # 唯一允許留在外面的 pop 是「claim → launch 之間失敗的釋放」。
        for lineno, fn in inline_pops:
            self.assertIn(fn, ("app_post_message", "_v2_persona_input"),
                          f"bridge.py:{lineno} 在 {fn}() 直接 pop claim —— "
                          "過期回收一律走 _app_turn_inflight_sweep")


if __name__ == "__main__":
    unittest.main()
