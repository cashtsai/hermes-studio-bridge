"""檔案 I/O 的**期限 + 按路徑前綴的斷路器 + 獨立執行緒池**(技術債 4-4)。

## 為什麼不是「加個 timeout 就收工」

2026-11-20 的 17.5 小時假死、2026-12-04 watchdog 連開四槍,都是同一個病:
檔案 I/O 執行緒全部停在 `open()` / `stat()` 這個 syscall 上。行程活著、
`/healthz` 3 毫秒回話、CPU 1.4%,**所有存活指標都說健康**。

`asyncio.wait_for` 救不了它。`wait_for` 只取消「等待的那一端」——底下那條
執行緒還是卡在 syscall 裡,`ThreadPoolExecutor` 沒有任何辦法把它收回來
(POSIX 層就沒有「中止一條正在 syscall 的執行緒」這種東西)。所以逾時換到的
只有「**這一個**請求快點失敗」;同一個死掛載會被下一個請求再踩一次,執行緒
一條一條被吃掉,最後照樣全線耗盡。逾時是止痛藥,不是治療。

真正阻止全線耗盡的是這三件,本模組做的就是這三件:

1. **斷路器(breaker)**:同一個路徑前綴連續失敗 N 次,就在 cooldown 內
   **直接拒絕、連 syscall 都不發**。死掛載只能吃掉固定幾條執行緒,之後
   每次都是 0 成本的拒絕。冷卻期滿放一顆探針(half-open)試水溫:成功就
   關閉、失敗就延長(指數,有上限)—— 所以掛載修好之後會自己復原,不必
   重啟服務。
2. **獨立執行緒池**:見下面「為什麼要自己的池」。
3. **期限(deadline)**:讓單一請求有限時間內失敗,並且**產生斷路器要的
   那個失敗訊號**。逾時本身的價值在這裡——它是斷路器的眼睛。

## 為什麼要自己的池(2026-12-07 的結論)

12-06 把 104 處同步 sqlite 搬進 `asyncio.to_thread`,預設池(啟動時加寬到
64 格,見 `bridge.py` 的 `_widen_io_threadpool`)現在同時承載兩種工作:

  · **sqlite**:會 park 最多 30 秒(`busy_timeout`),但**一定會回來**。
  · **檔案 I/O**:路徑是 agent 餵進來的任意位置,可能落在使用者空間檔案
    系統(fskit / CoreDevice / 網路磁碟),`open()` 可能**永遠回不來**。

這兩種放同一個池 = 第二種的永久洩漏會一格一格吃掉第一種的額度。一個死掛載
最後會把 sqlite 一起餓死,而 sqlite 是每個端點的必經之路。所以檔案 I/O 走
自己的池(預設 32 格 + 32 個排隊額度):

  · 死掛載的爆炸半徑**封頂在池的格數**,sqlite 的 64 格一格都不會少。
  · 池 + 排隊額度都滿了就**立刻拒絕**(`IOPoolSaturated`),不讓隊伍無限長
    ——那只是把失敗延後到逾時,期間照樣沒人能用。
  · 格數不是吞吐量參數,是「願意輸給死掛載的執行緒上限」。不過也不能設太
    小:手機一屏十張圖就是十個併發的 `/file`,誤拒的症狀(圖載不出來)跟
    真故障長得一樣。因為兩個池是分開的,把這個數字放大對 sqlite **零代價**。

池大小、期限、斷路器門檻都有 env 把手(見下面的常數),出事可以不改碼調整。

## 這個模組刻意不做的事

**不**攔截所有檔案 I/O。固定路徑的小檔(console 資產、設定檔)沒有這個風險,
包起來只是增加間接層。這裡治的是「路徑由 agent / 使用者決定」那一類。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import os
import threading
import time

# ── env 把手 ─────────────────────────────────────────────────────────────
#: 單一檔案 I/O 操作的期限(秒)。正常是毫秒級;20 秒是「慢磁碟也該回來了」。
DEADLINE_SECONDS = max(1.0, float(os.environ.get("POCKET_IO_DEADLINE", "20") or 20))
#: 整批(payload / 卡片全掃)的期限。扇出大,給比單檔寬的額度。
BATCH_DEADLINE_SECONDS = max(
    DEADLINE_SECONDS,
    float(os.environ.get("POCKET_IO_BATCH_DEADLINE", "90") or 90),
)
#: 以 sqlite 為主的操作的期限。**必須大於** sqlite 的 `busy_timeout`(30 秒),
#: 否則期限會先開槍,把「正常的鎖競爭」誤報成故障。
SQLITE_DEADLINE_SECONDS = max(
    35.0, float(os.environ.get("POCKET_IO_SQLITE_DEADLINE", "45") or 45)
)
#: 同前綴連續失敗幾次就跳閘。
BREAKER_FAILURES = max(1, int(os.environ.get("POCKET_IO_BREAKER_FAILURES", "3") or 3))
#: 失敗計數的滑動視窗(秒)—— 超過這麼久的舊失敗不算。
BREAKER_WINDOW = max(1.0, float(os.environ.get("POCKET_IO_BREAKER_WINDOW", "600") or 600))
#: 跳閘後的初始冷卻(秒)。每次探針又失敗就加倍,上限 `BREAKER_COOLDOWN_MAX`。
BREAKER_COOLDOWN = max(1.0, float(os.environ.get("POCKET_IO_BREAKER_COOLDOWN", "120") or 120))
BREAKER_COOLDOWN_MAX = max(
    BREAKER_COOLDOWN,
    float(os.environ.get("POCKET_IO_BREAKER_COOLDOWN_MAX", "1800") or 1800),
)
#: 同步 syscall 慢到這個秒數就當一次失敗(它回來了,但顯然不健康)。
SLOW_SYSCALL_SECONDS = max(
    0.05, float(os.environ.get("POCKET_IO_SLOW_SYSCALL", "5") or 5)
)
#: 檔案 I/O 專用池的格數 = **願意輸給死掛載的執行緒上限**,不是吞吐量參數。
#:
#: 32 的理由:這個池跟 sqlite 的 64 格是**分開的**,所以把它開大對 sqlite
#: 完全沒有代價 —— 唯一的成本是執行緒本身。開大的好處是不要誤拒正常流量:
#: 手機一屏十張圖就是十個併發的 `/file`,再加上每筆 agent 事件的 payload
#: 擷取,16 格在忙的時候會擦到邊,而擦到邊的症狀(圖載不出來)跟真故障
#: 長得一樣。32 是「容得下正常尖峰,又還是一個封頂」。
POOL_WORKERS = max(2, int(os.environ.get("POCKET_IO_POOL_WORKERS", "32") or 32))
#: 池滿之後還願意讓多少個「排隊」(= 已送進池、還沒輪到執行緒)。
#:
#: 為什麼要留 slack 而不是一滿就拒:池子滿不一定是壞掉,也可能只是尖峰。
#: 排隊的那些有期限兜著,壞掉的話它們會逾時失敗,而且**不會**吃掉執行緒
#: (根本還沒開始跑),逾時後格子就還回來。超過 slack 才是真的不對勁 ——
#: 那時候立刻拒絕,不要讓隊伍無限長。
QUEUE_SLACK = max(0, int(os.environ.get("POCKET_IO_QUEUE_SLACK", "32") or 32))
#: 一條路徑往上記幾層祖先前綴(記憶體上限,也避免把整棵樹都當 key)。
MAX_PREFIX_DEPTH = 6
#: 失敗簿的條數上限(防止被亂路徑灌爆記憶體)。
MAX_TRACKED_KEYS = 4096
#: 每個前綴記幾個「不同的失敗路徑」。判斷只用到「有沒有 ≥2 個」,所以 8 夠。
_MAX_DISTINCT_PATHS = 8


class GuardedIOError(TimeoutError):
    """本模組主動讓檔案 I/O 失敗時的基底。

    刻意繼承 `TimeoutError`(= `OSError` 的子類):媒體庫一路上都有
    `except OSError:` 的既有分支,繼承讓**沒有特別處理的呼叫端自動降級成
    「這個檔讀不到」**,而不是炸出一個誰也沒接的新例外型別。
    """


class IOCircuitOpen(GuardedIOError):
    """斷路器開著 —— 這個前綴在冷卻中,連 syscall 都不發。"""


class IODeadlineExceeded(GuardedIOError):
    """操作超過期限(底下那條執行緒**可能永遠不會回來**)。"""


class IOPoolSaturated(GuardedIOError):
    """檔案 I/O 池滿了 —— 立刻拒絕,不排隊。"""


# ── log 注入(照 acp_client.configure 同款,避免循環 import)─────────────
_LOG = None
#: log 自己炸掉的次數。計數而不是 `except: pass` —— 靜默失敗是本 repo 的
#: 頭號病原,連「留痕的管道壞了」都要留得下痕(`stats()` 會把它吐出來)。
_LOG_DROPPED = 0


def configure(log=None) -> None:
    global _LOG
    _LOG = log


def _log(event: str, **fields) -> None:
    global _LOG_DROPPED
    if _LOG is None:
        return
    try:
        _LOG(event, **fields)
    except Exception:  # noqa: BLE001 — log 不准反過來弄壞 I/O 路徑
        _LOG_DROPPED += 1


# ── 不准跳閘的前綴 ───────────────────────────────────────────────────────
def _untrippable() -> frozenset[str]:
    """跳了等於把整台機器的檔案 I/O 關掉的前綴 —— 永遠不准當跳閘單位。

    `media_artifacts._too_broad_roots()` 是同一個精神(那裡管「不准當附件
    根目錄」),但兩邊的清單不一樣:這裡**還要**把 `/tmp`、`/private/tmp`、
    `/var/folders` 加進來。那三個是 agent 產出物的慣常落腳處,也就是**正常
    流量最密集**的地方;讓它們可跳閘,一次誤判就是整個附件功能停擺。
    """
    out = {"", "/"}
    # `/Volumes` 必須在列:它是 macOS 所有外接/網路磁碟的**共同父層**。
    # 單一死掛載必然以 ≥2 條不同路徑失敗 —— 不豁免的話 `/Volumes` 整個
    # 跳閘,健康的外接磁碟全被連坐。豁免後,跳閘單位自然落在
    # `/Volumes/<某顆磁碟>`,壞的封自己,好的照常走。
    for raw in ("~", "/Users", "/home", "/var", "/private", "/etc", "/opt",
                "/usr", "/tmp", "/private/tmp", "/var/folders",
                "/private/var/folders", "/Volumes"):
        try:
            out.add(os.path.realpath(os.path.expanduser(raw)))
        except OSError:
            continue
        out.add(os.path.expanduser(raw))
    return frozenset(out)


_UNTRIPPABLE = _untrippable()


def prefix_keys(path: str) -> list[str]:
    """`path` 的跳閘單位,由細到粗:自己,然後逐層祖先目錄。

    不做 `realpath`(那本身就是 syscall,而且在死掛載上一樣會卡)——
    純字串處理,0 成本。呼叫端餵進來的通常已經是 realpath 過的路徑。

    ⚠️ **碰到不准跳閘的前綴就停,不是跳過它繼續往上爬。**「不准跳閘」的
    理由永遠是「這個前綴太廣」,而祖先只會**更廣** —— 所以不可跳閘這個性質
    對上層是單調的,爬上去必定也不該跳。

    原本寫成「跳過不記、繼續往上」,豁免清單就會被它自己的上一層繞過:
    `/private/tmp` 跟 `/private/var/folders` 都在清單裡,但它們的父層
    `/private` 不在 —— macOS 上真實路徑的 key 鏈一路走到 `/private`,於是
    **整個 `/private` 變成一個可跳閘單位**。後果:兩個壞掉的暫存檔路徑就能
    讓 `/private` 底下所有存取被 0 成本拒絕 —— 系統暫存與測試隔離目錄都在
    裡面。被繞過的白名單比沒有白名單更糟,因為它讓人以為有保護。
    (2026-12-07 驗收實測抓到。)
    """
    raw = str(path or "")
    if not raw.startswith("/"):
        return []
    keys: list[str] = []
    cur = os.path.normpath(raw)
    while cur and cur != "/" and len(keys) < MAX_PREFIX_DEPTH:
        if cur in _UNTRIPPABLE:
            break
        keys.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return keys


class _Entry:
    __slots__ = ("fails", "paths", "opened_at", "cooldown", "probe_at", "last",
                 "rejected")

    def __init__(self):
        self.fails: list[float] = []      # 視窗內的失敗時戳
        self.paths: set[str] = set()      # 視窗內失敗過的「不同路徑」
        self.opened_at = 0.0              # 跳閘時間(0 = 沒跳)
        self.cooldown = BREAKER_COOLDOWN
        self.probe_at = 0.0               # 已放出的探針的發出時間
        self.last = 0.0                   # 最後一次被碰到(LRU 用)
        #: 這個前綴拒掉幾次。同步呼叫端(卡片掃描、TG 附件)每次掃都會被拒,
        #: 逐次留 log 會把事件流洗掉 —— 所以只在狀態轉換時留 log,用這個計數
        #: 讓「它悄悄擋掉多少」在 `/health` 上看得見(不計數就是靜默抑制)。
        self.rejected = 0


class PrefixBreaker:
    """按路徑前綴的斷路器。**執行緒安全**(worker thread 與事件圈都會用)。

    ## 跳閘規則(為什麼不是單純數次數)

    · **精確路徑**(keys[0]):視窗內失敗 `BREAKER_FAILURES` 次就跳。
    · **祖先目錄**:失敗次數達門檻 **而且** 失敗來自「**至少 2 個不同路徑**」
      才跳。

    第二個條件就是「不誤殺正常路徑」那條測試要證的事:一個壞檔
    (權限壞掉、正在被寫的大檔)重複失敗只會封鎖**它自己**,不會連坐同
    目錄下其他好檔。而死掛載底下**每個**路徑都會失敗,所以第 2 個不同路徑
    一失敗就把整個掛載點封起來 —— 代價封頂在 `門檻 + 1` 條執行緒。

    ## 復原(half-open)

    冷卻期滿後放**一顆**探針過去。探針成功 → 關閉並清空;探針失敗 → 冷卻
    加倍(上限 `BREAKER_COOLDOWN_MAX`)重新跳閘。探針自己卡住不會把復原
    卡死:發出超過 `2 × DEADLINE_SECONDS` 就視為作廢,下一個請求可以再當
    探針(否則一條永遠不回來的探針 = 永遠不會復原)。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}

    # ── 內部 ────────────────────────────────────────────────────────────
    def _entry(self, key: str, now: float) -> _Entry:
        entry = self._entries.get(key)
        if entry is None:
            if len(self._entries) >= MAX_TRACKED_KEYS:
                self._evict_locked()
            entry = self._entries[key] = _Entry()
        entry.last = now
        return entry

    def _evict_locked(self) -> None:
        """記憶體封頂:丟掉最久沒被碰到的、**而且沒有跳閘中**的條目。"""
        victims = sorted(
            (e.last, k) for k, e in self._entries.items() if not e.opened_at
        )
        for _, key in victims[: max(1, len(self._entries) // 8)]:
            self._entries.pop(key, None)
        if len(self._entries) >= MAX_TRACKED_KEYS:
            # 全部都在跳閘中(極端情況)—— 丟最舊的那批,寧可少記也不要漏記憶體。
            for _, key in sorted((e.last, k) for k, e in self._entries.items())[:64]:
                self._entries.pop(key, None)

    @staticmethod
    def _prune(entry: _Entry, now: float) -> None:
        cutoff = now - BREAKER_WINDOW
        if entry.fails and entry.fails[0] < cutoff:
            entry.fails = [t for t in entry.fails if t >= cutoff]
            if not entry.fails:
                entry.paths.clear()

    # ── 查詢 ────────────────────────────────────────────────────────────
    def blocked_key(self, path: str, *, take_probe: bool = False) -> str | None:
        """`path` 現在被哪個前綴擋著?沒有就回 `None`。

        `take_probe=True` 時,冷卻期滿的前綴會把這次呼叫**認領為探針**
        (回 `None` = 放行)。唯讀的查詢要用 `take_probe=False`,否則光是
        「看一下」就把探針額度用掉了。

        ⚠️ **真的要去碰檔案的呼叫端一律要 `take_probe=True`。** 用唯讀版就
        永遠不會有人認領探針 → 跳閘的前綴**永遠不會復原**,只能靠重啟服務。
        (寫這支時就踩過:媒體庫的同步路徑全用唯讀版,結果掛載修好之後附件
        還是掛不上 —— 一個比它要治的病更安靜的病。)
        """
        keys = prefix_keys(path)
        if not keys:
            return None
        now = time.time()
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is None or not entry.opened_at:
                    continue
                if now < entry.opened_at + entry.cooldown:
                    entry.rejected += 1
                    return key
                # 冷卻期滿 → half-open
                if entry.probe_at and now - entry.probe_at > 2 * DEADLINE_SECONDS:
                    # 上一顆探針逾期未回報 = 它多半卡死在 syscall 裡
                    # (`timed()` 只在 syscall 回來時記帳,永不回來就沒人
                    # 替它 `record_failure`)。不補帳的話,條目會永久
                    # half-open、每 2×DEADLINE 放一顆新探針、每顆都在死
                    # 掛載上永久吃掉一條執行緒 —— 指數退避對卡死型探針
                    # 完全失效,20 分鐘左右就把整個 fileio 池吃光。這裡
                    # 替失蹤的探針補上那筆失敗:重新跳閘 + 冷卻加倍,
                    # 把執行緒折損率從「每 40s 一條」壓成對數成長;掛載
                    # 修好後,下一輪冷卻期滿仍會放出新探針 → 照樣復原。
                    entry.probe_at = 0.0
                    entry.opened_at = now
                    entry.cooldown = min(entry.cooldown * 2,
                                         BREAKER_COOLDOWN_MAX)
                    entry.rejected += 1
                    _log("io_breaker_probe_lost", prefix_hash=_key_hash(key),
                         cooldown=round(entry.cooldown, 1))
                    return key
                if entry.probe_at:
                    entry.rejected += 1
                    return key          # 已經有人在探了,別一起衝
                if not take_probe:
                    return key
                entry.probe_at = now
                entry.last = now
                _log("io_breaker_probe", prefix_hash=_key_hash(key),
                     cooldown=round(entry.cooldown, 1))
        return None

    def blocked(self, path: str, *, claim: bool = False) -> bool:
        """`path` 現在碰不得嗎?

        `claim=True` = 「我接下來**真的要**對它發 syscall」:冷卻期滿時這次
        呼叫就當探針(所以跳閘的前綴有機會自己復原)。同步呼叫端一律用它。
        `claim=False` 是唯讀窺看,給測試斷言與診斷用。
        """
        return self.blocked_key(path, take_probe=claim) is not None

    # ── 記帳 ────────────────────────────────────────────────────────────
    def record_failure(self, path: str, *, reason: str = "deadline") -> list[str]:
        """記一次失敗,回傳**這次新跳閘**的前綴清單。"""
        keys = prefix_keys(path)
        if not keys:
            return []
        now = time.time()
        tripped: list[str] = []
        with self._lock:
            for depth, key in enumerate(keys):
                entry = self._entry(key, now)
                self._prune(entry, now)
                entry.fails.append(now)
                # 只需要知道「不同路徑有沒有 ≥2 個」,所以集合封頂。
                # 不封頂的話,死掛載跳閘後每個新路徑還是會往裡面塞 ——
                # 條目活著的那幾十分鐘內就是一條慢性記憶體洩漏。
                if len(entry.paths) < _MAX_DISTINCT_PATHS:
                    entry.paths.add(path)
                if entry.opened_at:
                    # 探針失敗 → 冷卻加倍重新跳閘。
                    if entry.probe_at:
                        entry.probe_at = 0.0
                        entry.opened_at = now
                        entry.cooldown = min(
                            entry.cooldown * 2, BREAKER_COOLDOWN_MAX)
                        _log("io_breaker_reopened",
                             prefix_hash=_key_hash(key), reason=reason,
                             cooldown=round(entry.cooldown, 1))
                    continue
                enough = len(entry.fails) >= BREAKER_FAILURES
                distinct_ok = depth == 0 or len(entry.paths) >= 2
                if enough and distinct_ok:
                    entry.opened_at = now
                    entry.probe_at = 0.0
                    tripped.append(key)
                    _log("io_breaker_opened", prefix_hash=_key_hash(key),
                         depth=depth, fails=len(entry.fails),
                         distinct_paths=len(entry.paths), reason=reason,
                         cooldown=round(entry.cooldown, 1))
        return tripped

    def record_success(self, path: str) -> None:
        """成功 → 清掉這條路徑所有祖先前綴的失敗記錄並關閉跳閘。

        連祖先一起清是刻意的:同目錄下有檔讀得出來,就證明那個目錄不是
        死掛載。死掛載底下不會有任何成功,所以不必擔心被好鄰居一直重置。
        """
        keys = prefix_keys(path)
        if not keys:
            return
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is None:
                    continue
                was_open = bool(entry.opened_at)
                entry.fails.clear()
                entry.paths.clear()
                entry.opened_at = 0.0
                entry.probe_at = 0.0
                entry.cooldown = BREAKER_COOLDOWN
                if was_open:
                    _log("io_breaker_closed", prefix_hash=_key_hash(key),
                         rejected=entry.rejected)
                entry.rejected = 0

    # ── 觀測 / 測試 ─────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            open_keys = [
                {
                    "prefix_hash": _key_hash(key),
                    "open_for": round(now - entry.opened_at, 1),
                    "cooldown": round(entry.cooldown, 1),
                    "fails": len(entry.fails),
                    "rejected": entry.rejected,
                    # 冷卻已過 = 下一個真的要碰它的呼叫會被放行當探針。
                    # 不分出來的話,`/health` 會把「等著復原」講成「還封著」。
                    "half_open": now >= entry.opened_at + entry.cooldown,
                }
                for key, entry in self._entries.items() if entry.opened_at
            ]
            return {"tracked": len(self._entries), "open": open_keys}

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


def _key_hash(key: str) -> str:
    """前綴只記雜湊 —— 被擋的路徑很可能本身就是敏感檔,路徑字串不進 log。

    (`media_artifacts._media_vet_logged` 的同一條規矩。)
    """
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:12]


BREAKER = PrefixBreaker()


# ── 便捷轉發(呼叫端用 io_guard.blocked(...) 就好)────────────────────────
def blocked(path: str, *, claim: bool = False) -> bool:
    return BREAKER.blocked(path, claim=claim)


def blocked_key(path: str, *, claim: bool = False) -> str | None:
    """同 `blocked`,但回**擋住它的那個前綴**(沒被擋回 None)。

    給「留痕要按事故分組」的呼叫端用:同一個死掛載底下的幾百條路徑,
    事故單位是跳閘的前綴,不是個別路徑。"""
    return BREAKER.blocked_key(path, take_probe=claim)


def record_failure(path: str, *, reason: str = "deadline") -> list[str]:
    return BREAKER.record_failure(path, reason=reason)


def record_success(path: str) -> None:
    BREAKER.record_success(path)


def timed(path: str, fn, *args, hang_watchdog: bool = False, **kwargs):
    """同步跑 `fn`,順手把「快/慢/炸」餵給斷路器。**在 worker thread 裡用。**

    為什麼需要它:永遠卡住的 syscall 不會回來報告,那是 `run_path_io` 的
    期限在管。但「慢到不健康卻還是回來了」(退化中的網路磁碟、睡著的外接
    硬碟)只有在這裡量得到 —— 而那正是跳閘該提前發生的時候,不要等到它
    完全卡死才反應。

    `hang_watchdog=True`:**連「永遠不回來」也要餵斷路器。** 批次路徑
    (`run_file_io`:卡片全掃、payload 擷取)的期限掛在整批上、無路徑可
    歸因 —— 只被 capture/vet 流量碰到的死掛載前綴若只靠「syscall 回來才
    記帳」就**永遠不會跳閘**,每次 capture 都再洩一條專用池執行緒
    (2026-12-08 對抗驗證)。開了這個旗標,`DEADLINE_SECONDS` 內沒回來就
    由計時器代它 `record_failure(reason="hang")`;之後 fn 真的回來了照常
    記帳(成功會關閘 —— 真相收斂,不怕先錯殺)。計時器一顆一條短命執行
    緒,**只給低頻的持久化路徑用**(media_artifacts 的 capture/vet),
    不准掛在每列渲染掃描上。

    `blocked()` 的檢查**不在**這裡做:呼叫端對「被擋」要回什麼各有語意
    (`None` / `False` / 丟例外),代它決定只會製造假資料。
    """
    started = time.monotonic()
    watchdog = None
    if hang_watchdog:
        def _on_hang():
            BREAKER.record_failure(path, reason="hang")
            keys = prefix_keys(path)
            _log("io_hang_recorded", seconds=DEADLINE_SECONDS,
                 prefix_hash=_key_hash(keys[0]) if keys else "")
        watchdog = threading.Timer(DEADLINE_SECONDS, _on_hang)
        watchdog.daemon = True
        watchdog.start()
    # 例外一律讓它往上,**而且刻意不記帳**:真正的 OSError(ENOENT /
    # EACCES)不是「卡住」,一個不存在的檔不准把整個目錄封掉。
    # (所以下面的記帳只在正常回來的那條路上 —— 這不是漏寫 try;
    # watchdog 的取消放 finally,炸出去也不能留著計時器亂記帳。)
    try:
        out = fn(*args, **kwargs)
    finally:
        if watchdog is not None:
            watchdog.cancel()
    elapsed = time.monotonic() - started
    if elapsed >= SLOW_SYSCALL_SECONDS:
        BREAKER.record_failure(path, reason="slow_syscall")
        keys = prefix_keys(path)
        _log("io_slow_syscall", seconds=round(elapsed, 1),
             prefix_hash=_key_hash(keys[0]) if keys else "")
    else:
        BREAKER.record_success(path)
    return out


# ── 檔案 I/O 專用池 ──────────────────────────────────────────────────────
_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()
_INFLIGHT = 0
_INFLIGHT_LOCK = threading.Lock()


def pool() -> concurrent.futures.ThreadPoolExecutor:
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = concurrent.futures.ThreadPoolExecutor(
                    max_workers=POOL_WORKERS, thread_name_prefix="bridge-fileio")
                _log("io_file_pool_started", max_workers=POOL_WORKERS,
                     deadline=DEADLINE_SECONDS,
                     reason="dead mounts leak threads for good; keep them off "
                            "the shared sqlite pool")
    return _POOL


def inflight() -> int:
    return _INFLIGHT


def stats() -> dict:
    """`/health` 的 `file_io` 欄 —— 這才是「檔案 I/O 還活著嗎」的真訊號。

    (`/health` 回 `ok: true` 不代表檔案 I/O 通:2026-11-20 那 17.5 小時裡
    它一直是 true,因為不碰檔案的路由照樣 3 毫秒回話。)
    """
    return {
        "pool_workers": POOL_WORKERS,
        "queue_slack": QUEUE_SLACK,
        "inflight": _INFLIGHT,
        "deadline": DEADLINE_SECONDS,
        "log_dropped": _LOG_DROPPED,
        "breaker": BREAKER.snapshot(),
    }


def _enter() -> None:
    global _INFLIGHT
    with _INFLIGHT_LOCK:
        limit = POOL_WORKERS + QUEUE_SLACK
        if _INFLIGHT >= limit:
            raise IOPoolSaturated(
                f"file I/O pool saturated ({_INFLIGHT}/{limit})")
        _INFLIGHT += 1


def _leave() -> None:
    global _INFLIGHT
    with _INFLIGHT_LOCK:
        _INFLIGHT = max(0, _INFLIGHT - 1)


async def _run(fn, args, kwargs, timeout: float, op: str):
    """丟進專用池 + 期限。

    ## 格子帳怎麼算(這就是「爆炸半徑封頂」的實作)

    `_INFLIGHT` 的減一**在執行緒自己的 `finally`** 裡做:逾時被取消的那條
    執行緒還卡在 syscall 裡、還佔著池子的格子,帳就要照佔著算。它永遠不
    回來,那一格就永遠算在帳上 —— **這不是洩漏,這是誠實**:池子真的少了
    一格,`/health` 的 `inflight` 就該看得出來。

    但**還沒開始跑**的那些要分開處理:逾時時先試著取消 pool 的 future,
    取消成功(= 還在排隊、一條執行緒都沒碰到)就自己把格子還回來。不還的
    話,一次尖峰就能把帳永久墊高,然後把後面的正常流量全誤拒掉。
    """
    try:
        _enter()
    except IOPoolSaturated:
        _log("io_pool_saturated", op=op, workers=POOL_WORKERS,
             slack=QUEUE_SLACK, inflight=_INFLIGHT)
        raise

    def _wrapped():
        try:
            return fn(*args, **kwargs)
        finally:
            _leave()

    # 刻意用 `pool().submit` 而不是 `loop.run_in_executor`:要拿得到
    # `concurrent.futures.Future` 本體,才問得出「它到底開始跑了沒」。
    cfut = pool().submit(_wrapped)
    try:
        return await asyncio.wait_for(asyncio.wrap_future(cfut), timeout)
    except GuardedIOError:
        # `fn` 自己丟的(巢狀守衛)—— 原樣往上,不要被下面那條重新貼標籤。
        # (`GuardedIOError` 繼承 `TimeoutError`,所以順序是必要的,不是潔癖。)
        raise
    except (asyncio.TimeoutError, TimeoutError) as exc:
        # `cancel()` 只在還 PENDING(沒輪到執行緒)時回 True。
        never_started = cfut.cancel()
        if never_started:
            _leave()
        _log("io_deadline_exceeded", op=op, seconds=timeout,
             never_started=never_started)
        raise IODeadlineExceeded(f"{op or 'file io'} exceeded {timeout}s") from exc
    except asyncio.CancelledError:
        # 呼叫端的 task 被取消(SSE 斷線、watchdog 收回合、收攤取消背景
        # task)。`wrap_future` 的 done-callback 會把還在排隊的 cfut 連帶
        # cancel —— `_wrapped` 從此不會執行,它 finally 裡的 `_leave()` 也
        # 不會跑。這條路上的格子要在這裡還,否則死掛載事故期間每一次取消
        # 都永久墊高 `_INFLIGHT`,帳滿後連掛載修好都只剩重啟能救。
        # `cancel()` 對 PENDING 與已 CANCELLED 都回 True;RUNNING/已完成回
        # False —— 那些由 `_wrapped` 自己的 finally 歸還,不會重複。
        if cfut.cancel() or cfut.cancelled():
            _leave()
        raise


async def run_file_io(fn, *args, timeout: float | None = None, op: str = "",
                      **kwargs):
    """沒有單一路徑可歸因的檔案 I/O(整批掃描、payload 擷取、純查庫)。

    只有期限 + 專用池;斷路器由**裡面**那層按 ref 自己查(見
    `media_artifacts.capture_path`)。
    """
    return await _run(fn, args, kwargs,
                      BATCH_DEADLINE_SECONDS if timeout is None else timeout,
                      op or getattr(fn, "__name__", "file_io"))


async def run_sqlite_io(fn, *args, timeout: float | None = None, op: str = "",
                        **kwargs):
    """以 sqlite 為主的操作:**只加期限**,仍跑在預設的 64 格池上。

    刻意不丟進檔案 I/O 小池:這類操作的壞法是「鎖競爭 park 最多 30 秒」
    —— 會回來,不會永久洩漏執行緒,所以不需要爆炸半徑封頂;硬塞進檔案 I/O
    的小池反而會跟真正危險的那些互搶格子(12-06 剛把 104 處 sqlite
    下放到池裡,池壓力已經變大)。期限在這裡的作用只有一個:別讓一個慢
    writer 把端點拖到無限久(2026-12-07 磁碟 100% 滿那次就是整組寫入全掛)。
    """
    deadline = SQLITE_DEADLINE_SECONDS if timeout is None else timeout
    label = op or getattr(fn, "__name__", "sqlite_io")
    future = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.wait_for(future, deadline)
    except GuardedIOError:
        raise
    except (asyncio.TimeoutError, TimeoutError) as exc:
        _log("io_deadline_exceeded", op=label, seconds=deadline, pool="default")
        raise IODeadlineExceeded(f"{label} exceeded {deadline}s") from exc


async def run_path_io(path: str, fn, *args, timeout: float | None = None,
                      op: str = "", **kwargs):
    """針對**某一個路徑**的檔案 I/O:斷路器 → 專用池 → 期限 → 記帳。

    這是三件事湊齊的地方,也是整個模組的主入口:
      · 進去前問斷路器(開著就 0 成本拒絕,`take_probe` 讓冷卻期滿的前綴
        用這次呼叫當探針)
      · 逾時 → `record_failure`(= 斷路器的眼睛)
      · 正常回來 → `record_success`(= 復原的途徑)
    """
    deadline = DEADLINE_SECONDS if timeout is None else timeout
    label = op or getattr(fn, "__name__", "path_io")
    key = BREAKER.blocked_key(path, take_probe=True)
    if key is not None:
        _log("io_breaker_rejected", op=label, prefix_hash=_key_hash(key))
        raise IOCircuitOpen(f"{label}: path prefix is circuit-broken")
    try:
        out = await _run(fn, args, kwargs, deadline, label)
    except IODeadlineExceeded:
        BREAKER.record_failure(path, reason="deadline")
        raise
    except IOPoolSaturated:
        # 池滿**不是這條路徑的錯** —— 不記在它頭上,否則一次塞車會把一堆
        # 無辜前綴一起跳閘(誤殺)。
        raise
    BREAKER.record_success(path)
    return out


def reset_for_tests() -> None:
    """測試用:清掉斷路器狀態與 in-flight 帳(池留著,建它不便宜)。"""
    global _INFLIGHT
    BREAKER.reset()
    with _INFLIGHT_LOCK:
        _INFLIGHT = 0
