import unittest

from carddigest import SessionCardStore, make_card


class ConsoleHistoryPageTests(unittest.TestCase):
    def test_page_boundary_is_stable_across_edits_and_live_appends(self):
        store = SessionCardStore()
        def put(i, text):
            store.upsert_card(make_card(str(i), "t", "assistant", "text", {"text": text}, ts=i))
        for i in range(75):
            put(i, "original")
        latest = store.snapshot(limit=24, paged=True)
        self.assertEqual(latest["older_cursor"], "51")
        put(50, "edited after snapshot")
        put(75, "new")
        older = store.snapshot(limit=48, before_id=latest["older_cursor"], paged=True)
        self.assertEqual(older["cards"][-1]["body"]["text"], "edited after snapshot")
        first = store.snapshot(limit=48, before_id=older["older_cursor"], paged=True)
        self.assertIsNone(first["older_cursor"])
        self.assertEqual([c["id"] for p in (first, older, latest) for c in p["cards"]],
                         [str(i) for i in range(75)])
        self.assertNotIn("older_cursor", store.snapshot())

    def test_prose_limit_counts_dialog_cards_not_steps(self):
        """工單 #79:快照額度只數對話卡(user/text/markdown/approval),
        收束的執行步驟白送 —— 否則步驟卡把真對話擠出窗,脈絡要狂按
        「更早訊息」。limit 退居總卡硬上限。"""
        store = SessionCardStore()
        n = 0
        def put(kind, role="assistant", body=None):
            nonlocal n
            store.upsert_card(make_card(str(n), "t", role, kind,
                                        body or {"text": f"c{n}"}, ts=n))
            n += 1
        # 10 輪:每輪 1 則 user + 1 則回覆 + 8 張工具步驟卡 = 100 張
        for _ in range(10):
            put("text", role="user")
            put("text")
            for _ in range(8):
                put("tool")
        snap = store.snapshot(limit=240, paged=True, prose_limit=8)
        kinds = [(c["role"], c["kind"]) for c in snap["cards"]]
        prose = [k for k in kinds if k[0] == "user" or k[1] == "text"]
        self.assertEqual(len(prose), 8, "額度=8 則對話,不多不少")
        # 8 則對話 = 4 輪(user+回覆),其間的工具卡要**全部**附帶進來
        self.assertEqual(len(snap["cards"]), 8 + 3 * 8 + 8,
                         "窗內回合的步驟卡要白送,不是被額度剪掉")
        self.assertTrue(snap["has_more"])
        # 分頁游標接得上:從 older_cursor 續拉,不重不漏
        older = store.snapshot(limit=240, before_id=snap["older_cursor"],
                               paged=True, prose_limit=100)
        self.assertEqual([c["id"] for c in older["cards"]] +
                         [c["id"] for c in snap["cards"]],
                         [str(i) for i in range(100)])
        # 硬上限仍然有效:步驟爆多也不會抱回超過 limit 張
        capped = store.snapshot(limit=10, paged=True, prose_limit=50)
        self.assertEqual(len(capped["cards"]), 10)
