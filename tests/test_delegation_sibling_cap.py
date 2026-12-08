"""同父併發 running 子單 ≤ 3 的閘門,必須由 SQL 自己擋 —— 不是記憶體前檢。

## 為什麼要這條(還 15170d6 誠實記下的 TOCTOU)

`app_delegation_create` 的子額檢查長這樣:

    sib_rows = await to_thread(_delegation_rows)       # ← 數
    if running_children >= 3: raise 429
    ... codex thread/start + start_turn ...            # ← 數秒,好幾個 await
    ... 或 ccsess new + _cc_wait_ready + 貼字 ...
    await to_thread(_delegation_insert, row)           # ← 寫

「數」與「寫」之間隔著**整個 provider spawn**。兩張同父的派工單同時進來,
會雙雙通過前檢(都看到 2 < 3)、雙雙 spawn、雙雙寫進去 —— 閘門等於不存在,
而這道閘門的用途正是防「CC↔CX 互派炸鏈」。

15170d6 的 commit 把它記成「既有窗口,本次沒放大也沒修 —— 要修得在 DB 層
加唯一性/計數約束」。這一輪就是那條債:把計數做進 **INSERT 自己的 WHERE
子句**,誰的 rowcount=1 就是誰拿到額度。程式碼層的檢查擋不住這種窗口,只有
「數」與「寫」落在同一個 SQL 語句裡才是原子的。

前檢**留著**:它讓超額的請求在 spawn 之前就被拒,不會白開一條 provider
session。它只是不再是唯一防線。

## 這一檔驗什麼

1. 閘門本體:第 4 張同父 running 子單寫不進去(rowcount=0)。
2. 併發:兩條執行緒同時擠最後一個額度 → 只有一個落地。
3. 反向驗證:把 `max_running_siblings` 拿掉(= 改動前的行為)→ 兩個都落地,
   確認上面那條不是假綠。
4. 遷移:`parent_delegation` 從 meta JSON 回填,而且**壞 JSON 不會把
   migration 炸掉** —— 這張表 2026-07 就在跑,現場的 meta 形狀換過好幾次。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="delegation-sibcap-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

# 安全閂:本檔會 INSERT/DELETE canonical 的 delegations 表。
assert not any(bridge.CANON_DB.startswith(_root + os.sep) or bridge.CANON_DB == _root
               for _root in _isolation.PRODUCTION_ROOTS.values()), \
    f"CANON_DB={bridge.CANON_DB} 指向 production;絕不在這上面跑 fixture"

PARENT = "dlg-parent-sibcap"
PREFIX = "dlg-sibcap-"


def _row(did: str, parent: str = PARENT, status: str = "running") -> dict:
    now = time.time()
    return {
        "id": did,
        "work_order": f"WO-{did.upper()}",
        "parent_persona": "xcash",
        "provider": "codex",
        "title": "子單",
        "objective": "跑一下",
        "status": status,
        "created_at": now,
        "updated_at": now,
        "meta": {"parent_delegation": parent, "depth": 1},
    }


def _count_running(parent: str = PARENT) -> int:
    con = sqlite3.connect(bridge.CANON_DB, timeout=30)
    try:
        return con.execute(
            "SELECT COUNT(*) FROM delegations WHERE parent_delegation=? "
            "AND status='running'", (parent,)).fetchone()[0]
    finally:
        con.close()


class DelegationSiblingCapTest(unittest.TestCase):

    def setUp(self):
        self._wipe()
        self.addCleanup(self._wipe)

    @staticmethod
    def _wipe():
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        con.execute("DELETE FROM delegations WHERE id LIKE ?", (PREFIX + "%",))
        con.commit()
        con.close()

    def test_fourth_running_sibling_is_refused_by_sql(self):
        """閘門本體:前三個寫得進去,第四個 rowcount=0。"""
        cap = bridge.DELEGATION_MAX_RUNNING_SIBLINGS
        landed = [
            bridge._delegation_insert(_row(f"{PREFIX}{i}"),
                                      max_running_siblings=cap)
            for i in range(cap + 2)
        ]
        self.assertEqual(landed, [True] * cap + [False] * 2,
                         f"閘門沒有在第 {cap + 1} 個擋下來:{landed}")
        self.assertEqual(_count_running(), cap)

    def test_non_running_siblings_do_not_consume_quota(self):
        """閘門只數 running —— 已完成/失敗的子單不占額度。"""
        cap = bridge.DELEGATION_MAX_RUNNING_SIBLINGS
        for i in range(5):
            self.assertTrue(bridge._delegation_insert(
                _row(f"{PREFIX}done{i}", status="idle"),
                max_running_siblings=cap))
        self.assertTrue(bridge._delegation_insert(
            _row(f"{PREFIX}live"), max_running_siblings=cap))
        self.assertEqual(_count_running(), 1)

    def test_top_level_delegations_are_not_capped(self):
        """沒有父委派(人手派工)不受子額限制 —— 空 parent 不准被當成一個桶。"""
        cap = bridge.DELEGATION_MAX_RUNNING_SIBLINGS
        for i in range(cap + 3):
            row = _row(f"{PREFIX}top{i}", parent="")
            row["meta"] = {"depth": 0}
            self.assertTrue(bridge._delegation_insert(
                row, max_running_siblings=cap),
                "頂層派工被子額閘門擋住了")

    def test_concurrent_inserts_only_one_wins(self):
        """兩條執行緒同時擠最後一個額度 → 只有一個落地。

        cap 設 1:兩邊都在 barrier 上集合,同時進 INSERT,正是前檢通過之後
        「spawn 完回來寫」的那一刻。
        """
        barrier = threading.Barrier(2, timeout=10)
        results: list = []
        lock = threading.Lock()

        def attempt(idx: int):
            row = _row(f"{PREFIX}race{idx}")
            barrier.wait()
            ok = bridge._delegation_insert(row, max_running_siblings=1)
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
            self.assertFalse(t.is_alive(), "INSERT 卡住沒回來")
        self.assertEqual(sorted(results), [False, True],
                         f"兩個同父 INSERT 不是剛好一個贏:{results}")
        self.assertEqual(_count_running(), 1)

    def test_without_the_guard_both_land(self):
        """反向驗證:`max_running_siblings=0` = 改動前的行為 → 兩個都落地。

        少了這條,上面那條併發測試可能只是「碰巧沒撞上」而不是守門有效。
        """
        barrier = threading.Barrier(2, timeout=10)
        results: list = []
        lock = threading.Lock()

        def attempt(idx: int):
            row = _row(f"{PREFIX}noguard{idx}")
            barrier.wait()
            ok = bridge._delegation_insert(row)      # 不設閘門
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(results, [True, True])
        self.assertEqual(_count_running(), 2,
                         "沒有閘門時本來就該兩個都進去 —— 否則上面那條測的"
                         "不是閘門,是別的東西")


class DelegationParentColumnMigrationTest(unittest.TestCase):
    """遷移要能跑在**現場資料**上:parent_delegation 從 meta JSON 回填,
    而且壞 JSON / NULL / 非 dict 都不准讓 `_canon_init` 炸掉。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="delegation-migrate-")
        self.db = os.path.join(self.dir, "canonical.db")

    def _seed_old_shape(self) -> None:
        """造一張**沒有 parent_delegation 欄位**的舊表 + 四種現場 meta。"""
        con = sqlite3.connect(self.db, timeout=30)
        # 這是 2026-12-07 之前的 CREATE TABLE 原文(逐字抄,只少
        # parent_delegation 那一行)—— 刻意不簡化欄位:簡化過的 fixture 會
        # 讓後面那幾句 CREATE INDEX 找不到欄位,測到的就不是遷移本身。
        con.execute("""CREATE TABLE delegations(
            id TEXT PRIMARY KEY,
            work_order TEXT UNIQUE,
            parent_persona TEXT NOT NULL,
            parent_session TEXT,
            created_via TEXT,
            provider TEXT NOT NULL,
            title TEXT,
            objective TEXT,
            cwd TEXT,
            status TEXT,
            provider_session_id TEXT,
            codex_thread_id TEXT,
            cc_session_name TEXT,
            created_at REAL,
            updated_at REAL,
            last_error TEXT,
            meta TEXT,
            task_code TEXT,
            subtask_code TEXT)""")
        rows = [
            ("good", "WO-GOOD", json.dumps({"parent_delegation": "dlg-p1"})),
            ("badjson", "WO-BAD", "{not json at all"),
            ("nullmeta", "WO-NULL", None),
            ("emptymeta", "WO-EMPTY", "{}"),
            ("listmeta", "WO-LIST", "[1,2,3]"),
            ("nonstr", "WO-NONSTR", json.dumps({"parent_delegation": 17})),
        ]
        for did, wo, meta in rows:
            con.execute("INSERT INTO delegations(id, work_order, parent_persona,"
                        " provider, status, meta) VALUES(?,?,?,?,?,?)",
                        (did, wo, "xcash", "codex", "running", meta))
        con.commit()
        con.close()

    def test_migration_backfills_and_survives_live_shaped_data(self):
        self._seed_old_shape()
        cols_before = [r[1] for r in sqlite3.connect(self.db)
                       .execute("PRAGMA table_info(delegations)").fetchall()]
        self.assertNotIn("parent_delegation", cols_before,
                         "前提沒成立:這張表本來就該是舊形狀")

        with patch.object(bridge, "CANON_DB", self.db):
            bridge._canon_init()          # 不准丟例外

        con = sqlite3.connect(self.db, timeout=30)
        try:
            cols = [r[1] for r in con.execute(
                "PRAGMA table_info(delegations)").fetchall()]
            self.assertIn("parent_delegation", cols)
            got = dict(con.execute(
                "SELECT id, parent_delegation FROM delegations").fetchall())
        finally:
            con.close()
        self.assertEqual(got["good"], "dlg-p1", "好 JSON 沒被回填")
        for did in ("badjson", "nullmeta", "emptymeta", "listmeta", "nonstr"):
            self.assertIsNone(got[did],
                              f"{did} 應該留 NULL(= 沒有父委派),"
                              f"實際 {got[did]!r}")

    def test_migration_is_idempotent(self):
        """重跑不准炸、也不准把已回填的值刷掉(ALTER 只跑一次)。"""
        self._seed_old_shape()
        with patch.object(bridge, "CANON_DB", self.db):
            bridge._canon_init()
            bridge._canon_init()
        con = sqlite3.connect(self.db, timeout=30)
        try:
            row = con.execute("SELECT parent_delegation FROM delegations "
                              "WHERE id='good'").fetchone()
        finally:
            con.close()
        self.assertEqual(row[0], "dlg-p1")


if __name__ == "__main__":
    unittest.main()
