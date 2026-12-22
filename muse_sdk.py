from __future__ import annotations
"""Muse Code CLI(MSP)客戶端 — Pocket 第七家 code-agent provider 的傳輸層。

協定:`muse serve`(MSP,NDJSON JSON-RPC 2.0 over stdio)—— **不是 ACP**。
協定正本:docs/MUSE_PROVIDER_SPEC.md(§5 VERIFIED FACTS 已對 muse-code
1.4.28 做 byte-level 驗證;fixtures 在 docs/muse-probe/fixtures/)。

與 ACP 系(grok/opencode)的關鍵差異(= 這一刀不是複製貼上的地方):
1. **事件流全走通知**(item/*、turn/*、approval/*),不是 session/update
   —— 走 acp_rail 新加的 `_on_notification` 掛鉤。
2. **turn/start 的 ack 只是 admission**(disposition started|queued|steered),
   不是回合結果;回合終局由 turn/completed(欄位名 `terminal`,不是
   `state`)與 turn/unqueued 兩種通知收口 —— waiter 必須兩種都摺。
3. **commandId / sessionId 是 UUIDv7-enforced**(v4 會被拒,實測)。
4. **單幀可超過 64 KiB**(實測 67,696B,上限 10 MiB)—— `_stream_limit`
   調到 12 MiB,否則 readline 爆 limit → 靜默斷流(本 repo 最忌諱的病)。
5. **審批是 durable 的**(openclaw 模式):approval/request 的回覆只是
   presentation receipt(空物件 `{}`),真正的決定走 approval/decide
   指令(五欄全要,requirementId 是 OBJECT);approval 永不過期、
   park turn、跨重啟活著,session attach 時用 approval/listPending 重播。

職責邊界(照 grok_sdk / opencode_sdk 慣例):本模組只管「配置 + 子程序
生命週期 + MSP 語意 + session 名錄/逐字稿持久化」;卡片 digest 與 v2
路由/審批接線在 bridge.py 的 muse 區 —— 本模組 **不 import bridge**。

認證(spec §5.4 實證):`muse login` = Meta 帳號 device-code flow,
META_API_KEY env 優先於帳號登入;**未登入也全功能**,只要 provider 是
echo(probe 全程未登入跑完)—— 所以登入狀態**不當閘門**(opencode 的
教訓:當閘門會把本來就能用的 provider 關掉)。真 provider 的 auth 失敗
會以 turn/completed terminal:'failed' + error.kind='authRequired' 現身,
屆時才給登入指引。
"""

import asyncio
import collections
import json
import os
import random
import re
import secrets
import shutil
import time
import uuid

import acp_rail
import cjk_text

_CONFIG_FILE = os.path.expanduser(
    os.environ.get("MUSE_CONFIG_FILE", "~/.pocket/muse.json"))
_STATE_DIR = os.path.expanduser(
    os.environ.get("MUSE_STATE_DIR", "~/.pocket/muse"))
_SESSIONS_FILE = os.path.join(_STATE_DIR, "sessions.json")
_CALL_TIMEOUT = float(os.environ.get("MUSE_CALL_TIMEOUT", "30"))
_TURN_TIMEOUT = float(os.environ.get("MUSE_TURN_TIMEOUT", "600"))
_SPAWN_TIMEOUT = float(os.environ.get("MUSE_SPAWN_TIMEOUT", "45"))
_DEFAULT_CWD = os.path.expanduser(
    os.environ.get("MUSE_WORKDIR", "~/.pocket/muse/workspace"))
#: provider / model 都可由 env 覆寫(寬容解析:壞值跳過該欄,不擋啟動)。
_PROVIDER_ENV = (os.environ.get("MUSE_PROVIDER") or "").strip()
_MODEL_ENV = (os.environ.get("MUSE_MODEL") or "").strip()

#: `muse login`(Meta device-code)落的憑證目錄(spec §5.4:lock 檔實測
#: 在 ~/.config/muse/,本體 auth.json 未登入時缺席;檔案在=登入狀態)。
_AUTH_FILE = os.path.expanduser(
    os.environ.get("MUSE_AUTH_FILE", "~/.config/muse/auth.json"))

#: initialize 的 clientInfo.name 必須合 ^[a-z0-9_]+$(spec §5.1 Q1 實測:
#: 缺 clientInfo → -32602)。
_CLIENT_NAME = "studio_bridge"
_CLIENT_VERSION = "1.0"

#: 我們驗證過的 stable schema fingerprint(muse-code 1.4.28;spec §5.2)。
#: 不符 = 大聲 log + best-effort 繼續(open-set 紀律,不硬擋)。
_EXPECTED_FINGERPRINT = ("sha256:ae5eb5f0dea7d3019da71f157f9e70"
                         "3120d4d43648fdd367bef9d15218e21ed5")

#: provider/model 字串的安全形狀(進 argv 前驗;壞值跳過該欄並留 log —
#: 寬容解析鐵則)。
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")

#: session 蒸發(muse 端查無此 session)→ 同 bridge key 換新 sid 續命。
_EVAPORATED_CODES = ("-32020", "-32024", "-32011")
#: 重連重放(同 commandId)的 rail/協定碼。-32039 daemonDraining 與
#: -32010 capabilityRequired 必須**先收掉行程**再重放:draining 的 host
#: 不會因重送而好轉,capability grant 只在握手發生(spec §1.8)。
_REPLAY_CODES = ("TIMEOUT", "PROCESS_LOST", "-32039", "-32010")
#: 重放前要 _drop_proc 的碼(行程還活著但不能再用)。
_DROP_BEFORE_REPLAY = ("-32039", "-32010")
#: 退避重試(同 commandId)的協定碼:-32001 overloaded、-32031 backpressured。
_BACKOFF_CODES = ("-32001", "-32031")


class MuseError(acp_rail.AcpError):
    """muse MSP 回的結構化錯誤或傳輸層失敗(欄位同 AcpError)。"""


# ── uuid7(commandId / sessionId 鑄造;server 端 UUIDv7-enforced)──────────

def uuid7() -> str:
    """UUIDv7 字串。python3.14 有 stdlib uuid.uuid7;舊 runtime 用純 python
    fallback(RFC 9562 §5.7:48-bit unix-ms + ver/variant + 74 bits rand)——
    bridge 的 runtime python 不必是 3.14。"""
    fn = getattr(uuid, "uuid7", None)
    if fn is not None:
        return str(fn())
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    val = (ms << 80) | (0x7 << 76) | (secrets.randbits(12) << 64) \
        | (0b10 << 62) | secrets.randbits(62)
    return str(uuid.UUID(int=val))


# ── 配置/偵測 ───────────────────────────────────────────────────────────────

def _read_file() -> dict:
    try:
        with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001 — 缺檔/壞檔一律視為未配置
        return {}


def load_config() -> dict:
    """env 優先(MUSE_PROVIDER / MUSE_MODEL / META_API_KEY),否則讀落檔。
    欄位各自獨立判定(gemini/grok 的教訓);壞型別當空字串(寬容解析,
    形狀驗證在用的那一刻做、留 log)。"""
    d = _read_file()
    file_provider = str(d.get("provider") or "").strip()
    file_model = str(d.get("model") or "").strip()
    file_bin = str(d.get("bin") or "").strip()
    provider = _PROVIDER_ENV or file_provider
    model = _MODEL_ENV or file_model
    out = {"provider": provider,
           "provider_source": ("env" if _PROVIDER_ENV
                               else "file" if file_provider else "none"),
           "model": model,
           "model_source": ("env" if _MODEL_ENV
                            else "file" if file_model else "none"),
           "bin": file_bin}
    key = (os.environ.get("META_API_KEY") or "").strip()
    if key:
        return {**out, "api_key": key, "source": "env"}
    return {**out,
            "api_key": str(d.get("api_key") or "").strip(),
            "source": "file" if d else "none"}


def save_config(api_key: str | None = None, model: str | None = None,
                provider: str | None = None) -> dict:
    """設定面板落檔(0600);合併寫入 —— 只帶 model 不可洗掉 api_key。"""
    d = _read_file()
    if api_key is not None:
        d["api_key"] = api_key.strip()
    if model is not None:
        d["model"] = model.strip()
    if provider is not None:
        d["provider"] = provider.strip()
    os.makedirs(os.path.dirname(_CONFIG_FILE), exist_ok=True)
    tmp = _CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _CONFIG_FILE)
    return load_config()


def muse_bin() -> str:
    """muse CLI 執行檔;找不到回空字串(= 未安裝,caps 不宣告)。

    解析序:POCKET_MUSE_BIN env → 設定檔 `bin` 欄 → PATH(which)→
    cask 常見落點。launchd 服務的 PATH 常缺 homebrew 段,which 之外要
    明確摸(grok/agy 同款教訓)。"""
    env = (os.environ.get("POCKET_MUSE_BIN") or "").strip()
    if env:
        p = os.path.expanduser(env)
        return p if os.path.exists(p) else ""
    cfg_bin = load_config().get("bin") or ""
    if cfg_bin:
        p = os.path.expanduser(cfg_bin)
        if os.path.exists(p):
            return p
    found = shutil.which("muse")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/muse", "/usr/local/bin/muse",
                 "~/.local/bin/muse"):
        p = os.path.expanduser(cand)
        if os.path.exists(p):
            return p
    return ""


def login_available() -> bool:
    """機器上有沒有 `muse login` 憑證(檔案在=有;refresh 交給 CLI)。"""
    return os.path.isfile(_AUTH_FILE)


def auth_state() -> dict:
    """給 config 端點用:{logged_in, key_set, required, method}。

    `required: False`:muse 未登入也全功能(echo provider 實測,spec
    §5.4)—— app 不該因沒登入就畫登入牆。META_API_KEY 優先於帳號登入
    (CLI 自述)。"""
    cfg = load_config()
    oauth = login_available()
    key = bool(cfg["api_key"])
    return {"logged_in": oauth, "key_set": key, "required": False,
            "method": ("api-key" if key else "login" if oauth else "none")}


#: 真 provider 的 auth 失敗(TurnError.kind=authRequired)時給使用者的話。
LOGIN_GUIDANCE = ("Muse 還沒登入。在主機終端機跑一次 `muse login`"
                  "(Meta 帳號 device-code,瀏覽器核可),"
                  "或設定 META_API_KEY(優先於帳號登入)後再回來。")

#: MSP gate 關閉(muse serve exit 5)時給使用者的話。
GATE_MSG = ("這個 muse 版本/帳號沒開 MSP(`muse serve` exit 5)。"
            "加入 experimental SDK tier,或設 POCKET_MUSE_BACKEND=exec "
            "改走降級引擎。")


# ── session 名錄(形狀同 grok/gemini:bridge key ↔ muse sessionId 解耦,
#    muse 端 session 蒸發時換 acp_sid 續命,bridge 端歷史不動)──────────────

def _load_sessions() -> dict:
    try:
        with open(_SESSIONS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 — 缺檔=空名錄
        return {}


def _save_sessions(d: dict) -> None:
    os.makedirs(_STATE_DIR, exist_ok=True)
    tmp = _SESSIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, _SESSIONS_FILE)


def list_sessions(archived_only: bool = False) -> list[dict]:
    """名錄 → [{id,acp_sid,title,cwd,created,last}],last 新→舊。

    預設**封存不列**(封存 = 不列出來,對話不刪)。`archived_only=True` 則
    只列封存的 —— Console 的「已封存」區要靠它才列得出來;沒有這條出口的話
    封存就是單程票,使用者只能自己記得曾經封存過什麼
    (工單 #30 P1-2,2026-12-22)。
    """
    rows = [r for r in _load_sessions().values()
            if bool(r.get("archived")) == archived_only]
    rows.sort(key=lambda r: float(r.get("last") or 0), reverse=True)
    return rows


def get_session(key: str) -> dict | None:
    return _load_sessions().get(key)


def remember_session(key: str, acp_sid: str, title: str = "",
                     cwd: str = "") -> dict:
    d = _load_sessions()
    row = d.get(key) or {"id": key, "created": time.time()}
    row["acp_sid"] = acp_sid
    if title and not row.get("title"):
        row["title"] = cjk_text.clip(title, 60, suffix="")   # grapheme 邊界
    if cwd:
        row["cwd"] = cwd
    row["last"] = time.time()
    d[key] = row
    _save_sessions(d)
    return row


def touch_session(key: str, title_hint: str = "") -> None:
    d = _load_sessions()
    row = d.get(key)
    if not row:
        return
    row["last"] = time.time()
    if title_hint and not row.get("title"):
        row["title"] = cjk_text.clip(title_hint, 60, suffix="")
    _save_sessions(d)


def rename_session(key: str, title: str) -> dict | None:
    d = _load_sessions()
    row = d.get(key)
    if not row:
        return None
    row["title"] = cjk_text.clip((title or "").strip(), 60, suffix="")
    _save_sessions(d)
    return row


def set_archived(key: str, archived: bool) -> dict | None:
    """封存=不列出來,逐字稿與卡照留(對齊 cc2/gemini/grok)。"""
    d = _load_sessions()
    row = d.get(key)
    if not row:
        return None
    row["archived"] = bool(archived)
    _save_sessions(d)
    return row


def forget_session(key: str) -> None:
    d = _load_sessions()
    if key in d:
        del d[key]
        _save_sessions(d)


# ── 逐字稿(seed 補卡 + 統一 history 路由)───────────────────────────────────

def transcript_path(sid: str) -> str:
    safe = "".join(c for c in sid if c.isalnum() or c in "-_")[:64]
    return os.path.join(_STATE_DIR, f"{safe}.jsonl")


def transcript_append(sid: str, role: str, text: str) -> str:
    os.makedirs(_STATE_DIR, exist_ok=True)
    mid = f"mu-{uuid.uuid4().hex[:12]}"
    with open(transcript_path(sid), "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": mid, "role": role, "content": text,
                            "ts": time.time()}, ensure_ascii=False) + "\n")
    return mid


def _transcript_rows(sid: str) -> list[dict]:
    try:
        with open(transcript_path(sid), "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:  # noqa: BLE001 — 新 session 沒逐字稿
        return []
    rows = []
    for line in lines:
        try:
            m = json.loads(line)
            if isinstance(m, dict):
                rows.append(m)
        except Exception:  # noqa: BLE001 — 壞行跳過
            continue
    return rows


def transcript_page(sid: str, limit: int = 40, offset: int = 0) -> dict:
    """歷史分頁 —— 形狀對齊 cc2/gemini/grok 的 `{messages, more, total}`
    (offset 從最新往回數,messages 舊→新;app 只有一個解析器)。"""
    rows = _transcript_rows(sid)
    total = len(rows)
    end = max(0, total - max(0, offset))
    start = max(0, end - max(1, limit))
    return {"messages": rows[start:end], "more": start > 0, "total": total}


def transcript_read(sid: str, limit: int = 200) -> list[dict]:
    return _transcript_rows(sid)[-limit:]


# ── 審批選項正規化(bridge 的統一審批卡消費;grok 的 _gm_normalize_options
#    同款輸出契約 {key,label,style})─────────────────────────────────────────

#: ApprovalChoice.decision(open enum,spec §5.1 Q4)→ 卡片按鈕 style。
_DECISION_STYLE = {
    "approved": "primary",
    "approvedForSession": "primary",
    "approvedPolicyAmendment": "primary",
    "denied": "deny",
    "deniedPolicyAmendment": "deny",
    "abort": "deny",
    "timedOut": "secondary",
}

#: decision → label 備援字(空白按鈕事故的防線:label 永不留白)。
_DECISION_FALLBACK_LABEL = {
    "approved": "允許",
    "approvedForSession": "本次 session 都允許",
    "approvedPolicyAmendment": "允許並改規則",
    "denied": "拒絕",
    "deniedPolicyAmendment": "拒絕並改規則",
    "abort": "中止",
    "timedOut": "逾時",
}


def _mu_normalize_choices(choices: list) -> list[dict]:
    """MSP ApprovalChoice[](server-minted,client 絕不自造選項)→
    `[{key,label,style}]`。key=choiceId;style 由 decision 語意決定;
    label 絕不留白(server label → decision 備援字 → choiceId)。"""
    out: list[dict] = []
    for c in choices or []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("choiceId") or "").strip()
        if not cid:
            continue
        decision = str(c.get("decision") or "")
        label = str(c.get("label") or "").strip() \
            or _DECISION_FALLBACK_LABEL.get(decision) or cid
        out.append({"key": cid, "label": label,
                    "style": _DECISION_STYLE.get(decision, "secondary")})
    return out


def user_input_card(params: dict) -> dict:
    """userInput/request 參數 → 系統卡素材(§2.8 fail-safe 的純函式)。

    autoResolutionMs 是 OPTIONAL top-level 欄位(可能整個缺席,spec Q13)
    —— 缺席時 auto_settle_s 回 None,文案端要能處理「不會自動結束」。"""
    p = params or {}
    questions = [str((q or {}).get("question") or "")
                 for q in (p.get("questions") or []) if isinstance(q, dict)]
    ms = p.get("autoResolutionMs")
    auto_s = None
    if isinstance(ms, (int, float)) and ms > 0:
        auto_s = round(ms * max(1, len(questions)) / 1000)
    return {"user_input_id": str(p.get("userInputId") or ""),
            "tool": str(p.get("toolName") or ""),
            "turn_id": str(p.get("turnId") or ""),
            "questions": questions,
            "auto_settle_s": auto_s}


# ── MSP 客戶端(serve 引擎,預設)────────────────────────────────────────────

class MuseClient(acp_rail.AcpProcessClient):
    """單一常駐 `muse serve` 子程序的 MSP 客戶端。

    泵(spawn/read_loop/call/server→client 回覆)在 acp_rail;本類描述
    「muse 怎麼起行程」+ MSP 專屬語意:MSP 握手(initialize →
    initialized 通知)、turn waiter(ack 只是 admission;終局摺
    turn/completed + turn/unqueued)、durable 審批 reseed、
    同 commandId 的重連/退避重放。

    on_update(session_id:str, update:dict) — muse 正規化幀(§2.6 詞彙:
        turn_delta / turn_thought / turn_status / turn_terminal / …),
        **不是** ACP sessionUpdate(一家一種誠實方言)。
    on_request(req:dict) → awaitable|None — server→client 請求
        (approval/request、userInput/request)。未掛或回 None → 泵回
        空物件 `{}`,對 MSP 恰是正確的 presentation receipt(state 不動,
        審批仍 pending、可由 listPending reseed)。
    """

    _log_prefix = "muse"
    _debug_env = "MUSE_DEBUG"
    _error_cls = MuseError

    def __init__(self, log=None):
        super().__init__(log=log)
        self._loaded: set[str] = set()      # 本行程已 start/resume 的 sid
        self._ready = False                 # initialized 通知已送(本行程)
        #: config 端點讀的「實際用的身分」(grok_sdk 同名欄位;握手成功後
        #: 更新)—— 兩個引擎都要有,bridge 不 getattr 猜。
        self.auth_used = ""
        self._last_exit: int | None = None  # 上一顆行程的退出碼(exit-5 偵測)
        #: turnId → Future(turn 終局 waiter;fresh turn 先以 commandId 註冊,
        #: ack 回來再 re-key —— queued submit 的 turnId 可能不同)。
        self._turn_waiters: dict[str, asyncio.Future] = {}
        #: 最近 ~16 筆終局(turnId, 終局 dict)—— 補 ack 與 re-key 之間的
        #: 競態(快 turn 的終局可能先到)。
        self._recent_terminals: collections.deque = collections.deque(maxlen=16)
        #: bridge key → 進行中的 turnId(cancel 要指名道姓;target-less
        #: stop 在 host 重啟後會打錯 turn)。
        self._active_turn: dict[str, str] = {}
        #: (sid, itemId) → {kind, revision}(item/delta 分流用)。
        self._items: dict[tuple, dict] = {}
        #: turnId → set(approvalId):被審批 park 住的 turn(waiter 逾時
        #: 要續命 —— 審批永不過期是協定語意,不是 bug)。
        self._approval_parked: dict[str, set] = {}
        #: 未知通知 method 只 log 一次(open-set 紀律:忽略但留痕)。
        self._unknown_logged: set[str] = set()

    # ── acp_rail 掛鉤(「muse 怎麼起行程」)──

    def _bin_path(self) -> str:
        return muse_bin()

    def _no_binary_message(self) -> str:
        return ("muse CLI 不在這台主機(brew install --cask muse-code,"
                "或設 POCKET_MUSE_BIN 指到執行檔)")

    def _spawn_argv(self, binp: str) -> list:
        argv = [binp, "serve"]
        provider = (load_config().get("provider") or "").strip()
        if provider:
            if _SAFE_TOKEN.match(provider):
                argv += ["--provider", provider]
            else:
                # 寬容解析:壞值跳過該欄並留 log,不擋啟動。
                self._log("muse_config_bad_provider", value=provider[:60])
        # model 不是 spawn 參數:進 session/start 的 modelId(per-session)。
        return argv

    def _spawn_env(self) -> dict:
        env = dict(os.environ)
        cfg = load_config()
        if cfg["api_key"]:
            # 落檔的 key 也要進 env —— CLI 的憑證解析序認 META_API_KEY
            # (且明言優先於帳號登入)。
            env["META_API_KEY"] = cfg["api_key"]
        return env

    def _spawn_cwd(self) -> str:
        return _DEFAULT_CWD

    def _stderr_log_path(self) -> str:
        return os.environ.get("MUSE_STDERR_LOG",
                              os.path.join(_STATE_DIR, "cli-stderr.log"))

    def _spawn_timeout(self) -> float:
        return _SPAWN_TIMEOUT

    def _default_call_timeout(self) -> float:
        return _CALL_TIMEOUT

    def _stream_limit(self) -> int:
        # MSP 單幀上限 10 MiB(實測已見 >64 KiB)—— 12 MiB 給足餘裕。
        # 不調這個,readline 在大幀上丟例外 → 行程被靜默收掉(最忌諱的病)。
        return 12 * 2 ** 20

    def _initialize_params(self) -> dict:
        # clientInfo 是唯一 required(name 須合 ^[a-z0-9_]+$,實測)。
        return {"clientInfo": {"name": _CLIENT_NAME,
                               "version": _CLIENT_VERSION}}

    def _connected_fields(self, init: dict) -> dict:
        schema = (init or {}).get("schema") or {}
        fp = str(schema.get("fingerprint") or "")
        match = (fp == _EXPECTED_FINGERPRINT)
        if fp and not match:
            # 大聲 log + best-effort 繼續(open-set 紀律,不硬擋)。
            self._log("muse_schema_fingerprint_mismatch",
                      got=fp[:80], expected=_EXPECTED_FINGERPRINT[:80])
        info = (init or {}).get("serverInfo") or {}
        self.auth_used = auth_state()["method"]   # 握手成功 = 身分已生效
        return {"version": str(info.get("version") or ""),
                "fingerprint_match": match,
                "auth": self.auth_used or "(none)",
                "provider": load_config().get("provider") or "(cli-default)"}

    def _on_proc_reset(self) -> None:
        self._loaded = set()
        self._ready = False
        self._items = {}
        self._active_turn = {}
        self._approval_parked = {}
        # 行程沒了 → 所有在等終局的 waiter 收 PROCESS_LOST(不是無限等;
        # commandId 存在的意義就是重連後同 id 重放)。
        waiters, self._turn_waiters = self._turn_waiters, {}
        for fut in waiters.values():
            if not fut.done():
                fut.set_exception(self._err(
                    "muse 行程斷線(turn 未收口)", code="PROCESS_LOST",
                    retryable=True))
        self._recent_terminals.clear()

    async def _drop_proc(self):
        # 包一層只為記下退出碼(exit 5 = MSP gate 關;泵本體不動)。
        proc = self.proc
        if proc is not None and proc.returncode is not None:
            self._last_exit = proc.returncode
        await super()._drop_proc()

    # ── MSP 握手(initialize 由泵送;initialized 通知在這補)──

    async def _ensure_ready(self):
        try:
            await self._ensure_proc()
        except MuseError as e:
            if e.code in ("TIMEOUT", "PROCESS_LOST") and self._last_exit == 5:
                raise self._err(GATE_MSG, code="GATE_OFF")
            raise
        # 連上了 → 舊退出碼證據作廢。不清的話,之後一次單純的 spawn 逾時
        # 會撿到陳年的 exit 5 而誤報 GATE_OFF(把人指去修錯的東西)。
        self._last_exit = None
        if self._ready:
            return
        if not await self._notify_initialized():
            raise self._err("muse 行程在握手後立刻斷線",
                            code="PROCESS_LOST", retryable=True)
        self._ready = True

    async def _notify_initialized(self) -> bool:
        """`initialized` 通知 —— 幀裡**不帶 params**(spec §1.1:params 空
        就整個省略;probe 實測幀就是這個形狀)。rail 的 notify() 固定帶
        params:{},為了 byte-level 對齊實證幀,這裡自己寫。"""
        if not self.alive():
            return False
        line = json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n"
        if self._debug_env and os.environ.get(self._debug_env):
            self._log(f"{self._log_prefix}_tx", frame=line[:200])
        try:
            self.proc.stdin.write(line.encode())
            await self.proc.stdin.drain()
        except Exception:  # noqa: BLE001 — 行程死了由 read_loop 收屍
            return False
        return True

    async def msp(self, method: str, params: dict | None = None,
                  timeout: float | None = None):
        """raw MSP 呼叫道(握手保證後直達)。門面 call() 刻意嚴格,
        進階呼叫走這裡。"""
        await self._ensure_ready()
        return await self._call_locked(method, params or {}, timeout=timeout)

    # ── 同 commandId 的狀態改變指令(重連重放 + 退避重試)──

    async def _cmd(self, method: str, params: dict, *,
                   command_id: str | None = None,
                   timeout: float | None = None):
        """狀態改變指令:鑄 uuid7 commandId;TIMEOUT/PROCESS_LOST/
        daemonDraining → 一次重連 + **同 commandId** 重放(exactly-once
        就靠這個);overloaded/backpressured → 有界退避(同 commandId)。"""
        cmd = command_id or uuid7()
        p = {**params, "commandId": cmd}
        replayed = False
        resumed = False
        backoffs = 0
        while True:
            try:
                return await self.msp(method, p, timeout=timeout)
            except MuseError as e:
                code = str(e.code)
                if code in _REPLAY_CODES and not replayed:
                    replayed = True
                    if code in _DROP_BEFORE_REPLAY and self.alive():
                        # draining/缺能力授權的 host 再送也沒用 —— 收掉
                        # 行程,讓下一輪 msp() 重新 spawn + 握手後才重放。
                        await self._drop_proc()
                    self._log("muse_cmd_replay", method=method,
                              command=cmd[:12], code=code)
                    continue
                if (code == "-32024" and not resumed
                        and method not in ("session/resume", "session/start")
                        and str(p.get("sessionId") or "")):
                    # sessionNotLoaded:重連後的新 host 還沒載這條 session
                    # (_on_proc_reset 清 _loaded,但重放不走 ensure_session)
                    # —— spec §1.8:session/resume 後**同 commandId** 重試
                    # 一次。resume 自己失敗(真蒸發)就讓它傳播,呼叫端的
                    # 下一輪 ensure_session 會換新 sid 續命。
                    resumed = True
                    sid = str(p.get("sessionId") or "")
                    self._log("muse_cmd_resume_retry", method=method,
                              command=cmd[:12], session=sid[:12])
                    await self._cmd("session/resume",
                                    {"sessionId": sid, "excludeItems": True},
                                    timeout=_SPAWN_TIMEOUT)
                    self._loaded.add(sid)
                    continue
                if code in _BACKOFF_CODES and backoffs < 3:
                    delay = 0.5 * (2 ** backoffs) + random.uniform(0, 0.25)
                    backoffs += 1
                    self._log("muse_cmd_backoff", method=method,
                              command=cmd[:12], code=code, delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise

    # ── session 生命週期 ──

    async def new_session(self, key: str, cwd: str = "",
                          title: str = "") -> dict:
        """建 muse session 並以 bridge key 記名錄;回名錄列。"""
        cwd = os.path.expanduser(cwd or _DEFAULT_CWD)
        os.makedirs(cwd, exist_ok=True)
        params: dict = {"workspaceRoot": cwd}
        model = (load_config().get("model") or "").strip()
        if model:
            if _SAFE_TOKEN.match(model):
                params["modelId"] = model
            else:
                self._log("muse_config_bad_model", value=model[:60])
        res = await self._cmd("session/start", params,
                              timeout=_SPAWN_TIMEOUT)
        # SessionStartResult 實測:{session: {sessionId, …}}(fixtures)。
        sess = (res or {}).get("session")
        sid = str((sess or {}).get("sessionId") or
                  (res or {}).get("sessionId") or "")
        if not sid:
            raise self._err("session/start 沒回 sessionId",
                            code="BAD_RESPONSE")
        self._loaded.add(sid)
        return remember_session(key, sid, title=title, cwd=cwd)

    async def ensure_session(self, key: str) -> str:
        """key → 可用的 muse sessionId(= resume:行程重啟後 session/resume
        續接;蒸發(-32020/-32024/-32011)就開新 sid 同 key 續命,bridge 端
        歷史不動 —— gemini/grok 的解耦前例)。"""
        await self._ensure_ready()
        row = get_session(key)
        if row is None:
            row = await self.new_session(key)
            return str(row["acp_sid"])
        sid = str(row.get("acp_sid") or "")
        cwd = os.path.expanduser(row.get("cwd") or _DEFAULT_CWD)
        if sid and sid in self._loaded:
            return sid
        if sid:
            try:
                # excludeItems:true —— bridge 自持逐字稿(grok/gemini 模式),
                # 不需要 muse replay 歷史。resume 會 auto-subscribe 並重發
                # pending 的 approval/userInput request。
                await self._cmd("session/resume",
                                {"sessionId": sid, "excludeItems": True},
                                timeout=_SPAWN_TIMEOUT)
                self._loaded.add(sid)
                self._spawn_reseed(sid)
                return sid
            except MuseError as e:
                code = str(e.code)
                if code == "-32021":
                    raise self._err(
                        "這條 Muse session 正被另一個客戶端(如 muse TUI)"
                        "佔用 —— 先在那邊關掉再回來(writer lease 無法搶)",
                        code="SESSION_IN_USE")
                if code not in _EVAPORATED_CODES:
                    raise
                self._log("muse_session_reopen", key=key[:32],
                          code=code, error=str(e)[:120])
        row = await self.new_session(key, cwd=cwd)
        return str(row["acp_sid"])

    async def cancel(self, key: str):
        """中斷進行中的 turn(turn/cancel 指令;ack 只是 admitted,真正的
        收口是 cancelled 終局摺進 waiter)。沒有在途 turn 就 no-op ——
        target-less stop 在 host 重啟後會打錯 turn,絕不掃射。"""
        row = get_session(key)
        sid = str((row or {}).get("acp_sid") or "")
        tid = self._active_turn.get(key) or ""
        if not self.alive() or not sid or not tid:
            return
        try:
            await self._call_locked(
                "turn/cancel",
                {"commandId": uuid7(), "sessionId": sid, "turnId": tid},
                timeout=10)
        except MuseError as e:
            if str(e.code) == "-32030":
                # missing_run:turn 已經不在了 —— 目的已達,不是錯。
                self._log("muse_cancel_missing_run", key=key[:32])
                return
            self._log("muse_cancel_failed", key=key[:32],
                      code=str(e.code), error=str(e)[:120])

    def acp_to_key(self, acp_sid: str) -> str | None:
        for k, row in _load_sessions().items():
            if str(row.get("acp_sid") or "") == acp_sid:
                return k
        return None

    # ── call 門面(嚴格:只承諾 bridge 實際會呼叫的)──

    async def call(self, method: str, params: dict | None = None,
                   timeout: float | None = None):
        if method != "session/prompt":
            raise self._err(f"muse 門面不支援 {method}(raw MSP 走 msp())",
                            code="UNSUPPORTED")
        return await self._prompt(params or {})

    @staticmethod
    def _to_input_parts(blocks: list) -> tuple[list, int]:
        """ACP 風格的 prompt blocks → MSP TurnInputPart[](closed enum
        text|image|skill|video,spec Q7)。認不出的 block 跳過並計數。"""
        parts: list = []
        skipped = 0
        for b in blocks or []:
            if not isinstance(b, dict):
                skipped += 1
                continue
            t = str(b.get("type") or "")
            if t == "text":
                text = str(b.get("text") or "")
                if text:
                    parts.append({"type": "text", "text": text})
                continue
            if t == "image" and b.get("data"):
                parts.append({"type": "image",
                              "base64Data": b.get("data"),
                              "mediaType": str(b.get("mimeType") or
                                               b.get("mediaType") or
                                               "image/png")})
                continue
            skipped += 1
        return parts, skipped

    async def _prompt(self, params: dict) -> dict:
        sid = str(params.get("sessionId") or "")
        if not sid:
            raise self._err("missing sessionId", code="BAD_REQUEST")
        key = self.acp_to_key(sid) or sid
        parts, skipped = self._to_input_parts(list(params.get("prompt") or []))
        if skipped:
            self._log("muse_blocks_skipped", session=sid[:40], skipped=skipped)
        if not parts:
            raise self._err("turn input 空的(訊息沒有可送的內容)",
                            code="BAD_REQUEST")
        # 先把行程立起來:晚一步的話,下面註冊好的 waiter 會在
        # _ensure_proc 的 _on_proc_reset 被打成 PROCESS_LOST(spawn 期
        # 清 waiter 是對的,但不該清到還沒送出去的這一筆)。
        await self._ensure_ready()
        cmd = uuid7()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        # 先以 commandId 註冊(fresh turn 的 turnId == commandId)——
        # 關掉「快 turn 的終局先於 ack 到」的競態。
        self._turn_waiters[cmd] = fut
        tid = cmd
        try:
            ack = await self._cmd("turn/start",
                                  {"sessionId": sid, "input": parts},
                                  command_id=cmd)
            # ack = ADMISSION ONLY。ack 的 turnId 是 authoritative ——
            # queued submit 在 admission 時 pre-mint,可能 != commandId。
            tid = str((ack or {}).get("turnId") or cmd)
            if fut.done() and fut.exception() is not None:
                # _cmd 的重連重放把舊行程收了 → reset 打死了舊 waiter;
                # 重放成功代表 turn 活在新行程上 —— 換顆新 future 續等。
                fut = loop.create_future()
            self._turn_waiters.pop(cmd, None)
            self._turn_waiters[tid] = fut
            # 補 re-key 空窗:終局若已先到(ring buffer),直接收口。
            for t, term in list(self._recent_terminals):
                if t == tid and not fut.done():
                    fut.set_result(term)
                    break
            self._active_turn[key] = tid
            while True:
                try:
                    term = await asyncio.wait_for(
                        asyncio.shield(fut), timeout=_TURN_TIMEOUT)
                    break
                except asyncio.TimeoutError:
                    if self._approval_parked.get(tid):
                        # 審批 park 住的 turn 不算逾時 —— 審批永不過期是
                        # 協定語意;等 decide/resolved 收口。
                        self._log("muse_turn_parked_wait", turn=tid[:12],
                                  approvals=len(self._approval_parked[tid]))
                        continue
                    raise self._err(
                        "Muse 回合逾時(終局未到)—— 稍後重試,或用中斷"
                        "按鈕收掉這回合", code="TIMEOUT", retryable=True)
        finally:
            self._turn_waiters.pop(tid, None)
            self._turn_waiters.pop(cmd, None)
            if self._active_turn.get(key) == tid:
                self._active_turn.pop(key, None)
        return self._fold_terminal(term)

    def _fold_terminal(self, term: dict) -> dict:
        """turn 終局 dict({terminal, params})→ 門面的 {stopReason};
        failed → 丟帶 hint 的 MuseError。欄位名是 `terminal`(不是
        state —— byte-level 實測,spec §5 Q5)。"""
        state = str((term or {}).get("terminal") or "")
        if state == "completed":
            return {"stopReason": "end_turn"}
        if state in ("cancelled", "unqueued"):
            return {"stopReason": "cancelled"}
        # failed / open-set 未知值:當 failed 辦(spec §1.4)。
        p = (term or {}).get("params") or {}
        err = p.get("error") if isinstance(p.get("error"), dict) else None
        kind = str((err or {}).get("kind") or "")
        msg = str((err or {}).get("message") or p.get("reason") or
                  f"muse turn failed(terminal={state or '?'})")
        if kind == "authRequired":
            msg = f"{msg} —— {LOGIN_GUIDANCE}"
        else:
            msg = f"{msg} —— 重試一次;持續失敗請查 muse cli-stderr.log"
        raise self._err(msg, code=(f"TURN_{kind}" if kind else "TURN_FAILED"),
                        retryable=bool((err or {}).get("retryable")))

    # ── MSP 通知分發(acp_rail._on_notification 掛鉤)→ on_update 正規化 ──

    def _emit(self, sid: str, update: dict) -> None:
        if self.on_update:
            try:
                self.on_update(sid, update)
            except Exception as e:  # noqa: BLE001 — 單筆毒丸不斷流
                self._log("muse_on_update_error", error=str(e)[:160])

    def _settle_turn(self, tid: str, terminal: str, params: dict) -> None:
        term = {"terminal": terminal, "params": params}
        fut = self._turn_waiters.get(tid)
        if fut is not None and not fut.done():
            fut.set_result(term)
        else:
            # waiter 還沒 re-key 到這個 turnId(ack 競態)→ 先記著。
            self._recent_terminals.append((tid, term))

    def _on_notification(self, method: str, frame: dict) -> None:
        p = frame.get("params") or {}
        if not isinstance(p, dict):
            return
        sid = str(p.get("sessionId") or "")
        if method == "item/delta":
            item_key = (sid, str(p.get("itemId") or ""))
            kind = str((self._items.get(item_key) or {}).get("kind") or "")
            text = str(p.get("delta") or "")
            if not text or str(p.get("field") or "text") != "text":
                return
            if kind in ("userMessage", "reminderChild"):
                # userMessage = 自己的輸入 echo;reminderChild = reminder-
                # agent 的內部循環(spec §5.3 點名的噪音,exec 引擎同款過濾)
                # —— 都不准外流成使用者看得到的回覆正文。
                return
            if kind == "reasoning":
                self._emit(sid, {"type": "turn_thought", "text": text})
            else:
                self._emit(sid, {"type": "turn_delta", "text": text})
            return
        if method in ("item/started", "item/updated", "item/completed"):
            item = p.get("item") if isinstance(p.get("item"), dict) else {}
            iid = str(item.get("itemId") or "")
            if iid:
                item_key = (sid, iid)
                prev = self._items.get(item_key)
                rev = item.get("revision") or 0
                if (prev is None or method != "item/updated"
                        or rev > (prev.get("revision") or 0)):
                    self._items[item_key] = {
                        "kind": str(item.get("kind") or
                                    (prev or {}).get("kind") or ""),
                        "revision": rev}
            if str(item.get("kind") or "") == "toolCall":
                state = {"item/started": "started", "item/updated": "updated",
                         "item/completed": "completed"}[method]
                self._emit(sid, {"type": "turn_status",
                                 "tool": str(item.get("toolName") or
                                             item.get("title") or "tool"),
                                 "state": state,
                                 "detail": str(item.get("text") or "")[:400],
                                 "truncated": bool(item.get("truncated"))})
            return
        if method == "turn/started":
            self._emit(sid, {"type": "turn_status", "state": "turn_started"})
            return
        if method in ("turn/completed", "turn/unqueued"):
            tid = str(p.get("turnId") or "")
            terminal = (str(p.get("terminal") or "")
                        if method == "turn/completed" else "unqueued")
            if tid:
                self._settle_turn(tid, terminal, p)
                self._approval_parked.pop(tid, None)
            self._emit(sid, {"type": "turn_terminal", "state": terminal})
            return
        if method in ("approval/requested",):
            # notification twin(同 payload)—— 只做 parked 簿記;卡片由
            # server-initiated request 經 on_request 進 bridge(不雙發卡)。
            tid = str(p.get("turnId") or "")
            aid = str(p.get("approvalId") or "")
            if tid and aid:
                self._approval_parked.setdefault(tid, set()).add(aid)
            return
        if method == "approval/resolved":
            tid = str(p.get("turnId") or "")
            aid = str(p.get("approvalId") or "")
            parked = self._approval_parked.get(tid)
            if parked is not None:
                parked.discard(aid)
                if not parked:
                    self._approval_parked.pop(tid, None)
            self._emit(sid, {"type": "approval_resolved",
                             "approval_id": aid,
                             "decision": str(p.get("decision") or ""),
                             "resolved_by": str(p.get("resolvedBy") or "")})
            return
        if method == "userInput/requested":
            self._emit(sid, {"type": "user_input", **user_input_card(p)})
            return
        if method == "userInput/settled":
            self._emit(sid, {"type": "user_input_settled",
                             "user_input_id": str(p.get("userInputId") or "")})
            return
        if method == "view/gap":
            # turn/completed 不在 protected set(spec Q6)—— gap 可能吞掉
            # 終局。view/page 的 params 形狀未經實證,這裡不盲呼叫:大聲
            # log + 發 degraded 狀態,正確性由 waiter 的 hard timeout 與
            # session/resume 的 LastTurn 重述兜底(deviation 記錄在案)。
            self._log("muse_view_gap", session=sid[:40],
                      params=json.dumps(p)[:200])
            self._emit(sid, {"type": "turn_status", "state": "degraded"})
            return
        if method in ("session/started", "turn/foregroundCompleted",
                      "session/statusChanged", "session/tokenUsage",
                      "approval/reviewing", "approval/updated"):
            return                            # 已知但 v1 不消費的進度通知
        if method not in self._unknown_logged:
            # open-set 紀律:未知通知忽略,但每個 method 名留一次痕。
            self._unknown_logged.add(method)
            self._log("muse_unknown_notification", method=method[:80])

    # ── durable 審批(openclaw 模式)──

    def note_approval_request(self, params: dict) -> None:
        """bridge 的 on_request 收到 approval/request 時回呼:parked 簿記
        (waiter 逾時續命靠它)。receipt 回覆由泵的預設 `{}` 負責。"""
        p = params or {}
        tid = str(p.get("turnId") or "")
        aid = str(p.get("approvalId") or "")
        if tid and aid:
            self._approval_parked.setdefault(tid, set()).add(aid)

    def _spawn_reseed(self, sid: str) -> None:
        """session attach 後補發 pending 審批(fire-and-forget;失敗留 log
        不擋 attach)。"""
        try:
            asyncio.get_running_loop().create_task(self._reseed_approvals(sid))
        except RuntimeError:  # noqa: PERF203 — 沒有 running loop(同步測試)
            self._log("muse_reseed_no_loop", session=sid[:40])

    async def _reseed_approvals(self, sid: str) -> None:
        """approval/listPending(**per-session**,spec Q8)→ 把每筆 pending
        以合成 request 幀走 on_request 餵回 bridge(與現場 approval/request
        同一條路;bridge 端 upsert 的 id-dedupe 讓 resume 重發與這裡安全
        相撞 —— openclaw reseed 前例)。"""
        try:
            res = await self._call_locked("approval/listPending",
                                          {"sessionId": sid})
        except MuseError as e:
            self._log("muse_reseed_failed", session=sid[:40],
                      code=str(e.code), error=str(e)[:120])
            return
        approvals = (res or {}).get("approvals") or []
        inputs = (res or {}).get("userInputs") or []
        for ap in approvals:
            if not isinstance(ap, dict):
                continue
            self.note_approval_request(ap)
            await self._dispatch_reseed({"jsonrpc": "2.0",
                                         "method": "approval/request",
                                         "params": ap})
        for ui in inputs:
            if isinstance(ui, dict):
                await self._dispatch_reseed({"jsonrpc": "2.0",
                                             "method": "userInput/request",
                                             "params": ui})
        if approvals or inputs:
            self._log("muse_reseed", session=sid[:40],
                      approvals=len(approvals), user_inputs=len(inputs))

    async def _dispatch_reseed(self, frame: dict) -> None:
        if not self.on_request:
            return
        try:
            await self.on_request(frame)
        except Exception as e:  # noqa: BLE001 — 單筆毒丸不擋 reseed
            self._log("muse_reseed_dispatch_error", error=str(e)[:160])

    async def decide_approval(self, sid: str, approval_id: str,
                              requirement_ref: dict, choice_id: str) -> dict:
        """approval/decide —— 五欄全 required(spec Q8):{approvalId,
        choiceId, commandId, requirementId, sessionId},其中 requirementId
        是 OBJECT(ApprovalRequirementRef {approvalId, sourceIndex},須等於
        request 的 currentRequirementId)。回 decide result;`terminal:false`
        = 多段審批,同 approvalId 還會有更新版 request —— **呼叫端不可關卡**。
        """
        return await self._cmd("approval/decide",
                               {"sessionId": sid,
                                "approvalId": approval_id,
                                "requirementId": requirement_ref,
                                "choiceId": choice_id})


# ── 降級引擎:exec 後端(POCKET_MUSE_BACKEND=exec;AntigravityClient 形)──

class MuseExecClient:
    """`muse exec --json` 每回合起一顆行程的降級引擎 —— 與 MuseClient
    **同門面**(configured/ensure_session/call/cancel/acp_to_key/
    _drop_proc/on_update/on_request 掛點),bridge 零改動換引擎。

    做不到的(能力表要誠實):mid-turn 審批(headless 無審批線,一律
    `--disable-approval`,**絕不** --yolo)、userInput、steer/queue、
    commandId 冪等(逾時的 turn 可能半套用)。中斷 = kill(exit 130/143
    → cancelled)。JSONL 詞彙照 spec §5.3(與 MSP 名稱完全不相交)。"""

    def __init__(self, log=None):
        self._log = log or (lambda *_a, **_k: None)
        self.on_update = None
        self.on_request = None   # 相容掛點;exec 單向,永遠不會被叫
        self.auth_used = ""
        self.server_info: dict = {}
        self._inflight: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()

    def configured(self) -> bool:
        return bool(muse_bin())

    # ── session ──

    async def ensure_session(self, key: str) -> str:
        if not self.configured():
            raise MuseError("muse CLI 不在(brew install --cask muse-code,"
                            "或設 POCKET_MUSE_BIN)", code="NO_BINARY")
        row = get_session(key)
        if row is None:
            # cwd 一定要落名錄:exec 實際跑在 _DEFAULT_CWD,名錄缺 cwd 的話
            # bridge 的附件掃描根目錄會漏掉工作區(media_cards_attached
            # cards=0 的靜默病)。
            row = remember_session(key, f"muse-pending:{key}",
                                   cwd=_DEFAULT_CWD)
        return str(row["acp_sid"])

    def acp_to_key(self, acp_sid: str) -> str | None:
        for k, row in _load_sessions().items():
            if str(row.get("acp_sid") or "") == acp_sid:
                return k
        return None

    # ── 呼叫 ──

    async def call(self, method: str, params: dict | None = None,
                   timeout: float = _TURN_TIMEOUT):
        if method != "session/prompt":
            raise MuseError(f"muse exec 後端不支援 {method}",
                            code="UNSUPPORTED")
        p = params or {}
        return await self._prompt(str(p.get("sessionId") or ""),
                                  list(p.get("prompt") or []), timeout)

    def _argv(self, sid: str, prompt: str) -> list[str]:
        # 審批:headless 沒有審批線可決定 → --disable-approval(絕不
        # --yolo;能力差異在 session 卡以能力表誠實宣告)。
        argv = [muse_bin(), "exec", "--json", "--disable-approval"]
        provider = (load_config().get("provider") or "").strip()
        if provider:
            if _SAFE_TOKEN.match(provider):
                argv += ["--provider", provider]
            else:
                self._log("muse_config_bad_provider", value=provider[:60])
        if sid and not sid.startswith("muse-pending:"):
            argv += ["--session-id", sid]      # resume 旗標(spec §5.3)
        return argv + [prompt]

    async def _prompt(self, sid: str, blocks: list, timeout: float) -> dict:
        if not sid:
            raise MuseError("missing sessionId", code="BAD_REQUEST")
        text = "\n".join(str((b or {}).get("text") or "") for b in blocks
                         if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            raise MuseError("turn input 空的(exec 引擎只吃文字)",
                            code="BAD_REQUEST")
        key = self.acp_to_key(sid) or (sid.split(":", 1)[1]
                                       if sid.startswith("muse-pending:")
                                       else sid)
        cfg = load_config()
        if cfg.get("model"):
            # exec 的模型旗標未實測 —— 不帶假旗標,但留痕讓「設了模型沒
            # 生效」查得到原因(agy 前例)。
            self._log("muse_exec_model_ignored", model=cfg["model"][:60])
        os.makedirs(_DEFAULT_CWD, exist_ok=True)
        errlog = os.environ.get("MUSE_STDERR_LOG",
                                os.path.join(_STATE_DIR, "cli-stderr.log"))
        if errlog.lower() in ("off", "none", "devnull", ""):
            stderr_to = asyncio.subprocess.DEVNULL
        else:
            try:
                os.makedirs(os.path.dirname(errlog) or ".", exist_ok=True)
                stderr_to = open(errlog, "ab")
            except OSError:
                stderr_to = asyncio.subprocess.DEVNULL
        env = dict(os.environ)
        if cfg["api_key"]:
            env["META_API_KEY"] = cfg["api_key"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._argv(sid, text),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr_to, cwd=_DEFAULT_CWD, env=env,
                limit=12 * 2 ** 20)
        except FileNotFoundError:
            raise MuseError("muse CLI 不在(brew install --cask muse-code,"
                            "或設 POCKET_MUSE_BIN)", code="NO_BINARY")
        self._inflight[key] = proc
        self._cancelled.discard(key)
        try:
            return await asyncio.wait_for(self._read_turn(sid, key, proc),
                                          timeout=timeout)
        except asyncio.TimeoutError:
            raise MuseError("muse exec turn 逾時(行程已被收掉;exec 引擎"
                            "無冪等,重送前先確認上一回合有沒有半套用)",
                            code="TIMEOUT", retryable=True)
        finally:
            if self._inflight.get(key) is proc:
                self._inflight.pop(key, None)
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001 — 已經死了就算了
                    pass

    def _emit(self, sid: str, update: dict) -> None:
        if self.on_update:
            try:
                self.on_update(sid, update)
            except Exception as e:  # noqa: BLE001 — 單筆毒丸不斷流
                self._log("muse_exec_on_update_error", error=str(e)[:160])

    async def _read_turn(self, sid: str, key: str, proc) -> dict:
        """讀 JSONL envelope 到 run.terminal.* 為止(詞彙:spec §5.3)。

        - run.output.delta → turn_delta 串流;
        - run.terminal.completed 自帶完整 final text(deltas 一條沒到也能
          兜回全文);
        - reminder-agent 的 task.lifecycle 噪音整組略過;
        - sequence counter 每行程重啟,絕不拿來跨 run 排序。"""
        emitted = 0
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                await proc.wait()
                rc = proc.returncode
                if key in self._cancelled or rc in (130, 143):
                    self._cancelled.discard(key)
                    return {"stopReason": "cancelled"}
                if rc == 5:
                    raise MuseError(GATE_MSG, code="GATE_OFF")
                if rc == 2:
                    raise MuseError("muse exec 用法錯誤(exit 2)—— 這是"
                                    "bridge 的 argv bug,查 cli-stderr.log",
                                    code="BAD_REQUEST")
                raise MuseError(f"muse exec 在終局前結束(exit {rc})——"
                                "查 cli-stderr.log;重試一次",
                                code="PROCESS_LOST", retryable=True)
            if os.environ.get("MUSE_DEBUG"):
                self._log("muse_exec_rx",
                          frame=raw.decode("utf-8", "replace")[:200])
            try:
                f = json.loads(raw.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 — 非 JSON 行跳過
                continue
            if not isinstance(f, dict):
                continue
            ptype = str(f.get("payload_type") or "")
            payload = f.get("payload") if isinstance(f.get("payload"), dict) \
                else {}
            stream = f.get("stream") if isinstance(f.get("stream"), dict) \
                else {}
            # sessionId 只出現在 stream.kind=='session' 的 stream.id。
            if str(stream.get("kind") or "") == "session":
                real = str(stream.get("id") or "")
                if real and real != sid:
                    self._record_sid(sid, real)
            if ptype.startswith("task.lifecycle"):
                continue    # reminder-agent 噪音循環(spec §5.3 點名過濾)
            if ptype == "run.output.delta":
                text = str(payload.get("text") or "")
                if text:
                    emitted += len(text)
                    self._emit(sid, {"type": "turn_delta", "text": text})
                continue
            if ptype.startswith("run.terminal."):
                terminal = str(payload.get("terminal") or
                               ptype.rsplit(".", 1)[-1])
                if terminal == "completed":
                    final = str(payload.get("text") or "")
                    if final and not emitted:
                        # deltas 一條都沒到(或被吃)→ 終局全文兜底。
                        self._emit(sid, {"type": "turn_delta", "text": final})
                    self._emit(sid, {"type": "turn_terminal",
                                     "state": "completed"})
                    self.auth_used = auth_state()["method"]
                    return {"stopReason": "end_turn"}
                if terminal == "cancelled":
                    self._emit(sid, {"type": "turn_terminal",
                                     "state": "cancelled"})
                    return {"stopReason": "cancelled"}
                reason = str(payload.get("reason") or terminal or "failed")
                self._emit(sid, {"type": "turn_terminal", "state": "failed"})
                raise MuseError(f"muse exec turn 失敗:{reason} —— 重試一次;"
                                "持續失敗請查 cli-stderr.log",
                                code="TURN_FAILED")

    def _record_sid(self, sid: str, real: str) -> None:
        """exec 首回合回真 sessionId → 名錄 pending 佔位換真 id(agy 的
        _record_conv 前例);本回合的 emit 仍用呼叫端 sid。"""
        key = self.acp_to_key(sid) or (sid.split(":", 1)[1]
                                       if sid.startswith("muse-pending:")
                                       else "")
        if not key:
            return
        row = get_session(key) or {}
        if str(row.get("acp_sid") or "") == real:
            return
        remember_session(key, real, title=str(row.get("title") or ""),
                         cwd=str(row.get("cwd") or "") or _DEFAULT_CWD)
        self._log("muse_exec_sid_bound", key=key[:32], sid=real[:12])

    # ── 中斷/清理 ──

    async def cancel(self, key: str):
        proc = self._inflight.get(key)
        if proc is not None and proc.returncode is None:
            self._cancelled.add(key)
            try:
                proc.kill()
            except Exception:  # noqa: BLE001 — 已經死了就算了
                pass

    async def _drop_proc(self):
        """設定變更時的全清(與 MuseClient._drop_proc 同名同義)。"""
        procs, self._inflight = dict(self._inflight), {}
        for okey, proc in procs.items():
            self._cancelled.add(okey)
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001 — 已經死了就算了
                    pass
        self._log("muse_exec_dropped", count=len(procs))


def backend() -> str:
    """POCKET_MUSE_BACKEND:serve(預設)| exec。認不出的值照寬容解析
    鐵則回預設(不擋啟動)。"""
    v = (os.environ.get("POCKET_MUSE_BACKEND") or "").strip().lower()
    return v if v in ("serve", "exec") else "serve"


def make_client(log=None):
    """依 POCKET_MUSE_BACKEND 選引擎 —— 兩個 client 門面相同,bridge 只認
    這個工廠,不認具體類別(gemini/agy 前例)。"""
    b = backend()
    raw = (os.environ.get("POCKET_MUSE_BACKEND") or "").strip().lower()
    if raw and raw not in ("serve", "exec"):
        # 寬容解析要留痕:設了 exec 打成 exce 卻安靜跑 serve,日誌裡
        # 什麼都查不到 —— 這正是「壞值降級要有 hint」鐵則防的病。
        (log or (lambda *_a, **_k: None))(
            "muse_config_bad_backend", value=raw[:40], using=b)
    if b == "exec":
        return MuseExecClient(log=log)
    return MuseClient(log=log)


# ── v2 session 形狀助手(bridge 對映用,不碰網路)─────────────────────────────

def session_v2_id(sid: str) -> str:
    return f"muse:{sid}"


def _last_preview(sid: str) -> str | None:
    try:
        rows = transcript_read(sid, limit=1)
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    last = rows[-1] or {}
    text = str(last.get("content") or last.get("text") or "").strip()
    if not text:
        return None
    text = " ".join(text.split())
    prefix = "你:" if last.get("role") == "user" else ""
    return cjk_text.clip(prefix + text, 120, suffix="")


def session_v2_row(row: dict, busy: bool = False) -> dict:
    sid = str(row.get("id") or "")
    title = cjk_text.clip(" ".join(str(row.get("title") or "Muse").split()),
                          48, suffix="") or "Muse"
    caps = ["input", "interrupt", "replay", "follow", "approve"]
    if backend() == "exec":
        # exec 引擎沒有審批線(--disable-approval),interrupt = kill-only
        # —— 能力表要誠實,不宣告做不到的事。
        caps = ["input", "interrupt", "replay", "follow"]
    return {"id": session_v2_id(sid), "provider": "muse",
            "title": title,
            "subtitle": _last_preview(sid),
            "status": "running" if busy else "idle",
            "last_event_at": float(row.get("last") or 0) or None,
            "capabilities": caps,
            "meta": {}}
