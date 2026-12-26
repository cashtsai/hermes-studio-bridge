#!/bin/bash
# 原子重啟 bridge + 開 POCKET_AGENT_LOGIN_IN_APP=1(2026-11-29 合啟出配套)。
# 紅線 8:bootout+bootstrap 必須原子、驗狀態不驗 exit code、失敗自動回滾。
# ⚠️ 請在 Mac 本機終端機跑,不要透過 Pocket 的 `!`(重啟期間 `!` 管道會斷)。
set -u
PLIST=~/Library/LaunchAgents/ai.studio.hermes-bridge.plist
# uid 不寫死:這台是 502,但錯的 domain(例如 gui/501,那是沒有 GUI session
# 的 migrationadmin)會以 exit 112「Could not find domain」收場 —— 錯誤訊息裡
# 完全不會提到重啟,很容易被略過,然後以為自己重啟過了。
DOMAIN=gui/$(id -u)
LABEL=$DOMAIN/ai.studio.hermes-bridge
BACKUP=$(mktemp /tmp/hermes-bridge-plist-backup.XXXXXX)   # macOS mktemp:X 必須在結尾

cp "$PLIST" "$BACKUP" || { echo "❌ 備份 plist 失敗,中止(什麼都沒動)"; exit 1; }

# 冪等:已有旗標就只改值,沒有就新增
if /usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:POCKET_AGENT_LOGIN_IN_APP" "$PLIST" >/dev/null 2>&1; then
  /usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:POCKET_AGENT_LOGIN_IN_APP 1" "$PLIST"
else
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:POCKET_AGENT_LOGIN_IN_APP string 1" "$PLIST"
fi
plutil -lint "$PLIST" >/dev/null || { echo "❌ plist 改壞了,回滾、不重啟"; cp "$BACKUP" "$PLIST"; exit 1; }

verify() {  # 驗「狀態」:launchctl 看得到 + /health 真的 200
  for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 2
    launchctl print "$LABEL" >/dev/null 2>&1 \
      && [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8081/health)" = "200" ] \
      && return 0
  done
  return 1
}

launchctl bootout "$LABEL" 2>/dev/null
sleep 4   # bootout 是異步的:不等它收乾淨,bootstrap 會吃 I/O error(11-21 connect 正名教訓)
launchctl bootstrap "$DOMAIN" "$PLIST"
if verify; then
  rm -f /tmp/hermes-bridge-watchdog.fails "$BACKUP"
  echo "✅ bridge 已帶新旗標重啟,/health 200,watchdog 計數已清"
  exit 0
fi

echo "⚠️ 新 plist 啟不來,回滾原 plist 重新 bootstrap…"
cp "$BACKUP" "$PLIST"
launchctl bootout "$LABEL" 2>/dev/null
sleep 4
launchctl bootstrap "$DOMAIN" "$PLIST"
if verify; then
  rm -f /tmp/hermes-bridge-watchdog.fails
  echo "🟡 已回滾到原設定並復活(/health 200);旗標沒開成,plist 備份在 $BACKUP"
  exit 1
fi
echo "❌ 回滾後仍起不來!手動處理:launchctl bootstrap $DOMAIN $PLIST;備份在 $BACKUP"
exit 2
