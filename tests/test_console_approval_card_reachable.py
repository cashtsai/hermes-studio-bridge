"""放行鍵必須在 console 上按得到(2026-12-26 排查)。

病徵:機主在 POCKET CONSOLE 上看到 CX 的
「🔐 cua_repl 需要你的確認」,但**沒有任何可以按的鍵**,只能回手機 App 點。

查出來是兩個互相獨立的缺陷,這一份把兩個都釘住:

1. **卡片自己沒有放行鍵。** bridge 的 approval 卡 body 本來就帶 `options`
   (`carddigest.handle_approval`),手機版照著畫按鈕;console 的卡片渲染沒有
   approval 分支,只吐 `fallback_text`。console 唯一能按的地方是頂部那條
   `#approval` bar,而它讀的是**另一條資料路**(`/app/v2/sessions` 的
   `meta.approval`)—— 那條路一斷,畫面上就只剩一張沒有按鈕的卡。
   前端那半由 `tests/console_approval_card.test.cjs` 驗;這裡驗後端那半:
   卡片 body 要帶齊 identity 與題號,按鈕才不必回頭跟清單借。

2. **codex 的 MCP elicitation 在借用機 console 上一定拿不到 `approve` 能力。**
   `_console_remote_list()` 對 `kind == "question"` 要求 `q_index` 是 int,
   而 `mcpServer/elicitation/request` 這條分支從來不寫 q_index(只有
   `item/tool/requestUserInput` 會寫)。守門本身是對的,錯的是建卡時沒把
   「只有一題」說出來。

另外釘 `approval.requested`:console 的待審 hub 早就在聽這個事件型別,
bridge 卻從來沒發過 —— 誕生沒有廣播,只有終局有。

跑法:
    python -m unittest tests.test_console_approval_card_reachable
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(見 tests/_isolation.py)
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="apcard-canon-")
os.environ["POCKET_CANON_DB"] = os.path.join(_TMP, "canonical.db")
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import carddigest  # noqa: E402


def _elicitation_record(thread_id="t-9"):
    """走真的建卡路徑,不手捏 record —— 手捏就驗不到 `_build_question_record`。"""
    client = bridge.CodexAppServerClient()
    return client._build_question_record(
        {"jsonrpc": "2.0", "id": 77, "method": "mcpServer/elicitation/request"},
        "mcpServer/elicitation/request",
        {"threadId": thread_id, "serverName": "cua_repl", "message": "允許執行?"})


class TestElicitationCarriesQuestionIndex(unittest.TestCase):
    def test_record_declares_single_question(self):
        record = _elicitation_record()
        self.assertEqual(record["kind"], "question")
        self.assertIs(type(record["q_index"]), int)
        self.assertEqual((record["q_index"], record["q_total"]), (0, 1))

    def test_public_projection_keeps_it(self):
        """`_approval_public` 是 v2 `meta.approval` 的唯一來源;掉在這裡
        就等於借用機的守門永遠看不到題號。"""
        client = bridge.CodexAppServerClient()
        pub = client._approval_public(_elicitation_record())
        self.assertEqual(pub["q_index"], 0)
        self.assertEqual(pub["q_total"], 1)

    def test_borrowed_console_keeps_the_approve_capability(self):
        """這條就是病徵本身:同一列,有題號才留得住 approve。"""
        client = bridge.CodexAppServerClient()
        pub = client._approval_public(_elicitation_record())

        def caps_for(approval):
            row = {"id": "codex:t-9", "provider": "codex",
                   "capabilities": ["input", "interrupt", "approve"],
                   "meta": {"approval": approval}}
            bridge._console_remote_list([row], "tok-test", 0.0, [])
            return row["capabilities"]

        self.assertIn("approve", caps_for(pub))
        # 反向對照:把題號拿掉就該掉能力 —— 守門沒有被我們改鬆。
        without = {k: v for k, v in pub.items() if k != "q_index"}
        self.assertNotIn("approve", caps_for(without))


class TestApprovalCardIsSelfSufficient(unittest.TestCase):
    """卡片要自帶 approval_id / options / 題號:按鈕的 identity 不向清單借。"""

    def _card(self, record):
        digest = carddigest.CodexThreadDigest()
        digest.handle_approval(record)
        cards = [digest.store.cards[i] for i in digest.store.order]
        appr = [c for c in cards if c["kind"] == "approval"]
        self.assertEqual(len(appr), 1, "一張 approval 卡")
        return appr[0]["body"]

    def test_body_has_identity_and_options(self):
        record = _elicitation_record()
        body = self._card(record)
        self.assertEqual(body["approval_id"], record["id"])
        self.assertEqual([o["key"] for o in body["options"]], ["approve", "deny"])
        self.assertEqual(body["kind"], "question")

    def test_body_has_the_question_index(self):
        """codex 把 q_index 放 record 頂層(CC 放 meta 巢)。卡片要兩種都收 ——
        少了它,卡片上的鍵送決定時帶不出 `expected_q_index`,借用機直接 403。"""
        self.assertEqual(self._card(_elicitation_record())["q_index"], 0)

    def test_meta_nest_still_wins(self):
        """CC 既有的 meta 巢路徑不准被頂層覆寫(回歸護欄)。"""
        record = dict(_elicitation_record())
        record["q_index"] = 0
        record["meta"] = {"q_index": 2, "q_total": 3, "multiselect": True}
        body = self._card(record)
        self.assertEqual((body["q_index"], body["q_total"]), (2, 3))
        self.assertIs(body["multiselect"], True)


class TestApprovalRequestedBroadcast(unittest.TestCase):
    def test_event_type_is_registered(self):
        """沒登記就發 → 完整性測試紅、runtime 記 event_type_unregistered。"""
        self.assertIn("approval.requested", bridge.EVENT_PERSISTED)

    def test_event_session_key_matches_the_resolved_broadcast(self):
        """誕生與終局必須落在同一個 session 桶,不然 client 的游標對不起來。"""
        self.assertEqual(bridge._approval_event_session("hermes:caozhi"), "caozhi")
        self.assertEqual(bridge._approval_event_session("codex:abc"), "codex:abc")
        self.assertEqual(bridge._approval_event_session(""), "approvals")

    def test_broadcast_appends_one_deduped_event(self):
        seen = []

        def fake_append(session, etype, payload, external_id=None, con=None):
            seen.append((session, etype, payload, external_id))
            return len(seen)

        orig = bridge._event_append
        bridge._event_append = fake_append
        try:
            bridge._approval_requested_broadcast("ap-1", "codex:t-9")
        finally:
            bridge._event_append = orig
        self.assertEqual(len(seen), 1)
        session, etype, payload, ext = seen[0]
        self.assertEqual((session, etype, ext),
                         ("codex:t-9", "approval.requested", "apq:ap-1"))
        self.assertEqual(payload["approval_id"], "ap-1")
        # payload 刻意只帶識別欄位:它是「去重抓」的鈴,不是內容投影。
        # 標題常含使用者內容,多一份副本只是多一個洩漏面。
        self.assertNotIn("title", payload)
        self.assertNotIn("detail", payload)

    def test_broadcast_never_raises(self):
        orig = bridge._event_append

        def boom(*a, **k):
            raise RuntimeError("event_log down")

        bridge._event_append = boom
        try:
            bridge._approval_requested_broadcast("ap-2", "codex:t-9")
        finally:
            bridge._event_append = orig


if __name__ == "__main__":
    unittest.main()
