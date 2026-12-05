"""cc_session_stream 讀尾(技術債 4-2)。

原版開流就在 async gen 裡 `open(jsonl).read().splitlines()` 整檔同步讀 ——
現場最大 transcript 212MB,一個開流把事件圈凍住數秒(全端點、全 SSE 同凍)。
改成 `_cc_tail_lines_and_size`:從 EOF 倒退讀固定視窗,只讀 stream 需要的
結尾 replay 行。這裡驗:小檔輸出與整檔讀完全一致、大檔只取尾且不整檔讀、
replay=0 只回大小。
"""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


def _write(path, lines, trailing_newline=True):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if trailing_newline else ""))


class CCTailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cc-tail-")
        self.path = os.path.join(self.tmp, "t.jsonl")

    def _whole_file_semantics(self, lines, replay, **kw):
        """舊實作的語意:整檔 read().splitlines() 後 [-replay:]。"""
        _write(self.path, lines, **kw)
        tail, size = bridge._cc_tail_lines_and_size(self.path, replay)
        self.assertEqual(tail, lines[-replay:] if replay > 0 else [])
        self.assertEqual(size, os.path.getsize(self.path))

    def test_small_file_matches_whole_read(self):
        lines = ['{"n": %d}' % i for i in range(10)]
        self._whole_file_semantics(lines, 80)   # replay > 行數 → 全部
        self._whole_file_semantics(lines, 3)

    def test_no_trailing_newline(self):
        lines = ['{"n": %d}' % i for i in range(5)]
        self._whole_file_semantics(lines, 2, trailing_newline=False)

    def test_replay_zero_reads_nothing(self):
        lines = ['{"n": %d}' % i for i in range(5)]
        _write(self.path, lines)
        tail, size = bridge._cc_tail_lines_and_size(self.path, 0)
        self.assertEqual(tail, [])
        self.assertEqual(size, os.path.getsize(self.path))

    def test_large_file_tail_only(self):
        """檔案大於第一個視窗(256KB):結果仍須等於整檔讀的 [-replay:]。"""
        pad = "x" * 600
        lines = ['{"n": %d, "pad": "%s"}' % (i, pad) for i in range(1000)]
        _write(self.path, lines)   # ~620KB,> 256KB 視窗
        self.assertGreater(os.path.getsize(self.path), 262_144)
        tail, size = bridge._cc_tail_lines_and_size(self.path, 80)
        self.assertEqual(tail, lines[-80:])
        self.assertEqual(size, os.path.getsize(self.path))

    def test_bounded_even_when_lines_huge(self):
        """行肥到最大視窗也湊不滿 replay:回湊到的,不整檔讀、不丟例外。"""
        fat = "y" * 3_000_000   # 3MB 一行
        lines = ['{"pad": "%s"}' % fat for _ in range(7)]   # ~21MB > 16MB 視窗
        _write(self.path, lines)
        tail, size = bridge._cc_tail_lines_and_size(self.path, 80)
        self.assertLessEqual(len(tail), 7)
        self.assertGreater(len(tail), 0)
        self.assertEqual(tail, lines[-len(tail):])
        self.assertEqual(size, os.path.getsize(self.path))

    def test_missing_file_raises_like_old_open(self):
        with self.assertRaises(OSError):
            bridge._cc_tail_lines_and_size(
                os.path.join(self.tmp, "nope.jsonl"), 80)


if __name__ == "__main__":
    unittest.main()
