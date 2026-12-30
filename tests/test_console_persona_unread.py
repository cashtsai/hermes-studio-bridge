"""Persona metadata and scoped receipts share the existing durable cursor."""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge
from fastapi.testclient import TestClient


class PersonaReadTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(bridge, "CANON_DB", os.path.join(tmp, "canon.db")))
        self.enterContext(patch.object(bridge, "PERSONAS", {"reader": ("Reader", tmp)}))
        self.enterContext(patch.object(bridge, "_PERSONA_READ_STATE_CACHE", {}))
        self.enterContext(patch.object(bridge, "_CONSOLE_GRANTS", {}))
        self.enterContext(patch.object(bridge, "_console_uses_relay_policy", return_value=False))
        self.token = "pdev-unread-test"
        self.enterContext(patch.dict(bridge._DEVICE_TOKENS, {self.token: {
            "scope": "console-remote", "last_seen": time.time(), "expires": time.time() + 600}}))
        bridge._canon_init()
        self.http = TestClient(bridge.app)
        self.addCleanup(self.http.close)
        self.headers = {"Authorization": "Bearer " + self.token}

    def message(self, mid, ts, role="assistant"):
        return bridge._event_append("reader", "message.upsert", {"message": {
            "id": mid, "ts": ts, "role": role, "content": "private message"}})

    def grant(self):
        rows = [{"id": "hermes:reader", "provider": "hermes", "capabilities": ["replay", "follow"],
                 "read_state": bridge._persona_read_state("reader")}]
        bridge._console_remote_list(rows, self.token, time.monotonic(), [])
        return rows[0]

    def post(self, **body):
        return self.http.post("/app/v2/sessions/hermes:reader/read", headers=self.headers,
                              json={"last_read_ts": 100, **body})

    def test_content_free_snapshot_and_late_edit(self):
        first = self.message("first", 100)
        latest = self.message("latest", 200)
        self.message("self", 300, "user")
        self.message("tool", 400, "tool")
        self.message("first", 100)  # Old edit must not replace the latest inbound.
        snapshot = bridge._persona_read_state("reader")
        self.assertEqual(snapshot["incoming_seq"], latest)
        self.assertEqual(snapshot["incoming_ts"], 200)
        self.assertEqual(snapshot["last_message_ts"], 300)
        self.assertNotIn("private", str(snapshot))
        snapshot["last_read_seq"] = first
        self.assertEqual(bridge._persona_read_state("reader")["last_read_seq"], 0)

    def test_remote_receipt_is_persisted_and_idempotent(self):
        self.message("first", 100)
        self.assertIn("read_cursor", self.grant()["capabilities"])
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["global"]["last_read_ts"], 100)
        self.assertEqual(response.json()["read_state"]["last_read_ts"], 100)
        version = response.json()["read_state"]["version"]
        self.assertFalse(self.post().json()["moved"])
        self.assertEqual(bridge._persona_read_state("reader")["version"], version)
        self.assertEqual(len(bridge._read_cursor_rows("reader")), 1)

    def test_receipt_requires_current_grant_and_cannot_select_another_session(self):
        self.message("first", 100)
        self.assertEqual(self.post().status_code, 403)
        self.grant()
        for body in [{"session": "someone-else"}, {"last_read_seq": 900},
                     {"last_read_ts": 0}, {"last_read_ts": "nan"}]:
            self.assertEqual(self.post(**body).status_code, 400)
        self.assertEqual(self.http.post("/app/v2/read", headers=self.headers,
                                       json={"session": "reader"}).status_code, 403)
        self.assertEqual(self.http.get("/app/v2/events", headers=self.headers).status_code, 403)
        self.assertEqual(bridge._read_cursor_rows("reader"), [])

    def test_future_timestamp_is_clamped_not_rejected(self):
        """2026-12-26(#49):console 送話瞬間的樂觀卡片 ts 常比伺服器落庫快幾十
        毫秒,拒絕它會讓前端失敗閂鎖死整條 read-sync(未讀永遠清不掉)。超前的
        ts 鉗到 last_message_ts;游標永遠不可能超過真實訊息。"""
        self.message("first", 100)
        self.grant()
        response = self.post(last_read_ts=100.05)   # 典型 race:快 50ms
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["global"]["last_read_ts"], 100)
        response = self.post(last_read_ts=10000)    # 離譜超前也只是鉗制,不鎖前端
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["global"]["last_read_ts"], 100)
        self.assertEqual(bridge._persona_read_state("reader")["last_read_ts"], 100)

    def test_timestamp_read_does_not_clear_newer_message(self):
        # 兩則內容必須不同:同文十分鐘內是去重雙胞胎,#122 起不算未讀。
        self.message("first", 100)
        self.msg("new", 200, "後到的這一則是全新內容")
        self.grant()
        self.assertEqual(self.post().status_code, 200)
        snapshot = bridge._persona_read_state("reader")
        self.assertGreater(snapshot["incoming_ts"], snapshot["last_read_ts"])

    def msg(self, mid, ts, content, role="assistant"):
        return bridge._event_append("reader", "message.upsert", {"message": {
            "id": mid, "ts": ts, "role": role, "content": content}})

    def read_at(self, ts):
        bridge._read_cursor_write({"session": "reader", "device_id": "d1",
                                   "last_read_ts": ts})

    def test_dedup_twin_does_not_stick_unread(self):
        """#122 曹植實case:同一則回覆的 canonical 全文副本 ts 比可見卡片晚,
        client 回報可見卡片 ts 後,去重雙胞胎不得再算未讀。"""
        seen = self.msg("tg-1", 100, "善彰,稿件沒有復活,是審稿紀錄沒結案。")
        self.msg("canon-1", 100.2, "\n\n善彰,稿件沒有復活,是審稿紀錄沒結案。")
        self.read_at(100)
        snap = bridge._persona_read_state("reader")
        self.assertLessEqual(snap["incoming_ts"], snap["last_read_ts"])
        self.assertEqual(snap["incoming_seq"], seen)
        # last_message_ts 維持 raw 語意(clamp 上限不受影響)
        self.assertEqual(snap["last_message_ts"], 100.2)

    def test_genuinely_new_message_still_unread_after_twin(self):
        self.msg("tg-1", 100, "第一句話的內容在此")
        self.msg("canon-1", 100.2, "第一句話的內容在此\n")
        new = self.msg("canon-2", 101, "完全不同的新內容來了")
        self.read_at(100)
        snap = bridge._persona_read_state("reader")
        self.assertEqual(snap["incoming_seq"], new)
        self.assertGreater(snap["incoming_ts"], snap["last_read_ts"])

    def test_prefix_segment_twin_is_shadowed(self):
        """鏡像分段:已讀短段是後到全文的前綴(覆蓋率路徑,非完全相等)。"""
        short = "善彰,這一段內容夠長才能通過覆蓋率守門的二十四字下限檢查。"
        self.msg("tg-1", 100, short)
        self.msg("canon-1", 100.3, short + "後半段補充說明文字一大串。" * 5)
        self.read_at(100)
        snap = bridge._persona_read_state("reader")
        self.assertLessEqual(snap["incoming_ts"], snap["last_read_ts"])


if __name__ == "__main__":
    unittest.main()
