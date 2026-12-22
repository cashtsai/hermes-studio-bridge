"""Guest links(HMAC 零存儲)+ usage summary(2026-11-04,t3code #6/#8)。"""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="guest-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class TestGuestToken(unittest.TestCase):
    def test_binary_secret_is_not_rotated_when_edges_are_whitespace(self):
        key = b"\t" + bytes(range(30)) + b"\n"
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(bridge, "_GUEST_SECRET_PATH", Path(tmp) / "secret"), \
                patch.object(bridge.secrets, "token_bytes", side_effect=[key, b"x" * 32]) as generate:
            token, _ = bridge._guest_token_make("codex:binary", 3600)
            self.assertEqual(bridge._guest_token_verify(token), "codex:binary")
            generate.assert_called_once_with(32)
            self.assertEqual(bridge._GUEST_SECRET_PATH.read_bytes(), key)

    def test_longer_preexisting_key_keeps_legacy_signature_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            path.write_bytes(b"k" * 48 + b"\n")
            with patch.object(bridge, "_GUEST_SECRET_PATH", path):
                self.assertEqual(bridge._guest_secret(), b"k" * 48)

    def test_roundtrip_and_tamper(self):
        tok, exp = bridge._guest_token_make("codex:abc", 3600)
        self.assertEqual(bridge._guest_token_verify(tok), "codex:abc")
        self.assertGreater(exp, time.time())
        # 竄改 payload → None
        body, sig = tok.split(".", 1)
        bad = body[:-2] + ("AA" if not body.endswith("AA") else "BB") + "." + sig
        self.assertIsNone(bridge._guest_token_verify(bad))
        self.assertIsNone(bridge._guest_token_verify("garbage"))

    def test_expired_token_rejected(self):
        tok, _ = bridge._guest_token_make("codex:abc", -10)
        self.assertIsNone(bridge._guest_token_verify(tok))

    def test_secret_rotation_kills_all(self):
        tok, _ = bridge._guest_token_make("codex:abc", 3600)
        self.assertIsNotNone(bridge._guest_token_verify(tok))
        bridge._guest_revoke_all()
        self.assertIsNone(bridge._guest_token_verify(tok))

    def test_revoke_all_keeps_new_links_working(self):
        old, _ = bridge._guest_token_make("codex:old", 3600)
        bridge._guest_revoke_all()
        new, _ = bridge._guest_token_make("codex:new", 3600)
        self.assertIsNone(bridge._guest_token_verify(old))
        self.assertEqual(bridge._guest_token_verify(new), "codex:new")

    def test_html_escapes(self):
        # E3 互動版後頁面自帶輪詢 <script>,斷言鎖定「使用者內容」本身
        # 不得以原始 HTML 出現(轉義鐵律不變)。
        html = bridge._guest_html("s", [
            {"role": "assistant", "body": {"text": "<script>alert(1)</script>"}}])
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)


class TestUsageSummary(unittest.TestCase):
    def setUp(self):
        # 本測試斷言**絕對**計數,但 event_log 在行程共用的 CANON_DB ——
        # 全套裡前面的檔(cx_send_queue 等)也寫 codex 回合事件,不清場
        # 就會數到別人的帳(2026-11-29 全套紅的原因之一)。
        import sqlite3 as _sq
        with _sq.connect(bridge.CANON_DB) as con:
            con.execute("DELETE FROM event_log")

    def test_counts_by_provider(self):
        bridge._event_append("codex:u1", "turn", {"state": "begin"})
        bridge._event_append("codex:u1", "turn", {"state": "end"})
        bridge._event_append("codex:u1", "card.milestone", {"card": {}})
        bridge._event_append("xcash", "message.upsert", {"message": {}})
        import asyncio

        class _Req:
            url = type("_U", (), {"path": "/test"})()
            client = None    # 限流路徑會讀 request.client(同倉替身慣例)
            headers = {"authorization": "Bearer test-unit-token"}
            query_params = {}

        out = asyncio.run(bridge.usage_summary(_Req(), window="7d"))
        provs = {p["provider"]: p for p in out["providers"]}
        self.assertEqual(provs["codex"]["turns"], 1)      # begin+end = 1 回合
        self.assertEqual(provs["codex"]["messages"], 1)
        self.assertEqual(provs["hermes"]["messages"], 1)
        self.assertIsNone(out["total"]["tokens_in"], "沒有的數字要誠實 null")


if __name__ == "__main__":
    unittest.main()
