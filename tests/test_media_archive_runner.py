"""Failed copies or verification must never remove the local artifact."""
import _isolation  # noqa: F401
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("media_archive", Path(__file__).resolve().parents[1] / "deploy/media-archive-to-cashbox.py")
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)


class ArchiveFailureTests(unittest.TestCase):
    def test_copy_or_probe_failure_keeps_local_files_in_both_modes(self):
        for mode in ("orphans", "retention"):
            for failure in ("copy", "probe"):
                with self.subTest(mode=mode, failure=failure), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = root / "blobs/ab/example"
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"abc")
                    rel = str(path.relative_to(root))
                    results = [subprocess.CompletedProcess([], 124 if failure == "copy" else 0, "", "timeout")]
                    if failure == "probe":
                        # Even apparently matching partial stdout is not proof
                        # when the remote verifier exited unsuccessfully.
                        results.append(subprocess.CompletedProcess([], 1,
                                       rel + ("\t3\n" if mode == "orphans" else " 3\n"), "failed"))
                    with patch.object(archive, "ROOT", root), \
                            patch.object(archive, "INDEX", root / "index.db"), \
                            patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                            patch.object(archive, "run_command", side_effect=results), \
                            patch.object(archive, "orphan_blobs", return_value=[(path, 3)]), \
                            patch.object(archive, "candidates", return_value=[{"stored_relpath": rel, "media_id": "example"}]), \
                            patch.object(sys, "argv", ["archive", "--apply"]), \
                            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        (root / "index.db").touch()
                        result = archive.archive_orphans(SimpleNamespace(apply=True)) if mode == "orphans" else archive.main()
                    self.assertEqual(result, 1)
                    self.assertEqual(path.read_bytes(), b"abc")

    def test_ssh_uses_bounded_runner(self):
        with patch.object(archive, "run_command") as run:
            archive.ssh("true")
        self.assertEqual(run.call_args.kwargs, {"operation": "archive.ssh", "timeout": 120})

    def test_nothing_to_archive_is_success_not_failure(self):
        """「本週沒東西要搬」必須回 0。

        回 1 的話,wrapper 改成「非 0 就告警」之後,每個空檔的禮拜一都是
        假告警 —— 然後告警會被當雜訊忽略,等於沒有告警。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.db").touch()
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", root / "index.db"), \
                    patch.object(archive, "ssh") as ssh, \
                    patch.object(archive, "run_command") as run, \
                    patch.object(archive, "candidates", return_value=[]), \
                    patch.object(sys, "argv", ["archive", "--apply"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.main(), 0)
            ssh.assert_not_called()      # 連 cashbox 都不該去打
            run.assert_not_called()      # 更不該送一份空的 --files-from


class RescueTests(unittest.TestCase):
    """碟滿時唯一跑得動的那一刀 —— 它不准依賴索引。

    斷言全部寫在 `_library()` 的 with 裡面:暫存媒體庫一出 with 就整個不見,
    放外面的 `assertTrue(path.exists())` 會「全部紅」而且理由跟真相無關。
    """

    @contextlib.contextmanager
    def _library(self, free):
        """一個只有檔案系統、**沒有可用索引**的媒體庫。

        `sqlite3.connect` 一律丟 `disk I/O error` —— 複製 2026-12-07 的現場
        (碟滿時連 `mode=ro` 的查詢都開不起來)。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blobs/ab").mkdir(parents=True)
            partial = root / "blobs/.incoming.1.2.3"
            partial.write_bytes(b"p" * 10)
            blob = root / "blobs/ab/old"
            blob.write_bytes(b"b" * 20)
            stale = time.time() - 30 * 86400
            for p in (partial, blob):
                os.utime(p, (stale, stale))
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", root / "index.sqlite3"), \
                    patch.object(archive, "free_bytes", lambda: free[0]), \
                    patch.object(archive.sqlite3, "connect", side_effect=(
                        archive.sqlite3.OperationalError("disk I/O error"))), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                yield root, partial, blob

    @staticmethod
    def _args(**over):
        base = dict(apply=True, partials_only=False, target_free_gb=8.0)
        base.update(over)
        return SimpleNamespace(**base)

    def test_partials_are_reclaimed_without_the_index(self):
        free = [0]
        with self._library(free) as (_root, partial, blob):
            with patch.object(archive, "ssh") as ssh:
                rc = archive.rescue(self._args(partials_only=True))
            self.assertFalse(partial.exists())   # 殘渣清掉了
            self.assertTrue(blob.exists())       # blob 沒被碰(--partials-only)
            ssh.assert_not_called()              # 這一刀不需要 cashbox
            self.assertEqual(rc, 1)              # 水位還是低 → 要告警

    def test_rescue_is_a_no_op_above_the_watermark(self):
        with self._library([20 * 1024 ** 3]) as (_root, partial, blob):
            with patch.object(archive, "ssh") as ssh:
                rc = archive.rescue(self._args())
            self.assertEqual(rc, 0)
            self.assertTrue(partial.exists())    # 水位正常就一個檔都不動
            self.assertTrue(blob.exists())
            ssh.assert_not_called()

    def test_unreachable_cashbox_never_deletes_blobs(self):
        with self._library([0]) as (_root, _partial, blob):
            unreachable = subprocess.CompletedProcess([], 255, "", "no route")
            with patch.object(archive, "ssh", return_value=unreachable), \
                    patch.object(archive, "run_command") as run:
                rc = archive.rescue(self._args())
            self.assertEqual(rc, 1)
            self.assertTrue(blob.exists())       # 沒存檔就不准刪
            run.assert_not_called()

    def test_blob_is_deleted_only_after_per_file_verification(self):
        for remote, expect_gone in (("20", True), ("19", False), ("MISSING", False)):
            with self.subTest(remote=remote), self._library([0]) as (root, _p, blob):
                rel = str(blob.relative_to(root))
                with patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                        patch.object(archive, "run_command", side_effect=[
                            subprocess.CompletedProcess([], 0, "", ""),
                            subprocess.CompletedProcess([], 0, f"{rel}\t{remote}\n", ""),
                        ]):
                    archive.rescue(self._args())
                self.assertEqual(not blob.exists(), expect_gone)

    def test_disk_full_index_error_triggers_rescue_then_retries(self):
        """死結解開的那一條:碟滿 → 索引開不了 → 先救空間 → 再試一次。"""
        with self._library([0]) as (_root, partial, _blob):
            attempts = []

            def work():
                attempts.append(1)
                raise archive.sqlite3.OperationalError("disk I/O error")

            with patch.object(archive, "ssh") as ssh:
                rc = archive.with_db_rescue(self._args(partials_only=True), work)
            self.assertEqual(rc, 1)              # 救完還是開不起來 → 誠實回非 0
            self.assertEqual(len(attempts), 2)   # 但**真的重試了一次**
            self.assertFalse(partial.exists())   # 而且中間真的去救了空間
            ssh.assert_not_called()

    def test_healthy_disk_never_auto_deletes_on_index_error(self):
        """水位健康時的 `disk I/O error` 是別的病(硬碟壞了?)—— 不准亂刪。"""
        with self._library([20 * 1024 ** 3]) as (_root, partial, blob):
            def work():
                raise archive.sqlite3.OperationalError("disk I/O error")

            rc = archive.with_db_rescue(self._args(), work)
            self.assertEqual(rc, 1)
            self.assertTrue(partial.exists())
            self.assertTrue(blob.exists())

    def test_watermark_gate_skips_everything_while_disk_is_healthy(self):
        """`--only-if-free-below` 是水位 job 的閘門:常態 no-op,而且要夠便宜。"""
        with patch.object(archive, "free_bytes", return_value=50 * 1024 ** 3), \
                patch.object(archive, "ssh") as ssh, \
                patch.object(archive.sqlite3, "connect") as connect, \
                patch.object(sys, "argv", ["archive", "--only-if-free-below", "8",
                                           "--orphans", "--apply"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(archive.main(), 0)
        ssh.assert_not_called()
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
