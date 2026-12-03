"""`/app/v1/terminal` 的 resize 必須真的傳到 pty 的子行程。

2026-12-03 從 Android 端查到的老 bug:preexec 只做 `os.setsid()`,pty 因此
**沒有控制終端、也就沒有前景行程組** —— 而 `TIOCSWINSZ` 的 SIGWINCH 正是送給
那個組。所以每一次 client resize 都掉在地上:tmux 永遠停在 80x24,手機
(約 50 欄)每行雙重折行、狀態列掉到畫面中間。輸入/輸出一直看不出異常,因為
那是對 fd 的 read/write,不需要控制終端 —— 這也是它活這麼久的原因。

這裡驗的是**行為**不是「有沒有呼叫某個 ioctl」:真的開 pty、真的 spawn 子行程、
真的改 master 的 winsize,再看子行程收不收得到。
鑑別力:把 bridge `_terminal_child_setup` 裡的 `TIOCSCTTY` 拿掉,
`test_resize_reaches_child_after_ctty` 會紅。
"""
import _isolation  # noqa: F401
import fcntl
import os
import pty
import struct
import subprocess
import sys
import termios
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import _terminal_child_setup  # noqa: E402

# 子行程:裝 SIGWINCH handler,收到就把當下 winsize 印出來。
# 用 -I(isolated)跑,免得 cwd 下的同名模組被搶先 import。
_CHILD = r"""
import fcntl, signal, struct, sys, termios, time
def on_winch(signum, frame):
    packed = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
    rows, cols = struct.unpack("HHHH", packed)[:2]
    sys.stdout.write("WINCH %d %d\n" % (rows, cols))
    sys.stdout.flush()
signal.signal(signal.SIGWINCH, on_winch)
sys.stdout.write("READY\n")
sys.stdout.flush()
time.sleep(10)
"""


class TerminalCttyResizeTest(unittest.TestCase):
    def _spawn(self, preexec):
        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _CHILD],
            preexec_fn=preexec,
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        self.addCleanup(self._cleanup, master_fd, proc)
        return master_fd, proc

    @staticmethod
    def _cleanup(master_fd, proc):
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass

    @staticmethod
    def _read_until(master_fd, needle, deadline_s=5.0):
        """讀到含 needle 的輸出回 (True, buf);逾時回 (False, buf),不卡死。"""
        buf = b""
        os.set_blocking(master_fd, False)
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            try:
                chunk = os.read(master_fd, 4096)
            except (BlockingIOError, OSError):
                chunk = b""
            if chunk:
                buf += chunk
                if needle in buf:
                    return True, buf
            else:
                time.sleep(0.05)
        return False, buf

    @staticmethod
    def _set_winsize(master_fd, rows, cols):
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))

    def test_resize_reaches_child_after_ctty(self):
        """bridge 現行 preexec:resize 要變成子行程看得到的 winsize。"""
        master_fd, _ = self._spawn(_terminal_child_setup)
        ok, out = self._read_until(master_fd, b"READY")
        self.assertTrue(ok, f"child never started: {out!r}")
        self._set_winsize(master_fd, 41, 50)
        ok, out = self._read_until(master_fd, b"WINCH")
        self.assertTrue(ok, f"SIGWINCH never reached the child: {out!r}")
        self.assertIn(b"WINCH 41 50", out, f"child saw the wrong size: {out!r}")

    def test_setsid_alone_loses_the_resize(self):
        """反向對照 —— 就是修掉的那個 bug,留著當回歸護欄。

        只 setsid、不拿 ctty:同一次 TIOCSWINSZ,子行程收不到 SIGWINCH。
        哪天 preexec 又被改回 `os.setsid`,上面那條紅、這條綠,
        兩條合起來直接指出「控制終端不見了」。
        """
        master_fd, _ = self._spawn(os.setsid)
        ok, out = self._read_until(master_fd, b"READY")
        self.assertTrue(ok, f"child never started: {out!r}")
        self._set_winsize(master_fd, 41, 50)
        ok, out = self._read_until(master_fd, b"WINCH", deadline_s=2.0)
        self.assertFalse(ok, f"unexpectedly got SIGWINCH without a ctty: {out!r}")

    def test_child_still_gets_its_own_session(self):
        """修法不能破壞原本的理由:子行程仍要自成 session(killpg 只收它自己)。"""
        master_fd, proc = self._spawn(_terminal_child_setup)
        ok, out = self._read_until(master_fd, b"READY")
        self.assertTrue(ok, f"child never started: {out!r}")
        self.assertEqual(os.getsid(proc.pid), proc.pid)
        self.assertNotEqual(os.getsid(proc.pid), os.getsid(os.getpid()))


if __name__ == "__main__":
    unittest.main()
