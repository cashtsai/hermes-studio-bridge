"""測試隔離閂 —— 每個測試檔的**第一個 import**(2026-08-15 事故防線)。

為什麼有這個檔:2026-08-15 一起事故 —— agent 測試在沒蓋掉 env 的情況下
`import bridge`,模組層就 new 出 AgentRegistry(建構子會建表/migrate),
直接打在 production 的 `~/.pocket/agent-registry.db` 上,把 registry 表清掉。
同一類地雷(模組層常數 import 當下綁死)先前已經咬過 openclaw.json /
pocket-id-enrollment.json(見 PR #91)。單靠「每個測試檔自己記得設 env」
擋不住 —— 忘一次就是 production 事故。所以做成閂,兩層:

1. **env 層**:把所有會導向 production 路徑的 env 先 setdefault 到本行程
   專屬 tmp 目錄。用 setdefault 不用硬蓋 —— scripts/run-tests.sh 或測試檔
   自己已導到 tmp 的設定要繼續有效(閂是加法防禦,不是接管)。
2. **guard 層**:`sys.addaudithook` 攔 `open`(寫模式)與 `sqlite3.connect`,
   目標落在 production 前綴下就地 raise。env 層擋「忘了設」,guard 層擋
   「env 根本沒有把手」的硬編碼路徑(ACCOUNTS_DB / CLIENT_LOG /
   device-tokens…)與未來新增的路徑。audit hook 是行程級、每次 open 只多
   幾個字串比較,便宜到可以常開。

用法(機械式,每個 tests/test_*.py 第一個 import):

    import _isolation  # noqa: F401

注意:audit hook 裝上就拆不掉(CPython 設計如此),所以本檔只該被測試
import,絕不能被 bridge/production 程式 import。
"""
import os
import sys
import tempfile

# ── env 層:所有已知的 production 路徑把手,一次導到 tmp ────────────────
# 目錄名帶建立者 pid(bridge-test-isolation-<pid>-<rand>):清潔層的掃帚
# 據此判斷「主人還活著嗎」—— mtime 只記建立那一刻,整夜掛著的 QA
# roundtrip / 睡醒續跑的套件都超過 24h,光看 mtime 會把活人的地毯抽走
# (2026-12-08 對抗驗證)。
_TMP = tempfile.mkdtemp(prefix=f"bridge-test-isolation-{os.getpid()}-")

_ENV_TMP_DEFAULTS = {
    # bridge.py
    "POCKET_CANON_DB":        os.path.join(_TMP, "canonical.db"),
    "POCKET_ACCOUNTS_DB":     os.path.join(_TMP, "accounts.db"),
    "POCKET_KANBAN_DB":       os.path.join(_TMP, "kanban.db"),
    "POCKET_WEBHOOKS_DB":     os.path.join(_TMP, "webhooks.db"),
    "POCKET_MEDIA_DIR":       os.path.join(_TMP, "media-artifacts"),
    "POCKET_CX_PREVIEW_CACHE": os.path.join(_TMP, "cx-previews.json"),
    "POCKET_TUNNEL_URL_FILE": os.path.join(_TMP, "tunnel-url"),
    "PAIR_BOOT_CODE_FILE":    os.path.join(_TMP, "pair-boot-code"),
    "POCKET_ID_STATE_FILE":   os.path.join(_TMP, "pocket-id-enrollment.json"),
    # bridge.py 心跳 notices 的 24h dedup 檔(backup orphan 推播提醒)
    "POCKET_HB_NOTICE_STATE": os.path.join(_TMP, "heartbeat-notices.json"),
    # bridge.py 中繼隧道:grant.json 裡是 frp token(進隧道的鑰匙)、frpc.toml
    # 是活的設定、旗標檔決定隧道開不開 —— 三個都在 ~/.pocket/relay 底下,
    # 不導的話測試會改到真機的中繼狀態(落在 guard 層的 ~/.pocket 紅線內)。
    "POCKET_RELAY_DIR":       os.path.join(_TMP, "relay"),
    # agent_registry.py(2026-08-15 事故的那顆:import bridge 就建表)
    "POCKET_REGISTRY_DB":     os.path.join(_TMP, "agent-registry.db"),
    # harness/store.py
    "HARNESS_DB":             os.path.join(_TMP, "harness.db"),
    # cc_sdk.py
    "CC_SDK_STATE":           os.path.join(_TMP, "cc-sdk-sessions.json"),
    # agent_call.py / agent_context.py(共用同一份政策檔)
    "AGENT_CALL_POLICY":      os.path.join(_TMP, "agent-call-policy.json"),
    # codex_home.py
    "POCKET_CODEX_HOME":      os.path.join(_TMP, "codex-home"),
    # openclaw_provider.py
    "OPENCLAW_CONFIG_FILE":   os.path.join(_TMP, "openclaw.json"),
    # ── 推播憑證(2026-12-30 補)────────────────────────────────────────
    # 這兩個的 **預設值指向 ~/.pocket-release-secrets 的真憑證**,而測試從來
    # 沒把它們導開 —— 也就是說「這台開發機身上有沒有那把金鑰」會決定測試綠
    # 不綠。不是假設,是當天真的發生:把 FCM 服務帳號 JSON 放到預設路徑之後,
    # `test_apns_push_register` 與 `test_push_dependency_guard` 兩支當場轉紅
    # (它們斷言「沒配金鑰 → push_notify 短路 disabled」,而多了一家已配置的
    # FCM 之後就不該短路了)。測試紅的是環境,不是程式。
    #
    # 這與 gemini / openclaw 那幾顆完全同類:模組層常數 + 預設指 production。
    # 導在這裡,任何測試都不會意外吃到真憑證;要測「憑證就位」的檔案自己
    # 硬設 os.environ[...](setdefault 讓位給它),如 test_fcm_android_push。
    "APNS_KEY_PATH":          os.path.join(_TMP, "no-such-apns-key.p8"),
    "POCKET_FCM_SA_PATH":     os.path.join(_TMP, "no-such-fcm-sa.json"),
    # gemini_provider.py —— **漏在這張表外面**(2026-11-03 補)。
    # 它在 import 時就把這個 env 讀成模組常數(`_CONFIG_FILE`),所以
    # 「誰先 import 誰決定路徑」。原本只有
    # `test_agent_login_gemini_key.py` 在自己模組頂端設它 —— 只要有**任何**
    # 字母序更前面的測試檔先 import gemini_provider,那一檔的三條測試就會
    # 在全套裡紅而單獨跑是綠的(加 test_agent_auth_gemini.py 時當場踩到)。
    # 導在這裡,每個檔案都吃得到,不必各自處理。
    "GEMINI_CONFIG_FILE":     os.path.join(_TMP, "gemini.json"),
    "GEMINI_STATE_DIR":       os.path.join(_TMP, "gemini"),
    # grok_sdk.py(S6)—— 同 gemini 的教訓,一開始就導進表裡:
    # config/state 走 tmp;auth 檔也要導(logged_in() 不准讀開發機的
    # ~/.grok/auth.json,測試結果不能跟機器登入狀態綁在一起);binary 指到
    # tmp 下不存在的路徑 → grok_bin()="" → configured() False —— 測試機有
    # 沒有裝 grok 都一樣(要測「已安裝」的檔自己 monkeypatch grok_bin)。
    "GROK_CONFIG_FILE":       os.path.join(_TMP, "grok.json"),
    "GROK_STATE_DIR":         os.path.join(_TMP, "grok"),
    "GROK_AUTH_FILE":         os.path.join(_TMP, "grok-auth.json"),
    "GROK_WORKDIR":           os.path.join(_TMP, "grok", "workspace"),
    "POCKET_GROK_BIN":        os.path.join(_TMP, "no-grok-bin"),
    # opencode_sdk.py(S7)—— 同款:config/state/workspace 全走 tmp;
    # auth 檔導開(logged_in() 不准讀開發機的 ~/.local/share/opencode/
    # auth.json);binary 指到不存在的路徑 → configured() False,測試機裝沒裝
    # opencode 都一樣(要測「已安裝」的檔自己 monkeypatch opencode_bin)。
    "OPENCODE_CONFIG_FILE":   os.path.join(_TMP, "opencode.json"),
    "OPENCODE_STATE_DIR":     os.path.join(_TMP, "opencode"),
    "OPENCODE_AUTH_FILE":     os.path.join(_TMP, "opencode-auth.json"),
    "OPENCODE_WORKDIR":       os.path.join(_TMP, "opencode", "workspace"),
    "POCKET_OPENCODE_BIN":    os.path.join(_TMP, "no-opencode-bin"),
    # muse_sdk.py(S8)—— 同款:config/state/workspace 全走 tmp;auth 檔
    # 導開(auth_state() 不准讀開發機的 ~/.config/muse/auth.json);binary
    # 指到不存在的路徑 → configured() False,測試機裝沒裝 muse 都一樣
    # (要測「已安裝」的檔自己 monkeypatch muse_bin / 蓋 env)。
    "MUSE_CONFIG_FILE":       os.path.join(_TMP, "muse.json"),
    "MUSE_STATE_DIR":         os.path.join(_TMP, "muse"),
    "MUSE_AUTH_FILE":         os.path.join(_TMP, "muse-auth.json"),
    "MUSE_WORKDIR":           os.path.join(_TMP, "muse", "workspace"),
    "POCKET_MUSE_BIN":        os.path.join(_TMP, "no-muse-bin"),
    # studio_memory_mcp.py
    "STUDIO_MEMORY_HOME":     os.path.join(_TMP, "studio-memory-home"),
    # bridge.py HOME_ROOT:persona home 一律指到 tmp。不導的話,測試打到的
    # 端點會去讀 production 的 state.db(tool-error/harness 報告同步),把
    # 真機資料灌進測試 DB —— test_report_reader_api 的三個假紅就是這樣來的。
    "HERMES_HOME_ROOT":       os.path.join(_TMP, "hermes-home"),
    # bridge.py:ccsess 常駐名單(活的 production 檔,收編會改寫+備份)
    "CCSESS_CONF":            os.path.join(_TMP, "ccsess", "sessions.conf"),
    # bridge.py:codex daemon 自療(2026-09-19)。0 = 停用 —— 測試走到
    # managed-connect 失敗的路徑時,絕不能真的去 spawn
    # `codex app-server daemon start`(機器上有真 codex,會啟動真 daemon)。
    "CODEX_DAEMON_AUTOSTART_COOLDOWN_SECS": "0",
    # text_gen.py / usage_limits.py(S3+S4,2026-11-17)—— 同 gemini/grok 的
    # 教訓,一開始就進表:兩支都在 import 時把 env 讀成模組常數,不導的話
    # 測試會改到開發機真正的 ~/.pocket/{textgen,failover}.json(= 覆蓋掉
    # 使用者真的 API key 設定,而且落在 guard 層的 ~/.pocket 紅線內)。
    "POCKET_TEXTGEN_CONFIG_FILE":  os.path.join(_TMP, "textgen.json"),
    "POCKET_FAILOVER_CONFIG_FILE": os.path.join(_TMP, "failover.json"),
    # 回合摘要快取(bridge 寫、roster 讀)
    "POCKET_TURN_SUMMARY_CACHE":   os.path.join(_TMP, "turn-summaries.json"),
    # bridge.py guest 連結簽章密鑰(2026-11-29 補):沒把手前它寫死 ~/.pocket/
    # guest-link-secret,test_guest_interactive 只好改 HOME 自救 —— 單檔有效、
    # 全套裡 bridge 早被 import 就失效,而且 HOME 一改毒到後面所有檔。
    "POCKET_GUEST_SECRET_FILE":    os.path.join(_TMP, "guest-link-secret"),
    # bridge.py 候選網址推播基準 / tg_outbound.py 同步旗標檔(2026-11-29 補):
    # 兩支都是 import 時綁死的 ~/.pocket 檔,各自的測試檔原本靠「自己先設 env
    # + 模組層 assert」當安全閂 —— 全套裡 bridge/tg_outbound 幾乎一定被別檔
    # 先 import,閂就炸成 collection error。導進表裡,閂留著但不再誤炸。
    "POCKET_HOSTS_PUSH_STATE":     os.path.join(_TMP, "last-pushed-hosts.json"),
    "POCKET_TG_SYNC_FILE":         os.path.join(_TMP, "telegram-sync.json"),
    # 本機 Ollama lane:測試一律**關掉**。不關的話每個走到 text_gen 的測試
    # 都會真的去打 127.0.0.1:11434 —— 開發機有跑 Ollama 就變成「測試偷偷用
    # 了真模型」(慢、結果不可重現),沒跑就是每次白等一輪 connection
    # refused。要測本機 lane 的檔自己打開它 + mock ollama_text。
    "POCKET_TEXTGEN_LOCAL":        "0",
}
for _k, _v in _ENV_TMP_DEFAULTS.items():
    os.environ.setdefault(_k, _v)

# ⚠️ 這一個**硬蓋,不 setdefault** —— 其餘條目是「路徑導到 tmp」,導錯最多髒了
# 測試資料;這一個是「要不要把本機 8081 打到公網」。開發機若因為剛測過中繼而
# 留著 POCKET_RELAY_ENABLED=1,setdefault 會原封不動放行,測試行程就會真的
# 拉起隧道。安全開關不接受「繼承環境」這種語意。想測開著的路徑請 monkeypatch
# `bridge._relay_enabled`,不要靠 env。
os.environ["POCKET_RELAY_ENABLED"] = "0"

# ⚠️ production LaunchAgent 的 env 區塊不准繼承進測試行程(2026-12-22 補)。
# 這台開發機的常駐 shell 常常 export 著與 ai.studio.hermes-bridge plist 同一包
# env(真 BRIDGE_TOKEN、CC_NEW_SESSIONS_BACKEND=cc2、POCKET_TG_MIRROR_OUTBOUND=on
# …)。bridge 大多在 import 時就把這些讀成模組常數 —— 測試斷言的是「出廠
# 預設」,繼承下來就整片假紅(12-21 盤點的 30+ 檔紅,主根之一);更糟的是
# TELEGRAM_BOT_TOKEN 這類真密鑰會跟著進測試流量。名單照抄 plist 的
# EnvironmentVariables(除 PATH):要測「旗標開著」的檔自己 patch env。
for _k in (
    "ACP_RESILIENCE", "AGENT_CALL", "AGENT_CONTEXT", "AGENT_TEAM",
    "APPLE_ID_AUDIENCES", "APPLE_WEB_CLIENT_ID", "APPLE_WEB_KEY_ID",
    "APPLE_WEB_PRIVATE_KEY_PATH", "APPLE_WEB_PUBLIC_AUDIENCE",
    "APPLE_WEB_REDIRECT_URI", "APPLE_WEB_TEAM_ID",
    "CALENDAR_PROPOSALS", "CC_LIST_INCLUDES_CC2", "CC_NEW_SESSIONS_BACKEND",
    "CC_SDK_PROVIDER", "CC_TOKEN_STREAM", "HARNESS", "HARNESS_MODEL",
    "MEMORYD_URL", "OPENCLAW_RESILIENCE",
    "POCKET_AGENT_LOGIN_IN_APP", "POCKET_CC2_RC_HANDBACK_DELAY",
    "POCKET_CONSOLE_ENABLED", "POCKET_ENABLE_TOOL_ERROR_REPORTS",
    "POCKET_FILEBROWSER_ENABLED", "POCKET_GEMINI_BACKEND",
    "POCKET_ID_ENROLL_TOKEN", "POCKET_ID_URL", "POCKET_MEMORY_ENABLED",
    "POCKET_TELEGRAM_OWNER_ID", "POCKET_TG_MIRROR_OUTBOUND",
    "POCKET_TUNNEL_URL", "TELEGRAM_BOT_TOKEN", "WORKERS",
):
    os.environ.pop(_k, None)

# ⚠️ 這兩個也**硬蓋,不 setdefault**(2026-12-22 改):
# BRIDGE_TOKEN(2026-11-29 補)原本放在上面的 setdefault 表 —— bridge import
# 時綁死;沒設的話「誰先 import 誰拿到 CHANGE-ME」,後面測試檔的 setdefault
# 全部太晚,帶 test-unit-token 的請求一律 401。但 setdefault 擋不住**開發機
# shell 本來就 export 著真 BRIDGE_TOKEN** 的情境:繼承下來的真 token 會讓
# 全套測試的 test-unit-token 請求整片 401(2026-12-21 盤點的 30+ 檔紅就是
# 這樣來的),而且等於把 production 真 token 餵進測試流量。安全材料跟
# POCKET_RELAY_ENABLED 一樣,不接受「繼承環境」這種語意 —— 統一給測試行程
# 一把已知的假 token;要測「沒配 token」情境的檔自己 patch
# bridge.BRIDGE_TOKEN。
os.environ["BRIDGE_TOKEN"] = "test-unit-token"
# BRIDGE_TOKEN 啟動守門(技術債 1-2):production 啟動時 token 缺失/
# CHANGE-ME/太短會直接拒啟(sys.exit)。測試行程用的 test-unit-token
# 是刻意的假 token,走明示逃生口;要測守門本身的檔呼叫純函式
# `bridge._bridge_token_problem` / `_enforce_bridge_token`,不靠 env。
os.environ["BRIDGE_ALLOW_INSECURE_TOKEN"] = "1"

# 目錄型的路徑先建好:有程式把它當 cwd / 直接 listdir(codex spawn 拿
# HOME_ROOT 當工作目錄,目錄不存在 spawn 會 FileNotFoundError)。
for _d in ("hermes-home", "codex-home", "media-artifacts", "ccsess",
           "studio-memory-home"):
    os.makedirs(os.path.join(_TMP, _d), exist_ok=True)


# ── guard 層:production 前綴下的寫入/建 DB 連線,就地 raise ─────────────
class ProductionWriteBlocked(RuntimeError):
    """測試行程試圖寫 production 路徑 —— 這永遠是 bug,不是可以吞掉的錯。"""


# 紅線前綴(repo CLAUDE.md):~/.pocket、canonical/accounts(pocket-agent)、
# hermes-agent 的 persona home(state.db 只准讀)、真的 ~/.codex、
# ccsess 常駐名單目錄(spawn/secret/resume 都是活的)。
# 同時比對 expanduser 原字串與 realpath 兩種形態,symlink 繞不過去。
#
# 注意:在**本檔 import 當下**就展開 ~(此時 HOME 還是真的)並凍結成
# PRODUCTION_ROOTS —— 有些測試檔之後會把 os.environ["HOME"] 改到 tmp,
# 閂的紅線不能跟著漂(test_isolation_latch 也要用同一份錨點)。
PRODUCTION_ROOTS = {
    "pocket":             os.path.expanduser("~/.pocket"),
    "pocket_agent_share": os.path.expanduser("~/.local/share/pocket-agent"),
    "hermes_home":        os.path.expanduser("~/apps/hermes-agent/home"),
    "codex":              os.path.expanduser("~/.codex"),
    "ccsess":             os.path.expanduser("~/.config/ccsess"),
}
_FORBIDDEN = []
for _e in PRODUCTION_ROOTS.values():
    _FORBIDDEN.append(_e + os.sep)
    _r = os.path.realpath(_e)
    if _r != _e:
        _FORBIDDEN.append(_r + os.sep)
_FORBIDDEN = tuple(_FORBIDDEN)


def _forbidden_hit(path) -> str | None:
    """path 落在紅線前綴下就回擊中的絕對路徑;安全(或看不懂)回 None。"""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return None          # fd / None 等形態:不是路徑寫入,放行
    try:
        s = os.fsdecode(os.fspath(path))
    except Exception:  # noqa: BLE001 — 看不懂的路徑物件,guard 寧可放行也不能炸掉無辜 open
        return None
    if not s:
        return None
    a = os.path.abspath(os.path.expanduser(s))
    for pref in _FORBIDDEN:
        if a.startswith(pref) or a == pref[:-1]:
            return a
    # realpath 再比一次:防「tmp 裡的 symlink 指向 production」這種繞法
    ra = os.path.realpath(a)
    if ra != a:
        for pref in _FORBIDDEN:
            if ra.startswith(pref) or ra == pref[:-1]:
                return ra
    return None


# os.open 走 flags 不走 mode 字串:任何可能產生寫入/建檔的 flag 都算寫
_WRITE_FLAGS = (os.O_WRONLY | os.O_RDWR | os.O_CREAT
                | os.O_TRUNC | os.O_APPEND)


def _audit(event, args):
    if event == "open":
        # args = (path, mode, flags);io.open 給 mode 字串,os.open 給 flags
        path, mode = args[0], args[1]
        flags = args[2] if len(args) > 2 else 0
        if isinstance(mode, str):
            writing = any(c in mode for c in "wax+")
        else:
            writing = bool(flags & _WRITE_FLAGS)
        if not writing:
            return               # 唯讀放行:state.db 紅線本來就是「只准讀」
        hit = _forbidden_hit(path)
        if hit:
            raise ProductionWriteBlocked(
                f"測試試圖以寫模式開 production 路徑:{hit}"
                "(把它導到 tmp —— 見 tests/_isolation.py)")
    elif event == "sqlite3.connect":
        db = args[0] if args else None
        if not isinstance(db, (str, bytes, os.PathLike)):
            return
        s = os.fsdecode(os.fspath(db))
        if not s or s == ":memory:":
            return
        if s.startswith("file:"):
            if "mode=ro" in s:
                return           # 明確唯讀 URI:紅線允許(harness 讀法)
            s = s[5:].split("?", 1)[0]
            if s.startswith("//"):
                s = s[1:] if not s.startswith("///") else s[2:]
        # 非 ro 的 sqlite 連線一律當寫看待:光 connect+journal 就可能動到檔案,
        # 而 2026-08-15 事故正是「建構子 connect 就建表」。
        hit = _forbidden_hit(s)
        if hit:
            raise ProductionWriteBlocked(
                f"測試試圖對 production DB 開非唯讀 sqlite 連線:{hit}"
                "(導到 tmp,或明確用 file:...?mode=ro —— 見 tests/_isolation.py)")


sys.addaudithook(_audit)


# ── 清潔層(2026-12-08 補)────────────────────────────────────────────
# 每個測試檔 import 本檔都 mkdtemp 一次、從來不清 —— 12-07 盤點時 /tmp 下
# 累積 3,599 個 bridge-test-isolation-*(約 2.2G),是把碟塞滿的共犯之一
# (碟滿連鎖:媒體歸檔 sqlite 開不了、CX websocket 被 ENOSPC 打死)。兩件事:
#   1. atexit 收自己的 _TMP —— 測試行程正常結束就還地。
#   2. import 時掃同前綴、mtime 超過 24h 的殭屍目錄 —— 收被 SIGKILL /
#      crash 跳過 atexit 的前人。正在跑的測試不可能超過 24h,安全;
#      兩個行程同時掃到同一個目錄,靠 ignore_errors 容錯。
import atexit
import shutil
import time as _time

atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

_STALE_AFTER_SECS = 24 * 3600


def _owner_alive(name: str) -> bool:
    """目錄主人還活著嗎?新式目錄名帶建立者 pid,活著就不碰。

    mtime 不會因為「裡面的檔還在被寫」而更新 —— 24h 不是「沒人在用」的
    證據。pid 重用的方向是保守的:頂多多留一個殭屍目錄一陣子,不會把
    活人的 sqlite/設定檔從腳下抽走。舊式目錄名(沒 pid)回 False,退回
    mtime 規則 —— 它們本來就是 12-07 之前留下的殭屍。
    """
    parts = name.split("-")
    if len(parts) < 5 or not parts[3].isdigit():
        return False
    try:
        os.kill(int(parts[3]), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True              # EPERM 等 = 有這個行程(別人的);拿不準不刪
    return True


def _sweep_stale_isolation_dirs() -> None:
    root = tempfile.gettempdir()
    cutoff = _time.time() - _STALE_AFTER_SECS
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not name.startswith("bridge-test-isolation-"):
            continue
        p = os.path.join(root, name)
        if p == _TMP:
            continue
        if _owner_alive(name):
            continue             # 主人在線 —— 不管幾歲都不准掃
        try:
            stale = os.path.getmtime(p) < cutoff
        except OSError:
            continue             # 掃到一半被別的行程收走:不是錯
        if stale:
            shutil.rmtree(p, ignore_errors=True)


_sweep_stale_isolation_dirs()
