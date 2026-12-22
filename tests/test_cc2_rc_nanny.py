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
        self.spawned = 0

    def _spawn_rc(self):
        self.spawned += 1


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

    def test_connected_client_skipped(self):
        """client 還連著(回合剛結束、歸還延遲未到)→ 不碰。"""
        sess = FakeSess()
        sess.client = object()
        self.assertEqual(self._sweep(sess), [])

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
