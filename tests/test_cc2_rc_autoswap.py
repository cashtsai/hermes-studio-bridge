import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cc_sdk  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
NAME = "Pocket-Main"


def _fake_session_dir(entries):
    """建一個假的 ~/.claude/sessions 目錄,entries = [(pid, sid), …]。
    回傳值給 expanduser patch 用:把 `~/.claude/sessions/*.json` 映到
    `<tmpdir>/*.json`(保留萬用字元,glob 才掃得到)。"""
    d = tempfile.mkdtemp()
    for i, (pid, sid) in enumerate(entries):
        with open(os.path.join(d, f"{i}.json"), "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "sessionId": sid}, f)
    return lambda p: os.path.join(d, "*.json") if "sessions" in p else p


class FakeSess:
    """最小 CCSdkSession 替身:只有自動交接路徑摸得到的欄位。"""
    def __init__(self):
        self.name = NAME
        self.sdk_session_id = SID
        self.workdir = "/tmp"
        self.busy = False
        self.queue = []
        self.archived = False
        self.client = None
        self._rc_reclaimed = False
        self._rc_handback_task = None
        self.torn_down = 0
        self.spawned = 0

    async def _teardown_client(self):
        self.torn_down += 1
        self.client = None

    def _spawn_rc(self):
        self.spawned += 1

    # 借用真實實作
    _try_reclaim_from_rc = cc_sdk.CCSdkSession._try_reclaim_from_rc
    _cancel_rc_handback = cc_sdk.CCSdkSession._cancel_rc_handback
    _schedule_rc_handback = cc_sdk.CCSdkSession._schedule_rc_handback
    _rc_handback_after_delay = cc_sdk.CCSdkSession._rc_handback_after_delay


class TestRcHolder(unittest.TestCase):
    """_rc_holder:只認「自家 RC 行程」,別人的終端機不碰。"""

    def test_matches_own_rc_process(self):
        mapper = _fake_session_dir([(os.getpid(), SID)])
        cmd = (f"script -q /dev/null claude --resume {SID} "
               f"--remote-control {NAME}")
        with patch.object(cc_sdk.os.path, "expanduser",
                          side_effect=mapper), \
             patch.object(cc_sdk, "_holder_cmdline", return_value=cmd):
            self.assertEqual(cc_sdk._rc_holder(SID, NAME), os.getpid())

    def test_bare_terminal_resume_is_not_ours(self):
        """裸 `claude --resume`(使用者終端機)不是自家 RC → 0,不殺。"""
        mapper = _fake_session_dir([(os.getpid(), SID)])
        with patch.object(cc_sdk.os.path, "expanduser",
                   side_effect=mapper), \
             patch.object(cc_sdk, "_holder_cmdline",
                          return_value=f"claude --resume {SID}"):
            self.assertEqual(cc_sdk._rc_holder(SID, NAME), 0)

    def test_other_session_name_is_not_ours(self):
        mapper = _fake_session_dir([(os.getpid(), SID)])
        cmd = f"claude --resume {SID} --remote-control Other-Name"
        with patch.object(cc_sdk.os.path, "expanduser",
                          side_effect=mapper), \
             patch.object(cc_sdk, "_holder_cmdline", return_value=cmd):
            self.assertEqual(cc_sdk._rc_holder(SID, NAME), 0)

    def test_dead_pid_is_not_a_holder(self):
        mapper = _fake_session_dir([(2 ** 22 + 1234, SID)])  # 幾乎必死的 pid
        with patch.object(cc_sdk.os.path, "expanduser", side_effect=mapper):
            self.assertEqual(cc_sdk._rc_holder(SID, NAME), 0)


class TestReclaim(unittest.TestCase):
    """_try_reclaim_from_rc:收回的三個閘門(開關/忙碌/殺不死)。"""

    def _run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_autoswap_off_never_reclaims(self):
        s = FakeSess()
        with patch.object(cc_sdk, "_RC_AUTOSWAP", False), \
             patch.object(cc_sdk, "_rc_holder", return_value=12345):
            self.assertFalse(self._run(s._try_reclaim_from_rc()))
        self.assertFalse(s._rc_reclaimed)

    def test_busy_rc_not_reclaimed(self):
        """transcript 剛被寫(官方 app 正在跑回合)→ 不搶。"""
        s = FakeSess()
        tf = tempfile.NamedTemporaryFile(delete=False)
        tf.close()
        os.utime(tf.name, None)   # mtime = now
        with patch.object(cc_sdk, "_RC_AUTOSWAP", True), \
             patch.object(cc_sdk, "_rc_holder", return_value=12345), \
             patch.object(cc_sdk, "transcript_path", return_value=tf.name):
            self.assertFalse(self._run(s._try_reclaim_from_rc()))
        self.assertFalse(s._rc_reclaimed)

    def test_idle_rc_is_reclaimed(self):
        s = FakeSess()
        tf = tempfile.NamedTemporaryFile(delete=False)
        tf.close()
        old = time.time() - 120
        os.utime(tf.name, (old, old))   # 閒置已久
        killed = []
        alive = {"v": True}

        def fake_killpg(pgid, sig):
            killed.append(sig)
            alive["v"] = False

        def fake_kill(pid, sig):
            if sig == 0 and not alive["v"]:
                raise ProcessLookupError
            if sig == 0:
                return
            alive["v"] = False

        with patch.object(cc_sdk, "_RC_AUTOSWAP", True), \
             patch.object(cc_sdk, "_rc_holder", return_value=12345), \
             patch.object(cc_sdk, "transcript_path", return_value=tf.name), \
             patch.object(cc_sdk, "_rc_cleanup_wrappers"), \
             patch.object(cc_sdk.os, "getpgid", return_value=12345), \
             patch.object(cc_sdk.os, "killpg", side_effect=fake_killpg), \
             patch.object(cc_sdk.os, "kill", side_effect=fake_kill), \
             patch.object(cc_sdk, "_log"):
            self.assertTrue(self._run(s._try_reclaim_from_rc()))
        self.assertTrue(s._rc_reclaimed)
        self.assertEqual(killed, [cc_sdk.signal.SIGTERM])

    def test_pending_tool_call_blocks_reclaim(self):
        """mtime 已閒置但 transcript 尾端懸著 tool_use → 回合進行中,不搶。
        (12-22 實戰:長 Bash 期間 transcript 安靜 >10s,官方 app 回合被腰斬。)"""
        s = FakeSess()
        tf = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                         delete=False, encoding="utf-8")
        tf.write(json.dumps({"type": "user", "message": {
            "content": [{"type": "text", "text": "merge it"}]}}) + "\n")
        tf.write(json.dumps({"type": "assistant", "message": {
            "content": [{"type": "tool_use", "id": "tu_1",
                         "name": "Bash", "input": {}}]}}) + "\n")
        tf.close()
        old = time.time() - 120
        os.utime(tf.name, (old, old))   # mtime 看起來閒置
        with patch.object(cc_sdk, "_RC_AUTOSWAP", True), \
             patch.object(cc_sdk, "_rc_holder", return_value=12345), \
             patch.object(cc_sdk, "transcript_path", return_value=tf.name), \
             patch.object(cc_sdk, "_log"):
            self.assertFalse(self._run(s._try_reclaim_from_rc()))
        self.assertFalse(s._rc_reclaimed)


class TestTranscriptToolPending(unittest.TestCase):
    """_transcript_tool_pending:只認懸著的 tool_use,讀不懂不擋路。"""

    def _write(self, rows):
        tf = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                         delete=False, encoding="utf-8")
        for r in rows:
            tf.write(json.dumps(r) + "\n")
        tf.close()
        return tf.name

    def test_trailing_tool_use_is_pending(self):
        p = self._write([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tu_1", "name": "Bash"}]}},
        ])
        self.assertTrue(cc_sdk._transcript_tool_pending(p))

    def test_plain_assistant_text_is_idle(self):
        p = self._write([
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "done"}]}},
        ])
        self.assertFalse(cc_sdk._transcript_tool_pending(p))

    def test_tool_result_delivered_is_not_pending(self):
        p = self._write([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tu_1", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu_1"}]}},
        ])
        self.assertFalse(cc_sdk._transcript_tool_pending(p))

    def test_unreadable_file_is_not_pending(self):
        self.assertFalse(cc_sdk._transcript_tool_pending("/no/such/file.jsonl"))


class TestHandback(unittest.TestCase):
    """歸還:只有收回過才排程;醒來時被別人持有就縮手。"""

    def _run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_no_reclaim_no_handback(self):
        s = FakeSess()
        s._rc_reclaimed = False

        async def go():
            s._schedule_rc_handback()
            self.assertIsNone(s._rc_handback_task)
        self._run(go())

    def test_handback_spawns_rc_after_delay(self):
        """歸還鐵律:先收自己的 client,再檢查持有者,然後 spawn。"""
        s = FakeSess()
        s._rc_reclaimed = True
        with patch.object(cc_sdk, "_RC_HANDBACK_DELAY_S", 0.01), \
             patch.object(cc_sdk, "_live_session_ids", return_value=set()), \
             patch.object(cc_sdk, "_rc_cleanup_wrappers"), \
             patch.object(cc_sdk, "_log"):
            self._run(s._rc_handback_after_delay())
        self.assertEqual(s.torn_down, 1)
        self.assertEqual(s.spawned, 1)
        self.assertFalse(s._rc_reclaimed)

    def test_handback_spawns_even_while_own_client_registered(self):
        """命門回歸測試:歷史 bug 是「先檢查後收自己」—— bridge 自己的 CLI
        也在 sessions 登記,於是永遠誤判成別人持有、一次都沒歸還過
        (12-22 部署當天官方 app 入口全滅)。現在 teardown 之後登記消失,
        必須照常 spawn。"""
        s = FakeSess()
        s._rc_reclaimed = True
        live = {"held": {SID}}

        async def teardown():
            s.torn_down += 1
            live["held"] = set()   # 收掉自己 → 登記隨 CLI 退出消失
        s._teardown_client = teardown
        with patch.object(cc_sdk, "_RC_HANDBACK_DELAY_S", 0.01), \
             patch.object(cc_sdk, "_RC_HANDBACK_HOLD_WAIT_S", 0.01), \
             patch.object(cc_sdk, "_live_session_ids",
                          side_effect=lambda: live["held"]), \
             patch.object(cc_sdk, "_rc_cleanup_wrappers"), \
             patch.object(cc_sdk, "_log"):
            self._run(s._rc_handback_after_delay())
        self.assertEqual(s.torn_down, 1)
        self.assertEqual(s.spawned, 1)
        self.assertFalse(s._rc_reclaimed)

    def test_handback_aborts_if_held_elsewhere(self):
        """收掉自己之後**仍**有人持有(使用者終端機接走)→ 不 spawn。"""
        s = FakeSess()
        s._rc_reclaimed = True
        with patch.object(cc_sdk, "_RC_HANDBACK_DELAY_S", 0.01), \
             patch.object(cc_sdk, "_RC_HANDBACK_HOLD_WAIT_S", 0.01), \
             patch.object(cc_sdk, "_live_session_ids", return_value={SID}), \
             patch.object(cc_sdk, "_log"):
            self._run(s._rc_handback_after_delay())
        self.assertEqual(s.torn_down, 1)   # 自己的 client 有收(本來就該收)
        self.assertEqual(s.spawned, 0)
        self.assertFalse(s._rc_reclaimed)

    def test_handback_aborts_if_busy_again(self):
        s = FakeSess()
        s._rc_reclaimed = True
        s.busy = True
        with patch.object(cc_sdk, "_RC_HANDBACK_DELAY_S", 0.01):
            self._run(s._rc_handback_after_delay())
        self.assertEqual(s.spawned, 0)
        self.assertTrue(s._rc_reclaimed)   # 下一輪收尾再排


if __name__ == "__main__":
    unittest.main()
