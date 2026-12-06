#!/usr/bin/env python3
from __future__ import annotations
"""pocket-pair — show a QR that pairs the Pocket phone app to THIS desktop.

Security model: the phone is a remote control; all agent auth (CC/Codex/Hermes)
and the bridge token live here on the desktop. This tool runs ON the desktop
(physical access), reads the bridge token straight from the LaunchAgent plist,
and renders a QR encoding:

    pocket://pair?scheme=https&host=<funnel-host>&token=<bridge-token>

The phone (設定 → 連線桌面 → 掃描 QR 配對) scans it, verifies the bridge
answers, and stores the connection. No pairing endpoint is exposed on the
network — the token never leaves this machine except inside the QR you scan.
"""
import os
import sys
import json
import plistlib
import tempfile
import subprocess
import urllib.parse
import urllib.request

PLIST = os.path.expanduser("~/Library/LaunchAgents/ai.studio.hermes-bridge.plist")
# Public surface (works on any network, no Tailscale on the phone) — typically a
# Cloudflare named tunnel kept alive by launchd. NOT a Tailscale Funnel hostname:
# Funnel has to be enabled on the tailnet and was found unreachable (2026-07-11).
#
# **No default.** This used to fall back to the maintainer's own tunnel hostname,
# which meant anyone running this script without the env var would mint a QR
# pointing at someone else's machine — and it published that hostname in a public
# repo. Set POCKET_FUNNEL_HOST (see README) instead.
HOST = os.environ.get("POCKET_FUNNEL_HOST", "")
SCHEME = os.environ.get("POCKET_FUNNEL_SCHEME", "https")
if not HOST:
    raise SystemExit(
        "POCKET_FUNNEL_HOST is not set — point it at your own public hostname\n"
        "(for example: POCKET_FUNNEL_HOST=pocket.example.com %s)" % sys.argv[0])
BRIDGE_PORT = int(os.environ.get("POCKET_BRIDGE_PORT", "8081"))


def _lan_host() -> str | None:
    """這台 Mac 的私網 IP(en0 優先)——在家同網段直連用,零繞路。"""
    for dev in ("en0", "en1"):
        try:
            out = subprocess.run(["ipconfig", "getifaddr", dev],
                                 capture_output=True, text=True, timeout=3)
            ip = out.stdout.strip()
            if ip:
                return ip
        except Exception:
            continue
    return None


def _tailscale_host() -> str | None:
    """Tailscale MagicDNS 名(私有 tailnet,外出但兩端都在 tailnet 時最短路)。
    與 Funnel host 相同就不重複列。"""
    for ts in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale", "tailscale"):
        try:
            out = subprocess.run([ts, "status", "--json"],
                                 capture_output=True, text=True, timeout=3)
            if out.returncode != 0:
                continue
            dns = (json.loads(out.stdout).get("Self") or {}).get("DNSName") or ""
            dns = dns.rstrip(".")
            if dns and dns != HOST:
                return dns
        except Exception:
            continue
    return None


def candidate_hosts() -> list:
    """QR payload v2:依優先序的連線候選(自動選路名單動態化的來源)。
    1) 在家私網直連 2) tailnet MagicDNS 3) 公網 Funnel(保底,恆在)。"""
    hosts = []
    lan = _lan_host()
    if lan:
        hosts.append("http://%s:%d" % (lan, BRIDGE_PORT))
    ts = _tailscale_host()
    if ts:
        hosts.append("https://%s" % ts)
    hosts.append("%s://%s" % (SCHEME, HOST))
    return hosts


def read_token() -> str:
    if os.environ.get("BRIDGE_TOKEN"):
        return os.environ["BRIDGE_TOKEN"]
    try:
        with open(PLIST, "rb") as f:
            data = plistlib.load(f)
        return (data.get("EnvironmentVariables") or {}).get("BRIDGE_TOKEN", "")
    except FileNotFoundError:
        return ""


def ensure_qrcode():
    try:
        import qrcode  # noqa: F401
        return
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "qrcode"], check=False)


def mint_code(token: str) -> str | None:
    """Ask the LOCAL bridge for a one-time pairing code (master token → code).
    Returns None if the bridge isn't reachable or lacks /pair/new."""
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8081/pair/new", method="POST",
            headers={"Authorization": "Bearer %s" % token},
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return (json.load(r) or {}).get("code")
    except Exception:
        return None


def main() -> int:
    token = read_token().strip()
    if not token or token.lower().startswith("change-me"):
        print("✗ 找不到有效的 BRIDGE_TOKEN(檢查 %s)。" % PLIST, file=sys.stderr)
        return 1

    # QR payload v2:`hosts=` 帶依優先序的候選清單(app 自動選路名單動態化
    # 的來源);v1 的 scheme/host 鍵保留 → 舊 app 掃 v2 QR 照樣可配對。
    hosts = candidate_hosts()
    hosts_q = urllib.parse.quote(",".join(hosts))

    # Prefer a one-time pairing code (the master token never leaves this Mac).
    code = mint_code(token)
    if code:
        payload = "pocket://pair?scheme=%s&host=%s&hosts=%s&code=%s" % (
            urllib.parse.quote(SCHEME), urllib.parse.quote(HOST), hosts_q,
            urllib.parse.quote(code))
        note = "一次性配對碼(10 分鐘有效),master token 不外流。"
    else:
        # 原本這裡會「降級」把 master token 直接編進 QR —— 等於把 shell 級的
        # 長效憑證寫進一張留在 /tmp 的 SVG,而且觸發條件是最常見的小毛病
        # (bridge 沒跑)。降級路徑永遠是最可能被走到的那條,所以這裡**不給
        # 降級**:拒絕出 QR,叫人先把 bridge 叫起來(技術債 1-3)。
        raise SystemExit(
            "✗ bridge 沒回應,拿不到一次性配對碼 —— 不出 QR。\n"
            "  master token 不會被編進 QR(那是 shell 級憑證)。\n"
            "  先確認服務活著:launchctl kickstart -k gui/$(id -u)/ai.studio.hermes-bridge\n"
            "  再跑一次本指令。")
    url = payload

    ensure_qrcode()
    import qrcode
    from qrcode.image.svg import SvgImage

    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)

    # 1) Terminal QR (scan straight from the terminal on a light background).
    print("\n  Pocket 配對 — 用手機掃描(設定 → 連線桌面 → 掃描 QR 配對)\n")
    qr.print_ascii(invert=True)

    # 2) Also open a crisp SVG in the browser/Preview — more reliable to scan.
    try:
        svg = qr.make_image(image_factory=SvgImage)
        path = os.path.join(tempfile.gettempdir(), "pocket-pair.svg")
        # 0600:這張圖編著一顆(短效但真實的)配對憑證,預設 umask 會讓同機
        # 其他使用者讀得到(技術債 1-3)。瀏覽器以同一使用者開啟,不受影響。
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            svg.save(fh)
        subprocess.run(["open", path], check=False)
        print("\n  (也已在瀏覽器開啟大張 QR:%s)" % path)
    except Exception:
        pass

    print("  %s" % note)
    print("  桌面 = 金庫+執行,手機 = 遙控。CC/Codex 登入都在桌面,手機零重登。")
    print("  連線候選(依優先序):")
    for h in hosts:
        print("    · %s" % h)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
