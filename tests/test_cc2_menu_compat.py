"""cc2 選單轉接層測試(2026-12-22 選單案)。

病史:機主在 app 選單切審核模式「看起來成功、實際沒效」。查出三個斷點,
全在**轉接層**而不在 cc2 本體:

  ① v1 `/ccsessions/{name}/mode` 的 cc2 分支把整包 body 轉給
     v2_cc2_settings,但 app 送的是 {"mode": …} 而 settings 只讀
     `permission_mode` → **HTTP 200 空轉**(最惡劣的一種:畫面切了、
     實際沒改、沒有任何錯誤)。
  ② v1 `/ccsessions/{name}/model` 有生效,但回應缺 app 期待的
     {model, confirmed} → app decode 失敗把成功當失敗回滾。
  ③ v1 `/ccsessions/{name}/status`(app 讀當前 mode/model 的來源)對
     cc2 名字 404;統一控制面的 config GET 用 `claude_code:<name>` 這個
     id,而 _v2_op_provider 不解析後端 → cc2 的 config_read 格打不到。

教訓同 test_cc2_routes:**單元測試驗得了模組,驗不了接線。**
"""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="cc2-menu-")
os.environ["CC_SDK_STATE"] = os.path.join(_TMP, "sessions.json")
os.environ["CC_SDK_PROVIDER"] = "1"
os.environ["CC_SDK_ADOPT_BY_CWD"] = "0"
os.environ["CC_SDK_CLAUDE_PROJECTS"] = os.path.join(_TMP, "projects")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import cc_sdk  # noqa: E402


class CC2MenuCompatTest(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        try:
            from tests.test_codex_server_requests import reset_auth_throttle
            reset_auth_throttle()
        except Exception:  # noqa: BLE001
            pass
        self.auth = {"Authorization": "Bearer " + bridge.BRIDGE_TOKEN}
        self.http = TestClient(bridge.app)
        cc_sdk.reset_registry_for_tests()
        self.reg = cc_sdk.registry()
        self.sess = self.reg.ensure("m1", workdir="/tmp")
        # 讓 _cc_backend 把 m1 判成 cc2(列表規則:先 tmux,找不到才 cc2)
        self._patches = [
            patch.object(bridge, "_cc_conf_rows", return_value=[]),
            patch.object(bridge, "CC_LIST_INCLUDES_CC2", True),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    # ── ① /mode:app 的 {"mode": …} 必須真的生效 ──────────────────

    def test_mode_app_payload_applies(self):
        r = self.http.post("/ccsessions/m1/mode",
                           json={"mode": "acceptEdits"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["mode"], "acceptEdits")
        self.assertEqual(body["presses"], 0)          # app 期待的欄位
        self.assertEqual(self.sess.permission_mode, "acceptEdits")

    def test_mode_normal_maps_to_default_and_echoes_app_vocab(self):
        """app 的「一般」tag 是 normal;SDK 存 default,但回應必須講 app 的話,
        否則選單的選中格永遠對不上。"""
        r = self.http.post("/ccsessions/m1/mode",
                           json={"mode": "normal"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["mode"], "normal")       # app 字彙
        self.assertEqual(body["permission_mode"], "default")  # SDK 字彙
        self.assertEqual(self.sess.permission_mode, "default")

    def test_mode_bypass_permissions_accepted(self):
        """「全自動」= bypassPermissions,機主「一直要手動按」的真解。"""
        r = self.http.post("/ccsessions/m1/mode",
                           json={"mode": "bypassPermissions"},
                           headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.sess.permission_mode, "bypassPermissions")

    def test_mode_unknown_is_400_not_silent_noop(self):
        before = self.sess.permission_mode
        r = self.http.post("/ccsessions/m1/mode",
                           json={"mode": "yolo"}, headers=self.auth)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.sess.permission_mode, before)

    def test_mode_missing_field_is_400_not_silent_noop(self):
        """①的病根本尊:沒有認得的欄位必須 400,不准 200 空轉。"""
        r = self.http.post("/ccsessions/m1/mode",
                           json={"foo": "bar"}, headers=self.auth)
        self.assertEqual(r.status_code, 400)

    # ── ② /model:回應要帶 {model, confirmed} ─────────────────────

    def test_model_response_shape(self):
        r = self.http.post("/ccsessions/m1/model",
                           json={"model": "opus"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["model"], "opus")
        self.assertIs(body["confirmed"], True)
        self.assertEqual(self.sess.model, "opus")

    def test_model_missing_is_400(self):
        r = self.http.post("/ccsessions/m1/model", json={}, headers=self.auth)
        self.assertEqual(r.status_code, 400)

    # ── ③ /status:cc2 名字要回當前 mode/model ────────────────────

    def test_status_returns_runtime_state(self):
        self.sess.permission_mode = "default"
        self.sess.model = "sonnet"
        r = self.http.get("/ccsessions/m1/status", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["mode"], "normal")       # app 字彙
        self.assertEqual(body["model"], "sonnet")
        self.assertTrue(body["running"])
        self.assertEqual(body["backend"], "cc2")

    def test_status_unknown_name_still_404(self):
        r = self.http.get("/ccsessions/nope/status", headers=self.auth)
        self.assertEqual(r.status_code, 404)

    # ── 統一控制面:config GET/POST 用 claude_code:<name> id ────────

    def test_config_read_via_claude_code_id(self):
        self.sess.permission_mode = "plan"
        self.sess.model = "opus"
        r = self.http.get("/app/v2/sessions/claude_code:m1/config",
                          headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["permission_mode"], "plan")
        self.assertEqual(body["model"], "opus")

    def test_config_read_via_cc2_id(self):
        r = self.http.get("/app/v2/sessions/cc2:m1/config", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("permission_mode", r.json())

    def test_config_write_via_claude_code_id(self):
        r = self.http.post("/app/v2/sessions/claude_code:m1/config",
                           json={"permission_mode": "acceptEdits"},
                           headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.sess.permission_mode, "acceptEdits")

    def test_config_read_tmux_name_stays_404(self):
        """tmux CC 的 graceful absence 不准被打破(app 據 404 藏設定區)。"""
        with patch.object(bridge, "_cc_conf_rows",
                          return_value=[("t1", "/tmp", "1")]):
            r = self.http.get("/app/v2/sessions/claude_code:t1/config",
                              headers=self.auth)
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
