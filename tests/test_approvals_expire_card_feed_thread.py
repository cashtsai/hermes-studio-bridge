"""過期審批的卡片流收尾,必須在**主事件圈**上發生,不准在池執行緒。

## 為什麼要這條(2026-12-06)

`carddigest.SessionCardStore` 的檔頭與 `__init__` 都明寫「單事件圈,
**不需要鎖**」:`_push` 做 `self.seq += 1`(非原子的 read-modify-write),
並對每個訂閱者呼 `asyncio.Event.set()`(**非 thread-safe** —— 從別的執行緒
set 會在錯的執行緒上 set future 的結果,訊號可能遺失/競態)。

`_approvals_expire` 會呼 `*_cards_feed_approval` 動那個 store,而它的呼叫端
(`_hermes_pending_by_session`、`_openclaw_pending_by_session`、
`_approval_list_db`、`_dashboard_approvals`…)有七處走 `asyncio.to_thread`
—— 其中五處在 main 上就已經是這樣,2026-12-06 的遷移又加了兩處。也就是說
卡片庫其實已經在被最多 64 條池執行緒碰。

修法用這個 repo 早就有的家法(`_report_notice_create` 一樣寫法):
`_MAIN_LOOP.call_soon_threadsafe` 把收尾排回單圈。這份測試釘住它 ——
從池執行緒呼 `_approvals_expire`,卡片 feed 必須在主執行緒上執行。
"""
import _isolation  # noqa: F401
import asyncio
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="approvals-expire-thread-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

assert not any(bridge.CANON_DB.startswith(_root + os.sep) or bridge.CANON_DB == _root
               for _root in _isolation.PRODUCTION_ROOTS.values()), \
    f"CANON_DB={bridge.CANON_DB} 指向 production;絕不在這上面跑 fixture"

AID = "apr-expire-thread-1"
SID = "claude_code:expiredemo"


class ApprovalsExpireCardFeedThreadTest(unittest.TestCase):

    def setUp(self):
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        con.execute("DELETE FROM approvals WHERE id=?", (AID,))
        con.execute(
            "INSERT INTO approvals(id,title,source,risk,detail,created_at,"
            "expires_at,status,session_id,provider,kind)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (AID, "過期測試", SID, "", "", time.time() - 100,
             time.time() - 10, "pending", SID, "claude_code", "permission"))
        con.commit()
        con.close()
        self.addCleanup(self._cleanup)

    @staticmethod
    def _cleanup():
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        con.execute("DELETE FROM approvals WHERE id=?", (AID,))
        con.commit()
        con.close()

    def test_card_feed_runs_on_event_loop_thread(self):
        """從池執行緒呼 `_approvals_expire` → 卡片 feed 落在主執行緒。"""
        where: list = []

        def _fake_feed(name, record, resolved=""):
            where.append((threading.current_thread().name, name, resolved))

        def _expire_in_pool():
            con = sqlite3.connect(bridge.CANON_DB, timeout=30)
            try:
                bridge._approvals_expire(con)
                con.commit()
            finally:
                con.close()
            return threading.current_thread().name

        async def run():
            # 真實情況下 `_MAIN_LOOP` 由 startup 填入;單元測試手動補上。
            with patch.object(bridge, "_MAIN_LOOP", asyncio.get_running_loop()), \
                 patch.object(bridge, "_cc_cards_feed_approval", _fake_feed), \
                 patch.object(bridge, "_approval_resolved_broadcast",
                              lambda *a, **k: None):
                pool_thread = await asyncio.to_thread(_expire_in_pool)
                # call_soon_threadsafe 排進來的 callback 下一輪才跑。
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return pool_thread

        main_thread = threading.current_thread().name
        pool_thread = asyncio.run(asyncio.wait_for(run(), timeout=15))
        self.assertNotEqual(pool_thread, main_thread,
                            "to_thread 應該真的跑在別的執行緒上,否則這條白測")
        self.assertEqual(len(where), 1, f"卡片收尾應該剛好一次:{where}")
        self.assertEqual(where[0][0], main_thread,
                         f"卡片收尾跑在 {where[0][0]},不是主事件圈執行緒 "
                         f"{main_thread} —— SessionCardStore 不上鎖,這會壞")
        self.assertEqual(where[0][1:], ("expiredemo", "expired"))

        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        row = con.execute("SELECT status FROM approvals WHERE id=?",
                          (AID,)).fetchone()
        con.close()
        self.assertEqual(row[0], "expired", "DB 狀態照舊要翻成 expired")

    def test_no_loop_still_feeds_inline(self):
        """沒有事件圈(同步直呼)時照舊就地收尾 —— 不准安靜跳過。"""
        where: list = []

        def _fake_feed(name, record, resolved=""):
            where.append((name, resolved))

        with patch.object(bridge, "_MAIN_LOOP", None), \
             patch.object(bridge, "_cc_cards_feed_approval", _fake_feed), \
             patch.object(bridge, "_approval_resolved_broadcast",
                          lambda *a, **k: None):
            con = sqlite3.connect(bridge.CANON_DB, timeout=30)
            try:
                bridge._approvals_expire(con)
                con.commit()
            finally:
                con.close()
        self.assertEqual(where, [("expiredemo", "expired")])


if __name__ == "__main__":
    unittest.main()
