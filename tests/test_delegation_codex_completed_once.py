"""codex 委派的「只回流一次」守門 —— 兩個同 tid 的呼叫只准一個生效。

## 為什麼要這條(2026-12-06 回歸)

`_delegation_codex_completed` 的守門原本靠

    _delegation_rows()  →  if status != 'running': return  →  _delegation_update()

這一整段**同步、中間沒有任何 await** 來保證原子性。103 處同步 sqlite 下放
`asyncio.to_thread` 之後,撈列與寫回各自成了一個 await 點,中間多出讓出
機會;而 `_delegation_update` 當時只有 `UPDATE … WHERE id=?`、**沒有狀態
守門**。這支有三個 fire-and-forget 呼叫點(`asyncio.create_task(...)`),
所以兩個同 tid 的呼叫會雙雙通過記憶體檢查 → 雙雙寫回 → 老闆收到兩則
「任務完成」。

修法刻意**不加 asyncio.Lock**:守門做進 SQL(`WHERE id=? AND status=?`),
rowcount 說誰贏。這份測試用 `threading.Barrier` 把競態逼成必然 —— 讓兩個
呼叫**都**先讀完列、再各自去寫,正是遷移後打開的那個窗口。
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

_TMP = tempfile.mkdtemp(prefix="delegation-once-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

# 安全閂:本檔會 INSERT/UPDATE canonical 的 delegations 表。
assert not any(bridge.CANON_DB.startswith(_root + os.sep) or bridge.CANON_DB == _root
               for _root in _isolation.PRODUCTION_ROOTS.values()), \
    f"CANON_DB={bridge.CANON_DB} 指向 production;絕不在這上面跑 fixture"

TID = "thread-codex-once"
DLG_ID = "dlg-once-1"


class DelegationCodexCompletedOnceTest(unittest.TestCase):

    def setUp(self):
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        con.execute("DELETE FROM delegations WHERE id=?", (DLG_ID,))
        con.execute(
            "INSERT INTO delegations(id, work_order, parent_persona, provider,"
            " title, status, codex_thread_id, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (DLG_ID, "WO-ONCE-1", "boss", "codex", "一次性回流",
             "running", TID, time.time(), time.time()))
        con.commit()
        con.close()
        self.addCleanup(self._cleanup)

    @staticmethod
    def _cleanup():
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        con.execute("DELETE FROM delegations WHERE id=?", (DLG_ID,))
        con.commit()
        con.close()

    @staticmethod
    def _status() -> str:
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        row = con.execute("SELECT status FROM delegations WHERE id=?",
                          (DLG_ID,)).fetchone()
        con.close()
        return str(row[0] or "") if row else ""

    def test_two_concurrent_calls_reflow_once(self):
        """兩個同 tid 的並發呼叫 → 只有一個真的回流 + 只送一則通知。"""
        notified: list = []

        async def _fake_notify(d, event, summary=""):
            notified.append((d.get("id"), event))

        real_rows = bridge._delegation_rows
        barrier = threading.Barrier(2, timeout=10)

        def _rows_in_lockstep(*args, **kwargs):
            """兩邊都讀完才放行 —— 把遷移打開的那個窗口逼成必然。"""
            rows = real_rows(*args, **kwargs)
            barrier.wait()
            return rows

        async def run():
            with patch.object(bridge, "_delegation_rows", _rows_in_lockstep), \
                 patch.object(bridge, "_delegation_notify", _fake_notify):
                await asyncio.gather(
                    bridge._delegation_codex_completed(TID, "completed"),
                    bridge._delegation_codex_completed(TID, "completed"),
                )

        asyncio.run(asyncio.wait_for(run(), timeout=30))
        self.assertEqual(self._status(), "idle")
        self.assertEqual(notified, [(DLG_ID, "done")],
                         f"回流/通知發生了不只一次:{notified}")

    def test_failed_outcome_still_reflows_once(self):
        """failed 路徑同樣只准一次(狀態翻 failed、通知一則)。"""
        notified: list = []

        async def _fake_notify(d, event, summary=""):
            notified.append((d.get("id"), event))

        real_rows = bridge._delegation_rows
        barrier = threading.Barrier(2, timeout=10)

        def _rows_in_lockstep(*args, **kwargs):
            rows = real_rows(*args, **kwargs)
            barrier.wait()
            return rows

        async def run():
            with patch.object(bridge, "_delegation_rows", _rows_in_lockstep), \
                 patch.object(bridge, "_delegation_notify", _fake_notify):
                await asyncio.gather(
                    bridge._delegation_codex_completed(TID, "failed", "炸了"),
                    bridge._delegation_codex_completed(TID, "failed", "炸了"),
                )

        asyncio.run(asyncio.wait_for(run(), timeout=30))
        self.assertEqual(self._status(), "failed")
        self.assertEqual(notified, [(DLG_ID, "failed")],
                         f"回流/通知發生了不只一次:{notified}")

    def test_update_guard_is_enforced_in_sql(self):
        """守門本體:`expect_status` 不合就是 rowcount=0,不准寫進去。"""
        self.assertTrue(bridge._delegation_update(
            DLG_ID, expect_status="running", status="idle",
            updated_at=time.time()))
        self.assertEqual(self._status(), "idle")
        self.assertFalse(bridge._delegation_update(
            DLG_ID, expect_status="running", status="failed",
            updated_at=time.time()),
            "狀態已經不是 running,這次 UPDATE 必須落空")
        self.assertEqual(self._status(), "idle", "落空的 UPDATE 不准改到列")
        # 不帶 expect_status 時行為不變(其他呼叫點照舊)。
        self.assertTrue(bridge._delegation_update(
            DLG_ID, status="archived", updated_at=time.time()))
        self.assertEqual(self._status(), "archived")


if __name__ == "__main__":
    unittest.main()
