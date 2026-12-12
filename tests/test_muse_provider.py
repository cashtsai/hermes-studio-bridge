"""muse_sdk 配置/偵測/名錄形狀 + bridge S8 的列表、失敗翻譯與能力宣告。

偵測鐵則(照 gemini/grok/opencode 模式):binary 不在 → configured() False
→ bridge 全面靜默缺席(caps 不宣告、v2 列表無列)—— CI/測試環境沒裝 muse
一樣全綠。

失敗翻譯(ADDING_A_PROVIDER 鐵則):**每一條 hint 都要講下一步**,
認不出的錯誤保留原始訊息(不吞唯一線索)。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="mu-provider-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import muse_sdk  # noqa: E402
import bridge  # noqa: E402


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="mu-cfg-")
        self.patches = [
            patch.object(muse_sdk, "_CONFIG_FILE",
                         os.path.join(self._dir, "muse.json")),
            patch.object(muse_sdk, "_PROVIDER_ENV", ""),
            patch.object(muse_sdk, "_MODEL_ENV", ""),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.environ.pop("META_API_KEY", None)

    def test_env_key_beats_file(self):
        muse_sdk.save_config(api_key="file-key")
        os.environ["META_API_KEY"] = "env-key"
        cfg = muse_sdk.load_config()
        self.assertEqual(cfg["api_key"], "env-key")
        self.assertEqual(cfg["source"], "env")

    def test_merge_write_keeps_other_fields(self):
        """只帶 model 的寫入不可以把 api_key / provider 洗掉(gemini 踩過)。"""
        muse_sdk.save_config(api_key="k1", provider="echo")
        muse_sdk.save_config(model="llama-4-muse")
        cfg = muse_sdk.load_config()
        self.assertEqual(cfg["api_key"], "k1")
        self.assertEqual(cfg["provider"], "echo")
        self.assertEqual(cfg["model"], "llama-4-muse")
        self.assertEqual(cfg["model_source"], "file")

    def test_env_provider_and_model_beat_file(self):
        muse_sdk.save_config(provider="echo", model="m-file")
        with patch.object(muse_sdk, "_PROVIDER_ENV", "env-prov"), \
                patch.object(muse_sdk, "_MODEL_ENV", "m-env"):
            cfg = muse_sdk.load_config()
        self.assertEqual((cfg["provider"], cfg["provider_source"]),
                         ("env-prov", "env"))
        self.assertEqual((cfg["model"], cfg["model_source"]), ("m-env", "env"))

    def test_config_file_is_0600(self):
        muse_sdk.save_config(api_key="secret")
        mode = os.stat(muse_sdk._CONFIG_FILE).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_corrupt_config_file_is_tolerated(self):
        """寬容解析:壞檔 = 未配置,絕不擋啟動、絕不丟例外。"""
        with open(muse_sdk._CONFIG_FILE, "w") as f:
            f.write("{not json!!")
        cfg = muse_sdk.load_config()
        self.assertEqual(cfg["api_key"], "")
        self.assertEqual(cfg["provider"], "")

    def test_bad_typed_fields_become_empty_strings(self):
        import json
        with open(muse_sdk._CONFIG_FILE, "w") as f:
            json.dump({"provider": 123, "model": None, "api_key": ["x"]}, f)
        cfg = muse_sdk.load_config()
        # str() 化之後非空也行,重點是不炸;None 要變空
        self.assertEqual(cfg["model"], "")
        self.assertIsInstance(cfg["provider"], str)


class DetectTest(unittest.TestCase):
    def test_env_bin_must_exist(self):
        with patch.dict(os.environ, {"POCKET_MUSE_BIN": "/no/such/muse"}):
            self.assertEqual(muse_sdk.muse_bin(), "")

    def test_env_bin_used_when_exists(self):
        f = os.path.join(_TMP, "fake-muse")
        open(f, "w").close()
        with patch.dict(os.environ, {"POCKET_MUSE_BIN": f}):
            self.assertEqual(muse_sdk.muse_bin(), f)

    def test_not_installed_means_silent_absence(self):
        with patch.object(muse_sdk, "muse_bin", lambda: ""):
            client = muse_sdk.MuseClient()
            self.assertFalse(client.configured())
        with patch.object(bridge.MUSE, "configured", lambda: False):
            rows = asyncio.run(bridge._muse_v2_rows())
            self.assertEqual(rows, [])

    def test_auth_state_never_requires_login(self):
        """spec §5.4:muse 未登入也全功能(echo 實測)—— required 必須
        False,app 不准畫登入牆(opencode 當閘門的教訓)。"""
        with patch.object(muse_sdk, "_AUTH_FILE",
                          os.path.join(_TMP, "nope-auth.json")), \
             patch.object(muse_sdk, "_CONFIG_FILE",
                          os.path.join(_TMP, "nope-cfg.json")):
            st = muse_sdk.auth_state()
            self.assertEqual(st, {"logged_in": False, "key_set": False,
                                  "required": False, "method": "none"})
        authf = os.path.join(_TMP, "auth-present.json")
        open(authf, "w").close()
        with patch.object(muse_sdk, "_AUTH_FILE", authf):
            st = muse_sdk.auth_state()
            self.assertEqual(st["method"], "login")
            self.assertFalse(st["required"])


class RowShapeTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="mu-row-")
        self.p1 = patch.object(muse_sdk, "_STATE_DIR", self._dir)
        self.p2 = patch.object(muse_sdk, "_SESSIONS_FILE",
                               os.path.join(self._dir, "sessions.json"))
        self.p1.start(); self.p2.start()

    def tearDown(self):
        self.p1.stop(); self.p2.stop()

    def test_v2_row_shape_serve(self):
        muse_sdk.remember_session("k1", "sid-1", title="任務 A")
        muse_sdk.transcript_append("k1", "assistant", "最後一句")
        row = muse_sdk.session_v2_row(muse_sdk.get_session("k1"))
        self.assertEqual(row["id"], "muse:k1")
        self.assertEqual(row["provider"], "muse")
        self.assertEqual(row["title"], "任務 A")
        self.assertEqual(row["subtitle"], "最後一句")
        self.assertIn("interrupt", row["capabilities"])
        self.assertIn("approve", row["capabilities"])

    def test_exec_backend_row_drops_approve_honestly(self):
        """exec 引擎 --disable-approval —— 宣告 approve 就是死按鈕。"""
        muse_sdk.remember_session("k1", "sid-1")
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "exec"}):
            row = muse_sdk.session_v2_row(muse_sdk.get_session("k1"))
        self.assertNotIn("approve", row["capabilities"])
        self.assertIn("interrupt", row["capabilities"], "kill 仍收得掉回合")

    def test_row_align_iso_timestamp_and_waiting_approval(self):
        muse_sdk.remember_session("k1", "sid-1")
        row = muse_sdk.session_v2_row(muse_sdk.get_session("k1"))
        out = bridge._mu_row_align(row, {"muse:k1": {"id": "mu-x"}})
        self.assertTrue(str(out["last_event_at"]).endswith("Z"),
                        f"要 ISO8601 UTC,不是 {out['last_event_at']!r}")
        self.assertEqual(out["status"], "waiting_approval",
                         "muse 審批永不過期 —— 列表看不出來就是永遠隱形")
        self.assertEqual(out["meta"]["approval"], {"id": "mu-x"})

    def test_default_row_offered_when_ledger_empty(self):
        with patch.object(bridge.MUSE, "configured", lambda: True):
            rows = asyncio.run(bridge._muse_v2_rows())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "muse:default",
                         "新裝也要有入口(第一則訊息才真正開 session)")


class FailureTextTest(unittest.TestCase):
    """_MU_FAILURE_RULES:每條 hint 都要講下一步(ADDING_A_PROVIDER 鐵則)。"""

    def test_auth_required_maps_to_login_guidance(self):
        e = muse_sdk.MuseError("login needed", code="TURN_authRequired")
        self.assertEqual(bridge._muse_failure_text(e),
                         muse_sdk.LOGIN_GUIDANCE)
        self.assertEqual(bridge._muse_failure_kind(e), "auth")
        self.assertIn("muse login", muse_sdk.LOGIN_GUIDANCE)
        self.assertIn("META_API_KEY", muse_sdk.LOGIN_GUIDANCE)

    def test_gate_off_maps_to_gate_msg(self):
        e = muse_sdk.MuseError("gate", code="GATE_OFF")
        self.assertEqual(bridge._muse_failure_text(e), muse_sdk.GATE_MSG)
        self.assertIn("POCKET_MUSE_BACKEND=exec", muse_sdk.GATE_MSG)

    def test_session_in_use_names_the_other_client(self):
        e = muse_sdk.MuseError("busy", code="SESSION_IN_USE")
        txt = bridge._muse_failure_text(e)
        self.assertIn("關掉", txt)
        self.assertEqual(bridge._muse_failure_kind(e), "session_in_use")

    def test_no_binary_names_install_command(self):
        e = muse_sdk.MuseError("muse CLI 不在這台主機", code="NO_BINARY")
        txt = bridge._muse_failure_text(e)
        self.assertIn("brew install --cask muse-code", txt)
        self.assertIn("POCKET_MUSE_BIN", txt)

    def test_backpressure_and_overload_are_busy_kind(self):
        for code in ("-32001", "-32031", "-32015"):
            e = muse_sdk.MuseError("x", code=code)
            self.assertEqual(bridge._muse_failure_kind(e), "busy", code)
        txt = bridge._muse_failure_text(
            muse_sdk.MuseError("overloaded", code="-32001"))
        self.assertIn("退避", txt, "要講 bridge 已經退避重試過了")

    def test_timeout_and_unavailable_kinds(self):
        self.assertEqual(bridge._muse_failure_kind(
            muse_sdk.MuseError("muse call timeout: turn/start",
                               code="TIMEOUT")), "timeout")
        self.assertEqual(bridge._muse_failure_kind(
            muse_sdk.MuseError("lost", code="PROCESS_LOST")), "unavailable")

    def test_unknown_error_keeps_raw_message(self):
        e = muse_sdk.MuseError("weird explosion xyz")
        self.assertIn("weird explosion xyz", bridge._muse_failure_text(e),
                      "認不出的錯誤不准吞 —— 原始訊息是唯一線索")

    def test_session_gone_and_capability_rules_present(self):
        for code, kind in (("-32024", "session_gone"),
                           ("-32020", "session_gone"),
                           ("-32010", "capability")):
            e = muse_sdk.MuseError("x", code=code)
            self.assertEqual(bridge._muse_failure_kind(e), kind, code)
            self.assertNotIn("Muse 回合失敗", bridge._muse_failure_text(e),
                             f"{code} 要有 hint,不是 raw fallback")

    def test_bare_buzai_in_server_message_is_not_no_binary(self):
        """needle「不在」太寬:server 的 TurnError 只要含這兩個常用字
        (「檔案不在」…)就會叫人去重裝一個明明在跑的 CLI。"""
        e = muse_sdk.MuseError("檔案不在,讀不到", code="TURN_FAILED")
        self.assertNotEqual(bridge._muse_failure_kind(e), "no_binary")
        e2 = muse_sdk.MuseError("muse CLI 不在這台主機(brew install …)",
                                code="NO_BINARY")
        self.assertEqual(bridge._muse_failure_kind(e2), "no_binary")

    def test_every_rule_hint_is_actionable(self):
        """守門的守門:表上每一條 hint 至少 12 字,且不是裸錯誤碼。"""
        for kind, needles, msg in bridge._MU_FAILURE_RULES:
            self.assertTrue(len(msg) >= 12, (kind, msg))
            self.assertTrue(needles, kind)


class CapsDeclarationTest(unittest.TestCase):
    def test_muse_caps_payload_includes_three_ops(self):
        payload = bridge._provider_caps_payload()
        self.assertIn("muse", payload)
        self.assertEqual(payload["muse"]["ops"],
                         ["archive", "history", "rename"])
        self.assertTrue(payload["muse"]["interrupt"])
        self.assertEqual(payload["muse"]["streaming"], "live")

    def test_muse_approvals_are_durable_not_live_only(self):
        caps = bridge._PROVIDER_CAPS["muse"]
        self.assertFalse(caps["approval_callbacks_live_only"],
                         "muse 審批 durable(openclaw 級)—— 標 live-only "
                         "app 會在 bridge 重啟後藏掉還能答的卡")
        # 預設 backend=serve → 審批線存在
        self.assertTrue(caps["approvals"])

    def test_failover_availability_has_muse_row(self):
        avail = bridge._failover_availability()
        self.assertIn("muse", avail)
        self.assertIn("installed", avail["muse"])
        self.assertTrue(avail["muse"]["logged_in"],
                        "muse 沒有登入牆(spec §5.4),logged_in 恆 True")


class ConfigEndpointTest(unittest.TestCase):
    def test_config_get_works_with_default_serve_client(self):
        """serve 引擎(預設)也要有 auth_used —— 之前只有 exec 引擎有,
        預設部署一開設定面板就 AttributeError 500(端點整個死著,
        而測試全綠 —— 因為沒有測試打過它)。"""
        self.assertTrue(hasattr(muse_sdk.MuseClient(), "auth_used"))
        from fastapi.testclient import TestClient
        http = TestClient(bridge.app)
        env = dict(os.environ)
        env.pop("POCKET_MUSE_BACKEND", None)
        with patch.dict(os.environ, env, clear=True), \
                patch.object(bridge, "MUSE", muse_sdk.MuseClient()):
            r = http.get("/app/v1/muse/config",
                         headers={"Authorization": "Bearer test-unit-token"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["auth_used"], "")
        self.assertEqual(body["backend"], "serve")


class ApprovalRefetchTest(unittest.TestCase):
    """_mu_approval_meta_for 的兩種「沒拿到 meta」必須分得開:
    refetch 失敗(TUI 佔用/overloaded)= 暫時查不到 → 503 可重試;
    listPending 成功但查無此筆 = 真的不在了 → None(呼叫端才可標 expired)。
    混為一談會把永不過期的 durable 審批誤標 expired(spec §1.6)。"""

    def test_refetch_failure_raises_503_not_none(self):
        async def boom(key):
            raise muse_sdk.MuseError(
                "這條 Muse session 正被另一個客戶端佔用",
                code="SESSION_IN_USE")
        row = {"session_id": "muse:k1"}
        with patch.object(bridge.MUSE, "ensure_session", boom, create=True):
            with self.assertRaises(Exception) as ctx:
                asyncio.run(bridge._mu_approval_meta_for("mu-x1", row))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 503,
                         "暫時連不上要 503 可重試,不是 None → expired")

    def test_genuinely_absent_returns_none(self):
        async def ok(key):
            return "sid-1"

        async def listp(method, params, timeout=None):
            return {"approvals": [], "userInputs": []}
        row = {"session_id": "muse:k1"}
        with patch.object(bridge.MUSE, "ensure_session", ok, create=True), \
                patch.object(bridge.MUSE, "msp", listp, create=True):
            meta = asyncio.run(bridge._mu_approval_meta_for("mu-x2", row))
        self.assertIsNone(meta, "listPending 查過且不在 → None(可標 expired)")


class CardSourceTest(unittest.TestCase):
    def test_v2_card_source_muse_maps_to_mu(self):
        with patch.object(bridge.MUSE, "configured", lambda: True):
            self.assertEqual(bridge._v2_card_source("muse:k1"), ("mu", "k1"))

    def test_v2_card_source_404_when_not_installed(self):
        from fastapi import HTTPException
        with patch.object(bridge.MUSE, "configured", lambda: False):
            with self.assertRaises(HTTPException) as ctx:
                bridge._v2_card_source("muse:k1")
            self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
