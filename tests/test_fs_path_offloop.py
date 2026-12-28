"""不受信任路徑的解析閘門(技術債 4-3):死掛載不准凍住事件圈。

## 為什麼有這一檔

`/file`、`/filediff`、`/app/v2/fs/list` 都收使用者/app 給的**任意路徑**,
而原本的順序是「先 `realpath` 再查白名單」。兩個病:

1. **順序反了**:`realpath` 會對路徑每一段做 `lstat`/`readlink`,所以
   「還沒通過白名單的路徑」已經先被拿去敲檔案系統。白名單沒機會說不。
2. **跑在事件圈上**:同步 syscall 寫在 `async def` 裡,一條離線的網路
   磁碟或拔掉的裝置掛載點,就足以把**整條事件圈**停住 —— 所有端點、
   所有 SSE、看門狗探活一起停。2026-12-04/12-05 的
   `hermes-bridge-watchdog.log` 連續三筆 `probe failed: sessions(檔案 I/O)`
   就是這個家族(「bridge 塞住不是掛掉」)。

## 這一檔刻意不只測 happy path

最重要的兩條是 `test_out_of_root_never_touches_filesystem` 與
`test_dead_mount_does_not_freeze_the_event_loop` —— 它們**注入一個會 hang
的 `realpath`**。happy path 測不出順序 bug,也測不出事件圈有沒有被凍住:
那兩件事只有在「路徑真的卡住」的時候才看得出差別。

## 防線的優先序(與 test_async_blocking_open.py 的結論一致)

**逾時不是主防線。** `wait_for` 只取消「等待」,底下那條執行緒還是卡在
syscall 裡、照樣佔著執行緒池的格子。所以主防線是「根本不要去碰」:
已知虛擬/裝置掛載前綴直接拒(`_VIRTUAL_MOUNT_MARKERS`)+ 白名單詞法
預檢。逾時只是次防線:讓**單一請求**快點失敗並**留下 log**,不是用來
救池子的。這一檔兩層都測。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="fs-offloop-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
# 模組層常數:一定要在 import bridge 之前設,否則 /app/v2/fs/list 直接 404。
os.environ["POCKET_FILEBROWSER_ENABLED"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import media_artifacts  # noqa: E402

#: 已知的裝置掛載前綴底下的一個路徑。家目錄底下 → 一定在白名單內,
#: 所以擋掉它的只會是掛載點那條防線,不是白名單(不然這測試是假綠)。
_DEVICE_PATH = os.path.join(
    os.path.realpath(os.path.expanduser("~")),
    "Library/Developer/CoreDevice/DeviceFS/dead-device/x.txt")

#: 注入的 hang 要**有界**:`wait_for` 取消不了底下那條執行緒,而
#: ThreadPoolExecutor 的執行緒不是 daemon —— 無界的 hang 會讓整個測試
#: 行程在 atexit join 時掛死(正是我們在測的那個病,別自己踩)。
#: 另外每個 stub 都可以用 `stop()` 提前放掉,測試結束不必乾等。
_HANG_SECONDS = 4.0

#: 注入 hang 時給的逾時。刻意比預設寬:實測在滿載的機器上,
#: `asyncio.to_thread` 光是把工作派到執行緒就可能花掉 480ms(第一次要
#: 新建 worker)。逾時若跟派工延遲同一個數量級,測試會間歇性地在
#: 「還沒開始卡就已經逾時」上紅掉。
_TEST_TIMEOUT = 1.0


class _HangingRealpath:
    """只對「指定的那一條路徑」卡住的 `os.path.realpath` 替身。

    其餘一律放行真貨 —— `_file_safe_roots()` 自己也要 realpath,全部卡住
    的話連白名單都算不出來,測到的就不是我們想測的東西。
    """

    def __init__(self, hang_for: str, real):
        self.hang_for = hang_for
        self.real = real
        self.seen: list = []
        self.hung = threading.Event()
        self.threads: list = []
        self._release = threading.Event()

    def __call__(self, path, *a, **kw):
        self.seen.append(str(path))
        if str(path) == self.hang_for:
            self.threads.append(threading.current_thread().name)
            self.hung.set()
            self._release.wait(_HANG_SECONDS)       # 有界的「死掛載」
        return self.real(path, *a, **kw)

    def stop(self):
        """放掉還卡著的那條執行緒,別讓它拖到行程結束。"""
        self._release.set()

    def touched(self, needle: str) -> bool:
        """有沒有任何一次 realpath 碰到含 `needle` 的路徑?"""
        return any(needle in s for s in self.seen)


class FsPathGateTests(unittest.TestCase):
    """端到端:三支端點的閘門順序。"""

    def setUp(self):
        from fastapi.testclient import TestClient
        self.http = TestClient(bridge.app)
        self.ok_dir = os.path.join(_TMP, "served")
        os.makedirs(self.ok_dir, exist_ok=True)
        self.ok = os.path.join(self.ok_dir, "ok.txt")
        with open(self.ok, "w") as handle:
            handle.write("visible")

    def _hdr(self):
        return {"Authorization": "Bearer " + bridge.BRIDGE_TOKEN}

    # ── (b) 主防線:已知掛載前綴,碰都不要碰 ──

    def test_virtual_mount_refused_before_any_filesystem_call(self):
        """裝置掛載點底下的路徑 → 403,而且**完全沒有**去 realpath 它。

        這是主防線。它必須擋在授權層,不是靠逾時 —— 逾時只能讓你晚 5 秒
        失敗,期間那條執行緒已經被佔走了。
        """
        real = os.path.realpath
        stub = _HangingRealpath(_DEVICE_PATH, real)
        with patch.object(os.path, "realpath", stub):
            r = self.http.get("/file", params={"path": _DEVICE_PATH},
                              headers=self._hdr())
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("FS_PATH_REFUSED", r.text)
        self.assertFalse(
            stub.touched("DeviceFS"),
            "裝置掛載路徑被拿去 realpath 了 —— 防線排在檔案系統呼叫之後,"
            f"等於沒有。實際呼叫:{[s for s in stub.seen if 'DeviceFS' in s]}")

    def test_virtual_mount_refused_on_filediff_and_fs_list_too(self):
        """三支共用同一個閘門 —— 只修 /file 等於留兩個洞。"""
        for endpoint in ("/filediff", "/app/v2/fs/list"):
            with self.subTest(endpoint=endpoint):
                real = os.path.realpath
                stub = _HangingRealpath(_DEVICE_PATH, real)
                with patch.object(os.path, "realpath", stub):
                    r = self.http.get(endpoint, params={"path": _DEVICE_PATH},
                                      headers=self._hdr())
                self.assertEqual(r.status_code, 403, r.text)
                self.assertIn("FS_PATH_REFUSED", r.text)
                self.assertFalse(stub.touched("DeviceFS"),
                                 f"{endpoint} 先碰了檔案系統才檢查")

    # ── (c) 順序:白名單在檔案系統呼叫之前 ──

    def test_out_of_root_never_touches_filesystem(self):
        """界外路徑 → 404,而且**沒有**被拿去 realpath。

        這條就是「順序反了」那個 bug 的回歸守門。注入的 realpath 對
        `/etc/passwd` 會卡 3 秒;順序正確的話根本不會呼叫到它,所以這個
        測試也順便證明「不受信任的路徑不會拖慢回應」。
        """
        outside = "/etc/passwd"
        real = os.path.realpath
        stub = _HangingRealpath(outside, real)
        with patch.object(os.path, "realpath", stub):
            r = self.http.get("/file", params={"path": outside},
                              headers=self._hdr())
        self.assertEqual(r.status_code, 404, r.text)
        self.assertFalse(
            stub.hung.is_set(),
            "界外路徑被拿去 realpath 了 —— 白名單還是排在檔案系統之後")

    def test_traversal_is_collapsed_lexically(self):
        """`../` 在詞法階段收斂；HOME 深度不是產品契約。"""
        home = os.path.abspath(os.path.expanduser("~"))
        self.assertEqual(bridge._fs_lexical("~/fixture/nested/../note.txt"),
                         os.path.join(home, "fixture", "note.txt"))
        self.assertEqual(bridge._fs_lexical("~/../fixture-peer.txt"),
                         os.path.join(os.path.dirname(home), "fixture-peer.txt"))
        self.assertEqual(bridge._fs_lexical("/tmp/a/../b"), "/tmp/b")

    # ── (e) 解析後的權威那一道 ──

    def test_symlink_into_virtual_mount_refused_after_resolve(self):
        """symlink 逃逸只有解析後才看得出來 —— 詞法預檢擋不住這種。

        `/tmp/<link>` 詞法上完全合法,解析後才落在裝置掛載點裡。沒有
        (e) 這一道的話,這就是繞過主防線的現成路子。
        """
        link = os.path.join(_TMP, "sneaky-link")
        if not os.path.islink(link):
            os.symlink(_DEVICE_PATH, link)
        r = self.http.get("/file", params={"path": link}, headers=self._hdr())
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("FS_PATH_REFUSED", r.text)

    # ── 不准把現在能用的東西弄壞 ──

    def test_happy_path_still_served(self):
        r = self.http.get("/file", params={"path": self.ok},
                          headers=self._hdr())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.text, "visible")

    def test_unresolved_root_spellings_pass_the_lexical_pregate(self):
        """`/tmp/...` 這類拼法必須繼續通 —— 詞法預檢的 symlink 陷阱。

        macOS 上 `/tmp` 是指向 `/private/tmp` 的 symlink(`/var/folders`
        → `/private/var/folders` 同理),所以**解析後**的安全根目錄是
        `/private/tmp`。詞法預檢若只拿解析後的根目錄比對,使用者傳
        `/tmp/a.png` 會在預檢就被判界外 —— 那是把現在能用的東西弄壞,
        比原本的 bug 更顯眼。

        這裡直接驗預檢的判斷,不寫檔:`/tmp` 在沙箱/CI 上不一定可寫,
        而要守的那條規則與「檔案存不存在」無關。
        """
        roots = bridge._file_safe_roots()
        lex_roots = bridge._fs_lexical_roots(
            bridge._FILE_SAFE_RAW_ROOTS, roots)
        for spelling in ("/tmp/a.png", "/var/folders/zz/x/T/a.png",
                         "/private/tmp/a.png", "~/a.png"):
            with self.subTest(spelling=spelling):
                self.assertTrue(
                    bridge._fs_path_allowed(
                        bridge._fs_lexical(spelling), lex_roots),
                    f"{spelling} 在詞法預檢就被判界外 —— 預檢太窄,"
                    "會把現在能用的路徑弄壞")
        # 反面:預檢不能寬到什麼都放過,否則 realpath 還是會被亂打。
        self.assertFalse(
            bridge._fs_path_allowed(bridge._fs_lexical("/etc/passwd"),
                                    lex_roots))
        self.assertFalse(
            bridge._fs_path_allowed(bridge._fs_lexical("/tmp-evil/a.png"),
                                    lex_roots),
            "`/tmp-evil` 不該被 `/tmp` 當成自己人(前綴比對要帶分隔符)")


@unittest.skipUnless(shutil.which("git"), "這台機器沒有 git")
class FileDiffBehaviourTests(unittest.TestCase):
    """`/filediff` 四條分支的行為守門。

    為什麼補這個:技術債 4-3 把這支的 `is_dir` 判斷收成一次、並把退回
    「當前內容」那條的同步 `open()` 下放執行緒,同時把包著它的
    `except Exception` 收窄成 `except OSError`(不然下放後的逾時 503 會被
    吞成 500)。那幾條分支原本**沒有任何行為測試** —— 只有 console-remote
    的權限閘測到它。改完沒人會發現壞掉,正是這個 repo 最怕的那種。
    """

    @classmethod
    def setUpClass(cls):
        cls.repo = tempfile.mkdtemp(prefix="fs-offloop-repo-", dir=_TMP)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_SYSTEM": "/dev/null"}

        def git(*args):
            subprocess.run(("git", "-C", cls.repo) + args, check=True,
                           env=env, capture_output=True)

        subprocess.run(("git", "init", "-q", cls.repo), check=True, env=env,
                       capture_output=True)
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        # committed + 之後被改動 → 有 pending diff
        cls.dirty = os.path.join(cls.repo, "dirty.txt")
        with open(cls.dirty, "w") as handle:
            handle.write("one\n")
        # committed 且乾淨 → 沒有 diff,應退回「當前內容」
        cls.clean = os.path.join(cls.repo, "clean.txt")
        with open(cls.clean, "w") as handle:
            handle.write("untouched\n")
        cls.binary = os.path.join(cls.repo, "blob.bin")
        with open(cls.binary, "wb") as handle:
            handle.write(b"\x00\x01\x02binary")
        git("add", "-A")
        git("commit", "-qm", "init")
        with open(cls.dirty, "w") as handle:
            handle.write("one\ntwo\n")

    def setUp(self):
        from fastapi.testclient import TestClient
        self.http = TestClient(bridge.app)

    def _get(self, path):
        return self.http.get("/filediff", params={"path": path},
                             headers={"Authorization":
                                      "Bearer " + bridge.BRIDGE_TOKEN})

    def test_pending_diff_is_returned(self):
        r = self._get(self.dirty)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["kind"], "diff")
        self.assertIn("+two", body["text"])

    def test_clean_file_falls_back_to_current_content(self):
        """沒有待定變更 → 退回全文。這條走的就是下放後的那個 read。"""
        r = self._get(self.clean)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["kind"], "content")
        self.assertEqual(body["text"], "untouched\n")

    def test_binary_is_rejected_by_nul_sniff(self):
        r = self._get(self.binary)
        self.assertEqual(r.status_code, 415, r.text)

    def test_directory_mode_lists_changed_files(self):
        r = self._get(self.repo)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["kind"], "diff")
        # `files[]` 的路徑是從 git 的 toplevel 接出來的,所以是**解析後**的
        # 拼法(`/tmp` → `/private/tmp`)。比對前先 realpath,不然這條會在
        # macOS 上假紅。
        self.assertIn(os.path.realpath(self.dirty),
                      [os.path.realpath(f["path"]) for f in body["files"]])

    def test_missing_file_is_404(self):
        r = self._get(os.path.join(self.repo, "nope.txt"))
        self.assertEqual(r.status_code, 404, r.text)


class DeadMountDoesNotFreezeLoopTests(unittest.TestCase):
    """次防線:卡住的 stat 不准凍住事件圈,而且不准靜默。

    這裡直接在事件圈上跑 `_fs_resolve_guarded`,旁邊掛一條每 10ms 跳一次
    的 ticker。「事件圈沒被凍住」= 卡住的那 N 秒內 ticker 還在跳。用
    TestClient 測不出這件事(它是同步的,看不到圈裡發生什麼)。
    """

    def _roots(self):
        roots = bridge._file_safe_roots()
        return roots, bridge._fs_lexical_roots(
            bridge._FILE_SAFE_RAW_ROOTS, roots)

    def test_dead_mount_does_not_freeze_the_event_loop(self):
        """死掛載 → 逾時 503,而且 syscall 不在事件圈那條執行緒上。

        判定方式刻意**與機器負載無關**。試過兩種會間歇紅的寫法,都不用:

        · 數旁邊一條 ticker 跳幾次 —— 同一份碼閒機 15 跳、滿載 1 跳。
        · 要求旁邊一條 coroutine 在逾時前跑完 —— 滿載時
          `asyncio.to_thread` 光派工就花掉 480ms(第一次要新建 worker),
          連 hang 都還沒開始。

        留下來的兩個事實都是結構性的:

        1. **逾時居然能到期,本身就是證據**。如果 `realpath` 同步跑在圈
           上,`wait_for` 的計時器根本沒機會跑 —— 那條路徑會卡滿
           `_HANG_SECONDS` 然後「成功」回傳,連 `BridgeError` 都不會有。
           所以「raise FS_PATH_TIMEOUT 且耗時遠小於 hang」等價於
           「圈沒被壓住」。
        2. hang 實際發生在哪條執行緒上,直接比對執行緒名。
        """
        target = os.path.join(os.path.realpath(os.path.expanduser("~")),
                              "pocket-fs-offloop-dead-mount.txt")
        roots, lex_roots = self._roots()
        stub = _HangingRealpath(target, os.path.realpath)
        self.addCleanup(stub.stop)

        async def scenario():
            started = time.monotonic()
            with self.assertRaises(bridge.BridgeError) as caught:
                await bridge._fs_resolve_guarded(
                    target, roots, lex_roots, what="unit")
            return (threading.current_thread().name,
                    time.monotonic() - started, caught.exception)

        with patch.object(os.path, "realpath", stub), \
                patch.object(bridge, "_FS_RESOLVE_TIMEOUT", _TEST_TIMEOUT):
            loop_thread, elapsed, exc = asyncio.run(scenario())

        self.assertEqual(exc.status_code, 503)
        self.assertEqual(exc.code, "FS_PATH_TIMEOUT")
        self.assertLess(
            elapsed, _HANG_SECONDS * 0.8,
            f"整段耗了 {elapsed:.2f}s,接近注入的 hang({_HANG_SECONDS}s)"
            " —— 逾時沒有生效,等於一路卡到底")
        # 派工延遲可能讓 hang 比逾時晚一點才真的開始,等一下再判。
        self.assertTrue(stub.hung.wait(_HANG_SECONDS),
                        "替身始終沒被呼叫到,這個測試什麼都沒證明")
        self.assertNotIn(
            loop_thread, stub.threads,
            f"卡住的 realpath 跑在事件圈那條執行緒({loop_thread})上 —— "
            "沒有下放 to_thread,整圈會被壓住")

    def test_offload_runs_the_syscall_off_the_loop_thread(self):
        """直接釘住「不在事件圈那條執行緒上跑」這件事。

        上面那條測的是後果(圈還活著),這條測的是機制 —— 兩個都要,
        因為後果那條在極端負載下仍可能被誤讀,機制這條不會。
        """
        seen: dict = {}

        def probe(path):
            seen["thread"] = threading.current_thread().name
            return path

        async def scenario():
            loop_thread = threading.current_thread().name
            result = await bridge._fs_offload(
                probe, "/x", what="unit", op="probe", timeout=5.0)
            return loop_thread, result

        loop_thread, result = asyncio.run(scenario())
        self.assertEqual(result, "/x")
        self.assertNotEqual(
            seen.get("thread"), loop_thread,
            "同步呼叫跑在事件圈那條執行緒上 —— to_thread 沒生效")

    def test_timeout_is_not_swallowed_silently(self):
        """逾時要有**明確錯誤 + log**。

        這個 repo 最大的病原是靜默失敗:回 200 空內容、或把逾時吞成
        「檔案不存在」,都會讓下一個人從頭查一遍。
        """
        target = os.path.join(os.path.realpath(os.path.expanduser("~")),
                              "pocket-fs-offloop-silent.txt")
        roots, lex_roots = self._roots()
        stub = _HangingRealpath(target, os.path.realpath)
        self.addCleanup(stub.stop)
        events: list = []

        async def scenario():
            with self.assertRaises(bridge.BridgeError) as caught:
                await bridge._fs_resolve_guarded(
                    target, roots, lex_roots, what="unit")
            return caught.exception

        with patch.object(os.path, "realpath", stub), \
                patch.object(bridge, "_FS_RESOLVE_TIMEOUT", _TEST_TIMEOUT), \
                patch.object(bridge, "_log_event",
                             lambda event, **f: events.append((event, f))):
            exc = asyncio.run(scenario())

        self.assertEqual(exc.code, "FS_PATH_TIMEOUT")
        self.assertIn("fs_path_timeout", [e for e, _ in events],
                      f"逾時沒留下任何 log —— 靜默失敗。實際:{events}")
        logged = dict(next(f for e, f in events if e == "fs_path_timeout"))
        self.assertEqual(logged.get("op"), "realpath")
        self.assertEqual(logged.get("endpoint"), "unit")

    def test_virtual_mount_refusal_is_logged(self):
        """被拒也要留痕 —— 不然「app 顯示不出來」沒人查得到原因。"""
        roots, lex_roots = self._roots()
        events: list = []

        async def scenario():
            with self.assertRaises(bridge.BridgeError) as caught:
                await bridge._fs_resolve_guarded(
                    _DEVICE_PATH, roots, lex_roots, what="unit")
            return caught.exception

        with patch.object(bridge, "_log_event",
                          lambda event, **f: events.append((event, f))):
            exc = asyncio.run(scenario())

        self.assertEqual(exc.status_code, 403)
        self.assertEqual(exc.code, "FS_PATH_REFUSED")
        self.assertIn("fs_path_virtual_mount_refused", [e for e, _ in events],
                      f"掛載點拒絕沒留 log。實際:{events}")

    def test_workdir_resolution_is_guarded_too(self):
        """Session 工作目錄也走同一道閘門。

        workdir 不是使用者直接給的(來自 session 設定),但「誰給的」決定
        要不要做授權判斷,**不決定它會不會卡住** —— 指到離線網路磁碟或
        裝置掛載點一樣會把事件圈壓住。`/app/v2/sessions/{id}/diff`、
        `/changes`、`/ccsessions/{name}/diff` 都吃它。
        """
        device_dir = os.path.dirname(_DEVICE_PATH)
        stub = _HangingRealpath(device_dir, os.path.realpath)
        self.addCleanup(stub.stop)

        async def scenario():
            with self.assertRaises(bridge.BridgeError) as caught:
                await bridge._fs_resolve_workdir(device_dir, what="unit")
            return caught.exception

        with patch.object(os.path, "realpath", stub):
            exc = asyncio.run(scenario())

        self.assertEqual(exc.status_code, 403)
        self.assertEqual(exc.code, "FS_PATH_REFUSED")
        self.assertFalse(
            stub.touched("DeviceFS"),
            "workdir 是裝置掛載點時還是先被 realpath 了 —— "
            f"實際呼叫:{[s for s in stub.seen if 'DeviceFS' in s]}")

    def test_marker_source_is_shared_with_media_store(self):
        """掛載前綴只能有**一份**真相。

        複製一份到 bridge.py 的話,兩邊遲早分岔 —— 而這是安全/存活防線,
        分岔的代價是再卡死一次 17.5 小時。
        """
        self.assertTrue(media_artifacts._VIRTUAL_MOUNT_MARKERS)
        self.assertTrue(media_artifacts._is_virtual_mount(_DEVICE_PATH))
        # bridge 端不准自己另立一份前綴表。
        self.assertFalse(hasattr(bridge, "_VIRTUAL_MOUNT_MARKERS"))


if __name__ == "__main__":
    unittest.main()
