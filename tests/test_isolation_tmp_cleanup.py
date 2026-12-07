"""隔離閂的暫存目錄治理:**自己收自己的,而且絕不刪到正在跑的測試。**

2026-12-07:`tests/_isolation.py` 每個測試檔 mkdtemp 一個目錄、從不清理 ——
開發機上清出 **3,599 個、約 2.2 GB**。同一天這台機器被逼到只剩 118 MiB,
媒體庫清理因此全死。測試的垃圾不該參與把機器搞死。

這一檔釘的是補完之後的行為,尤其是**最危險的那一條**:全套測試是多個
行程併跑,掃地的時候必須認得出「別人還在用」。
"""
import _isolation  # noqa: F401
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="sweep-case-")

    def _dir(self, name):
        path = os.path.join(self.base, name)
        os.makedirs(path)
        # 目錄裡放東西:要驗的是「整棵樹收掉」,不是只 rmdir 空目錄。
        with open(os.path.join(path, "canonical.db"), "w", encoding="utf-8") as f:
            f.write("x")
        return path

    # 年齡用「把時鐘往前撥」驗,不用 utime:`utime` 會把 inode 的 ctime
    # 改成現在,而守門看的是 max(mtime, ctime)(守得才夠緊),於是 utime
    # 出來的「舊目錄」其實是新的 —— 測試會以一個跟真相無關的理由紅掉。
    def _later(self, secs):
        return time.time() + secs

    def test_live_process_directory_is_never_removed(self):
        """**這條最重要。** pid 還活著就代表那個行程正在跑測試。"""
        mine = self._dir(f"{_isolation._TMP_PREFIX}{os.getpid()}-live")
        removed = _isolation._sweep_stale(base=self.base,
                                          now=self._later(99999999))
        self.assertEqual(removed, [])           # 再舊都不准動
        self.assertTrue(os.path.isdir(mine))

    def test_dead_process_directory_is_removed(self):
        dead = self._dir(f"{_isolation._TMP_PREFIX}{self._dead_pid()}-gone")
        removed = _isolation._sweep_stale(
            base=self.base, now=self._later(_isolation._ORPHAN_GRACE_SECS + 60))
        self.assertEqual(removed, [dead])
        self.assertFalse(os.path.exists(dead))

    def test_dead_process_directory_keeps_a_grace_window(self):
        """死 pid 也留一道年齡護欄 —— pid 判讀錯誤的便宜保險。"""
        fresh = self._dir(f"{_isolation._TMP_PREFIX}{self._dead_pid()}-fresh")
        self.assertEqual(_isolation._sweep_stale(base=self.base), [])
        self.assertTrue(os.path.isdir(fresh))

    def test_legacy_directories_go_only_when_old(self):
        """今天清掉那 3,599 個都是舊格式(名字裡沒有 pid)—— 只能靠年齡。"""
        legacy = self._dir(f"{_isolation._TMP_PREFIX}abcdefgh")
        # 舊格式的護欄比死 pid 的寬得多:看不出 pid 就不知道有沒有人在用。
        self.assertEqual(
            _isolation._sweep_stale(
                base=self.base, now=self._later(_isolation._ORPHAN_GRACE_SECS + 60)),
            [])
        self.assertTrue(os.path.isdir(legacy))
        removed = _isolation._sweep_stale(
            base=self.base, now=self._later(_isolation._LEGACY_STALE_SECS + 60))
        self.assertEqual(removed, [legacy])
        self.assertFalse(os.path.exists(legacy))

    def test_unrelated_and_own_directories_are_untouched(self):
        other = self._dir("someone-elses-tmpdir")
        keep = self._dir(f"{_isolation._TMP_PREFIX}{self._dead_pid()}-keep")
        removed = _isolation._sweep_stale(base=self.base, keep=keep,
                                          now=self._later(99999999))
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isdir(other))   # 不是我們的前綴,不准碰
        self.assertTrue(os.path.isdir(keep))    # keep = 自己的家

    def test_missing_tmp_root_does_not_raise(self):
        """掃地失敗不該讓整套測試開不起來(閂是加法防禦)。"""
        self.assertEqual(
            _isolation._sweep_stale(base=os.path.join(self.base, "nope")), [])

    @staticmethod
    def _dead_pid() -> int:
        """一個確定已經結束的 pid —— 真的生一個小孩再等它死,不要猜。"""
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait(timeout=60)
        return proc.pid


class SelfCleanupTests(unittest.TestCase):
    def _run(self, env_extra=None):
        env = dict(os.environ, PYTHONPATH=f"{REPO}:{REPO / 'tests'}")
        env.pop("BRIDGE_TEST_KEEP_TMP", None)
        env.update(env_extra or {})
        out = subprocess.run(
            [sys.executable, "-c",
             "import _isolation, os; print(_isolation._TMP); "
             "print(os.path.isdir(_isolation._TMP))"],
            capture_output=True, text=True, env=env, timeout=120, check=True)
        path, alive = out.stdout.split()[:2]
        self.assertEqual(alive, "True")       # 行程活著的時候一定在
        return path

    def test_process_removes_its_own_directory_on_exit(self):
        path = self._run()
        self.assertFalse(os.path.exists(path),
                         "行程退場了還留著目錄 —— 這就是 3,599 個的來源")

    def test_keep_flag_preserves_the_directory_for_debugging(self):
        path = self._run({"BRIDGE_TEST_KEEP_TMP": "1"})
        try:
            self.assertTrue(os.path.isdir(path))
        finally:
            import shutil
            shutil.rmtree(path, ignore_errors=True)

    def test_directory_name_carries_the_pid(self):
        name = os.path.basename(_isolation._TMP)
        self.assertEqual(_isolation._pid_of(name), os.getpid())


if __name__ == "__main__":
    unittest.main()
