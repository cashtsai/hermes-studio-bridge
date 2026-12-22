"""CC 原生血緣 → LINE 回覆串接。

⚠️ P6(2026-12-22):受測對象從 bridge 的 `_cc_digest_lines`(tmux 專屬,已刪)
改成 `carddigest.tag_native_ancestry` —— 同一段邏輯搬進共用層,cc2 的歷史 seed
呼叫它。最後一個測試釘住那條接線,否則這裡全綠、實際上沒人呼叫也看不出來。
"""
import _isolation  # noqa: F401
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import carddigest
from line_sessions import ReplyTracker


def event(mid, parent, kind, text=""):
    row = {"uuid": mid, "parentUuid": parent, "type": kind}
    if kind in {"user", "assistant"}:
        row["message"] = {"role": kind, "content": text if kind == "user" else [{"type": "text", "text": text}]}
    return row


class NativeAncestryTests(unittest.TestCase):
    def digest(self, store, rows):
        """照 cc_sdk `_seed_history` 的做法灌一批事件(翻卡 → 標血緣 → 入庫)。"""
        for off, row in enumerate(rows):
            cards = carddigest.cc_event_to_cards(row, f"uid-{row['uuid']}-{off}")
            carddigest.tag_native_ancestry(store, row, cards)
            for card in cards:
                card["final"] = True
                store.upsert_card(card)

    def tracker(self, store):
        user = next(c for c in store.cards.values() if c["body"].get("native_message_id") == "u")
        user["body"]["client_id"] = "line-test"
        store.upsert_card(user)
        store.set_status({"busy": False, "phase": "idle"})
        tracker = ReplyTracker("line-test", native_cc=True)
        for item in store.since(0):
            tracker.feed(item)
        return tracker

    def test_hidden_attachments_across_tail_batches_preserve_raw_parent(self):
        store = carddigest.SessionCardStore()
        self.digest(store, [event("u", "", "user", "question"), event("x", "u", "attachment")])
        self.digest(store, [event("y", "x", "attachment"), event("a", "y", "assistant", "answer")])
        answer = next(c for c in store.cards.values() if c["role"] == "assistant")
        self.assertEqual(answer["body"]["native_parent_id"], "y")
        self.assertEqual(answer["body"]["native_link_parent_id"], "u")
        self.assertEqual(len(store.cards), 2)
        self.assertEqual(self.tracker(store).result(), "answer")

    def test_intervening_user_is_a_boundary(self):
        store = carddigest.SessionCardStore()
        self.digest(store, [event("u", "", "user", "question"),
            event("x", "u", "attachment"), event("other", "x", "user", "other question"),
            event("y", "other", "progress"), event("a", "y", "assistant", "other answer")])
        self.assertIsNone(self.tracker(store).result())

    def test_missing_ancestor_does_not_guess(self):
        store = carddigest.SessionCardStore()
        self.digest(store, [event("u", "", "user", "question"),
            event("x", "missing", "attachment"), event("a", "x", "assistant", "unproven")])
        self.assertIsNone(self.tracker(store).result())

    def test_unknown_nonrendered_and_user_events_are_not_skipped(self):
        ancestry = carddigest.CCNativeAncestry()
        for kind in ("user", "assistant", "new-unknown-type"):
            ancestry.observe(event("x", "u", kind), rendered=False)
            self.assertEqual(ancestry.parent("x"), "x")

    def test_rendered_metadata_is_not_skipped(self):
        ancestry = carddigest.CCNativeAncestry()
        ancestry.observe(event("x", "u", "system"), rendered=True)
        self.assertEqual(ancestry.parent("x"), "x")

    def test_cycles_depth_and_eviction_fail_closed(self):
        ancestry = carddigest.CCNativeAncestry(limit=3)
        ancestry.observe(event("x", "y", "attachment"), False)
        ancestry.observe(event("y", "x", "attachment"), False)
        self.assertEqual(ancestry.parent("x"), "x")
        ancestry.observe(event("z", "u", "attachment"), False)
        ancestry.observe(event("w", "z", "attachment"), False)
        self.assertEqual(len(ancestry.hidden), 3)
        self.assertEqual(ancestry.parent("x"), "x")
        self.assertEqual(ancestry.parent("w"), "u")
        ancestry = carddigest.CCNativeAncestry()
        for i in range(300):
            ancestry.observe(event(str(i), str(i + 1), "attachment"), False)
        self.assertEqual(ancestry.parent("0"), "0")


class Cc2WiringTest(unittest.TestCase):
    """cc2 的歷史 seed 真的有呼叫 `tag_native_ancestry`。

    沒有這條,上面六個測試可以全綠而 production 完全沒標血緣 —— P6 把舊的
    呼叫點刪掉時,正是這種「邏輯還在、接線沒了」最難發現。
    """

    def test_cc_sdk_seed_tags_ancestry(self):
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "cc_sdk.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("carddigest.tag_native_ancestry(self.digest.store, d, batch)",
                      src)


if __name__ == "__main__":
    unittest.main()
