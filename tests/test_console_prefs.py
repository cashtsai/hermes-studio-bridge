"""Console 伺服器端偏好(工單 #30 P2-1/P2-2/P2-3)的守門。

這份檔是**使用者可寫、而且會原樣送回瀏覽器**的狀態,所以守的是三類事:

1. **逐鍵取代的語意**。整份覆蓋的話,任何一個還不認得新欄位的舊 client
   存一次釘選就會把別人的模板清空。
2. **上限與清洗**。沒有上限的話,一支壞掉的 client(或一次手滑的貼上)就能
   讓偏好檔長到讓每次開頁都卡住,而且永遠不會自己縮回去。
3. **懸空參照會讓 session 消失**。`assignments` 指到不存在的資料夾時必須丟掉
   —— 留著的話那些 session 會被分到一個畫不出來的群組,從清單上整個不見。
"""
import _isolation  # noqa: F401
import json
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="console-prefs-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("POCKET_CONSOLE_PREFS", os.path.join(_TMP, "prefs.json"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import bridge  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app)
        self.auth = {"Authorization": f"Bearer {bridge.BRIDGE_TOKEN}"}
        for path in (bridge._CONSOLE_PREFS_FILE, bridge._CONSOLE_PREFS_FILE + ".tmp"):
            if os.path.exists(path):
                os.remove(path)
        bridge._CONSOLE_PREFS_CACHE.update({"data": None, "mtime": -1.0})

    def read(self):
        r = self.client.get("/app/v2/console/prefs", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def write(self, body, expect=200):
        r = self.client.post("/app/v2/console/prefs", headers=self.auth, json=body)
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()


class TestAuthAndEmpty(_Base):
    def test_requires_auth(self):
        self.assertIn(self.client.get("/app/v2/console/prefs").status_code, (401, 403))
        self.assertIn(self.client.post("/app/v2/console/prefs", json={}).status_code,
                      (401, 403))

    def test_missing_file_reads_as_empty_not_error(self):
        body = self.read()
        self.assertEqual(body["pins"], [])
        self.assertEqual(body["folders"], [])
        self.assertEqual(body["assignments"], {})
        self.assertEqual(body["templates"], [])
        self.assertIn("limits", body, "client 要知道上限才畫得出「已滿」")

    def test_corrupt_file_reads_as_empty_not_error(self):
        """一份 UI 偏好檔沒有「修復」這個選項 —— 擋住整個 console 才是真的壞。"""
        with open(bridge._CONSOLE_PREFS_FILE, "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        bridge._CONSOLE_PREFS_CACHE.update({"data": None, "mtime": -1.0})
        self.assertEqual(self.read()["pins"], [])

    def test_non_object_file_reads_as_empty(self):
        with open(bridge._CONSOLE_PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump([1, 2, 3], f)
        bridge._CONSOLE_PREFS_CACHE.update({"data": None, "mtime": -1.0})
        self.assertEqual(self.read()["folders"], [])


class TestPerKeyReplace(_Base):
    def test_only_named_keys_are_touched(self):
        self.write({"pins": ["cc2:a"],
                    "templates": [{"id": "t1", "title": "T", "body": "hi"}]})
        self.write({"pins": ["cc2:b", "cc2:c"]})
        body = self.read()
        self.assertEqual(body["pins"], ["cc2:b", "cc2:c"])
        self.assertEqual([t["id"] for t in body["templates"]], ["t1"],
                         "沒帶到的鍵必須原封不動")

    def test_unknown_keys_rejected_not_silently_dropped(self):
        r = self.write({"nonsense": 1}, expect=400)
        self.assertEqual(r["error"]["code"], "PREFS_NO_KNOWN_KEY")

    def test_non_object_body_rejected(self):
        """`_json_body` 已經把非物件收斂成 {} → 落到「沒有可寫欄位」那條,
        而那個錯誤訊息還會列出可寫的欄位名,對呼叫端更有用。"""
        r = self.client.post("/app/v2/console/prefs", headers=self.auth, json=[1])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], "PREFS_NO_KNOWN_KEY")

    def test_explicit_empty_list_clears_that_key(self):
        """「清空」必須做得到 —— 把空列當成「沒帶」會讓取消最後一個釘選無效。"""
        self.write({"pins": ["cc2:a"]})
        self.write({"pins": []})
        self.assertEqual(self.read()["pins"], [])


class TestPins(_Base):
    def test_order_preserved_and_deduped(self):
        out = self.write({"pins": ["cc2:b", "cc2:a", "cc2:b", "cc2:c"]})
        self.assertEqual(out["pins"], ["cc2:b", "cc2:a", "cc2:c"],
                         "順序 = 使用者按下去的順序,不准排序")

    def test_capped(self):
        many = [f"cc2:{i}" for i in range(bridge._PREFS_MAX_PINS + 50)]
        self.assertEqual(len(self.write({"pins": many})["pins"]),
                         bridge._PREFS_MAX_PINS)

    def test_junk_entries_dropped(self):
        """非字串一律丟掉,**不准**盡力轉型 —— `str({"a": 1})` 會變成字面上的
        `{'a': 1}` 然後當成一個合法 session id 存進去,而那串垃圾之後會原樣
        送回瀏覽器。(這條測試第一次跑就抓到真的會這樣。)"""
        out = self.write({"pins": ["", "   ", None, {"a": 1}, 42, ["x"], "cc2:ok"]})
        self.assertEqual(out["pins"], ["cc2:ok"])

    def test_junk_template_body_dropped(self):
        out = self.write({"templates": [{"id": "t1", "title": "T", "body": {"a": 1}},
                                        {"id": "t2", "title": "T", "body": "ok"}]})
        self.assertEqual([t["id"] for t in out["templates"]], ["t2"])

    def test_pins_not_a_list_becomes_empty(self):
        self.assertEqual(self.write({"pins": "cc2:a"})["pins"], [])


class TestFoldersAndAssignments(_Base):
    def test_round_trip(self):
        out = self.write({"folders": [{"id": "f1", "name": "Pocket",
                                       "workdir": "/Users/you/apps/pocketagent"}]})
        self.assertEqual(out["folders"][0]["name"], "Pocket")
        self.assertEqual(out["folders"][0]["workdir"], "/Users/you/apps/pocketagent")

    def test_dangling_assignment_dropped(self):
        out = self.write({"folders": [{"id": "f1", "name": "A"}],
                          "assignments": {"cc2:x": "f1", "cc2:y": "nope"}})
        self.assertEqual(out["assignments"], {"cc2:x": "f1"})

    def test_deleting_a_folder_drops_its_assignments(self):
        """資料夾被刪掉時,指著它的 session 不能跟著消失。"""
        self.write({"folders": [{"id": "f1", "name": "A"}],
                    "assignments": {"cc2:x": "f1"}})
        out = self.write({"folders": []})
        self.assertEqual(out["assignments"], {},
                         "資料夾沒了,分派也要跟著清 —— 否則那條 session 會被"
                         "分到一個畫不出來的群組")

    def test_folder_without_name_or_id_dropped(self):
        out = self.write({"folders": [{"id": "f1"}, {"name": "只有名字"},
                                      {"id": "f2", "name": "好的"}]})
        self.assertEqual([f["id"] for f in out["folders"]], ["f2"])

    def test_duplicate_folder_id_keeps_first(self):
        out = self.write({"folders": [{"id": "f1", "name": "先"},
                                      {"id": "f1", "name": "後"}]})
        self.assertEqual([f["name"] for f in out["folders"]], ["先"])

    def test_names_are_single_line_and_clipped(self):
        out = self.write({"folders": [{"id": "f1", "name": "  多  空白\n換行  "}]})
        self.assertEqual(out["folders"][0]["name"], "多 空白 換行")
        long_name = "名" * 200
        out = self.write({"folders": [{"id": "f2", "name": long_name}]})
        self.assertEqual(len(out["folders"][0]["name"]), bridge._PREFS_MAX_NAME)

    def test_emoji_name_not_cut_in_half(self):
        """按 code point 截,不是 UTF-16 code unit —— 否則 emoji 會被切成半個。"""
        name = "🐙" * 100
        out = self.write({"folders": [{"id": "f3", "name": name}]})
        got = out["folders"][0]["name"]
        self.assertEqual(len(list(got)), bridge._PREFS_MAX_NAME)
        self.assertNotIn("\ufffd", got)
        self.assertEqual(got, "🐙" * bridge._PREFS_MAX_NAME)

    def test_workdir_is_not_validated_against_the_filesystem(self):
        """workdir 是**對位用**不是權限用。驗它存不存在等於拿偏好檔去探測主機
        檔案系統,而這支端點的授權等級不該有那個能力。"""
        out = self.write({"folders": [{"id": "f1", "name": "A",
                                       "workdir": "/nope/not/here"}]})
        self.assertEqual(out["folders"][0]["workdir"], "/nope/not/here")


class TestTemplates(_Base):
    def test_placeholders_stored_verbatim(self):
        """`{{變數}}` 的語意完全在前端(游標落在第一個);bridge 不該懂也不該
        改寫它。"""
        body = "請幫我 review {{檔案}},重點看 {{面向}}。"
        out = self.write({"templates": [{"id": "t1", "title": "Review", "body": body}]})
        self.assertEqual(out["templates"][0]["body"], body)

    def test_newlines_preserved_in_body(self):
        body = "第一行\n\n第三行"
        out = self.write({"templates": [{"id": "t1", "title": "T", "body": body}]})
        self.assertEqual(out["templates"][0]["body"], body)

    def test_blank_body_dropped(self):
        out = self.write({"templates": [{"id": "t1", "title": "T", "body": "   \n "},
                                        {"id": "t2", "title": "T2", "body": "ok"}]})
        self.assertEqual([t["id"] for t in out["templates"]], ["t2"])

    def test_body_clipped(self):
        out = self.write({"templates": [{"id": "t1", "title": "T",
                                         "body": "x" * 99_999}]})
        self.assertEqual(len(out["templates"][0]["body"]),
                         bridge._PREFS_MAX_TEMPLATE_BODY)

    def test_capped(self):
        many = [{"id": f"t{i}", "title": "T", "body": "b"}
                for i in range(bridge._PREFS_MAX_TEMPLATES + 20)]
        self.assertEqual(len(self.write({"templates": many})["templates"]),
                         bridge._PREFS_MAX_TEMPLATES)


class TestPersistence(_Base):
    def test_written_atomically_and_readable_after_cache_drop(self):
        self.write({"pins": ["cc2:a"], "folders": [{"id": "f1", "name": "A"}]})
        self.assertFalse(os.path.exists(bridge._CONSOLE_PREFS_FILE + ".tmp"),
                         "暫存檔沒清掉")
        bridge._CONSOLE_PREFS_CACHE.update({"data": None, "mtime": -1.0})
        self.assertEqual(self.read()["pins"], ["cc2:a"])

    def test_file_changed_underneath_is_picked_up(self):
        """兩個分頁(或 console + 手工編輯)—— 快取只能靠 mtime,不能永遠信自己。"""
        self.write({"pins": ["cc2:a"]})
        data = json.load(open(bridge._CONSOLE_PREFS_FILE, encoding="utf-8"))
        data["pins"] = ["cc2:z"]
        with open(bridge._CONSOLE_PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.utime(bridge._CONSOLE_PREFS_FILE, None)
        mtime = os.path.getmtime(bridge._CONSOLE_PREFS_FILE)
        os.utime(bridge._CONSOLE_PREFS_FILE, (mtime + 5, mtime + 5))
        self.assertEqual(self.read()["pins"], ["cc2:z"])

    def test_cached_read_is_a_copy(self):
        """回傳的是拷貝 —— 呼叫端改了回傳值不該污染快取。"""
        self.write({"pins": ["cc2:a"]})
        first = bridge._console_prefs_load()
        first["pins"].append("cc2:injected")
        self.assertEqual(bridge._console_prefs_load()["pins"], ["cc2:a"])


if __name__ == "__main__":
    unittest.main()
