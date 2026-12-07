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
import atexit
import os
import shutil
import stat
import sys
import tempfile
import time

# ── 暫存目錄治理:自己收自己的屍體(2026-12-07 補)─────────────────────────
#
# 原本每個測試檔的行程 `mkdtemp` 一個目錄、**從不清理**。2026-12-07 在開發機
# 清出 **3,599 個、約 2.2 GB** —— 同一天這台機器被逼到只剩 118 MiB 可用,
# 媒體庫的清理因此整套死掉(碟滿 → sqlite 開不起來 → 清不了,見
# `deploy/media-archive-to-cashbox.py` 檔頭)。測試的垃圾不該參與把機器搞死。
#
# 兩段,**關鍵是第二段不准刪到正在跑的測試的目錄** —— 全套測試是多個行程
# (`scripts/run-tests.sh` 逐檔開一個 python,未來上 pytest-xdist 更是併發):
#
#   1. 本行程退場時收掉自己那一個(atexit)。
#   2. 開場掃一次**別人留下的孤兒**:目錄名帶上 pid,pid 還活著就跳過;
#      查不出來一律當活的(誤留一個空目錄 ≪ 刪掉正在跑的測試的家)。
#
# 想保留現場除錯:`BRIDGE_TEST_KEEP_TMP=1`(兩段都停)。
_TMP_PREFIX = "bridge-test-isolation-"
#: pid 已死的目錄仍加一道年齡護欄 —— 便宜的保險,防 pid 判讀錯誤。
_ORPHAN_GRACE_SECS = 300
#: 看不出 pid 的舊格式目錄(今天清掉那 3,599 個都是):只能靠年齡。
_LEGACY_STALE_SECS = 6 * 3600


def _pid_of(name: str):
    """從目錄名取出 pid;舊格式(沒有 pid)回 None。"""
    tail = name[len(_TMP_PREFIX):].split("-", 1)[0]
    return int(tail) if tail.isdigit() else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True      # 不是自己的行程 → 活著,而且更不該去碰它的目錄
    except OSError:
        return True      # 查不出來就當活的(見上面:寧可誤留)
    return True


def _sweep_stale(base=None, keep=None, now=None) -> list[str]:
    """清掉**別的行程**留下的隔離目錄;回傳實際刪掉的路徑。"""
    base = base or tempfile.gettempdir()
    now = time.time() if now is None else now
    removed: list[str] = []
    try:
        names = os.listdir(base)
    except OSError:
        return removed   # tmp 讀不到:掃地失敗不該讓整套測試開不起來
    keep_abs = os.path.abspath(keep) if keep else None
    for name in names:
        if not name.startswith(_TMP_PREFIX):
            continue
        path = os.path.join(base, name)
        if keep_abs and os.path.abspath(path) == keep_abs:
            continue     # 自己的家
        pid = _pid_of(name)
        if pid is not None and _pid_alive(pid):
            continue     # **正在跑的測試行程 —— 不准動**
        try:
            st = os.lstat(path)
        except OSError:
            continue     # 別的行程剛好也在掃,被它收走了
        if not stat.S_ISDIR(st.st_mode):
            continue     # 只收自己這款目錄;symlink 一律不跟
        grace = _ORPHAN_GRACE_SECS if pid is not None else _LEGACY_STALE_SECS
        if now - max(st.st_mtime, st.st_ctime) < grace:
            continue
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
    return removed


# ── env 層:所有已知的 production 路徑把手,一次導到 tmp ────────────────
# pid 進目錄名:掃地時才分得出「孤兒」與「正在跑」。
_TMP = tempfile.mkdtemp(prefix=f"{_TMP_PREFIX}{os.getpid()}-")
_OWNER_PID = os.getpid()


def _cleanup_own():
    # fork 出來的小孩退場時不准收爸爸的家(目前沒有測試會 fork,但這種
    # 「順手就幫你刪了」的錯誤事後極難查,先堵住)。
    if os.getpid() != _OWNER_PID:
        return
    shutil.rmtree(_TMP, ignore_errors=True)


if os.environ.get("BRIDGE_TEST_KEEP_TMP") != "1":
    atexit.register(_cleanup_own)
    _sweep_stale(keep=_TMP)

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
    # BRIDGE_TOKEN(2026-11-29 補):bridge import 時綁死;沒設的話「誰先
    # import 誰拿到 CHANGE-ME」,後面測試檔的 setdefault 全部太晚,帶
    # test-unit-token 的請求一律 401(cx_send_queue 先跑時 guest_links 就是
    # 這樣紅的)。統一給測試行程一把已知的 token;要測「沒配 token」情境的
    # 檔自己 patch bridge.BRIDGE_TOKEN。
    "BRIDGE_TOKEN":                "test-unit-token",
    # BRIDGE_TOKEN 啟動守門(技術債 1-2):production 啟動時 token 缺失/
    # CHANGE-ME/太短會直接拒啟(sys.exit)。測試行程用的 test-unit-token
    # 是刻意的假 token,走明示逃生口;要測守門本身的檔呼叫純函式
    # `bridge._bridge_token_problem` / `_enforce_bridge_token`,不靠 env。
    "BRIDGE_ALLOW_INSECURE_TOKEN": "1",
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
