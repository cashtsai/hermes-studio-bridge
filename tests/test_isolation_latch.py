"""隔離閂(tests/_isolation.py)本身的驗收 —— 閂要真的會咬。

2026-08-15 事故(測試把 production registry 表清掉)後補的防線分兩層:
env 導流 + audit-hook 寫入守衛。這支證明兩層都活著:
1. env 層:所有 production 把手 env 都指在 tmp,不在紅線目錄下。
2. guard 層:對紅線前綴的寫模式 open / 非唯讀 sqlite connect 立刻 raise,
   而且**檔案真的沒被建出來**(raise 在 open 之前,不是之後補救)。
3. 誤殺檢查:唯讀 open / mode=ro sqlite / tmp 寫入照常放行 ——
   閂只咬寫 production 的手,不咬正常測試。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import

import os
import sqlite3
import tempfile
import unittest

from _isolation import (_ENV_TMP_DEFAULTS, PRODUCTION_ROOTS,
                        ProductionWriteBlocked)

# 錨在閂 import 當下凍結的紅線根,不能自己再 expanduser("~"):全套 discover
# 一個行程跑到這裡時,前面的測試檔可能已把 HOME 改到 tmp,現場展開會漂掉。
_POCKET = PRODUCTION_ROOTS["pocket"]
_HERMES_HOME = PRODUCTION_ROOTS["hermes_home"]
_PA_SHARE = PRODUCTION_ROOTS["pocket_agent_share"]

# 用一個幾乎不可能存在的檔名當靶,避免 stat 到真檔案。
_PROBE = "isolation-latch-probe-do-not-create.tmp"


class TestEnvLayer(unittest.TestCase):
    def test_all_sensitive_envs_point_outside_production(self):
        for key in _ENV_TMP_DEFAULTS:
            val = os.environ.get(key, "")
            self.assertTrue(val, f"{key} 沒被設定")
            for bad in (_POCKET, _HERMES_HOME, _PA_SHARE):
                self.assertFalse(
                    os.path.abspath(os.path.expanduser(val)).startswith(bad),
                    f"{key}={val} 仍指向 production 目錄 {bad}")


class TestGuardBlocks(unittest.TestCase):
    def test_sqlite_connect_to_pocket_raises_and_creates_nothing(self):
        target = os.path.join(_POCKET, _PROBE)
        with self.assertRaises(ProductionWriteBlocked):
            sqlite3.connect(target)
        self.assertFalse(os.path.exists(target),
                         "raise 之後不該留下任何檔案")

    def test_sqlite_connect_to_pocket_agent_share_raises(self):
        with self.assertRaises(ProductionWriteBlocked):
            sqlite3.connect(os.path.join(_PA_SHARE, _PROBE))

    def test_open_for_write_under_pocket_raises(self):
        target = os.path.join(_POCKET, _PROBE)
        for mode in ("w", "a", "ab", "r+"):
            with self.assertRaises(ProductionWriteBlocked, msg=f"mode={mode}"):
                open(target, mode)
        self.assertFalse(os.path.exists(target))

    def test_os_open_write_flags_under_hermes_home_raise(self):
        target = os.path.join(_HERMES_HOME, _PROBE)
        with self.assertRaises(ProductionWriteBlocked):
            os.open(target, os.O_WRONLY | os.O_CREAT)
        self.assertFalse(os.path.exists(target))

    def test_sqlite_connect_to_hermes_state_db_without_ro_raises(self):
        # 紅線原文:state.db 只准讀。非 ro 的 connect 一律當寫擋下。
        with self.assertRaises(ProductionWriteBlocked):
            sqlite3.connect(os.path.join(_HERMES_HOME, "state.db"))

    def test_symlink_detour_is_caught(self):
        # tmp 裡放一個指向 ~/.pocket 的 symlink,寫它也要被咬(realpath 比對)。
        d = tempfile.mkdtemp(prefix="latch-symlink-")
        link = os.path.join(d, "sneaky")
        os.symlink(_POCKET, link)
        with self.assertRaises(ProductionWriteBlocked):
            open(os.path.join(link, _PROBE), "w")


class TestGuardDoesNotOverbite(unittest.TestCase):
    def test_read_only_open_passes_through(self):
        # 唯讀不擋:missing 檔就該是 FileNotFoundError,不是 latch 的 raise。
        with self.assertRaises(FileNotFoundError):
            open(os.path.join(_POCKET, _PROBE), "r")

    def test_mode_ro_sqlite_uri_passes_through(self):
        # harness 的合法讀法(file:...?mode=ro)要放行:missing 檔是
        # OperationalError,不是 latch 的 raise。
        with self.assertRaises(sqlite3.OperationalError):
            sqlite3.connect(
                "file:" + os.path.join(_POCKET, _PROBE) + "?mode=ro",
                uri=True)

    def test_tmp_writes_are_untouched(self):
        d = tempfile.mkdtemp(prefix="latch-ok-")
        p = os.path.join(d, "fine.db")
        with open(os.path.join(d, "fine.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE t (x)")
        con.close()
        self.assertTrue(os.path.exists(p))


class TestCleanupLayer(unittest.TestCase):
    """清潔層(2026-12-08):閂不只要咬,還要收攤 —— 12-07 碟滿事故的共犯
    之一就是 3,599 個從不清理的 bridge-test-isolation-*。"""

    def test_sweep_removes_stale_keeps_fresh_and_self(self):
        import time as _t
        root = tempfile.gettempdir()
        stale = tempfile.mkdtemp(prefix="bridge-test-isolation-", dir=root)
        fresh = tempfile.mkdtemp(prefix="bridge-test-isolation-", dir=root)
        try:
            old = _t.time() - _isolation._STALE_AFTER_SECS - 60
            os.utime(stale, (old, old))
            _isolation._sweep_stale_isolation_dirs()
            self.assertFalse(os.path.exists(stale), "超齡殭屍目錄要被收走")
            self.assertTrue(os.path.exists(fresh), "新鮮目錄(可能正在跑)不准動")
            self.assertTrue(os.path.exists(_isolation._TMP), "自己的 _TMP 不准動")
        finally:
            for d in (stale, fresh):
                if os.path.exists(d):
                    __import__("shutil").rmtree(d, ignore_errors=True)

    def test_sweep_skips_dir_whose_owner_is_still_alive(self):
        """超過 24h 但主人還活著的目錄不准掃(2026-12-08 對抗驗證)。

        mtime 記的是建立那一刻,整夜掛著的 QA roundtrip / 睡醒續跑的套件
        都會超齡 —— 光看 mtime 會把活人的 sqlite/設定檔從腳下抽走,
        中途全變 ENOENT 假故障。
        """
        import time as _t
        root = tempfile.gettempdir()
        live = tempfile.mkdtemp(
            prefix=f"bridge-test-isolation-{os.getpid()}-", dir=root)
        try:
            old = _t.time() - _isolation._STALE_AFTER_SECS - 60
            os.utime(live, (old, old))
            _isolation._sweep_stale_isolation_dirs()
            self.assertTrue(os.path.exists(live),
                            "主人(本行程)明明活著,地毯被抽走了")
        finally:
            __import__("shutil").rmtree(live, ignore_errors=True)

    def test_sweep_still_collects_dir_of_a_dead_owner(self):
        """主人死了的超齡目錄照收 —— 活人檢查不准變成永久豁免。"""
        import subprocess
        import sys as _sys
        import time as _t
        child = subprocess.Popen([_sys.executable, "-c", "pass"])
        child.wait()
        root = tempfile.gettempdir()
        dead = tempfile.mkdtemp(
            prefix=f"bridge-test-isolation-{child.pid}-", dir=root)
        try:
            old = _t.time() - _isolation._STALE_AFTER_SECS - 60
            os.utime(dead, (old, old))
            _isolation._sweep_stale_isolation_dirs()
            self.assertFalse(os.path.exists(dead),
                             "主人早就死了,殭屍目錄卻留著")
        finally:
            if os.path.exists(dead):
                __import__("shutil").rmtree(dead, ignore_errors=True)

    def test_own_tmp_removed_at_process_exit(self):
        """端到端:子行程 import 閂 → 正常結束 → 它的 _TMP 要消失。"""
        import subprocess
        import sys as _sys
        code = ("import _isolation, sys\n"
                "sys.stdout.write(_isolation._TMP)\n")
        out = subprocess.run(
            [_sys.executable, "-c", code],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        child_tmp = out.stdout.strip()
        self.assertTrue(child_tmp.startswith(tempfile.gettempdir()))
        self.assertFalse(os.path.exists(child_tmp),
                         "子行程結束後 _TMP 還在 —— atexit 沒收攤")


if __name__ == "__main__":
    unittest.main(verbosity=2)
