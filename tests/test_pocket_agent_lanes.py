"""Pocket CC/CX agent bindings."""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

_TMP = tempfile.mkdtemp(prefix="pocket-agent-lanes-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class FakeRequest:
    client = None
    url = type("_U", (), {"path": "/test"})()
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class _FakeCc2Session:
    """只長出 `v2_cc2_resume_history` 會碰到的那幾個面 —— 刻意不碰真的 SDK。"""

    def __init__(self, name, workdir):
        self.name = name
        self.workdir = workdir
        self.sdk_session_id = ""
        self.seeded = False
        self.hinted = False

    def _seed_history(self):
        self.seeded = True

    def _upsert_resume_hint_card(self):
        self.hinted = True


class _FakeCc2Registry:
    def __init__(self):
        self.sessions = {}
        self.saved = 0

    def get(self, name):
        return self.sessions.get(name)

    def ensure(self, name, workdir=""):
        sess = self.sessions.get(name)
        if sess is None:
            sess = self.sessions[name] = _FakeCc2Session(name, workdir)
        return sess

    def save(self):
        self.saved += 1


class TestPocketAgentLanes(unittest.IsolatedAsyncioTestCase):
    async def test_activate_cc_lane_resumes_history_sid_into_fixed_tmux(self):
        cwd = tempfile.mkdtemp(prefix="pocket-cc-cwd-")
        sid = "12345678-1234-1234-1234-123456789abc"
        tmux = AsyncMock(return_value=(0, "", ""))
        remote_log = "/tmp/pocket-cc-test.remote.log"
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "POCKET_CC_TMUX", "pocket-cc-test"),
            patch.object(bridge, "_cchist_find", return_value="/tmp/session.jsonl"),
            patch.object(bridge, "_cchist_meta", return_value={"cwd": cwd, "title": "resume me"}),
            patch.object(bridge, "_tmux_alive", AsyncMock(return_value=False)),
            patch.object(bridge, "_tmux_run", tmux),
            patch.object(bridge, "_run_ccsess", AsyncMock(return_value="")),
            patch.object(bridge, "_cc_wait_ready", AsyncMock(return_value=True)),
            patch.object(bridge, "_pocket_lane_note"),
            patch.object(bridge, "_cc_write_resume_pin"),
            patch.object(bridge, "_cc_write_remote_control_pin") as remote_pin,
            patch.object(bridge, "_cc_remote_debug_path", return_value=remote_log),
            patch.object(bridge, "_cc_register_explicit_resume", AsyncMock()),
            patch.object(bridge, "_cc_cache_sid"),
            patch.object(bridge, "_cc_mark_app_owned"),
        ):
            res = await bridge.app_agent_lane_activate(
                "cc", FakeRequest({"session_id": sid})
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["session"]["name"], "pocket-cc-test")
        self.assertEqual(res["session"]["sessionId"], sid)
        self.assertIn(
            ("new-session", "-d", "-s", "pocket-cc-test", "-c", os.path.realpath(cwd),
             bridge.CLAUDE_BIN, "--resume", sid,
             "--remote-control", "pocket-cc-test", "--debug-file", remote_log),
            [call.args for call in tmux.await_args_list],
        )
        remote_pin.assert_called_once_with("pocket-cc-test")

    async def test_activate_existing_cc_lane_restarts_when_remote_control_is_missing(self):
        cwd = tempfile.mkdtemp(prefix="pocket-cc-existing-cwd-")
        sid = "23456789-2345-2345-2345-23456789abcd"
        replace = AsyncMock()
        register = AsyncMock()
        remote_log = "/tmp/pocket-cc-existing.remote.log"
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "POCKET_CC_TMUX", "pocket-cc-existing"),
            patch.object(bridge, "_tmux_alive", AsyncMock(return_value=True)),
            patch.object(bridge, "_cc_pane_session_id", AsyncMock(return_value=sid)),
            patch.object(bridge, "_cc_pane_has_remote_control", AsyncMock(return_value=False)),
            patch.object(bridge, "_pocket_tmux_replace", replace),
            patch.object(bridge, "_cc_wait_ready", AsyncMock(return_value=True)),
            patch.object(bridge, "_cc_register_explicit_resume", register),
            patch.object(bridge, "_cc_remote_debug_path", return_value=remote_log),
            patch.object(bridge, "_cc_write_remote_control_pin"),
            patch.object(bridge, "_cc_write_resume_pin"),
            patch.object(bridge, "_cc_cache_sid"),
            patch.object(bridge, "_cc_mark_app_owned"),
            patch.object(bridge, "_pocket_lane_note"),
        ):
            res = await bridge.app_agent_lane_activate(
                "cc", FakeRequest({"session_id": sid, "cwd": cwd, "adopt_source": False})
            )

        self.assertEqual(res["session"]["status"], "running")
        replace.assert_awaited_once_with(
            "pocket-cc-existing", os.path.realpath(cwd),
            [bridge.CLAUDE_BIN, "--resume", sid,
             "--remote-control", "pocket-cc-existing", "--debug-file", remote_log],
        )
        register.assert_awaited_once_with("pocket-cc-existing", os.path.realpath(cwd))

    async def test_cc_question_choice_sends_digit_then_enter(self):
        tmux = AsyncMock(return_value=(0, "", ""))
        pane = "Choose a release lane\n  1. Stable\n  2. Preview\nEnter to select"
        with (
            patch.object(bridge, "_tmux_alive", AsyncMock(return_value=True)),
            patch.object(bridge, "_tmux_capture_cached", AsyncMock(return_value=pane)),
            patch.object(bridge, "_cc_conf_rows", return_value=[]),
            patch.object(bridge, "_tmux_run", tmux),
        ):
            res = await bridge._cc_key_core("pocket-cc-test", "2")

        self.assertTrue(res["ok"])
        self.assertEqual(
            [call.args for call in tmux.await_args_list],
            [("send-keys", "-t", "pocket-cc-test", "-l", "2"),
             ("send-keys", "-t", "pocket-cc-test", "Enter")],
        )

    async def test_live_source_session_is_reused_in_place(self):
        cwd = tempfile.mkdtemp(prefix="pocket-cc-source-cwd-")
        sid = "34567890-3456-3456-3456-34567890abcd"
        write_pin = Mock()
        replace = AsyncMock()
        with (
            patch.object(bridge, "_tmux_alive", AsyncMock(return_value=True)),
            patch.object(bridge, "_cc_pane_session_id", AsyncMock(return_value=sid)),
            patch.object(bridge, "_cc_pane_has_remote_control", AsyncMock(return_value=True)),
            patch.object(bridge, "_pocket_tmux_replace", replace),
            patch.object(bridge, "_cc_register_explicit_resume", AsyncMock()),
            patch.object(bridge, "_cc_write_remote_control_pin"),
            patch.object(bridge, "_cc_write_resume_pin", write_pin),
            patch.object(bridge, "_cc_cache_sid"),
            patch.object(bridge, "_cc_mark_app_owned"),
            patch.object(bridge, "_pocket_lane_note"),
        ):
            res = await bridge._pocket_bind_cc_source(
                "cc-source", sid, cwd, "Existing Claude App session"
            )

        self.assertEqual(res["name"], "cc-source")
        self.assertEqual(res["sessionId"], sid)
        write_pin.assert_called_once_with("cc-source", sid)
        replace.assert_not_awaited()

    async def test_bind_refuses_cc2_backed_name(self):
        """12-21 殭屍案:名字已遷 cc2 → 絕不為它重生 tmux(雙寫+撞名蓋路由)。"""
        cwd = tempfile.mkdtemp(prefix="pocket-cc-source-cwd-")
        sid = "45678901-4567-4567-4567-45678901abcd"
        replace = AsyncMock()
        fake_reg = Mock()
        fake_reg.get.return_value = object()   # cc2 registry 有這個名字
        with (
            patch.object(bridge.cc_sdk, "registry", Mock(return_value=fake_reg)),
            patch.object(bridge, "_pocket_tmux_replace", replace),
            patch.object(bridge, "_cc_write_remote_control_pin") as pin,
            patch.object(bridge, "_cc_register_explicit_resume", AsyncMock()) as reg,
        ):
            with self.assertRaises(Exception) as ctx:
                await bridge._pocket_bind_cc_source("FLiPER", sid, cwd, "t")
        self.assertIn("409", str(getattr(ctx.exception, "status_code", ""))
                      or str(ctx.exception))
        replace.assert_not_awaited()
        pin.assert_not_called()
        reg.assert_not_awaited()

    async def test_activate_live_source_returns_original_tmux_name(self):
        sid = "45678901-4567-4567-4567-45678901abcd"
        session = {
            "name": "cc-original", "workdir": "/tmp", "status": "running",
            "sessionId": sid, "sessionTitle": "Original",
        }
        bind = AsyncMock(return_value=session)
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_selected_cc", AsyncMock(
                return_value=(sid, "/tmp", "Original", "cc-original"))),
            patch.object(bridge, "_pocket_bind_cc_source", bind),
        ):
            res = await bridge.app_agent_lane_activate(
                "cc", FakeRequest({"name": "cc-original", "session_id": sid})
            )

        self.assertEqual(res["tmux"], "cc-original")
        self.assertEqual(res["session"]["name"], "cc-original")
        bind.assert_awaited_once_with("cc-original", sid, "/tmp", "Original")

    async def test_activate_codex_lane_uses_app_server_without_tmux(self):
        cwd = tempfile.mkdtemp(prefix="pocket-cx-cwd-")
        replace = AsyncMock()
        note = Mock()
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_tmux_replace", replace),
            patch.object(bridge, "_pocket_lane_note", note),
        ):
            res = await bridge.app_agent_lane_activate(
                "codex", FakeRequest({"thread_id": "thread-123", "workdir": cwd, "name": "CX"})
            )

        self.assertTrue(res["ok"])
        self.assertIsNone(res["tmux"])
        self.assertEqual(res["session"]["thread_id"], "thread-123")
        self.assertEqual(res["session"]["source"], "codex-app-server")
        replace.assert_not_awaited()
        note.assert_called_once_with("codex", "", "thread-123", os.path.realpath(cwd), "CX")

    async def test_cc_history_resume_接回成_cc2_而不是開一個_tmux(self):
        """P6(2026-12-22):`/cchistory/{sid}/resume` 改接成 cc2。

        退役掉的是「開一個新 tmux session 跑 `claude --resume <id>`、寫進
        CCSESS_CONF、再落一份 resume pin」那整條路。對 app 的回傳形狀
        (`{ok, name, cwd}`)**一個位元都不准變** —— 那是它唯一的客戶。
        """
        cwd = tempfile.mkdtemp(prefix="pocket-history-cwd-")
        sid = "87654321-4321-4321-4321-cba987654321"
        reg = _FakeCc2Registry()
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_cchist_find", return_value="/tmp/session.jsonl"),
            patch.object(bridge, "_cchist_meta", return_value={"cwd": cwd}),
            patch.object(bridge.cc_sdk, "enabled", lambda: True),
            patch.object(bridge.cc_sdk, "registry", lambda: reg),
            patch.object(bridge.cc_sdk, "_live_session_ids", lambda: set()),
        ):
            res = await bridge.cc_history_resume(sid, FakeRequest({}))

        self.assertTrue(res["ok"])
        self.assertEqual(res["name"], f"cc-{sid[:8]}")
        self.assertEqual(res["cwd"], cwd)
        # 真的建在 cc2 registry 裡,而且綁回原本那條 transcript。
        sess = reg.get(f"cc-{sid[:8]}")
        self.assertIsNotNone(sess, "沒建進 cc2 registry = 接回其實沒發生")
        self.assertEqual(sess.sdk_session_id, sid)
        self.assertEqual(sess.workdir, cwd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
