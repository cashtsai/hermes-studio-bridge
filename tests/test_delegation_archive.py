"""delegation 封存(工單 #36)。

人格頁「任務」區列的是 canonical 的 delegations 表,之前**沒有任何收納機制**:
在 CX 封存底下的 codex thread 動不到 delegation 本體,11/18 的舊工單永遠掛著,
而 v2 archive op 對 delegation 回 PROVIDER_OP_UNSUPPORTED。

這一檔盯四件事:

1. **封存後 app 列表看不到、機制面照看**。`include_archived` 預設 True ——
   完成回流/watcher/配額記帳漏判 archived 列的話,封存一張 running 單它就
   永遠收不了尾;只有 app 的兩個列表走 False。方向反過來的話,漏接的新
   呼叫點會把活單藏死,所以預設必須是 True(漏接=退回舊行為)。
2. **封存不是單程票**:`/app/v2/archived` 列得出封存的 delegation
   (provider="delegation"),同一個 op 收 `{"archived": false}` 可復原。
3. **不管單子什麼狀態都封得掉**(idle/failed 的舊單正是主要客戶,
   `_delegation_update` 這一路不帶 expect_status)。
4. **查無此單回 404 SESSION_NOT_FOUND**,不是裸 500。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="dlg-archive-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import bridge  # noqa: E402

# 安全閂:本檔會 INSERT/UPDATE canonical 的 delegations 表。
assert not any(bridge.CANON_DB.startswith(_root + os.sep) or bridge.CANON_DB == _root
               for _root in _isolation.PRODUCTION_ROOTS.values()), \
    f"CANON_DB={bridge.CANON_DB} 指向 production;絕不在這上面跑 fixture"

HEADERS = {"Authorization": "Bearer test-unit-token"}
PREFIX = "dlg-arch-"


def _row(did: str, status: str = "idle") -> dict:
    now = time.time()
    return {
        "id": did,
        "work_order": f"WO-{did.upper()}",
        "parent_persona": "xcash",
        "provider": "codex",
        "title": "收納測試單",
        "objective": "驗封存",
        "status": status,
        "created_at": now,
        "updated_at": now,
        "meta": {},
    }


def _db_archived(did: str):
    con = sqlite3.connect(f"file:{bridge.CANON_DB}?mode=ro", uri=True, timeout=5)
    try:
        got = con.execute("SELECT COALESCE(archived,0) FROM delegations WHERE id=?",
                          (did,)).fetchone()
        return None if got is None else got[0]
    finally:
        con.close()


class TestDelegationArchive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        cls.client = TestClient(bridge.app)

    def setUp(self):
        con = sqlite3.connect(bridge.CANON_DB, timeout=30)
        try:
            con.execute("DELETE FROM delegations WHERE id LIKE ?", (PREFIX + "%",))
            con.commit()
        finally:
            con.close()

    def _post_archive(self, did: str, archived: bool):
        return self.client.post(f"/app/v2/sessions/delegation:{did}/archive",
                                headers=HEADERS, json={"archived": archived})

    def test_archive_hides_from_app_lists_only(self):
        did = PREFIX + "hide"
        self.assertTrue(bridge._delegation_insert(_row(did)))
        r = self._post_archive(did, True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["archived"])
        self.assertEqual(_db_archived(did), 1)

        # app 列表(include_archived=False)看不到
        hidden = bridge._delegation_rows(limit=200, include_archived=False)
        self.assertNotIn(did, {dict(x)["id"] for x in hidden})
        # 機制面(預設)照看 —— 這是方向性約定,反過來會把活單藏死
        seen = bridge._delegation_rows(limit=200)
        self.assertIn(did, {dict(x)["id"] for x in seen})

        # 兩個 app 列表函式真的走 False 這條路(釘端到端,不只釘底層參數)
        async def _fake_rt(row):
            return "idle"
        with patch.object(bridge, "_delegation_runtime_status", _fake_rt):
            v2 = asyncio.run(bridge._delegation_v2_sessions())
            v1 = asyncio.run(bridge._delegation_app_sessions())
        ids = {x["id"] for x in v2} | {x["id"] for x in v1}
        self.assertNotIn(f"delegation:{did}", ids)

    def test_round_trip_unarchive(self):
        did = PREFIX + "back"
        self.assertTrue(bridge._delegation_insert(_row(did)))
        self.assertEqual(self._post_archive(did, True).status_code, 200)
        r = self._post_archive(did, False)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["archived"])
        self.assertEqual(_db_archived(did), 0)
        back = bridge._delegation_rows(limit=200, include_archived=False)
        self.assertIn(did, {dict(x)["id"] for x in back})

    def test_archived_listing_has_restore_entry(self):
        did = PREFIX + "list"
        self.assertTrue(bridge._delegation_insert(_row(did)))
        self.assertEqual(self._post_archive(did, True).status_code, 200)
        rows = bridge._delegation_archived_v2_rows(50)
        hit = [x for x in rows if x["id"] == f"delegation:{did}"]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["provider"], "delegation")
        self.assertTrue(hit[0]["archived"])
        # 端點本身也吐得出來(封存不是單程票)
        r = self.client.get("/app/v2/archived", headers=HEADERS)
        self.assertEqual(r.status_code, 200, r.text)
        ids = {x.get("id") for x in r.json().get("sessions", [])}
        self.assertIn(f"delegation:{did}", ids)

    def test_archive_works_for_any_status(self):
        for st in ("idle", "failed", "running"):
            did = f"{PREFIX}st-{st}"
            self.assertTrue(bridge._delegation_insert(_row(did, status=st)))
            r = self._post_archive(did, True)
            self.assertEqual(r.status_code, 200, f"{st}: {r.text}")
            self.assertEqual(_db_archived(did), 1, st)

    def test_unknown_delegation_404(self):
        r = self._post_archive("dlg-no-such-row", True)
        self.assertEqual(r.status_code, 404)
        self.assertIn("SESSION_NOT_FOUND", r.text)

    def test_work_order_id_also_resolves(self):
        """_delegation_get 收 id 或 work_order —— 用工單號封存也要成立,
        且落盤的是真 id,不是把 work_order 當 id 寫出第二列。"""
        did = PREFIX + "wo"
        self.assertTrue(bridge._delegation_insert(_row(did)))
        r = self.client.post(
            f"/app/v2/sessions/delegation:WO-{did.upper()}/archive",
            headers=HEADERS, json={"archived": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["session_id"], f"delegation:{did}")
        self.assertEqual(_db_archived(did), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
