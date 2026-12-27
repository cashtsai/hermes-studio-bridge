#!/usr/bin/env bash
set -euo pipefail

# Install or upgrade the local Pocket bridge for the current macOS user.
# This script is intentionally per-user: tokens, LaunchAgents, Hermes homes, and
# OpenClaw config stay under the user's home directory and never reuse production
# Cloudflare tunnel or Telegram gateway state.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

log_step() {
  printf '==> %s\n' "$*" >&2
}

BRIDGE_LABEL="${POCKET_BRIDGE_LABEL:-com.pocketconnect.bridge}"
INSTALL_ROOT="${POCKET_BRIDGE_INSTALL_ROOT:-$HOME/Library/Application Support/PocketConnect/bridge/current}"
BRIDGE_VENV="${POCKET_BRIDGE_VENV:-$INSTALL_ROOT/venv}"
LAUNCH_AGENT="$HOME/Library/LaunchAgents/$BRIDGE_LABEL.plist"
# 埠號。**以前這個值在 plist 裡是寫死的 8081**,而桌面 app 的
# BridgeInstallLayout 一直都認 `POCKET_BRIDGE_PORT` —— 兩邊對不起來:
# 使用者或測試者改了埠,app 去探新埠(沒人聽),服務卻還是聽 8081。
# 2026-12-27 實際出事:想用隔離的埠測安裝流程,結果裝出來的服務照樣去搶
# production 正在用的 8081(production 已占用,測試服務就在那裡 crash-loop)。
# 改埠這件事本來就該能改,而「以為改了其實沒改」比不能改危險得多。
BRIDGE_PORT="${POCKET_BRIDGE_PORT:-8081}"
HERMES_HOME_ROOT="${HERMES_HOME_ROOT:-$HOME/apps/hermes-agent/home}"
OPENCLAW_CONFIG_FILE="${OPENCLAW_CONFIG_FILE:-$HOME/.pocket/openclaw.json}"
# Pocket ID(主機目錄服務)。**不是秘密**,只是服務位址 —— 真正的秘密
# (enroll token)不經過 plist:機主用 Apple 登入桌面端時,bridge 拿同一張
# identityToken 當場跟 pocket-id 換,見 bridge.py 的 _pocket_id_autoenroll。
# 以前這個 env 沒進 plist,所以出貨的 Mac 一律 enroll 不了 ——
# 使用者打開「遠端連線」只會看到「還沒接上 Pocket ID」然後卡死。
# 設成空字串即可整段關閉(bridge 那邊是 env 閘,沒值就完全靜默)。
POCKET_ID_URL="${POCKET_ID_URL-https://id.pocketone.app}"
PROVIDER_CHOICE="${POCKET_PROVIDER:-${POCKET_INSTALL_PROVIDER:-auto}}"
if [ -z "$PROVIDER_CHOICE" ] && [ "${POCKET_INSTALL_PROVIDERS:-0}" = "1" ]; then
  PROVIDER_CHOICE="auto"
fi
DEFAULT_PROVIDER="${POCKET_DEFAULT_PROVIDER:-hermes}"
INSTALL_HERMES="${POCKET_INSTALL_HERMES:-1}"
# OpenClaw 預設**不裝**(2026-10-21 從 1 改成 0)。
#
# 它原本預設會:下載一份 Node、npm 裝 openclaw、再寫一個**常駐 LaunchAgent**
# 把 gateway 掛起來。問題是**出貨版的 iOS app 根本沒有 OpenClaw 入口** ——
# 底欄第四顆是已隱藏的 Gemini,抽屜、儀表板、推播深連結都沒有路徑進去。
# 唯一到得了 OpenClaw session 列表的情況是「這台主機完全沒有 Hermes 人格」,
# 那時人格列會改標 OpenClaw —— 而這支腳本預設就會裝 Hermes,所以連那條窄路
# 都走不到。
#
# 結論:每個新使用者都被裝了一個下載量不小、而且**開機常駐**的背景服務,
# 換來零個看得到的功能。要用的人自己帶 POCKET_INSTALL_OPENCLAW=1。
# (已經設定過的機器不受影響:下面 install_openclaw_provider 一開始就會偵測
#  既有的 config 並跳過。)
INSTALL_OPENCLAW="${POCKET_INSTALL_OPENCLAW:-0}"
HERMES_REPO_URL="${HERMES_REPO_URL:-https://github.com/NousResearch/hermes-agent.git}"
HERMES_INSTALL_DIR="${HERMES_INSTALL_DIR:-$HOME/apps/hermes-agent}"
OPENCLAW_VERSION="${OPENCLAW_VERSION:-2026.7.1-2}"
OPENCLAW_NODE_VERSION="${OPENCLAW_NODE_VERSION:-24.18.0}"
OPENCLAW_INSTALL_DIR="${OPENCLAW_INSTALL_DIR:-$HOME/apps/openclaw-clean}"
OPENCLAW_GATEWAY_TOKEN="${OPENCLAW_GATEWAY_TOKEN:-openclaw-dev-pocket-7f3a}"
OPENCLAW_LABEL="${OPENCLAW_LABEL:-com.pocketconnect.openclaw}"
OPENCLAW_LAUNCH_AGENT="$HOME/Library/LaunchAgents/$OPENCLAW_LABEL.plist"

find_existing_hermes_bin() {
  for candidate in \
    "$HOME/apps/hermes-agent/runtime/venv/bin/hermes" \
    "$HOME/apps/hermes-agent/venv/bin/hermes" \
    "$HOME/.local/bin/hermes"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

detect_hermes_bin() {
  if find_existing_hermes_bin; then
    return 0
  fi
  printf '%s\n' "$HOME/apps/hermes-agent/venv/bin/hermes"
}

install_hermes_provider() {
  if [ "$INSTALL_HERMES" != "1" ]; then
    log_step "Hermes automatic install is disabled"
    return 0
  fi

  local existing_hermes
  existing_hermes="$(find_existing_hermes_bin || true)"
  if [ -n "$existing_hermes" ]; then
    HERMES_BIN="${HERMES_BIN:-$existing_hermes}"
    mkdir -p "$HERMES_HOME_ROOT" "$HERMES_HOME_ROOT/uploads"
    log_step "Using existing Hermes"
    echo "Hermes already installed: $existing_hermes"
    return 0
  fi

  mkdir -p "$(dirname "$HERMES_INSTALL_DIR")"
  if [ ! -d "$HERMES_INSTALL_DIR/.git" ]; then
    log_step "Downloading Hermes"
    git clone "$HERMES_REPO_URL" "$HERMES_INSTALL_DIR"
  fi

  # 只建 home 與 uploads,**不預先建任何 profiles/<名字>**。
  #
  # 2026-10-21:這裡原本會建 `profiles/fliper`、`profiles/xcash`、
  # `profiles/shuijing` —— 維護者自己的三個人格。而 bridge 的
  # `_personas_from_disk()` 是**直接拿目錄名當人格 id 與顯示名**的,所以每一個
  # 新使用者裝完、配對完、打開 app 的第一眼,看到的人格清單是三個陌生人的名字。
  #
  # 那不是設定問題,是我們把自己的東西寫進了給別人跑的安裝器。留下 `main`
  # 一個人格就好(`_personas_from_disk` 永遠會給它),要幾個人格、叫什麼名字,
  # 是使用者自己的事。
  log_step "Preparing Hermes home"
  mkdir -p "$HERMES_HOME_ROOT" "$HERMES_HOME_ROOT/uploads"

  if [ ! -x "$HERMES_INSTALL_DIR/venv/bin/hermes" ] && [ -x "$HERMES_INSTALL_DIR/setup-hermes.sh" ]; then
    log_step "Installing Hermes runtime"
    (
      cd "$HERMES_INSTALL_DIR"
      printf 'n\nn\n' | HERMES_HOME="$HERMES_HOME_ROOT" ./setup-hermes.sh
    )
  fi
}

install_node_for_openclaw() {
  local node_root="$HOME/apps/node-v$OPENCLAW_NODE_VERSION-darwin-arm64"
  if [ -x "$node_root/bin/node" ]; then
    log_step "Using existing Node runtime for OpenClaw"
    printf '%s\n' "$node_root"
    return 0
  fi

  log_step "Downloading Node runtime for OpenClaw"
  mkdir -p "$HOME/apps"
  local archive="$HOME/apps/node-v$OPENCLAW_NODE_VERSION-darwin-arm64.tar.xz"
  curl -fL "https://nodejs.org/dist/v$OPENCLAW_NODE_VERSION/node-v$OPENCLAW_NODE_VERSION-darwin-arm64.tar.xz" \
    -o "$archive"
  tar -xJf "$archive" -C "$HOME/apps"
  rm -f "$archive"
  printf '%s\n' "$node_root"
}

install_openclaw_provider() {
  if [ "$INSTALL_OPENCLAW" != "1" ]; then
    log_step "OpenClaw automatic install is disabled"
    return 0
  fi
  if [ -s "$OPENCLAW_CONFIG_FILE" ]; then
    log_step "Using existing OpenClaw configuration"
    echo "OpenClaw already configured: $OPENCLAW_CONFIG_FILE"
    return 0
  fi

  local node_root
  node_root="$(install_node_for_openclaw)"
  log_step "Installing OpenClaw"
  mkdir -p "$OPENCLAW_INSTALL_DIR/npm" "$OPENCLAW_INSTALL_DIR/home/state" "$(dirname "$OPENCLAW_CONFIG_FILE")"

  PATH="$node_root/bin:$PATH" npm install --prefix "$OPENCLAW_INSTALL_DIR/npm" "openclaw@$OPENCLAW_VERSION"
  PATH="$node_root/bin:$PATH" "$OPENCLAW_INSTALL_DIR/npm/node_modules/.bin/openclaw" --version

  if [ ! -f "$OPENCLAW_CONFIG_FILE" ]; then
    printf '{"base_url":"ws://127.0.0.1:19801","token":"%s"}\n' "$OPENCLAW_GATEWAY_TOKEN" \
      > "$OPENCLAW_CONFIG_FILE"
    chmod 600 "$OPENCLAW_CONFIG_FILE"
  fi

  cat > "$OPENCLAW_LAUNCH_AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$OPENCLAW_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$OPENCLAW_INSTALL_DIR/npm/node_modules/.bin/openclaw</string>
        <string>gateway</string>
        <string>run</string>
        <string>--port</string>
        <string>19801</string>
        <string>--bind</string>
        <string>loopback</string>
        <string>--auth</string>
        <string>token</string>
        <string>--allow-unconfigured</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$node_root/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>OPENCLAW_HOME</key>
        <string>$OPENCLAW_INSTALL_DIR/home</string>
        <key>OPENCLAW_STATE_DIR</key>
        <string>$OPENCLAW_INSTALL_DIR/home/state</string>
        <key>OPENCLAW_CONFIG_PATH</key>
        <string>$OPENCLAW_INSTALL_DIR/home/openclaw.json</string>
        <key>OPENCLAW_GATEWAY_TOKEN</key>
        <string>$OPENCLAW_GATEWAY_TOKEN</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$OPENCLAW_INSTALL_DIR/openclaw.out.log</string>
    <key>StandardErrorPath</key>
    <string>$OPENCLAW_INSTALL_DIR/openclaw.err.log</string>
</dict>
</plist>
PLIST

  chmod 600 "$OPENCLAW_LAUNCH_AGENT"
  plutil -lint "$OPENCLAW_LAUNCH_AGENT" >/dev/null
  log_step "Starting OpenClaw gateway"
  launchctl bootout "gui/$(id -u)/$OPENCLAW_LABEL" 2>/dev/null || true
  if launchctl bootstrap "gui/$(id -u)" "$OPENCLAW_LAUNCH_AGENT" 2>/dev/null; then
    launchctl kickstart -k "gui/$(id -u)/$OPENCLAW_LABEL" 2>/dev/null || true
  else
    echo "OpenClaw LaunchAgent was written but could not be bootstrapped from this context."
    echo "Run: launchctl bootstrap gui/$(id -u) \"$OPENCLAW_LAUNCH_AGENT\""
  fi
}

resolve_requested_provider() {
  case "$PROVIDER_CHOICE" in
    auto)
      if find_existing_hermes_bin >/dev/null 2>&1; then
        printf '%s\n' "hermes"
      elif [ -s "$OPENCLAW_CONFIG_FILE" ]; then
        printf '%s\n' "openclaw"
      else
        printf '%s\n' "$DEFAULT_PROVIDER"
      fi
      ;;
    hermes|openclaw|none|"")
      printf '%s\n' "${PROVIDER_CHOICE:-none}"
      ;;
    *)
      echo "Unsupported POCKET_PROVIDER=$PROVIDER_CHOICE (use auto, hermes, openclaw, or none)." >&2
      exit 2
      ;;
  esac
}

install_requested_provider() {
  REQUESTED_PROVIDER="$(resolve_requested_provider)"
  log_step "Selected provider: $REQUESTED_PROVIDER"
  case "$REQUESTED_PROVIDER" in
    hermes)
      install_hermes_provider
      ;;
    openclaw)
      install_openclaw_provider
      ;;
    none|"")
      log_step "Skipping AI provider automatic install"
      ;;
    *)
      echo "Unsupported resolved provider=$REQUESTED_PROVIDER (use auto, hermes, openclaw, or none)." >&2
      exit 2
      ;;
  esac
}

# bridge.py 需要 Python ≥3.10(127 處 PEP 604 型別語法)。macOS CLT 的
# /usr/bin/python3 是 3.9 —— 用它建 venv,import 當下就 SyntaxError,使用者
# 只看到「bridge 起不來」(2026-10-05 上線前盤查,乾淨 Mac 百分之百踩中)。
# 候選序與桌面 app 的 BridgeEnvironment 一致;POCKET_BRIDGE_PYTHON 可覆寫。
resolve_python() {
  for c in "${POCKET_BRIDGE_PYTHON:-}"            /opt/homebrew/bin/python3 /usr/local/bin/python3            "$HOME/.local/bin/python3" /usr/bin/python3; do
    [ -n "$c" ] && [ -x "$c" ] || continue
    if "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      printf '%s' "$c"; return 0
    fi
  done
  return 1
}

install_bridge_runtime() {
  log_step "Preparing Pocket bridge runtime"

  # ── 桌面端內附的執行環境(2026-12-27)────────────────────────────────────
  #
  # `POCKET_BRIDGE_PREBUILT_PYTHON=1` + `POCKET_BRIDGE_PYTHON=<直譯器>` 表示
  # 呼叫端(Pocket.app)已經備好一支 Python **而且依賴都預先裝好了**。
  # 這時候建 venv 與 pip install 都要跳過。
  #
  # 為什麼要有這條路:macOS 內建的 /usr/bin/python3 到 macOS 27.2.1 都還是
  # 3.9.6,低於 bridge 要的 3.10。在這之前,一台沒裝過 Homebrew/python.org
  # Python 的乾淨 Mac 跑這支腳本一定死在上面那個 exit 1,而使用者在 app 裡
  # 看到的只是「bridge error」—— 真正要他做的事(自己去裝 Python)完全沒傳達
  # 到。2026-12-27 有真實使用者卡在這裡。
  #
  # ⚠️ 不接受「只給路徑就相信」:下面會**實際 import 一遍**全部依賴。
  #    預裝漏一個套件的下場是服務起不來,而且錯誤會被吞在 launchd 的 log 裡。
  if [ "${POCKET_BRIDGE_PREBUILT_PYTHON:-0}" = "1" ] && [ -n "${POCKET_BRIDGE_PYTHON:-}" ]; then
    if [ ! -x "$POCKET_BRIDGE_PYTHON" ]; then
      echo "✗ POCKET_BRIDGE_PREBUILT_PYTHON=1 但 $POCKET_BRIDGE_PYTHON 不可執行" >&2
      exit 1
    fi
    if ! "$POCKET_BRIDGE_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)'; then
      echo "✗ 內附的 Python 版本低於 3.10" >&2
      exit 1
    fi
    missing="$("$POCKET_BRIDGE_PYTHON" - <<'PYCHK'
mods = ["fastapi", "uvicorn", "httpx", "h2", "jwt", "cryptography",
        "websockets", "multipart", "eval_type_backport", "qrcode"]
# truststore 刻意不在上面的硬性清單:它是軟依賴(bridge.py 缺它會回退
# urllib 預設信任鏈),已出貨的內附 Python 沒有它,加進去會把舊 DMG 判死。
bad = []
for m in mods:
    try:
        __import__(m)
    except Exception:
        bad.append(m)
print(",".join(bad))
PYCHK
)"
    if [ -n "$missing" ]; then
      echo "✗ 內附的 Python 缺依賴:$missing" >&2
      echo "  (打包端的 packaging/fetch_python_runtime.sh 要同步這份清單)" >&2
      exit 1
    fi
    if ! "$POCKET_BRIDGE_PYTHON" -c 'import truststore' >/dev/null 2>&1; then
      echo "▸ 提醒:內附的 Python 沒有 truststore —— HTTPS 被攔截(防毒/企業代理)的環境裡 Apple 登入會驗簽失敗(#97)。非致命,照常安裝。"
    fi
    BRIDGE_PY="$POCKET_BRIDGE_PYTHON"
    # 不建 venv —— 直接用這一支。**必須覆寫** BRIDGE_PYTHON:它在本函式被呼叫
    # 之前就已經被算成 venv 裡那支了(見該行註解),不覆寫的話 plist 會指向一個
    # 不存在的 venv,而腳本照樣 exit 0。
    if [ -z "${BRIDGE_PYTHON_FROM_CALLER:-}" ]; then
      BRIDGE_PYTHON="$POCKET_BRIDGE_PYTHON"
    fi
    echo "▸ 使用內附的 Python($("$POCKET_BRIDGE_PYTHON" -c 'import sys;print(sys.version.split()[0])'))—— 跳過 venv 與 pip"
    return 0
  fi

  BRIDGE_PY="$(resolve_python)" || {
    echo "✗ 找不到 Python 3.10 以上版本(系統內建的 3.9 跑不動 bridge)。" >&2
    echo "  安裝其一後重跑:  brew install python   或  https://www.python.org/downloads/macos/" >&2
    exit 1
  }
  if [ ! -x "$BRIDGE_VENV/bin/python" ]; then
    "$BRIDGE_PY" -m venv "$BRIDGE_VENV"
  else
    # 既有 venv 可能是舊 3.9 建的(踩雷後重跑的使用者)—— 驗一次,不合格就重建。
    if ! "$BRIDGE_VENV/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      echo "▸ 既有 venv 版本過舊,重建($BRIDGE_PY)"
      rm -rf "$BRIDGE_VENV"
      "$BRIDGE_PY" -m venv "$BRIDGE_VENV"
    fi
  fi
  "$BRIDGE_VENV/bin/python" -m pip install --upgrade pip >/dev/null
  # ⚠️ 這份清單與 requirements.txt 是同一組依賴的兩個抄本 —— 改一邊要改兩邊。
  # 2026-10-10 實害:requirements.txt 寫 httpx,這裡也寫 httpx,兩邊都漏了
  # `[http2]` extras。APNs 強制 HTTP/2,少了 h2 每一通推播都丟 ImportError 被
  # 吞掉 —— 機主那台 204 次嘗試 0 次送達,而且**每個照 DMG 裝桌面端的使用者
  # 都一樣壞**,因為 DMG 跑的就是這支腳本。
  "$BRIDGE_VENV/bin/python" -m pip install \
    fastapi uvicorn 'httpx[http2]' PyJWT cryptography websockets python-multipart eval_type_backport qrcode truststore >/dev/null
}

install_requested_provider

HERMES_BIN="${HERMES_BIN:-$(detect_hermes_bin)}"
# ⚠️ 這一行在 install_bridge_runtime() **之前**就算好了(函式在第 391 行才呼叫),
# 所以走內附執行環境那條路時,實際要用的直譯器是由該函式**事後覆寫**這個變數的。
# 不要在這裡試圖讀它算出來的值 —— 第一版就是這樣寫的,結果 plist 指向一個
# 根本沒被建立的 venv:腳本 exit 0、看起來一切正常,服務卻永遠起不來。
# 先記下「呼叫端有沒有自己指定」,再套預設 —— 順序顛倒的話這個旗標永遠是真。
BRIDGE_PYTHON_FROM_CALLER="${BRIDGE_PYTHON:-}"
BRIDGE_PYTHON="${BRIDGE_PYTHON:-$BRIDGE_VENV/bin/python}"
BRIDGE_TOKEN="${BRIDGE_TOKEN:-}"

read_existing_token() {
  if [ ! -f "$LAUNCH_AGENT" ]; then
    return 1
  fi
  /usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:BRIDGE_TOKEN" "$LAUNCH_AGENT" 2>/dev/null \
    | awk 'length($0) > 0 && $0 !~ /REPLACE_WITH_BRIDGE_TOKEN|CHANGE-ME/ { print; exit }'
}

if [ -z "$BRIDGE_TOKEN" ]; then
  BRIDGE_TOKEN="$(read_existing_token || true)"
fi
if [ -z "$BRIDGE_TOKEN" ]; then
  BRIDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi

mkdir -p "$INSTALL_ROOT" "$(dirname "$LAUNCH_AGENT")" "$HERMES_HOME_ROOT" "$(dirname "$OPENCLAW_CONFIG_FILE")"
CRASH_STATE_DIR="${POCKET_BRIDGE_CRASH_STATE_DIR:-$HOME/Library/Application Support/PocketConnect/bridge-state}"
mkdir -p "$CRASH_STATE_DIR"
# An explicit installer run is an operator-approved retry after a failed
# deployment. Clear only the supervisor circuit, never the bridge databases.
rm -f "$CRASH_STATE_DIR/crash-loop.hold" "$CRASH_STATE_DIR/failures"
log_step "Copying Pocket bridge"
rsync -a --delete \
  --exclude ".git" \
  --exclude "__pycache__" \
  --exclude "*.pyc" \
  --exclude "venv" \
  --exclude "bridge.out.log*" \
  --exclude "bridge.err.log*" \
  "$SOURCE_ROOT/" "$INSTALL_ROOT/"

install_bridge_runtime

log_step "Writing LaunchAgent"
cat > "$LAUNCH_AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$BRIDGE_LABEL</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$INSTALL_ROOT/deploy/bridge-supervisor.sh</string>
        <string>$BRIDGE_PYTHON</string>
        <string>-m</string>
        <string>uvicorn</string>
        <string>bridge:app</string>
        <string>--host</string>
        <string>0.0.0.0</string>
        <string>--port</string>
        <string>$BRIDGE_PORT</string>
    </array>

    <key>WorkingDirectory</key>
    <string>$INSTALL_ROOT</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$(dirname "$HERMES_BIN"):$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>BRIDGE_TOKEN</key>
        <string>$BRIDGE_TOKEN</string>
        <key>HERMES_BIN</key>
        <string>$HERMES_BIN</string>
        <key>HERMES_HOME_ROOT</key>
        <string>$HERMES_HOME_ROOT</string>
        <key>OPENCLAW_CONFIG_FILE</key>
        <string>$OPENCLAW_CONFIG_FILE</string>
        <key>POCKET_ID_URL</key>
        <string>$POCKET_ID_URL</string>
        <key>POCKET_CONSOLE_ENABLED</key>
        <string>${POCKET_CONSOLE_ENABLED:-1}</string>
        <key>POCKET_CONSOLE_ENTRY_MODE</key>
        <string>${POCKET_CONSOLE_ENTRY_MODE:-relay}</string>
        <!-- 安裝時選的 provider。bridge 的 _dashboard_active_provider() 讀這個
             (或 POCKET_PROVIDER)來決定儀表板顯示哪個 runtime 的人格。
             ⚠️ 以前**沒有**傳進來,所以 launchd 起的 bridge 永遠拿到 "auto" ——
             安裝精靈問了使用者要 Hermes 還是 OpenClaw,答案卻傳不到服務端。
             (這個洞躺在 feat/installer-env-config 分支上三個月沒合,
              2026-10-28 掃未合併分支時才挖出來。) -->
        <key>POCKET_ACTIVE_PROVIDER</key>
        <string>${REQUESTED_PROVIDER:-auto}</string>
        <key>POCKET_BRIDGE_CRASH_STATE_DIR</key>
        <string>$CRASH_STATE_DIR</string>
        <key>POCKET_BRIDGE_CRASH_LOG</key>
        <string>$CRASH_STATE_DIR/crash-loop.log</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>

    <key>StandardOutPath</key>
    <string>$INSTALL_ROOT/bridge.out.log</string>
    <key>StandardErrorPath</key>
    <string>$INSTALL_ROOT/bridge.err.log</string>
</dict>
</plist>
PLIST

chmod 600 "$LAUNCH_AGENT"
plutil -lint "$LAUNCH_AGENT" >/dev/null

launchctl bootout "gui/$(id -u)/$BRIDGE_LABEL" 2>/dev/null || true
log_step "Starting Pocket bridge"
if launchctl bootstrap "gui/$(id -u)" "$LAUNCH_AGENT" 2>/dev/null; then
  launchctl kickstart -k "gui/$(id -u)/$BRIDGE_LABEL" 2>/dev/null || true
else
  echo "LaunchAgent was written but could not be bootstrapped from this context."
  echo "Run: launchctl bootstrap gui/$(id -u) \"$LAUNCH_AGENT\""
fi

# ── Tailscale 對外曝光(免費層)────────────────────────────────────────────
#
# bridge 配對時**早就會**報出 `https://<machine>.<tailnet>.ts.net` 這個候選
# (見 bridge.py 的 `_pair_host_candidates`),app 也早就認得它
# (StudioConfig:「<…>.ts.net 配 http = 私網 Tailscale、配 https = 公網 Funnel」)。
# **但從來沒有任何地方去跑 `tailscale serve`** —— 所以那個候選對新機器是死的,
# 手機探測逾時後默默跳過。路徑設計好了卻沒人啟用,又一個「功能安靜地不存在」。
#
#   serve  = 只有**同一個 tailnet 內**連得到,但給真憑證的 HTTPS。對已經在
#            tailnet 的裝置**不增加任何曝光**(本來就打得到 :8081),只是把那
#            條路變成 app 認得的形狀 → **預設開**。
#   funnel = 同一個網址但**對整個公網開放**,這時只剩 BRIDGE_TOKEN 一道閘。
#            跟中繼開關同一個紀律:**必須明確指定才會開**。
#            (Tailscale 官方:所有方案含免費 Personal 都能用,但有不可調整、
#             數值未公開的頻寬上限,定位是輕量用途。)
#   off    = 完全不碰。
POCKET_TAILSCALE_EXPOSE="${POCKET_TAILSCALE_EXPOSE:-serve}"
BRIDGE_PORT_FOR_TS="${BRIDGE_PORT_FOR_TS:-$BRIDGE_PORT}"

ts_expose() {
  [ "$POCKET_TAILSCALE_EXPOSE" = "off" ] && return 0
  ts="$(command -v tailscale 2>/dev/null || true)"
  [ -n "$ts" ] || ts="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
  if [ ! -x "$ts" ]; then
    echo "  (沒裝 Tailscale,略過 —— 外網仍可走 Pocket 中繼或 cloudflared)"
    return 0
  fi
  if ! "$ts" status --json >/dev/null 2>&1; then
    echo "  (Tailscale 沒登入,略過。登入後重跑安裝器即可啟用)"
    return 0
  fi
  # --bg 寫進 tailscaled 設定並常駐,重開機自己回來。
  if out="$("$ts" "$POCKET_TAILSCALE_EXPOSE" --bg \
            "http://127.0.0.1:$BRIDGE_PORT_FOR_TS" 2>&1)"; then
    dns="$("$ts" status --json 2>/dev/null \
           | python3 -c 'import json,sys;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' \
             2>/dev/null)"
    echo "  Tailscale $POCKET_TAILSCALE_EXPOSE 已啟用${dns:+ → https://$dns}"
    return 0
  fi
  # funnel 第一次用通常是 tailnet ACL 少了 funnel nodeAttr,tailscale 會印一條
  # 核准連結。那不是失敗,是「要你去點一下」—— 原樣轉述,不要吞掉。
  echo "  ⚠️ Tailscale $POCKET_TAILSCALE_EXPOSE 沒啟用成功:"
  printf '%s\n' "$out" | sed 's/^/     /' | head -6
  echo "     (不影響其他連線路徑;處理完重跑安裝器即可)"
  return 0
}

log_step "Tailscale 對外曝光(${POCKET_TAILSCALE_EXPOSE})"
ts_expose

# 免登入的配對頁 —— 印出那條連結。
#
# `/pair/qr` 的門票是 boot code(`~/.pocket/pair-boot-code`,0600)。頁面在
# boot code 不對時的錯誤訊息寫著「請用**安裝器印出的完整連結**開啟本頁」,
# 但在此之前**沒有任何東西印過那條連結** —— bridge 是第一次用到才生成那個碼,
# 安裝當下檔案根本還不存在。於是這條路徑雖然做好了,實際上沒有人找得到。
#
# 它值得被看見:這是**唯一不需要 Apple 登入、也不需要 iCloud** 的配對方式。
# 桌面 app 那條要先登入才給 QR。
PAIR_BOOT_FILE="${PAIR_BOOT_CODE_FILE:-$HOME/.pocket/pair-boot-code}"
if [ ! -s "$PAIR_BOOT_FILE" ]; then
  mkdir -p "$(dirname "$PAIR_BOOT_FILE")"
  # 與 bridge 的 `_pair_boot_code()` 同一種碼(token_urlsafe(16))。它讀到既有
  # 檔案就沿用,所以這裡先寫等於替它預先生成,不會變成兩個碼。
  (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(16))' > "$PAIR_BOOT_FILE")
  chmod 600 "$PAIR_BOOT_FILE" 2>/dev/null || true
fi
PAIR_BOOT_CODE="$(tr -d '\n' < "$PAIR_BOOT_FILE" 2>/dev/null || true)"

log_step "Pocket bridge installed"
echo "Bridge installed: $INSTALL_ROOT"
echo "LaunchAgent: $LAUNCH_AGENT"
echo "Provider: $REQUESTED_PROVIDER"
echo "Health: http://127.0.0.1:$BRIDGE_PORT/health"
if [ -n "$PAIR_BOOT_CODE" ]; then
  echo
  echo "配對頁(在這台 Mac 上開,免登入、免 iCloud):"
  echo "  http://127.0.0.1:$BRIDGE_PORT/pair/qr?boot=$PAIR_BOOT_CODE"
  echo "  用手機的 Pocket 掃頁面上的 QR 就完成配對。"
  echo "  ⚠ 這條連結等同這台機器的配對權限,別貼到聊天室或截圖外流。"
  echo "    要換一組:刪掉 $PAIR_BOOT_FILE 再重啟服務。"
fi
