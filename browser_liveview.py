"""Agent 瀏覽器即時檢視(browser liveview)—— bridge 側的 CDP 旁聽層。

Hermes 以 CDP 駕駛 agent 的 Chrome(hermes_cli/browser_connect.py:
`--remote-debugging-port`,預設 9222,`user-data-dir=<hermes home>/chrome-debug`;
`config.yaml` 的 `browser.cdp_url` 可覆寫)。bridge **不碰 Hermes 內核**,
只從同一個 debug 端口旁聽同一顆 Chrome:

  - 列分頁:`GET {base}/json/list`(type == "page")
  - 幀流:分頁的 `webSocketDebuggerUrl` 上 `Page.startScreencast`(JPEG)
  - 輸入:`Input.dispatchMouseEvent` / `Input.insertText`

端點接線在 bridge.py(/app/v2/browser/*);這裡只放可獨立測的純邏輯與
CDP 連線封裝。契約:docs/APP_BRIDGE_CONTRACT.md §20(候選)。

接管(takeover)現況:使用者輸入會在這裡留下記號(takeover_mark),任何
**經過 bridge** 的 agent 瀏覽器操作都必須先過 guard_agent_op()(409 語意)。
但 2026-11-29 當下 Hermes 的 browser 工具是 Hermes 行程直連 CDP,不經
bridge —— 所以這道閘擋不住 Hermes 自己的操作,互斥只做到「觀看+提示」。
已知限制,寫在契約 §20;不准在這裡硬湊(例如從 bridge 去殺 Hermes 的
CDP 連線 —— 那是動別人的駕駛艙)。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time

DEFAULT_CDP_PORT = 9222

#: 與 hermes_cli.browser_connect 相同的雙棧探測:IPv4 被別的程式佔走時,
#: Chrome 可能只綁 [::1]。
_PROBE_HOSTS = ("127.0.0.1", "[::1]")

#: 接管記號的有效窗(秒):每次使用者輸入都續期。窗內 guard_agent_op 會擋。
TAKEOVER_WINDOW_S = float(os.environ.get("POCKET_BROWSER_TAKEOVER_WINDOW", "30"))

INPUT_TYPES = ("tap", "scroll", "type")

#: CDP 幀可以很大(JPEG base64);32MB 跟 bridge 其他 WS 上限一致地寬鬆。
_CDP_WS_MAX_SIZE = 32 * 1024 * 1024


class CDPUnreachable(RuntimeError):
    """CDP debug 端口/連線不可達(Chrome 沒開、沒開 debug port、設定錯)。"""

    def __init__(self, message: str, *, source: str = "", candidates: list[str] | None = None):
        super().__init__(message)
        self.source = source
        self.candidates = candidates or []


class CDPError(RuntimeError):
    """Chrome 收到指令但拒絕了(帶 method 與 Chrome 的 error message)。"""


class TakeoverActive(RuntimeError):
    """使用者接管中 —— 經 bridge 的 agent 瀏覽器操作應回 409。"""


# ── CDP base 解析 ────────────────────────────────────────────────────────────

def config_cdp_url(config_path: str) -> str:
    """從 Hermes 的 config.yaml 撈 `browser.cdp_url`,**不依賴 PyYAML**
    (bridge 的 production runtime 沒有 yaml;hermes config 是機器寫的
    固定縮排,行掃描就夠)。讀不到/沒設 → 空字串。"""
    try:
        with open(config_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    in_browser = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[:1].isspace():  # 頂層 key
            in_browser = stripped.split(":", 1)[0].strip() == "browser"
            continue
        if in_browser:
            m = re.match(r"\s{2}cdp_url:\s*(.*)$", line)
            if m:
                return m.group(1).strip().strip("'\"").strip()
    return ""


def _normalize_base(url: str) -> str:
    """cdp_url → `/json/list` 所在的 HTTP root。hermes 允許 ws:// 形式
    (甚至帶 /devtools/browser/<id> 路徑)—— discovery 端點永遠在 root,
    所以一律化約成 scheme://netloc。"""
    url = url.strip().rstrip("/")
    if url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    elif "://" not in url:
        url = "http://" + url
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return url


def cdp_base_candidates(home_root: str | None = None) -> tuple[list[str], str]:
    """回 (候選 base 列表, 來源)。優先序:env 覆寫 > hermes config >
    預設雙棧 9222 —— 與 Hermes 自己找 Chrome 的邏輯一致,才會看到同一顆。"""
    env = (os.environ.get("POCKET_BROWSER_CDP_URL") or "").strip()
    if env:
        return [_normalize_base(env)], "env"
    if home_root:
        cfg = config_cdp_url(os.path.join(home_root, "config.yaml"))
        if cfg:
            return [_normalize_base(cfg)], "config"
    return [f"http://{h}:{DEFAULT_CDP_PORT}" for h in _PROBE_HOSTS], "default"


def _page_rows(data) -> list[dict]:
    """`/json/list` 原始回應 → 可檢視分頁列。只收 type=page,排除
    devtools/extension 自家頁;缺 id 或 webSocketDebuggerUrl 的沒法接,略過
    (webSocketDebuggerUrl 缺=已有別的 debugger 掛著,常見是 Hermes 正開著
    inspector —— 這種分頁本來就接不進去,列了也是死按鈕)。"""
    out = []
    for t in data if isinstance(data, list) else []:
        if not isinstance(t, dict) or t.get("type") != "page":
            continue
        url = str(t.get("url") or "")
        if url.startswith(("devtools://", "chrome-extension://")):
            continue
        tid = str(t.get("id") or "")
        ws = str(t.get("webSocketDebuggerUrl") or "")
        if not tid or not ws:
            continue
        out.append({"id": tid, "title": str(t.get("title") or ""),
                    "url": url, "ws_url": ws})
    return out


async def _cdp_json(path: str, home_root: str | None = None,
                    timeout: float = 2.0) -> tuple[str, str, object]:
    """`GET {base}{path}` 逐候選試 → (base, source, payload)。所有候選都不可達
    → raise CDPUnreachable,錯誤訊息逐候選列明(「不可達」必須講得出是哪裡、
    為什麼,不准靜默)。

    `/json/list`(列分頁)與 `/json/version`(拿 browser 級 WS)共用同一套
    候選探測 —— 抄第二份的下場是兩邊的優先序慢慢發散。"""
    import httpx
    bases, source = cdp_base_candidates(home_root)
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=timeout) as client:
        for base in bases:
            try:
                r = await client.get(base + path)
                r.raise_for_status()
                payload = r.json()
            except Exception as e:  # noqa: BLE001 — 逐候選記錄,最後統一上報
                errors.append(f"{base}: {type(e).__name__}: {e}")
                continue
            return base, source, payload
    raise CDPUnreachable(
        "agent Chrome 的 CDP debug 端口不可達(Chrome 沒開或沒開 debug port):"
        + "; ".join(errors),
        source=source, candidates=bases)


async def fetch_pages(home_root: str | None = None,
                      timeout: float = 2.0) -> tuple[str, str, list[dict]]:
    """回 (base, source, pages)。CDP 不可達 → raise CDPUnreachable。"""
    base, source, data = await _cdp_json("/json/list", home_root, timeout)
    return base, source, _page_rows(data)


async def find_page(target_id: str, home_root: str | None = None,
                    timeout: float = 2.0) -> dict | None:
    """以 targetId 找分頁。CDP 不可達照樣 raise(呼叫端分得出 503 與 404)。"""
    _base, _source, pages = await fetch_pages(home_root, timeout=timeout)
    for p in pages:
        if p["id"] == target_id:
            return p
    return None


# ── 單一分頁的 CDP 連線 ──────────────────────────────────────────────────────

class CDPPage:
    """一條分頁級 CDP WebSocket。call() 送指令等回覆;事件進 bounded queue。

    `connect` 可注入(測試用假 server/假連線);預設 websockets.connect。
    連線收攤時 queue 會收到 None(毒丸),消費端以此醒來。
    """

    def __init__(self, ws_url: str, *, connect=None, event_queue_max: int = 256):
        self._ws_url = ws_url
        self._connect = connect
        self._ws = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._events: asyncio.Queue = asyncio.Queue(maxsize=event_queue_max)
        self._reader: asyncio.Task | None = None
        self._closed = False

    async def __aenter__(self) -> "CDPPage":
        await self.open()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def open(self) -> None:
        connect = self._connect
        if connect is None:
            import websockets
            connect = lambda url: websockets.connect(url, max_size=_CDP_WS_MAX_SIZE)  # noqa: E731
        try:
            self._ws = await connect(self._ws_url)
        except Exception as e:  # noqa: BLE001
            raise CDPUnreachable(f"分頁 CDP WebSocket 連不上:{type(e).__name__}: {e}") from e
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except Exception:  # noqa: BLE001 — 非 JSON 幀不該炸掉整條連線
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if mid is not None:
                    fut = self._pending.pop(mid, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                # 事件:佇列滿了丟最舊保最新 —— screencast 靠 ack 節流,事件
                # 堆積代表消費端慢/死,舊幀沒有保存價值。
                try:
                    self._events.put_nowait(msg)
                except asyncio.QueueFull:
                    with contextlib.suppress(asyncio.QueueEmpty):
                        self._events.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        self._events.put_nowait(msg)
        except Exception:  # noqa: BLE001 — 連線死掉的收攤路徑,下面統一通知
            pass
        finally:
            self._closed = True
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(CDPUnreachable("CDP 連線已關閉"))
            self._pending.clear()
            with contextlib.suppress(asyncio.QueueFull):
                self._events.put_nowait(None)  # 毒丸:叫醒事件消費端

    async def call(self, method: str, params: dict | None = None,
                   timeout: float = 10.0) -> dict:
        if self._ws is None or self._closed:
            raise CDPUnreachable("CDP 連線已關閉")
        mid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        payload: dict = {"id": mid, "method": method}
        if params:
            payload["params"] = params
        try:
            await self._ws.send(json.dumps(payload))
            msg = await asyncio.wait_for(fut, timeout)
        except CDPUnreachable:
            self._pending.pop(mid, None)
            raise
        except asyncio.TimeoutError:
            self._pending.pop(mid, None)
            raise CDPUnreachable(f"CDP {method} 逾時({timeout}s)")
        except Exception as e:  # noqa: BLE001
            self._pending.pop(mid, None)
            raise CDPUnreachable(f"CDP 送出失敗:{type(e).__name__}: {e}") from e
        err = msg.get("error")
        if err:
            raise CDPError(f"{method}: {(err or {}).get('message') or 'CDP error'}")
        return msg.get("result") or {}

    async def next_event(self) -> dict | None:
        """下一個 CDP 事件;None = 連線已收攤(毒丸)。"""
        if self._closed and self._events.empty():
            return None
        return await self._events.get()

    async def close(self) -> None:
        self._closed = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await self._reader


# ── screencast 轉發 ──────────────────────────────────────────────────────────

# 手機視窗模擬 —— 「為什麼看起來像遠端桌面」的真正答案
#
# 機主 2026-12-02 實測回報:「瀏覽的時候有點慢有點像是遠端操作桌面的感覺」。
# 真因不是幀流慢,是**遠端那顆 Chrome 用桌面寬度排版**:1200px 的桌面版面
# 壓進 390pt 的手機螢幕,字小到要放大平移 —— 那個「要對著一台別人的電腦
# 操作」的感覺就是這樣來的,不是延遲。
#
# `Emulation.setDeviceMetricsOverride` 讓遠端用手機寬度重新排版,頁面會直接
# 吐出 mobile 版面(provider 的登入頁尤其明顯:本來就有手機版)。順帶把幀
# 的像素量砍掉一大半 —— 390×844@2 的畫面遠小於 1200×1200。
#
# **只套在這條 debugger session 上**:override 綁在 CDP session,app 一斷線
# 自動還原,agent 自己開的分頁與 Hermes 的 browser 工具完全不受影響。這是
# 刻意的 —— 共用同一顆 Chrome,不能讓手機來看一眼就把 agent 的視窗改了。
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
             "Mobile/15E148 Safari/604.1")


async def apply_mobile_viewport(page: CDPPage, *, width: int, height: int,
                                scale: float = 2.0, user_agent: bool = True,
                                timeout: float = 10.0) -> list[str]:
    """把這條 CDP session 的視窗改成手機尺寸(+ 觸控 + 手機 UA)。

    失敗不致命:視窗模擬只是「好看好用」,拿不到就退回桌面版面繼續串流,
    使用者看得到畫面比看不到好。但**一定留痕** —— 靜默失敗會變成「為什麼
    有時候是手機版有時候不是」這種查不動的鬼故事。本模組刻意不帶 logger
    (bridge 才有),所以把「哪條沒套上」當回傳值交出去,由呼叫端記。
    """
    warnings: list[str] = []
    await page.call("Emulation.setDeviceMetricsOverride", {
        "width": int(width), "height": int(height),
        "deviceScaleFactor": float(scale), "mobile": True,
    }, timeout=timeout)
    # 觸控:沒有它,頁面走 hover/mouse 分支,手機版選單常常點不開。
    await page.call("Emulation.setTouchEmulationEnabled",
                    {"enabled": True, "maxTouchPoints": 1}, timeout=timeout)
    # 我們的 tap 是 Input.dispatchMouseEvent(§20.4 單一入口)。只聽 touch
    # 事件的頁面收不到 mouse —— 這條把 dispatch 出去的滑鼠事件轉成 touch。
    # 它是比較老的 CDP 指令,不保證每版 Chrome 都在:**失敗只退回滑鼠事件,
    # 不要連帶把已經套好的視窗尺寸一起放棄**(所以單獨 try,而且留痕)。
    try:
        await page.call("Emulation.setEmitTouchEventsForMouse",
                        {"enabled": True, "configuration": "mobile"},
                        timeout=timeout)
    except (CDPError, CDPUnreachable) as exc:
        warnings.append(f"emit_touch_for_mouse:{type(exc).__name__}")
    if user_agent:
        await page.call("Emulation.setUserAgentOverride",
                        {"userAgent": MOBILE_UA}, timeout=timeout)
    return warnings


async def _send_still_frame(page: CDPPage, send_json, seq: int, quality: int,
                            meta: dict) -> bool:
    """靜止補幀:螢幕不動時補送一張高畫質截圖,把壓糊的字補回來。

    為什麼需要:screencast 是**變動驅動**的,而且為了省頻寬 quality 壓得低
    (動態時這是對的,沒人在捲動中讀小字)。但使用者真正在讀的時候畫面是
    靜止的 —— 那一刻送的卻還是最後那張壓糊的動態幀。機主 2026-12-03:
    「字糊、看不清楚」。

    一段靜止期只補一張(送出後就解除待補),所以成本是固定的一張截圖,
    不是持續的高畫質串流。
    """
    try:
        res = await page.call("Page.captureScreenshot",
                              {"format": "jpeg", "quality": int(quality),
                               "captureBeyondViewport": False}, timeout=10)
    except CDPUnreachable:
        raise
    except CDPError:
        return False          # 這版 Chrome 不給截圖就算了,動態幀照送
    data = (res or {}).get("data") or ""
    if not data:
        return False
    await send_json({
        "type": "frame",
        "still": True,                       # app 可據此停用插值/位移補償
        "seq": seq,
        "data": data,
        "width": meta.get("deviceWidth"),
        "height": meta.get("deviceHeight"),
        "page_scale": meta.get("pageScaleFactor"),
        "offset_top": meta.get("offsetTop"),
        "ts": time.time(),
    })
    return True


async def run_screencast(page: CDPPage, send_json, *, quality: int = 60,
                         max_width: int = 1200, max_height: int = 1200,
                         every_nth: int = 1, still_after: float = 0.0,
                         still_quality: int = 92) -> int:
    """啟動 Page.startScreencast 並把每一幀轉成 app 信封送出,直到 CDP 連線
    收攤或 send_json 失敗(client 斷線)。回傳送出的幀數。

    乾淨收攤的保證在兩層:這裡 finally 盡力 Page.stopScreencast;呼叫端
    一定 close() 這條 CDPPage —— CDP 的 screencast 綁在 debugger session 上,
    連線一關 Chrome 必停,不存在殭屍訂閱。
    """
    await page.call("Page.startScreencast", {
        "format": "jpeg", "quality": quality,
        "maxWidth": max_width, "maxHeight": max_height,
        "everyNthFrame": every_nth,
    })
    seq = 0
    # 靜止補幀的待補旗標。一開始就是 True —— 連一張動態幀都沒來過的情況
    # (headed Chrome 被遮住時 Chrome 會停止合成、完全不送 screencastFrame)
    # 本來是整片黑,補幀至少讓畫面有東西。
    still_pending = still_after > 0
    last_meta: dict = {}
    try:
        while True:
            if still_after > 0 and still_pending:
                try:
                    msg = await asyncio.wait_for(page.next_event(), still_after)
                except (asyncio.TimeoutError, TimeoutError):
                    seq += 1
                    try:
                        sent = await _send_still_frame(page, send_json, seq,
                                                       still_quality, last_meta)
                    except CDPUnreachable:
                        break
                    if sent:
                        still_pending = False   # 這段靜止期補過了
                    else:
                        seq -= 1
                        still_pending = False   # 補不成就別一直試
                    continue
            else:
                msg = await page.next_event()
            if msg is None:
                break  # CDP 連線收攤
            if msg.get("method") != "Page.screencastFrame":
                continue
            params = msg.get("params") or {}
            sid = params.get("sessionId")
            # 先 ack 再轉發:ack 是 Chrome 繼續送幀的油門;轉發失敗由外層
            # 收攤,不該讓 Chrome 乾等。
            if sid is not None:
                try:
                    await page.call("Page.screencastFrameAck",
                                    {"sessionId": sid}, timeout=5)
                except (CDPError, CDPUnreachable):
                    break
            md = params.get("metadata") or {}
            last_meta = md
            still_pending = still_after > 0    # 動了 → 這段靜止期重新待補
            seq += 1
            await send_json({
                "type": "frame",
                "seq": seq,                          # bridge 側遞增序號
                "data": params.get("data") or "",    # base64 JPEG(CDP 原樣)
                "width": md.get("deviceWidth"),
                "height": md.get("deviceHeight"),
                "page_scale": md.get("pageScaleFactor"),
                "offset_top": md.get("offsetTop"),
                "ts": md.get("timestamp") or time.time(),
            })
    finally:
        # 盡力而為:連線還活著就禮貌地停;死了也沒關係 —— close() 兜底。
        with contextlib.suppress(Exception):
            await asyncio.shield(page.call("Page.stopScreencast", timeout=2))
    return seq


# ── 輸入轉譯 ─────────────────────────────────────────────────────────────────

def _coord(body: dict, key: str) -> float:
    try:
        v = float(body.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必須是數字")
    if not (0 <= v <= 100000):
        raise ValueError(f"{key} 超出範圍")
    return v


def _delta(body: dict, key: str) -> float:
    try:
        v = float(body.get(key, 0) or 0)
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必須是數字")
    return max(-100000.0, min(v, 100000.0))


def input_commands(body: dict) -> list[tuple[str, dict]]:
    """App 輸入 → CDP Input 指令序列。壞輸入 raise ValueError(→ 400)。

    座標一律是 **CSS 像素、相對 viewport** —— 與 screencast metadata 的
    deviceWidth/deviceHeight 同一座標系,app 端照幀上的比例換算即可。
    """
    kind = body.get("type")
    if kind == "tap":
        base = {"x": _coord(body, "x"), "y": _coord(body, "y"),
                "button": "left", "clickCount": 1}
        return [("Input.dispatchMouseEvent", {"type": "mousePressed", **base}),
                ("Input.dispatchMouseEvent", {"type": "mouseReleased", **base})]
    if kind == "scroll":
        dx, dy = _delta(body, "dx"), _delta(body, "dy")
        if dx == 0 and dy == 0:
            raise ValueError("scroll 需要非零 dx/dy")
        return [("Input.dispatchMouseEvent", {
            "type": "mouseWheel",
            "x": _coord(body, "x"), "y": _coord(body, "y"),
            "deltaX": dx, "deltaY": dy})]
    if kind == "type":
        text = body.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("type 需要非空 text")
        if len(text) > 4096:
            raise ValueError("text 超過 4096 字")
        return [("Input.insertText", {"text": text})]
    raise ValueError(f"未知輸入型別 {kind!r}(支援:{'/'.join(INPUT_TYPES)})")


async def apply_input(page: CDPPage, body: dict, *, timeout: float = 10.0) -> None:
    """把一則 app 輸入套到**已經開著的** CDP 連線上。

    為什麼要有這支:原本只有 `POST /app/v2/browser/{id}/input` 一條路,而那條
    路每次輸入都要**重新開一條到 Chrome 的 CDP WebSocket**(find_page → 新的
    CDPPage → 連上 → 送 → 關)。使用者的每一次點擊/捲動因此要吃:HTTP 連線
    + CDP 握手 + 指令來回 + 等下一張幀。機主 2026-12-03 實測的「反應慢、捲動
    一格一格跳」主要就是這一段。

    幀流那條 WS 本來就已經有一條開著的分頁級 CDP 連線 —— 輸入直接走它,
    省掉前兩段。這支只做「轉譯 + 送」,takeover 記號與審計留在呼叫端
    (bridge.py),兩個入口共用同一個記號/留痕路徑,不會有旁路。
    """
    for method, params in input_commands(body):
        await page.call(method, params, timeout=timeout)


# ── 分頁生命週期(新開 / 導航 / 關閉)─────────────────────────────────────────
#
# 為什麼要有這塊:只有「列既有分頁」的話,Pocket 只能等 agent 剛好開了頁才
# 有東西看。機主 2026-12-02 要的是「像現有的 SHELL 那樣新開或接續上一個」,
# 目的是**從手機完成只能在這台主機做的事** —— 首要用例是遠端授權登入各家
# provider。所以分頁要能自己開、自己打網址。
#
# 分層:`Target.*`(開/關)是 **browser 級**指令,必須走 /json/version 給的
# browser WS;`Page.*`(導航)是分頁級,走該分頁自己的 WS。發錯層 Chrome 會
# 回「'Target.createTarget' wasn't found」,很難從症狀看出是層搞錯了。

NAV_TYPES = ("navigate", "reload", "back", "forward")

_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")
_SAFE_SCHEME_PREFIXES = ("http://", "https://")


def normalize_target_url(raw) -> str:
    """位址欄輸入 → 可導航的 URL。不合法 raise ValueError(訊息直接給人看)。

    - 空的 → ``about:blank``(新開空白分頁)
    - 沒有 scheme → 補 ``https://``(使用者打 `example.com` 是常態)
    - 只放行 http/https 與 about:blank。擋掉的幾類都有具體理由:``file://``
      會把本機檔案系統端到手機上;``javascript:`` 是對當前頁的注入面;
      ``chrome://``/``devtools://``/``data:`` 是瀏覽器內部面(含設定頁與既有
      debugger 面),不該被遠端驅動。
    """
    url = str(raw or "").strip()
    if not url or url.lower() == "about:blank":
        return "about:blank"
    if not _URL_SCHEME_RE.match(url):
        url = "https://" + url
    if not url.lower().startswith(_SAFE_SCHEME_PREFIXES):
        raise ValueError(
            f"只接受 http/https 網址(收到 {url.split(':', 1)[0]}:)")
    return url


def navigation_request(body: dict) -> tuple[str, str]:
    """導航 body → (type, url)。url 只有 ``navigate`` 用得到,其餘回空字串。"""
    body = body if isinstance(body, dict) else {}
    kind = str(body.get("type") or "navigate").strip().lower()
    if kind not in NAV_TYPES:
        raise ValueError(
            f"不支援的導航動作:{kind}(可用:{', '.join(NAV_TYPES)})")
    if kind != "navigate":
        return kind, ""
    url = normalize_target_url(body.get("url"))
    if url == "about:blank":
        raise ValueError("navigate 要給網址")
    return kind, url


def url_host(url) -> str:
    """只取主機名 —— 日誌不准記完整網址:查詢字串裡常有一次性 token
    (OAuth 的 code/state 就是),那是這條路最可能洩的東西。"""
    from urllib.parse import urlsplit
    try:
        return urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


async def browser_ws_url(home_root: str | None = None,
                         timeout: float = 2.0) -> tuple[str, str]:
    """回 (browser 級 CDP WS url, base)。"""
    base, _source, data = await _cdp_json("/json/version", home_root, timeout)
    ws = str((data or {}).get("webSocketDebuggerUrl") or "") \
        if isinstance(data, dict) else ""
    if not ws:
        raise CDPUnreachable(
            f"{base}/json/version 沒有 webSocketDebuggerUrl —— 這個端口上的"
            "東西不是 Chrome 的 DevTools 面(機主 2026-12-02 踩到:日常 Chrome "
            "用預設側寫時會佔著 9222 但拒開 DevTools,/json/* 全 404)",
            source="version", candidates=[base])
    return ws, base


async def create_page(url="about:blank", home_root: str | None = None, *,
                      timeout: float = 4.0, connect=None) -> dict:
    """新開分頁 → 回 `/json/list` 裡**那一列真實的列**(含 ws_url)。

    回列表裡的列而不是自己拼一個:app 下一步要拿 ws_url 接幀流,拼出來的
    若與列表對不上(Chrome 版本差異),使用者得到的是一顆死按鈕。
    """
    target = normalize_target_url(url)
    ws_url, _base = await browser_ws_url(home_root, timeout)
    async with CDPPage(ws_url, connect=connect) as browser:
        result = await browser.call("Target.createTarget", {"url": target},
                                    timeout=timeout + 6)
    tid = str(result.get("targetId") or "")
    if not tid:
        raise CDPError("Target.createTarget 沒有回 targetId")
    _base2, _source, pages = await fetch_pages(home_root, timeout=timeout)
    for page in pages:
        if page["id"] == tid:
            return page
    # Chrome 已經建好、但 /json/list 還沒反映的極短競態。回最小列讓 app 拿到
    # id 去重試 —— ws_url 給空字串,**不假裝接得上**。
    return {"id": tid, "title": "", "url": target, "ws_url": ""}


async def close_page(target_id: str, home_root: str | None = None, *,
                     timeout: float = 4.0, connect=None) -> None:
    """關分頁。Chrome 說關不掉就 raise CDPError —— 「關了一個不存在的分頁」
    不准回成功,否則 app 的分頁清單會跟實際長期不一致。"""
    ws_url, _base = await browser_ws_url(home_root, timeout)
    async with CDPPage(ws_url, connect=connect) as browser:
        result = await browser.call("Target.closeTarget",
                                    {"targetId": target_id},
                                    timeout=timeout + 2)
    if result.get("success") is False:
        raise CDPError(f"Target.closeTarget 拒絕關閉 {target_id}")


async def history_go(page: CDPPage, delta: int, *, timeout: float = 10.0) -> bool:
    """上一頁/下一頁。CDP **沒有** goBack/goForward —— 要自己讀導航歷史再跳
    entry。回 False = 那個方向沒有歷史(app 顯示到底了,這不是錯誤)。"""
    hist = await page.call("Page.getNavigationHistory", timeout=timeout)
    entries = hist.get("entries") or []
    idx = int(hist.get("currentIndex") or 0) + delta
    if not (0 <= idx < len(entries)):
        return False
    await page.call("Page.navigateToHistoryEntry",
                    {"entryId": entries[idx].get("id")}, timeout=timeout)
    return True


# ── 接管(takeover)記號 ──────────────────────────────────────────────────────

_TAKEOVER: dict[str, float] = {}  # target_id -> monotonic 到期點(記憶體即可)


def takeover_mark(target_id: str, window_s: float | None = None) -> float:
    """使用者剛對這個分頁輸入 —— 續期接管窗。回傳 epoch 到期秒(給 app 顯示)。"""
    window = TAKEOVER_WINDOW_S if window_s is None else window_s
    _TAKEOVER[target_id] = time.monotonic() + window
    return time.time() + window


def takeover_active(target_id: str) -> bool:
    exp = _TAKEOVER.get(target_id)
    if exp is None:
        return False
    if time.monotonic() >= exp:
        _TAKEOVER.pop(target_id, None)
        return False
    return True


def takeover_release(target_id: str) -> None:
    _TAKEOVER.pop(target_id, None)


def guard_agent_op(target_id: str) -> None:
    """任何**經 bridge** 替 agent 操作瀏覽器的路徑,動手前先過這裡;
    使用者接管中 → raise TakeoverActive(呼叫端轉 409「使用者接管中」)。

    現況(2026-11-29)bridge 沒有這種路徑(Hermes 的 browser 工具是
    Hermes 行程直連 CDP,不經 bridge),所以這道閘先立在這裡等未來的
    呼叫端 —— 不是裝飾:它是「互斥做到哪一層」的接縫,契約 §20 有說明。
    """
    if takeover_active(target_id):
        raise TakeoverActive("使用者接管中:使用者正在這個分頁上操作,agent 的瀏覽器指令暫停")
