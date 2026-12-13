#!/bin/sh
# 看水位的媒體庫清理觸發器 —— 每 30 分鐘問一次「還剩多少空間」。
#
# ## 為什麼需要它(2026-12-07 事故)
#
# 原本清理只有一個時間點:`com.cashcamp.pocket-media-archive.weekly`,
# **禮拜一 04:10**。媒體庫是無上限成長的,一週之內把 118 MiB 以外的空間吃完
# 完全有可能 —— 而那一刻清理程式自己也動不了(碟滿 → sqlite 開不起來 →
# 清不了 → 碟繼續滿)。「每週一次」這個節奏本身就是風險。
#
# ## 為什麼是 StartInterval + 腳本判斷,不是別的
#
# launchd 的 `StartCalendarInterval` 只會看日曆,**沒有任何水位/磁碟事件觸發**:
#
#   · `WatchPaths` / `QueueDirectories` 看的是「某個路徑變了」,不是「剩多少」。
#     指著媒體庫只會在每次 bridge 寫檔時狂叫,等於沒有門檻。
#   · `StartOnMount` 只在掛載新卷時觸發,跟剩餘空間無關。
#   · DiskArbitration / FSEvents 也沒有「低水位」通知可訂閱(macOS 自己的
#     「磁碟幾乎已滿」是 Finder 層的 UI,不是給 agent 用的 API)。
#   · 常駐一隻自己睡醒看水位的 daemon:多一個要顧的行程、要自癒、要監控 ——
#     為了一個 `df` 不值得。
#
# 所以結論是**最笨但最可靠的那個**:launchd 每 30 分鐘叫一次,水位還健康就
# 立刻回 0 走人(一次 `df`,不開索引、不連 cashbox,便宜到可以常跑)。這也是
# 唯一一種「launchd 睡著/機器休眠也不會漏掉」的寫法:StartInterval 的 job
# 醒來會補跑一次。
#
# ## 它跟每週那隻的關係(2026-12-13 審查改)
#
# 這支只是**觸發器**:正常清理(壓艙石 → 孤兒 → 保留 N 天)寫在
# `~/bin/pocket-media-archive-weekly` 裡,水位低於門檻時原封不動地叫它。
# 兩個 job 的互斥**不在 launchd 也不在 wrapper**(label 不同,launchd 不會
# 序列化;wrapper 沒有鎖 —— 之前這裡宣稱「wrapper 自己拿鎖」是錯的),
# 而在 python 腳本自己的 flock:兩隻殊途同歸都走到它,誰後到誰讓路。
#
# wrapper 的「cashbox 連不上 → exit 0」是**每週節奏的語意**(計畫性跳過,
# 下週再試)。對水位觸發的這支,那個 0 是毒藥:碟已經低於門檻、NAS 又剛好
# 離線時,照單全收就是每 30 分鐘記一次成功、碟繼續滿 —— 12-07 的原樣重演。
# 所以這支**不信 wrapper 的離開碼,自己收尾再量一次水位**:
#
#   1. 還是低 → 跑 python 的 `--rescue --partials-only --apply`
#      (清 `.incoming.*` 殘渣:不碰索引、不碰 cashbox、不刪 blob,
#      是 NAS 離線時唯一還能安全做的事)。
#   2. 再量一次,仍低於門檻 → **exit 2**。水位沒救回來就是沒救回來,
#      誰的鍋都一樣要告警。
#
# ## 量哪個卷(2026-12-13 審查改)
#
# 量**媒體庫所在的卷**(POCKET_MEDIA_DIR,預設 ~/.pocket/media-artifacts),
# 不是 `/`:python 閘門(free_bytes)量的就是它,兩邊量不同卷會在
# 外接卷/未來搬家時分岔 —— sh 說低、python 說高,每 30 分鐘白跑一次全套。
#
# ## 安裝(會**取代**既有的同 label job:~/bin 版門檻/路徑已與本檔分岔)
#
# plist 用 __TOKEN__ 佔位(公開 repo 不帶私有路徑,同 ai.studio.hermes-bridge.plist
# 慣例),安裝時 sed 填值:
#
#   launchctl bootout gui/$(id -u)/com.cashcamp.pocket-media-archive.watermark 2>/dev/null
#   sed -e "s|__POCKET_BRIDGE_ROOT__|$HOME/apps/hermes-openwebui-bridge|g" \
#       -e "s|__HOME__|$HOME|g" \
#       deploy/com.cashcamp.pocket-media-archive.watermark.plist \
#       > ~/Library/LaunchAgents/com.cashcamp.pocket-media-archive.watermark.plist
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cashcamp.pocket-media-archive.watermark.plist
#
# 離開碼:0 = 水位健康(什麼都沒做)或清理後回到門檻之上;
# 非 0 = **水位沒救回來**(launchd 會在 `launchctl print` 的 last exit code
# 留下來,這就是告警)。
set -u

MIN_FREE_GB=${POCKET_MEDIA_MIN_FREE_GB:-8}
case "$MIN_FREE_GB" in ''|*[!0-9]*) MIN_FREE_GB=8;; esac   # 門檻打壞字 → 退回 8,不准炸
export POCKET_MEDIA_MIN_FREE_GB="$MIN_FREE_GB"   # python 端門檻同源(單一來源)
MEDIA_DIR=${POCKET_MEDIA_DIR:-$HOME/.pocket/media-artifacts}
WRAPPER=${POCKET_MEDIA_ARCHIVE_WRAPPER:-$HOME/bin/pocket-media-archive-weekly}
PY=${POCKET_ARCHIVE_PY:-$HOME/apps/hermes-agent/runtime/venv/bin/python}
SCRIPT=${POCKET_ARCHIVE_SCRIPT:-$HOME/apps/hermes-openwebui-bridge/deploy/media-archive-to-cashbox.py}
LOG=${POCKET_MEDIA_ARCHIVE_LOG:-$HOME/Library/Logs/pocket-media-archive/watermark.log}
mkdir -p "$(dirname "$LOG")"

# 可用 GB:量媒體庫所在的卷。目錄還不存在(全新機器)就退回 $HOME 所在卷。
# 用 df 不用 python:這支要在「碟滿、什麼都怪怪的」時候跑得動,
# 少一個 venv 依賴就少一條會斷的鏈。
free_gb() {
    d="$MEDIA_DIR"
    [ -e "$d" ] || d="$HOME"
    df -g "$d" | awk 'NR==2 {print $4}'
}

free=$(free_gb)
case "$free" in
    ''|*[!0-9]*)
        echo "$(date '+%F %T') df 讀不出可用空間(得到 '$free')—— 當成要清理" >> "$LOG"
        free=0
        ;;
esac

if [ "$free" -ge "$MIN_FREE_GB" ]; then
    # 常態路徑:什麼都不做,也**不寫 log**(每 30 分鐘一行會把真正的事件淹掉)。
    exit 0
fi

echo "$(date '+%F %T') 可用 ${free}G < 門檻 ${MIN_FREE_GB}G —— 叫清理" >> "$LOG"
if [ ! -x "$WRAPPER" ]; then
    echo "$(date '+%F %T') 找不到可執行的 $WRAPPER —— 水位低卻沒人能清,這是告警" >> "$LOG"
    exit 1
fi

"$WRAPPER"
rc=$?
free=$(free_gb)
echo "$(date '+%F %T') wrapper 結束 exit=$rc,可用 ${free}G" >> "$LOG"

# 不信 wrapper 的離開碼(理由見檔頭):自己再量一次水位。
case "$free" in ''|*[!0-9]*) free=0;; esac
if [ "$free" -ge "$MIN_FREE_GB" ]; then
    exit 0
fi

# 還是低 → 最後一招:清殘渣(不碰索引、不碰 cashbox、不刪 blob)。
if [ -x "$PY" ] && [ -f "$SCRIPT" ]; then
    "$PY" "$SCRIPT" --rescue --partials-only --apply >> "$LOG" 2>&1
    free=$(free_gb)
    case "$free" in ''|*[!0-9]*) free=0;; esac
    echo "$(date '+%F %T') 殘渣刀後可用 ${free}G" >> "$LOG"
    [ "$free" -ge "$MIN_FREE_GB" ] && exit 0
fi

echo "$(date '+%F %T') ⚠ 水位沒救回來(${free}G < ${MIN_FREE_GB}G)—— exit 2 告警" >> "$LOG"
exit 2
