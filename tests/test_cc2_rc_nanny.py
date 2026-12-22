import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cc_sdk  # noqa: E402

SID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
NAME = "Pocket-Main"


class FakeSess:
    """最小 CCSdkSession 替身:只有保母掃描路徑摸得到的欄位。"""
    def __init__(self, name=NAME, sid=SID):
        self.name = name
        self.sdk_session_id = sid
        self.workdir = "/tmp"
        self.busy = False
        self.queue = []
        self.archived = False
        self.client = None
        self._rc_handback_task = None
        self._rc_reclaimed = False
        self.spawned = 0
        self.kicked = 0

    def _spawn_rc(self):
        self.spawned += 1

    def _schedule_rc_handback(self):
        self.kicked += 1


class FakeReg:
    def __init__(self, sessions):
        self.sessions = sessions


def _tp_file():
    """回一個真實存在的暫存 transcript 路徑。"""
    f = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
    f.write(b'{"type":"assistant"}\n')
    f.close()
    return f.name


class TestNannySweep(unittest.TestCase):
    """rc_nanny_sweep:只補「閒置且無人持有」的,其他一律縮手。"""

    def _sweep(self, sess, live=frozenset(), holder=0, tp=None):
        tp = _tp_file() if tp is None else tp
        with patch.object(cc_sdk, "registry",
                          return_value=FakeReg({sess.name: sess})), \
             patch.object(cc_sdk, "_live_session_ids",
                          return_value=set(live)), \
             patch.object(cc_sdk, "_rc_holder", return_value=holder), \
             patch.object(cc_sdk, "transcript_path", return_value=tp):
            return cc_sdk.rc_nanny_sweep()

    def test_idle_unheld_spawns(self):
        sess = FakeSess()
        self.assertEqual(self._sweep(sess), [NAME])
        self.assertEqual(sess.spawned, 1)

    def test_busy_skipped(self):
        sess = FakeSess()
        sess.busy = True
        self.assertEqual(self._sweep(sess), [])
        self.assertEqual(sess.spawned, 0)

    def test_queue_pending_skipped(self):
        sess = FakeSess()
        sess.queue = ["hi"]
        self.assertEqual(self._sweep(sess), [])

    def test_connected_idle_client_kicks_handback(self):
        """client 連著但閒置 → 不直接 spawn,改代位補旗標踢歸還流程。

        重啟盲區死結(12-22,工單 #28):重啟洗掉 `_rc_reclaimed` →
        快路徑永不排程;session 又持續有回合 → client 常駐 → 保母原本
        在這裡直接跳過 → RC 永不歸還。保母必須把閒置的常駐 client 送進
        既有歸還流程(那裡有 teardown 後查持有者等全套安全檢查)。
        """
        sess = FakeSess()
        sess.client = object()
        self.assertEqual(self._sweep(sess), [])   # 不算 spawn,交給快路徑
        self.assertEqual(sess.spawned, 0, "不准繞過歸還流程直接 spawn")
        self.assertTrue(sess._rc_reclaimed, "要代位補旗標,不然快路徑直接 return")
        self.assertEqual(sess.kicked, 1)

    def test_connected_busy_client_not_kicked(self):
        """client 連著且回合進行中 → 完全不碰(busy 守門在 client 檢查之前)。"""
        sess = FakeSess()
        sess.client = object()
        sess.busy = True
        self.assertEqual(self._sweep(sess), [])
        self.assertEqual(sess.kicked, 0)
        self.assertFalse(sess._rc_reclaimed)

    def test_connected_client_with_handback_in_flight_not_double_kicked(self):
        """歸還已在途 → 保母不重複踢(讓路檢查在 client 檢查之前)。"""
        async def run():
            sess = FakeSess()
            sess.client = object()
            sess._rc_handback_task = asyncio.get_event_loop().create_task(
                asyncio.sleep(30))
            try:
                return self._sweep(sess), sess.kicked
            finally:
                sess._rc_handback_task.cancel()
        got, kicked = asyncio.new_event_loop().run_until_complete(run())
        self.assertEqual(got, [])
        self.assertEqual(kicked, 0)

    def test_archived_skipped(self):
        sess = FakeSess()
        sess.archived = True
        self.assertEqual(self._sweep(sess), [])

    def test_no_sid_skipped(self):
        sess = FakeSess(sid="")
        self.assertEqual(self._sweep(sess), [])

    def test_held_elsewhere_skipped(self):
        """登記表裡有人持有(RC/終端機)→ 絕不 spawn(雙寫入者防線)。"""
        sess = FakeSess()
        self.assertEqual(self._sweep(sess, live={SID}), [])

    def test_fresh_rc_process_skipped(self):
        """RC 行程在但登記還沒落地 → 以行程掃描擋住重複 spawn。"""
        sess = FakeSess()
        self.assertEqual(self._sweep(sess, holder=12345), [])

    def test_missing_transcript_skipped(self):
        """transcript 不存在,resume 必炸 → 不無限重拉。"""
        sess = FakeSess()
        self.assertEqual(self._sweep(sess, tp="/nonexistent/x.jsonl"), [])

    def test_handback_in_flight_skipped(self):
        """歸還快路徑在途 → 保母讓路。"""
        async def run():
            sess = FakeSess()
            sess._rc_handback_task = asyncio.get_event_loop().create_task(
                asyncio.sleep(30))
            try:
                return self._sweep(sess), sess.spawned
            finally:
                sess._rc_handback_task.cancel()
        got, spawned = asyncio.new_event_loop().run_until_complete(run())
        self.assertEqual(got, [])
        self.assertEqual(spawned, 0)

    def test_nanny_flag_off(self):
        sess = FakeSess()
        with patch.object(cc_sdk, "_RC_NANNY", False):
            self.assertEqual(self._sweep(sess), [])

    def test_autoswap_off_disables_nanny(self):
        sess = FakeSess()
        with patch.object(cc_sdk, "_RC_AUTOSWAP", False):
            self.assertEqual(self._sweep(sess), [])

    def test_one_bad_session_does_not_block_others(self):
        """單條炸掉只記 log,其他照補(保母不准整輪死)。"""
        class BoomSess(FakeSess):
            def _spawn_rc(self):
                raise RuntimeError("boom")

        bad = BoomSess(name="bad", sid="bad-sid")
        good = FakeSess(name="good", sid="good-sid")
        tp = _tp_file()
        with patch.object(cc_sdk, "registry",
                          return_value=FakeReg({"bad": bad, "good": good})), \
             patch.object(cc_sdk, "_live_session_ids", return_value=set()), \
             patch.object(cc_sdk, "_rc_holder", return_value=0), \
             patch.object(cc_sdk, "transcript_path", return_value=tp):
            got = cc_sdk.rc_nanny_sweep()
        self.assertIn("good", got)
        self.assertEqual(good.spawned, 1)


if __name__ == "__main__":
    unittest.main()
