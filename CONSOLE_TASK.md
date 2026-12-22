# CONSOLE_TASK:Console 對標 Open WebUI 三包補強(工單 #30)

> 交辦單。機主 2026-12-22 拍板「三包全下」。執刀:Pocket-branch。
> 發包:Pocket-Main(cc2 主線)。工單:https://admin.pocketone.app/?ticket=30

## 0. 紅線(先讀,違反即事故)

1. **只在本 worktree(`~/apps/bridge-console-catchup`,分支 `feat/console-owui-catchup`)工作。絕不碰 `~/apps/hermes-openwebui-bridge` 主樹。**
2. **絕不 merge 進 main、絕不重啟 `ai.studio.hermes-bridge`。** 合併重啟由 Pocket-Main 另拿機主口令。你的終點=commit+push 本分支。
3. production DB 只讀;不改 hermes_cli 官方套件;`~/apps/pocketagent` 不碰。
4. commit 訊息結尾加:`Co-Authored-By: Claude Fable 5 <noreply@anthropic.com>`
5. 全量測試用 `scripts/run-tests.sh`(沙箱外跑;直接 pytest 會有假紅)。基線=全綠。
6. 棘輪:`scripts/ratchet/check.py` 不得變差。

## 1. 背景

Console=bridge 自帶的 web 控制台,前端在 `static/console/`:原生 JS 無框架單頁 app,約 4,500 行。主檔:
- `app.js` ~2,638 行(卡片流/會話列表/輸入/審批/設定)
- `ops.js` ~441 行(檔案/變更/終端機/記憶四分頁)
- `md.js` ~260 行(markdown 渲染)、`transcript.js` ~176 行
- `sse.js`(接 `/app/v2/events` 事件流)+ 其他小 JS + CSS ~970 行

已有:卡片流+SSE 即時更新、審批中心(批次+a/d 快捷鍵)、⌘K 命令面板、PWA、附件拖放、三主題、桌面通知。

機主要求對標 Open WebUI(0.14.3)桌機版,補強三包共 11 項。研究結論與取捨已拍板,照做即可;**刻意不跟**的(多模型並答/模型市集/RAG 知識庫/Channels/圖像生成/編輯已送訊息原地分支)不要擅自加。

後端:bridge 的 `/app/v2/*` API(worktree 內 `cc_sdk.py`/`bridge.py`)。B7 已把 usage/transcript 補進 cc2 列與 status,用量資料後端已有。新端點可以加,但保持 v2 風格+守門一致(參考既有 `_V2_SESSION_OPS` 模式)。

## 2. 規格(三包 11 項)

### 第一包:便宜高感(先做,純增量不動底盤)

**P1-1 對話內容全文搜尋**
- 現況:搜尋只比會話標題/ID。
- 要求:⌘K 或搜尋框可搜「對話內容」,命中顯示會話+該訊息片段(高亮關鍵字),點擊跳轉該會話並捲到該訊息。
- 後端:加 v2 端點掃 transcript(server 端搜,別把全部 transcript 拉到前端)。注意 transcript 可能很大,限制回傳條數+逐會話懶掃。

**P1-2 封存清單與復原**
- 現況:封存是單程票,封存後看不到也救不回。
- 要求:側欄「已封存」區(可收合),列封存會話,一鍵復原;封存/復原都走伺服器端狀態。

**P1-3 用量儀表拆分**
- 現況:只有今日一行總量。
- 要求:設定/用量頁拆「依 session」「依模型」兩個維度+最近 7 日趨勢(簡單 bar/sparkline 即可,不引大型圖表庫)。資料源=B7 之後 status/list 已帶的 usage;不足的話後端補聚合端點。

**P1-4 程式碼語法上色**
- md.js 的 code block 接 highlight.js(vendor 進 repo,不走 CDN——console 可能離線/內網用)。常用語言夠用即可(js/ts/python/swift/kotlin/bash/json/yaml/html/css/sql/diff)。主題跟三主題聯動。

### 底盤整理(第一包完成後、第二包動工前)

- 按 pocket-cis / design.pocketone.app 的 design token 整一次 console CSS:色票/圓角/間距/字級改用 token 變數,砍土炮硬編碼。
- 不做視覺大改版,只做 token 化+明顯不一致處對齊。三主題行為不得退步。

### 第二包:組織面

**P2-1 資料夾/專案分組**
- 會話可歸入資料夾;資料夾與 workdir 對齊(同 workdir 的會話預設同組,可手動移)。伺服器端持久化(bridge 側存,別只放 localStorage)。
- 資料夾可設共用預設(新會話繼承該資料夾 workdir)。

**P2-2 釘選上伺服器**
- 現況:pin 只在 localStorage,換裝置就丟。
- 要求:pin 狀態存伺服器,跨裝置一致。沿用現有 UI。

**P2-3 Prompt 快捷庫**
- 輸入框打 `/` 叫出模板選單(自訂常用 prompt,支援 `{{變數}}` 占位,選後游標停在第一個占位)。模板存伺服器端。

**P2-4 對話匯出 Markdown**
- 會話選單加「匯出 MD」:整段對話(含角色標記/時間戳)產出 .md 下載。純前端由 transcript 組即可。

### 第三包:管理+輸入輸出

**P3-1 裝置/token 清單+撤銷**
- 列出已登入裝置/token(建立時間/最後使用/UA),可逐一撤銷。後端看 bridge 既有 token 機制,缺欄位就補(存 last_seen/UA)。
- 這項動到 auth 面,格外小心:撤銷只能撤別人,不能把自己當下這顆撤掉後鎖死(撤自己要二次確認+明示會登出)。

**P3-2 語音輸入**
- 輸入框加麥克風鈕:Web Speech API(webkitSpeechRecognition)優先,zh-TW+en。不可用時隱藏按鈕(勿爆錯)。不自建 STT 服務。

**P3-3 Mermaid/LaTeX 渲染**
- md.js:```mermaid code block 用 mermaid.js 渲染;行內/區塊 LaTeX 用 KaTeX。兩者 vendor 進 repo,lazy load(沒遇到才不載)。渲染失敗要優雅退回原始碼文字,不可炸版面。

## 3. 施工順序與節奏

1. 第一包(P1-1→P1-4)→ commit+push,附錄記進度
2. 底盤 CIS token 整理 → commit+push
3. 第二包(P2-1→P2-4)→ commit+push
4. 第三包(P3-1→P3-3)→ commit+push
5. 全量 `scripts/run-tests.sh` 綠+棘輪不變差 → 完工回報

- 每「項」至少一個獨立 commit,訊息講清楚動了什麼。
- **每完成一包就 push**,並把進度寫進本檔「附錄:施工紀錄」——你的 context 可能爆,接手的 session 要能只讀本檔就續工。
- 新增後端端點要配測試(照 tests/ 既有樣式);前端無測試框架,自驗=手動煙霧(可起本機 bridge 於非正式 port 驗,**不許動正式行程**)。
- 判斷不了的設計分歧:記進附錄「待裁決」,先跳過做下一項,別停工等人。

## 4. 完工回報(必做)

全部完成(或卡死需要人)時,POST 喚醒 Pocket-Main:

```bash
TOKEN=$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:BRIDGE_TOKEN' ~/Library/LaunchAgents/ai.studio.hermes-bridge.plist)
curl -s -X POST http://127.0.0.1:8081/app/v2/sessions/claude_code:Pocket-Main/input \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text":"【CONSOLE 三包回報】feat/console-owui-catchup 完工/狀態:<一句話>。最後 commit <sha>,run-tests <結果>。細節見 ~/apps/bridge-console-catchup/CONSOLE_TASK.md 附錄。"}'
```

## 附錄:施工紀錄(執刀者逐包更新)

(尚未開工)
