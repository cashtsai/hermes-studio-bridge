import _isolation  # noqa: F401 — isolate every persistent bridge store first

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
import acp_client
import bridge
import telegram_scope
import tg_outbound


class TelegramOwnerScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"POCKET_TELEGRAM_OWNER_ID": "12345"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.session = "test-owner-scope"
        self.personas = patch.dict(bridge.PERSONAS, {self.session: ("Test", str(self.home))})
        self.personas.start()
        self.addCleanup(self.personas.stop)
        self.now = time.time()
        with closing(sqlite3.connect(self.home / "state.db")) as con, con:
            con.executescript("""
                CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, chat_id TEXT,
                    chat_type TEXT, user_id TEXT, session_key TEXT, started_at REAL,
                    last_activity_at REAL, archived INT DEFAULT 0, model TEXT,
                    message_count INT DEFAULT 10, ended_at REAL);
                CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,
                    role TEXT, content TEXT, timestamp REAL, tool_name TEXT);
            """)
            fixtures = [
                ("owner-old", "telegram", "12345", "dm", "12345", "agent:main:telegram:dm:12345", 1),
                ("owner-current", "telegram", "12345", "dm", "12345", "agent:main:telegram:dm:12345", 2),
                ("other", "telegram", "67890", "dm", "67890", "agent:main:telegram:dm:67890", 3),
                ("group", "telegram", "-100", "group", "12345", "agent:main:telegram:group:-100", 4),
                ("legacy-owner", "telegram", None, None, "12345", None, 0),
                ("unknown", "telegram", None, None, None, None, 5),
                ("cron", "cron", None, None, None, None, 6),
            ]
            for sid, source, chat, kind, user, key, offset in fixtures:
                ts = self.now + offset
                con.execute("INSERT INTO sessions(id,source,chat_id,chat_type,user_id,session_key,started_at,last_activity_at,archived,model) VALUES(?,?,?,?,?,?,?,?,0,'gpt-test')",
                            (sid, source, chat, kind, user, key, ts, ts))
                con.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,?)",
                            (sid, "user", sid + " message", ts))
            for sid in ["owner-current", "other", "cron"]:
                con.execute("INSERT INTO messages(session_id,role,content,timestamp,tool_name) VALUES(?,?,?,?,?)",
                            (sid, "tool", '{"error":"permission denied"}', self.now + 10, "terminal"))
        (self.home / "sessions").mkdir()
        (self.home / ".env").write_text("TELEGRAM_BOT_TOKEN=000:fixture-only\n")

    def test_history_preview_and_cards_only_include_owner_rotations(self):
        rows = bridge._persona_history(str(self.home))
        self.assertEqual([r["content"] for r in rows],
                         ["legacy-owner message", "owner-old message", "owner-current message"])
        self.assertEqual(bridge._persona_preview_tg(str(self.home))[0], "owner-current message")
        self.assertEqual(bridge._persona_history(str(self.home), chat_id="67890"), [])
        merged = bridge._hp_merged_messages(self.session, 100)
        self.assertFalse(any("other message" == m["content"] or "group message" == m["content"]
                             for m in merged))

    def test_newer_colleague_mapping_falls_back_to_owner_database(self):
        (self.home / "sessions/sessions.json").write_text(json.dumps({
            "agent:main:telegram:dm:67890": {
                "session_id": "other", "platform": "telegram", "updated_at": "2099-01-01"}}))
        found = acp_client.canonical_telegram_entry(str(self.home))
        self.assertEqual(found[1]["session_id"], "owner-current")
        self.assertEqual(acp_client.canonical_telegram_session(str(self.home)), "owner-current")
        self.assertEqual(tg_outbound.resolve_target(str(self.home))[1], "12345")

    def test_json_mapping_also_scopes_owner(self):
        entries = {}
        for uid, sid, date in [("12345", "owner-current", "2026-01-01"),
                               ("67890", "other", "2099-01-01")]:
            entries[f"agent:main:telegram:dm:{uid}"] = {
                "session_id": sid, "platform": "telegram", "updated_at": date}
        (self.home / "sessions/sessions.json").write_text(json.dumps(entries))
        self.assertEqual(acp_client.canonical_telegram_entry(str(self.home))[1]["session_id"], "owner-current")

    def test_no_owner_never_falls_back_to_colleague(self):
        with closing(sqlite3.connect(self.home / "state.db")) as con, con:
            con.execute("DELETE FROM sessions WHERE user_id='12345'")
        self.assertIsNone(acp_client.canonical_telegram_entry(str(self.home)))
        self.assertIsNone(tg_outbound.resolve_target(str(self.home)))
        self.assertIsNone(acp_client.ACPSession(str(self.home))._latest_telegram_session())

    def test_acp_historical_fallback_still_scopes_owner(self):
        with patch.object(acp_client, "canonical_telegram_session", return_value=None):
            self.assertEqual(acp_client.ACPSession(str(self.home))._latest_telegram_session(),
                             "owner-current")

    def test_mapping_cannot_load_another_users_session(self):
        (self.home / "sessions/sessions.json").write_text(json.dumps({
            "agent:main:telegram:dm:12345": {
                "session_id": "other", "platform": "telegram", "updated_at": "2099-01-01"}}))
        self.assertIsNone(acp_client.canonical_telegram_session(str(self.home)))

    def test_ingest_rejects_other_and_group_before_media_or_storage(self):
        client = TestClient(bridge.app)
        payload = {"platform": "telegram", "session": self.session,
                   "content": "private colleague text", "chat_type": "dm", "ts": self.now}
        headers = {"Authorization": "Bearer " + bridge.BRIDGE_TOKEN}
        with patch.object(bridge, "_tg_extract_attachments") as media, patch.object(bridge, "_canon_add") as save:
            for role in ["user", "assistant"]:
                for chat, kind in [("67890", "dm"), ("12345", "group"), (None, "dm")]:
                    r = client.post("/internal/v1/mirror/telegram-event", headers=headers,
                                    json={**payload, "role": role, "chat_id": chat, "chat_type": kind})
                    self.assertEqual(r.json().get("reason"), "telegram_owner_scope")
            media.assert_not_called()
            save.assert_not_called()
        with patch.object(bridge, "_canon_add", return_value=("owner-test-mid", True)) as save:
            for role in ["user", "assistant"]:
                r = client.post("/internal/v1/mirror/telegram-event", headers=headers,
                                json={**payload, "content": "owner text", "role": role, "chat_id": "12345"})
                self.assertTrue(r.json().get("stored"))
            self.assertEqual(save.call_count, 2)

    def test_tool_reports_keep_owner_and_cron(self):
        reports = bridge._persona_tool_error_reports(self.session, 100)
        self.assertEqual({r["session_id"] for r in reports}, {"owner-current", "cron"})

    def test_invalid_scope_and_unknown_schema_fail_closed(self):
        for value in ["", "*", "12345,67890", "-100"]:
            with patch.dict(os.environ, {"POCKET_TELEGRAM_OWNER_ID": value}):
                self.assertFalse(telegram_scope.allows_chat("12345"))
                self.assertEqual(bridge._persona_history(str(self.home)), [])
                self.assertIsNone(tg_outbound.resolve_target(str(self.home)))
        with closing(sqlite3.connect(":memory:")) as con, con:
            con.execute("CREATE TABLE sessions(id TEXT)")
            self.assertEqual(telegram_scope.session_filter(con), ("0", []))


if __name__ == "__main__":
    unittest.main()
