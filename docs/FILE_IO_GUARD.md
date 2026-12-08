# 檔案 I/O 守衛(`io_guard`)— 運維說明

技術債 4-4,2026-12-07。治的是「**bridge 塞住但沒死**」那一整個家族:
HTTP 還回 200、真端點逾時,因為檔案 I/O 執行緒全卡在 `open()`。

相關現場:
- 2026-11-20:卡死 17.5 小時,20 條執行緒全停在 `open()`
  (`docs/incidents/20261120-bridge-wedged-open.sample`)
- 2026-12-04:watchdog 連開四槍,每槍都砍掉進行中的對話
- 設計理由全文:`io_guard.py` 檔頭。守門:`tests/test_io_guard.py`、
  `tests/test_async_blocking_open.py`

## 先記住這一句

**只加 timeout 不能治這個病。** `asyncio.wait_for` 只取消「等待的那一端」;
底下那條卡在 syscall 裡的執行緒收不回來(POSIX 層就沒有中止 syscall 的手段)。
所以逾時換到的只有「這一個請求快點失敗」——同一個死掛載會被下一個請求再踩
一次,執行緒一條一條被吃光。

逾時的真正用途是**當斷路器的眼睛**:它是唯一能把「卡住了」這件事講出來的
訊號源,講出來斷路器才跳得起來。

## 三層防線

| 層 | 做什麼 | 在哪裡 |
|---|---|---|
| 1. 不要碰 | 已知的虛擬/裝置掛載點直接不開 | `media_artifacts._VIRTUAL_MOUNT_MARKERS` |
| 2. 踩過就別再踩 | 期限 + 路徑前綴斷路器 + 獨立池 | `io_guard` |
| 3. 不要再長新的 | `async def` 內同步 `open()`/sqlite 的棘輪 | `tests/test_async_blocking_open.py` |

第 2 層**不是**第 3 層的替代品:斷路器只保護走得到 `io_guard` 的呼叫,
`async def` 體內一個裸 `open()` 照樣能把整條事件圈凍住。

## 跳閘規則

跳閘單位是路徑前綴:精確路徑 + 逐層祖先目錄(上限 6 層)。

- **精確路徑**:視窗內失敗 N 次(預設 3)就跳。
- **祖先目錄**:失敗次數達門檻 **而且** 失敗來自**至少 2 個不同路徑**才跳。

第二個條件是「不誤殺」的那道保險:一個壞檔(權限壞掉、正在被寫的大檔)
重複失敗只封鎖它自己,不會連坐同目錄的好檔。死掛載底下每個路徑都會失敗,
所以第 2 個不同路徑一失敗就封整片 —— 代價封頂在「門檻 + 1」條執行緒。

`/`、`/Users`、家目錄、`/tmp`、`/private`、`/private/tmp`、`/var/folders`
**永遠不准**當跳閘單位(跳了等於自己把附件功能關掉)。

爬 key 鏈時碰到這些前綴就**停**,不是跳過它繼續往上爬 —— 不然白名單會被
它自己的上一層繞過。第一版就踩到:`/private/tmp` 在清單裡,父層 `/private`
不在,macOS 的真實路徑一路爬到 `/private`,**整個 `/private` 變成可跳閘
單位**。「不准跳閘」的理由永遠是「太廣」,祖先只會更廣,所以 break 才是
對的,補清單只是打地鼠。

## 復原

冷卻期滿放**一顆**探針:成功 → 關閉;失敗 → 冷卻加倍(有上限)重新跳閘。
探針發出超過 `2 × 期限` 沒回來就作廢,下一個呼叫可以再探(否則一條永遠不
回來的探針 = 永遠不會復原)。

**不需要重啟服務**。掛載修好、磁碟清出空間之後,下一次掃描就會自己恢復。

## 怎麼看它現在的狀態

```sh
curl -s localhost:8081/health | python3 -m json.tool | sed -n '/file_io/,/^    }/p'
```

```
"file_io": {
  "pool_workers": 16,       # 檔案 I/O 專用池格數
  "inflight": 0,            # 正在跑的;貼著 pool_workers = 池快被吃光
  "deadline": 20.0,
  "breaker": {
    "tracked": 3,
    "open": [{"prefix_hash": "a1b2c3d4e5f6",
              "open_for": 310.0,   # 跳閘多久了
              "cooldown": 240.0,   # 目前的冷卻(失敗會加倍)
              "fails": 4,
              "rejected": 118,     # 悄悄擋掉幾次(不逐次留 log,免得洗掉事件流)
              "half_open": false}] # true = 冷卻已過,等著下一個呼叫來探
  }
}
```

`ok: true` **不是**檔案 I/O 的訊號:2026-11-20 那 17.5 小時裡它一直是 true
(不碰檔案的路由照樣 3 毫秒回話)。看 `file_io` 那一欄。

前綴只記 **雜湊**,不記路徑字串 —— 被擋的檔很可能本身就是敏感檔。
要對出是哪個前綴:`python3 -c 'import hashlib,sys;print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:12])' /你猜的/路徑`

## 事件流裡會看到什麼

| 事件 | 意思 |
|---|---|
| `io_file_pool_started` | 啟動時建了檔案 I/O 專用池 |
| `io_deadline_exceeded` | 某個操作超過期限(那條執行緒**可能永遠不會回來**) |
| `io_slow_syscall` | syscall 慢到不健康,但還是回來了 |
| `io_breaker_opened` | 某前綴跳閘(附件會少,但這不是壞了) |
| `io_breaker_probe` / `io_breaker_closed` / `io_breaker_reopened` | 復原流程 |
| `io_breaker_rejected` / `io_guard_rejected` | 0 成本拒絕(沒有回退可走時 HTTP 面回 503) |
| `io_pool_saturated` | 專用池滿了 —— 看 `inflight`,通常代表有一批執行緒永久洩漏了 |
| `file_original_unreadable_try_archive` | `/file` 的原檔問不到,正在走封存回退(**不是**錯誤) |
| `tg_attachment_io_blocked` | TG 附件的原檔被擋,改查封存;按**跳閘前綴**時間節流(一場事故、一個冷卻期一筆),次數看斷路器的 `rejected` |

## 跳閘的語意:「這條路不通」,不是「拒絕」

這是 2026-12-07 第一版寫錯、驗收擋下來的地方,也是最容易再寫錯一次的地方:
守衛失敗的意思是「**這條路**不通」,不是「這個檔不存在」,更不是
「請求失敗」。所以它該讓流程**走向回退,而不是取代回退**。

具體地說,原檔問不到時媒體庫的**封存快照**通常還在 —— 索引在 sqlite、
檔案在媒體庫自己的目錄,跟壞掉的那個掛載不是同一個儲存。直接回 503 /
直接退占位,等於一個壞掉的暫存檔路徑把一條本來走得通的路一起關掉。

有回退路的呼叫端要**自己接住** `GuardedIOError`、走回退、**連回退也空手
時才** re-raise。目前這樣接的地方:

- `GET /file`:接住 → `resolve_original` 封存回退 → 都沒有才 503。

兩個要知道的邊角(2026-12-08):

- **跳閘期間可能安靜拿到舊版本**:原檔其實健在、只是被同前綴的壞路徑連坐
  時,`/file` 供的是**封存快照**而不是原檔。跳閘期間原檔讀不到,這是對的
  選擇 —— 但排查「使用者看到舊圖」時要記得這條路。
- **TG 附件的封存答案有 60 秒快取**(`_ARCHIVED_OK_TTL`):剛封存好的快照
  最多慢一個 TTL 才被認出來;跳閘的冷快取第一輪會先給占位,背景查詢落地
  後下一輪渲染收斂。這是把封存查詢移出事件圈的代價(round 2 的 90 倍
  回歸就是在事件圈上逐列開 sqlite)。
  (遠端控制台那支**刻意沒有**回退:封存檔不在
  `POCKET_CONSOLE_REMOTE_FILE_ROOTS` 底下,供出去等於繞過唯讀目錄限制。)
- `_tg_file_ok`:被擋 → 查封存 → 都沒有才退人話占位,而且**留痕**。

## HTTP 行為

守衛主動讓請求失敗、**而且沒有回退可走** → **503 `FILE_IO_UNAVAILABLE`**
+ `kind` + `Retry-After`(統一由 `_bridge_io_guard_handler` 翻譯)。

**不是 404**:404 的意思是「這個檔不存在」,客戶端會據此放棄;真相是
「現在問不到」,冷卻期滿該再試。**不是 500**:500 的意思是「我壞了」。

## env 把手(出事可以不改碼調整)

| env | 預設 | 作用 |
|---|---|---|
| `POCKET_IO_DEADLINE` | 20 | 單一檔案操作的期限(秒) |
| `POCKET_IO_BATCH_DEADLINE` | 90 | 整批(payload / 卡片全掃)的期限 |
| `POCKET_IO_SQLITE_DEADLINE` | 45 | 以 sqlite 為主的操作;**必須 > busy_timeout 30 秒** |
| `POCKET_IO_BREAKER_FAILURES` | 3 | 跳閘門檻 |
| `POCKET_IO_BREAKER_WINDOW` | 600 | 失敗計數的滑動視窗(秒) |
| `POCKET_IO_BREAKER_COOLDOWN` | 120 | 初始冷卻(秒),失敗加倍 |
| `POCKET_IO_BREAKER_COOLDOWN_MAX` | 1800 | 冷卻上限 |
| `POCKET_IO_SLOW_SYSCALL` | 5 | 同步 syscall 慢到幾秒算一次失敗 |
| `POCKET_IO_POOL_WORKERS` | 32 | 專用池格數 = **願意輸給死掛載的執行緒上限** |
| `POCKET_IO_QUEUE_SLACK` | 32 | 池滿後還願意讓多少個排隊;超過才立刻拒絕 |

`POCKET_IO_POOL_WORKERS` 不是吞吐量參數,是爆炸半徑的上限。但也別設太小:
手機一屏十張圖就是十個併發的 `/file`,誤拒的症狀(圖載不出來)跟真故障長得
一樣。因為這個池跟 sqlite 的 64 格是分開的,把它放大對 sqlite **零代價**。

## 為什麼要獨立的池

預設池(啟動時加寬到 64 格,見 `bridge.py:_widen_io_threadpool`)**是給
sqlite 的**。兩者的壞法不同:

- sqlite:會 park 最多 30 秒(`busy_timeout`),但**一定會回來**。
- 檔案 I/O:路徑是 agent 餵進來的任意位置,`open()` 可能**永遠回不來**。

放同一個池 = 第二種的永久洩漏一格一格吃掉第一種的額度,最後把 sqlite 一起
餓死,而 sqlite 是每個端點的必經之路。12-06 剛把 104 處同步 sqlite 下放進池,
池壓力已經變大 —— 這個分流就是在那之後做的。

## 2026-12-08 對抗驗證回補(合併前抓到的)

- **取消路徑的格子帳**(blocker):`_run` 的 `await wait_for(wrap_future)`
  被 `CancelledError` 打斷時,排隊中(PENDING)的 future 會被連帶 cancel,
  `_wrapped` 的 finally 永不執行 —— 取消分支現在自己歸還格子
  (`cfut.cancel() or cfut.cancelled()` 才還,RUNNING 的由 worker 自己還)。
- **事件圈不准認領探針**(blocker):`_tg_file_ok` 改 `claim=False`。
  `claim=True` 會在每次冷卻期滿把事件圈呼叫自己放行當探針,下一行的
  無期限 `isfile` 直踩死掛載 = 整條事件圈凍住。探針留給有期限的 worker
  呼叫端(GET /file、`capture_path`/`vet_attachable_path`)。
- **落地路徑等真相**(blocker):`_tg_extract_attachments(persist=True)`
  (`tg_mirror_event` → `_canon_add`)的封存回退改 blocking —— 寫進
  canonical 是一次性的,冷快取的占位 False 不准被永久寫死。
- **失蹤探針要補帳**:額度過期的下一個呼叫先替失蹤的探針
  `record_failure`(重新跳閘 + 冷卻加倍、`io_breaker_probe_lost`),那一
  下不放行 —— 否則每 2×deadline 折損一條執行緒,20 分鐘吃光整個池。
- **卡死也要餵斷路器**:`timed(..., hang_watchdog=True)`(media 的
  capture/vet 全開)—— 期限內沒回來就由計時器代記 `reason="hang"`,
  只被批次流量碰到的死掛載前綴才跳得了閘。
- **`/Volumes` 進豁免清單**:它是所有外接磁碟的共同父層,跳了就是連坐。

## 還沒收的洞(下一輪)

- `_tg_extract_attachments` → `_tg_file_ok` 是**同步**函式,卻被
  `async def tg_mirror_event` 直接呼叫,所以那個 `isfile` 跑在事件圈上
  (另兩個呼叫端是同步函式,改成 await 要連帶動三處)。斷路器擋住重複的
  isfile;被擋後的封存查詢走 `_ARCHIVED_OK_CACHE` + 背景 worker(round 3),
  事件圈上不再開 sqlite。**未跳閘的缺檔路徑**仍同步查一次(main 既有代價,
  第一眼就要對),之後由快取攤掉 —— 真正的了結是把三個呼叫端全改 await,
  讓這支整個離開事件圈。
- 同一個形狀的盲點棘輪掃不到:`_blocking_sqlite` 不下鑽巢狀 `def`,而
  `_media_store().resolve_original(...)` 是屬性呼叫,名稱解析不到。
- `_snapshot_file` 只量了 `open()`,後面的 `read()` 迴圈沒有單獨量
  (靠外層期限兜)。
