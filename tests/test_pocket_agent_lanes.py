"""Pocket CC/CX agent bindings."""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

import contextlib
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
    """只長出 lane 綁定會碰到的那幾個面 —— 刻意不碰真的 SDK。"""

    def __init__(self, name, workdir):
        self.name = name
        self.workdir = workdir
        self.sdk_session_id = ""
        self.client = None          # cc2 是 lazy 連線:還沒連就是 None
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


@contextlib.contextmanager
def _cc2_env(reg, live=()):
    """把 lane 綁定需要的 cc2 面一次裝好(enabled / registry / 誰正握著)。

    ⚠️ 包成一個 context manager 而不是回傳 tuple:`with (...)` 的項目清單裡
    **不能**放 `*unpack`(SyntaxError),踩過一次。
    """
    with (
        patch.object(bridge.cc_sdk, "enabled", lambda: True),
        patch.object(bridge.cc_sdk, "registry", lambda: reg),
        patch.object(bridge.cc_sdk, "_live_session_ids", lambda: set(live)),
    ):
        yield


class TestPocketAgentLanes(unittest.IsolatedAsyncioTestCase):
    """P6(2026-12-22):CC lane 不再是「就地重啟具名 tmux」,而是綁成一條 cc2。

    舊版這裡驗的是 `tmux new-session … claude --resume <sid> --remote-control`
    的 argv、remote-control pin、以及 `pocket-cc` 固定 lane。那條路整個退役了
    (Agent SDK 不吃 `--remote-control`),所以改驗**綁定本身**:同一份
    transcript、單一寫入者、回傳形狀不變。
    """

    async def test_activate_cc_lane_binds_history_sid_into_cc2(self):
        """只給一個歷史 sid(沒有來源名字)→ 建一條 hist-xxxxxxxx 的 cc2。"""
        cwd = tempfile.mkdtemp(prefix="pocket-cc-cwd-")
        sid = "12345678-1234-1234-1234-123456789abc"
        reg = _FakeCc2Registry()
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_cchist_find", return_value="/tmp/session.jsonl"),
            patch.object(bridge, "_cchist_meta",
                         return_value={"cwd": cwd, "title": "resume me"}),
            patch.object(bridge, "_pocket_lane_note"),
            _cc2_env(reg),
        ):
            res = await bridge.app_agent_lane_activate(
                "cc", FakeRequest({"session_id": sid})
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "claude_code")
        name = f"hist-{sid[:8]}"
        self.assertEqual(res["session"]["name"], name)
        self.assertEqual(res["session"]["sessionId"], sid)
        # `tmux` 這個鍵名為了相容舊 app 保留,但裝的是 cc2 的 session 名。
        self.assertEqual(res["tmux"], name)
        sess = reg.get(name)
        self.assertIsNotNone(sess, "沒建進 cc2 registry = 綁定其實沒發生")
        self.assertEqual(sess.sdk_session_id, sid)
        self.assertEqual(sess.workdir, os.path.realpath(cwd))
        self.assertTrue(sess.seeded, "沒 seed 歷史 → 畫面一進去會是空的")
        self.assertTrue(sess.hinted)
        self.assertGreaterEqual(reg.saved, 1, "沒 save = 重啟後綁定就不見了")

    async def test_activate_cc_lane_reuses_existing_cc2_session(self):
        """名字已經是 cc2 且指著同一條 transcript → 原地接手,不重新 seed。

        12-21 殭屍案的反面教材:當時是「名字已遷 cc2 卻還為它重生一個 tmux」,
        造成雙寫 + 撞名蓋路由。現在 cc2 是唯一後端,同名同 sid 就是同一條,
        **不准**再 seed 一次(會重複灌歷史卡)。
        """
        cwd = tempfile.mkdtemp(prefix="pocket-cc-existing-cwd-")
        sid = "23456789-2345-2345-2345-23456789abcd"
        reg = _FakeCc2Registry()
        sess = reg.ensure("FLiPER", workdir=os.path.realpath(cwd))
        sess.sdk_session_id = sid
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_lane_note"),
            _cc2_env(reg, live=[sid]),   # 自己持有也不該被擋
        ):
            res = await bridge.app_agent_lane_activate(
                "cc", FakeRequest({"name": "FLiPER", "session_id": sid, "cwd": cwd})
            )

        self.assertEqual(res["session"]["name"], "FLiPER")
        self.assertEqual(res["session"]["sessionId"], sid)
        self.assertEqual(res["session"]["status"], "starting")  # client 還沒連
        self.assertFalse(sess.seeded, "既有 session 不該被重新 seed")
        self.assertEqual(len(reg.sessions), 1, "不該多生一條同義 session")

    async def test_activate_refuses_when_name_points_at_another_transcript(self):
        """同一個名字指著別條 transcript → 409,不默默改綁。

        默默改綁等於把使用者正在看的那條對話換掉,而且舊 sid 的卡片會留在
        畫面上變成鬼影。
        """
        cwd = tempfile.mkdtemp(prefix="pocket-cc-moved-cwd-")
        sid = "34567890-3456-3456-3456-34567890abcd"
        reg = _FakeCc2Registry()
        sess = reg.ensure("FLiPER", workdir=os.path.realpath(cwd))
        sess.sdk_session_id = "99999999-9999-9999-9999-999999999999"
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_lane_note") as note,
            _cc2_env(reg),
        ):
            with self.assertRaises(Exception) as ctx:
                await bridge.app_agent_lane_activate(
                    "cc", FakeRequest({"name": "FLiPER", "session_id": sid,
                                       "cwd": cwd})
                )
        self.assertEqual(getattr(ctx.exception, "status_code", None), 409)
        self.assertEqual(sess.sdk_session_id,
                         "99999999-9999-9999-9999-999999999999")
        note.assert_not_called()

    async def test_activate_refuses_session_held_by_another_claude(self):
        """sid 正被另一個 claude 行程握著 → 409 SESSION_HELD。

        SDK/CLI 都沒有檔案鎖,兩個寫入者會讓 transcript 的父子鏈分岔 ——
        這條守門是 P6 之後唯一擋得住雙寫的東西。
        """
        cwd = tempfile.mkdtemp(prefix="pocket-cc-held-cwd-")
        sid = "45678901-4567-4567-4567-45678901abcd"
        reg = _FakeCc2Registry()
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_lane_note"),
            _cc2_env(reg, live=[sid]),
        ):
            with self.assertRaises(Exception) as ctx:
                await bridge.app_agent_lane_activate(
                    "cc", FakeRequest({"session_id": sid, "cwd": cwd})
                )
        self.assertEqual(getattr(ctx.exception, "status_code", None), 409)
        self.assertEqual(reg.sessions, {}, "被擋下來還是建了 = 守門沒作用")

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

    async def test_activate_codex_lane_uses_app_server_without_tmux(self):
        cwd = tempfile.mkdtemp(prefix="pocket-cx-cwd-")
        note = Mock()
        with (
            patch.object(bridge, "_check_auth"),
            patch.object(bridge, "_pocket_lane_note", note),
        ):
            res = await bridge.app_agent_lane_activate(
                "codex", FakeRequest({"thread_id": "thread-123", "workdir": cwd, "name": "CX"})
            )

        self.assertTrue(res["ok"])
        self.assertIsNone(res["tmux"])
        self.assertEqual(res["session"]["thread_id"], "thread-123")
        self.assertEqual(res["session"]["source"], "codex-app-server")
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
            _cc2_env(reg),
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
