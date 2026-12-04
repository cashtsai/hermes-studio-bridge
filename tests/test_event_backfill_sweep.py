"""事件副本對帳回填(§3.3 契約修補,2026-12-04)。

病根:_event_append fail-open(event_log 寫壞不拖垮 canonical 熱路徑),
唯一自癒是合併掃描的「最後 limit 筆」窗 —— 洞滑出窗就永久失修。實測
2026-12-04 有 123 筆 2026-06/07 的 canonical 訊息在 event_log 完全缺席,
since_seq=0 冷重放重建不了完整歷史。

釘死四件事:
  1. canonical 有、event_log 沒有 → 回填補上(message.upsert,app 鍵)。
  2. 冪等:重跑第二次 = 0 筆,不產生重複事件。
  3. exact-key 語意:同 id 的新修訂(status/content 變)缺席也要補 ——
     LIKE 'app:{id}:%' 的寬鬆比對會漏掉這種。
  4. 絕不 raise:DB 壞掉只回 0 + 留 log,不准拖垮啟動。
"""
import _isolation  # noqa: F401
import os
import sqlite3
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="evtbf-canon-")
os.environ["POCKET_CANON_DB"] = os.path.join(_TMP, "canonical.db")
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


def _event_rows(session: str):
    con = sqlite3.connect(bridge.CANON_DB)
    try:
        return con.execute(
            "SELECT external_id FROM event_log "
            "WHERE session=? AND type='message.upsert' ORDER BY id",
            (session,)).fetchall()
    finally:
        con.close()


def _delete_events(session: str, like: str) -> None:
    """模擬 fail-open 留下的洞:canonical 在、event_log 的鏡射不見了。"""
    con = sqlite3.connect(bridge.CANON_DB)
    try:
        con.execute("DELETE FROM event_log WHERE session=? AND external_id LIKE ?",
                    (session, like))
        con.commit()
    finally:
        con.close()


class TestEventBackfillSweep(unittest.TestCase):
    def test_backfills_missing_and_is_idempotent(self):
        sess = "bf-sess-1"
        mids = []
        for i in range(5):
            mid, ok = bridge._canon_add(sess, "assistant", f"msg {i}", push=False)
            self.assertTrue(ok)
            mids.append(mid)
        self.assertEqual(len(_event_rows(sess)), 5)

        # 挖洞:丟掉其中兩筆鏡射(canonical 不動)。
        _delete_events(sess, f"app:{mids[1]}:%")
        _delete_events(sess, f"app:{mids[3]}:%")
        self.assertEqual(len(_event_rows(sess)), 3)

        n = bridge._event_backfill_missing(sess)
        self.assertEqual(n, 2)
        keys = {r[0] for r in _event_rows(sess)}
        for mid in mids:
            self.assertTrue(any(k.startswith(f"app:{mid}:") for k in keys),
                            f"canonical 訊息 {mid} 回填後仍缺席")

        # 冪等:無洞時重跑 = 0,總筆數不變。
        self.assertEqual(bridge._event_backfill_missing(sess), 0)
        self.assertEqual(len(_event_rows(sess)), 5)

        # 回填的事件要能從 since_seq=0 重放讀回來(§3.3 契約)。
        evs = bridge._event_since(sess, 0)
        replayed_ids = {e["data"]["message"]["id"] for e in evs
                        if e["type"] == "message.upsert"}
        self.assertEqual(replayed_ids, set(mids))

    def test_exact_key_catches_missing_revision(self):
        """同 id 的新修訂缺席也要補:寬鬆的 LIKE 'app:{id}:%' 會因為舊修訂
        還在而誤判「已鏡射」。"""
        sess = "bf-sess-2"
        mid, ok = bridge._canon_add(sess, "assistant", "draft", push=False,
                                    status="streaming")
        self.assertTrue(ok)
        # 同 id 改稿(INSERT OR REPLACE)→ 第二個鍵。
        mid2, ok2 = bridge._canon_add(sess, "assistant", "final", mid=mid,
                                      push=False, status="done")
        self.assertTrue(ok2)
        self.assertEqual(mid2, mid)
        self.assertEqual(len(_event_rows(sess)), 2)

        # 挖掉**新修訂**的鏡射:舊修訂(draft)還在,canonical 現值是 final。
        final_key = bridge._event_msg_key({
            "id": mid, "role": "assistant", "status": "done",
            "content": "final", "source": "app"})
        _delete_events(sess, final_key)
        self.assertEqual(len(_event_rows(sess)), 1)

        n = bridge._event_backfill_missing(sess)
        self.assertEqual(n, 1)
        keys = {r[0] for r in _event_rows(sess)}
        self.assertIn(final_key, keys)

    def test_never_raises_on_broken_db(self):
        """對帳是加分項:查詢炸掉只回 0,不准把例外帶回啟動路徑。"""
        real = bridge._canon_messages

        def boom(session, limit=200):  # noqa: ARG001
            raise RuntimeError("simulated canonical read failure")

        bridge._canon_messages = boom
        try:
            self.assertEqual(bridge._event_backfill_missing("bf-sess-3"), 0)
        finally:
            bridge._canon_messages = real

    def test_empty_session_is_noop(self):
        self.assertEqual(bridge._event_backfill_missing("bf-sess-empty"), 0)


if __name__ == "__main__":
    unittest.main()
