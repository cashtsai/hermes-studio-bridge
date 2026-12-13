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
                            patch.object(archive, "LOCK_PATH", root / "test.lock"), \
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
                    patch.object(archive, "LOCK_PATH", root / "test.lock"), \
                    patch.object(archive, "ssh") as ssh, \
                    patch.object(archive, "run_command") as run, \
                    patch.object(archive, "candidates", return_value=[]), \
                    patch.object(archive, "reconcile_missing", return_value=0), \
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

    def test_rescue_succeeds_with_exit_zero_when_partials_suffice(self):
        """rescue 的成功路徑(審查:之前零覆蓋):殘渣清完水位回門檻 → 0,
        而且第二刀的 blob **一根毛都不准動**(cashbox 連碰都不碰)。"""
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
            # 第一次量(before)低於門檻;殘渣清掉後再量就健康了。
            vals = [0, 30 * 1024 ** 3]
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", root / "index.sqlite3"), \
                    patch.object(archive, "free_bytes",
                                 lambda: vals.pop(0) if len(vals) > 1 else vals[0]), \
                    patch.object(archive, "ssh") as ssh, \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = archive.rescue(RescueTests._args())
            self.assertEqual(rc, 0)
            self.assertFalse(partial.exists())
            self.assertTrue(blob.exists())
            ssh.assert_not_called()


class LockTests(unittest.TestCase):
    """兩個 launchd job(weekly/watermark)唯一的互斥點就是這把 flock ——
    審查抓到文件宣稱的「wrapper 自己拿鎖」根本不存在,互斥移進腳本本體。"""

    def test_second_instance_yields_with_exit_zero(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "archive.lock"
            holder = os.open(lock, os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(archive, "LOCK_PATH", lock), \
                        patch.object(archive, "ssh") as ssh, \
                        patch.object(archive.sqlite3, "connect") as connect, \
                        patch.object(sys, "argv", ["archive", "--apply"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(archive.main(), 0)   # 讓路,不是失敗
                ssh.assert_not_called()                   # 而且什麼都沒做
                connect.assert_not_called()
            finally:
                os.close(holder)

    def test_dry_run_never_takes_the_lock(self):
        """dry-run 唯讀,不准被鎖擋,也不准去搶鎖(觀測不該影響清理)。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.db").touch()
            lock = Path(tmp) / "archive.lock"
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", root / "index.db"), \
                    patch.object(archive, "LOCK_PATH", lock), \
                    patch.object(archive, "candidates", return_value=[]), \
                    patch.object(sys, "argv", ["archive"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.main(), 0)
            self.assertFalse(lock.exists())

    def test_unopenable_lockfile_does_not_block_rescue(self):
        """碟滿到鎖檔都建不出來 → 無鎖續跑(rescue 不准被鎖機制自己擋死)。"""
        with patch.object(archive, "LOCK_PATH",
                          Path("/nonexistent-root-dir/x/archive.lock")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(archive.acquire_lock())

    def test_partials_knife_is_exempt_from_the_lock(self):
        """殘渣刀只動 `.incoming.*`、與所有路徑零衝突,是 NAS 離線時的最後
        一招 —— weekly 持鎖幾小時也不准把它餓死(覆核抓到的回歸)。"""
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blobs").mkdir(parents=True)
            partial = root / "blobs/.incoming.9.9.9"
            partial.write_bytes(b"p" * 10)
            stale = time.time() - 30 * 86400
            os.utime(partial, (stale, stale))
            lock = root / "archive.lock"
            holder = os.open(lock, os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(archive, "ROOT", root), \
                        patch.object(archive, "INDEX", root / "index.sqlite3"), \
                        patch.object(archive, "LOCK_PATH", lock), \
                        patch.object(archive, "free_bytes", return_value=0), \
                        patch.object(archive, "ssh") as ssh, \
                        patch.object(sys, "argv",
                                     ["archive", "--rescue", "--partials-only",
                                      "--apply"]), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = archive.main()
                self.assertEqual(rc, 1)              # 水位還低 → 誠實告警
                self.assertFalse(partial.exists())   # 但殘渣**真的清了**
                ssh.assert_not_called()
            finally:
                os.close(holder)

    def test_healthy_apply_runs_reconcile_tail(self):
        """每次 --apply 的正常清理尾巴都要自癒 —— 覆核:reconcile 只掛在
        rescue 重試成功那一條幸運路徑上,錯過一次死連結就永不收尾。"""
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.db").touch()
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", root / "index.db"), \
                    patch.object(archive, "LOCK_PATH", root / "test.lock"), \
                    patch.object(archive, "candidates", return_value=[]), \
                    patch.object(archive, "reconcile_missing",
                                 side_effect=lambda apply: calls.append(apply) or 0), \
                    patch.object(sys, "argv", ["archive", "--apply"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.main(), 0)
        self.assertEqual(calls, [True])


class ReconcileTests(unittest.TestCase):
    """rescue 盲刪與 rollback 洗白留下的「available=1 但檔案不在」要能自癒。"""

    def _index(self, root, rows):
        db = root / "index.sqlite3"
        import sqlite3 as sq
        with sq.connect(db) as conn:
            conn.execute(
                "CREATE TABLE artifacts (media_id TEXT PRIMARY KEY,"
                " stored_relpath TEXT, filename TEXT, byte_size INTEGER,"
                " created_at REAL, available INTEGER DEFAULT 1,"
                " unavailable_reason TEXT, updated_at REAL)")
            conn.executemany(
                "INSERT INTO artifacts (media_id, stored_relpath, available)"
                " VALUES (?, ?, 1)", rows)
        return db

    def _rows(self, db):
        import sqlite3 as sq
        with sq.connect(db) as conn:
            return {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT media_id, available, unavailable_reason FROM artifacts")}

    def test_located_marks_archived_and_gone_marks_blob_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blobs/ab").mkdir(parents=True)
            (root / "blobs/ab/kept").write_bytes(b"x")   # 還在 → 不准碰
            db = self._index(root, [
                ("m-kept", "blobs/ab/kept"),
                ("m-arch", "blobs/ab/archived"),         # cashbox 正常位找得到
                ("m-arch2", "blobs/ab/archived"),        # 同 blob 第二列也要標
                ("m-resc", "blobs/ab/rescued"),          # rescue/<date>/ 找得到
                ("m-orph", "blobs/ab/orphaned"),         # orphans/<date>/ 找得到
                ("m-gone", "blobs/ab/vanished"),         # 哪裡都沒有
            ])
            probe = ("blobs/ab/archived\tblobs/ab/archived\t0\n"
                     "blobs/ab/rescued\trescue/2026-12-13/blobs/ab/rescued\t0\n"
                     "blobs/ab/orphaned\torphans/2026-12-13/blobs/ab/orphaned\t0\n"
                     "blobs/ab/vanished\t\t\n")
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", return_value=subprocess.CompletedProcess([], 0, probe, "")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.reconcile_missing(apply=True), 0)
            rows = self._rows(db)
            self.assertEqual(rows["m-kept"], (1, None))
            self.assertEqual(rows["m-arch"][0], 0)
            self.assertIn("archived:cashbox:", rows["m-arch"][1])
            self.assertIn("blobs/ab/archived", rows["m-arch"][1])
            self.assertEqual(rows["m-arch2"], rows["m-arch"])   # 多列齊標
            self.assertEqual(rows["m-resc"][0], 0)
            self.assertIn("rescue/2026-12-13/", rows["m-resc"][1])
            self.assertEqual(rows["m-orph"][0], 0)   # 孤兒刀的副本也要找得到
            self.assertIn("orphans/2026-12-13/", rows["m-orph"][1])
            self.assertEqual(rows["m-gone"], (0, "missing:blob-gone"))

    def test_truncated_partial_leftovers_are_not_counted_as_copies(self):
        """第四輪:rescue/orphans 目錄是可中斷的 rsync --partial 寫的,失敗輪
        的截斷殘檔以最終檔名滯留舊日期目錄。大小對不上就不是副本;多個對得
        上時取最新日期,不准讓最舊的截斷檔壓過後來驗證過的好檔。"""
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._index(root, [
                ("m-good", "blobs/ab/goodcopy"),
                ("m-trunc", "blobs/ab/onlytrunc"),
                ("m-shadow", "blobs/ab/shadowed"),
            ])
            with sq.connect(db) as conn:   # 索引記得各 blob 的真實大小
                conn.execute("UPDATE artifacts SET byte_size = 10"
                             " WHERE media_id = 'm-good'")
                conn.execute("UPDATE artifacts SET byte_size = 8"
                             " WHERE media_id = 'm-trunc'")
                conn.execute("UPDATE artifacts SET byte_size = 6"
                             " WHERE media_id = 'm-shadow'")
            probe = (
                # 舊日期 = 截斷殘檔(4 bytes),新日期 = 完好副本(10)
                "blobs/ab/goodcopy\torphans/2026-12-14/blobs/ab/goodcopy\t4\n"
                "blobs/ab/goodcopy\torphans/2026-12-15/blobs/ab/goodcopy\t10\n"
                # 只有截斷殘檔(3 ≠ 8)→ 不是副本
                "blobs/ab/onlytrunc\torphans/2026-12-14/blobs/ab/onlytrunc\t3\n"
                # 第五輪:正常位被截斷殘檔佔住(2 ≠ 6),rescue 有好檔 ——
                # 不准短路成 blob-gone。
                "blobs/ab/shadowed\tblobs/ab/shadowed\t2\n"
                "blobs/ab/shadowed\trescue/2026-12-12/blobs/ab/shadowed\t6\n")
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", return_value=subprocess.CompletedProcess([], 0, probe, "")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.reconcile_missing(apply=True), 0)
            rows = self._rows(db)
            self.assertEqual(rows["m-good"][0], 0)
            self.assertIn("orphans/2026-12-15/", rows["m-good"][1])   # 挑新的好檔
            self.assertEqual(rows["m-trunc"], (0, "missing:blob-gone"))
            self.assertEqual(rows["m-shadow"][0], 0)
            self.assertIn("rescue/2026-12-12/", rows["m-shadow"][1])  # 殘檔擋不住好檔

    def test_nas_offline_marks_nothing(self):
        """NAS 離線 ≠ 檔案不見:一列都不准標,回非 0 要告警。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._index(root, [("m1", "blobs/ab/x")])
            down = subprocess.CompletedProcess([], 255, "", "no route")
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=down), \
                    patch.object(archive, "run_command") as run, \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(archive.reconcile_missing(apply=True), 1)
            run.assert_not_called()
            self.assertEqual(self._rows(db)["m1"], (1, None))

    def test_db_rescue_retry_success_runs_reconcile(self):
        """rescue 重試成功後必須自動收尾 —— 審查:只印「請人來跑」等於沒人跑。"""
        calls = []
        attempts = []

        def work():
            attempts.append(1)
            if len(attempts) == 1:
                raise archive.sqlite3.OperationalError("disk I/O error")
            return 0

        args = SimpleNamespace(apply=True, partials_only=True, target_free_gb=8.0)
        with patch.object(archive, "free_bytes", return_value=0), \
                patch.object(archive, "rescue", return_value=0), \
                patch.object(archive, "reconcile_missing",
                             side_effect=lambda apply: calls.append(apply) or 0), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(archive.with_db_rescue(args, work), 0)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(calls, [True])


class RetentionOrderingTests(unittest.TestCase):
    """「先標、逐 blob commit、才刪」—— 順序與交易粒度是病 4 的修法本體,
    沒測試釘住的話下個人重構回「unlink→UPDATE 一大包」不會有任何紅燈。"""

    def _library(self, root, blobs):
        import sqlite3 as sq
        (root / "blobs/ab").mkdir(parents=True)
        db = root / "index.sqlite3"
        old = time.time() - 30 * 86400
        with sq.connect(db) as conn:
            conn.execute(
                "CREATE TABLE artifacts (media_id TEXT PRIMARY KEY,"
                " stored_relpath TEXT, filename TEXT, byte_size INTEGER,"
                " created_at REAL, available INTEGER DEFAULT 1,"
                " unavailable_reason TEXT, updated_at REAL)")
            for i, (name, content) in enumerate(blobs):
                p = root / "blobs/ab" / name
                p.write_bytes(content)
                conn.execute(
                    "INSERT INTO artifacts (media_id, stored_relpath,"
                    " byte_size, created_at, available) VALUES (?, ?, ?, ?, 1)",
                    (f"m-{name}", f"blobs/ab/{name}", len(content), old + i))
        return db

    def _rows(self, db):
        import sqlite3 as sq
        with sq.connect(db) as conn:
            return {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT media_id, available, unavailable_reason FROM artifacts")}

    @staticmethod
    def _transfer_ok(root, rels_sizes):
        """copy 成功 + 對帳全對的 run_command side effects。"""
        stdout = "".join(f"{rel} {size}\n" for rel, size in rels_sizes)
        return [subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, stdout, "")]

    def test_index_is_marked_before_the_file_is_deleted(self):
        """unlink 失敗 → 列已標 archived(NAS 副本驗過,reason 是真的)、
        檔案留在原地、整體仍回 0 —— 不准有「檔刪了標沒上」的反向狀態。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._library(root, [("blobby", b"x" * 7)])
            real_unlink = Path.unlink

            def deny(self, *a, **k):
                if self.name == "blobby":
                    raise OSError(13, "denied")
                return real_unlink(self, *a, **k)

            args = SimpleNamespace(days=7, apply=True, limit=0)
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", side_effect=self._transfer_ok(root, [("blobs/ab/blobby", 7)])), \
                    patch.object(Path, "unlink", deny), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = archive.archive_retention(args)
            self.assertEqual(rc, 0)
            self.assertTrue((root / "blobs/ab/blobby").exists())
            avail, reason = self._rows(db)["m-blobby"]
            self.assertEqual(avail, 0)
            self.assertIn("archived:cashbox:", reason)

    def test_per_blob_commit_survives_a_mid_loop_failure(self):
        """第二個 blob 的 UPDATE 炸掉(碟滿時 journal 寫入正是會炸的那種)→
        第一個 blob 的標記**必須已經 commit**,不准整批 rollback 留下
        「檔已刪、列還說 available」的洗白狀態。"""
        import sqlite3 as sq

        class Proxy:
            def __init__(self, conn):
                self._conn = conn
                self._n = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._conn.__exit__(*exc)

            def executemany(self, *a, **k):
                self._n += 1
                if self._n >= 2:
                    raise sq.OperationalError("database or disk is full")
                return self._conn.executemany(*a, **k)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._library(root, [("aa", b"a" * 3), ("bb", b"b" * 5)])
            real_connect = sq.connect
            n = {"v": 0}

            def fake_connect(*a, **k):
                conn = real_connect(*a, **k)
                n["v"] += 1
                return Proxy(conn) if n["v"] == 2 else conn

            args = SimpleNamespace(days=7, apply=True, limit=0)
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", side_effect=self._transfer_ok(
                        root, [("blobs/ab/aa", 3), ("blobs/ab/bb", 5)])), \
                    patch.object(archive.sqlite3, "connect", fake_connect), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(sq.OperationalError):
                    archive.archive_retention(args)
            rows = self._rows(db)
            self.assertEqual(rows["m-aa"][0], 0)                  # 第一顆:標記活下來
            self.assertFalse((root / "blobs/ab/aa").exists())     # 檔也真的刪了
            self.assertEqual(rows["m-bb"], (1, None))             # 第二顆:原封不動
            self.assertTrue((root / "blobs/ab/bb").exists())

    def test_listing_write_failure_keeps_everything(self):
        """tmp 所在卷滿 → 清單寫不出去:回 1、不碰任何檔、不炸 traceback
        (OSError 不是 sqlite3.Error,炸了會穿過 with_db_rescue)。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._library(root, [("cc", b"c" * 4)])
            args = SimpleNamespace(days=7, apply=True, limit=0)
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command") as run, \
                    patch("tempfile.gettempdir", return_value="/nonexistent-dir-9z"), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(archive.archive_retention(args), 1)
            run.assert_not_called()
            self.assertTrue((root / "blobs/ab/cc").exists())
            self.assertEqual(self._rows(db)["m-cc"], (1, None))

    def test_send_and_verify_listing_write_failure_returns_none(self):
        """orphans/rescue 共用的那份也一樣:清單寫不出去 = 整體傳輸失敗,
        回 None,呼叫端一個檔都不准刪。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "blobs/x"
            p.parent.mkdir(parents=True)
            p.write_bytes(b"z")
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "run_command") as run, \
                    patch("tempfile.gettempdir", return_value="/nonexistent-dir-9z"), \
                    contextlib.redirect_stderr(io.StringIO()):
                out = archive.send_and_verify([(p, 1)], "dest/x", op="t",
                                              copy_timeout=1, verify_timeout=1)
            self.assertIsNone(out)
            run.assert_not_called()
            self.assertTrue(p.exists())


class RetentionSharedBlobTests(RetentionOrderingTests):
    """blob 內容定址、跨列共用 —— 第三輪:窗內活列還指著的 blob 不准刪。"""

    def test_blob_shared_with_in_window_row_is_marked_but_not_deleted(self):
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._library(root, [("shared", b"s" * 6)])
            with sq.connect(db) as conn:   # 昨天的新列,指同一顆 blob
                conn.execute(
                    "INSERT INTO artifacts (media_id, stored_relpath,"
                    " byte_size, created_at, available) VALUES (?, ?, ?, ?, 1)",
                    ("m-fresh", "blobs/ab/shared", 6, time.time() - 3600))
            args = SimpleNamespace(days=7, apply=True, limit=0)
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", side_effect=self._transfer_ok(
                        root, [("blobs/ab/shared", 6)])), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.archive_retention(args), 0)
            rows = self._rows(db)
            self.assertEqual(rows["m-shared"][0], 0)              # 過期列:標了
            self.assertEqual(rows["m-fresh"], (1, None))          # 窗內列:不准動
            self.assertTrue((root / "blobs/ab/shared").exists())  # blob 留給活列

    def test_recaptured_row_is_not_killed_by_stale_candidate(self):
        """candidates 到標記之間隔著數小時 rsync:列若已改指新 blob,
        無守衛的 UPDATE 會把活列殺掉、reason 還指著 NAS 上的舊版。"""
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self._library(root, [("oldblob", b"o" * 9)])
            (root / "blobs/ab/newblob").write_bytes(b"n" * 4)

            probe = subprocess.CompletedProcess([], 0, "blobs/ab/oldblob 9\n", "")
            calls = {"n": 0}

            def run_side(*a, **k):
                calls["n"] += 1
                if calls["n"] == 1:
                    # rsync 那一刻:模擬使用者重新捕獲,列改指新 blob。
                    with sq.connect(db) as conn:
                        conn.execute(
                            "UPDATE artifacts SET stored_relpath ="
                            " 'blobs/ab/newblob' WHERE media_id = 'm-oldblob'")
                    return subprocess.CompletedProcess([], 0, "", "")
                return probe

            args = SimpleNamespace(days=7, apply=True, limit=0)
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "run_command", side_effect=run_side), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(archive.archive_retention(args), 0)
            avail, reason = self._rows(db)["m-oldblob"]
            self.assertEqual(avail, 1)            # 活列沒被殺
            self.assertIsNone(reason)             # reason 也沒被塞舊版路徑
            # 舊 blob 本身沒有活列引用,刪掉無妨(NAS 有驗過副本)。
            self.assertFalse((root / "blobs/ab/oldblob").exists())


class OrphanLiveRecheckTests(unittest.TestCase):
    """孤兒刀 unlink 前一刻要重查活列 —— 快照式 refs 蓋不住迴圈期間的認領。"""

    def test_blob_claimed_after_scan_is_kept(self):
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blobs/ab").mkdir(parents=True)
            blob = root / "blobs/ab/claimed"
            blob.write_bytes(b"c" * 5)
            db = root / "index.sqlite3"
            with sq.connect(db) as conn:
                conn.execute(
                    "CREATE TABLE artifacts (media_id TEXT PRIMARY KEY,"
                    " stored_relpath TEXT, filename TEXT, byte_size INTEGER,"
                    " created_at REAL, available INTEGER DEFAULT 1,"
                    " unavailable_reason TEXT, updated_at REAL)")
                # 掃描(orphan_blobs mock)之後、刪除之前被認領:
                conn.execute(
                    "INSERT INTO artifacts (media_id, stored_relpath, available)"
                    " VALUES ('m-c', 'blobs/ab/claimed', 1)")
            with patch.object(archive, "ROOT", root), \
                    patch.object(archive, "INDEX", db), \
                    patch.object(archive, "orphan_blobs", return_value=[(blob, 5)]), \
                    patch.object(archive, "ssh", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(archive, "send_and_verify",
                                 return_value={"blobs/ab/claimed": 5}), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = archive.archive_orphans(SimpleNamespace(apply=True))
            self.assertEqual(rc, 0)
            self.assertTrue(blob.exists())        # 被認領 → 不准刪


class CaptureRaceTests(unittest.TestCase):
    """bridge 端的另一半:content-addressed 去重「blob 在就跳寫」,但清理器
    可能在索引列落地前把 blob 收走 —— 列寫完要復驗補寫。"""

    def _steal_on_second_connect(self, store, dest):
        real_connect = store._connect
        n = {"v": 0}

        def stealing():
            n["v"] += 1
            if n["v"] == 2 and dest.exists():   # 第 2 次 = 主 upsert 那一次
                dest.unlink()                   # 清理器在列落地前收走 blob
            return real_connect()

        return stealing

    def test_capture_bytes_rewrites_blob_stolen_during_upsert(self):
        import hashlib
        import media_artifacts
        with tempfile.TemporaryDirectory() as tmp:
            store = media_artifacts.MediaArtifactStore(tmp)
            data = b"race-me-bytes"
            sha = hashlib.sha256(data).hexdigest()
            dest = Path(tmp) / "blobs" / sha[:2] / sha
            store.capture_bytes("s1", data, filename="a.bin")
            self.assertTrue(dest.exists())
            with patch.object(store, "_connect",
                              self._steal_on_second_connect(store, dest)):
                item = store.capture_bytes("s2", data, filename="b.bin")
            self.assertTrue(item["available"])
            self.assertTrue(dest.exists())        # 復驗把它寫回來了
            self.assertEqual(dest.read_bytes(), data)

    def test_capture_path_resnapshots_blob_stolen_during_upsert(self):
        import hashlib
        import media_artifacts
        with tempfile.TemporaryDirectory() as tmp:
            store = media_artifacts.MediaArtifactStore(tmp, safe_roots=[tmp])
            src = Path(tmp) / "report.txt"
            src.write_bytes(b"race-me-path")
            sha = hashlib.sha256(b"race-me-path").hexdigest()
            dest = Path(tmp) / "blobs" / sha[:2] / sha
            store.capture_path("s1", str(src))
            self.assertTrue(dest.exists())
            with patch.object(store, "_connect",
                              self._steal_on_second_connect(store, dest)):
                item = store.capture_path("s2", str(src))
            self.assertTrue(item["available"])
            self.assertTrue(dest.exists())
            self.assertEqual(dest.read_bytes(), b"race-me-path")


class WatermarkScriptTests(unittest.TestCase):
    """watermark.sh 的收尾(覆核:修法本體零測試):不信 wrapper 的離開碼,
    自己量水位;殘渣刀是最後一招;救不回來 exit 2。"""

    SCRIPT = Path(__file__).resolve().parents[1] / "deploy/media-archive-watermark.sh"

    def _run(self, tmp, free_start, wrapper_sets=None, knife_sets=None,
             wrapper_rc=0):
        root = Path(tmp)
        state = root / "free.txt"
        state.write_text(str(free_start))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "df").write_text(
            "#!/bin/sh\necho header\n"
            f"echo \"fs 1 1 $(cat {state}) 1\"\n")
        wrapper = root / "wrapper"
        wrapper.write_text(
            "#!/bin/sh\n"
            + (f"echo {wrapper_sets} > {state}\n" if wrapper_sets is not None else "")
            + f"exit {wrapper_rc}\n")
        py = root / "fakepy"
        py.write_text(
            "#!/bin/sh\n"
            f"touch {root}/knife-ran\n"
            + (f"echo {knife_sets} > {state}\n" if knife_sets is not None else "")
            + "exit 0\n")
        for f in (bin_dir / "df", wrapper, py):
            f.chmod(0o755)
        media = root / "media"
        media.mkdir()
        env = dict(os.environ,
                   PATH=f"{bin_dir}:{os.environ['PATH']}",
                   POCKET_MEDIA_MIN_FREE_GB="8",
                   POCKET_MEDIA_DIR=str(media),
                   POCKET_MEDIA_ARCHIVE_WRAPPER=str(wrapper),
                   POCKET_ARCHIVE_PY=str(py),
                   POCKET_ARCHIVE_SCRIPT=str(self.SCRIPT),  # 只需存在,不會被執行
                   POCKET_MEDIA_ARCHIVE_LOG=str(root / "wm.log"))
        proc = subprocess.run(["/bin/sh", str(self.SCRIPT)], env=env,
                              capture_output=True, text=True, timeout=30)
        return proc, (root / "knife-ran").exists()

    def test_healthy_water_is_a_cheap_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, knife = self._run(tmp, free_start=20)
            self.assertEqual(proc.returncode, 0)
            self.assertFalse(knife)
            self.assertFalse((Path(tmp) / "wm.log").exists())   # 常態不寫 log

    def test_wrapper_restoring_water_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, knife = self._run(tmp, free_start=2, wrapper_sets=20)
            self.assertEqual(proc.returncode, 0)
            self.assertFalse(knife)                             # 不必動殘渣刀

    def test_wrapper_lying_with_exit_zero_still_triggers_the_knife_and_alarm(self):
        """wrapper「NAS 不在→exit 0」不准被照單全收:水位沒回來就要補刀,
        補完還低就 exit 2 —— 病 2 的修法本體。"""
        with tempfile.TemporaryDirectory() as tmp:
            proc, knife = self._run(tmp, free_start=2, wrapper_sets=None,
                                    wrapper_rc=0)
            self.assertEqual(proc.returncode, 2)
            self.assertTrue(knife)                              # 殘渣刀真的出手了

    def test_knife_restoring_water_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, knife = self._run(tmp, free_start=2, wrapper_sets=None,
                                    knife_sets=20)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(knife)


if __name__ == "__main__":
    unittest.main()
