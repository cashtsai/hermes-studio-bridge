"""`async def` 裡的同步阻塞 I/O 只准變少,不准變多 —— `open()` 與 sqlite 各一條棘輪。

## 為什麼要這條守門(2026-11-20 事故)

bridge 卡死 17.5 小時。`sample` 顯示 **20 條 uvloop 檔案 I/O 執行緒 100%
全部停在 `open()` 這個 syscall**,池子耗盡 → 任何要碰檔案的端點永遠排不進
隊伍;而不碰檔案的路由(例如比對不到的路由回 404)照樣 3 毫秒回應。
行程活著、launchd 正常、CPU 1.4%、`S` 睡眠 —— **所有存活指標都說健康**,
所以是機主用「指令送不進去」發現的,不是監控。

## 為什麼是棘輪,不是「全部包逾時」

想過把每一處都改成 `wait_for(to_thread(open…))`。**光靠它沒用**:`wait_for`
只取消「等待」,底下那條執行緒還是卡在 syscall 裡、照樣佔著池子的格子。
逾時能讓單一請求快點失敗,擋不住池子被榨乾。

真正有效的是三件,這一檔管第三件:

  1. **不要去碰會卡住的路徑** —— `media_artifacts` 已擋掉虛擬/裝置掛載
     (`_VIRTUAL_MOUNT_MARKERS`;家目錄底下的 `CoreDevice/DeviceFS` 是
     fskit 掛載點,裝置一拔 `open()` 就永遠回不來)。
  2. **踩過一次就別再踩** —— 2026-12-07 補的 `io_guard`(技術債 4-4):
     按路徑前綴的斷路器 + 期限 + 檔案 I/O 獨立池。逾時在那裡的作用不是
     「救這個請求」,是**當斷路器的眼睛** —— 同前綴連續失敗 N 次就在
     cooldown 內 0 成本拒絕,死掛載的代價因此封頂在固定幾條執行緒,而
     不是每個新請求再吃一條。獨立池則讓那幾條洩漏的執行緒不會連帶把
     sqlite 的 64 格餓死。證明在 `tests/test_io_guard.py`。
  3. **不要再長出新的** —— 就是這一檔。現有的 22 處是已知的債,凍結;
     再加就要先說明為什麼。

  第 2 件**不是**第 3 件的替代品:斷路器只保護走得到 `io_guard` 的呼叫,
  `async def` 體內一個裸 `open()` 照樣能把整條事件圈凍住。

## 加新的一處該怎麼辦

先問自己:這個路徑有沒有可能落在網路磁碟、使用者空間檔案系統、或是
agent 餵進來的任意位置?會的話**不要用同步 open**。真的只是固定的本機
小檔(console 資產、設定檔),把數字 +1 並在這裡寫一行理由。

## 第二條棘輪:`async def` 裡的同步 sqlite(2026-12-06 加)

同一種病的另一半,病徵不同。sqlite 的連線都開 `timeout=30`,所以**一個
慢 writer 就是把事件圈凍 30 秒** —— 不是池子耗盡,是整條迴圈停住:
所有端點、所有 SSE、看門狗探活,一起停。64 條執行緒池救不了,因為
同步呼叫根本沒進池。

為什麼要**另外**一條規則、不能靠上面那條:PR #167 當時只掃「`async def`
體內直接 `sqlite3.connect`」,掃完歸零就以為收完了。但真正的大宗是
**間接**的 —— helper 自己開連線(`_approval_get_row`、`_delegation_rows`、
`_devices`…),從 async 體裡直接呼叫它一樣凍 30 秒。重掃出 104 處,
2026-12-06 全數下放 `asyncio.to_thread`,只留 1 處刻意的例外。

所以這一條認的是「async 體內直接呼叫一個自己開 sqlite 連線的同步函式」,
而不只是裸 `sqlite3.connect`。`await asyncio.to_thread(helper, …)` 不算
(那正是我們要的寫法)。

## sqlite 那條要加新的一處該怎麼辦

**先別加。** 預設答案是 `await asyncio.to_thread(helper, …)` —— helper
本來就自己開連線、自己在 `finally` 關,包起來不會拆掉任何交易。
正當的例外只有兩類,都要把 SQLITE_BASELINE +1 並在**碼內**寫下理由:

1. ~~**包在同步鎖(`threading.Lock`)區塊內**~~ —— **這條 2026-12-07 作廢。**
   它不是正當例外,是「還沒想到正解」。正解是把**整個臨界區(含取鎖)**
   抽成同步 helper,再 `await asyncio.to_thread(helper, …)`:鎖只在工作
   執行緒裡被持有、事件圈空著、臨界區內一行 await 都沒有,所以也不會有
   「持鎖讓出事件圈」的死鎖。`_PAIR_LOCK` 那五處已照這個做法還完
   (`_pair_revoke_locked`、`_line_tokens_drop_stale`、
   `_line_token_activate_locked`、`_console_logout_revoke_locked`、
   `_device_token_forget_locked`),所以 SQLITE_BASELINE 2→1。
   再遇到同一型,不准 +1,照抽 helper。
2. **取消路徑上的收尾寫入 fallback**:`except asyncio.CancelledError:` /
   `finally:` 裡的 await 會被再次打斷(關機、重複 cancel),一打斷就
   `raise` 出去 → 那筆寫入整段跳過。原本是同步、「一定寫到」是結構性
   保證的地方,正路照走 to_thread,只在取消那條分支留一句同步呼叫。
   (2026-12-06 加:`_stream_agent` 的 `_subsession_persist` 就是這類 ——
   它是 resume target 唯一的落盤點。)
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "bridge.py")

#: 2026-11-20 凍結。**只准往下調。**
#: 當時的分布:8 處固定路徑(console 資產 / CLIENT_LOG / 診斷目錄),
#: 15 處路徑可變(session 逐字稿、provider 輸入、上傳)。
#: 2026-12-05 還掉一處:cc_session_stream 的 transcript 整檔同步讀改走
#: to_thread 讀尾(技術債 4-2)→ 23 降 22。
#: 2026-12-07 還掉一處:`/filediff` 退回「當前內容」那條的 `open(p,"rb")`
#: 改走 `_fs_offload`(技術債 4-3)→ 22 降 21。那一處吃的是**使用者給的
#: 任意路徑**,屬於上面分類裡「路徑可變」那 15 處中最糟的一種。
#: 2026-12-22(P6 刪碼刀)還掉一處:tmux CC 列表那一整層(`_cc_row_build` /
#: `_cc_sessions`)隨 tmux 後端一起刪除 → 21 降 20。這筆是**刪碼還的債**,
#: 不是改寫 —— 沒有新的非阻塞寫法要維護。
#: 2026-12-22(P6-B5)再還一處:tmux CC 卡片管線(`_cc_card_seed` 讀 jsonl
#: 尾端那一處整檔同步讀)隨管線一起刪除 → 20 降 19。同樣是刪碼還的債。
#: 2026-12-22(P6-B6/B7)再還兩處:pane 擷取/狀態那層(`_cc_status_core`、
#: `_cc_scan_jsonl`、`_cc_pending_ask` 等)整組刪除 → 19 降 17。
#: ⚠️ 同一刀**刻意不還**的:`_cc_context_usage_cached` / `_cc_cum_usage_cached`
#: / `_cc_last_activity` 這三支 transcript 讀取器留著,而且 P6 把它們接上了
#: cc2 的列與 status(`_cc_usage_for_transcript`)—— 不留就是把 context/花費
#: 儀表連同 tmux 一起弄丟(功能對等紅線)。
#: 照實記一筆**這個棘輪照設計看不到的殘留**:那三支是同步函式,`open()` 寫在
#: 同步的 def 裡,而這支檢查器明文只數 `async def` 內的裸 `open()`(見
#: `_blocking_opens` 的註解),所以它們從來就不在這個計數裡 —— 不是「還掉了」。
#: 它們由 `/ccsessions`(async)經兩層同步呼叫到達,實際仍在事件迴圈上讀檔;
#: 減傷的是三支都有 mtime 快取(檔案沒動就零讀取)。要徹底還這筆債,得把
#: `_cc2_rows_for_cc_list` 整支移到 `to_thread`,那是另一個題目。
BASELINE = 17

#: 2026-12-06 凍結,2026-12-07 收到 1。**只准往下調。** 剩下的一處:
#: 1. `_stream_agent` 的 `_subsession_persist`,只在
#:    `except asyncio.CancelledError:` 分支裡同步呼叫(正路照走 to_thread)
#:    —— 取消時 await 會被再次打斷,而這是 resume target 唯一的落盤點,
#:    「一定寫到」本來是結構性保證,不能因為下放而降級成「可能不寫」。
#: 理由同時寫在 bridge.py 該處的碼內註解。
#:
#: 2→1(2026-12-07):`pair_revoke` 的 `_account_device_revoke` 原本以
#: 「包在 `with _PAIR_LOCK:` 裡,await 會死鎖」入帳。真正的解是把整個臨界
#: 區(含取鎖)抽成 `_pair_revoke_locked` 再 `to_thread` —— 鎖只在工作
#: 執行緒裡被持有,臨界區內沒有任何 await,死鎖的前提根本不成立。
SQLITE_BASELINE = 1


def _blocking_opens(path: str) -> list[tuple[int, str]]:
    """`async def` 內**直接**呼叫 `open()` 的位置。

    只認裸 `open(...)` —— `await to_thread(open, …)`、`anyio.open_file()`
    之類不算,那些正是我們希望別人改過去的寫法。
    """
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    found: list[tuple[int, str]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.fn = None

        def visit_AsyncFunctionDef(self, node):
            prev, self.fn = self.fn, node.name
            self.generic_visit(node)
            self.fn = prev

        def visit_FunctionDef(self, node):
            # 同步函式裡的 open 不在範圍內(它本來就不該跑在事件迴圈上,
            # 那是另一個問題),巢狀的同步 def 也要把狀態清掉。
            prev, self.fn = self.fn, None
            self.generic_visit(node)
            self.fn = prev

        def visit_Call(self, node):
            if self.fn and getattr(node.func, "id", None) == "open":
                found.append((node.lineno, self.fn))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _own_body_calls(node: ast.AST) -> list[tuple[str, ast.Call]]:
    """這個函式**自己**體內呼叫的名字(不下鑽巢狀 def / lambda)。

    巢狀的 def/lambda 不算,因為那些是「之後才跑」的碼 —— 典型就是
    `await asyncio.to_thread(lambda: _foo())`,那正是我們要的寫法。
    comprehension 與 f-string **算**:它們就地求值,躲在裡面一樣會凍。
    """
    out: list[tuple[str, ast.Call]] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            pass

        def visit_AsyncFunctionDef(self, node):
            pass

        def visit_Lambda(self, node):
            pass

        def visit_Call(self, node):
            name = getattr(node.func, "id", None)
            if name is None:
                attr = getattr(node.func, "attr", None)
                val = getattr(getattr(node.func, "value", None), "id", None)
                name = f"{val}.{attr}" if (attr and val) else None
            if name:
                out.append((name, node))
            self.generic_visit(node)

    for stmt in node.body:
        Visitor().visit(stmt)
    return out


#: 開連線的原語。`_conn()` 是本檔自家的 helper,`sqlite3.connect` 是裸用。
_DB_PRIMITIVES = frozenset({"_conn", "sqlite3.connect"})


def _blocking_sqlite(path: str) -> list[tuple[int, str, str]]:
    """`async def` 體內直接碰 sqlite 的位置 → (行號, async 函式, 被叫的名字)。

    認兩種:直接開連線,以及**呼叫一個自己開連線的同步函式**。後者才是
    2026-12-06 掃出 104 處的那一大宗 —— #167 只掃前者,所以掃完歸零卻
    什麼都沒修完。`await asyncio.to_thread(helper, …)` 不算(helper 在那裡
    是當引數傳的 Name,不是 Call)。
    """
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())

    sync_defs: dict[str, list[ast.FunctionDef]] = {}

    class Collect(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            sync_defs.setdefault(node.name, []).append(node)
            self.generic_visit(node)

    Collect().visit(tree)

    # 只看一層:函式**自己**的體內開連線。刻意不做遞移閉包 —— 閉包會把
    # `_check_auth` 這種「深處某條分支才碰 DB」的東西全部拉進來(實測 424
    # 處),噪音大到棘輪沒人看得懂,反而會被整條停用。
    db_helpers = {
        name for name, nodes in sync_defs.items()
        if any(call_name in _DB_PRIMITIVES
               for node in nodes
               for call_name, _ in _own_body_calls(node))
    }

    found: list[tuple[int, str, str]] = []

    class Visitor(ast.NodeVisitor):
        def visit_AsyncFunctionDef(self, node):
            for name, call in _own_body_calls(node):
                if name in db_helpers or name in _DB_PRIMITIVES:
                    found.append((call.lineno, node.name, name))
            self.generic_visit(node)

    Visitor().visit(tree)
    found.sort()
    return found


class AsyncBlockingOpenRatchetTests(unittest.TestCase):

    def test_count_never_grows(self):
        hits = _blocking_opens(SRC)
        self.assertLessEqual(
            len(hits), BASELINE,
            "async def 裡的同步 open() 變多了。\n"
            "2026-11-20 的事故就是 20 條檔案 I/O 執行緒全部卡在 open() ——\n"
            "新增的位置:\n  "
            + "\n  ".join(f"bridge.py:{ln} 在 {fn}()"
                          for ln, fn in hits[BASELINE:])
            + "\n先確認那個路徑不可能落在網路磁碟/使用者空間檔案系統/"
              "agent 餵進來的任意位置;真的只是固定本機小檔,"
              "再把 BASELINE 調高並在此寫下理由。")

    def test_baseline_is_not_stale(self):
        """債還完了就要把數字調下來,否則棘輪會鬆掉。

        這條是守門自己的守門:如果有人把一半的 open 改成非阻塞寫法卻沒有
        調降 BASELINE,棘輪就等於留了一堆空額,之後新增的債會偷偷溜進來。
        """
        hits = _blocking_opens(SRC)
        self.assertGreaterEqual(
            len(hits), BASELINE,
            f"實際只剩 {len(hits)} 處,低於 BASELINE={BASELINE} —— "
            f"請把 BASELINE 調成 {len(hits)}(棘輪只准往前轉)")

    def test_sqlite_count_never_grows(self):
        """`async def` 體內直接碰 sqlite:只准變少。

        連線一律 `timeout=30` → 一個慢 writer 把整條事件圈凍 30 秒,
        所有端點 + 所有 SSE + 看門狗探活一起停(「bridge 塞住不是掛掉」
        整個家族的根)。正解固定是 `await asyncio.to_thread(helper, …)`。
        """
        hits = _blocking_sqlite(SRC)
        self.assertLessEqual(
            len(hits), SQLITE_BASELINE,
            "async def 裡直接碰 sqlite 的地方變多了。\n"
            "新增的位置:\n  "
            + "\n  ".join(f"bridge.py:{ln} 在 {fn}() 呼叫 {helper}()"
                          for ln, fn, helper in hits[SQLITE_BASELINE:])
            + "\n改成 `await asyncio.to_thread(" + "helper, …)` ——"
              " helper 本來就自己開連線、自己在 finally 關,包起來不會拆掉"
              "任何交易。\n真的不能下放(唯一正當理由:包在 threading.Lock"
              " 區塊內,await 會死鎖),把 SQLITE_BASELINE +1 並在碼內"
              "寫下理由。")

    def test_sqlite_baseline_is_not_stale(self):
        """同 `test_baseline_is_not_stale`:債還完了就要把數字調下來。

        留空額 = 棘輪鬆掉,下一處新債會安靜地溜進來。2026-12-06 把 104
        處收到只剩 1 處,就是靠這條逼著把數字一起調。
        """
        hits = _blocking_sqlite(SRC)
        self.assertGreaterEqual(
            len(hits), SQLITE_BASELINE,
            f"實際只剩 {len(hits)} 處,低於 SQLITE_BASELINE="
            f"{SQLITE_BASELINE} —— 請把 SQLITE_BASELINE 調成 {len(hits)}"
            "(棘輪只准往前轉)")

    def test_sqlite_detector_actually_detects(self):
        """偵測器自己的守門 —— 不然棘輪可能是「永遠 0 處」的假綠。

        2026-12-06 的教訓:#167 的掃描只認裸 `sqlite3.connect`,全檔歸零
        所以當時以為收完了,實際還有 104 處走 helper 的間接路徑。偵測器
        若悄悄失效(例如 `_own_body_calls` 改壞),上面兩條會變成兩句
        廢話。這裡用合成碼確認它抓得到間接呼叫、且不誤判 to_thread。
        """
        import tempfile
        src = (
            "import sqlite3\n"
            "def _helper():\n"
            "    con = sqlite3.connect('x')\n"
            "    con.close()\n"
            "async def bad():\n"
            "    _helper()\n"
            "async def good():\n"
            "    await asyncio.to_thread(_helper)\n"
            "async def bad_in_comprehension():\n"
            "    return [r for r in _helper()]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "synthetic.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(src)
            hits = _blocking_sqlite(path)
        self.assertEqual([fn for _ln, fn, _h in hits],
                         ["bad", "bad_in_comprehension"],
                         f"偵測器抓錯了:{hits}")

    def test_pair_lock_never_wraps_io_on_the_event_loop(self):
        """`async def` 裡的 `with _PAIR_LOCK:` 不准包住落檔/DB(2026-12-07)。

        `_PAIR_LOCK` 刻意留成 `threading.Lock`(它有八個同步取用者,其中
        `_check_auth` 有兩百多個呼叫點,換 asyncio.Lock 等於重寫整個認證面
        —— 理由寫在 bridge.py 宣告處)。它真正的病是「在事件圈上持著它做
        阻塞 I/O」:`_save_device_tokens()` 要落檔+chmod、
        `_account_device_revoke()` 是 sqlite,兩者都會把整圈停住。

        正解是把**整個臨界區(含取鎖)**抽成同步 helper 再 `to_thread`。
        這條守門盯的就是「別又把它搬回事件圈上」—— 只讀記憶體 dict 的短
        臨界區不在範圍內(那是微秒級的 GIL 內操作,下放只會更貴)。
        """
        with open(SRC, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        blocking = ("_save_device_tokens", "_account_device_revoke",
                    "_account_device_put", "_account_device_for_token")
        offenders: list[tuple[int, str, str]] = []

        class Visitor(ast.NodeVisitor):
            def __init__(self):
                self.fn = None

            def visit_AsyncFunctionDef(self, node):
                prev, self.fn = self.fn, node.name
                self.generic_visit(node)
                self.fn = prev

            def visit_FunctionDef(self, node):
                prev, self.fn = self.fn, None   # 同步 helper 本來就是解法
                self.generic_visit(node)
                self.fn = prev

            def visit_With(self, node):
                guards = any("_PAIR_LOCK" in ast.unparse(item.context_expr)
                             for item in node.items)
                if self.fn and guards:
                    for sub in ast.walk(node):
                        if not isinstance(sub, ast.Call):
                            continue
                        name = getattr(sub.func, "id", None)
                        if name in blocking:
                            offenders.append((sub.lineno, self.fn, name))
                self.generic_visit(node)

        Visitor().visit(tree)
        self.assertEqual(
            offenders, [],
            "`async def` 裡又出現「持 _PAIR_LOCK 做阻塞 I/O」:\n  "
            + "\n  ".join(f"bridge.py:{ln} 在 {fn}() 呼叫 {call}()"
                          for ln, fn, call in offenders)
            + "\n把整個臨界區(含 `with _PAIR_LOCK:`)抽成同步 helper,"
              "再 `await asyncio.to_thread(helper, …)`。")

    def test_media_store_never_opens_virtual_mounts(self):
        """同一場事故的另一半防線,放在這裡一起看守。

        `media_artifacts` 的允許範圍含整個家目錄,而家目錄底下有
        `CoreDevice/DeviceFS`(fskit 裝置掛載點)。那條守門若被拿掉,
        逐字稿裡出現一個裝置路徑就足以讓整台 bridge 再停擺一次。
        """
        import media_artifacts
        self.assertTrue(media_artifacts._VIRTUAL_MOUNT_MARKERS)
        self.assertTrue(media_artifacts._is_virtual_mount(
            os.path.expanduser(
                "~/Library/Developer/CoreDevice/DeviceFS/d/x.mp4")))
        self.assertFalse(media_artifacts._is_virtual_mount(
            os.path.expanduser("~/apps/project/out.pdf")))


if __name__ == "__main__":
    unittest.main()
