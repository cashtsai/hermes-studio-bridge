#!/usr/bin/env python3
"""把舊的媒體成品遷到 cashbox,本機只留最近 N 天。**預設 dry-run。**

## 為什麼需要這支(2026-11-20)

`~/.pocket/media-artifacts` 長到 **31.7 GB / 18,823 個檔**,而整顆磁碟只剩
22 GB —— `media_artifacts.py` 從頭到尾**沒有任何保留或清理機制**,是無上限
成長。這不是「可能會出事」,是倒數計時。

## 為什麼是遷移不是刪除

媒體成品是工作產出(CC/CX 做出來的影片、報告、檔案),不該直接砍。先 rsync
到 cashbox 存檔,**驗證成功之後**才刪本機,並把索引標成「已歸檔」。

## 為什麼可以安全地拿掉本機檔

`media_artifacts` 的 schema 本來就有 `available` 旗標與 `unavailable_reason`
欄位,而 `bridge._media_wire_item()` **只在 `available` 為真時才給
`download_url`**(bridge.py:521-527)。所以標成 unavailable 之後:
卡片照樣看得到檔名與大小,只是沒有下載連結 —— 優雅降級,不會出現死連結,
也不會噴錯。`unavailable_reason` 會寫上 cashbox 的實際路徑,要取回找得到。

## 用法

    ./media-archive-to-cashbox.py                 # dry-run,只report
    ./media-archive-to-cashbox.py --apply         # 真的搬
    ./media-archive-to-cashbox.py --days 14       # 改保留天數(預設 7)

## 安全規矩(刻意的)

  · **預設 dry-run**,`--apply` 才動手。
  · **先傳、驗、才刪**。rsync 失敗或遠端大小對不上 → 本機檔**不動**,
    索引也不改。寧可留著佔空間,不可以把唯一一份弄丟。
  · 一次一個檔地「傳→驗→刪→更新索引」,中途中斷不會留下
    「索引說歸檔了但其實沒傳成功」的狀態。
  · 只動 `available=1` 的列。已經歸檔過的不會再處理(冪等)。

## 水位救援 `--rescue`(2026-12-07 補:清理機制曾經自我鎖死)

2026-12-07 04:10 的每週跑**整套掛掉**:磁碟只剩 **118 MiB**,連
`mode=ro` 的查詢都丟 `sqlite3.OperationalError: disk I/O error`(SQLite 就算
只讀也要能寫 `-shm`/`-journal`、也要臨時檔)。也就是
**清理程式需要它自己要回收的資源才能啟動**:碟滿 → 開不了索引 → 清不了 →
碟繼續滿。配上 wrapper 吞 traceback 照樣 `exit 0`,launchd 記成成功,
三週都不會有人知道。

所以多了一條**完全不碰 sqlite** 的退路:

    ./media-archive-to-cashbox.py --rescue                           # dry-run
    ./media-archive-to-cashbox.py --rescue --apply                   # 真的救
    ./media-archive-to-cashbox.py --rescue --partials-only --apply   # 只清殘渣(連 cashbox 都不用)

它只問檔案系統,兩刀:

  1. `.incoming.*` 殘渣(中斷的擷取,純垃圾)—— 不需要索引也不需要 cashbox。
  2. 還不夠的話,**按 mtime 由舊到新**把 blob 傳到 cashbox 的
     `rescue/<date>/`,逐檔對帳過才刪,而且**只刪到剛好回到
     `--target-free-gb`**(刪越少,下面那個取捨的代價越小)。

第 2 刀沒有索引可查,所以可能刪到還被引用的 blob —— 那會變成死連結。
收尾是本腳本的 `--reconcile`:把「列說 available、檔案卻不在」的列,
去 cashbox(正常歸檔位 + `rescue/<date>/`)找到的標成
`archived:cashbox:<實際路徑>`、真的不見的標 `missing:blob-gone` —— 卡片仍
看得到檔名大小、只是不給會 404 的連結。這是**刻意的取捨**:碟滿會讓這台
機器上每個服務一起死,一條誠實的降級連結比那個便宜太多。有索引可查的
正常路徑永遠優先,rescue 只在水位已經低於門檻時才會動手。

而且 `--apply` 的正常路徑撞到 sqlite 錯誤時,只要水位真的在門檻以下,
會**自動先跑一次 rescue 再重試一次,成功後自動跑 reconcile 收尾** ——
死結與死連結都在程式裡解,不等人(2026-12-13 審查:收尾只印一句「請人來跑」
等於永遠沒人跑)。

## 併發(2026-12-13 審查補)

weekly(禮拜一 04:10)與 watermark(每 30 分鐘)兩個 launchd job 都會走到
這支;它們之間**沒有任何 launchd 層的互斥**(label 不同)。兩個 `--apply`
同時跑會:rsync 同目的地互蓋(timeout 殺掉的那隻留下截斷檔蓋掉驗過的好檔)、
sqlite 互撞再被誤判成碟滿。所以**本腳本自己拿 flock**(`--apply`/rescue 才拿;
鎖被別人持有= 另一實例在清,本輪讓路回 0)。鎖檔開不出來(碟滿到極限)時
無鎖續跑 —— rescue 不准被鎖機制擋死,寧可冒撞的險也要能急救。

## 離開碼(wrapper 靠它告警,不要亂改語意)

0 = 做完了,**或**「本來就沒有東西要搬」(不是失敗,不該告警),
    **或**「另一實例持鎖中,計畫性讓路」;
1 = 真的失敗(連不上 cashbox、rsync/對帳失敗、索引開不起來)。
"""
import argparse
import fcntl
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from process_runner import run as run_command

ROOT = Path(os.environ.get("POCKET_MEDIA_DIR",
                           os.path.expanduser("~/.pocket/media-artifacts")))
INDEX = ROOT / "index.sqlite3"

NAS_USER = os.environ.get("NAS_USER", "cashtsai")
NAS_HOST = os.environ.get("NAS_HOST", "cashbox.local")
#: 跟 ~/bin/backup-to-cashbox 同一個命名空間,不要自己另開一棵樹。
NAS_BASE = os.environ.get(
    "NAS_BASE", "/share/archive/studio/CashCamp") + "/hermes/media-artifacts"


#: 進程鎖:weekly 與 watermark 兩個 launchd job 的唯一互斥點(理由見檔頭
#: 「併發」節)。放 log 目錄不放 ROOT:媒體庫裡的雜物會被孤兒掃描當垃圾。
LOCK_PATH = Path(os.environ.get(
    "POCKET_MEDIA_ARCHIVE_LOCK",
    os.path.expanduser("~/Library/Logs/pocket-media-archive/archive.lock")))

_LOCK_FD = None   # 持住到進程結束;OS 會自己收


def acquire_lock():
    """拿整個清理的進程鎖。回 True=拿到(或無鎖硬跑),False=別人持有。

    鎖檔開不出來(碟滿到 O_CREAT 都失敗)→ **無鎖續跑**:rescue 是碟滿時
    唯一的退路,不准被鎖機制自己擋死。鎖檔建好之後 flock 不再吃磁碟空間,
    所以這個退路只會在第一次、而且碟已經滿到極限時走到。
    """
    global _LOCK_FD
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        print(f"⚠ 鎖檔開不出來({LOCK_PATH}: {exc})—— 無鎖續跑", file=sys.stderr)
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _LOCK_FD = fd
    return True


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def ssh(*args: str) -> subprocess.CompletedProcess:
    return run_command(["ssh", f"{NAS_USER}@{NAS_HOST}", *args],
                       operation="archive.ssh", timeout=120)


def free_bytes() -> int:
    """ROOT 所在磁碟的可用位元組。

    ROOT 不存在(測試、或媒體庫還沒建)就往上找到問得出來的祖先 —— 水位
    判斷不准因為「目錄不在」就整支爆掉,那又是一次靜默失敗。
    """
    target = ROOT
    while True:
        try:
            return shutil.disk_usage(target).free
        except OSError:
            if target.parent == target:
                return 0
            target = target.parent


def send_and_verify(items, dest: str, *, op: str,
                    copy_timeout: int, verify_timeout: int):
    """整批 rsync 到 `dest`,再**逐檔** stat 對帳。

    回傳 `{relpath: 遠端位元組}`;傳輸或對帳**整體**失敗回 `None` ——
    呼叫端看到 None 就一個檔都不准刪。

    為什麼是逐檔對、不是比整個目錄的檔數/總量:`dest` 是共用的
    `<kind>/<date>/`,同一天多跑幾次會把累積的檔都算進來(2026-11-20 首跑
    實測:遠端目錄 4,783 檔 vs 這次 45 檔)。只有逐檔比大小才是證據。

    **cashbox 是 QNAP / BusyBox**:`stat -c %s` 可用,`stat --printf` 不行;
    用 `while read` 逐行吃 stdin,檔名含空白也不會解析錯。
    """
    if not items:
        return {}
    # 清單寫到暫存目錄,**不要寫進 ROOT** —— 那裡是媒體庫,放雜物進去會讓
    # 別的掃描器(孤兒盤點、容量統計)把它算進來,中途被砍還會留下殘渣。
    import tempfile
    listing = Path(tempfile.gettempdir()) / f"pocket-archive-{op}.{os.getpid()}"
    rels = [str(p.relative_to(ROOT)) for p, _ in items]
    try:
        listing.write_text("\n".join(rels) + "\n", encoding="utf-8")
    except OSError as exc:
        # 碟滿到連 tmp 都寫不進去(rescue 的目標情境之一)。炸 traceback 會
        # 穿過 with_db_rescue 的重試設計 —— 當成整體傳輸失敗:不刪任何東西。
        print(f"清單寫不進 {listing}({exc})—— 本機不動任何東西", file=sys.stderr)
        return None
    try:
        if ssh(f"mkdir -p {shlex.quote(dest)}").returncode != 0:
            print(f"遠端建目錄失敗({dest})—— 本機不動任何東西", file=sys.stderr)
            return None
        # 整批一次 rsync(`--files-from`)。一個檔開一條 ssh 的話,4,600 個檔
        # 光是建連線就跑到天荒地老。
        send = run_command(
            ["rsync", "-a", "--partial", "--files-from", str(listing),
             str(ROOT), f"{NAS_USER}@{NAS_HOST}:{dest}/"],
            operation=f"archive.{op}.copy", timeout=copy_timeout)
    finally:
        listing.unlink(missing_ok=True)
    if send.returncode != 0:
        print(f"rsync 失敗,本機一個檔都沒動:\n{send.stderr[-500:]}",
              file=sys.stderr)
        return None

    remote_cmd = (f"cd {shlex.quote(dest)} && while IFS= read -r f; do "
                  f"s=$(stat -c %s \"$f\" 2>/dev/null || echo MISSING); "
                  f"printf '%s\\t%s\\n' \"$f\" \"$s\"; done")
    probe = run_command(
        ["ssh", f"{NAS_USER}@{NAS_HOST}", remote_cmd],
        input="\n".join(rels) + "\n", operation=f"archive.{op}.verify",
        timeout=verify_timeout)
    if probe.returncode != 0:
        print("Remote verification failed; all local files retained",
              file=sys.stderr)
        return None
    remote_size: dict[str, int] = {}
    for line in probe.stdout.splitlines():
        rel, _, size = line.rpartition("\t")
        if rel and size.isdigit():
            remote_size[rel] = int(size)
    return remote_size


def candidates(conn: sqlite3.Connection, cutoff: float) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT media_id, stored_relpath, filename, byte_size, created_at"
        "  FROM artifacts"
        " WHERE available = 1 AND stored_relpath IS NOT NULL"
        "   AND created_at < ?"
        " ORDER BY created_at", (cutoff,)).fetchall()


def orphan_blobs(min_age_hours: int = 24) -> list[tuple[Path, int]]:
    """沒有任何索引列引用、且夠舊的 blob。

    **年齡護欄不准拿掉**:store 是先寫 blob 後寫索引列,而 bridge 是 24×7
    在跑 —— 剛落盤還沒入列的檔案長得跟孤兒一模一樣,沒護欄就會刪到
    正在產生的成品。
    """
    # 只有 available=1 的列算「引用」(覆核):available=0 的列代表 NAS 上
    # 已有驗過的副本(archived:…)或 blob 已確認不見 —— 本機若還留著那顆
    # blob(retention「標了才刪」的 unlink 失敗殘留),沒有任何活列需要它,
    # 讓孤兒刀照正常年齡護欄回收,否則它永遠沒人收。
    with sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True) as conn:
        refs = {r[0] for r in conn.execute(
            "SELECT DISTINCT stored_relpath FROM artifacts"
            " WHERE stored_relpath IS NOT NULL AND available = 1")}
    cutoff = time.time() - min_age_hours * 3600
    out: list[tuple[Path, int]] = []
    for path in (ROOT / "blobs").rglob("*"):
        if not path.is_file() or path.name.startswith(".incoming."):
            continue
        if str(path.relative_to(ROOT)) in refs:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime <= cutoff:
            out.append((path, st.st_size))
    return out


def archive_orphans(args) -> int:
    """孤兒 blob:**先整批傳到 cashbox、對帳、才刪本機。**

    ## 孤兒是什麼(查證過的版本)

    我一開始推測是「upsert 漏更新 `stored_relpath` → 新 blob 變孤兒、索引
    指著舊版」。**查了之後推翻** —— `capture_path` 的 ON CONFLICT 本來就有
    更新 relpath/sha256/byte_size。真相相反:

      列**正確地**換指新 blob,**被取代的那顆舊 blob 從此沒人引用**,
      而 `media_artifacts` 完全沒有 GC。

    所以孤兒 = 使用者檔案的**歷史版本**,不是最新版。

    ## 為什麼還是先搬不直接刪(2026-11-20 機主拍板)

    歷史版本仍是工作產出(CC/CX 做出來的影片、報告、檔案),而 blob 檔名只是
    內容雜湊、沒有任何地方記錄它原本屬於哪個 `(session_id, source_ref)`,
    刪掉就再也認不回來。cashbox 上留一份,日後真要翻舊版找得到。
    """
    items = orphan_blobs()
    total = sum(s for _, s in items)
    dest = f"{NAS_BASE}/orphans/{time.strftime('%Y-%m-%d')}"
    print(f"孤兒 {len(items)} 檔,{human(total)}")
    print(f"目的地 {NAS_USER}@{NAS_HOST}:{dest}/")
    if not args.apply:
        print("\n(dry-run。加 --apply 才會真的搬)")
        return 0
    if not items:
        return 0
    if ssh("true").returncode != 0:
        print(f"連不上 {NAS_HOST} —— 不動任何東西", file=sys.stderr)
        return 1

    # **對帳了才刪 —— 逐檔對,不是整個目錄統計。**(理由見 send_and_verify)
    remote_size = send_and_verify(items, dest, op="orphans",
                                  copy_timeout=7200, verify_timeout=600)
    if remote_size is None:
        return 1

    # 逐檔、在 unlink **前一刻**重查活列(第三輪:bridge 的 content-addressed
    # 去重會「exists() 就跳寫、只落索引列」—— 快照式的 refs_now 查完之後,
    # 整個刪除迴圈期間都可能有新列認領這顆 blob。查詢到 unlink 之間的殘餘
    # 窗縮到微秒級,配合 bridge 端「列落地後復驗補寫」(media_artifacts),
    # 兩邊互補把競態關死)。
    deleted = freed = kept = 0
    with sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True) as conn:
        for path, size in items:
            rel = str(path.relative_to(ROOT))
            if conn.execute("SELECT 1 FROM artifacts WHERE stored_relpath = ?"
                            " AND available = 1 LIMIT 1", (rel,)).fetchone():
                kept += 1                  # 傳輸期間被索引認領了 → 放過
                continue
            if remote_size.get(rel) != size:   # 這一個檔沒對上 → 不刪它
                kept += 1
                continue
            try:
                path.unlink()
            except OSError:
                continue
            deleted += 1
            freed += size
    if kept:
        print(f"（{kept} 個未通過逐檔對帳或已被重新認領,保留不刪）")
    print(f"本機刪除 {deleted} 檔,釋出 {human(freed)}")
    return 0


# ── 水位救援:不碰 sqlite 的退路 ─────────────────────────────────────────────
#
# 預設門檻 8 GB。選這個數字的理由:bridge + hermes + Xcode build 同時在跑時
# 幾 GB 的臨時檔是常態,而 sqlite 只要幾十 MB 就開得起來 —— 8 GB 是「還有
# 從容的空間做正常清理」,不是「剛好不死」。
# 單一來源:watermark.sh 的門檻也讀同一個 env(2026-12-13 審查:之前
# sh 與 py 各寫死一份,改其中一邊另一邊不會跟)。值壞掉就退回 8:
# 門檻是清理的生死線,不能因為 env 打錯字整支炸在 import。
try:
    DEFAULT_TARGET_FREE_GB = float(os.environ.get("POCKET_MEDIA_MIN_FREE_GB", "8"))
except ValueError:
    DEFAULT_TARGET_FREE_GB = 8.0

#: `.incoming.*` 殘渣的年齡護欄。正在寫的那一個長得一模一樣,所以不准拿掉。
PARTIAL_AGE_HOURS = 6

#: rescue 第二刀只動「比這更舊」的 blob。保留天數的事歸正常路徑管,
#: rescue 是急救,不該碰到熱資料。
RESCUE_BLOB_AGE_HOURS = 24


def stale_partials(min_age_hours: int = PARTIAL_AGE_HOURS) -> list[tuple[Path, int]]:
    """中斷的擷取殘渣 `.incoming.<pid>.<tid>.<ns>`。

    **不需要索引,也不需要 cashbox** —— 這是碟滿時唯一絕對跑得動的一刀。
    這種檔名是暫時的(落盤順序是「寫 .incoming → rename」),永遠不會有
    任何索引列指向它;行程被殺或寫到一半碟滿就會留在那裡,而且
    `orphan_blobs()` 與 `media-gc-orphans.py` 都**刻意跳過**它們,所以在
    這支之前沒有任何人會清。年齡護欄照留:正在寫的那一個長得一模一樣。
    """
    cutoff = time.time() - min_age_hours * 3600
    out: list[tuple[Path, int]] = []
    if not ROOT.exists():
        return out
    for path in ROOT.rglob(".incoming.*"):
        if not path.is_file():
            continue
        try:
            st = path.stat()
        except OSError:
            continue           # 剛剛被 rename 走了 —— 預期的競態,不是錯
        if st.st_mtime <= cutoff:
            out.append((path, st.st_size))
    return out


def blobs_by_age(min_age_hours: int = RESCUE_BLOB_AGE_HOURS) -> list[tuple[Path, int, float]]:
    """所有 blob,**由舊到新**排序。純檔案系統,不開索引。"""
    cutoff = time.time() - min_age_hours * 3600
    out: list[tuple[Path, int, float]] = []
    blob_root = ROOT / "blobs"
    if not blob_root.exists():
        return out
    for path in blob_root.rglob("*"):
        if not path.is_file() or path.name.startswith(".incoming."):
            continue
        try:
            st = path.stat()
        except OSError:
            continue           # TOCTOU:bridge 24×7 在跑,檔可能剛被換掉
        if st.st_mtime > cutoff:
            continue
        out.append((path, st.st_size, st.st_mtime))
    out.sort(key=lambda t: t[2])
    return out


def rescue(args) -> int:
    """**完全不碰 sqlite** 的水位救援。碟滿時唯一跑得動的清理。

    見本檔檔頭「水位救援」那一段 —— 為什麼需要它、以及第二刀可能製造
    死連結這個刻意的取捨。

    水位已經在門檻以上就**什麼都不做並回 0**(不是失敗):它會被每半小時
    的水位 job 呼叫,常態是 no-op,不該產生告警或噪音。
    """
    target = int(args.target_free_gb * (1024 ** 3))
    before = free_bytes()
    print(f"水位:可用 {human(before)},門檻 {human(target)}")
    if before >= target:
        print("水位正常 —— 不動任何東西")
        return 0

    partials = stale_partials()
    partial_total = sum(s for _, s in partials)
    print(f"第一刀:`.incoming.*` 殘渣 {len(partials)} 檔,{human(partial_total)}"
          f"(不需索引、不需 cashbox)")

    need = target - before
    plan: list[tuple[Path, int]] = []
    if not args.partials_only and partial_total < need:
        # 只排到「剛好夠 + 10% 餘裕」為止 —— 第二刀沒有索引可查,刪越少,
        # 事後要 reconcile 的死連結越少。
        want = int((need - partial_total) * 1.1)
        got = 0
        for path, size, _ in blobs_by_age():
            if got >= want:
                break
            plan.append((path, size))
            got += size
        print(f"第二刀:最舊的 blob {len(plan)} 檔,{human(got)} → cashbox rescue/")
        if got < want:
            print(f"⚠ 排得出來的只有 {human(got)},不足 {human(want)} —— "
                  f"媒體庫不是主要佔用者,要去別處找空間")
    elif args.partials_only:
        print("第二刀:`--partials-only` 指定略過(不碰 cashbox、不碰 blob)")
    else:
        print(f"第二刀:不必動 —— 光殘渣就夠補 {human(need)}")

    if not args.apply:
        print("\n(dry-run。加 --apply 才會真的刪)")
        return 0

    freed = 0
    for path, size in partials:
        try:
            path.unlink()
        except OSError:
            continue           # 競態或權限;下一輪再說,不值得中止急救
        freed += size
    now_free = free_bytes()
    print(f"殘渣清掉 {human(freed)},現在可用 {human(now_free)}")

    if not plan or now_free >= target:
        if now_free < target:
            # **還是低於門檻就要回非 0。** 這一刀做完了但病沒好(殘渣不夠多、
            # 或 --partials-only 把 blob 那刀關掉了),回 0 就是把「清不動」
            # 粉飾成「清完了」—— 這次事故的另一半正是這個。
            print(f"⚠ 水位仍只有 {human(now_free)}(門檻 {human(target)})",
                  file=sys.stderr)
            return 1
        return 0

    if ssh("true").returncode != 0:
        # cashbox 連不上 + 水位還是低 → **這是告警,不是略過**。殘渣那一刀
        # 已經做了(上面),但剩下的不能在沒有存檔的情況下硬刪。
        print(f"連不上 {NAS_HOST},第二刀不做 —— 水位仍只有 "
              f"{human(free_bytes())}", file=sys.stderr)
        return 1

    dest = f"{NAS_BASE}/rescue/{time.strftime('%Y-%m-%d')}"
    print(f"目的地 {NAS_USER}@{NAS_HOST}:{dest}/")
    remote_size = send_and_verify(plan, dest, op="rescue",
                                  copy_timeout=7200, verify_timeout=600)
    if remote_size is None:
        return 1

    deleted = kept = 0
    for path, size in plan:
        rel = str(path.relative_to(ROOT))
        if remote_size.get(rel) != size:   # 沒對上 → 不刪它(寧可碟滿)
            kept += 1
            continue
        try:
            path.unlink()
        except OSError:
            kept += 1
            continue
        deleted += 1
        freed += size
    if kept:
        print(f"（{kept} 個未通過逐檔對帳,保留不刪）")
    after = free_bytes()
    print(f"救援完成:刪 {deleted} 檔、共釋出 {human(freed)},可用 {human(after)}")
    if deleted:
        # rescue 自己刻意不碰 sqlite,所以收尾不在這裡做;自動鏈路
        # (with_db_rescue)在重試成功後會自動跑 reconcile_missing()。
        # 手動跑 `--rescue` 的人才需要看到這一句。
        print("⚠ 第二刀沒有索引可查,可能刪到仍被引用的 blob → "
              "請接著跑本腳本 `--reconcile --apply` 收尾(自動鏈路會自己跑)")
    if after < target:
        print(f"⚠ 仍低於門檻 {human(target)}", file=sys.stderr)
        return 1
    return 0


def reconcile_missing(apply: bool) -> int:
    """自癒:把「索引說 available、本機檔案卻不在」的列收尾。

    兩種來源(2026-12-13 審查確認兩條都真實存在,且之前**沒有任何自動
    執行者**,死連結永不自癒):

      1. rescue 第二刀沒索引可查,刪到仍被引用的 blob(檔案在 cashbox 的
         `rescue/<date>/` 下)。
      2. retention 的 unlink 成功但索引 UPDATE 被例外整批 rollback
         (檔案在 cashbox 的正常歸檔位,因為刪之前逐檔對帳過)。
      3. 孤兒刀刪了、之後才有新列認領的 blob(檔案在 cashbox 的
         `orphans/<date>/` 下 —— 第三輪:漏搜這裡會把有驗過副本的 blob
         永久誤標 blob-gone,而 blob-gone 列不再被重審)。

    對每個失蹤的 rel 去 cashbox 找:正常歸檔位 → `rescue/*/` →
    `orphans/*/` → 都沒有。
    找到的標 `archived:cashbox:<實際路徑>`(跟 retention 正常路徑同格式,
    取回流程一致);真的不見的標 `missing:blob-gone`。cashbox 連不上就
    **什麼都不標**(NAS 離線 ≠ 檔案不見)、回非 0。冪等,可重複跑。
    """
    if not INDEX.exists():
        print(f"找不到索引:{INDEX}", file=sys.stderr)
        return 1
    with sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT media_id, stored_relpath, byte_size FROM artifacts"
            " WHERE available = 1 AND stored_relpath IS NOT NULL").fetchall()
    missing: dict[str, dict] = {}   # rel -> {"ids": [...], "size": byte_size}
    present: set[str] = set()       # 多列共用同一 blob,一個 rel 只 stat 一次
    for r in rows:
        rel = r["stored_relpath"]
        if rel in present:
            continue
        if rel in missing:
            missing[rel]["ids"].append(r["media_id"])
            continue
        if (ROOT / rel).exists():
            present.add(rel)
        else:
            missing[rel] = {"ids": [r["media_id"]], "size": r["byte_size"]}
    if not missing:
        print("reconcile:沒有失蹤的 blob —— 索引與磁碟一致")
        return 0
    print(f"reconcile:{len(missing)} 個 blob 失蹤"
          f"(共 {sum(len(v['ids']) for v in missing.values())} 列指向)")
    if not apply:
        print("(dry-run。加 --apply 才會改索引)")
        return 0
    if ssh("true").returncode != 0:
        print(f"連不上 {NAS_HOST} —— NAS 離線 ≠ 檔案不見,一列都不標",
              file=sys.stderr)
        return 1
    # 一條 ssh 批次找:每個候選位置(正常歸檔位 → rescue/*/ → orphans/*/)
    # 都回「路徑 + 位元組數」,**選哪個由本機比大小決定**(第四輪:rescue/
    # orphans 目錄是可中斷的 `rsync --partial` 寫的,失敗輪的截斷殘檔會以
    # 最終檔名滯留在舊日期目錄;只驗存在會把半個檔標成 archived 終態,
    # 而且 glob 字典序升冪 = 最舊的截斷檔壓過最新的好檔)。BusyBox 相容
    # (while read + for + stat -c;blob 路徑無空白,仍用 tab 分隔保險)。
    # 三個位置**一律都列舉**,不短路(第五輪:正常歸檔位本身也是
    # `rsync --partial` 寫的,截斷殘檔若佔住正常位又短路,rescue/orphans
    # 的完整副本就永遠不進候選集 → 假 blob-gone 終態)。哨兵用 if/fi 而非
    # `&&`,否則最後一輪 found=1 時整條命令以非零收尾;也**不准**在外層補
    # `; true` —— 那會把 cd 失敗(卷離線/共享改名)也洗成 exit 0,遠端查詢
    # 失敗從「報錯回 1」變成「靜默回 0 報成功」。
    remote_cmd = (
        f"cd {shlex.quote(NAS_BASE)} && while IFS= read -r f; do "
        f"found=0; "
        f"if s=$(stat -c %s \"$f\" 2>/dev/null); then "
        f"printf '%s\\t%s\\t%s\\n' \"$f\" \"$f\" \"$s\"; found=1; fi; "
        f"for h in rescue/*/\"$f\" orphans/*/\"$f\"; do "
        f"if s=$(stat -c %s \"$h\" 2>/dev/null); then "
        f"printf '%s\\t%s\\t%s\\n' \"$f\" \"$h\" \"$s\"; found=1; fi; done; "
        f"if [ \"$found\" = 0 ]; then printf '%s\\t\\t\\n' \"$f\"; fi; done")
    probe = run_command(
        ["ssh", f"{NAS_USER}@{NAS_HOST}", remote_cmd],
        input="\n".join(missing) + "\n",
        operation="archive.reconcile.probe", timeout=1200)
    if probe.returncode != 0:
        print("reconcile:遠端查詢失敗 —— 一列都不標", file=sys.stderr)
        return 1
    candidates_by_rel: dict[str, list] = {}
    answered: set[str] = set()
    for line in probe.stdout.splitlines():
        rel, _, rest = line.partition("\t")
        if rel not in missing:
            continue
        answered.add(rel)
        hit, _, s = rest.partition("\t")
        if hit:
            candidates_by_rel.setdefault(rel, []).append(
                (hit, int(s) if s.strip().isdigit() else -1))
    now = time.time()
    archived = gone = 0
    with sqlite3.connect(INDEX) as conn:
        for rel, ent in missing.items():
            ids = ent["ids"]
            if rel not in answered:
                continue   # 遠端沒回這一行(輸出被截/異常)→ 這輪不動它
            expected = ent["size"]
            cands = candidates_by_rel.get(rel, [])
            if expected is not None:
                # 大小對得上的才算副本;正常歸檔位優先,再來取**最新**日期
                # (max:日期目錄字典序 = 時間序)。全是截斷殘檔 → 誠實
                # 標 blob-gone,不准把半個檔當成歸檔成功。
                good = [h for h, s in cands if s == expected]
            else:
                # 索引沒記大小(舊列):退回存在判斷,仍取最新。
                good = [h for h, _ in cands]
            if good:
                hit = rel if rel in good else max(good)
            else:
                hit = ""
            reason = (f"archived:cashbox:{NAS_BASE}/{hit}" if hit
                      else "missing:blob-gone")
            # WHERE 帶 stored_relpath 與 available 守衛(覆核 TOCTOU):
            # SELECT 到 UPDATE 之間,同 media_id 可能被重新捕獲(換了新 blob、
            # 新檔案好端端在)—— 只准標「還指著那個失蹤 blob」的列。
            conn.executemany(
                "UPDATE artifacts SET available = 0, unavailable_reason = ?,"
                "       updated_at = ?"
                " WHERE media_id = ? AND stored_relpath = ? AND available = 1",
                [(reason, now, mid, rel) for mid in ids])
            conn.commit()
            if hit:
                archived += 1
            else:
                gone += 1
    print(f"reconcile 完成:標 archived {archived} 個 blob、blob-gone {gone} 個")
    return 0


def with_db_rescue(args, work):
    """跑 `work()`;撞到 sqlite 錯誤且**水位真的低**就先 rescue、再重試一次,
    重試成功後自動跑 reconcile 收尾。

    這是解開死結的那一段:碟滿 → sqlite 開不了 → 清不了 → 碟繼續滿。
    判斷「是不是碟滿造成的」不靠解析錯誤字串(`disk I/O error` 也可能是
    硬碟壞了),而是直接看水位 —— 水位健康時這個例外是別的病,不准亂刪檔。

    為什麼重試成功還要 reconcile(2026-12-13 審查):
    (1) rescue 第二刀可能刪了仍被引用的 blob;(2) 第一輪 work() 若是在
    unlink 之後、commit 之前炸的,UPDATE 整批 rollback,重試輪對已刪檔
    stat-fail 直接跳過 —— 兩種都留下「available=1 但檔案不在」的列,
    而離開碼是 0,沒有任何告警會促使人來跑。所以這裡自己跑。
    """
    try:
        return work()
    except sqlite3.Error as exc:
        target = int(args.target_free_gb * (1024 ** 3))
        free = free_bytes()
        print(f"索引操作失敗:{type(exc).__name__}: {exc}", file=sys.stderr)
        if free >= target:
            print(f"但可用空間還有 {human(free)}(門檻 {human(target)})—— "
                  f"這不是碟滿,不自動救援。索引本身可能壞了,人要來看。",
                  file=sys.stderr)
            return 1
        if not args.apply:
            print(f"可用空間只剩 {human(free)} —— 很可能就是碟滿。"
                  f"dry-run 不會自己動手,請跑 `--rescue --apply`。", file=sys.stderr)
            return 1
        print(f"可用空間只剩 {human(free)} → 先跑不碰 DB 的 rescue 救空間,再重試")
        if rescue(args) != 0:
            # **rescue 回非 0 也要重試。** 它的非 0 是「沒回到門檻」,而索引
            # 只要幾十 MB 就開得起來 —— 這裡的目標是解開死結,不是達標。
            print("rescue 沒把水位救回門檻,但索引可能已經開得起來 —— 仍重試一次",
                  file=sys.stderr)
        try:
            rc = work()
        except sqlite3.Error as exc2:
            print(f"rescue 之後索引還是開不起來:{type(exc2).__name__}: {exc2}",
                  file=sys.stderr)
            return 1
        try:
            rec = reconcile_missing(apply=True)
        except Exception as exc3:  # noqa: BLE001 — 收尾失敗不准掩蓋主工作結果
            print(f"reconcile 收尾炸了:{type(exc3).__name__}: {exc3}",
                  file=sys.stderr)
            rec = 1
        return rc or rec


def archive_retention(args) -> int:
    if not INDEX.exists():
        print(f"找不到索引:{INDEX}", file=sys.stderr)
        return 1

    cutoff = time.time() - args.days * 86400
    with sqlite3.connect(INDEX) as conn:
        rows = candidates(conn, cutoff)

    if args.limit:
        rows = rows[:args.limit]

    # **依 blob 去重。** blob 是內容定址,多個索引列會共用同一個
    # stored_relpath(光是空內容的 e3b0c442… 就有上千列)。原本逐列跑:第一列
    # 刪了檔,後面指同一 blob 的列 unlink 失敗算「略過」,而且那些列的
    # available 沒改 → 指向已刪的檔 = 新的死連結。2026-11-20 一次跑就製造了
    # 12,553 筆。改成:一個 blob 搬一次、刪一次,收齊所有指它的 media_id,
    # 成功後一起把它們的 available 設 0。
    #
    # 一次 stat 把「存在 + 大小」拿定(bridge 24×7 在跑,讀索引與讀磁碟之間
    # 有 TOCTOU 窗口,OSError 就當它不在、跳過)。
    blobs: dict = {}        # rel -> {"path", "size", "ids": [media_id,...]}
    for r in rows:
        rel = r["stored_relpath"]
        ent = blobs.get(rel)
        if ent is None:
            p = ROOT / rel
            try:
                size = p.stat().st_size
            except OSError:
                continue
            ent = blobs[rel] = {"path": p, "size": size, "ids": []}
        ent["ids"].append(r["media_id"])
    present = [(rel, e["path"], e["size"], e["ids"]) for rel, e in blobs.items()]
    total = sum(e["size"] for e in blobs.values())

    print(f"保留 {args.days} 天 → 可歸檔 {len(present)} 檔,{human(total)}")
    print(f"目的地 {NAS_USER}@{NAS_HOST}:{NAS_BASE}/")
    if not args.apply:
        for rel, p, size, ids in present[:5]:
            print(f"  例:{rel[-16:]:<18} {human(size):>10}  {len(ids)} 列指向")
        print("\n(dry-run。加 --apply 才會真的搬)")
        return 0

    # **「沒有東西要搬」要回 0,而且不准往下走。**(2026-12-07)
    # 往下走的話:`--files-from` 吃到一行空的清單、遠端 `xargs stat` 沒有參數
    # 直接非 0 → 「Remote verification failed」→ 回 1。wrapper 一旦改成會把
    # 非 0 當失敗(本來就該),每個「本週沒東西可搬」的禮拜一都會變成假告警,
    # 然後告警就會被當成雜訊忽略 —— 那等於沒有告警。
    if not present:
        print("沒有符合條件的成品 —— 不動任何東西(這不是失敗)")
        return 0

    if ssh("true").returncode != 0:
        print(f"連不上 {NAS_HOST} —— 不動任何東西", file=sys.stderr)
        return 1

    # **一次批次傳,不要逐檔開連線。** 原本每個檔開一條 rsync+ssh —— 2026-11-20
    # 實測 21,598 個檔只搬了 1,105 個就花 43 分鐘(全是 SSH 握手),照這速度要
    # 十幾小時。孤兒段早就用 --files-from 批次,7 天段漏抄。rsync 會自己依
    # 相對路徑在遠端建目錄(-R / --files-from 的相對結構),不必逐檔 mkdir。
    import tempfile
    listing = Path(tempfile.gettempdir()) / f"pocket-retention-archive.{os.getpid()}"
    try:
        listing.write_text(
            "\n".join(rel for rel, _, _, _ in present) + "\n",
            encoding="utf-8")
    except OSError as exc:
        # 同 send_and_verify 的護欄(覆核:retention 這份 inline 重複碼漏了)。
        # tmp 所在卷滿時 OSError 不是 sqlite3.Error,會炸穿 with_db_rescue。
        print(f"清單寫不進 {listing}({exc})—— 本機不動任何東西", file=sys.stderr)
        return 1
    try:
        send = run_command(
            ["rsync", "-a", "--partial", "--files-from", str(listing),
             str(ROOT), f"{NAS_USER}@{NAS_HOST}:{NAS_BASE}/"],
            operation="archive.retention.copy", timeout=14400)
    finally:
        listing.unlink(missing_ok=True)
    if send.returncode != 0:
        print(f"rsync 失敗,本機一個檔都沒動:\n{send.stderr[-500:]}", file=sys.stderr)
        return 1

    # 遠端對帳:一次 ssh 把清單丟上去,批次 stat 回傳每檔大小。
    # **cashbox 是 QNAP / BusyBox**(2026-11-20 實測):`xargs -d`、
    # `stat --printf` 都不支援,但 `stat -c '%n %s'` 支援且一次吃多個檔。
    # blob 路徑是 `blobs/xx/<hex>`,沒有空白,所以空白分隔解析安全。
    # xargs 預設會把 stdin 依空白/換行切成參數、自動分批,BusyBox 也通。
    rels = [rel for rel, _, _, _ in present]
    remote_cmd = (f"cd {shlex.quote(NAS_BASE)} && "
                  f"xargs stat -c '%n %s' 2>/dev/null")
    probe = run_command(
        ["ssh", f"{NAS_USER}@{NAS_HOST}", remote_cmd],
        input="\n".join(rels) + "\n", operation="archive.retention.verify", timeout=1200)
    if probe.returncode != 0:
        print("Remote verification failed; all local files retained", file=sys.stderr)
        return 1
    got = {}
    for line in probe.stdout.splitlines():
        rel, _, s = line.rpartition(" ")
        if rel and s.isdigit():
            got[rel] = int(s)

    # blob 對上就刪一次,並把**所有**指向它的列一起標 unavailable ——
    # 一個 blob 多列共用,漏改任何一列就是一條指向已刪檔的死連結。
    # 順序與交易粒度(2026-12-13 審查改):**先標索引、逐 blob commit、才刪檔**。
    # 舊順序(unlink → UPDATE,整圈一個交易)有一扇 rollback 窗:第 N 個
    # blob 的 UPDATE 撞例外(碟滿時 journal 寫入正是會炸的那種)→ 前面
    # N-1 個的標記整批 rollback,但檔案已經 unlink 了 —— N-1 條
    # available=1 指向不存在的檔,而 with_db_rescue 的重試會把這一切洗成
    # exit 0。反過來「標了才刪」最壞只是:commit 之後 unlink 失敗,列標成
    # archived 但檔案還在 —— NAS 副本這時已逐檔對帳過,reason 裡的路徑
    # 是真的,沒有死連結,只是本機多佔一個 blob 的空間。
    moved = freed = skipped = kept_live = 0
    now = time.time()
    with sqlite3.connect(INDEX) as conn:
        for rel, path, size, ids in present:
            if got.get(rel) != size:        # 沒對上 → 不刪、不改索引
                skipped += 1
                continue
            # WHERE 帶 stored_relpath/available 守衛(第三輪:candidates 到
            # 這裡隔著最長 4 小時的 rsync,期間列可能被重新捕獲改指新 blob
            # —— 無守衛會把那條活列殺掉,reason 還指著 NAS 上的舊版)。
            conn.executemany(
                "UPDATE artifacts SET available = 0, unavailable_reason = ?,"
                "       updated_at = ?"
                " WHERE media_id = ? AND stored_relpath = ? AND available = 1",
                [(f"archived:cashbox:{NAS_BASE}/{rel}", now, mid, rel)
                 for mid in ids])
            conn.commit()                   # 一個 blob 一個交易,不留 rollback 窗
            # 標完查活列才准刪(第三輪):blob 內容定址、跨列共用 —— 窗內
            # (created_at >= cutoff)的新列、或剛被重新捕獲的列可能還指著
            # 它。candidates 只撈過期列,這些活列根本不在 ids 裡;刪了就是
            # 把保留期內的成品拔掉下載連結。有活列 → 只標過期列、檔案留著,
            # 等活列自己過期的那一週再刪(NAS 這次已有驗過副本,重送是冪等)。
            if conn.execute("SELECT 1 FROM artifacts WHERE stored_relpath = ?"
                            " AND available = 1 LIMIT 1", (rel,)).fetchone():
                kept_live += 1
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass                        # 已經不在 → 標掉本來就對
            except OSError:
                skipped += 1               # 檔案留著,但 NAS 有驗過的副本,無害
                continue
            moved += 1
            freed += size

    print(f"\n完成:搬了 {moved} 個 blob,本機釋出 {human(freed)};未對上 {skipped}")
    if skipped:
        print("沒對上的**本機都還在**,索引也沒改 —— 再跑一次即可續傳。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="本機保留天數(預設 7)")
    ap.add_argument("--apply", action="store_true", help="真的搬(預設只 report)")
    ap.add_argument("--limit", type=int, default=0, help="最多處理幾個(0=不限)")
    ap.add_argument("--orphans", action="store_true",
                    help="改搬『索引完全沒有引用』的孤兒 blob(見 archive_orphans)")
    ap.add_argument("--rescue", action="store_true",
                    help="水位救援:**完全不碰 sqlite**,碟滿時唯一跑得動的清理(見檔頭)")
    ap.add_argument("--partials-only", action="store_true",
                    help="rescue 只清 `.incoming.*` 殘渣(不碰 blob、不需要 cashbox)")
    ap.add_argument("--reconcile", action="store_true",
                    help="自癒:available=1 但本機檔不在的列,去 cashbox 找到就標"
                         " archived、真不見標 blob-gone(見 reconcile_missing)")
    ap.add_argument("--target-free-gb", type=float, default=DEFAULT_TARGET_FREE_GB,
                    help=f"水位門檻 GB(預設 {DEFAULT_TARGET_FREE_GB})")
    ap.add_argument("--only-if-free-below", type=float, default=None, metavar="GB",
                    help="可用空間還高於這個數字就什麼都不做並回 0 "
                         "(給每半小時的水位 job 當閘門;launchd 自己做不到水位觸發)")
    args = ap.parse_args()

    # 水位閘門先判:它存在的理由就是讓「常態 no-op」便宜到可以每半小時跑一次,
    # 所以不准在它之前開索引或連 cashbox。
    if args.only_if_free_below is not None:
        free = free_bytes()
        if free >= args.only_if_free_below * (1024 ** 3):
            print(f"可用 {human(free)} ≥ 門檻 "
                  f"{human(args.only_if_free_below * (1024 ** 3))} —— 不動作")
            return 0
        print(f"可用 {human(free)} 已低於門檻 "
              f"{human(args.only_if_free_below * (1024 ** 3))} —— 開始清理")

    # 進程鎖:只有會動東西的跑法才拿(dry-run 唯讀,隨便並行)。
    # 水位閘門之後、開索引/連 cashbox 之前 —— 讓路那條路徑也要便宜。
    #
    # **殘渣刀(--rescue --partials-only)豁免**(覆核):它只 unlink
    # `.incoming.*`,而其他每條路徑都刻意跳過 .incoming.*(orphan_blobs、
    # blobs_by_age 都濾掉,retention 的清單來自索引列),零衝突;它又是
    # watermark 在 NAS 離線/wrapper 失效時的最後一招 —— weekly 的 retention
    # rsync 一持鎖就是幾小時,把這一刀也擋住等於碟滿急救被鎖餓死。
    exempt = args.rescue and args.partials_only
    if args.apply and not exempt and not acquire_lock():
        print("另一個清理實例持鎖中 —— 這輪讓路(不是失敗;它正在做同一件事)")
        return 0

    if args.reconcile:
        return reconcile_missing(apply=args.apply)
    if args.rescue:
        return rescue(args)        # 刻意不包 with_db_rescue:它就是那條退路

    def heal(rc: int) -> int:
        """健康路徑的收尾自癒(覆核:reconcile 只掛在 with_db_rescue 的
        「重試成功」一條路,錯過一次死連結就永不自癒 —— 所以每次 --apply
        的正常清理尾巴都跑一次;沒有失蹤 blob 時一毛錢都不花)。"""
        if not args.apply:
            return rc
        try:
            rec = reconcile_missing(apply=True)
        except Exception as exc:  # noqa: BLE001 — 收尾失敗不准掩蓋主工作結果
            print(f"reconcile 收尾炸了:{type(exc).__name__}: {exc}",
                  file=sys.stderr)
            rec = 1
        return rc or rec

    if args.orphans:
        return heal(with_db_rescue(args, lambda: archive_orphans(args)))
    return heal(with_db_rescue(args, lambda: archive_retention(args)))


if __name__ == "__main__":
    sys.exit(main())
