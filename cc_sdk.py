"""CC provider v2(`cc2:`)— 用 Claude Agent SDK 驅動 Claude Code,與 tmux TUI
路徑並行(旗標 `CC_SDK_PROVIDER=1`,預設 OFF = 零行為改變)。

為什麼要有這條路(docs/CINDY_VS_POCKET_ARCH_20260816.md §三):tmux 路徑的
pane-diff 仿串流會被 TUI 版面漂移打壞、審批靠 pane 擷取猜選單、中斷靠
send-keys Esc。Agent SDK 給的是結構化管道:
- include_partial_messages → 真 token delta,直接餵現成的 card.upsert rev++
- can_use_tool → 審批變成結構化回呼,接進 Pocket 審核中心(fail-closed)
- resume + 「No conversation found」自癒重建 → 續傳不再依賴 tmux 活著
- interrupt() → 停止不再是按鍵模擬

設計鐵律:
- 本模組**絕不**在 import 時載入 claude_agent_sdk(lazy import 於 `_sdk()`)
  —— SDK 缺席/壞掉不准影響 bridge 啟動(旗標關著時連 import 都不會發生)。
- 不 import bridge(避免循環);bridge 用 `configure()` 注入 log 與 approvals
  DB 掛鉤,掛鉤全部 fail-safe —— provider 例外絕不外洩打斷 dispatch 路徑。
- 卡片流契約與 S1/S2/S3/S4 完全同款(SessionCardStore:card.upsert rev++、
  turn begin/end、session.status busy/idle、ApprovalCardMixin 審批卡),
  Pocket app 零改動即可渲染。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import signal
import subprocess
import time
import uuid

import carddigest
import cjk_text

# ── bridge 注入面(configure)────────────────────────────────────────────────
# 預設全 no-op:單測可以不接 bridge 直接驅動本模組。
LOG = None                 # bridge._log_event 同形:LOG(event, **fields)
APPROVAL_DB_UPSERT = None  # callable(record) — pending 落 canonical approvals 表
APPROVAL_DB_MARK = None    # callable(aid, status) — 決議/逾時收尾 DB 列
TURN_END_PUSH = None       # callable(session_name, summary) — 回合完成推播
MEDIA_SINK = None          # callable(session_id) -> sink(mime, b64) -> dict|None
MEDIA_ATTACH = None        # callable(store, session_id) — 掃卡掛附件(射後不理)


def configure(log=None, approval_db_upsert=None, approval_db_mark=None,
              turn_end_push=None, media_sink=None, media_attach=None) -> None:
    """bridge 開機時接線。掛鉤保存在模組層,session 物件不各自持有。"""
    global LOG, APPROVAL_DB_UPSERT, APPROVAL_DB_MARK, TURN_END_PUSH, MEDIA_SINK
    global MEDIA_ATTACH
    if media_sink is not None:
        MEDIA_SINK = media_sink
    if media_attach is not None:
        MEDIA_ATTACH = media_attach
    if log is not None:
        LOG = log
    if approval_db_upsert is not None:
        APPROVAL_DB_UPSERT = approval_db_upsert
    if approval_db_mark is not None:
        APPROVAL_DB_MARK = approval_db_mark
    if turn_end_push is not None:
        TURN_END_PUSH = turn_end_push


def _log(event: str, **fields) -> None:
    """觀測掛鉤 fail-safe:log 本身壞掉也不准打斷 provider 流程。"""
    try:
        if LOG is not None:
            LOG(event, **fields)
    except Exception:  # noqa: BLE001
        pass


def _db_hook(hook, *args) -> None:
    """approvals DB 掛鉤 fail-safe:DB 掛了審批照走(卡片流+記憶體等待者是
    真相;DB 只是審核中心的鏡像)。"""
    try:
        if hook is not None:
            hook(*args)
    except Exception as e:  # noqa: BLE001
        _log("cc2_approval_db_hook_failed", error=type(e).__name__,
             error_message=str(e)[:200])


# ── 旗標 / env 旋鈕(全部 per-call 讀,照 _agent_call_enabled 慣例)──────────

def enabled() -> bool:
    """旗標每次呼叫讀 env:預設 OFF,merge 零風險;plist 加 CC_SDK_PROVIDER=1
    後重啟啟用(同 AGENT_CALL / CC_TOKEN_STREAM 的開關慣例)。"""
    return str(os.environ.get("CC_SDK_PROVIDER", "")).strip().lower() in (
        "1", "true", "yes", "on")


def state_path() -> str:
    """session 註冊表落地路徑。測試**必須**設 CC_SDK_STATE 指到 temp,
    不准碰 production 的 ~/.pocket。"""
    return os.path.expanduser(
        os.environ.get("CC_SDK_STATE", "") or "~/.pocket/cc-sdk-sessions.json")


def max_buffer_size() -> int:
    """SDK stdio 讀取器對**單一一則 JSON 訊息**的位元組上限。

    SDK 預設只有 1 MiB(`_DEFAULT_MAX_BUFFER_SIZE`),而我們根本沒傳過這個值
    —— 於是任何一則大訊息都會把整條 session 打斷成
    `CLIJSONDecodeError: JSON message exceeded maximum buffer size`。
    1 MiB 有多容易破:**一張手機截圖**讀進對話就是 base64,一張就到了
    (2026-12-22 現場踩到,連帶把當時正在跑的回合打斷)。檔案讀取、長指令
    輸出、工具回傳的圖也都算。

    這與 Codex 那條是同一個坑的兩種形態 —— `acp_client.ACP_STREAM_LIMIT`
    早就因為「含截圖的大回應撐爆 stdio reader → 卡死」放到 128 MiB。
    這裡對齊同一個數字,理由與慣例都一致。

    注意這是**上限**不是預先配置:平常不會多吃記憶體,只是不再於 1 MiB
    處把對話打斷。
    """
    try:
        return int(os.environ.get("CC_SDK_MAX_BUFFER", "") or 128 * 1024 * 1024)
    except ValueError:
        return 128 * 1024 * 1024


def approval_timeout() -> float:
    """can_use_tool 等**權限**決議的上限秒數(fail-closed,鏡像 Cindy)。

    ⚠️ 只管 permission;AskUserQuestion 走 `question_timeout()`。
    原註解宣稱「110s < CLI 端 stdio 審批的預設逾時」—— 2026-12-27 以真
    CLI 2.1.358 + SDK 實測推翻:can_use_tool 睡 240s 再回,答案完整送達、
    模型正確引用(工單 #75)。110s 對 permission 仍保留,理由改為:危險
    工具不該懸著等人幾小時,無人決=快速 fail-closed 才是對的。"""
    try:
        return float(os.environ.get("CC_SDK_APPROVAL_TIMEOUT", "") or 110.0)
    except ValueError:
        return 110.0


def question_timeout() -> float:
    """AskUserQuestion 等**作答**的上限秒數(工單 #75)。

    提問不是危險操作(沒答=模型被告知「沒人回答」,不會執行任何東西),
    fail-closed 的急迫性不存在;而人答題——尤其多題逐題推進——110s 根本
    不夠(上線三個月 26 張提問卡有 8 張 110s 整過期=靜默吃掉答案)。
    CLI 端沒有硬限(見 approval_timeout 的實測註記),放到 1 小時。"""
    try:
        return float(os.environ.get("CC_SDK_QUESTION_TIMEOUT", "") or 3600.0)
    except ValueError:
        return 3600.0


def context_usage_timeout() -> float:
    """問上下文用量的上限秒數。小而硬 —— 這支跑在回合收尾路徑上。"""
    try:
        return float(os.environ.get("CC_SDK_CONTEXT_TIMEOUT", "") or 8.0)
    except ValueError:
        return 8.0


def history_seed_limit() -> int:
    """歷史種子上限(0 = 關閉)= transcript jsonl 的**尾端原始行數**。

    2026-10-29 改語意:原本是「最後 N 則過濾後的文字訊息」(預設 40)。
    改走共用 digest 之後一行可能產 0..n 張卡(工具呼叫/結果/thinking/附件),
    用「則數」切會把工具步驟算進對話額度 —— 同一條對話的可見輪數反而變少。
    改成切行數,與 tmux 路徑的 `_CC_CARD_SEED_LINES = 200` 同語意、同預設,
    這樣兩條路徑進場看到的歷史份量一致(cc2 的目標是取代,不是縮水)。
    """
    try:
        return int(os.environ.get("CC_SDK_HISTORY_SEED", "") or 200)
    except ValueError:
        return 200


def transcript_path(sess) -> str:
    """這條 cc2 session 的 transcript jsonl 路徑(沒有 sdk_session_id 回 "")。

    抽成公開函式是為了讓 bridge 的 `/ccsessions/{name}/history` 對 cc2 能走
    **同一個格式化器** —— 兩條路徑的 transcript 是同一種 jsonl,給對路徑就
    自動同形狀(`{text, more}`),不必為 cc2 另寫一套翻頁回應。
    """
    sid = getattr(sess, "sdk_session_id", "") or ""
    if not sid:
        return ""
    return os.path.join(_claude_projects_root(),
                        _project_key(getattr(sess, "workdir", "") or ""),
                        f"{sid}.jsonl")


def _seed_card_uid(d: dict, jsonl_path: str, lineno: int) -> str:
    """種子卡的穩定 id 來源 —— 與 bridge 的 `_cc_card_uid` **同語意**。

    刻意複製而不 import bridge:本模組的鐵律是不 import bridge(循環)。
    語意必須一致,否則同一條 transcript 在兩條路徑上會產出不同 id,
    app 的快取(key = session_id + card.id + rev)會疊兩份。

    優先用 jsonl 事件自己的 `uuid`:它綁的是「那一則事件」,所以重讀/重種
    天然冪等。沒有 uuid 才退回「檔案雜湊 + 行號」。
    """
    u = d.get("uuid")
    if u:
        return str(u)[:32]
    import hashlib
    fh = hashlib.md5((jsonl_path or "").encode()).hexdigest()[:6]
    return f"{fh}-L{lineno}"


def _short_key(value: str) -> str:
    """路徑只留雜湊 —— 日誌不該帶使用者的目錄結構。"""
    import hashlib
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:10]


def _project_key(workdir: str) -> str:
    """workdir → `~/.claude/projects/` 底下的目錄名。

    **必須**用 SDK 官方演算法:它會 realpath(解符號連結)、NFC 正規化、把所有
    非英數字元換成 `-`,超長還會加雜湊後綴。原本這裡寫 `workdir.replace("/","-")`,
    路徑一旦含點號、經過符號連結、或結尾有斜線就**算錯目錄**:
      /tmp/foo            → 現行 -tmp-foo        官方 -private-tmp-foo
      /Users/<you>/apps/a.b → 現行 -Users-<you>-apps-a.b 官方 -Users-<you>-apps-a-b
    算錯的後果是 `_seed_history` 找不到檔案後**靜默 return** —— 歷史整段不見,
    而且沒有任何錯誤訊息(2026-10-29 稽核發現)。
    SDK 缺席時退回舊寫法,至少不比修之前差。"""
    try:
        from claude_agent_sdk import project_key_for_directory
        return project_key_for_directory(os.path.expanduser(workdir or "~"))
    except Exception as exc:  # noqa: BLE001
        # ⚠️ 這條退路**一定要留痕**。退回去的正是這次要修掉的那個舊演算法
        # (自己算的 key 跟 CLI 實際落地的目錄對不上,macOS 上還差一層
        # symlink)→ `_seed_history` 找不到檔案後靜默 return → **歷史整段不見,
        # 而且毫無訊息**。不記一筆的話,症狀會是「某天開 session 什麼都沒有」,
        # 沒有任何線索指向 SDK import 失敗。
        _log("cc2_project_key_fallback", workdir_hash=_short_key(workdir),
             error=type(exc).__name__, error_message=str(exc)[:120])
        return os.path.expanduser(workdir or "~").replace("/", "-")


def _live_session_ids() -> set:
    """目前**正被別人持有**的 session id(終端機開著的 claude、別的 bridge…)。

    CLI 在 `~/.claude/sessions/<pid>.json` 維護活著的持有者登記。沒有任何
    檔案鎖存在(SDK 與 CLI 都沒有),兩個寫入者同時接同一條 session 會讓
    transcript 的父子鏈分岔 —— 所以「不要去接已經有人拿著的」是唯一的防線。
    讀不到就回空集合(寧可不擋,也不要因為讀檔失敗就癱瘓續接)。
    """
    out = set()
    try:
        import glob
        for f in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    row = json.load(fh)
            except Exception:  # noqa: BLE001
                continue
            pid, sid = row.get("pid"), str(row.get("sessionId") or "")
            if not sid:
                continue
            # ⚠️ `os.kill(pid, 0)` 的兩種失敗**語意完全相反**,不可以一起 continue:
            #   ProcessLookupError → 行程不在 → 沒人佔用 → 可以接
            #   PermissionError    → **行程存在**,只是屬於別的使用者 → 有人佔用
            # 原本兩者都當成「沒佔用」,於是會去接別人正拿著的 session ——
            # 依本函式開頭的說明,那會讓 transcript 的父子鏈分岔 =
            # **對話永久損壞**。這是方向反了,不是邊界沒對齊。
            # pid 壞掉/缺席也算佔用:登記檔存在就代表有人登記過,
            # 寧可少接一條(使用者再開一條就好),不要賭一條對話。
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                continue                      # 真的沒人 → 不佔用
            except PermissionError:
                out.add(sid)                  # 別人的行程還活著 → 佔用
                continue
            except Exception as exc:  # noqa: BLE001
                _log("cc2_holder_pid_unreadable", session_id_hash=_short_key(sid),
                     error=type(exc).__name__)
                out.add(sid)                  # 判斷不了 → 當成佔用(fail-safe)
                continue
            out.add(sid)
    except Exception as e:  # noqa: BLE001
        # 回空集合=「沒人持有」,這是會引來雙寫入者的那種錯 —— 必須留痕。
        _log("cc2_live_sids_scan_failed", error=type(e).__name__)
        return set()
    return out


# ── Claude App remote control 自動交接(工單 #15,機主 2026-12-22 拍板)──
#
# remote control 只在互動模式(CLI + pty)生效,SDK 的 stream-json 非互動
# 模式不吃 `--remote-control`(extra_args 送得進去但被忽略,已實測)。
# 所以「官方 app 可操作」靠的是一個獨立的互動 claude 行程(RC 行程)resume
# 同一條對話 —— 而 SDK/CLI 沒有檔案鎖,同一條對話同時只能被一邊持有。
# 自動交接讓兩邊「感覺隨時可用」:
#   Pocket 送訊息 → 持有者是自家 RC 且閒置 → 殺掉收回 → bridge 跑回合
#   回合收完、佇列空、延遲 _RC_HANDBACK_DELAY_S 無新訊息 → 放開 client、
#   重新拉起 RC 行程 → 官方 app 又能接管。
_RC_AUTOSWAP = str(os.environ.get("POCKET_CC2_RC_AUTOSWAP", "1")).strip() != "0"
_RC_HANDBACK_DELAY_S = float(os.environ.get("POCKET_CC2_RC_HANDBACK_DELAY", "") or 180)
_RC_IDLE_GRACE_S = float(os.environ.get("POCKET_CC2_RC_IDLE_GRACE", "") or 10)
# 被別行程持有時的「排隊等接管」輪詢間隔(ops #126):太密會對著忙碌中的
# RC 行程空轉,太疏使用者等愈久才放行;10s 配 _RC_IDLE_GRACE_S=10,
# RC 收尾後最慢 ~20s 內接管放行。
_RC_WAIT_POLL_S = float(os.environ.get("POCKET_CC2_HELD_WAIT_POLL", "") or 10)
# 重啟自動接續(ops #127,機主拍板「重啟後續跑是常識」):bridge 重啟中斷
# 的回合,load() 以**隱藏的**接續指令排回隊頭,startup 後自動放行續跑。
# client_id 哨兵 = 這則是合成的:不出 user 卡、不進 canonical 鏡射。
_AUTO_RESUME = str(os.environ.get("POCKET_CC2_AUTO_RESUME", "1")).strip() != "0"
_AUTO_RESUME_CLIENT_ID = "__cc2_auto_resume__"
_AUTO_RESUME_PREFIX = "[bridge 重啟,自動接續]"
_RC_HANDBACK_HOLD_WAIT_S = 0.5   # 歸還時等自己的持有登記消失的單步間隔
_RC_CLI = os.path.expanduser(os.environ.get("POCKET_CC2_RC_CLI", "")
                             or "~/.local/bin/claude")
_RC_NANNY = str(os.environ.get("POCKET_CC2_RC_NANNY", "1")).strip() != "0"
_RC_NANNY_INTERVAL_S = float(
    os.environ.get("POCKET_CC2_RC_NANNY_INTERVAL", "") or 60)


def _holder_cmdline(pid: int) -> str:
    """讀某 pid 的完整命令列;讀不到回 ""(macOS 無 /proc,走 ps)。"""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
        return (out.stdout or "").strip()
    except Exception as e:  # noqa: BLE001
        _log("cc2_ps_cmdline_failed", pid=pid, error=type(e).__name__)
        return ""


def _rc_holder(sid: str, name: str) -> int:
    """若 sid 正被**自家 RC 行程**持有,回其 pid;否則 0。

    自家 = cmdline 同時帶 `--resume <sid>` 與 `--remote-control <name>`
    (_spawn_rc 與 handover 腳本都是這個形狀)。終端機手動開的裸
    `claude --resume`(沒帶 remote-control,或名字不同)**不算** ——
    那是使用者本人接走的,照舊報「被持有」,不去殺人家的終端機。
    """
    if not sid:
        return 0
    try:
        import glob
        for f in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    row = json.load(fh)
            except Exception:  # noqa: BLE001
                continue
            if str(row.get("sessionId") or "") != sid:
                continue
            try:
                pid = int(row.get("pid"))
                os.kill(pid, 0)   # 活著且是自己人(別人的行程會 PermissionError)
            except Exception:  # noqa: BLE001
                continue
            cmd = _holder_cmdline(pid)
            if f"--resume {sid}" in cmd and f"--remote-control {name}" in cmd:
                return pid
    except Exception as e:  # noqa: BLE001
        _log("cc2_rc_holder_scan_failed", error=str(e)[:120])
    return 0


def _transcript_tool_pending(tp: str) -> bool:
    """transcript 尾端是否停在「工具呼叫已送出、結果未回」= 回合進行中。

    互動 CLI 跑長工具(一支幾分鐘的 Bash)期間 transcript 可以安靜很久,
    光看 mtime 會把進行中的回合誤判成閒置 —— 12-22 實戰:官方 app 正在跑的
    合併回合被收回腰斬(_RC_IDLE_GRACE_S 判準在長工具期間必然誤判)。
    判法:從尾端往回找最近一筆 assistant/user 訊息 ——
      assistant 且含 tool_use 區塊 → 還在等工具結果(進行中)
      其他(user 的 tool_result、純文字 assistant)→ 不確定進行中,交回
        mtime 判準(思考/串流期間 transcript 寫得很勤,mtime 擋得住)
    讀不懂一律回 False:這個檢查只**加**保護,不准反過來癱瘓收回。
    """
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as fh:
            fh.seek(max(0, size - 65536))
            tail = fh.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                row = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            typ = row.get("type")
            if typ not in ("assistant", "user"):
                continue
            content = ((row.get("message") or {}).get("content")) or []
            return (typ == "assistant" and isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_use"
                for b in content))
        return False
    except Exception as e:  # noqa: BLE001
        # 判不出來 → 回 False(可收回);但讀檔炸掉值得知道。
        _log("cc2_transcript_pending_check_failed", error=type(e).__name__)
        return False


def _rc_cleanup_wrappers(sid: str, name: str) -> None:
    """收掉 RC 的外層管線殘骸(sh / script / tail 哨兵)。

    `script` 在 pty 裡開了**新 session**,claude 的 pgid 跟外層 sh 不同 ——
    killpg(claude 的 pgid) 殺不到外層,殘骸會累積(12-22 實戰:每收回一次
    留一組 sh+script+tail)。外層 sh 是 start_new_session 的 group leader,
    對它 killpg 連 tail 一起收。只動 cmdline 同時帶 `--resume <sid>` 與
    `--remote-control <name>` 的行程 —— 跟 _rc_holder 同一個「自家」判準。
    """
    if not sid:
        return
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="],
                             capture_output=True, text=True, timeout=5)
        for ln in (out.stdout or "").splitlines():
            ln = ln.strip()
            if f"--resume {sid}" not in ln or f"--remote-control {name}" not in ln:
                continue
            try:
                wpid = int(ln.split(None, 1)[0])
            except Exception as e:  # noqa: BLE001
                _log("cc2_rc_wrapper_pid_parse_failed", error=type(e).__name__)
                continue
            try:
                os.killpg(os.getpgid(wpid), signal.SIGKILL)
            except Exception as e:  # noqa: BLE001
                _log("cc2_rc_wrapper_killpg_failed", pid=wpid,
                     error=type(e).__name__)
                try:
                    os.kill(wpid, signal.SIGKILL)
                except Exception as e2:  # noqa: BLE001
                    # 殘骸殺不掉會變殭屍 wrapper,之後保母/收回都會撞 —— 留痕。
                    _log("cc2_rc_wrapper_kill_failed", pid=wpid,
                         error=type(e2).__name__)
    except Exception as e:  # noqa: BLE001
        _log("cc2_rc_wrapper_cleanup_failed", session=name, error=str(e)[:120])


def rc_nanny_sweep() -> list:
    """掃一輪 registry:閒置且無人持有的 session 補拉 RC;回傳補拉名單。

    為什麼需要保母(12-22 一天三類實戰,ccsess/launchd 退役後的空窗):
      ① RC 行程被外力收掉(宿主退場的子孫樹株連、RC 自死懸案)沒人補;
      ② bridge 重啟把 `_rc_reclaimed` 洗掉 → 歸還流程永遠不再觸發;
      ③ session 這輪 runtime 沒跑過回合 → 從來不會進歸還流程。
    歸還流程(_rc_handback_after_delay)照舊負責「回合剛結束」的快路徑;
    保母是週期安全網。兩邊同一個前提 —— 無人持有才 spawn:
    搶先者的持有登記一出現,另一邊自動縮手,不會雙 RC。
    """
    spawned: list = []
    if not (_RC_AUTOSWAP and _RC_NANNY):
        return spawned
    live = _live_session_ids()
    for name, sess in list(getattr(registry(), "sessions", {}).items()):
        try:
            sid = getattr(sess, "sdk_session_id", "") or ""
            if (not sid or getattr(sess, "archived", False) or sess.busy
                    or sess.queue):
                continue
            t = getattr(sess, "_rc_handback_task", None)
            if t is not None and not t.done():
                continue              # 歸還在途,讓快路徑做
            if sess.client is not None:
                # 重啟盲區死結(12-22,工單 #28):bridge 重啟洗掉
                # `_rc_reclaimed` → 快路徑永不排程;session 重啟後又一直有
                # 回合 → client 常駐 → 本函式原本在這裡直接跳過。兩張網
                # 都漏,RC 永不歸還(Pocket-Main 當天 2.5h 無官方 app 入口)。
                # 修法:代位補旗標、走既有歸還流程 —— 含 30s 延遲、新訊息
                # 取消、teardown 後查持有者、重連即中止等全部安全檢查。
                sess._rc_reclaimed = True
                sess._schedule_rc_handback()
                _log("cc2_rc_nanny_handback_kick", session=name)
                continue
            if sid in live:
                continue              # 有人持有(RC/終端機/自己的 client)
            if _rc_holder(sid, name):
                continue              # RC 剛拉起、登記還沒落地
            tp = transcript_path(sess)
            if not tp or not os.path.exists(tp):
                continue              # 沒 transcript,resume 必炸 → 不無限重拉
            sess._spawn_rc()
            _log("cc2_rc_nanny_spawn", session=name)
            spawned.append(name)
        except Exception as e:  # noqa: BLE001
            _log("cc2_rc_nanny_error", session=str(name), error=str(e)[:120])
    return spawned


async def rc_nanny_loop() -> None:
    """RC 保母常駐迴圈,bridge startup 掛起。

    活在 bridge 行程裡、與 bridge 同生共死 —— 取代 12-22 過渡期丟在 /tmp
    的 swap-main/poller 臨時腳本(宿主退場會株連子孫、重開機即蒸發,
    都是當天實際翻過的車)。先睡再掃:啟動當下各 session 還在載入/重連,
    60s 後的第一輪自然把「重啟遺孤」全部接回官方 app。
    """
    while True:
        try:
            await asyncio.sleep(_RC_NANNY_INTERVAL_S)
            rc_nanny_sweep()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _log("cc2_rc_nanny_loop_error", error=str(e)[:160])


def newest_session_for(workdir: str) -> str:
    """這個工作目錄最近一條、**且沒人正在用**的 session id。

    對應 tmux 那邊 `ccsess` 的「--continue 按目錄接回上一段對話」——使用者不必
    記 session id。SDK 的 `continue_conversation=True` 不適用:它不告訴你挑中
    哪一條,bridge 就無法把 id 記進 state、下次也接不回同一條。
    改成自己解析:`list_sessions` 已按最後修改時間排序,挑第一個沒被佔用的。
    """
    try:
        from claude_agent_sdk import list_sessions
        rows = list_sessions(directory=os.path.expanduser(workdir or "~"),
                             limit=8, include_worktrees=False)
    except Exception as e:  # noqa: BLE001
        _log("cc2_list_sessions_failed", error=str(e)[:160])
        return ""
    live = _live_session_ids()
    for r in rows or []:
        sid = str(getattr(r, "session_id", "") or "")
        if sid and sid not in live:
            return sid
    return ""


def _claude_projects_root() -> str:
    """SDK transcript 落地根目錄(claude CLI 慣例 ~/.claude/projects)。
    測試以 CC_SDK_CLAUDE_PROJECTS 指到 temp fixture,不碰真 ~/.claude。"""
    return os.path.expanduser(
        os.environ.get("CC_SDK_CLAUDE_PROJECTS", "") or "~/.claude/projects")


# ── SDK lazy import ─────────────────────────────────────────────────────────

_sdk_mod = None            # 測試以假模組覆蓋這顆(cc_sdk._sdk_mod = fake)


def _sdk():
    """claude_agent_sdk 的唯一入口:lazy、可注入。任何 SDK 類別/函式都經由
    這裡取用,不在模組層 import —— SDK 壞掉只會壞 cc2 呼叫,不會壞 bridge。"""
    global _sdk_mod
    if _sdk_mod is None:
        import claude_agent_sdk  # noqa: PLC0415
        _sdk_mod = claude_agent_sdk
    return _sdk_mod


# SDK client.set_permission_mode 的 docstring 列了六種;原本這裡只收四種,
# 多的兩種會被 _clamp_mode 悄悄吞成 acceptEdits —— 使用者選了 dontAsk 卻拿到
# 自動接受編輯,是「比沒做還糟」的那種錯(2026-10-29 稽核補)。
PERMISSION_MODES = ("acceptEdits", "bypassPermissions", "default", "plan",
                    "dontAsk", "auto")

# 建立 session 時可釘住的選項。刻意與 tmux 的 spawn pin 正典同一組
# (`~/.config/ccsess/spawn/<name>.json`:model/effort/permission_mode/
# max_budget_usd/fallback_model/append_system_prompt + BYO api_key),
# 這樣同一份 launch config 兩條路徑語意一致。
# `append_system_prompt` 不是 SDK 欄位,是我們的糖 —— 轉成官方 preset+append
# 形狀(見 _spawn_option_kwargs)。`api_key` 不走這裡(見 SPAWN_SECRET_KEYS)。
SPAWN_PIN_KEYS = ("effort", "fallback_model", "max_budget_usd",
                  "append_system_prompt", "disallowed_tools",
                  "add_dirs", "max_thinking_tokens")

# **刻意拒收**的鍵,附理由。靜默忽略不行 —— 使用者會以為設定生效了。
SPAWN_PIN_REFUSED = {
    # 2026-10-29:這顆是我上一批自己發明的(tmux 的 pin 正典裡沒有),而且
    # SDK 會直接警告:「can_use_tool will not be invoked for: <tools>. An
    # allowed_tools entry that allows a whole tool auto-approves it before
    # the callback is consulted.」—— 整條工具的 allow 會**靜默繞過 Pocket
    # 的審批閘**。cc2 的賣點之一就是 fail-closed 審批進審核中心,留一個
    # 能悄悄關掉它的旋鈕是不能接受的。要放寬權限請用 permission_mode。
    "allowed_tools": "allowed_tools 會繞過 Pocket 審批閘;要放寬請用 permission_mode",
    # setting_sources 會改變 CLAUDE.md / settings.json 的載入範圍 —— 那會
    # 連帶改掉專案規則與既有 allow 規則,影響面遠超過「啟動選項」。
    "setting_sources": "setting_sources 會改變 CLAUDE.md/settings 載入範圍,不開放遠端設定",
}

# BYO 憑證不落 state JSON(那是明文檔)。沿用 tmux 同一個 0600 secret 目錄,
# 所以同一把 key 設一次兩條路徑都吃得到。
SPAWN_SECRET_KEYS = ("api_key",)


SESSION_NAME_RE = r"[A-Za-z0-9_-]{1,64}"


def valid_session_name(name: str) -> bool:
    """session 名合法性。secret 檔路徑是 `join(secret_dir, name)`,name 若含
    `/` 或 `..` 就能寫到目錄外 —— 這裡是最後一道,不能只靠 HTTP 層驗。"""
    import re as _re
    return bool(_re.fullmatch(SESSION_NAME_RE, str(name or "")))


def _secret_dir() -> str:
    return os.path.expanduser(
        os.environ.get("CCSESS_SECRET_DIR", "") or "~/.config/ccsess/secret")


def write_spawn_secret(name: str, api_key: str) -> bool:
    """BYO ANTHROPIC_API_KEY → 0600 檔(host-local,永不外洩,不進 state)。
    空值 = 清掉。回傳是否寫了檔。"""
    if not valid_session_name(name):
        _log("cc2_spawn_secret_bad_name", session=str(name)[:40])
        return False
    d = _secret_dir()
    path = os.path.join(d, name)
    try:
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o700)
        if api_key:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, api_key.encode("utf-8"))
            finally:
                os.close(fd)
            return True
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:  # noqa: BLE001
        _log("cc2_spawn_secret_failed", session=name,
             error=type(e).__name__, error_message=str(e)[:160])
    return False


def move_spawn_secret(old: str, new: str) -> None:
    """改名時把 BYO key 一起搬過去。不搬的話改完名字就讀不到那把 key 了,
    而且**沒有任何錯誤** —— 下一次連線安靜退回預設憑證(D2)。"""
    if not (valid_session_name(old) and valid_session_name(new)):
        return
    d = _secret_dir()
    src, dst = os.path.join(d, old), os.path.join(d, new)
    try:
        if os.path.exists(src):
            os.replace(src, dst)
    except Exception as e:  # noqa: BLE001
        _log("cc2_spawn_secret_move_failed", old=old, new=new,
             error=type(e).__name__)


def delete_spawn_secret(name: str) -> None:
    """刪 session 時一併清掉 BYO key。留著的話之後同名的新 session 會**悄悄
    繼承**上一個人的憑證(D2)。"""
    if not valid_session_name(name):
        return
    try:
        path = os.path.join(_secret_dir(), name)
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:  # noqa: BLE001
        _log("cc2_spawn_secret_delete_failed", session=name,
             error=type(e).__name__)


def read_spawn_secret(name: str) -> str:
    """讀回 BYO key(只給 _ensure_client 用;**絕不**放進任何回應或 log)。"""
    if not valid_session_name(name):
        return ""
    try:
        with open(os.path.join(_secret_dir(), name), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return ""


def refused_spawn_keys(raw) -> dict:
    """body 裡出現的「刻意拒收」鍵 → {鍵: 理由}。呼叫端要把這個回給使用者,
    不能靜默忽略 —— 靜默的話人會以為設定生效了。"""
    if not isinstance(raw, dict):
        return {}
    return {k: why for k, why in SPAWN_PIN_REFUSED.items() if k in raw}


def sanitize_spawn_opts(raw) -> dict:
    """外來 body → 可安全落地的 spawn pins。白名單外一律丟掉;型別不對也丟,
    不要讓壞值撐到 connect 當下才炸(那時錯誤會長得像「SDK 壞了」)。
    拒收清單裡的鍵另見 `refused_spawn_keys`(要回報,不是默默丟)。"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k in SPAWN_PIN_KEYS:
        if k not in raw or raw[k] is None:
            continue
        v = raw[k]
        if k in ("allowed_tools", "disallowed_tools", "add_dirs",
                 "setting_sources"):
            if isinstance(v, (list, tuple)):
                items = [str(x) for x in v if str(x).strip()]
                if items:
                    out[k] = items
        elif k == "max_thinking_tokens":
            try:
                out[k] = int(v)
            except (TypeError, ValueError):
                # 壞值跳過是刻意的(pin 檔手改打錯不該炸整個 spawn),
                # 但要留痕 —— 不然使用者釘了值卻沒生效,查不出為什麼。
                _log("cc2_spawn_pin_bad_value", key=k, value=str(v)[:40])
        elif k == "max_budget_usd":
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
        else:
            txt = str(v).strip()
            if txt:
                out[k] = txt
    return out


# tmux 那邊的模式字彙是 `normal`(見 bridge 的 _CC_MODES),SDK 用的是
# `default`。app 的模式選擇器送的是 tmux 字彙 —— 不收的話預設那一格在 cc2
# 上直接 400(2026-10-29 複查抓到)。雙向都認。
MODE_ALIASES = {"normal": "default", "manual": "default"}


def normalize_mode(mode: str) -> str:
    """外來字彙 → SDK 字彙。認不出來回空字串(呼叫端決定要 400 還是退預設)。"""
    m = str(mode or "").strip()
    m = MODE_ALIASES.get(m, m)
    return m if m in PERMISSION_MODES else ""


def _clamp_mode(mode: str) -> str:
    """退成安全預設。**會記 log** —— 原本靜默吞掉看不懂的值,使用者選了
    `dontAsk` 卻拿到 acceptEdits 時完全查不出為什麼(D14)。"""
    m = normalize_mode(mode)
    if m:
        return m
    if str(mode or "").strip():
        _log("cc2_permission_mode_unknown", requested=str(mode)[:40],
             fallback="acceptEdits")
    return "acceptEdits"


def approval_key(name: str, tool: str, tool_input: dict) -> str:
    """B2 waiter key 穩定性(grok steal #1:key 要 survive 重啟)。

    同一個審批問題 → 同一個 id。bridge 重啟、session resume 後 CLI 重問同
    一個工具呼叫時,對回**同一筆** approvals 列與同一張卡(DB 側由
    `_cc2_approval_db_upsert` 復活同列、卡片流同 id 原位替換),而不是另開
    一張新卡、留舊卡懸空到 TTL。SDK 的 can_use_tool 回呼拿不到 tool_use_id,
    (session, tool, 正規化參數) 是拿得到的最穩定持久 key。
    飛行中撞號(同參數同時問兩次)由呼叫端加亂數後綴讓開 —— 穩定性只為
    「重啟後重問」服務,不犧牲活 waiter。
    """
    basis = f"{name}|{tool}|" + json.dumps(tool_input or {}, sort_keys=True,
                                           ensure_ascii=False, default=str)
    return "cc2-" + hashlib.sha1(basis.encode("utf-8", "replace")).hexdigest()[:16]


def _tool_summary(tool: str, tool_input: dict) -> str:
    """tool_use 的一行摘要(工具卡 / 審批 detail 共用)。Bash 顯示指令、檔案
    工具顯示路徑,其他壓成 compact JSON —— 手機上一行看得懂就好。"""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash" and tool_input.get("command"):
        txt = str(tool_input["command"]).splitlines()[0]
    elif tool_input.get("file_path"):
        txt = str(tool_input["file_path"])
    elif tool_input.get("path"):
        txt = str(tool_input["path"])
    else:
        try:
            txt = json.dumps(tool_input, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            txt = str(tool_input)
    txt = " ".join(txt.split())
    # grapheme 邊界(見 cjk_text):120 字的一行摘要被切出半個 emoji 特別醜。
    return cjk_text.clip(txt, 117) if len(txt) > 120 else txt


# ── 歷史種子(transcript jsonl → 卡片)────────────────────────────────────────
# SDK 每條 session 都落 ~/.claude/projects/<munged-workdir>/<sid>.jsonl
# (munge 慣例同 bridge._cc_project_dir:'/'→'-')。cc2 card store 是 live-only
# in-memory —— bridge 重啟後 app 打開會是一片空白,所以 session 重建時把最近
# 的對話種回去。解析自包含(不 import bridge),過濾清單鏡像 _fmt_cc_event。

# 直接用 carddigest 的那一份,**不留複本**(2026-10-29)。
# 原本是逐字抄一遍 `carddigest.PLUMBING_TAGS`,兩份必然漂移 —— 而契約 §0/§6
# 明寫「digest 的責任在 bridge:一份 parser、伺服器端、所有終端共享」。
# 哪天有人在 carddigest 補一個新的水管標記,cc2 這條路會安靜地漏出來。
_SEED_SKIP_TAGS = carddigest.PLUMBING_TAGS


def _seed_row(d):
    """一行 transcript jsonl → (role, text, ts) 或 None(工具水管/系統訊息/
    非文字內容一律略過 —— 種子只還原「人打的字」與「模型的回覆」)。"""
    if not isinstance(d, dict):
        return None
    t = d.get("type")
    msg = d.get("message") if isinstance(d.get("message"), dict) else {}
    ts = carddigest._epoch(d.get("timestamp"))
    if t == "user":
        # 旗標先行,理由同 carddigest(壓縮交接包的標籤落在 80 字窗外)。
        if carddigest.is_harness_event(d):
            return None
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            return None            # list = tool_result 水管,不是打字輸入
        if any(tag in content.lstrip()[:80] for tag in _SEED_SKIP_TAGS):
            return None
        return ("user", content, ts)
    if t == "assistant":
        content = msg.get("content")
        if not isinstance(content, list):
            return None
        texts = [b.get("text") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"
                 and b.get("text")]
        if not texts:
            return None
        return ("assistant", "\n".join(texts), ts)
    return None


# ── 卡片流 digest(契約 §1/§3/§6,與 S2/S3/S4 同款)──────────────────────────

class CC2Digest(carddigest.ApprovalCardMixin):
    """一條 cc2 session 的卡片 digest。來源 = 歷史種子(session 重建時從
    SDK transcript jsonl 撈最近對話,見 `CCSdkSession._seed_history`)+
    live SDK 訊息流;種子一定先於 live 事件落卡,順序不倒置。

    出卡規則(app 零改動的關鍵):
    - assistant 文字:stream_event 的 text_delta 累積成**同一張** draft 卡
      rev++/final:false;整則 AssistantMessage 落定 → 同卡 final:true 全文覆蓋。
    - tool_use block → 一張精簡工具卡(kind "text","🔧 工具: 摘要")。
    - ResultMessage → turn end 事件 + status idle;is_error → 錯誤卡。
    - 審批卡走 ApprovalCardMixin(三 provider 同一套 upsert/resolve)。
    """
    _appr_prefix = "card-cc2-appr-"
    _appr_source = "cc2"
    _appr_default_title = "Claude Code 等待核准"

    def __init__(self, name: str):
        self.busy_since: float = 0.0   # 回合起算(epoch);turn_begin 設、turn_end 清
        self.last_event_at: float = 0.0  # 最後活動(epoch);v2_rows 給 app 排序用
        self.ctx_tokens: int = 0       # 目前上下文佔用 token(0 = 還不知道)
        self.ctx_max: int = 0          # 這個模型的上下文上限
        self.ctx_pct: float = 0.0      # 佔用百分比(0–100)
        self.mode: str = ""            # 權限模式鏡像(CCSdkSession 同步進來)
        self.model: str = ""           # 模型鏡像(同上);空 = 跟隨 CLI 預設
        self.name = name
        self.store = carddigest.SessionCardStore()
        self.store.media_session_id = f"cc2:{name}"
        self.busy = False
        self.prompt = None          # pending approval title(mixin 會讀寫)
        self.usage_limit: dict | None = None  # 限額錯誤分類(turn_begin 清)
        self.queue_depth = 0
        self._seq = 0               # 卡 id 序號(單調遞增,replay 不撞號)
        self._draft_id = ""         # 進行中 assistant draft 卡 id
        self._draft_text = ""
        # tool_use_id → (卡 id, 工具名, 呼叫摘要)。工具結果回來時用它找回
        # 原本那張工具卡,把結果**回填到同一張**(不另開卡,手機上才不洗版)。
        self._tool_cards: dict = {}

    def _next_id(self, tag: str) -> str:
        self._seq += 1
        return f"card-cc2-{self.name}-{tag}{self._seq}"

    def _status(self, label: str = ""):
        self.store.set_status(carddigest.apply_usage_limited({
            # busy_since:app 的 WorkingBar 靠它顯示「已 N 秒」—— 沒有的話
            # 2 秒與 30 分鐘長得一模一樣(tmux 那邊早就有,cc2 漏了)。
            # mode:權限模式,app 的模式選擇器讀這個;原本硬寫 None → 畫面空白。
            # mode/model 由 CCSdkSession 在送出前注入(digest 不持有它們)。
            "busy": self.busy, "mode": self.mode or None,
            "busy_since": self.busy_since or None,
            "model": self.model or None,
            # context:tmux 那邊早有(_cc_context_usage_cached),cc2 原本整個
            # 沒有 —— 長對話逼近上限時使用者完全看不到,只會莫名被壓縮。
            # 刻意**不**放累計花費:機主 2026-10-28 明確要求拿掉費用預估
            # (「那個數字很不精準常常看的很奇怪」)。
            "context": ({"used": self.ctx_tokens, "size": self.ctx_max,
                         "pct": round(self.ctx_pct, 1)}
                        if self.ctx_max else None),
            # ⚠️ **也要吐 `usage`**(2026-10-29)。tmux 路徑把上下文用量放在
            # `status["usage"]`,而 bridge 自己的註解寫著「app 的 ContextUsage
            # decoder 直接吃」那個鍵。cc2 只放 `context` → app 解不到 →
            # **整個上下文儀表空白,而且全綠、沒報錯**。這是「名字對不上」那種
            # 最難查的失效:看起來什麼都正常,就是不顯示。
            # 兩個鍵都吐(同一份資料),等 app 兩邊都收斂到一個名字再談移除。
            "usage": ({"used": self.ctx_tokens, "size": self.ctx_max,
                       "pct": round(self.ctx_pct, 1)}
                      if self.ctx_max else None),
            "prompt": self.prompt,
            # blocked:對齊 tmux 的同名欄位(2026-08-18「隱形卡住」事故之後
            # 加的)。cc2 卡住的形態只有一種 —— 有審批/提問在等人回答,
            # 回合就停在那裡。欄位名刻意與 tmux 一致,app 不用分 provider。
            "blocked": bool(self.prompt),
            "phase": "run" if self.busy else "idle",
            "queue_depth": self.queue_depth,
            "label": label or ("等待核准" if self.prompt else
                               ("回覆中" if self.busy else "待命")),
        }, getattr(self, "usage_limit", None)))

    def turn_begin(self, turn_id: str):
        self.busy = True
        self.usage_limit = None   # 新回合開得起來 = 限額已解
        self.busy_since = time.time()
        self.last_event_at = self.busy_since
        self.store.turn_id = turn_id
        self.store.saw_output = False
        self.store.last_tool = ""
        self.store.push_turn("begin", turn_id)
        self._status("已送出,等待回覆。")

    def last_assistant_text(self) -> str:
        """最後一則**真的回覆**的純文字(推播摘要用)。

        只認 origin=cc2.assistant。不能只看 role=="assistant" —— 工具卡
        (「🔧 Bash: …」)和終端接手提示卡也都是 assistant,一個沒出文字、
        只跑了工具的回合會把「🔧 Bash: git status」或「📎 終端接手:
        claude --resume …」當成推播內容推到手機上。
        歷史種子卡(origin 空)也排除:那是上一輪的話,不是這一輪的結果。
        """
        for c in reversed(list(self.store.cards.values())):
            body = c.get("body") or {}
            if body.get("origin") != "cc2.assistant":
                continue
            t = str(body.get("text") or "").strip()
            if t:
                return t
        return ""

    def user_card(self, text: str, attachments: list | None = None,
                  client_id: str = ""):
        """使用者送出的回顯卡。attachments 帶 on-disk path(bridge 存好的),
        app 才顯示得出縮圖;client_id 讓 app 的待送泡泡對得上這張卡。"""
        body = {"text": text, "fallback_text": text}
        if attachments:
            body["attachments"] = [dict(a) for a in attachments if isinstance(a, dict)]
        if client_id:
            body["client_id"] = str(client_id)
        self.store.upsert_card(carddigest.make_card(
            self._next_id("u"), self.store.turn_id, "user", "text", body))

    def seed_card(self, role: str, text: str, ts: float, idx: int):
        """歷史種子卡:final:true、帶原始 ts(權威時間)、不掛 turn。

        `idx` = 這張卡在本次種子序列中的位置,**用來產穩定 id**。
        原本用 `self._next_id("h")`(共用遞增計數器)—— 那不冪等:同一條對話
        重種一次,`_seq` 已經往前走,於是同樣的歷史拿到**不同的** card id,
        app 端(快取 key = session_id + card.id + rev)會把整段歷史**疊第二份**。
        tmux 路徑是用事件 uuid 衍生 id + `store.seeded` 閂,這裡比照其精神:
        id 由位置決定,重種就是對同一批 id 做 upsert(契約 §5:同 id → 替換渲染)。
        """
        self.store.upsert_card(carddigest.make_card(
            f"card-cc2-{self.name}-h{idx}", "", role, "markdown",
            {"text": text, "fallback_text": text}, ts=ts))

    def text_delta(self, delta: str):
        if not delta:
            return
        if not self._draft_id:
            self._draft_id = self._next_id("m")
            self._draft_text = ""
        self._draft_text += delta
        self.last_event_at = time.time()
        self.store.saw_output = True
        self.store.last_tool = ""
        self.store.upsert_card(carddigest.make_card(
            self._draft_id, self.store.turn_id, "assistant", "markdown",
            {"text": self._draft_text, "fallback_text": self._draft_text,
             "origin": "cc2.assistant"},
            final=False))
        self._status("回覆中")

    def assistant_final(self, text: str):
        """整則 assistant 訊息落定:有 draft 就同卡 final:true 全文覆蓋(全文
        為權威,delta 漏拼也會被蓋正);沒 draft(partial 缺席)直接出終卡。"""
        if text:
            cid = self._draft_id or self._next_id("m")
            self.store.saw_output = True
            self.store.upsert_card(carddigest.make_card(
                cid, self.store.turn_id, "assistant", "markdown",
                {"text": text, "fallback_text": text,
                 "origin": "cc2.assistant"}))
        self._draft_id = ""
        self._draft_text = ""

    def media_card(self, items: list, tool: str = ""):
        """工具回傳的圖 → 一張 attachment 卡(與 CC/CX/OpenClaw 同款形狀)。
        cc2 原本完全不處理工具結果,所以截圖/MCP 直回圖一律落空 ——
        `/app/v2/sessions/cc2:x/media` 永遠是空的(2026-10-29 稽核)。"""
        items = [i for i in (items or []) if isinstance(i, dict)]
        if not items:
            return
        label = f"🖼 {tool} 回傳 {len(items)} 張圖" if tool else \
            f"🖼 回傳 {len(items)} 張圖"
        self.store.upsert_card(carddigest.make_card(
            self._next_id("img"), self.store.turn_id, "assistant", "text",
            {"text": label, "fallback_text": label,
             "origin": "cc2.media", "attachments": items}))
        self.store.saw_output = True
        self.last_event_at = time.time()

    def tool_card(self, tool: str, summary: str, use_id: str = "", inp=None):
        """工具呼叫卡。**`kind="tool_call"`,與 tmux 路徑同形狀**(2026-10-29)。

        原本出 `kind="text"`(一行「🔧 Bash: git status」)。app 對 `tool_call`
        有專屬渲染(工具列 + `body.patch` → **diff chip**),壓成 text 之後那些
        全部失效 —— 使用者看到的是「工具步驟變成一行純文字、改檔案看不到 diff」。
        cc2 的目標是取代 tmux,不能在這一格退步。

        `patch` 由 `carddigest._tool_patch` 從 tool input 合成(Edit/Write/
        MultiEdit/NotebookEdit),與 tmux 走同一支 —— 一份 parser(契約 §0)。
        """
        cid = f"card-cc2-{self.name}-tc-{use_id}" if use_id else self._next_id("t")
        cmd = (summary or "").splitlines()[0][:200] if summary else ""
        fb = f"› 🔧 {tool}" + (f" `{cmd}`" if cmd else "")
        body = {"tool": tool, "summary": cmd, "fallback_text": fb}
        patch = carddigest._tool_patch(tool, inp if isinstance(inp, dict) else {})
        if patch:
            body["patch"] = patch
        self.store.upsert_card(carddigest.make_card(
            cid, self.store.turn_id, "assistant", "tool_call", body))
        # agent 看圖(Read 一張 PNG 之類):補 attachment 卡,手機直接顯示縮圖。
        # 這條 cc2 原本完全沒有 —— 只有 base64 的那一半(見 `media_card`)。
        img = carddigest._image_path_in(inp if isinstance(inp, dict) else {})
        if img:
            fname = img.rsplit("/", 1)[-1]
            ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            self.store.upsert_card(carddigest.make_card(
                f"{cid}-img", self.store.turn_id, "assistant", "attachment",
                {"filename": fname, "path": img,
                 "mime": carddigest._IMAGE_MIME.get(ext, "image/png"),
                 "fallback_text": f"🖼 {fname}"}))
        if use_id:
            # 第四格 = 是否已回填過真輸出(D6:避免被後到的空結果蓋掉)
            self._tool_cards[str(use_id)] = (cid, tool, cmd, False)
        self.store.last_tool = tool
        self._status(f"執行 {tool}")

    def tool_result(self, use_id: str, result: str, is_error: bool = False):
        """工具結果回填到原本那張工具卡。

        為什麼要有這個:cc2 原本只出「🔧 Bash: git status」,**結果從來不顯示**
        —— 使用者看得到它跑了什麼,看不到跑出什麼。tmux 路徑在 pane 裡本來就
        看得到(那是它唯一的優點之一)。2026-10-29 補。
        結果可能很長(編譯輸出動輒上萬字),截斷並明說截了 —— 手機上塞全文
        不但沒用,還會把卡片流撐爆。
        """
        row = self._tool_cards.get(str(use_id))
        if not row:
            return
        cid, tool, summary, filled = row
        body = (result or "").strip()
        if not body and filled:
            # D6:同一個 tool_use_id 可能回來兩次(例如先文字、再純圖的那則)。
            # 第二次是空的就**不要蓋掉**已經收到的真輸出 —— 否則使用者剛看到
            # 編譯輸出,下一瞬間變成「(沒有輸出)」。
            return
        head = f"🔧 {tool}: {summary}" if summary else f"🔧 {tool}"
        if not body:
            body = "(沒有輸出)"
        self._tool_cards[str(use_id)] = (cid, tool, summary, True)
        # 2000 對齊 tmux 路徑的 `carddigest._TOOL_RESULT_MAX`(原本 800,
        # 同一份編譯輸出在 cc2 上被多截掉一半)。
        limit = 2000
        if len(body) > limit:
            body = body[:limit] + f"\n…(還有 {len(result.strip()) - limit} 字,"\
                                  "完整輸出在終端機接手時看得到)"
        # **獨立的 `tool_result` 卡**,不回填進 tool_call 那張(2026-10-29)。
        #
        # 原本是「一張卡原地改寫」—— 刻意避免洗版,但代價是:
        #   · kind 只能是 `text`(同一張卡不能從 tool_call 變成 tool_result)
        #   · 於是 app 的可折疊結果框失效,而且 tool_call 的 patch/diff chip
        #     會被結果文字蓋掉
        # tmux 路徑一直是兩張分開的卡,app 的渲染也是照那個形狀做的。要取代
        # 就得同形狀 —— id 用 `tr-{use_id}` 與 tool_call 的 `tc-{use_id}` 配對,
        # 仍然冪等(同一個 tool_use_id 回來兩次是 upsert 不是新增)。
        rid = f"card-cc2-{self.name}-tr-{use_id}" if use_id else self._next_id("tr")
        fb = f"{head}\n{'⚠️ 失敗' if is_error else '↳'} {body}"
        self.store.upsert_card(carddigest.make_card(
            rid, self.store.turn_id, "assistant", "tool_result",
            {"text": body, "fallback_text": fb, "tool": tool,
             "is_error": bool(is_error), "origin": "cc2.tool"}))
        self.last_event_at = time.time()

    def notice_card(self, text: str):
        """非錯誤的系統說明卡(ops #126:排隊等接管的說明)。
        與 error_card 同形(system/text),但不過 error 分類、不碰
        usage_limit —— 「在排隊」不是錯誤,不准把 session 畫成紅的。"""
        self.store.upsert_card(carddigest.make_card(
            self._next_id("n"), self.store.turn_id, "system", "text",
            {"text": str(text), "fallback_text": str(text)}))

    def error_card(self, text: str, meta: dict | None = None):
        # usage_limit 分類(t3code):CC SDK 的限額文案長
        # "Claude AI usage limit reached|<reset epoch>" —— error_card_body
        # 命中時 body 附 meta {error_kind, reset_at},status 蓋 usage_limited。
        # `meta` 參數:呼叫端已從**原始**例外分類好時直接帶入(人話 hint
        # 會讓文字分類對不上,見 _run_turn_safe)。
        body, ul_meta = carddigest.error_card_body(str(text))
        ul_meta = ul_meta or (dict(meta) if meta else None)
        if ul_meta:
            self.usage_limit = ul_meta
            body["meta"] = dict(ul_meta)
        self.store.upsert_card(carddigest.make_card(
            self._next_id("e"), self.store.turn_id, "system", "text", body))

    def turn_end(self, error: str = ""):
        self.busy = False
        self.busy_since = 0.0            # 回合結束 → 計時器收掉,不跨回合累加
        self.last_event_at = time.time()
        if error:
            self.error_card(error, meta=self.usage_limit)
        self.store.push_turn("end", self.store.turn_id)
        self.store.turn_id = ""
        self.store.last_tool = ""
        self._draft_id = ""
        self._draft_text = ""
        self._tool_cards.clear()   # 不跨回合累積(長 session 會無上限長大)
        self._status()
        # 2026-11-17:回合收尾掃一次「這輪的卡裡有沒有本機產出物」→ 掛成可點
        # 附件。cc2 原本**完全沒接**這條管線(只有 base64 圖那半條),所以
        # agent 產的影片/PDF 在 Pocket 只是一行裸路徑。射後不理、整段 fail-safe。
        if MEDIA_ATTACH is not None:
            try:
                MEDIA_ATTACH(self.store,
                             getattr(self.store, "media_session_id", ""))
            except Exception as e:  # noqa: BLE001 — 附件絕不准弄壞回合收尾
                _log("cc2_media_attach_failed", session=self.name,
                     error=type(e).__name__, error_message=str(e)[:120])


# ── session 本體 ────────────────────────────────────────────────────────────

class CCSdkSession:
    """一條 cc2 session = 一顆常駐 ClaudeSDKClient(跨 turn 保活)+ 一份
    digest + 一條輸入佇列。同時只跑一個 turn;忙碌時輸入排隊,turn 結束
    drain(鏡像 CX pending_inputs 語意)。client 死掉(process 沒了/串流斷)
    → 錯誤卡 + 收 idle + teardown,下一則輸入 lazy 重建(鏡像 Cindy 的
    teardownDeadHandle)。"""

    def __init__(self, registry: "CCSdkRegistry", name: str,
                 workdir: str = "", permission_mode: str = "",
                 sdk_session_id: str = "", model: str = ""):
        self.registry = registry
        self.name = name
        self.workdir = os.path.expanduser(workdir or "~")
        self.permission_mode = _clamp_mode(permission_mode or "acceptEdits")
        self.sdk_session_id = sdk_session_id or ""
        self.model: str = (model or "").strip()   # 空 = 跟隨 CLI 預設;傳給 ClaudeAgentOptions
        # RC 自動交接的 runtime 狀態(不落 state 檔:bridge 重啟後 RC 行程
        # 若還活著,下一則輸入的收回邏輯會重新偵測到它,不需要記憶)。
        self._rc_reclaimed = False          # 這輪持有權是從 RC 手上收回的
        self._rc_handback_task = None       # 延遲歸還的 asyncio task
        self._rc_wait_task = None           # held-elsewhere 排隊等接管的 waiter(#126)
        self._held_notice_at = 0.0          # 上次出「排隊中」說明卡的時刻(防洗版)
        # 建立時可釘的其他 SDK 選項(tmux 那邊有一整個 pin 目錄,cc2 原本
        # 只有 workdir/permission_mode)。只收白名單內的鍵 —— 這份 dict 會
        # 落進 state 檔,不能讓任意鍵直通 ClaudeAgentOptions 建構子。
        self.spawn_opts: dict = {}
        # 自癒(invalid resume)換掉的舊 sdk_session_id。保留是為了歷史翻頁 ——
        # 換 id 之後舊那份 transcript 還在磁碟上,但沒人記得它屬於這條 session,
        # 於是 history_page 永遠撈不到、重啟後更是徹底失聯(2026-10-29 稽核)。
        self.prior_session_ids: list[str] = []
        self.in_flight_prompt: str = ""  # 正在跑的那則(重啟後用來說明中斷)
        self.archived: bool = False      # 封存 = 不列出來,對話不刪
        self.digest = CC2Digest(name)
        # digest 自己不知道權限模式/模型,但 app 的狀態列要顯示 —— 同步鏡像進去。
        self.digest.mode = self.permission_mode
        self.client = None
        self.queue: list[str] = []       # 忙碌時的輸入佇列(turn end 後 drain)
        self.busy = False
        self._task: asyncio.Task | None = None
        # approve_for_session 記憶:此 session 已「本次全允許」的工具名。
        # 純 in-memory —— bridge 重啟/session 重建即清空,之後第一次仍會
        # 出卡再問(fail-safe:寧可多問,不留跨進程的隱形放行)。
        self.session_allowed_tools: set[str] = set()
        self._seed_history()

    def history_page(self, limit: int = 40, offset: int = 0) -> dict:
        """歷史分頁(對應 tmux 的 `/ccsessions/{name}/history`)。

        `_seed_history` 只放最近 N 則進卡片流,再往前就沒有了 —— 長對話等於
        翻不回去。這支直接讀 transcript jsonl,給 app 往前捲:offset 從**最新**
        往回數,回傳 `more` 告訴它還有沒有更早的。
        """
        out = {"messages": [], "more": False, "total": 0}
        # 跨自癒讀:自癒換掉 sdk_session_id 之後,舊那份 transcript 還在磁碟上。
        # 只讀當前 id 的話,換 id 之前的對話永遠翻不回來。按時間順序(舊→新)
        # 串起來,舊的在前。
        ids = [i for i in (self.prior_session_ids or []) if i]
        if self.sdk_session_id:
            ids.append(self.sdk_session_id)
        if not ids:
            return out
        proj = os.path.join(_claude_projects_root(), _project_key(self.workdir))
        rows = []
        truncated = False
        # 每檔讀取上限。transcript 長起來是數十 MB,整檔讀進來(而且這支由
        # async 路由呼叫)會把事件圈凍住 —— 所有 HTTP、所有 SSE 一起卡
        # (2026-10-29 盤查)。只讀尾端,翻到底就誠實說還有更早的。
        cap = 1 << 23          # 8 MiB/檔
        for sid in ids:
            path = os.path.join(proj, f"{sid}.jsonl")
            try:
                with open(path, "rb") as fb:
                    size = os.fstat(fb.fileno()).st_size
                    if size > cap:
                        fb.seek(size - cap)
                        fb.readline()      # 丟掉被切半的那一行
                        truncated = True
                    raw = fb.read()
                lines = raw.decode("utf-8", "replace").splitlines()
            except FileNotFoundError:
                continue
            except Exception as e:  # noqa: BLE001
                _log("cc2_history_page_failed", session=self.name,
                     sdk_session=sid[:12], error=str(e)[:160])
                continue
            for ln in lines:
                try:
                    d = json.loads(ln)    # _seed_row 收的是解析後的 dict
                except Exception:  # noqa: BLE001
                    continue
                row = _seed_row(d)
                if row:
                    rows.append({"role": row[0], "text": row[1], "ts": row[2]})
        out["total"] = len(rows)
        limit = max(0, int(limit or 0))
        if offset:
            # offset 從最新往回數;超過總數 → 空頁(不是繞回去拿最舊那幾則)。
            rows = rows[:max(0, len(rows) - max(0, int(offset)))]
        page = rows[-limit:] if (rows and limit) else []
        # truncated = 我們只讀了尾端,前面還有讀不到的 → more 必為真,
        # total 也只是「讀得到的範圍內」的數量,不假裝是全部。
        out["more"] = (len(rows) > len(page)) or truncated
        out["truncated"] = truncated
        out["messages"] = page
        return out

    def _seed_history(self) -> None:
        """歷史種子:transcript jsonl 的尾端 N 行(CC_SDK_HISTORY_SEED,預設 200)
        經 **`carddigest.cc_event_to_cards`** 翻成 final:true 卡(原角色/原 ts/
        uuid 衍生 id),先於一切 live 事件 —— 與 tmux 路徑同一套翻譯、同份量。
        jsonl 缺席 = 全新對話,安靜跳過(但有 sdk_session_id 卻找不到檔要留痕);
        整檔讀不動/個別行壞掉容忍,各 log 一次,絕不擋 session 起步。"""
        if not self.sdk_session_id:
            return
        limit_lines = history_seed_limit()
        if limit_lines <= 0:
            return
        path = os.path.join(_claude_projects_root(),
                            _project_key(self.workdir),
                            f"{self.sdk_session_id}.jsonl")
        try:
            # 只讀尾端。整檔 readlines 不行:transcript 長起來是數十 MB,而這支
            # 在 `__init__` 裡、由 `load()` 在請求/開機路徑上呼叫 —— 一條長對話
            # 就能讓那個請求卡住(複查抓到)。種子只要最後 N 則,尾端夠了。
            tail_bytes = 1 << 20          # 1 MiB,遠大於 40 則對話
            with open(path, "rb") as fb:
                size = os.fstat(fb.fileno()).st_size
                if size > tail_bytes:
                    fb.seek(size - tail_bytes)
                    fb.readline()         # 丟掉被切半的那一行
                raw = fb.read()
            lines = raw.decode("utf-8", "replace").splitlines()
        except FileNotFoundError:
            # ⚠️ 這條**不是**「全新對話」—— 那種情況在最上面
            # `if not self.sdk_session_id` 就已經回去了。走到這裡代表
            # **有 sdk_session_id 卻找不到它的 transcript**,成因通常是
            # project key 算不對、或 transcript 被清掉。
            #
            # 原本這條完全無聲。後果:2026-10-29 `_project_key` 改用 SDK 官方
            # 演算法(解 symlink、非英數全換)而測試還自己重刻,seed 去讀了另一個
            # 目錄 → 歷史整段不見、**零線索**,花了一整輪才追到。
            # 種子讀不到不該擋 session 起步,但**必須留痕**。
            #
            # `dir_exists` 是關鍵鑑別訊號,而且不洩路徑(避免家目錄進 log):
            #   False → project key 對不上(本次事故的形狀)
            #   True  → key 是對的,transcript 真的不在
            _log("cc2_history_seed_missing", session=self.name,
                 sdk_session=(self.sdk_session_id or "")[:8],
                 dir_exists=os.path.isdir(os.path.dirname(path)))
            return
        except Exception as e:  # noqa: BLE001
            _log("cc2_history_seed_failed", session=self.name,
                 error=type(e).__name__, error_message=str(e)[:200])
            return
        # ── 走共用 digest(2026-10-29)───────────────────────────────────────
        #
        # 原本自己用 `_seed_row` 只撈 user/assistant 的**純文字**,於是進場看到的
        # 歷史裡:工具步驟、工具結果、thinking、截圖、**diff 全部不見**。
        # 使用者的感受是「歷史不見了」—— 而 tmux 路徑一直都有,因為它走
        # `carddigest.cc_event_to_cards`(見 bridge 的 `_cc_digest_lines`)。
        #
        # cc2 當初就是為了**取代** tmux,所以進場內容不能比它少。改走同一套翻譯:
        #   · 一次拿到 tool_call(含 `body.patch` = app 的 diff chip 來源)、
        #     tool_result、attachment、thinking
        #   · card id 由 **jsonl 的 uuid** 衍生 → 天然冪等(比我原本的 idx 更對:
        #     uuid 綁的是「那一則事件」,位置綁的是「這次讀到的第幾筆」)
        #   · 契約 §0「digest 的責任在 bridge:一份 parser、所有終端共享」
        #
        # 上限也跟著改成與 tmux 同語意:切的是**原始行數**(預設 200 行)而不是
        # 「過濾後 40 則」—— 一行可能產 0..n 張卡,用則數切會把工具步驟算進額度。
        tail = lines[-limit_lines:] if limit_lines > 0 else lines
        sink = None
        if MEDIA_SINK is not None:
            try:
                sink = MEDIA_SINK(f"cc2:{self.name}")
            except Exception as e:  # noqa: BLE001 — 媒體落地是加分項,不擋 seed
                _log("cc2_history_seed_media_sink_failed", session=self.name,
                     error=type(e).__name__)
        cards, bad = 0, 0
        # 持久鏡射抑制(ops #125 第二波):seed 卡 id 是 uuid 衍生(card-cc-*),
        # 與 live 串流已鏡進 event_log 的同內容卡(card-cc2-*)不同套 id,每次
        # 重啟 seed 都會把「重啟前活動窗」再灌一份進 event_log → app 補洞一拉
        # 整段雙胞胎。seed 只暖記憶體 store(冷載 snapshot),持久脊椎歸 live
        # 串流;tail follower 接的外部行程回合不在此範圍,照常鏡射。
        self.digest.store.suppress_milestones = True
        try:
            for off, line in enumerate(tail):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:  # noqa: BLE001
                    bad += 1
                    continue
                try:
                    batch = carddigest.cc_event_to_cards(
                        d, _seed_card_uid(d, path, off),
                        turn_id="",              # 歷史不掛回合
                        image_sink=sink)
                    # 原生血緣(uuid / parentUuid / 穿過隱藏事件的祖先)——
                    # LINE 的回覆串接靠這三欄。P6 之前這段長在 tmux 的
                    # `_cc_digest_lines` 裡,已搬進 carddigest 共用。
                    carddigest.tag_native_ancestry(self.digest.store, d, batch)
                    for card in batch:
                        card["final"] = True     # 歷史一律定稿(不是草稿)
                        self.digest.store.upsert_card(card)
                        cards += 1
                except Exception as e:  # noqa: BLE001 — 單一事件翻譯失敗不擋整段
                    bad += 1
                    _log("cc2_history_seed_card_failed", session=self.name,
                         error=type(e).__name__, error_message=str(e)[:160])
        finally:
            self.digest.store.suppress_milestones = False
        if bad:
            _log("cc2_history_seed_bad_lines", session=self.name,
                 skipped=bad)
        if cards:
            _log("cc2_history_seeded", session=self.name, cards=cards,
                 lines=len(tail))

    # ── 輸入 ──

    async def submit(self, text: str, attachments: list | None = None,
                     client_id: str = "") -> dict:
        """統一輸入入口(v2_session_input 的 cc2 分支):忙碌 → 排隊不回 4xx
        (與 CX 同語意,app 靠 `queued` 欄位畫「已排入佇列」)。"""
        if self.busy or (self._task is not None and not self._task.done()):
            self.queue.append((text, attachments or [], client_id))
            self.digest.queue_depth = len(self.queue)
            self.digest._status()
            # 排隊即落地(2026-12-21 P2):原本排隊項目只靠別的 save 順路帶走,
            # bridge 在「排入 → 下一次 save」的窗口重啟,排隊的那幾則就無聲
            # 蒸發 —— state 檔裡的 `queued` 是舊的。
            self.registry.save()
            _log("cc2_input_queued", session=self.name, depth=len(self.queue))
            return {"delivery": "queued", "queued": True,
                    "queue_depth": len(self.queue)}
        if self._held_elsewhere_now():
            # 被別的 claude 行程持有(RC 線在作業/終端機接走)(ops #126)。
            # 原本這裡會一路走進 _ensure_client 的防線 → RuntimeError →
            # 訊息變錯誤卡,使用者只能手動重試到對方忙完(12-30 當天 21 次,
            # 機主原話「操作起來真的很煩」)。防線本身不能拆(無檔案鎖,
            # 雙寫入者 = transcript 分岔);改的是待遇:**排隊**,由 waiter
            # 輪詢等 RC 收尾自動接管放行 —— 與忙碌排隊同一套 UI 語意。
            self.queue.append((text, attachments or [], client_id))
            self.digest.queue_depth = len(self.queue)
            self.registry.save()
            self._ensure_rc_wait()
            now = time.time()
            if now - self._held_notice_at > 600:   # 10 分鐘最多一張說明卡
                self._held_notice_at = now
                self.digest.notice_card(
                    "這條對話正被另一個 claude 行程使用(官方 app 的"
                    " remote control 線在作業,或你在終端機接走了)。"
                    "訊息已排隊,等它告一段落會自動送入。")
            self.digest._status()
            _log("cc2_input_parked_held", session=self.name,
                 depth=len(self.queue))
            return {"delivery": "queued", "queued": True,
                    "queue_depth": len(self.queue),
                    "held_elsewhere": True}
        if self.queue:
            # 只會在 bridge 重啟後發生:重啟前排隊中的輸入由 load() 原樣接回,
            # 但沒有回合在跑、也就沒有 turn_end 去 drain 它們。原本新輸入會
            # 直接開跑 = **插隊**(重啟前排的永遠輪不到,直到這則跑完)。
            # 改成:新輸入照順序排到隊尾,先放行還原的隊頭 —— 順序不倒置。
            self.queue.append((text, attachments or [], client_id))
            nxt = self.queue.pop(0)
            self.digest.queue_depth = len(self.queue)
            self.registry.save()
            _log("cc2_restart_queue_resumed", session=self.name,
                 depth=len(self.queue))
            if isinstance(nxt, tuple):
                self._start_turn(nxt[0], attachments=nxt[1],
                                 client_id=nxt[2] if len(nxt) > 2 else "")
            else:
                self._start_turn(str(nxt))
            return {"delivery": "queued", "queued": True,
                    "queue_depth": len(self.queue)}
        self._start_turn(text, attachments=attachments, client_id=client_id)
        return {"delivery": "accepted", "queued": False}

    def _start_turn(self, text: str, attachments: list | None = None,
                    client_id: str = "") -> None:
        self._cancel_rc_handback()   # 新回合來了,先別把對話交還官方 app
        self.busy = True
        self._task = asyncio.get_event_loop().create_task(
            self._run_turn_safe(text, attachments or [], client_id))

    async def _run_turn_safe(self, text: str, attachments: list | None = None,
                             client_id: str = "") -> None:
        """turn 外殼:任何例外都收斂成錯誤卡 + idle,**絕不**讓 provider
        例外往上炸掉 dispatch/通知路徑(bridge 全域慣例)。"""
        cancelled = False
        try:
            await self._run_turn(text, attachments or [], client_id)
        except asyncio.CancelledError:
            # 沒有任何程式碼會 cancel 這顆 task(interrupt 走 client.interrupt(),
            # 回合自己收尾)—— 走到這裡 = **事件圈正在收攤 = bridge 要重啟**。
            # 這時**不准**清 in_flight_prompt、不准 save:回合起點已把
            # in_flight 落進 state 檔(見 _run_turn),重啟後 load() 靠它出
            # 「被中斷」說明卡。原本 finally 無條件清掉再 save → 優雅關機
            # (SIGTERM)時 state 檔裡 in_flight 是空的,中斷**無聲吞掉**
            # —— 只有 kill -9 那種死法才看得到說明卡(2026-12-21 P2)。
            cancelled = True
            self.digest.turn_end()
            raise
        except Exception as e:  # noqa: BLE001
            _log("cc2_turn_error", session=self.name, error=type(e).__name__,
                 error_message=str(e)[:200])
            await self._teardown_client()
            # 認證/額度類錯誤給人看得懂的指路,不要丟 SDK 例外字串。
            hint = self._auth_hint(e)
            # usage_limit 分類要吃**原始**例外文案 —— hint 是中文人話,
            # 分類器的英文樣式對不上;先記到 digest,turn_end 的 _status
            # 就會蓋 phase=usage_limited。
            ul_meta = carddigest.classify_error(str(e))
            if ul_meta:
                self.digest.usage_limit = ul_meta
            self.digest.turn_end(
                error=hint or f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            # 回合收尾刷一次上下文用量 —— 放這裡而不是每個 delta,因為它是一次
            # SDK 來回;每個 token 都問會把串流拖垮。
            try:
                await self.refresh_context_usage()
            except BaseException:  # noqa: BLE001
                # 連 CancelledError 一起吞:這段跑在 finally 裡,往外丟的話
                # 下面的 busy=False / queue drain 全都不會執行,session 就
                # 永遠停在「回覆中」(D7)。這個數字不值得那個風險。
                pass
            # 關機中的判準有**兩種形狀**,兩種都算「這回合沒跑完」:
            #   ① `cancelled` —— 事件圈收攤把 task 取消掉(硬收)。
            #   ② `registry.shutting_down` —— bridge 的 shutdown 掛鉤**主動**
            #      收掉 client(軟收)。這時 `receive_response()` 會因為連線被
            #      斷而拋例外,走的是上面的 `except Exception` 分支,
            #      `cancelled` **是 False**。
            # 只看 ①(原本的寫法)的話,軟收會被當成「回合正常結束」→ 下面
            # 清掉 in_flight + save → state 檔裡什麼都沒有 → 重啟後
            # load() 的「被中斷」說明卡**不會出現**,中斷又被無聲吞掉
            # —— 正是 2026-12-21 P2 修掉的那個洞原地復活。
            shutting = cancelled or self.registry.shutting_down
            # 回合完成推播 —— tmux 有、cc2 原本完全沒有,背景跑完使用者不會知道。
            # 掛鉤由 bridge 注入(cc_sdk 不 import bridge);fail-safe:推播壞掉
            # 絕不影響回合收尾。關機中不推:回合沒有完成,
            # 推「完成」是謊報,而且重啟後 load() 會出中斷說明卡。
            if TURN_END_PUSH is not None and not self.archived and not shutting:
                try:
                    TURN_END_PUSH(self.name, self.digest.last_assistant_text())
                except Exception as e:  # noqa: BLE001
                    _log("cc2_turn_end_push_failed", session=self.name,
                         error=str(e)[:160])
            self.busy = False
            self._task = None
            # 關機時:保留 in_flight_prompt、不 save、不 drain 佇列。
            # state 檔維持回合起點那一份(in_flight + queued 都在),重啟後
            # load() 據它誠實重建;此刻 save 反而會把 busy=False 的空
            # in_flight 蓋上去。佇列也**不准** drain —— 關機中放行下一則只會
            # 生出第二個半途而廢的回合,而且它的 in_flight 會蓋掉第一則。
            # (**不可以用 return 跳出** —— finally 裡的 return 會吞掉正在
            # 上拋的 CancelledError。)
            if not shutting:
                self.in_flight_prompt = ""
                self.registry.save()
                if self.queue:                  # turn 結束 → 放行下一則
                    nxt = self.queue.pop(0)
                    self.digest.queue_depth = len(self.queue)
                    # 佇列元素是 (text, attachments, client_id);舊格式
                    # (純字串)也吃得下 —— 升級當下若佇列裡還有舊項目不會炸。
                    if isinstance(nxt, tuple):
                        self._start_turn(nxt[0], attachments=nxt[1],
                                         client_id=nxt[2] if len(nxt) > 2 else "")
                    else:
                        self._start_turn(nxt)
                else:
                    # 佇列空 = 真正 idle。這輪若是從 RC(官方 app)手上收回
                    # 的,延遲無新訊息後自動交還(RC 自動交接,工單 #15)。
                    self._schedule_rc_handback()

    async def _run_turn(self, text: str, attachments: list | None = None,
                        client_id: str = "") -> None:
        self.in_flight_prompt = text
        # 開跑即落地(2026-12-21 P2)。原本 in_flight 只有「順路」被別的 save
        # 帶走(_note_sdk_session 在 resume session 上 id 沒變,不會 save),
        # bridge 在回合中間死掉時 state 檔裡的 in_flight 多半是空的 → 重啟後
        # load() 的「被中斷」說明卡**根本不會出現**,中斷無聲吞掉。
        # 回合起點就是要記錄的時點;save 失敗自己留 log,不擋回合。
        self.registry.save()
        turn_id = f"turn-cc2-{uuid.uuid4().hex[:10]}"
        self.digest.turn_begin(turn_id)
        if client_id != _AUTO_RESUME_CLIENT_ID:
            self.digest.user_card(text, attachments=attachments,
                                  client_id=client_id)
        # 合成的重啟接續指令(ops #127)不出 user 卡:機主拍板 app 不顯示
        # 那句;卡省了,canonical 鏡射也跟著省(鏡射掛在卡上)。
        for attempt in (0, 1):
            try:
                client = await self._ensure_client()
                await client.query(text)
                async for msg in client.receive_response():
                    if self._handle_message(msg):
                        return
                # 沒等到 ResultMessage 串流就收了 = client 半路死掉
                raise RuntimeError("cc2 stream ended without ResultMessage")
            except Exception as e:  # noqa: BLE001
                # 自癒失效 resume(鏡像 Cindy):CLI 回「No conversation found
                # with session ID」→ 丟掉持久化 id、全新重建,**只重放當前
                # 輸入一次**;再失敗就是真錯,照常亮錯誤卡。
                if attempt == 0 and self._is_invalid_resume(e):
                    _log("cc2_resume_invalid", session=self.name,
                         dropped=self.sdk_session_id)
                    if self.sdk_session_id:
                        self.prior_session_ids.append(self.sdk_session_id)
                    self.sdk_session_id = ""
                    self.registry.save()
                    await self._teardown_client()
                    continue
                raise

    @staticmethod
    def _is_invalid_resume(e: BaseException) -> bool:
        return "no conversation found" in str(e).lower()

    @staticmethod
    def _auth_hint(e: BaseException) -> str:
        """認證類錯誤 → 人看得懂的指路。沒命中回空字串。

        tmux 那邊有 `POST /ccsessions/{name}/login`(靠 tmux 把 `/login` 打進
        TUI)。cc2 沒有 TUI,登入這件事做不到 —— 但**可以不要丟一串 SDK 例外**。
        原本完全沒處理:主機沒登入時卡片上只會出現一行英文堆疊訊息,使用者
        根本不知道要去登入(2026-10-29 盤查)。字樣取自 CLI 二進位裡的實際訊息。
        """
        low = str(e).lower()
        if "run /login" in low or "not authenticated" in low or \
                "please log in" in low:
            return ("這台主機還沒登入 Claude Code。請在終端機跑 `claude` 後輸入 "
                    "`/login`(或在 Pocket 的 CC 頁籤登入),登入後這條對話直接可用。")
        if "invalid api key" in low or "authentication_error" in low:
            return ("Claude 憑證無效。若這條 session 設了自備 API key,請重新設定;"
                    "否則在終端機跑 `claude` 並 `/login` 重新登入。")
        if "credit balance" in low or "quota" in low or "rate_limit" in low:
            return "Claude 額度或速率上限擋住了這一輪。等一下再送,或換個模型。"
        return ""

    # ── Claude App remote control 自動交接 ──

    async def _try_reclaim_from_rc(self, quiet: bool = False) -> bool:
        """持有者是自家 RC 行程且閒置 → 殺掉收回,回 True(可以 connect)。

        閒置 = transcript jsonl 最近 _RC_IDLE_GRACE_S 秒沒被寫:互動 CLI 只在
        跑回合時寫 transcript,使用者在官方 app 打字不算。正在跑就不搶 ——
        腰斬使用者在官方 app 的回合比 Pocket 多等一下嚴重得多。

        quiet(#126):排隊 waiter 每 _RC_WAIT_POLL_S 秒輪詢一次,RC 長回合
        期間「還在忙」是常態不是事件 —— 輪詢路徑不留 busy log,免得洗版。
        """
        if not _RC_AUTOSWAP:
            return False
        pid = _rc_holder(self.sdk_session_id, self.name)
        if not pid:
            return False
        tp = transcript_path(self)
        try:
            if tp and (time.time() - os.path.getmtime(tp)) < _RC_IDLE_GRACE_S:
                if not quiet:
                    _log("cc2_rc_busy_not_reclaimed", session=self.name, pid=pid)
                return False
        except OSError as e:
            # transcript 消失/不可讀 → 當作「沒有閒置證據」繼續往下驗,
            # 但留痕:這通常代表 projects 目錄出了怪事,值得查。
            _log("cc2_rc_transcript_stat_failed", session=self.name,
                 error=type(e).__name__)
        # 長工具執行期間 transcript 會安靜很久,mtime 擋不住 —— 再驗一道
        # 「最後一筆是不是懸著的 tool_use」(12-22 腰斬事故的補刀)。
        if tp and _transcript_tool_pending(tp):
            if not quiet:
                _log("cc2_rc_busy_tool_pending", session=self.name, pid=pid)
            return False
        # 殺 claude 的 process group(script 的 pty 裡是獨立 session/group);
        # 外層 sh/script/tail 另一群,殺完由 _rc_cleanup_wrappers 收。
        try:
            pgid = os.getpgid(pid)
        except Exception as e:  # noqa: BLE001
            _log("cc2_rc_getpgid_failed", pid=pid, error=type(e).__name__)
            pgid = 0
        def _alive() -> bool:
            try:
                os.kill(pid, 0)
                return True
            except Exception:  # noqa: BLE001
                return False
        try:
            os.killpg(pgid, signal.SIGTERM) if pgid else os.kill(pid, signal.SIGTERM)
        except Exception as e:  # noqa: BLE001
            _log("cc2_rc_kill_failed", session=self.name, error=str(e)[:120])
            return False
        for _ in range(20):                 # 最多 6 秒等它優雅退出
            await asyncio.sleep(0.3)
            if not _alive():
                break
        else:
            try:
                os.killpg(pgid, signal.SIGKILL) if pgid else os.kill(pid, signal.SIGKILL)
            except Exception as e:  # noqa: BLE001
                # SIGKILL 都失敗=行程殺不死(殭屍/權限),下一步的等待會逾時
                # 並留殘骸 —— 這裡不留痕就查不到源頭。
                _log("cc2_rc_sigkill_failed", pid=pid, error=type(e).__name__)
            for _ in range(8):
                await asyncio.sleep(0.25)
                if not _alive():
                    break
            else:
                _log("cc2_rc_unkillable", session=self.name, pid=pid)
                return False
        _rc_cleanup_wrappers(self.sdk_session_id, self.name)
        self._rc_reclaimed = True
        _log("cc2_rc_reclaimed", session=self.name, pid=pid)
        return True

    def _held_elsewhere_now(self) -> bool:
        """這條 sdk session 目前被**別的**行程持有?(#126)

        只在自己沒有活 client 時才有意義:bridge 自己的 SDK CLI 子行程也在
        ~/.claude/sessions 登記,client 活著時查登記必然查到自己(見
        _rc_handback_after_delay 的「先收掉自己再檢查」教訓)。"""
        return (self.client is None and bool(self.sdk_session_id)
                and self.sdk_session_id in _live_session_ids())

    def _ensure_rc_wait(self) -> None:
        """排隊等接管的 waiter,一條 session 同時最多一顆(#126)。"""
        t = self._rc_wait_task
        if t is not None and not t.done():
            return
        self._rc_wait_task = asyncio.get_event_loop().create_task(
            self._rc_wait_flush())

    async def _rc_wait_flush(self) -> None:
        """每 _RC_WAIT_POLL_S 秒探一次持有狀態;放行條件任一成立就 flush:
          · 持有者消失(終端機退出 / RC 行程結束 / handback 清場)
          · _try_reclaim_from_rc 成功(RC 閒置 → 收回)
        RC 還在忙就繼續等(quiet 輪詢不洗 log)。waiter 絕不腰斬對方回合 ——
        接管判準完全沿用 _try_reclaim_from_rc 的閒置+無懸置 tool_use。"""
        try:
            while (self.queue and not self.archived
                   and not self.registry.shutting_down):
                if self.busy or (self._task is not None
                                 and not self._task.done()):
                    return          # 有回合接手了,佇列由 turn_end drain
                if not self._held_elsewhere_now():
                    break           # 沒人持有了 → 放行
                if await self._try_reclaim_from_rc(quiet=True):
                    break           # RC 閒置,收回成功 → 放行
                await asyncio.sleep(_RC_WAIT_POLL_S)
            if (self.queue and not self.archived
                    and not self.registry.shutting_down
                    and not self.busy
                    and (self._task is None or self._task.done())):
                nxt = self.queue.pop(0)
                self.digest.queue_depth = len(self.queue)
                self.registry.save()
                _log("cc2_held_queue_released", session=self.name,
                     depth=len(self.queue))
                if isinstance(nxt, tuple):
                    self._start_turn(nxt[0], attachments=nxt[1],
                                     client_id=nxt[2] if len(nxt) > 2 else "")
                else:
                    self._start_turn(str(nxt))
        except asyncio.CancelledError:
            raise                   # 事件圈收攤,別吞
        except Exception as e:  # noqa: BLE001 — waiter 掛掉不准無聲
            _log("cc2_held_wait_error", session=self.name,
                 error=type(e).__name__, error_message=str(e)[:160])
        finally:
            self._rc_wait_task = None

    def _spawn_rc(self) -> None:
        """拉起 RC 行程把這條對話交給官方 Claude app。

        stdin 哨兵用 `tail -f /dev/null`(**不過期**;handover 初版用
        sleep 86400,24 小時到期 RC 無聲斷線 —— 那是定時炸彈)。
        呼叫前 client 必須已 teardown,否則兩個寫入者。fire-and-forget:
        spawn 失敗只留 log,下一則 Pocket 輸入照常 connect(無人持有)。
        """
        sid = self.sdk_session_id
        if not sid:
            return
        cmd = (f"(tail -f /dev/null) | script -q /dev/null {shlex.quote(_RC_CLI)}"
               f" --resume {shlex.quote(sid)} --remote-control {shlex.quote(self.name)}")
        try:
            subprocess.Popen(
                ["nohup", "sh", "-c", cmd],
                cwd=self.workdir or os.path.expanduser("~"),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            _log("cc2_rc_spawned", session=self.name)
        except Exception as e:  # noqa: BLE001
            _log("cc2_rc_spawn_failed", session=self.name, error=str(e)[:160])

    def _cancel_rc_handback(self) -> None:
        t = self._rc_handback_task
        if t is not None and not t.done():
            t.cancel()
        self._rc_handback_task = None

    def _schedule_rc_handback(self) -> None:
        """turn 收完且佇列空時排程:延遲後把對話交還 RC(官方 app)。

        只有「這次持有權是從 RC 手上收回的」才排 —— 使用者沒在用官方 app
        時不憑空拉行程。延遲期間有新訊息就取消(連續對話不抖動)。
        """
        if not (_RC_AUTOSWAP and self._rc_reclaimed):
            return
        self._cancel_rc_handback()
        self._rc_handback_task = asyncio.get_event_loop().create_task(
            self._rc_handback_after_delay())

    async def _rc_handback_after_delay(self) -> None:
        try:
            await asyncio.sleep(_RC_HANDBACK_DELAY_S)
        except asyncio.CancelledError:
            return
        if self.busy or self.queue or self.archived or not self._rc_reclaimed:
            _log("cc2_rc_handback_aborted", session=self.name,
                 reason="busy_or_stale")
            return
        # ⚠️ 順序是命門:必須**先收掉自己的 client 再檢查持有者**。bridge 的
        # SDK CLI 子行程同樣在 ~/.claude/sessions 登記 —— 先檢查後收的話,
        # 永遠把自己誤判成「別人持有」而縮手,歸還一次都不會發生。
        # (12-22 實戰:部署當天官方 app 入口全滅,日誌零筆 handback,就是這個。)
        await self._teardown_client()
        held = True
        for _ in range(10):                 # 等自己的登記檔隨 CLI 退出消失
            if not (self.sdk_session_id and
                    self.sdk_session_id in _live_session_ids()):
                held = False
                break
            await asyncio.sleep(_RC_HANDBACK_HOLD_WAIT_S)
        if held:
            # 收掉自己之後還有人拿著 → 使用者手動接走了(終端機)。
            # 不做第二個寫入者(兩個寫入者 = transcript 分岔),flag 一併清掉。
            self._rc_reclaimed = False
            _log("cc2_rc_handback_aborted", session=self.name,
                 reason="held_elsewhere")
            return
        if self.busy or self.queue or self.client is not None:
            # teardown 到這裡之間 Pocket 又來訊息重連了 —— 對話有人用,不歸還。
            _log("cc2_rc_handback_aborted", session=self.name,
                 reason="reconnected")
            return
        _rc_cleanup_wrappers(self.sdk_session_id, self.name)
        self._spawn_rc()
        self._rc_reclaimed = False
        _log("cc2_rc_handback", session=self.name)

    # ── client 生命週期 ──

    async def _ensure_client(self):
        if self.client is not None:
            return self.client
        # 不去接**已經有人拿著**的 session。SDK 與 CLI 都沒有檔案鎖,兩個寫入者
        # 同時接同一條會讓 transcript 的父子鏈分岔(= 對話永久損壞)。
        # 使用者在終端機 `claude --resume` 接走時就是這個情況:寧可明說接不了,
        # 也不要安靜地把對話寫壞。
        if self.sdk_session_id and self.sdk_session_id in _live_session_ids():
            # 例外:持有者是自家 RC 行程(官方 app 線)且閒置 → 自動收回。
            if await self._try_reclaim_from_rc():
                pass
            else:
                msg = ("這條對話正被另一個 claude 行程持有(例如官方 Claude app"
                       " 的 remote control 線正在作業,或你在終端機接走了)。"
                       "等它告一段落再送,或改用新的 session。")
                self.digest.error_card(msg)
                _log("cc2_session_held_elsewhere", session=self.name,
                     sdk_session_id=self.sdk_session_id[:18])
                raise RuntimeError(msg)
        sdk = _sdk()
        opts_kwargs = self._spawn_option_kwargs()
        if self.model:
            opts_kwargs["model"] = self.model   # 原本完全沒傳 → cc2 無法切模型
        opts = sdk.ClaudeAgentOptions(
            cwd=self.workdir,
            permission_mode=self.permission_mode,
            **opts_kwargs,
            include_partial_messages=True,
            resume=self.sdk_session_id or None,
            can_use_tool=self._can_use_tool,
            # 沒傳的話吃 SDK 的 1 MiB 預設 —— 一張截圖就破(見 max_buffer_size)。
            max_buffer_size=max_buffer_size(),
        )
        client = sdk.ClaudeSDKClient(options=opts)
        await client.connect()
        self.client = client
        _log("cc2_client_connected", session=self.name,
             resume=bool(self.sdk_session_id), workdir=self.workdir,
             permission_mode=self.permission_mode)
        return client

    def _spawn_option_kwargs(self) -> dict:
        """spawn pins → ClaudeAgentOptions kwargs。未知鍵在 sanitize 時就擋掉了,
        這裡只做形狀轉換;轉換失敗寧可丟掉那一顆,不要讓 connect 整個失敗。"""
        out = {}
        key = read_spawn_secret(self.name)
        if key:
            # BYO 憑證:只傳這一把,**不要**整份灌 os.environ。
            # SDK 的 subprocess transport 本來就會繼承 os.environ,而且它刻意
            # 濾掉 `CLAUDECODE`、並設 `CLAUDE_CODE_ENTRYPOINT=sdk-py`;
            # `options.env` 是最後覆蓋的那層,整份灌進去會把 CLAUDECODE 灌回來、
            # 也會把 entrypoint 蓋成父行程的值。
            # 與 tmux 同語意(ccsess 也只是 `ANTHROPIC_API_KEY="$(cat 檔)"` 前綴)。
            out["env"] = {"ANTHROPIC_API_KEY": key}
        for k, v in (self.spawn_opts or {}).items():
            if k == "append_system_prompt":
                # 官方形狀:保留 claude_code 預設 system prompt,後面接我們的。
                # 直接塞 system_prompt 字串會**整個換掉**預設提示,那會讓
                # Claude Code 失去它原本的工具使用規範 —— 不是我們要的。
                out["system_prompt"] = {"type": "preset",
                                        "preset": "claude_code",
                                        "append": str(v)}
            else:
                out[k] = v
        return out

    async def apply_runtime_settings(self, model=None,
                                     permission_mode=None) -> dict:
        """改**活著**的 session 的模型/權限模式。

        為什麼需要獨立一條路:`ClaudeAgentOptions` 只在 connect 當下讀一次,
        所以重 POST create 改了欄位對已連線的 client 完全沒作用(改完畫面顯示
        新模式、實際仍用舊的 —— 比沒做還糟)。SDK 有 set_model /
        set_permission_mode 可以熱改,走它。
        client 還沒建:只記下來,下次 connect 自然生效。
        """
        changed = {}
        if permission_mode:
            want = _clamp_mode(str(permission_mode))
            if want != str(permission_mode):
                raise ValueError(
                    f"不認得的權限模式 {permission_mode!r};可用:"
                    + "/".join(PERMISSION_MODES))
            self.permission_mode = want
            self.digest.mode = want
            changed["permission_mode"] = want
        if model is not None:
            self.model = str(model).strip()
            self.digest.model = self.model
            changed["model"] = self.model or None
        applied_live = False
        if changed and self.client is not None:
            try:
                if "permission_mode" in changed:
                    await self.client.set_permission_mode(
                        changed["permission_mode"])
                if "model" in changed:
                    await self.client.set_model(self.model or None)
                applied_live = True
            except Exception as e:  # noqa: BLE001
                # 熱改失敗不是致命:值已經記下來,下次重連就是新的。誠實回報
                # applied_live=false,呼叫端才知道「這一輪還是舊設定」。
                _log("cc2_runtime_settings_live_failed", session=self.name,
                     error=type(e).__name__, error_message=str(e)[:160])
        self.digest._status()
        self.registry.save()
        _log("cc2_runtime_settings", session=self.name,
             applied_live=applied_live, **{k: str(v) for k, v in changed.items()})
        return {"ok": True, "changed": changed, "applied_live": applied_live,
                "note": ("" if applied_live or not changed else
                         "已記錄,下次重新連線時生效(目前沒有在線的 client)")}

    async def refresh_context_usage(self) -> dict:
        """問 SDK 現在的上下文佔用(等同 CLI 的 `/context`),寫進狀態。

        tmux 路徑一直有這個數字,cc2 整個沒有 —— 長對話逼近上限時使用者只會
        莫名被壓縮,完全看不到前兆。client 不在線就跳過(不為了這個數字去
        建連線,那會憑空開一個 claude 行程)。
        """
        if self.client is None:
            return {}
        try:
            # **必須有逾時**:這支跑在 `_run_turn_safe` 的 finally 裡。SDK 的
            # get_context_usage 是一次 CLI 來回、本身沒有逾時 —— client 若是
            # 半死(行程在、stdio 不回),沒逾時就會把回合收尾永遠卡住,
            # session 停在 busy、使用者再也送不出東西。這個數字是加值資訊,
            # 值不值得冒那個風險?不值得。
            usage = await asyncio.wait_for(self.client.get_context_usage(),
                                           timeout=context_usage_timeout())
        except asyncio.TimeoutError:
            _log("cc2_context_usage_timeout", session=self.name)
            return {}
        except Exception as e:  # noqa: BLE001
            _log("cc2_context_usage_failed", session=self.name,
                 error=type(e).__name__, error_message=str(e)[:160])
            return {}
        if not isinstance(usage, dict):
            return {}
        try:
            self.digest.ctx_tokens = int(usage.get("totalTokens") or 0)
            self.digest.ctx_max = int(usage.get("maxTokens") or 0)
            self.digest.ctx_pct = float(usage.get("percentage") or 0.0)
        except (TypeError, ValueError):
            return {}
        return {"used": self.digest.ctx_tokens, "size": self.digest.ctx_max,
                "pct": self.digest.ctx_pct}

    async def _teardown_client(self) -> None:
        client, self.client = self.client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as e:  # noqa: BLE001
            _log("cc2_disconnect_failed", session=self.name,
                 error=type(e).__name__)

    async def compact(self) -> dict:
        """壓縮對話(對應 tmux 的 `ccsess compress`)。

        SDK 沒有壓縮 API,但 `/compact` 是 CLI 的斜線指令 —— 當成一般訊息送進去
        即可,CLI 會自己處理並在 transcript 留下壓縮邊界。忙碌中不送(會排隊到
        下一輪,語意就不是「現在壓縮」了)。
        """
        if self.busy:
            return {"ok": False, "error": "busy",
                    "message": "這一輪還在跑;等它結束再壓縮"}
        await self.submit("/compact")
        _log("cc2_compact_requested", session=self.name)
        return {"ok": True, "message": "已送出壓縮指令"}

    async def interrupt(self) -> bool:
        """停止進行中 turn。回 False = 沒有活躍 turn(呼叫端回 409)。

        2026-10-29 修兩件事:
        ① **先解開卡在審批/提問的等待者。** 回合停在 `can_use_tool` 裡等人回答
           時,光送 client.interrupt() 不會叫醒那個協程 —— 它會一路等到 110 秒
           fail-closed。使用者按了停止卻什麼都沒發生,最久兩分鐘(複查抓到)。
           提問 → 當「略過」(回答問題不是危險操作);一般審批 → 拒絕。
        ② 原本**無條件回 True**,連 client 已死都說成功。改成誠實回報。
        """
        if not self.busy:
            return False
        woke = 0
        for aid, w in list(self.registry.pending_approvals.items()):
            if w.get("session") != self.name or w.get("decision") is not None:
                continue
            opts = [str(o.get("key") or "")
                    for o in ((w.get("record") or {}).get("options") or [])]
            w["decision"] = "ask:skip" if any(
                k.startswith("ask:") for k in opts) else "deny"
            w["event"].set()
            woke += 1
        if woke:
            _log("cc2_interrupt_woke_approvals", session=self.name, count=woke)
        if self.client is None:
            # 沒有 client 但有 turn task(例如正卡在審批上):叫醒等待者就夠了,
            # 回合會自己走到收尾。
            return bool(woke)
        try:
            await self.client.interrupt()
        except Exception as e:  # noqa: BLE001
            # interrupt 送不出去多半 = client 已死;turn task 會自己吃到
            # 例外走 teardown 收尾,這裡不重複收。
            _log("cc2_interrupt_failed", session=self.name,
                 error=type(e).__name__, error_message=str(e)[:160])
            return bool(woke)
        return True

    # ── SDK 訊息 → 卡片流(契約翻譯層)──

    def _note_sdk_session(self, sid) -> None:
        sid = str(sid or "")
        if sid and sid != self.sdk_session_id:
            self.sdk_session_id = sid
            self.registry.save()
            self._upsert_resume_hint_card()

    def _upsert_resume_hint_card(self) -> None:
        """終端接手指令卡(2026-08-16 老闆點的):cc2 沒有畫面可 attach,
        接手 = 桌面跑 `claude --resume <sid>` 開同一條對話。固定卡 id →
        不洗版;sdk session id 換了(自癒重建)原位更新成新指令。"""
        if not self.sdk_session_id:
            return
        try:
            txt = (f"📎 終端接手:`claude --resume {self.sdk_session_id}`"
                   f"(等它閒著時;cwd {self.workdir})")
            self.digest.store.upsert_card(carddigest.make_card(
                f"card-cc2-resume-{self.name}", "", "assistant", "text",
                {"text": txt, "fallback_text": txt, "origin": "cc2.resume_hint"}))
        except Exception as _exc:  # noqa: BLE001
            _log("cc2_resume_hint_card_failed", session=self.name,
                 error=type(_exc).__name__, error_message=str(_exc)[:160])

    def _handle_message(self, msg) -> bool:
        """一則 SDK 訊息 → 卡片/turn/status 事件。回 True = turn 已收尾。"""
        sdk = _sdk()
        self._note_sdk_session(getattr(msg, "session_id", None))
        if isinstance(msg, sdk.StreamEvent):
            ev = msg.event if isinstance(msg.event, dict) else {}
            if ev.get("type") == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta":
                    self.digest.text_delta(str(delta.get("text") or ""))
            return False
        if isinstance(msg, sdk.AssistantMessage):
            texts, tools = [], []
            for block in msg.content or []:
                if isinstance(block, sdk.TextBlock):
                    texts.append(block.text)
                elif isinstance(block, sdk.ToolUseBlock):
                    tools.append(block)
                elif type(block).__name__ == "ServerToolUseBlock":
                    # D5:server 端工具(web_search / web_fetch /
                    # code_execution)不是 ToolUseBlock 的子類,原本整個被跳過
                    # —— 模型在搜網路,使用者看到的是一片空白、以為卡住了。
                    # 它不經 can_use_tool(server 端執行),所以只出卡不審批。
                    tools.append(block)
            # 先收文字 draft(同卡 final:true),再出工具卡 —— 順序與模型
            # 產出一致,app 端才不會「工具卡插在半句話中間」。
            self.digest.assistant_final("".join(texts))
            for block in tools:
                self.digest.tool_card(block.name,
                                      _tool_summary(block.name, block.input),
                                      use_id=getattr(block, "id", "") or "",
                                      inp=block.input)
            # 工具結果**也會夾在 AssistantMessage 裡**(SDK message_parser 的
            # case "assistant" 同樣收 tool_result,不只 case "user")。只在
            # UserMessage 收會漏掉一部分,而且安靜無聲 —— 只是結果看不到。
            # 放在工具卡之後:同一則訊息裡若同時有 use 與 result,卡先建好才回填。
            self._collect_tool_results(msg)
            self._collect_tool_images(msg)
            return False
        # ⚠️ `getattr` 而不是 `sdk.UserMessage` —— SDK 版本之間型別會增減,
        # 直接取屬性會在**訊息迴圈正中間**丟 AttributeError,整個回合被
        # cc2_turn_error 打斷(2026-10-29 實測:舊版 stub 就重現了)。
        # 取不到時退成空 tuple,`isinstance` 一律 False:少收一種訊息
        # 比整個回合炸掉好,而且那條路本來就是「順便多收一點」。
        if isinstance(msg, getattr(sdk, "UserMessage", ())):
            # 工具結果。cc2 原本整個不看 UserMessage —— 工具回傳的圖進不了
            # 卡片庫,文字結果也完全看不到(只看得到「呼叫了什麼」)。
            self._collect_tool_results(msg)
            self._collect_tool_images(msg)
            return False
        if isinstance(msg, sdk.ResultMessage):
            err = ""
            if getattr(msg, "is_error", False):
                err = str(getattr(msg, "result", "") or "") \
                    or f"turn failed ({getattr(msg, 'subtype', '')})"
            self.digest.turn_end(error=err)
            _log("cc2_turn_end", session=self.name, is_error=bool(err),
                 sdk_session=self.sdk_session_id[:12])
            return True
        if isinstance(msg, sdk.SystemMessage):
            data = getattr(msg, "data", None)
            if isinstance(data, dict):
                self._note_sdk_session(data.get("session_id"))
        return False

    def _collect_tool_results(self, msg) -> None:
        """ToolResultBlock 的文字 → 回填到對應的工具卡。整段 fail-safe。"""
        for block in (getattr(msg, "content", None) or []):
            # ServerToolResultBlock 形狀與 ToolResultBlock 相同(SDK 註解明說
            # "Mirrors ToolResultBlock's shape"),只是 content 是原始 dict。
            if type(block).__name__ not in ("ToolResultBlock",
                                            "ServerToolResultBlock"):
                continue
            use_id = str(getattr(block, "tool_use_id", "") or "")
            if not use_id:
                continue
            content = getattr(block, "content", None)
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                # 圖的部分另由 _collect_tool_images 處理,這裡只取文字。
                text = "\n".join(
                    str(p.get("text") or "") for p in content
                    if isinstance(p, dict) and p.get("type") == "text")
            elif isinstance(content, dict):
                # server tool 的結果是原始 dict(對這一層不透明)。盡量挑出
                # 人看得懂的欄位,挑不到就壓成 JSON —— 總比一片空白好。
                text = str(content.get("content") or content.get("text")
                           or content.get("result") or "")
                if not text:
                    try:
                        text = json.dumps(content, ensure_ascii=False)[:600]
                    except Exception:  # noqa: BLE001
                        text = ""
            else:
                text = ""
            try:
                self.digest.tool_result(
                    use_id, text, is_error=bool(getattr(block, "is_error", False)))
            except Exception as e:  # noqa: BLE001
                _log("cc2_tool_result_card_failed", session=self.name,
                     error=type(e).__name__, error_message=str(e)[:120])

    def _collect_tool_images(self, msg) -> None:
        """ToolResultBlock 裡的 base64 圖 → media store → attachment 卡。
        整段 fail-safe:圖入庫壞掉絕不影響回合(文字回覆比圖重要)。"""
        if MEDIA_SINK is None:
            return
        try:
            sink = MEDIA_SINK(f"cc2:{self.name}")
        except Exception as e:  # noqa: BLE001
            _log("cc2_media_sink_failed", session=self.name,
                 error=type(e).__name__)
            return
        if sink is None:
            return
        for block in (getattr(msg, "content", None) or []):
            if type(block).__name__ != "ToolResultBlock":
                continue
            content = getattr(block, "content", None)
            if not isinstance(content, list):
                continue
            items = []
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image":
                    continue
                src = part.get("source") or {}
                data = src.get("data")
                if not data:
                    continue
                try:
                    wired = sink(str(src.get("media_type") or "image/png"),
                                 str(data))
                except Exception as e:  # noqa: BLE001
                    _log("cc2_media_sink_failed", session=self.name,
                         error=type(e).__name__, error_message=str(e)[:120])
                    continue
                if wired:
                    items.append(wired)
            if items:
                self.digest.media_card(items, tool=self.digest.store.last_tool)
                _log("cc2_tool_images", session=self.name, count=len(items))

    # ── 審批(can_use_tool → Pocket 審核中心)──

    @staticmethod
    def _ask_question_options(tool_input: dict) -> tuple:
        """AskUserQuestion 的 input → (卡片選項, 題目, 是否多選)。

        CLI 的 AskUserQuestion 工具會帶 `questions: [{question, header,
        multiSelect, options:[{label, description}]}]`。原本 cc2 把它當成一般
        工具,卡片只有「允許/拒絕」——使用者看不到選項、只能盲選,等同卡住
        (機主 2026-10-29)。這裡把真正的選項攤成卡片按鈕。
        只處理第一題(Pocket 的審批卡一次一題;多題時其餘退回一般審批)。
        """
        qs = tool_input.get("questions") or []
        if not isinstance(qs, list) or not qs:
            return [], "", False, {}
        q0 = qs[0] if isinstance(qs[0], dict) else {}
        opts = q0.get("options") or []
        if not isinstance(opts, list) or not opts:
            return [], "", False, {}
        out = []
        for i, o in enumerate(opts[:6]):      # 卡片按鈕上限,超過的截斷
            if not isinstance(o, dict):
                continue
            label = str(o.get("label") or "").strip()
            if not label:
                continue
            opt = {"key": f"ask:{i}", "label": label[:40],
                   "style": "primary" if i == 0 else "secondary"}
            # **保留 description**(2026-10-29):CLI 的每個選項都帶說明,
            # tmux 路徑會把它帶進卡片(`_cc_approval_payload`)。原本只取 label
            # → 使用者在選項說明空白的情況下選,等於盲選。
            desc = str(o.get("description") or "").strip()
            if desc:
                opt["detail"] = desc[:200]
            out.append(opt)
        if not out:
            return [], "", False, {}
        # 一律補「略過」—— CLI 的原生 UI 也永遠有 Skip,不能讓人無路可走。
        out.append({"key": "ask:skip", "label": "略過", "style": "danger"})
        title = str(q0.get("question") or q0.get("header") or "請選擇")[:200]
        # 第四個回傳值 = 卡片 meta。app 靠它決定「畫單選還是複選」、
        # 以及顯示「第 N/M 題」——缺了就只能當單選題盲畫(契約見
        # carddigest.ApprovalCardMixin:multiselect/q_index/q_total/q_headers)。
        # q_index 是 **0-based**(契約同 codex 的統一 approval 物件;console
        # transcript.js 與 app 都畫 `q_index+1`)。原本寫死 1 → 每張提問卡
        # 永遠顯示「第 2/M 題」,機主 12-27 的「答了第一題沒切去第二題」
        # 有一半體感來自這裡:他看到的「第 2/4 題」其實是新一輪的第 1 題
        # (工單 #75)。cc2 每次 call 只呈現該 call 的第一題 → 恆為 0。
        meta = {"multiselect": bool(q0.get("multiSelect")),
                "q_index": 0, "q_total": len(qs),
                "q_headers": [str((q.get("header") if isinstance(q, dict) else "")
                                  or "")[:40] for q in qs][:8]}
        return out, title, bool(q0.get("multiSelect")), meta

    async def _can_use_tool(self, tool: str, tool_input: dict, _ctx):
        """SDK 的結構化審批回呼。建 pending record(卡片 + DB 鏡像)→ 等
        `/app/v1/approvals/{id}/decision` 叫醒 → 逾時/無決議一律 DENY
        (fail-closed,鏡像 Cindy:絕不掛起、絕不默許)。"""
        sdk = _sdk()
        if tool != "AskUserQuestion" and tool in self.session_allowed_tools:
            # 「本次全允許」記憶命中:同 session 同工具直接放行,不出卡
            # 不落 DB(記憶體記號,bridge 重啟/重建即清空 → 會重新問)。
            # **排除 AskUserQuestion**:放行提問 = CLI 回「沒人回答」,等於
            # 把提問功能永久關掉且無聲(見 _can_use_tool 尾端的說明)。
            _log("cc2_approval_auto_allow", session=self.name, tool=tool)
            return sdk.PermissionResultAllow()
        aid = approval_key(self.name, tool, tool_input)
        if aid in self.registry.pending_approvals:
            # 同 session 同工具同參數「在飛行中」又問一次(合法但罕見):
            # 穩定 key 只為「重啟後重問對回原卡」服務,活 waiter 不能被頂掉
            # —— 頂掉 = 第一問永遠等不到決議,fail-closed 空耗整個 timeout。
            aid = f"{aid}-{uuid.uuid4().hex[:4]}"
        ask_opts, ask_title, ask_multi, ask_meta = ([], "", False, {})
        if tool == "AskUserQuestion":
            (ask_opts, ask_title, ask_multi,
             ask_meta) = self._ask_question_options(tool_input)
        title = ask_title or str(getattr(_ctx, "title", "") or
                                 f"Claude Code 要使用 {tool}")[:200]
        now = time.time()
        # 工單 #75:提問與權限分流 —— 提問給人 1 小時慢慢答(CLI 實測無硬限),
        # 權限維持 110s fail-closed。expires_at 跟著同一顆,卡片倒數才對得上。
        wait_s = question_timeout() if ask_opts else approval_timeout()
        record = {
            "id": aid, "title": title, "source": f"cc2:{self.name}",
            "risk": "medium", "detail": _tool_summary(tool, tool_input),
            "created_at": now, "expires_at": now + wait_s + 5.0,
            "status": "pending", "decided_at": None, "result": None,
            "session_id": f"cc2:{self.name}", "provider": "cc2",
            "turn_id": self.digest.store.turn_id,
            # 提問與權限是**不同的東西**:app 的渲染與 `_approval_decide_core`
            # 的字彙都分(question→answered / permission→approved|denied)。
            "kind": "question" if ask_opts else "permission",
            # 三態選項(鏡像 codex _handle_approval_request 的宣告形狀,app
            # 零改動):第三顆 key=approve_for_session → 舊 App(只認
            # approve/deny)安全退成一般允許,不會誤送拒絕;style=secondary
            # (較軟的允許)。
            "options": ask_opts or [
                {"key": "approve", "label": "允許", "style": "primary"},
                {"key": "approve_for_session", "label": "本次全允許",
                 "style": "secondary"},
                {"key": "deny", "label": "拒絕", "style": "danger"}],
        }
        if ask_opts:
            record["kind"] = "question"       # app 可據此換版面(不換也能用)
            record["risk"] = "low"            # 回答問題不是危險操作
            # **卡片 meta**(2026-10-29):`ApprovalCardMixin` 會把這幾個鍵轉進
            # 卡片 body —— `multiselect` 決定 app 畫單選還是複選,
            # `q_index/q_total` 讓「第 N/M 題」顯示得出來。原本 cc2 的 record
            # 根本沒有 `meta` 鍵 → app 只能把複選題當單選畫,而且看不出還有幾題。
            if ask_meta:
                record["meta"] = ask_meta
        waiter = {"event": asyncio.Event(), "decision": None,
                  "record": record, "session": self.name}
        self.registry.pending_approvals[aid] = waiter
        self.digest.handle_approval(record)
        _db_hook(APPROVAL_DB_UPSERT, record)
        _log("cc2_approval_pending", session=self.name, approval_id=aid,
             tool=tool)
        try:
            await asyncio.wait_for(waiter["event"].wait(), timeout=wait_s)
        except asyncio.TimeoutError:
            pass
        except BaseException:
            # B2 waiter RAII:waiter 消亡(回合被取消/interrupt/provider 收攤)
            # 絕不留懸空卡 —— 卡片收尾 + DB 標 expired(bridge 側的 mark 會
            # 連動 approval.resolved 廣播,所有端收到即收卡),例外原樣上拋。
            self.registry.pending_approvals.pop(aid, None)
            self.digest.resolve_approval(record, "expired")
            _db_hook(APPROVAL_DB_MARK, aid, "expired")
            _log("cc2_approval_waiter_died", session=self.name,
                 approval_id=aid, tool=tool)
            raise
        finally:
            self.registry.pending_approvals.pop(aid, None)
        decision = waiter["decision"]
        approved = decision in ("approve", "approve_for_session")
        if decision == "approve_for_session" and not ask_opts:
            # D8:AskUserQuestion **永遠不准**進「本次全允許」記憶。進去之後
            # 後續每個提問都會在出卡前被自動放行,而放行 = CLI 回「沒人回答」
            # —— 使用者再也看不到任何提問,而且完全無聲。
            self.session_allowed_tools.add(tool)
        if ask_opts and decision:
            # D1:提問的 canonical 狀態是 `answered`,**不是** denied。
            # 原本一律套 approve/deny 二元判斷,`ask:N` 不在允許清單裡 →
            # 被算成 denied:使用者選了「Postgres」,卡片卻顯示「已拒絕」,
            # DB 也記成 denied(2026-10-29 複查抓到;我自己的測試只驗了
            # 路由回傳值,所以一路綠)。
            # 字彙依 `_approval_decide_core` 的宣告:permission→approved|denied、
            # question→answered(result=key)。
            status = "answered"
        else:
            status = "approved" if approved else (
                "denied" if decision else "expired")
        self.digest.resolve_approval(record, status)
        _db_hook(APPROVAL_DB_MARK, aid, status)
        _log("cc2_approval_decided", session=self.name, approval_id=aid,
             tool=tool, status=status)
        if ask_opts:
            # AskUserQuestion:把使用者選的那顆**當成工具結果**送回模型。
            #
            # 為什麼不是 `PermissionResultAllow(updated_input=...)`:試過,無效。
            # 2026-10-29 實測(真 SDK 0.2.174 + 真 CLI 2.1.207):把答案塞進
            # tool_input,工具結果一律是
            #     "The user did not answer the questions."
            # —— AskUserQuestion 的答案是 CLI **互動式 UI** 自己收的,不在
            # tool_input 裡(`strings` 掃 CLI 二進位也查不到我們塞的鍵名)。
            # 在無 TTY 的 SDK 模式下放行它 = 必然「沒人回答」,使用者按了等於
            # 白按。
            #
            # 可行的管道是 deny 的 message:實測它會原文變成 tool_result 送到
            # 模型眼前(is_error=true,但模型照樣讀懂並正確引用答案)。格式用
            # CLI 原生 TUI 自己產生的 `[User answered <header>]: <答案>`,模型
            # 是 native 看得懂的,不必額外解釋。
            picked = ""
            extract_error = ""      # 「取不到答案」與「使用者略過」必須分得出來
            if isinstance(decision, str) and decision.startswith("ask:"):
                idx = decision.split(":", 1)[1]
                if idx != "skip":
                    try:
                        q0 = (tool_input.get("questions") or [{}])[0]
                        picked = str((q0.get("options") or [])[int(idx)]
                                     .get("label") or "")
                    except Exception as exc:  # noqa: BLE001
                        # ⚠️ 不可以靜默退成 ""。下面 `if not picked:` 會回
                        # 「The user did not answer the questions.」—— 使用者明明
                        # 按了,模型卻被告知沒人回答。**這正是這條分支自己宣稱
                        # 修好的那個 bug**,從例外這條路爬回來。
                        # 而且原本那行 _log 會把它記成 picked="(略過)",跟使用者
                        # 真的按略過**完全無法區分** —— 不是沒留痕,是留了個會
                        # 誤導的痕跡,比沒留更難查。
                        picked = ""
                        extract_error = f"{type(exc).__name__}: {exc}"[:120]
            _log("cc2_question_answered", session=self.name,
                 approval_id=aid,
                 picked=picked[:40] or ("(取答案失敗)" if extract_error else "(略過)"),
                 extract_error=extract_error or None,
                 multi=ask_multi)
            if not picked:
                # 略過/逾時:回 CLI 原生的那句話,模型自己決定怎麼繼續
                # (**不** fail-closed 打斷回合 —— 回答問題不是危險操作)。
                return sdk.PermissionResultDeny(
                    message="The user did not answer the questions.",
                    interrupt=False)
            header = "the question"
            try:
                q0 = (tool_input.get("questions") or [{}])[0]
                header = str(q0.get("header") or q0.get("question")
                             or header)[:60]
            except Exception as e:  # noqa: BLE001
                _log("cc2_question_header_parse_failed",
                     error=type(e).__name__)
            # multiSelect 題:Pocket 的審批卡一次只收一顆,所以只送一個答案。
            # 明講「只選了這一項」而不是假裝涵蓋全部,模型才不會以為使用者
            # 放棄其餘選項而自行補齊。
            answer = picked if not ask_multi else f"{picked}(只選了這一項)"
            msg_text = f"[User answered {header}]: {answer}"
            try:
                n_q = len(tool_input.get("questions") or [])
            except Exception as e:  # noqa: BLE001
                _log("cc2_question_count_parse_failed",
                     error=type(e).__name__)
                n_q = 1
            if n_q > 1:
                # D9:Pocket 的審批卡一次一題,只答得了第一題。不講的話模型會
                # 以為整組都答完了,然後拿沒人回答的那幾題去推論。
                msg_text += (f" (only the first of {n_q} questions was shown "
                             "to the user; the rest are unanswered — ask them "
                             "one at a time if you still need them)")
            return sdk.PermissionResultDeny(message=msg_text, interrupt=False)
        if approved:
            return sdk.PermissionResultAllow()
        # 「逾時」與「使用者按了拒絕」必須**分開講**(2026-10-29)。
        #
        # 原本兩者共用一句「未核准(逾時或拒絕)」。那句話對模型與對使用者都
        # 等於沒說:使用者看到卡片寫「拒絕執行」,而他根本沒按過任何東西 ——
        # 他會以為 app 壞了,或以為自己誤觸。配上原本**完全沒有推播**
        # (bridge 的 `_cc2_approval_db_upsert` 抄漏了那一行),症狀就是
        # 「工具莫名被拒,沒人知道為什麼」。
        #
        # 權限逾時上限維持 110s:危險工具不該懸著等人幾小時,無人決=快速
        # fail-closed。(原註解說「必須早於 CLI 端 stdio 審批逾時」—— 工單
        # #75 實測推翻,CLI 無此硬限;短限留下純粹是 fail-closed 哲學。)
        # 解法不是等久一點,是:推播讓人及時知道(已補)+ 這裡把原因講清楚。
        if not decision:
            return sdk.PermissionResultDeny(
                message=(f"No one answered within {int(wait_s)}s, "
                         "so Pocket auto-declined this tool call (fail-closed). "
                         "The user was notified; ask again if you still need it."))
        return sdk.PermissionResultDeny(
            message="The user declined this tool call in Pocket.")


# ── 註冊表(name → session;name→{sdk_session_id,workdir,permission_mode}
#    落 CC_SDK_STATE JSON,bridge 重啟後可 resume)──────────────────────────

class CCSdkRegistry:
    def __init__(self):
        self.sessions: dict[str, CCSdkSession] = {}
        self.pending_approvals: dict[str, dict] = {}   # aid → waiter
        self._loaded = False
        # bridge 的 shutdown 掛鉤會把它設 True。語意 =「接下來所有回合收尾都算
        # 『沒跑完』」—— `_run_turn_safe` 的 finally 靠它決定不要清 in_flight
        # (見那裡的 `shutting`)。
        self.shutting_down = False

    # ── 持久化 ──

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(state_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001
            # 狀態檔壞掉 = 丟 resume 資訊重來,不准擋住 provider 起步。
            _log("cc2_state_load_failed", error=type(e).__name__,
                 error_message=str(e)[:200])
            return
        for name, row in (data.get("sessions") or {}).items():
            if not isinstance(row, dict):
                continue
            self.sessions[name] = CCSdkSession(
                self, name,
                workdir=str(row.get("workdir") or ""),
                permission_mode=str(row.get("permission_mode") or ""),
                sdk_session_id=str(row.get("sdk_session_id") or ""))
            # model 是後加的欄位:舊的 state 檔沒有這個鍵 → 空字串 = 跟隨 CLI 預設,
            # 與加這段之前的行為相同(純加法,不會把既有 session 弄壞)。
            self.sessions[name].model = str(row.get("model") or "")
            self.sessions[name].archived = bool(row.get("archived") or False)
            self.sessions[name].spawn_opts = sanitize_spawn_opts(
                row.get("spawn_opts"))
            self.sessions[name].prior_session_ids = [
                str(x) for x in (row.get("prior_session_ids") or [])
                if str(x).strip()]
            # 重啟復原:把上次被中斷的回合誠實講出來(不自動重送 —— 工具副作用
            # 可能已經執行了一半,替使用者重跑是危險的),排隊中的則原樣接回。
            sess = self.sessions[name]
            # 新格式是 dict(帶附件/client_id);舊格式純字串也吃得下
            # (升級當下佇列裡還有舊項目不會炸)。
            sess.queue = []
            for q in (row.get("queued") or []):
                if isinstance(q, str):
                    sess.queue.append((q, [], ""))
                elif isinstance(q, dict) and str(q.get("text") or ""):
                    sess.queue.append((str(q["text"]),
                                       list(q.get("attachments") or []),
                                       str(q.get("client_id") or "")))
            sess.digest.queue_depth = len(sess.queue)
            # 最後活動時間跨重啟(§4.5 缺口 c):load 回 digest,v2_rows 的
            # last_event_at/排序立即可用,不必等下一次活動。
            try:
                sess.digest.last_event_at = float(row.get("last_event_at") or 0.0)
            except (TypeError, ValueError):
                pass
            unfinished = str(row.get("in_flight") or "").strip()
            if unfinished and sess.sdk_session_id and _AUTO_RESUME \
                    and not sess.archived:
                # 重啟自動接續(ops #127,機主拍板:「重啟後續跑是常識」)。
                # 2026-12-21 P2 原拍板「不自動重送」是怕盲目重跑一半的副作用;
                # 改法不是重送原文,而是合成一則**隱藏的**接續指令(叫模型先
                # 確認進度、已完成的不重做),排回隊頭,startup 的
                # kick_restored_queues() 放行 —— 被別行程持有就走 #126 的
                # waiter 排隊等接管,語意一致。
                if unfinished.startswith(_AUTO_RESUME_PREFIX):
                    synth = unfinished   # 自動接續的那輪又被斷:原樣再排,不套娃
                else:
                    synth = (_AUTO_RESUME_PREFIX + " 上一輪執行中被 bridge 重啟"
                             "中斷,原輸入:「" + unfinished[:400]
                             + ("…」" if len(unfinished) > 400 else "」")
                             + "。請先確認剛才進行到哪(已完成的步驟不要重做),"
                             "接著把這一輪安全地完成。")
                sess.queue.insert(0, (synth, [], _AUTO_RESUME_CLIENT_ID))
                sess.digest.queue_depth = len(sess.queue)
                sess.digest.notice_card("bridge 重啟,自動接續上一輪。")
                _log("cc2_restart_auto_resume_queued", session=name,
                     depth=len(sess.queue))
            elif unfinished:
                # 不可 resume(沒有 sdk_session_id)或旗標關閉:退回明確狀態,
                # 不無聲吞掉(2026-12-21 P2)。工具副作用可能已執行一半,
                # 沒有原對話可接時替使用者重跑是危險的。
                tail = ("對話歷史已保留,下一則輸入會自動接回原對話;"
                        "被中斷那一輪需要的話請重送。"
                        if sess.sdk_session_id else "需要的話請重送。")
                sess.digest.error_card(
                    "上一則在 bridge 重啟時被中斷,沒有完成:「"
                    + unfinished[:80] + ("…」" if len(unfinished) > 80 else "」")
                    + " " + tail)
                _log("cc2_restart_interrupted", session=name,
                     resumable=bool(sess.sdk_session_id))

    def kick_restored_queues(self) -> None:
        """startup 後放行重啟還原的佇列(ops #127)。

        原本還原的佇列要等**下一則輸入**才放行(submit 的 restart-queue
        分支)—— 自動接續的合成指令也排在佇列裡,不 kick 就永遠不跑。
        直接對每條有佇列的 session 掛 #126 的 waiter:沒人持有立即放行,
        被別行程持有就排隊等接管 —— 同一套判準,絕不腰斬對方回合。
        需要跑在事件圈上(waiter 是 task),由 bridge 的 startup hook 呼叫。
        """
        for sess in list(self.sessions.values()):
            if (sess.queue and not sess.archived and not sess.busy
                    and (sess._task is None or sess._task.done())):
                _log("cc2_restored_queue_kicked", session=sess.name,
                     depth=len(sess.queue))
                sess._ensure_rc_wait()

    def save(self) -> None:
        """原子落地(tmp+rename);失敗只記 log —— resume id 掉了下次全新
        重建即可,不值得為它炸掉 turn。"""
        try:
            path = state_path()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            payload = {"sessions": {
                s.name: {"sdk_session_id": s.sdk_session_id,
                         "workdir": s.workdir,
                         "permission_mode": s.permission_mode,
                         "model": s.model,
                         "spawn_opts": dict(s.spawn_opts or {}),
                         # 自癒換過 id 的舊逐字稿:留著才翻得回更早的歷史
                         # (不留的話那段對話重啟後就永久找不到了)。
                         "prior_session_ids": list(s.prior_session_ids or [])[-8:],
                         "archived": bool(s.archived),
                         # 最後活動時間跨重啟(§4.5 缺口 c):不落地的話重啟後
                         # 一律 0 → app 列表拿不到排序鍵,剛剛還在用的 session
                         # 被排到最底。
                         "last_event_at":
                             float(getattr(s.digest, "last_event_at", 0.0)
                                   or 0.0),
                         # bridge 重啟會殺掉進行中的回合(client 是 bridge 的
                         # 子行程)。把「當時正在跑什麼」與排隊中的留下來,
                         # 重啟後才能誠實告訴使用者,而不是安靜地什麼都沒發生。
                         "in_flight": s.in_flight_prompt if s.busy else "",
                         # 排隊項目完整落地(原本只存文字 → 重啟後附件與
                         # client_id 都掉了:圖不見了、待送泡泡也對不上)。
                         "queued": [
                             {"text": q[0], "attachments": list(q[1] or []),
                              "client_id": q[2] if len(q) > 2 else ""}
                             if isinstance(q, tuple)
                             else {"text": str(q), "attachments": [],
                                   "client_id": ""}
                             for q in s.queue]}
                for s in self.sessions.values()}}
            tmp = f"{path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            _log("cc2_state_save_failed", error=type(e).__name__,
                 error_message=str(e)[:200])

    # ── 關機 ──

    async def shutdown(self, timeout: float = 5.0) -> dict:
        """bridge 關機:收掉所有 cc2 client,但**保留** in_flight。

        為什麼要主動收:SDK 的 `claude` 是 bridge 的子行程,而 macOS **不會**
        因為父行程死掉就收掉它。放著不管 = 孤兒 agent 繼續跑,而且它的審批
        管道(`can_use_tool` callback)已經隨 bridge 一起死了 —— 一個沒人能
        批准、也沒人看得到的 agent 還在改檔案,比乾淨停掉危險得多。

        為什麼**不**在這裡 interrupt / 清 in_flight:見 `_run_turn_safe` 的
        `shutting`。`interrupt()` 會讓回合「正常結束」→ 清掉 in_flight + save
        → 重啟後「被中斷」說明卡消失(= 2026-12-21 P2 那個洞復活)。這支只
        斷連線,讓回合走 `except` 分支收尾,而 `shutting_down` 保住證據。
        被中斷那一輪**不自動重送**(工具副作用可能已執行一半),維持 P2 的拍板。

        逾時保護是刻意的:關機掛鉤卡住 → `bootout` 拖著不放 → 正是紅線 8
        那起「bootout 成功、bootstrap 沒接上」事故的形狀。寧可漏收也不卡住。
        """
        self.shutting_down = True
        live = [s for s in self.sessions.values() if s.client is not None]
        if not live:
            _log("cc2_shutdown", sessions=0, timed_out=False)
            return {"torn_down": 0, "timed_out": False}
        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.gather(*(s._teardown_client() for s in live),
                               return_exceptions=True),
                timeout=timeout)
        except asyncio.TimeoutError:
            timed_out = True
        _log("cc2_shutdown", sessions=len(live), timed_out=timed_out)
        return {"torn_down": len(live), "timed_out": timed_out}

    # ── session CRUD ──

    def get(self, name: str) -> CCSdkSession | None:
        self.load()
        return self.sessions.get(name)

    def ensure(self, name: str, workdir: str = "",
               permission_mode: str = "", model: str = "",
               spawn_opts: dict | None = None) -> CCSdkSession:
        """建立或更新(冪等):同名重 POST 只更新 workdir/permission_mode/model,
        不打斷進行中的 client/turn。

        注意 model/permission_mode 對**已連線**的 client 不會自動生效 ——
        `ClaudeAgentOptions` 只在 connect 當下讀一次。要改活著的 session 走
        `apply_runtime_settings()`(它呼叫 SDK 的 set_model/set_permission_mode)。
        """
        self.load()
        sess = self.sessions.get(name)
        if sess is None:
            sess = self.sessions[name] = CCSdkSession(
                self, name, workdir=workdir, permission_mode=permission_mode,
                model=model)
            sess.spawn_opts = sanitize_spawn_opts(spawn_opts)
            # 按工作目錄接回上一段對話(對應 ccsess 的 `--continue`)——
            # 使用者不必記 session id。只接**沒人正在用**的那條;接到了就
            # 重新 seed 歷史,畫面一進去就有上下文。預設開,可用
            # CC_SDK_ADOPT_BY_CWD=0 關掉(接到不相干對話時的逃生口)。
            if not sess.sdk_session_id and str(
                    os.environ.get("CC_SDK_ADOPT_BY_CWD", "1")).strip().lower() \
                    not in ("0", "false", "no", "off"):
                adopted = newest_session_for(sess.workdir)
                if adopted:
                    sess.sdk_session_id = adopted
                    sess._seed_history()
                    _log("cc2_adopted_by_cwd", session=name,
                         sdk_session_id=adopted[:18], workdir=sess.workdir)
            _log("cc2_session_created", session=name, workdir=sess.workdir,
                 permission_mode=sess.permission_mode)
        else:
            if workdir:
                sess.workdir = os.path.expanduser(workdir)
            # 先改值再鏡像 —— 反過來寫的話鏡像會慢一拍(狀態列顯示上一次的
            # 權限模式,要再 POST 一次才追上)。
            if permission_mode:
                sess.permission_mode = _clamp_mode(permission_mode)
            if model:
                sess.model = model.strip()
            if spawn_opts:
                # 冪等更新:只覆蓋這次帶來的鍵,沒帶的沿用(不然每次 create
                # 都要把所有 pin 重送一遍)。
                sess.spawn_opts.update(sanitize_spawn_opts(spawn_opts))
            sess.digest.mode = sess.permission_mode   # 鏡像跟著更新
            sess.digest.model = sess.model
        self.save()
        return sess

    # ── 審批決議(bridge 統一決議路由的 cc2 分支呼叫)──

    def decide_approval(self, aid: str, key: str) -> str | None:
        """叫醒等待者。回 status;None = 等待者不存在(已決/逾時/bridge
        重啟過)→ 呼叫端回 409。DB/卡片收尾由等待者協程統一做(單一收尾
        點,決議與逾時同一條路)。"""
        waiter = self.pending_approvals.get(aid)
        if waiter is None or waiter["decision"] is not None:
            return None
        # 三態:approve_for_session 對等待者是獨立決議值(等待者藉此記下
        # session_allowed_tools);對外(DB/卡片/回應)仍是 approved ——
        # 狀態字彙不擴,app 零改動。
        if isinstance(key, str) and key.startswith("ask:"):
            waiter["decision"] = key          # 提問:key 原樣帶回(ask:N / ask:skip)
            waiter["event"].set()
            return "approved"
        decision = ("deny" if key == "deny" else
                    "approve_for_session" if key == "approve_for_session" else
                    "approve")
        waiter["decision"] = decision
        waiter["event"].set()
        return "denied" if decision == "deny" else "approved"

    def rename(self, old: str, new: str) -> None:
        """完整改名。只換 `sessions` 的鍵是不夠的 —— 原本漏掉四件事,每一件
        都安靜失效(2026-10-29 複查):
          · BYO key 的 secret 檔是按名字存的 → 讀不到,退回預設憑證
          · `digest.name` 沒換 → 後續卡 id 還掛舊名
          · `digest.store.media_session_id` 沒換 → 已出的圖網址對不上
          · pending 審批的 `waiter["session"]` 沒換 → `pending_for(新名)` 空的,
            那筆審批變成**按不下去**,只能等 110 秒 fail-closed 拒絕
        """
        sess = self.sessions.pop(old, None)
        if sess is None:
            return
        sess.name = new
        sess.digest.name = new
        try:
            sess.digest.store.media_session_id = f"cc2:{new}"
        except Exception as e:  # noqa: BLE001
            # 失敗=媒體歸檔還掛在舊名下,之後對帳會失聯 —— 留痕。
            _log("cc2_rename_media_sid_failed", session=new,
                 error=type(e).__name__)
        for w in self.pending_approvals.values():
            if w.get("session") == old:
                w["session"] = new
        move_spawn_secret(old, new)
        self.sessions[new] = sess
        self.save()

    def pending_for(self, name: str) -> dict | None:
        """該 session 最早一筆 pending 審批(v2 sessions 列 waiting_approval)。"""
        rows = [w["record"] for w in self.pending_approvals.values()
                if w["session"] == name and w["decision"] is None]
        rows.sort(key=lambda r: r.get("created_at") or 0)
        return rows[0] if rows else None

    # ── v2 sessions 列表 ──

    def v2_rows(self, include_archived: bool = False) -> list[dict]:
        """v2 session 列。

        `include_archived`(2026-10-29 加):封存的 session 原本**只是被跳過**,
        而 cc2 沒有任何「列出封存」的管道 —— 於是封存一條等於它從 app 永久
        消失、使用者也無從得知要解除哪一條(解除本身是有的:
        `POST /app/v2/cc2/{name}/archive` 收 `{"archived": false}`)。
        tmux 路徑一直有 `GET /ccsessions?archived=true`,cc2 要取代它就得有
        對等的出口。封存列帶 `status:"archived"`(與 tmux 同字彙)。
        """
        self.load()
        out = []
        for name in sorted(self.sessions):
            sess = self.sessions[name]
            archived = bool(getattr(sess, "archived", False))
            if archived != include_archived:
                continue      # 預設只出未封存;要封存列就明確問
            pend = self.pending_for(name)
            status = "archived" if archived else (
                "waiting_approval" if pend else (
                    "running" if sess.busy else "idle"))
            # D12:app 列表/詳情要用的欄位原本都沒吐(workdir 連 subtitle 退路
            # 都拿不到、WorkingBar 的計時拿不到、排隊深度看不到)。
            meta = {"permission_mode": sess.permission_mode,
                    "workdir": sess.workdir,
                    "queue_depth": len(sess.queue or []),
                    "busy_since": getattr(sess.digest, "busy_since", 0) or None}
            if sess.model:
                meta["model"] = sess.model
            if sess.spawn_opts:
                meta["spawn_opts"] = dict(sess.spawn_opts)
            ctx_max = getattr(sess.digest, "ctx_max", 0)
            if ctx_max:
                meta["context"] = {
                    "used": sess.digest.ctx_tokens, "size": ctx_max,
                    "pct": round(sess.digest.ctx_pct, 1)}
            if pend:
                meta["approval"] = pend
                meta["blocked"] = True
            if sess.sdk_session_id:
                # 終端接手指令(app 未來可直接顯示/複製;對話裡另有同款卡)
                meta["resume_command"] = \
                    f"claude --resume {sess.sdk_session_id}"
                # 裸的 sdk session id(2026-10-30):tmux 列有 `sessionId` 欄,
                # 而以它為鍵的功能(例如 `_pocket_selected_cc`)對 cc2 原本
                # 完全無效 —— 只給一條 `claude --resume …` 字串,呼叫端得去
                # 剖字串才拿得到 id。遷移階段 1 的 `/ccsessions` 翻譯也要用它。
                meta["sdk_session_id"] = sess.sdk_session_id
            # last_event_at 原本硬寫 None → app 列表排序拿不到時間、永遠墊底;
            # subtitle 改用最後一則對話(拿不到才退回 workdir),與 tmux 列同語意。
            last_at = getattr(sess.digest, "last_event_at", 0.0) or None
            preview = ""
            try:
                cards = list(getattr(sess.digest.store, "cards", {}).values())
                for c in reversed(cards):
                    t = str((c.get("body") or {}).get("text") or "").strip()
                    if t:
                        preview = t.replace("\n", " ")[:120]
                        break
            except Exception:  # noqa: BLE001
                preview = ""
            out.append({"id": f"cc2:{name}", "provider": "cc2", "title": name,
                        "subtitle": preview or sess.workdir, "status": status,
                        "last_event_at": last_at,
                        # D3:原本漏 "attachments" —— app 若以 capabilities 決定
                        # 要不要顯示附件鈕,整批附件功能等於隱形。不列 "keys"
                        # (SDK 沒有 pane 可送按鍵,那是誠實的差異)。
                        "capabilities": ["input", "interrupt", "attachments",
                                         "replay", "follow"]
                        + (["approve"] if pend else []),
                        "meta": meta})
        return out


_REG: CCSdkRegistry | None = None


def registry() -> CCSdkRegistry:
    global _REG
    if _REG is None:
        _REG = CCSdkRegistry()
        _REG.load()
    return _REG


def reset_registry_for_tests() -> None:
    """單測隔離用:丟掉 in-memory 註冊表(下一次 registry() 重讀 CC_SDK_STATE)。"""
    global _REG
    _REG = None
