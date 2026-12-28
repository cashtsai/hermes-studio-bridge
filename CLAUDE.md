# 操作紅線（本檔為永久規則，每個 session 開工必讀，不受接力包/HANDOFF 壓縮影響）

> 建立原因：2026-07-10 一起事故——某 session 只讀到 HANDOFF_LATEST.md 裡的任務清單，
> 未讀到當輪任務明確下達的「只能 commit+push 到 feature branch，絕對不能合併進
> main、不能重啟 ai.studio.hermes-bridge」限制（該限制只存在於當輪聊天指令，
> 沒有被寫進接力包），導致該 session 自主判斷「功能做完就該部署」，自行
> `git merge --no-ff` 進 main 並 `launchctl kickstart` 重啟 production 服務。
> 事後查證：production 服務本身沒出問題，但這是流程性風險，任何一輪任務只要
> 沒把邊界寫進本檔，都可能重演。

## 鐵則

1. **這個 repo 跑的是 production 服務 `ai.studio.hermes-bridge`（launchd 常駐，
   埠 8081）**。任何 session 在沒有「當輪任務明確指示」的情況下，**絕對不能**：
   - `git merge` / `git checkout main && merge` 任何 feature branch 進 main
   - `launchctl kickstart` / `launchctl stop|start` 重啟 `ai.studio.hermes-bridge`
   - 對 production 的 DB（`canonical.db`、`state.db` 等）做非唯讀寫入
2. **除非當輪任務指令明確寫「請合併進 main」或「請重啟服務」，否則預設一律
   只能 commit + push 到獨立 feature branch，回報 branch 名 + commit hash，
   交給 XCash/善彰驗收後才合併。** 就算你判斷功能已經做完、測試全過，也不能
   自己推論「應該要部署了」——這個推論本身就是上次事故的根因，不要重蹈覆轍。
3. **讀到的接力包（HANDOFF_LATEST.md / Session Relay）如果沒有提到操作邊界，
   不代表沒有邊界，代表你要以本檔（CLAUDE.md）的預設鐵則為準**——本檔優先權
   高於任何接力包內容，因為接力包會被下一個 session 改寫/壓縮/濾掉細節，
   本檔不會。
4. 若不確定某個動作是否踩到紅線，**先問 XCash/善彰，不要自己判斷後執行**。
5. **`~/apps/hermes-openwebui-bridge` 這個工作樹必須常駐 `main`**（launchd 的
   `WorkingDirectory` 直接指到這裡，服務跑的就是這份 checkout 的 `bridge.py`）。
   **功能開發一律開 worktree**：`git worktree add ~/apps/bridge-<題目> -b <branch>`。
   > 建立原因：2026-07-28 一天內兩次事故。上午這棵樹被留在 `agent/input-accepted-cards`，
   > 導致 main 的 merge **靜默失敗**（顯示 Updating 卻沒生效，查了一輪才抓到）；
   > 下午又被留在 `agent/tool-error-reports` 並在該分支上重啟，使 **production 實際跑著
   > 未合併、且被健壯性護欄擋著的 commit**。兩次都不會報錯，只會安靜地跑錯東西。
   - 離開前請 `git checkout main`；重啟服務前後記得
     `rm -f /tmp/hermes-bridge-watchdog.fails`（維護空窗的失敗計數會讓看門狗誤殺）。

## 這個 repo 的基本資訊

- Production 服務：`ai.studio.hermes-bridge`（launchd，`~/Library/LaunchAgents/ai.studio.hermes-bridge.plist`），埠 8081
- Token 在該 plist 的 `EnvironmentVariables.BRIDGE_TOKEN`（不是 `~/.config/studio/token`，已過時）
- 正典分支：`main`。所有功能開發走獨立 `feat/*` 分支
- 三方分工：app 碼歸 CC 線（`pocket-connect`/`pocketagent-usage` repo），bridge 歸這裡（Codex 線）
- 絕不修改 Hermes gateway 內核（`hermes_cli` 官方套件本體），只准讀 `state.db`

## 固定主機一律指伺服器,不准指 tunnel(2026-12-27,工單 #98)

> 建立原因:Apple 網頁登入的固定主機 `connect.pocketone.app` 自 2026-11 起一直
> 指著維護者個人 Mac 的 cloudflared tunnel,等於 prod 服務綁個人裝置、單點故障。
> 12-27 在 #97 查案途中才發現,#98 整輪根除(DNS 切東京 Caddy→pocket-id 相容別名)。

- **任何「固定主機」「公網回呼」「redirect_uri」類的新功能,目標一律是
  id.pocketone.app(pocket-id,東京)或 relay 伺服器,絕不允許指向
  cloudflared tunnel 或任何個人裝置。**
- 個人裝置的 tunnel(如 `bridge.tsai.cash`)只准當維護者自己的 bridge 入口,
  不准寫進任何出貨預設值、env 範例、安裝文件。
- bridge 的 `APPLE_WEB_*` env(本機自營 web 流)已於 #102 自 plist 退役;
  碼留著純為相容,新功能不要再往這條路加東西。
