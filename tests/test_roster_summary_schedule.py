"""`_roster_build` 走真正那條路時,S3 的 LLM 摘要排程必須真的發生。

## 為什麼要這條(2026-12-06 回歸)

`_roster_enrich` 從事件圈下放到 `asyncio.to_thread` 之後,它裡面呼的
`_turn_summary_schedule` 第一件事是 `asyncio.get_running_loop()`,接著
`except RuntimeError: return`。池執行緒**沒有** running loop,所以那支
在 `_TURN_SUMMARY_TRIED.add()` 與 `create_task()` 之前就安靜 return ——
`last_turn_summary` 從此永久停在規則式截斷,LLM 摘要一筆都不生成,
而且**一行 log 都不留**。

原本的兩條測試都抓不到:
  · `test_textgen_s3` 直接在 `asyncio.run` 裡呼 `_turn_summary_schedule`
    (有 running loop → 走得通);
  · `test_sessions_roster_c1` 同步直呼 `_roster_enrich`(本來就沒有 loop,
    斷言也沒看排程)。
兩條都繞過「在池執行緒裡跑」這條新路徑,所以 250 條綠燈完全沒反應。

這份測試釘住的是**端到端的那條路**:在 asyncio 內呼 `_roster_build`,
驗證背景生成確實被排程、且拿到正確的素材原文。
"""
import _isolation  # noqa: F401
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="roster-summary-schedule-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

#: 規則式摘要會夾到 `_ROSTER_SUMMARY_CHARS`(12 字),素材要短到不被截。
RAW_TEXT = "摘要排程回事件圈"


class RosterSummaryScheduleTest(unittest.TestCase):
    """`_roster_build`(async)→ 摘要排程必須真的進事件圈。"""

    def setUp(self):
        self.sid = "cc2:rosterdemo"
        con = sqlite3.connect(bridge.CANON_DB)
        con.execute("""CREATE TABLE IF NOT EXISTS event_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL,
            type TEXT NOT NULL, external_id TEXT UNIQUE,
            payload TEXT NOT NULL, created_at REAL NOT NULL)""")
        card = {"id": "c-1", "turn_id": "t", "role": "assistant", "kind": "text",
                "rev": 1, "final": True,
                "body": {"text": RAW_TEXT, "fallback_text": RAW_TEXT}}
        con.execute("INSERT INTO event_log(session,type,external_id,payload,"
                    "created_at) VALUES(?,?,?,?,?)",
                    (self.sid, "card.milestone", None,
                     json.dumps({"card": card}, ensure_ascii=False), time.time()))
        con.commit()
        con.close()

        # roster 疊在 v2_sessions 之上 —— 把其他 provider 全關掉,只留這條
        # 假的 CC session,測試才不依賴機器上實際跑著什麼。
        self.enterContext(patch.object(bridge, "PERSONAS", {}))
        self.enterContext(patch.object(bridge, "_CONSOLE_GRANTS", {}))
        for name, val in [("_delegation_v2_sessions", []),
                          ("_delegated_codex_thread_ids", set()),
                          ("_codex_v2_visible_threads", []),
                          ("_hermes_pending_by_session", {}),
                          ("_cc_conf_rows", []),
                          ("_registry_call_safe", None)]:
            self.enterContext(patch.object(bridge, name, return_value=val))
        for mod, key in [(bridge.GEMINI, "configured"),
                         (bridge.OPENCLAW, "configured")]:
            self.enterContext(patch.object(mod, key, return_value=False))
        # ⚠️ P6(2026-12-22):這條假 session 從 ccsess 設定檔的一列改成 cc2 的
        # registry 列(tmux 後端退役)。roster 疊在 v2_sessions 之上,所以只要
        # 列得出來、id 對得上,這組測試驗的東西(摘要排程去重)完全不變。
        _row = {"id": self.sid, "provider": "cc2", "title": "rosterdemo",
                "subtitle": _TMP, "status": "idle", "last_event_at": None,
                "capabilities": ["input"], "meta": {}}

        class _Reg:
            def v2_rows(self, include_archived=False):
                return [dict(_row)]

        self.enterContext(patch.object(bridge.cc_sdk, "enabled",
                                       return_value=True))
        self.enterContext(patch.object(bridge.cc_sdk, "registry",
                                       return_value=_Reg()))
        bridge._TURN_SUMMARY_TRIED.clear()
        bridge._TURN_SUMMARY.clear()
        self.addCleanup(bridge._TURN_SUMMARY_TRIED.clear)
        self.addCleanup(bridge._TURN_SUMMARY.clear)

    @staticmethod
    async def _not_disconnected():
        return False

    def _owner_request(self):
        """最小的假 Request —— 只有 `_check_auth`/`_roster_build` 真的會讀的欄位。

        刻意不開 TestClient:這個 repo 在 console-remote / SSE 路徑上有真實
        死鎖前科(見 test_console_remote_roster_live.py 的註解)。
        """
        return SimpleNamespace(
            headers={"authorization": "Bearer " + os.environ["BRIDGE_TOKEN"]},
            query_params={},
            state=SimpleNamespace(),
            is_disconnected=self._not_disconnected,
        )

    def test_roster_build_schedules_llm_summary(self):
        """核心斷言:走 `_roster_build` 這條真路徑,背景生成一定被排程。"""
        seen: list = []

        async def _fake_generate(session, raw, digest):
            seen.append((session, raw, digest))

        async def run():
            with patch.object(bridge, "_turn_summary_generate", _fake_generate):
                out = await bridge._roster_build(self._owner_request())
                # 排程是 create_task —— 讓出一輪事件圈讓它真的跑起來。
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return out

        out = asyncio.run(asyncio.wait_for(run(), timeout=10))
        rows = {r["id"]: r for r in out["sessions"]}
        self.assertIn(self.sid, rows, f"session 應該列出來:{out}")
        # 快取沒命中 → 這一輪照舊回規則式截斷(零延遲,等於舊行為)。
        self.assertIn(RAW_TEXT, rows[self.sid]["last_turn_summary"])
        self.assertEqual([(s, r) for s, r, _d in seen], [(self.sid, RAW_TEXT)],
                         "LLM 摘要的背景生成沒有被排程 —— 這正是池執行緒裡"
                         "`get_running_loop()` 失敗會造成的靜默失敗")
        self.assertIn((self.sid, bridge._turn_summary_key(RAW_TEXT)),
                      bridge._TURN_SUMMARY_TRIED,
                      "排程要留下「試過」的痕跡,否則每 3 秒會重丟一次")

    def test_roster_build_does_not_reschedule_same_material(self):
        """同一筆素材只試一次 —— roster 是 3 秒心跳,重排等於純燒錢。"""
        seen: list = []

        async def _fake_generate(session, raw, digest):
            seen.append(session)

        async def run():
            with patch.object(bridge, "_turn_summary_generate", _fake_generate):
                for _ in range(3):
                    await bridge._roster_build(self._owner_request())
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)

        asyncio.run(asyncio.wait_for(run(), timeout=15))
        self.assertEqual(seen, [self.sid], f"重複排程了:{seen}")


if __name__ == "__main__":
    unittest.main()
