# P6 刪碼刀交辦單(2026-12-22,發包人:Pocket-Main)

## 背景與拍板
- 12-21 技術債審計,機主拍板:CC 雙後端收斂到 cc2(SDK),走 P0→P6。
- P0-P4 已完成:8 條日用 session 全遷 cc2,tmux CC session 已歸零(12-21 23:28)。
- P5 soak 觀察中,**12-23 23:28 到期**。本刀單=P6:刪 bridge 的 tmux CC 後端碼。
- 審計估算:bridge 淨刪約 6,800 行(生態圈 ccsess/launchd/relay 另計,不在本包)。

## 紅線(repo CLAUDE.md 鐵則,重申)
1. **只准在本 worktree(chore/p6-remove-tmux-cc)commit+push,絕不 merge 進 main,絕不重啟 ai.studio.hermes-bridge。** 合併要等 soak 到期+機主口令,由主線(Pocket-Main)執行。
2. `~/apps/hermes-openwebui-bridge` 主樹不准碰。
3. production DB 只讀。

## 範圍
**刪(CC 的 tmux 後端)**:
- `_cc_conf_rows` / `~/.config/ccsess/sessions.conf` 解析與所有消費點。
- `/ccsessions` 系列端點的 tmux 分支(cc2 分支保留);`_cc_backend` 回 "cc" 的那條路。
- tmux send-keys 驅動 CC 的所有碼(送訊息、Enter 補按、AskUserQuestion TUI 驅動、scrollback 擷取、`cc_input_not_accepted` 偵測等)。
- `_V2_SESSION_OPS` 各 op 的 tmux 格(保留 graceful 404 的語意可改為直接拿掉 claude_code 的 tmux 分流)。
- `_v2_card_source` / 列表去重 / `_pocket_bind_cc_source` 的 tmux 判斷與撞名規則(「tmux 優先」規則整條退役)。
- 相關測試:刪 tmux 路徑測試,保留並修綠 cc2 測試;`_V2_OPS_KNOWN_GAPS` 同步清理。

**不刪(容易誤傷,逐條確認)**:
- **終端機持久化的 tmux**(terminal 能力,health `capabilities.terminal`)——與 CC 後端無關,整套保留。
- cc2(cc_sdk.py)全部。
- codex/其他 provider 的任何東西。
- 旗標 `CC_LIST_INCLUDES_CC2` / `CC_NEW_SESSIONS_BACKEND` 可收斂為恆真,但要保留讀取點的向後相容(env 還在 plist 裡)。

## 方法
1. 先盤點:`grep -n` tmux/ccsess/sessions.conf 在 bridge.py 的全部出現點,分類「CC 後端」vs「終端機」,把清單寫進本檔附錄再動刀。
2. 分批刪,每批跑 `scripts/run-tests.sh`(全量 271 檔;既有紅基線見 main 近況,branch 紅名單必須 ⊆ main 紅名單)。
3. `scripts/ratchet/check.py` 無新違規(刪碼通常讓棘輪變好)。
4. commit 訊息寫清楚每批刪了什麼;最後回報淨刪行數。

## 完成回報
push 分支後,用 bridge API 叫醒發包人(token 讀 `~/Library/LaunchAgents/ai.studio.hermes-bridge.plist` 的 `EnvironmentVariables.BRIDGE_TOKEN`):

```
curl -s -X POST http://127.0.0.1:8081/app/v2/sessions/claude_code:Pocket-Main/input \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text":"【P6 回報】chore/p6-remove-tmux-cc 完工:<commit> 淨刪 <n> 行,測試 <綠/紅名單>,棘輪乾淨。"}'
```
