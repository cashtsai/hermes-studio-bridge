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

---

# 附錄 A:動刀前盤點(2026-12-22,執刀 Pocket-branch)

母數:`bridge.py` 46,289 行,`tmux|ccsess|sessions.conf|send-keys` 共 **500 處、
散在 179 個函式**(含模組層常數被歸到前一個 def 的誤差)。

## A-1 ⚠️ 不准刪(逐條查證過,全是誤傷高風險區)

| 符號 | 行 | 為什麼留 |
|---|---|---|
| `TMUX_BIN` | 18655 | **終端機**(`_terminal_tmux_bin` L15960)與 `_host_capabilities`(L42383)都讀它。雖然定義在 CC 區塊裡,是共用常數。 |
| `_tmux_run` | 18747 | 看似 CC 專用,實際是**通用 tmux runner**,`_tmux_alive` 靠它,而 `_tmux_alive` 是終端機的依賴(見下)。保留。 |
| `_tmux_alive` | 19295 | **`app_v1_terminal` L16089 在用**:`?session=<name>` 若已有同名 tmux session 就直接 attach 進去(ccsess 建的 "Ops"/"FLiPER" 也吃這條)。這是終端機能力,不是 CC 後端。 |
| `_tmux_installed` / `_tmux_missing_note` | 18723/18727 | `_tmux_run` 的缺件處理路徑會呼叫 `_tmux_missing_note`;`_tmux_installed` 隨 `_require_tmux` 一起評估(見 A-2)。 |
| `_terminal_*` 全家 | 15955–16130 | 交辦單明列不刪。 |
| `/ccsessions/_hook` + `_cc_hook_*` | 23217 起 | **cc2 也在用**(production log 可見 cc2 session 的 `cc_hook_state`)。不刪,但名稱解析要從 conf 改接 cc2 registry(A-3)。 |
| jsonl 讀取家族:`_cc_project_dir` / `_cc_latest_jsonl` / `_cc_session_jsonl` / `_cc_context_usage*` / `_cc_cum_*` / `_cc_tail_preview` / `_cc_last_activity` / `_cc_session_head` / `_cc_scan_jsonl` / `_fmt_cc_event` / `_blocks_text` | 18800–20000 | 讀的是 Claude Code 的 transcript,與後端是 tmux 還是 SDK 無關;cc2 的列表/歷史/用量都吃它。 |
| sid pin 家族:`_cc_valid_sid` / `_cc_name_for_sid` / `_cc_note_sid` / `_cc_cache_sid` / `_cc_write_resume_pin` / `_cc_remote_control_pin_path` / `_cc_write_remote_control_pin` / `_cc_remote_resume_argv` / `_cc_remote_debug_path` | 18825–18972 | cc2 的 RC 保母(`cc_sdk._spawn_rc`)與 resume pin 走同一組檔案。 |
| `cc_sdk.py` 全檔 | — | 交辦單明列不刪。 |

## A-2 ✂️ 整支刪(只為 tmux CC 後端而存在)

- **ccsess 設定檔層**:`_cc_conf_rows` / `_cc_conf_backup` / `_cc_conf_mutate` /
  `_cc_conf_upsert` / `_cc_conf_adopt` / `_cc_conf_release` / `_cc_conf_workdir` /
  `CCSESS_CONF`、`_resolve_ccsess`、`_run_ccsess`。
- **原生 spawn 層**:`_cc_native` / `_cc_native_launch` / `_cc_native_claude_cmd` /
  `_cc_native_trust_unblock` / `_cc_native_hooks` / `_cc_cli_version` /
  `_cc_spawn_flags` / `_pretrust_claude_dir` / `_cc_wait_ready` / `_require_tmux`。
- **pane 驅動層**:`_tmux_run_stdin` / `_tmux_capture_cached` / `_tmux_pane_title_cached` /
  `_cc_capture_pane_fresh` / `_cc_console_pane` / `_cc_ghostless_pane` /
  `_cc_force_clear_composer` / `_cc_verify_submitted` / `_cc_paste_text(_locked)` /
  `_cc_send(_and_redraw)` / `_cc_pane_session_id` / `_cc_pane_has_remote_control` /
  `_cc_pane_title(_fresh)` / `_ps_snapshot(_run)`。
- **pane 文字解析層**(TUI 刮取):`_cc_composer_*` / `_cc_squash` / `_cc_shell_mode` /
  `_cc_survey_overlay` / `_cc_not_accepted_reason` / `_cc_pane_busy|blocked|clearly_idle` /
  `_cc_pane_captured_at` / `_cc_pane_idle_streak` / `_cc_busy_verdict` / `_cc_log_busy_fixup` /
  `_cc_is_border` / `_cc_opt_match` / `_cc_indent` / `_cc_submit_row` / `_cc_strip_sgr` /
  `_cc_tab_bar` / `_cc_pane_tab_bar` / `_cc_menu_from_footer` / `_cc_live_permission_prompt` /
  `_cc_live_onboarding_prompt` / `_cc_prompt` / `_cc_pending_ask` / `_cc_match_question` /
  `_cc_refine_q_index` / `_cc_ms_focus_row` / `_cc_ms_checked` / `_cc_answer_stale` /
  `_cc_multiselect_submit` / `_cc_model_confirm_key` / `_cc_model_switch_key` /
  `_cc_snapshot_global_model` / `_cc_restore_global_model` / `_cc_mode_fresh` /
  `_cc_fresh_prompt` / `_cc_seq_lock` / `_cc_seq_guard` / `_cc_paste_lock`。
- **pane 刮取版審批 feed**:`_cc_prompt_sig` / `_cc_ask_sig` / `_cc_find_pending_aid` /
  `_cc_reseed_approvals_from_db` / `_cc_choice_key` / `_cc_approval_set_status` /
  `_cc_approval_kind` / `_cc_approval_payload` / `_cc_approval_create` /
  `_cc_approval_update` / `_cc_approval_watcher` / `_start_cc_approval_watcher`。
  > cc2 **另有**自己的審批管線(`_cc2_approval_db_upsert/_mark` → `cc_sdk.configure()`),
  > 不共用這一套,所以整組可退役。
- **lane 綁定的 tmux 路徑**:`_pocket_tmux_replace`、`_pocket_lane_note` 的 tmux 欄、
  `_pocket_bind_cc_source` / `_pocket_activate_cc_lane` 的 pane 分支。

## A-3 ✏️ 就地改寫(保留端點,拿掉 tmux 分流)

`cc_list` / `cc_session_rename|archive|compress|login|create|mode|model|input|answer|
status|key|stream|history|interrupt` / `cc_history_resume` / `cc_set_app_owned` /
`_cc_sessions` / `_cc_row_build|task|fallback` / `_cc_backend` / `_cc_new_backend` /
`_cc2_rows_for_cc_list`(撞名規則整條退役)/ `_v2_cc_state` / `v2_cc_detect_explain` /
`_v2_card_source` / `_cc_card_uid` / `_cc_card_follower` / `v2_sessions` /
`v2_session_input|interrupt|compact|config_read` / `_V2_SESSION_OPS` 各 op /
`_cc_name_for_cwd` / `_cc_names_for_cwd` / `_cc_approval_scope_names` /
`_discovery_cc_items` / `v2_discovery_adopt|release` / `_registry_legacy_rows` /
`_registry_teardown` / `_worker_resolve_session` / `_team_spawn_worker` / `v2_team_end` /
`_dashboard_sessions` / `_dashboard_approvals` / `health` / `_host_capabilities` /
`capabilities` / `v2_provider_capabilities` / `app_delegation_create` /
`_delegation_takeover` / `_delegation_cc_watcher` / `_tb_cc_cards`。

**改寫原則**:`_cc_backend()` 只會回 `"cc2"` 或 `""`;所有 `== "cc"` 分支連同
「tmux 優先」去重規則一起拿掉,`_cc_conf_rows()` 的消費點改讀
`cc_sdk.registry().v2_rows()`(workdir 在 `meta.workdir`)。

## A-4 分批與驗證

| 批 | 範圍 |
|---|---|
| B1 | `/ccsessions` 生命週期端點(list/rename/archive/compress/login/create/stream/history/resume/owned) |
| B2 | 輸入與互動(input/answer/key/mode/model/interrupt/status) |
| B3 | pane 驅動層 + pane 文字解析層 + 刮取版審批 feed |
| B4 | ccsess conf / native spawn / lane 綁定 |
| B5 | v2 facade、卡片來源、discovery/registry/worker/team/dashboard/health |
| B6 | 測試、`_V2_OPS_KNOWN_GAPS`、棘輪 |

每批跑 `scripts/run-tests.sh`(271 檔),branch 紅名單必須 ⊆ 動刀前基線紅名單。

> **基線更正(✅已驗,2026-12-22)**:交辦單寫「既有紅基線見 main 近況」。動刀前
> 在本分支跑 `scripts/run-tests.sh` 實測是 **271 綠 / 0 紅**。先前流傳的「33 檔紅」
> 是**直接跑 `pytest tests/` 的產物**(有一支測試模組在 import 時 `sys.exit(1)`),
> 不是這個 repo 的真實基線。所以每批的門檻是**全綠**,不是「⊆ 某份紅名單」。
> ⚠️ 沙箱內跑會多出偽紅(測試要在 `$HOME` 底下建暫存目錄 → `Operation not
> permitted`),全量驗證一律在沙箱外跑。

## A-5 B1 施工紀錄(2026-12-22)

**範圍**:`/ccsessions` 生命週期端點 + 列表來源 + 儀表板/health 的 CC 計數。

改了什麼(bridge.py):

- `cc_list` → `_cc2_rows_for_cc_list()` 單一來源;`_cc2_rows_for_cc_list` 拿掉
  `CC_LIST_INCLUDES_CC2` 閘與 `taken`/`cc_name_collision` 去重。
- `_cc_backend` → 只回 `"cc2"` / `""`。`rename`/`archive`/`compress` 改成
  「非 cc2 → 404」後直接委派 `v2_cc2_*`;`compress` 連同 `_CC_COMPRESS_RUNNING`
  與 fire-and-forget 的 `ccsess compress` 子行程一起刪。
- `login` → 恆 409 `CC2_LOGIN_UNSUPPORTED`（**刻意保留路由**：舊版 app 按下去要
  看到可行動的說明，不是誤導的 404）。
- `create` → 恆走 `_cc_create_via_cc2`;`stream`/`history` 改讀 cc2 registry 與
  `cc_sdk.transcript_path`;`cc_history_resume` 改委派 `v2_cc2_resume_history`
  並維持 `{ok, name, cwd}` 形狀。
- `_cc_conf_workdir` → `_cc_workdir`(讀 registry),`_media_session_cwd` 跟著改。
- 刪 `_cc_sessions` / `_cc_row_build` / `_cc_row_task` / `_cc_row_fallback` /
  `_CC_ROW_CACHE` / `_CC_ROW_TASKS` / `_CC_LIST_BUDGET` / `_cc_new_backend`。
- `_dashboard_sessions`:CC 段改純記憶體讀,連同 `_DASH_CC_TIMEOUT` 一起刪
  (理由寫在碼內:同步讀包 wait_for 只能丟 to_thread,而 to_thread 取消不掉)。
- `_host_capabilities`:`agents_in_flight.cc` 恆 0(**鍵不可拿掉**,
  `scripts/bridge-safe-restart.sh` 讀 `a.get('cc', 0)`),真相在 `cc2`。
- `CC_LIST_INCLUDES_CC2` / `CC_NEW_SESSIONS_BACKEND` 定義保留(env 還在 plist)
  但不再有分流作用;`CC_LIST_INCLUDES_CC2` 的最後一個消費點(`_v2_card_source`)
  已拿掉對它的判斷。

**刻意沒做(推遲到 B5)**:`_v2_card_source` 裡「conf 列勝出」那條 tmux 分支。
先拆它會讓 `/app/v2/sessions` 列得出來、點進去 404(console-remote 的 pane 守門
與 v2 CC 列都還讀 `_cc_conf_rows`)—— 正是 12-21 shan-ops 那起實案的鏡像。
因此**寫入面(`_cc_backend`)已 cc2-only、卡片流仍認 conf 列**,這個不同步是
過渡態,測試裡有一條 `test_tmux_conf_row_still_wins_until_b5` 明寫著它。

測試側:刪 `tests/test_cc_list_budget.py`(整檔都是 tmux 列表預算);改寫
`test_health_agents_in_flight`(改釘 cc2)、`test_dashboard_v1`(逾時組改成
「出錯要 degraded 且不影響其他欄位」+ `_tmux_run` 取消那條獨立成類)、
`test_ccsession_login`(改釘 409)、`test_cc_media_attach_e2e`(workdir 改讀
registry)、`test_pocket_agent_lanes`(resume 改接 cc2)、
`test_cc_sdk_provider`(刪旗標閘與撞名那幾條)、`test_cc_busy_truth`
(`SharedVerdictTest` → 只留結構防線 `SingleVerdictCopyTest`)、
`test_openclaw_provider`(假件改 `_cc2_rows_for_cc_list`)。
`test_async_blocking_open` 的 `BASELINE` 21→20(刪碼還的債)。

## A-6 B2–B7 施工紀錄與收工盤點(2026-12-22,執刀 Pocket-branch)

逐批的細節寫在各自的 commit message(那裡才有「為什麼這樣切」的完整理由),
這節只留**接手的人需要先知道的事**。

### 批次與落點

| 批次 | commit | 切的東西 |
| --- | --- | --- |
| B1 | `4b4220e` | `/ccsessions` 生命週期(list/create/rename/archive/compress/login/stream/history) |
| B2 | `c9e31d4` | 互動端點(input/interrupt/status/key/answer/mode/model),抽出 `_cc2_input_core` |
| B3 | `dce39be` | v2 門面(`v2_sessions` / `_v2_card_source` / approve / compact / interrupt) |
| B4 | `a4bc280` | 委派、registry、Pocket CC 分頁綁定(`_pocket_activate_cc_lane` 重寫) |
| B5 | `08dbd56` | 卡片管線 + 貼字/送出驗證層(−3281 行) |
| B6 | `78a2656` | 螢幕擷取式審批 + status/interrupt/key cores + TUI 版面解析器(−4206 行) |
| B7 | `b415aa9` | ccsess 設定檔層、原生 spawn 層、pane 殘骸(−1346 行) |

### 收工驗證(✅已驗,本 session 親自跑)

- `scripts/run-tests.sh` → **252 綠 / 0 紅**(動刀前基線 271 綠 / 0 紅;
  差額 19 檔是**刪掉的純 tmux 測試檔**,不是變紅的)。
- `python3 scripts/ratchet/check.py` → 「沒有新違規」。B7 在 `--update`
  **之前**就是乾淨的,更新後 baseline 115→109(三個檔各少 2 處,條目數不變)。
- 每批切完都跑一次 AST 未定義名稱檢查,`_cc_*` / `_tmux_*` / `_CC_*` 零殘留。

### ⚠️ 已知落差(照實記,給接手的人判斷要不要補)

1. **RC 接手做不到。** Agent SDK 不吃 `--remote-control`,所以「官方 Claude App
   與 Pocket 同時看同一條對話」在 cc2 路徑上**無解**,不是這一刀弄丟的。
   `_pocket_activate_cc_lane` 現在是「把那條 sid 綁進一條 cc2 session」。
   這是獨立待辦(RC 保母 + P1/P2),不要當成 P6 的回歸。
2. **cc2 的 live 卡片沒有 native ancestry。** `native_message_id` /
   `native_parent_id` 只有歷史種子那段帶得出來(B5 把它移進
   `carddigest.tag_native_ancestry`,由 `cc_sdk._seed_history` 呼叫)——
   SDK 事件本身沒有 transcript 的 uuid/parentUuid。LINE 的回覆串接
   (`line_sessions.ReplyTracker`)因此只在歷史那半是準的。
3. **同 cwd 撞名、又沒有 sid pin 的 hook 會被丟掉。** B6 把
   `_cc_disambiguate_hook_name` 簡化成 `no_candidates` / `single_candidate` /
   `ambiguous_no_sid` 三態,原本那條「忙碌輪詢消歧」沒有 pane 可輪。
4. **新 workdir 不會自動裝 `/ccsessions/_hook`。** 唯一的寫入者
   `_cc_native_hooks` 隨 B7 走。**這個落差 P6 之前就存在**(cc2 的建立路徑
   本來就沒呼叫它),hook 端點本身還在線上。
5. **`_CC_HOOK_STATE` 在 bridge 這邊實質上只寫不讀。** 唯一的讀者
   `_cc_fresh_hook_state` 自己也沒有呼叫者了。兩個都**刻意保留**:hook 端點
   還活著,我沒有證據證明外面沒有人靠它,所以留著並在這裡報告,不靠推論刪。
6. **發現面的 workdir 現在跟著 pane 走。** 以前名單裡登記的 workdir 是權威,
   使用者 `cd` 到別處不會污染它;名單沒了之後唯一來源是 pane。收編本來就只是
   記帳,workdir 偏掉不影響任何驅動路徑(bridge 驅動不了 tmux 裡的 claude)。
   這條在 `test_host_discovery` 裡有一條**明寫退化**的測試釘著。
7. **`/ccsessions` 仍在事件迴圈上讀 transcript。** `_cc_usage_for_transcript`
   那三支讀取器是同步函式,`test_async_blocking_open` 照設計數不到它們。
   三支都有 mtime 快取(檔案沒動就零讀取)。要徹底還這筆債得把
   `_cc2_rows_for_cc_list` 整支丟 `to_thread`,那是另一個題目。

### 刻意保留、不要「順手」掃掉的東西

- `agents_in_flight["cc"]`(恆 0)—— `scripts/bridge-safe-restart.sh` 讀它,
  鍵不見會被當成「不確定 → 別重啟」。
- `claude_code:{name}` 這個相容前綴 —— app 對 CC 卡片一律送這個。
- `POST /ccsessions/{name}/login`(恆 409 `CC2_LOGIN_UNSUPPORTED`)、
  `/key`(409 `CC2_KEYS_UNSUPPORTED`)、`PUT /app/v1/owned-cc-sessions`
  (`stored: False`)—— 路由在、語意誠實,比 404 對舊 app 友善。
- `CCSESS_CONF`(只剩 dirname 在用)、`_pretrust_claude_dir`、
  `_cc_read_spawn_config` / `_cc_write_spawn_pins`(harness 在用)、
  `_cc_approval_set_status`(provider 無關,opencode 也在用)、
  終端機持久化那整組 tmux(`capabilities.terminal` / `_terminal_*` /
  `_tmux_run` / `_tmux_alive`)。
