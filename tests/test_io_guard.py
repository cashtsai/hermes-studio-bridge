"""`io_guard`:期限會開槍、斷路器會跳、會復原、而且**不誤殺正常路徑**。

為什麼這檔的重點是「不誤殺」而不只是「會跳」:斷路器是**會拒絕正常請求**的
機制,寫壞了就是自己把附件功能關掉,而且症狀跟它要治的病一模一樣
(檔案拿不到)。所以每一條跳閘的測試旁邊都釘一條「同目錄的好檔還拿得到」。

對照的事故:2026-11-20 的 17.5 小時假死、2026-12-04 watchdog 連開四槍 ——
檔案 I/O 執行緒全停在 `open()`。見 `io_guard.py` 檔頭與
`tests/test_async_blocking_open.py`。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import concurrent.futures
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")

import bridge
import io_guard
from media_artifacts import MediaArtifactStore, vet_attachable_path


class _GuardTestCase(unittest.TestCase):
    """每個 case 都從乾淨的斷路器開始,而且把常數調到測試尺度。

    常數是在**呼叫時**讀模組全域(不是 import 時綁死),所以直接改就生效 ——
    io_guard 刻意這樣寫,就是為了讓這些測試不必靠 env 與子行程。
    """

    def setUp(self):
        self._saved = {
            name: getattr(io_guard, name) for name in (
                "DEADLINE_SECONDS", "BATCH_DEADLINE_SECONDS",
                "BREAKER_FAILURES", "BREAKER_WINDOW", "BREAKER_COOLDOWN",
                "BREAKER_COOLDOWN_MAX", "SLOW_SYSCALL_SECONDS",
                "POOL_WORKERS", "QUEUE_SLACK", "SQLITE_DEADLINE_SECONDS",
            )
        }
        io_guard.DEADLINE_SECONDS = 0.3
        io_guard.BATCH_DEADLINE_SECONDS = 0.3
        io_guard.SQLITE_DEADLINE_SECONDS = 0.3
        io_guard.BREAKER_FAILURES = 3
        io_guard.BREAKER_WINDOW = 60.0
        io_guard.BREAKER_COOLDOWN = 0.25
        io_guard.BREAKER_COOLDOWN_MAX = 2.0
        io_guard.SLOW_SYSCALL_SECONDS = 0.2
        io_guard.reset_for_tests()

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(io_guard, name, value)
        io_guard.reset_for_tests()


# ── 跳閘單位 ─────────────────────────────────────────────────────────────
class PrefixKeyTests(_GuardTestCase):

    def test_keys_go_from_exact_path_up_to_bounded_depth(self):
        keys = io_guard.prefix_keys(
            "/Users/you/Library/Developer/CoreDevice/DeviceFS/dev/clip.mov")
        self.assertEqual(
            keys[0],
            "/Users/you/Library/Developer/CoreDevice/DeviceFS/dev/clip.mov")
        self.assertIn("/Users/you/Library/Developer/CoreDevice/DeviceFS", keys)
        self.assertLessEqual(len(keys), io_guard.MAX_PREFIX_DEPTH)

    def test_broad_prefixes_are_never_a_trip_unit(self):
        """`/`、`/Users`、家目錄、`/tmp` 跳了等於把整台機器的檔案 I/O 關掉。"""
        keys = io_guard.prefix_keys("/tmp/work/out.mp4")
        for forbidden in ("/", "/tmp", os.path.realpath("/tmp"),
                          os.path.realpath(os.path.expanduser("~")), "/Users"):
            self.assertNotIn(forbidden, keys)

    def test_untrippable_prefix_stops_the_climb(self):
        """豁免清單不准被**它自己的上一層**繞過。

        原本碰到豁免前綴是「跳過不記、繼續往上爬」,於是 `/private/tmp` 雖然
        在清單裡,它的父層 `/private` 不在 —— macOS 的真實路徑一路爬到
        `/private`,整個 `/private` 就成了可跳閘單位。兩個壞掉的暫存檔路徑
        足以把系統暫存與測試隔離目錄全部封掉。
        """
        for path in ("/private/tmp/agent/out.mp4",
                     "/private/var/folders/zz/T/clip.mov",
                     "/tmp/agent/out.mp4",
                     os.path.join(os.path.expanduser("~"), "a/b.png")):
            keys = io_guard.prefix_keys(path)
            for key in keys:
                self.assertNotIn(
                    key, io_guard._UNTRIPPABLE,
                    f"{key} 不准當跳閘單位,卻出現在 {path} 的 key 鏈裡")
            self.assertNotIn("/private", keys, path)

    def test_climb_stops_at_an_untrippable_prefix(self):
        """結構性的那一半:碰到豁免前綴就**停**,不是跳過它繼續往上爬。

        這條不綁在 `/private` 上(把 `/private` 補進清單只治得了今天這一個
        實例,打地鼠);它驗的是不變量:「不准跳閘」的理由永遠是「這個前綴
        太廣」,祖先只會更廣,所以爬過去必定也不該跳。清單以後長怎樣都該
        成立 —— 所以這裡自己造一個「豁免前綴的父層不在清單裡」的清單。
        """
        with patch.object(io_guard, "_UNTRIPPABLE",
                          frozenset({"", "/", "/mnt/exempt"})):
            keys = io_guard.prefix_keys("/mnt/exempt/deep/file.mov")
        self.assertEqual(keys, ["/mnt/exempt/deep/file.mov",
                                "/mnt/exempt/deep"])
        self.assertNotIn("/mnt", keys,
                         "爬過豁免前綴了 —— 豁免清單被它自己的上一層繞過")

    def test_two_bad_temp_paths_cannot_trip_all_of_private(self):
        """驗收實測的那條:壞掉的暫存檔路徑不准連坐整個 `/private`。"""
        for path in ("/private/tmp/a/one.mov", "/private/tmp/b/two.mov"):
            for _ in range(io_guard.BREAKER_FAILURES):
                io_guard.record_failure(path)
        self.assertFalse(
            io_guard.blocked("/private/var/folders/zz/T/unrelated.png"),
            "系統暫存被連坐了 —— 斷路器變成全機器檔案 I/O 的總開關")
        self.assertFalse(io_guard.blocked("/private/tmp/c/other.pdf"),
                         "`/private/tmp` 是豁免前綴,不該整片被封")
        self.assertTrue(io_guard.blocked("/private/tmp/a/one.mov"),
                        "真的壞掉的那條還是要封")

    def test_relative_paths_have_no_keys(self):
        self.assertEqual(io_guard.prefix_keys("relative/x.png"), [])
        self.assertEqual(io_guard.prefix_keys(""), [])


# ── 斷路器:跳、復原、不誤殺 ─────────────────────────────────────────────
class BreakerTests(_GuardTestCase):

    def test_exact_path_trips_after_threshold(self):
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES - 1):
            io_guard.record_failure(path)
            self.assertFalse(io_guard.blocked(path), "門檻沒到就跳 = 誤殺")
        io_guard.record_failure(path)
        self.assertTrue(io_guard.blocked(path))

    def test_one_bad_file_never_takes_down_its_siblings(self):
        """**最重要的那條**:一個壞檔只封鎖它自己。

        壞檔(權限壞掉、正在被寫的大檔)重複失敗不代表目錄壞了。祖先前綴
        要求「失敗來自至少 2 個不同路徑」正是為了這個 —— 否則一個爛檔就
        能把整個工作目錄的附件關掉。
        """
        bad = "/mnt/live/bad.mov"
        good = "/mnt/live/good.png"
        for _ in range(io_guard.BREAKER_FAILURES * 3):
            io_guard.record_failure(bad)
        self.assertTrue(io_guard.blocked(bad))
        self.assertFalse(io_guard.blocked(good),
                         "同目錄的好檔被連坐了 —— 斷路器變成自殺開關")
        self.assertFalse(io_guard.blocked("/mnt/live/sub/other.pdf"))

    def test_dead_mount_trips_the_whole_prefix(self):
        """死掛載底下**每個**路徑都會失敗 → 第 2 個不同路徑一失敗就封整片。

        代價封頂在「門檻 + 1」條執行緒,這就是斷路器存在的理由:
        逾時只會讓每一個新請求各自再吃掉一條執行緒。
        """
        mount = "/mnt/devicefs"
        first = f"{mount}/a/clip.mov"
        second = f"{mount}/b/photo.png"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(first)
        self.assertFalse(io_guard.blocked(second), "還只有一個路徑失敗過")
        io_guard.record_failure(second)
        self.assertTrue(io_guard.blocked(f"{mount}/c/never-touched.pdf"),
                        "整個掛載點應該已經封起來了")

    def test_cooldown_expiry_lets_exactly_one_probe_through(self):
        path = "/mnt/dead/one.mov"
        sibling = "/mnt/dead/two.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        io_guard.record_failure(sibling)      # 把整個 /mnt/dead 也跳掉
        self.assertTrue(io_guard.blocked(path))

        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        # 第一個進來的認領探針額度 → 放行
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True))
        # 同時間第二個還是被擋(別一群人一起衝死掛載)
        self.assertIsNotNone(io_guard.BREAKER.blocked_key(path, take_probe=True))

    def test_probe_success_closes_and_probe_failure_backs_off(self):
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        io_guard.BREAKER.blocked_key(path, take_probe=True)   # 認領探針
        io_guard.record_failure(path)                          # 探針又失敗
        self.assertTrue(io_guard.blocked(path), "探針失敗要重新跳閘")

        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        self.assertTrue(io_guard.blocked(path),
                        "冷卻應該加倍了,這個時間點還不該放行")

        # 退避上限把它收在 BREAKER_COOLDOWN_MAX 內 → 等到就放行、探針成功 → 關閉
        time.sleep(io_guard.BREAKER_COOLDOWN * 2)
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True))
        io_guard.record_success(path)
        self.assertFalse(io_guard.blocked(path), "掛載修好了就該自己復原")
        snapshot = io_guard.BREAKER.snapshot()
        self.assertEqual(snapshot["open"], [])

    def test_read_only_peek_does_not_spend_the_probe_budget(self):
        """唯讀窺看不准認領探針,真要碰檔案的呼叫端才可以(`claim=True`)。

        分不開的話會壞兩邊:測試斷言 / 診斷光是「看一下」就把額度用掉;
        或者反過來,同步呼叫端只窺看 → 永遠沒人探 → 永遠不復原。
        """
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)

        self.assertTrue(io_guard.blocked(path), "唯讀窺看看到的是『還封著』")
        self.assertTrue(io_guard.blocked(path), "而且窺看幾次都不該改變狀態")
        self.assertFalse(io_guard.blocked(path, claim=True),
                         "真要碰檔案的呼叫端應該被放行當探針")
        self.assertTrue(io_guard.blocked(path, claim=True),
                        "額度只有一顆,第二個同時進來的還是被擋")

    def test_rejection_count_is_visible(self):
        """同步呼叫端每次掃都被拒,逐次留 log 會洗掉事件流 → 改用計數。"""
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        for _ in range(5):
            io_guard.blocked(path, claim=True)
        opened = io_guard.BREAKER.snapshot()["open"]
        self.assertTrue(any(e["rejected"] >= 5 for e in opened), opened)
        self.assertTrue(all(e["half_open"] is False for e in opened))

    def test_snapshot_marks_half_open_rather_than_lying(self):
        """冷卻已過 = 「等著復原」,不是「還封著」。/health 不准講錯。"""
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        opened = io_guard.BREAKER.snapshot()["open"]
        self.assertTrue(all(e["half_open"] is True for e in opened), opened)

    def test_stale_probe_does_not_block_recovery_for_ever(self):
        """探針自己卡住(永遠不回來)不准把復原之路堵死。

        2026-12-08 語意收緊(對抗驗證):額度過期的下一個呼叫**先替失蹤的
        探針補一筆失敗**(重新跳閘 + 冷卻加倍),那一下不放行 —— 否則每
        2×deadline 就放一顆新探針、每顆都在死掛載上永久吃掉一條執行緒,
        指數退避對卡死型探針形同虛設。復原之路仍在:加倍後的冷卻期滿,
        新探針照樣放行。
        """
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True))
        # 探針發出就沒回來 → 超過 2×deadline 後額度作廢
        time.sleep(2 * io_guard.DEADLINE_SECONDS + 0.05)
        # 補帳的那一下不放行(冷卻加倍重新起算)……
        self.assertIsNotNone(
            io_guard.BREAKER.blocked_key(path, take_probe=True),
            "失蹤探針沒補帳就又放了一顆 —— 執行緒折損率回到每 2×deadline 一條")
        # ……但加倍後的冷卻期滿,復原照常發生
        time.sleep(io_guard.BREAKER_COOLDOWN * 2 + 0.1)
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True))

    def test_lost_probe_backoff_doubles_but_does_not_seal_recovery(self):
        """失蹤探針的補帳走的就是「探針失敗」同一套退避:初始冷卻過了還擋
        (= 真的加倍了),加倍後的冷卻期滿放新探針(= 沒有封死)。"""
        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True))
        time.sleep(2 * io_guard.DEADLINE_SECONDS + 0.05)
        self.assertIsNotNone(          # 補帳,冷卻 0.25 → 0.5
            io_guard.BREAKER.blocked_key(path, take_probe=True))
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        self.assertIsNotNone(
            io_guard.BREAKER.blocked_key(path, take_probe=True),
            "初始冷卻就放行 —— 失蹤探針的補帳沒有加倍冷卻")
        time.sleep(io_guard.BREAKER_COOLDOWN + 0.1)
        self.assertIsNone(io_guard.BREAKER.blocked_key(path, take_probe=True),
                          "加倍後的冷卻期滿還不放 —— 復原之路被堵死了")

    def test_success_elsewhere_clears_the_directory_but_not_the_bad_file(self):
        """同目錄下讀得出東西 = **那個目錄**不是死掛載 → 清掉目錄的失敗記錄。

        壞檔自己的記錄**不清**(它確實還是壞的)—— 成功的是別人,不是它。
        這條與 `test_one_bad_file_never_takes_down_its_siblings` 是同一件事
        的兩面:封鎖的粒度要停在真的壞掉的那一層。
        """
        mount = "/mnt/flaky"
        bad, good = f"{mount}/a.mov", f"{mount}/b.png"
        io_guard.record_failure(bad)
        io_guard.record_failure(bad)
        io_guard.record_success(good)
        io_guard.record_failure(bad)
        self.assertTrue(io_guard.blocked(bad), "壞檔還是壞的")
        self.assertFalse(io_guard.blocked(good),
                         "目錄的失敗記錄被成功清掉了才對")
        # 再踩一個不同路徑也不該立刻把目錄跳掉 —— 計數已經被成功歸零
        io_guard.record_failure(f"{mount}/c.pdf")
        self.assertFalse(io_guard.blocked(good))

    def test_window_forgets_ancient_failures(self):
        path = "/mnt/dead/one.mov"
        io_guard.BREAKER_WINDOW = 0.15
        io_guard.record_failure(path)
        io_guard.record_failure(path)
        time.sleep(0.2)
        io_guard.record_failure(path)
        self.assertFalse(io_guard.blocked(path),
                         "視窗外的舊失敗不該累積成跳閘")

    def test_distinct_path_set_is_capped(self):
        """跳閘後每個新路徑還往集合裡塞 = 條目活著那段時間的慢性洩漏。"""
        mount = "/mnt/devicefs"
        for i in range(200):
            io_guard.record_failure(f"{mount}/{i}/f.mov")
        entry = io_guard.BREAKER._entries[mount]
        self.assertLessEqual(len(entry.paths), io_guard._MAX_DISTINCT_PATHS)
        self.assertTrue(io_guard.blocked(f"{mount}/other.pdf"),
                        "封頂不該影響跳閘判斷(只需要知道有沒有 ≥2 個)")

    def test_tracked_keys_are_capped(self):
        saved = io_guard.MAX_TRACKED_KEYS
        io_guard.MAX_TRACKED_KEYS = 64
        try:
            for i in range(400):
                io_guard.record_failure(f"/mnt/x/{i}/f.mov")
            self.assertLessEqual(io_guard.BREAKER.snapshot()["tracked"], 400)
        finally:
            io_guard.MAX_TRACKED_KEYS = saved


# ── 期限 + 專用池 ────────────────────────────────────────────────────────
class DeadlineTests(_GuardTestCase):

    def test_deadline_fires_and_records_a_breaker_failure(self):
        """逾時的價值不在「這個請求快點死」,在**它是斷路器的眼睛**。"""
        release = threading.Event()
        self.addCleanup(release.set)

        async def scenario():
            path = "/mnt/dead/stuck.mov"
            for _ in range(io_guard.BREAKER_FAILURES):
                with self.assertRaises(io_guard.IODeadlineExceeded):
                    await io_guard.run_path_io(
                        path, release.wait, 30, op="test.stuck")
            return path

        path = asyncio.run(scenario())
        self.assertTrue(io_guard.blocked(path),
                        "連續逾時之後斷路器就該跳 —— 不然下一個請求再吃一條執行緒")

    def test_open_breaker_rejects_without_touching_the_filesystem(self):
        """跳閘後是 **0 成本拒絕**:連 syscall 都不發(所以不再吃執行緒)。"""
        calls = []

        def _never():
            calls.append(1)
            return True

        path = "/mnt/dead/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)

        async def scenario():
            with self.assertRaises(io_guard.IOCircuitOpen):
                await io_guard.run_path_io(path, _never, op="test.rejected")

        asyncio.run(scenario())
        self.assertEqual(calls, [], "斷路器開著卻還是跑進去了")

    def test_success_runs_on_the_dedicated_file_pool(self):
        """檔案 I/O 不准跟 sqlite 共用池 —— 死掛載的洩漏會把 sqlite 餓死。"""
        async def scenario():
            name = await io_guard.run_path_io(
                "/tmp/whatever.png", threading.current_thread,
                op="test.thread")
            sqlite_name = await io_guard.run_sqlite_io(
                threading.current_thread, op="test.sqlite_thread")
            return name.name, sqlite_name.name

        file_thread, sqlite_thread = asyncio.run(scenario())
        self.assertTrue(file_thread.startswith("bridge-fileio"), file_thread)
        self.assertFalse(sqlite_thread.startswith("bridge-fileio"),
                         "sqlite 被塞進檔案 I/O 小池了 —— 兩種壞法混在一起")

    def test_saturated_pool_rejects_without_blaming_the_path(self):
        """池滿**不是那條路徑的錯**:記在它頭上就是一次塞車誤殺一堆前綴。"""
        io_guard.POOL_WORKERS = 2
        io_guard.QUEUE_SLACK = 0        # 這條驗的是上限本身,不要排隊額度
        release = threading.Event()
        self.addCleanup(release.set)

        async def scenario():
            stuck = [
                asyncio.create_task(io_guard.run_file_io(
                    release.wait, 30, timeout=5, op="test.hold"))
                for _ in range(2)
            ]
            await asyncio.sleep(0.05)
            with self.assertRaises(io_guard.IOPoolSaturated):
                await io_guard.run_path_io(
                    "/mnt/healthy/x.png", lambda: True, op="test.saturated")
            release.set()
            await asyncio.gather(*stuck, return_exceptions=True)

        asyncio.run(scenario())
        self.assertFalse(io_guard.blocked("/mnt/healthy/x.png"),
                         "池滿被誤記成這條路徑的失敗了")

    def test_queued_work_gives_its_slot_back_when_it_times_out(self):
        """**還沒開始跑**的那些逾時了要把格子還回來。

        不還的話,一次尖峰(排隊的全部逾時)就把 in-flight 帳永久墊高,
        之後的正常流量全被誤拒 —— 一個「保護機制自己變成故障源」的經典形狀。
        真的卡在 syscall 裡的那條**不還**,那一格是真的沒了(誠實,不是洩漏)。
        """
        io_guard.POOL_WORKERS = 1
        io_guard.QUEUE_SLACK = 8
        release = threading.Event()
        self.addCleanup(release.set)
        # 真的要讓它排隊:`POOL_WORKERS` 只管 `_enter` 的上限,已經建好的池
        # 還是 32 條執行緒 —— 不換池的話第二個工作直接就跑掉了,驗不到排隊。
        saved = io_guard._POOL
        io_guard._POOL = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="bridge-fileio-onslot")
        temp_pool = io_guard._POOL

        def _restore():
            release.set()
            temp_pool.shutdown(wait=False)
            io_guard._POOL = saved

        self.addCleanup(_restore)

        async def scenario():
            held = asyncio.create_task(io_guard.run_file_io(
                release.wait, 30, timeout=5, op="test.holder"))
            await asyncio.sleep(0.05)
            with self.assertRaises(io_guard.IODeadlineExceeded):
                await io_guard.run_file_io(
                    lambda: True, timeout=0.2, op="test.queued")
            # 排隊那個已經逾時且從未開始 → 只剩 holder 佔著一格
            self.assertEqual(io_guard.inflight(), 1, "排隊的格子沒還回來")
            release.set()
            await asyncio.gather(held, return_exceptions=True)

        asyncio.run(scenario())

    def test_inflight_accounting_returns_to_zero(self):
        async def scenario():
            await io_guard.run_file_io(lambda: True, op="test.ok")

        asyncio.run(scenario())
        deadline = time.monotonic() + 2
        while io_guard.inflight() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(io_guard.inflight(), 0)

    def test_guarded_errors_are_oserrors(self):
        """既有的 `except OSError:` 分支要能自動把守衛失敗降級成「讀不到」。"""
        for exc in (io_guard.IOCircuitOpen, io_guard.IODeadlineExceeded,
                    io_guard.IOPoolSaturated):
            self.assertTrue(issubclass(exc, OSError), exc)
            self.assertTrue(issubclass(exc, TimeoutError), exc)


# ── 同步側:慢 syscall 也要餵給斷路器 ────────────────────────────────────
class TimedSyscallTests(_GuardTestCase):

    def test_slow_syscall_counts_as_a_failure(self):
        """「慢到不健康但還是回來了」只有在這裡量得到(卡死那種由期限認列)。"""
        path = "/mnt/slow/one.mov"
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.timed(path, time.sleep, io_guard.SLOW_SYSCALL_SECONDS + 0.05)
        self.assertTrue(io_guard.blocked(path))

    def test_fast_syscall_counts_as_a_success(self):
        path = "/mnt/slow/one.mov"
        io_guard.record_failure(path)
        io_guard.record_failure(path)
        io_guard.timed(path, lambda: True)
        io_guard.record_failure(path)
        self.assertFalse(io_guard.blocked(path))

    def test_real_oserror_is_not_a_breaker_failure(self):
        """ENOENT / EACCES 不是「卡住」—— 一個不存在的檔不准把目錄封掉。"""
        path = "/mnt/slow/missing.mov"
        for _ in range(io_guard.BREAKER_FAILURES * 2):
            with self.assertRaises(OSError):
                io_guard.timed(path, open, path, "rb")
        self.assertFalse(io_guard.blocked(path))
        self.assertFalse(io_guard.blocked("/mnt/slow/other.mov"))


# ── 媒體庫整合 ───────────────────────────────────────────────────────────
class MediaStoreBreakerTests(_GuardTestCase):

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.store = MediaArtifactStore(
            self.base / "store", safe_roots=[str(self.source)],
            max_bytes=1024 * 1024)

    def _trip(self, path: str):
        """把 `path` 的精確前綴跳掉(只封它自己,不連坐目錄)。"""
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(os.path.realpath(path))

    def test_capture_path_makes_no_syscall_on_a_broken_prefix(self):
        path = self.source / "clip.mov"
        path.write_bytes(b"\x00video")
        self._trip(str(path))

        item = self.store.capture_path("cc:x", str(path))
        self.assertFalse(item["available"])
        self.assertEqual(item["unavailable_reason"], "io_unavailable",
                         "要跟 unsafe_path 分得開,否則事故現場看起來像權限問題")

    def test_broken_prefix_does_not_block_a_healthy_sibling(self):
        bad = self.source / "bad.mov"
        good = self.source / "good.png"
        bad.write_bytes(b"\x00video")
        good.write_bytes(b"\x89PNG\r\nok")
        self._trip(str(bad))

        item = self.store.capture_path("cc:x", str(good))
        self.assertTrue(item["available"], "好檔被斷路器連坐了")
        self.assertEqual(item["kind"], "image")

    def test_capture_path_recovers_by_itself_after_the_cooldown(self):
        """**不靠任何人手動收拾**:冷卻期滿,下一次 `capture_path` 自己當探針。

        這條是真正的復原路徑。媒體庫的同步呼叫端如果用唯讀版的
        `blocked()`,就永遠不會有人認領探針 —— 跳閘的前綴只能靠重啟服務才
        解得開,而症狀是「附件就是掛不上」,比它要治的病更安靜。
        (寫這支時真的踩到過,所以這條測試不是裝飾。)
        """
        path = self.source / "clip.mov"
        path.write_bytes(b"\x00video")
        self._trip(str(path))
        self.assertFalse(self.store.capture_path("cc:x", str(path))["available"])

        time.sleep(io_guard.BREAKER_COOLDOWN + 0.05)
        item = self.store.capture_path("cc:x", str(path))
        self.assertTrue(item["available"],
                        "冷卻期滿卻還是進不去 —— 斷路器變成單向門了")
        self.assertFalse(io_guard.blocked(os.path.realpath(str(path))),
                         "探針成功之後斷路器就該關閉")

    def test_vet_keeps_a_broken_path_retryable(self):
        """被擋 → `False`(等一下再試),不是 `None`(永久拒絕)。

        記成永久拒絕的話,呼叫端會把它放進「看過了」集合,掛載修好之後
        那些檔**再也不會**被掛上 —— 正是這個功能要治的病。
        """
        path = self.source / "clip.mov"
        path.write_bytes(b"\x00video")
        # `vet_attachable_path` 用 realpath 比對 root(macOS 的 /tmp 是
        # /private/tmp 的 symlink),root 也要先 realpath 過才對得上。
        roots = (os.path.realpath(str(self.source)),)
        real = os.path.realpath(str(path))
        self.assertEqual(vet_attachable_path(str(path), roots), real)

        self._trip(str(path))
        self.assertIs(vet_attachable_path(str(path), roots), False)


# ── bridge 接線:卡死的掃描不准把附件鎖永久扣住 ──────────────────────────
class MediaAttachDeadlineTests(_GuardTestCase):
    """12-04 事故裡最粗的那條管:`_media_attach_cards`。

    它在**一次** `to_thread` 裡掃完整個卡片庫的每個 ref,而且**握著
    `_media_attach_lock`**。底下卡死的話那把 `asyncio.Lock` 永遠不放,
    之後每一次附件掃描(每個 `/cards`、每條 SSE 連線)都排在它後面一起死
    —— 一個死掛載因此可以癱掉整個附件功能,不只癱掉踩到它的那一次。
    """

    def test_capture_cards_deadline_releases_the_attach_lock(self):
        store = types.SimpleNamespace(cards={}, media_session_id="cc:guard")
        release = threading.Event()
        self.addCleanup(release.set)

        def _wedged(*_args):
            release.wait(30)
            return []

        async def scenario():
            with patch.object(bridge, "_media_capture_cards_sync", _wedged):
                first = await bridge._media_attach_cards(store, "cc:guard")
                lock = bridge._media_attach_lock(store)
                self.assertFalse(
                    lock.locked(),
                    "期限開槍了,鎖卻還扣著 —— 之後每次附件掃描都會排隊排到死")
                # 第二次必須還走得進去(修好前這裡會永遠卡在 acquire 上)。
                second = await asyncio.wait_for(
                    bridge._media_attach_cards(store, "cc:guard"), 5)
            return first, second

        self.assertEqual(asyncio.run(scenario()), (0, 0))


class HealthAndHttpSurfaceTests(_GuardTestCase):
    """守衛的失敗要在 HTTP 面上**講得出是哪一種**,而且狀態要看得到。"""

    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app, client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)

    def test_health_exposes_file_io_truth(self):
        """`ok: True` 在 2026-11-20 那 17.5 小時裡一直是 True。這一欄才是訊號。"""
        body = self.client.get("/health").json()
        self.assertIn("file_io", body)
        self.assertEqual(body["file_io"]["pool_workers"], io_guard.POOL_WORKERS)
        self.assertEqual(body["file_io"]["breaker"]["open"], [])

        io_guard.record_failure("/mnt/dead/a.mov")
        io_guard.record_failure("/mnt/dead/a.mov")
        io_guard.record_failure("/mnt/dead/a.mov")
        opened = self.client.get("/health").json()["file_io"]["breaker"]["open"]
        self.assertEqual(len(opened), 1)
        # 只有前綴雜湊,不准出現路徑字串(被擋的檔很可能本身就是敏感檔)。
        self.assertNotIn("/mnt/dead", repr(opened))

    def test_guarded_failure_becomes_503_not_500(self):
        """500 的意思是「我壞了」;真相是「這個路徑現在碰不得」。差別在客戶端
        會不會重試,也差在查案的人要不要去翻 traceback。"""
        # 冷卻要撐過整個請求。預設的測試尺度是 0.25 秒,TestClient 第一次
        # 送請求比那還久 → 冷卻期滿放探針 → 請求被放行 → 拿到的是 isfile 的
        # 404,驗不到守衛(第一次寫這條時就是這樣綠得莫名其妙)。
        io_guard.BREAKER_COOLDOWN = 30.0
        # `/file` 的允許根目錄檢查在 isfile **之前**,所以探針路徑得先落在
        # 允許範圍內(否則拿到的是那一關的 404)。
        path = os.path.join(tempfile.gettempdir(), "io-guard-probe", "clip.mov")
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(os.path.realpath(path))
        resp = self.client.get(
            "/file", params={"path": path},
            headers={"Authorization": f"Bearer {os.environ['BRIDGE_TOKEN']}"},
        )
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "FILE_IO_UNAVAILABLE")
        self.assertEqual(resp.json()["error"]["kind"], "IOCircuitOpen")
        self.assertIn("Retry-After", resp.headers)


# ── 跳閘 ≠ 拒絕:回退路要照走 ─────────────────────────────────────────────
class BreakerFallsBackRatherThanRefusingTests(_GuardTestCase):
    """斷路器的語意是「**這條路**不通,走別條」,不是「請求失敗」。

    2026-12-07 驗收抓到的同一個決定造成的三處:守衛失敗被當成終局回應
    (503 / `False`),把本來走得通的**封存回退**整段跳掉。封存索引在
    sqlite、檔案在媒體庫自己的目錄 —— 跟壞掉的那個掛載不是同一個儲存,
    它好得很。用 503 取代回退 = 一個壞掉的暫存檔路徑讓已經封存好的附件
    也一起拿不到。
    """

    def setUp(self):
        super().setUp()
        # 冷卻要撐過整個測試:預設的測試尺度(0.25 秒)比 TestClient 第一次
        # 送請求還短 → 冷卻期滿放探針 → 驗到的是放行,不是跳閘。
        io_guard.BREAKER_COOLDOWN = 30.0
        self.temp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.store = MediaArtifactStore(
            self.base / "store", safe_roots=[str(self.source)],
            max_bytes=1024 * 1024)
        self._store_patch = patch.object(
            bridge, "_MEDIA_ARTIFACT_STORE", self.store)
        self._store_patch.start()
        self.addCleanup(self._store_patch.stop)
        bridge._TG_IO_BLOCKED_LOG_STATE.clear()
        self.addCleanup(bridge._TG_IO_BLOCKED_LOG_STATE.clear)

    def _archived(self, name: str, body: bytes) -> str:
        """封存一份快照,然後把原檔刪掉 —— 「原檔不在、封存還在」的現場。"""
        path = self.source / name
        path.write_bytes(body)
        real = os.path.realpath(str(path))
        item = self.store.capture_path("tg:guard", real)
        self.assertTrue(item["available"], item)
        os.unlink(real)
        return real

    def _trip(self, path: str):
        for _ in range(io_guard.BREAKER_FAILURES):
            io_guard.record_failure(path)
        self.assertTrue(io_guard.blocked(path))

    # ── GET /file ───────────────────────────────────────────────────────
    def test_get_file_still_serves_the_archived_snapshot_when_tripped(self):
        """`/file` 的封存回退不准被 503 取代。"""
        from fastapi.testclient import TestClient
        body = b"\x89PNG\r\n archived"
        real = self._archived("clip.png", body)
        self._trip(real)

        with TestClient(bridge.app, client=("127.0.0.1", 50000)) as client, \
                patch.object(bridge, "_log_event",
                             side_effect=bridge._log_event) as logged:
            resp = client.get(
                "/file", params={"path": real},
                headers={"Authorization":
                         f"Bearer {os.environ['BRIDGE_TOKEN']}"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.content, body,
                         "回的不是封存快照 —— 回退沒走到")
        self.assertIn(
            "file_original_unreadable_try_archive",
            [c.args[0] for c in logged.call_args_list if c.args],
            "走了回退卻一行 log 都沒留 —— 靜默成功跟靜默失敗一樣難查")

    def test_get_file_without_an_archive_is_still_503_not_404(self):
        """沒有回退可走時才是 503,而且**不准**退化成 404。

        404 的意思是「不存在」,客戶端會據此永久放棄;真相是「現在問不到」,
        冷卻期滿就該再試。(這條與上面那條合起來才是完整的語意。)
        """
        from fastapi.testclient import TestClient
        path = os.path.join(tempfile.gettempdir(), "io-guard-none", "x.png")
        self._trip(os.path.realpath(path))
        with TestClient(bridge.app, client=("127.0.0.1", 50000)) as client:
            resp = client.get(
                "/file", params={"path": path},
                headers={"Authorization":
                         f"Bearer {os.environ['BRIDGE_TOKEN']}"})
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "FILE_IO_UNAVAILABLE")
        self.assertEqual(resp.json()["error"]["kind"], "IOCircuitOpen")

    # ── TG 附件 ─────────────────────────────────────────────────────────
    @staticmethod
    def _reset_archived_cache():
        with bridge._ARCHIVED_OK_LOCK:
            bridge._ARCHIVED_OK_CACHE.clear()
            bridge._ARCHIVED_OK_PENDING.clear()

    def test_tg_attachment_keeps_the_archived_reference_when_tripped(self):
        """被擋就退占位 = 已經封存好的附件在 TG 歷史裡安靜地變成一句廢話。

        round 3 之後被擋分支的封存查詢走背景 worker(事件圈上不准開
        sqlite),所以「收斂後」的渲染才是驗收點:第一輪可以占位,
        worker 落地後**必須**回到一等附件 —— 回退仍然要走到,只是
        不在呼叫執行緒上付錢。"""
        self._reset_archived_cache()
        real = self._archived("doc.pdf", b"%PDF-1.4 archived")
        self._trip(real)

        with patch.object(bridge, "_log_event",
                          side_effect=bridge._log_event) as logged:
            bridge._tg_extract_attachments(f"看這份 MEDIA:{real}")   # 排查詢
            bridge._archived_ok_drain_for_testing()
            text, atts = bridge._tg_extract_attachments(f"看這份 MEDIA:{real}")

        self.assertEqual([a["path"] for a in atts], [real],
                         f"封存回退沒走到,附件掉了:{text!r}")
        self.assertNotIn("失效", text)
        events = [c.args[0] for c in logged.call_args_list if c.args]
        self.assertIn("tg_attachment_io_blocked", events,
                      "靜默跳過 —— 事故現場只會看到附件安靜地消失")

    def test_tg_blocked_log_keys_by_tripped_prefix_not_path(self):
        """死掛載的定義就是「底下每條路徑都被擋」—— 留痕單位是事故
        (跳閘前綴),不是路徑。按路徑記的話,同一前綴下 600 條路徑一次
        渲染留 600 筆、512 上限中途 clear,節流在它要防的場景裡形同虛設
        (2026-12-07 round 2 驗收實測)。"""
        self._reset_archived_cache()
        base = os.path.realpath(
            os.path.join(tempfile.gettempdir(), "io-guard-dead-mount"))
        # 讓**目錄**跳閘:≥2 條不同路徑、各 BREAKER_FAILURES 次
        self._trip(os.path.join(base, "seed-a.png"))
        self._trip(os.path.join(base, "seed-b.png"))
        self.assertTrue(io_guard.blocked(base), "目錄本身要跳閘")
        bridge._TG_IO_BLOCKED_LOG_STATE.clear()
        with patch.object(bridge, "_log_event") as logged:
            for i in range(30):
                bridge._tg_extract_attachments(
                    f"MEDIA:{os.path.join(base, f'f{i:02d}.png')}")
        bridge._archived_ok_drain_for_testing()   # 背景查詢落地才准收攤
        events = [c.args[0] for c in logged.call_args_list if c.args]
        self.assertEqual(
            events.count("tg_attachment_io_blocked"), 1,
            f"同一場事故留了 {events.count('tg_attachment_io_blocked')} 筆"
            " —— 節流簿又按路徑記了")

    def test_tg_blocked_fallback_stays_off_the_calling_thread(self):
        """round 2 的 blocker 釘死:跳閘期間的封存查詢**不准**回到呼叫
        執行緒(= 事件圈),而且代價是 O(不同路徑數),不是 O(列數)。

        實測背景:每列同步 resolve_original = 0.55→49.3 ms/列(90 倍),
        掃 100 列 = 事件圈停 1.4~4 秒 —— 把這個形狀直接變成紅燈。"""
        import threading as _threading
        self._reset_archived_cache()
        real = self._archived("pin.pdf", b"%PDF-1.4 pinned")
        self._trip(real)

        probes: list[bool] = []
        orig_probe = bridge._archived_ok_probe

        def _counting(path):
            probes.append(_threading.current_thread()
                          is _threading.main_thread())
            return orig_probe(path)

        with patch.object(bridge, "_archived_ok_probe",
                          side_effect=_counting):
            for _ in range(50):          # 同一條路徑掃 50 列
                bridge._tg_extract_attachments(f"MEDIA:{real}")
            bridge._archived_ok_drain_for_testing()

        self.assertLessEqual(len(probes), 2,
                             f"被擋分支每列都在重新問封存({len(probes)} 次)"
                             " —— 快取沒生效,90 倍回歸回來了")
        self.assertNotIn(True, probes,
                         "封存查詢跑回了呼叫執行緒(事件圈)—— "
                         "blocking=False 被改掉了")

    def test_tg_attachment_without_an_archive_degrades_but_leaves_a_trace(self):
        """兩者皆無才退占位 —— 但退占位這件事本身也要留得下痕。"""
        path = os.path.realpath(
            os.path.join(tempfile.gettempdir(), "io-guard-none", "gone.png"))
        self._trip(path)
        with patch.object(bridge, "_log_event",
                          side_effect=bridge._log_event) as logged:
            text, atts = bridge._tg_extract_attachments(f"MEDIA:{path}")
        self.assertEqual(atts, [])
        self.assertIn("失效", text)
        self.assertIn("tg_attachment_io_blocked",
                      [c.args[0] for c in logged.call_args_list if c.args])

    def test_tg_render_path_never_claims_the_probe(self):
        """blocker 釘死:事件圈渲染路徑不准認領探針。

        冷卻期滿時 `claim=True` 會把**這條事件圈呼叫自己**放行當探針,
        下一行就是無期限的 `isfile` 直踩死掛載 —— 整條事件圈(所有端點 +
        SSE + /health)凍住,而且每個冷卻期重演一次。探針額度要留給有
        期限的 worker 呼叫端(GET /file、capture/vet)。
        """
        io_guard.BREAKER_COOLDOWN = 0.0     # 跳閘即 half-open,逼出認領時機
        self._reset_archived_cache()
        real = self._archived("probe.pdf", b"%PDF-1.4 probe")
        self._trip(real)

        isfile_calls: list = []
        orig_isfile = os.path.isfile

        def _spy(p):
            isfile_calls.append(p)
            return orig_isfile(p)

        with patch.object(bridge.os.path, "isfile", side_effect=_spy):
            bridge._tg_extract_attachments(f"MEDIA:{real}")
        bridge._archived_ok_drain_for_testing()
        self.assertNotIn(real, isfile_calls,
                         "渲染路徑對死掛載發了 stat —— 事件圈把自己當探針了")
        # 探針額度沒被渲染路徑吃掉:真要碰檔案的 worker 呼叫端照樣認領得到
        self.assertIsNone(
            io_guard.BREAKER.blocked_key(real, take_probe=True),
            "探針額度被唯讀的渲染路徑花掉了")

    def test_tg_mirror_persist_path_waits_for_the_archive_truth(self):
        """blocker 釘死:落地路徑(persist=True)不吃冷快取的占位 False。

        `tg_mirror_event` 的萃取結果經 `_canon_add` 一次性永久寫進
        canonical store —— 「下一輪渲染收斂」對它不存在。跳閘期間封存快照
        明明在,冷快取回 False 就把『已失效』占位永久寫死。
        """
        self._reset_archived_cache()
        real = self._archived("persist.pdf", b"%PDF-1.4 persist")
        self._trip(real)
        text, atts = bridge._tg_extract_attachments(
            f"MEDIA:{real}", persist=True)
        self.assertEqual([a["path"] for a in atts], [real],
                         f"落地是一次性的,第一眼就要是真相:{text!r}")
        self.assertNotIn("失效", text)

    def test_tg_blocked_log_is_throttled_not_silenced(self):
        """逐次留會洗掉事件流,永不再留會變成靜默 —— 時間節流兩邊都顧。"""
        path = os.path.realpath(
            os.path.join(tempfile.gettempdir(), "io-guard-none", "spam.png"))
        real = path
        self._trip(real)
        with patch.object(bridge, "_log_event") as logged:
            for _ in range(5):
                bridge._tg_extract_attachments(f"MEDIA:{path}")
            first = [c.args[0] for c in logged.call_args_list if c.args]
            self.assertEqual(first.count("tg_attachment_io_blocked"), 1,
                             "節流沒生效,5 次掃描留了 5 筆")
            # 節流簿是時間制的:上次留痕過期之後要能再留(否則掛載修好又壞掉
            # 的第二次就變成靜默)。
            bridge._TG_IO_BLOCKED_LOG_STATE[bridge._short_hash(real)] = 0.0
            bridge._tg_extract_attachments(f"MEDIA:{path}")
            again = [c.args[0] for c in logged.call_args_list if c.args]
        self.assertEqual(again.count("tg_attachment_io_blocked"), 2,
                         "節流變成了永久消音")


# ── 2026-12-08 對抗驗證回補:取消路徑的格子帳 ────────────────────────────
class CancelledWorkInflightTests(_GuardTestCase):

    def test_cancelled_queued_work_returns_its_inflight_slot(self):
        """排隊中被取消的工作不准永久墊高 in-flight 帳(blocker)。

        情境:死掛載吃滿 worker,佇列裡的工作掛在 SSE/watchdog 的 task 上;
        客戶端斷線 → task 被 cancel → `wrap_future` 的 done-callback 連帶
        cancel 掉 PENDING 的 future → `_wrapped` 永不執行、它 finally 的
        `_leave()` 永不跑。少了取消分支的歸還,事故期間每次斷線都洩一格,
        帳滿(預設 64)後掛載修好也只剩重啟能救。
        """
        io_guard.POOL_WORKERS = 1
        io_guard.QUEUE_SLACK = 8
        release = threading.Event()
        self.addCleanup(release.set)
        saved = io_guard._POOL
        io_guard._POOL = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="bridge-fileio-cancelslot")
        temp_pool = io_guard._POOL

        def _restore():
            release.set()
            temp_pool.shutdown(wait=False)
            io_guard._POOL = saved

        self.addCleanup(_restore)

        async def scenario():
            held = asyncio.create_task(io_guard.run_file_io(
                release.wait, 30, timeout=5, op="test.holder"))
            await asyncio.sleep(0.05)
            queued = asyncio.create_task(io_guard.run_file_io(
                lambda: True, timeout=5, op="test.queued"))
            await asyncio.sleep(0.05)       # 讓它真的進佇列(PENDING)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            self.assertEqual(io_guard.inflight(), 1,
                             "被取消的排隊工作沒把格子還回來")
            release.set()
            await asyncio.gather(held, return_exceptions=True)

        asyncio.run(scenario())
        deadline = time.monotonic() + 2
        while io_guard.inflight() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(io_guard.inflight(), 0)


# ── 2026-12-08 對抗驗證回補:/Volumes 不准當跳閘單位 ─────────────────────
class VolumesPrefixTests(_GuardTestCase):

    def test_volumes_parent_is_untrippable(self):
        """單一死掛載不准連坐所有外接/網路磁碟。

        `/Volumes` 是 macOS 所有外接磁碟的共同父層;死掛載必然以 ≥2 條
        不同路徑失敗,不豁免的話 `/Volumes` 整個跳閘,健康磁碟全被 0 成本
        拒絕,事故期間附件整面消失。
        """
        keys = io_guard.prefix_keys("/Volumes/DeadDisk/media/clip.mov")
        self.assertNotIn("/Volumes", keys,
                         "/Volumes 出現在 key 鏈裡 —— 它成了可跳閘單位")
        self.assertIn("/Volumes/DeadDisk", keys)

        for p in ("/Volumes/DeadDisk/a/x.mov", "/Volumes/DeadDisk/b/y.png"):
            for _ in range(io_guard.BREAKER_FAILURES):
                io_guard.record_failure(p)
        self.assertTrue(io_guard.blocked("/Volumes/DeadDisk/c/z.pdf"),
                        "壞掉的那顆磁碟自己要封起來")
        self.assertFalse(io_guard.blocked("/Volumes/HealthyDisk/ok.png"),
                         "健康的外接磁碟被連坐了")


# ── 2026-12-08 對抗驗證回補:卡死的 syscall 也要餵斷路器 ─────────────────
class HangWatchdogTests(_GuardTestCase):

    def test_hang_watchdog_feeds_the_breaker_while_stuck(self):
        """批次路徑(`run_file_io`)的期限掛在整批上、無路徑可歸因 ——
        只被 capture/vet 流量碰到的死掛載前綴,若只靠「syscall 回來才
        記帳」就永遠不會跳閘,每次 capture 再洩一條專用池執行緒。
        `hang_watchdog=True` 讓計時器在期限內沒等到人時代它記一筆失敗。
        """
        io_guard.DEADLINE_SECONDS = 0.05
        path = "/mnt/hang/clip.mov"
        release = threading.Event()
        self.addCleanup(release.set)
        failures: list = []
        orig = io_guard.BREAKER.record_failure

        def _spy(p, **kw):
            failures.append((p, kw.get("reason")))
            return orig(p, **kw)

        with patch.object(io_guard.BREAKER, "record_failure",
                          side_effect=_spy):
            def _stuck():
                release.wait(2.0)
                return True

            t = threading.Thread(
                target=lambda: io_guard.timed(path, _stuck,
                                              hang_watchdog=True))
            t.start()
            deadline = time.monotonic() + 1.5
            while (path, "hang") not in failures \
                    and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
            t.join(3)
        self.assertIn((path, "hang"), failures,
                      "卡死期間沒人替它記帳 —— 前綴永遠不會跳閘")

    def test_hang_watchdog_is_cancelled_on_a_fast_return(self):
        """快速回來的呼叫不准留下亂記帳的計時器。"""
        io_guard.DEADLINE_SECONDS = 5.0
        path = "/mnt/hang/ok.png"
        io_guard.timed(path, lambda: True, hang_watchdog=True)
        time.sleep(0.05)
        self.assertFalse(io_guard.blocked(path))
        self.assertEqual(io_guard.BREAKER.snapshot()["open"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
