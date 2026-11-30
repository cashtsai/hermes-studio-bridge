"""附件註記不得外洩到使用者泡泡(機主 2026-11-29 回報:純發照片時
「[附件已存到本機,請用 Read 讀取/檢視: …]」變成第二則訊息)。

守住:① accepted 卡 visible 回退 typed_text 時剝註記(typed_text 原文保留,
去重匹配不受影響);② CC transcript user 回顯剝註記,整則只剩註記就不出卡;
③ 單行帶路徑與多行列路徑兩種註記形都蓋到;④ 一般文字不受影響。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import carddigest as cd  # noqa: E402

NOTE_INLINE = "[附件已存到本機,請用 Read 讀取/檢視: /Users/you/uploads/a-photo.jpg]"
NOTE_INLINE2 = "[附件已存到本機,請讀取: /Users/you/uploads/f.pdf /Users/you/uploads/g.pdf]"
NOTE_BLOCK = "[附件已存到本機,請用 Read 讀取/檢視]\n/Users/you/uploads/a.pdf\n/Users/you/uploads/b.pdf"


class TestAcceptedCardVisible(unittest.TestCase):
    def test_photo_only_falls_back_without_note(self):
        card = cd.make_input_accepted_card(
            "claude_code", "cli-1", "", typed_text=f"  {NOTE_INLINE}")
        self.assertEqual(card["body"]["text"], "")
        self.assertEqual(card["body"]["fallback_text"], "附件")
        # typed_text 原文保留 —— 回顯去重靠它比對
        self.assertIn("附件已存到本機", card["body"]["typed_text"])

    def test_caption_kept_intact(self):
        card = cd.make_input_accepted_card(
            "claude_code", "cli-2", "看一下這張圖",
            typed_text=f"看一下這張圖  {NOTE_INLINE}")
        self.assertEqual(card["body"]["text"], "看一下這張圖")

    def test_plain_text_untouched(self):
        card = cd.make_input_accepted_card("claude_code", "cli-3", "午餐吃什麼")
        self.assertEqual(card["body"]["text"], "午餐吃什麼")


class TestCcEchoStrip(unittest.TestCase):
    def _user_event(self, content: str) -> dict:
        return {"type": "user", "timestamp": "2026-11-29T04:00:00.000Z",
                "message": {"role": "user", "content": content}}

    def test_caption_plus_note_shows_caption_only(self):
        cards = cd.cc_event_to_cards(self._user_event(
            f"看一下這張圖  {NOTE_INLINE}"), uid="u1")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["body"]["text"], "看一下這張圖")

    def test_note_only_echo_emits_no_card(self):
        for note in (NOTE_INLINE, NOTE_INLINE2, NOTE_BLOCK):
            cards = cd.cc_event_to_cards(self._user_event(note), uid="u2")
            self.assertEqual(cards, [], f"not stripped: {note[:30]}…")

    def test_block_form_with_caption(self):
        cards = cd.cc_event_to_cards(self._user_event(
            f"幫我整理這兩份\n\n{NOTE_BLOCK}"), uid="u3")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["body"]["text"], "幫我整理這兩份")

    def test_bracket_in_normal_prose_untouched(self):
        cards = cd.cc_event_to_cards(self._user_event(
            "附件已存到本機這句話只是聊天,不帶方括號不該被剝"), uid="u4")
        self.assertEqual(len(cards), 1)
        self.assertIn("只是聊天", cards[0]["body"]["text"])


if __name__ == "__main__":
    unittest.main()
