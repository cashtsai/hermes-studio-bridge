"""跨會話對話內容全文搜尋(工單 #30 P1-1)的守門。

這一檔盯三件**會安靜壞掉**的事:

1. **摺疊規則與前端一致** —— 後端用一套正規化、前端 `foldSearchText` 用另一套,
   症狀不是「搜不到」而是「後端說有命中、前端高亮不到那個字」。ASCII 快路徑
   是為了速度加的,它必須與慢路徑等價,否則同一個字串大小寫不同就分岔。
2. **絕不冷載** —— 搜尋只准掃已經常駐的卡片庫。一旦有人把
   `_v2_card_store` 接進來,一次查詢就會把十幾條歷史會話的 digest 叫醒
   (而且 `_v2_card_store` 還兼著訪客輪詢的存在性判斷)。
3. **片段不准切壞字** —— 摺疊後的索引拿回原文切是 NFKD 的經典陷阱
   (「が」1 字 → 2 碼元),切錯位置會吐出半個字。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="v2-search-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import bridge  # noqa: E402


class _FakeStore:
    """只長出 `_search_scan_store` 會碰到的兩個面:`order` 與 `cards`。"""

    def __init__(self, rows):
        self.order = [r[0] for r in rows]
        self.cards = {cid: {"id": cid, "role": role, "ts": ts,
                            "body": {"text": text}}
                      for cid, role, ts, text in rows}


class TestFold(unittest.TestCase):
    def test_ascii_fast_path_matches_slow_path(self):
        """快路徑只是省時間,不准改變結果。"""
        for s in ["Hello World", "POCKET", "a-b_c.d", "", "MiXeD123"]:
            slow = bridge.unicodedata.normalize(
                "NFKC", "".join(
                    ch for ch in bridge.unicodedata.normalize("NFKD", s)
                    if bridge.unicodedata.category(ch)[0] != "M")).lower()
            self.assertEqual(bridge._search_fold(s), slow, s)

    def test_fullwidth_and_combining(self):
        # 全形 → 半形(「ＣＣ」要搜得到 CC)
        self.assertEqual(bridge._search_fold("ＰＯＣＫＥＴ"), "pocket")
        # 組合記號:é 的兩種寫法互搜
        self.assertEqual(bridge._search_fold("cafe\u0301"),
                         bridge._search_fold("café"))
        # 片假名濁音的兩種寫法互搜(去掉濁點後同形)
        self.assertEqual(bridge._search_fold("か\u3099"),
                         bridge._search_fold("が"))

    def test_terms_split_on_fullwidth_space(self):
        # U+3000 在 NFKC 後變半形空白 → 切得開
        self.assertEqual(bridge._search_terms("abc\u3000def"), ["abc", "def"])
        self.assertEqual(bridge._search_terms("   "), [])


class TestMatchAndSnippet(unittest.TestCase):
    def test_all_terms_required(self):
        folded = bridge._search_fold("改 bridge.py 的搜尋端點")
        self.assertGreaterEqual(
            bridge._search_hit_at(folded, ["bridge.py", "搜尋"]), 0)
        self.assertEqual(
            bridge._search_hit_at(folded, ["bridge.py", "不存在"]), -1)
        self.assertEqual(bridge._search_hit_at(folded, []), -1)

    def test_snippet_is_valid_text_around_hit(self):
        body = "前" * 300 + "關鍵字" + "後" * 300
        snip = bridge._search_snippet(body, ["關鍵字"])
        self.assertIn("關鍵字", snip)
        self.assertTrue(snip.startswith("…") and snip.endswith("…"))
        self.assertLess(len(snip), 300)

    def test_snippet_does_not_split_decomposed_chars(self):
        """NFKD 陷阱:摺疊後索引 ≠ 原文索引。片段必須仍是合法可讀的原文。"""
        body = "x" * 50 + "が" * 20 + "needle" + "y" * 50
        snip = bridge._search_snippet(body, ["needle"])
        self.assertIn("needle", snip)
        # 原文裡的「が」要原樣出現,不能變成「か」+ 孤立濁點
        self.assertNotIn("\u3099", snip)

    def test_snippet_falls_back_to_head(self):
        snip = bridge._search_snippet("短短一句", ["搜不到的詞"])
        self.assertEqual(snip, "短短一句")


class TestScanStore(unittest.TestCase):
    def test_newest_first_and_per_session_cap(self):
        rows = [(f"c{i}", "assistant", 1000 + i, f"命中 needle 第 {i} 筆")
                for i in range(12)]
        hits = bridge._search_scan_store("cc2:x", _FakeStore(rows), ["needle"])
        self.assertEqual(len(hits), bridge._SEARCH_PER_SESSION)
        self.assertEqual(hits[0]["card_id"], "c11", "新的要在前")
        self.assertEqual(hits[0]["source"], "cards")
        self.assertTrue(all(h["card_id"] for h in hits),
                        "卡片來源一定要有 card_id,前端才能捲到那張卡")

    def test_fallback_text_is_searched(self):
        store = _FakeStore([("c1", "user", 1, "")])
        store.cards["c1"]["body"] = {"text": "", "fallback_text": "藏在備援文字"}
        hits = bridge._search_scan_store("cc2:x", store, ["備援"])
        self.assertEqual(len(hits), 1)

    def test_attachment_paths_not_searched(self):
        """只搜使用者看得到的字 —— 搜得到但點進去看不到比搜不到更困惑。"""
        store = _FakeStore([("c1", "user", 1, "看得到的字")])
        store.cards["c1"]["body"]["attachments"] = [
            {"path": "/tmp/secret-needle.png"}]
        self.assertEqual(
            bridge._search_scan_store("cc2:x", store, ["needle"]), [])


class TestScanTranscript(unittest.TestCase):
    def _write(self, lines):
        path = os.path.join(_TMP, "t.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for line in lines:
                f.write(line + "\n")
        return path

    def test_reads_user_and_assistant_text(self):
        path = self._write([
            json.dumps({"type": "user", "timestamp": "2026-12-01T00:00:00Z",
                        "message": {"content": "請改 needle 這段"}}),
            json.dumps({"type": "assistant", "timestamp": "2026-12-02T00:00:00Z",
                        "message": {"content": [
                            {"type": "text", "text": "已經改好 needle 了"}]}}),
        ])
        hits = bridge._search_scan_transcript("cc2:x", path, ["needle"])
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["role"], "assistant", "新的在前")
        self.assertEqual(hits[0]["source"], "transcript")
        self.assertEqual(hits[0]["card_id"], "",
                         "transcript 命中沒有卡片,不准假造 card_id")
        self.assertGreater(hits[0]["ts"], 0)

    def test_tool_payload_hit_is_not_a_conversation_hit(self):
        """整行粗篩會命中工具參數 —— 那不是「對話內容」,不算。"""
        path = self._write([
            json.dumps({"type": "assistant", "timestamp": "2026-12-01T00:00:00Z",
                        "message": {"content": [
                            {"type": "tool_use", "name": "Bash",
                             "input": {"command": "grep needle x"}}]}}),
        ])
        self.assertEqual(
            bridge._search_scan_transcript("cc2:x", path, ["needle"]), [])

    def test_other_event_types_skipped(self):
        path = self._write([
            json.dumps({"type": "summary", "summary": "needle 的摘要"}),
        ])
        self.assertEqual(
            bridge._search_scan_transcript("cc2:x", path, ["needle"]), [])

    def test_missing_file_is_empty_not_error(self):
        self.assertEqual(
            bridge._search_scan_transcript(
                "cc2:x", os.path.join(_TMP, "nope.jsonl"), ["needle"]), [])

    def test_garbage_line_does_not_abort_the_scan(self):
        path = self._write([
            "{needle 這行不是合法 json",
            json.dumps({"type": "user", "timestamp": "2026-12-01T00:00:00Z",
                        "message": {"content": "needle 在好行裡"}}),
        ])
        hits = bridge._search_scan_transcript("cc2:x", path, ["needle"])
        self.assertEqual(len(hits), 1)

    def test_truncated_head_line_dropped(self):
        """只讀尾端 → 第一行一定是半行,丟掉它才不會解析到壞 json。"""
        big = json.dumps({"type": "user", "timestamp": "2026-12-01T00:00:00Z",
                          "message": {"content": "needle " + "x" * 200}})
        path = self._write([big] * 200)
        with patch.object(bridge, "_SEARCH_TRANSCRIPT_TAIL", 500):
            hits = bridge._search_scan_transcript("cc2:x", path, ["needle"])
        self.assertTrue(hits, "尾端應該還是搜得到")
        self.assertTrue(all("needle" in h["snippet"] for h in hits))


class TestEndpoint(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app)
        self.auth = {"Authorization": f"Bearer {bridge.BRIDGE_TOKEN}"}

    def _get(self, qs, stores=(), targets=()):
        with patch.object(bridge, "_search_resident_stores",
                          lambda: list(stores)), \
             patch.object(bridge.cc_sdk, "enabled", lambda: False):
            return self.client.get(f"/app/v2/search?{qs}", headers=self.auth)

    def test_requires_auth(self):
        r = self.client.get("/app/v2/search?q=needle")
        self.assertIn(r.status_code, (401, 403))

    def test_short_query_rejected(self):
        r = self._get("q=a")
        self.assertEqual(r.status_code, 400)
        # 錯誤體的形狀:{"detail", "error":{"code","message","detail"}}
        self.assertEqual(r.json()["error"]["code"], "QUERY_TOO_SHORT")

    def test_hits_sorted_newest_first_across_sessions(self):
        a = _FakeStore([("a1", "user", 100, "needle 舊的")])
        b = _FakeStore([("b1", "user", 900, "needle 新的")])
        r = self._get("q=needle", stores=[("cc2:a", a), ("codex:b", b)])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual([h["session_id"] for h in body["hits"]],
                         ["codex:b", "cc2:a"])
        self.assertEqual(body["scanned"]["stores"], 2)
        self.assertEqual(body["gaps"], [])
        self.assertFalse(body["truncated"])

    def test_limit_is_capped_and_truncation_is_reported(self):
        stores = [(f"cc2:s{i}", _FakeStore([(f"c{i}", "user", i, "needle")]))
                  for i in range(10)]
        body = self._get("q=needle&limit=3", stores=stores).json()
        self.assertEqual(len(body["hits"]), 3)
        self.assertTrue(body["truncated"],
                        "結果被截掉一定要講,否則「沒搜到」會被當成「沒有」")
        over = self._get("q=needle&limit=9999", stores=stores).json()
        self.assertLessEqual(len(over["hits"]), bridge._SEARCH_MAX_HITS)

    def test_one_broken_store_becomes_a_gap_not_a_500(self):
        class Boom:
            @property
            def order(self):
                raise RuntimeError("壞掉的 store")
        good = _FakeStore([("g1", "user", 5, "needle 還在")])
        body = self._get("q=needle",
                         stores=[("cc2:boom", Boom()), ("cc2:good", good)]).json()
        self.assertEqual([h["session_id"] for h in body["hits"]], ["cc2:good"])
        self.assertTrue(any("cc2:boom" in g for g in body["gaps"]))

    def test_never_cold_loads_a_card_store(self):
        """搜尋**不准**碰 `_v2_card_store` —— 它會冷載,而且兼著訪客輪詢的
        存在性判斷。接錯這條線的症狀是「搜一次就喚醒十幾條歷史會話」。"""
        calls = []

        async def spy(sid):
            calls.append(sid)
            return None
        with patch.object(bridge, "_v2_card_store", spy):
            self._get("q=needle",
                      stores=[("cc2:a", _FakeStore([("a1", "user", 1, "needle")]))])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
