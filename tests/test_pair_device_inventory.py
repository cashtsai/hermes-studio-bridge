"""裝置/憑證清單與撤銷(工單 #30 P3-1)的守門。

這一檔盯的是**把自己鎖在門外**那一類錯誤:

1. **撤自己要明示**。一次誤點就把自己登出,而且 token 是不可逆地從表裡刪掉
   (沒有「復原」)。前端會問一次,但伺服器也要擋 —— 這種操作不該只靠 UI 的
   一道閘。
2. **撤別人照常**。擋過頭就變成「清單上有一堆陌生裝置但撤不掉」,比不能撤
   自己糟得多。
3. **`is_current` 必須指對人**。指錯的話,UI 的「這是你現在用的」警告會貼到
   別人那一列,然後使用者會放心地按下去。
"""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="pair-inv-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import bridge  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app)
        self.master = {"Authorization": f"Bearer {bridge.BRIDGE_TOKEN}"}
        bridge._DEVICE_TOKENS.clear()
        bridge._DEVICE_SEEN_FLUSH["ts"] = 9e18     # 讀清單時不要順手落盤
        self.addCleanup(bridge._DEVICE_TOKENS.clear)
        # 撤銷會落盤。導到 tmp —— 不導的話 _isolation 的 audit hook 會直接
        # 擋下來(它守的正是 ~/.pocket/device-tokens.json 這類 production 路徑)。
        self._orig_path = bridge._DEVICE_TOKENS_PATH
        bridge._DEVICE_TOKENS_PATH = os.path.join(_TMP, "device-tokens.json")
        self.addCleanup(setattr, bridge, "_DEVICE_TOKENS_PATH", self._orig_path)
        self._orig_dir = bridge._POCKET_DIR
        bridge._POCKET_DIR = _TMP
        self.addCleanup(setattr, bridge, "_POCKET_DIR", self._orig_dir)

    def put(self, token, **kw):
        bridge._DEVICE_TOKENS[token] = {"name": "device", "platform": "web",
                                        "created": 1.0, "last_seen": 2.0, **kw}
        return bridge._short_hash(token)

    def devices(self, headers=None):
        r = self.client.get("/pair/devices", headers=headers or self.master)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["devices"]

    def revoke(self, dev_id, headers=None, **body):
        return self.client.post("/pair/revoke", headers=headers or self.master,
                                json={"id": dev_id, **body})


class TestInventory(_Base):
    def test_requires_auth(self):
        self.assertIn(self.client.get("/pair/devices").status_code, (401, 403))

    def test_user_agent_is_listed(self):
        self.put("pdev-a", user_agent="Mozilla/5.0 (Macintosh) Safari/605")
        row = self.devices()[0]
        self.assertEqual(row["user_agent"], "Mozilla/5.0 (Macintosh) Safari/605")

    def test_missing_user_agent_is_empty_string_not_null(self):
        """舊 token(P3-1 之前發的)沒有這個欄位 —— 前端不該為了它寫一條
        null 處理分支。"""
        self.put("pdev-old")
        self.assertEqual(self.devices()[0]["user_agent"], "")

    def test_is_current_marks_only_the_calling_token(self):
        a = self.put("pdev-a")
        b = self.put("pdev-b")
        rows = {r["id"]: r for r in self.devices({"Authorization": "Bearer pdev-a"})}
        self.assertTrue(rows[a]["is_current"])
        self.assertFalse(rows[b]["is_current"])

    def test_master_token_marks_nobody_as_current(self):
        """master BRIDGE_TOKEN 不在這張表裡 —— 它不是「一台裝置」,
        標任何一列都是錯的。"""
        self.put("pdev-a")
        self.assertFalse(any(r["is_current"] for r in self.devices()))

    def test_raw_tokens_never_leave(self):
        self.put("pdev-secret-value")
        body = self.client.get("/pair/devices", headers=self.master).text
        self.assertNotIn("pdev-secret-value", body)


class TestRevoke(_Base):
    def test_revoking_someone_else_works_without_confirm(self):
        """擋過頭就變成「清單上有一堆陌生裝置但撤不掉」。"""
        self.put("pdev-mine")
        other = self.put("pdev-other")
        r = self.revoke(other, headers={"Authorization": "Bearer pdev-mine"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["revoked"], 1)
        self.assertNotIn("pdev-other", bridge._DEVICE_TOKENS)
        self.assertIn("pdev-mine", bridge._DEVICE_TOKENS, "撤別人不該波及自己")

    def test_revoking_self_needs_explicit_confirm(self):
        mine = self.put("pdev-mine")
        r = self.revoke(mine, headers={"Authorization": "Bearer pdev-mine"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "REVOKE_SELF_NEEDS_CONFIRM")
        self.assertIn("pdev-mine", bridge._DEVICE_TOKENS, "被擋下就不准真的撤掉")

    def test_revoking_self_with_confirm_goes_through(self):
        mine = self.put("pdev-mine")
        r = self.revoke(mine, headers={"Authorization": "Bearer pdev-mine"},
                        confirm_self=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["revoked"], 1)
        self.assertNotIn("pdev-mine", bridge._DEVICE_TOKENS)

    def test_master_token_can_revoke_anything_without_confirm(self):
        """master 撤不到自己(它不在表裡),所以不該被那道閘擋到 ——
        機主從終端機救援時最不需要的就是多一道問答。"""
        a = self.put("pdev-a")
        r = self.revoke(a)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["revoked"], 1)

    def test_unknown_id_is_zero_not_error(self):
        r = self.revoke("deadbeef")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["revoked"], 0)

    def test_empty_id_revokes_nothing(self):
        """空 id 絕不能變成「撤光全部」。"""
        self.put("pdev-a")
        self.put("pdev-b")
        r = self.revoke("")
        self.assertEqual(r.json()["revoked"], 0)
        self.assertEqual(len(bridge._DEVICE_TOKENS), 2)


class TestUaCapture(unittest.TestCase):
    def test_ua_is_clipped(self):
        class _Req:
            headers = {"user-agent": "U" * 5000}
        self.assertEqual(len(bridge._pair_ua(_Req())), 200)

    def test_missing_ua_is_empty(self):
        class _Req:
            headers = {}
        self.assertEqual(bridge._pair_ua(_Req()), "")


if __name__ == "__main__":
    unittest.main()
