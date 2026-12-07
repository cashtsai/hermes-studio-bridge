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
# 所以結論是**最笨但最可靠的那個**:launchd 每 30 分鐘叫一次,
# `--only-if-free-below` 當閘門,水位還健康就立刻回 0 走人(一次 `statvfs`,
# 不開索引、不連 cashbox,便宜到可以常跑)。這也是唯一一種「launchd 睡著/
# 機器休眠也不會漏掉」的寫法:StartInterval 的 job 醒來會補跑一次。
#
# ## 它跟每週那隻的關係
#
# 這支只是**觸發器**:真正的清理順序(救援 → 孤兒 → 保留 N 天 → 反向對帳)
# 只有一份,寫在 `~/bin/pocket-media-archive-weekly` 裡。這支在水位低於門檻時
# 原封不動地叫它,所以兩個 job 永遠做同一件事、鎖也是同一把(wrapper 自己
# 拿鎖,兩隻不會互踩)。
#
# ## 安裝
#
#   cp deploy/com.cashcamp.pocket-media-archive.watermark.plist ~/Library/LaunchAgents/
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cashcamp.pocket-media-archive.watermark.plist
#
# 離開碼:0 = 水位健康(什麼都沒做)或清理成功;非 0 = 清理失敗(launchd 會
# 在 `launchctl print` 的 last exit code 留下來,這就是告警)。
set -u

MIN_FREE_GB=${POCKET_MEDIA_MIN_FREE_GB:-8}
WRAPPER=${POCKET_MEDIA_ARCHIVE_WRAPPER:-$HOME/bin/pocket-media-archive-weekly}
LOG=${POCKET_MEDIA_ARCHIVE_LOG:-$HOME/Library/Logs/pocket-media-archive/watermark.log}
mkdir -p "$(dirname "$LOG")"

# 可用 GB。用 df 不用 python:這支要在「碟滿、什麼都怪怪的」時候跑得動,
# 少一個 venv 依賴就少一條會斷的鏈。
free_gb=$(df -g / | awk 'NR==2 {print $4}')
case "$free_gb" in
    ''|*[!0-9]*)
        echo "$(date '+%F %T') df 讀不出可用空間(得到 '$free_gb')—— 當成要清理" >> "$LOG"
        free_gb=0
        ;;
esac

if [ "$free_gb" -ge "$MIN_FREE_GB" ]; then
    # 常態路徑:什麼都不做,也**不寫 log**(每 30 分鐘一行會把真正的事件淹掉)。
    exit 0
fi

echo "$(date '+%F %T') 可用 ${free_gb}G < 門檻 ${MIN_FREE_GB}G —— 叫清理" >> "$LOG"
if [ ! -x "$WRAPPER" ]; then
    echo "$(date '+%F %T') 找不到可執行的 $WRAPPER —— 水位低卻沒人能清,這是告警" >> "$LOG"
    exit 1
fi

"$WRAPPER"
rc=$?
echo "$(date '+%F %T') 清理結束,exit=$rc(可用 $(df -g / | awk 'NR==2 {print $4}')G)" >> "$LOG"
exit $rc
