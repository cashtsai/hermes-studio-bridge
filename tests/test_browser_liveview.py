"""Agent 瀏覽器即時檢視(/app/v2/browser/*,契約 §20)—— mock CDP 層測試。

四塊:
1. browser_liveview 純函式 —— base 解析優先序、config.yaml 行掃描、
   /json/list 過濾、輸入轉譯、takeover 記號生滅。
2. CDPPage + run_screencast 對本地假 CDP WS server —— 幀轉發、ack 油門、
   連線收攤(毒丸)。
3. bridge 接線(直呼 handler,照 test_terminal_utf8_chunking 的寫法)——
   sessions 的明確不可達回報、input 的轉譯與錯誤面、stream 的開收攤與
   **斷線後 CDP 連線必關(無殭屍)**。
4. 權限 —— owner token 面(壞 token 401 / WS 1008),capability 宣告。

真 Chrome 端到端不在這層假裝(契約 §20.5)。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="browser-lv-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_liveview as blv  # noqa: E402
import bridge  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

# 2026-12-03 退役之後,`_browser_liveview_enabled()` 的預設是 **關**。
# 底下第 2/3 塊(CDP 機制、bridge 接線)測的是「開著的時候要正確」,所以整個
# 模組明確把開關打開 —— 不靠預設值。預設值本身由 RetiredDefaultTest 單獨守。
_ENABLE = patch.dict(os.environ, {"POCKET_BROWSER_LIVEVIEW_ENABLED": "1"})


def setUpModule():
    _ENABLE.start()


def tearDownModule():
    _ENABLE.stop()


class _FakeReq:
    """最小 Request 替身(同 test_openclaw_provider 的寫法:讀
    bridge.BRIDGE_TOKEN 而不是 env,免得 import 順序讓兩者發散)。"""

    def __init__(self, token=None, body=None):
        tok = token if token is not None else bridge.BRIDGE_TOKEN
        self.headers = {"authorization": f"Bearer {tok}"}
        self.client = type("C", (), {"host": "127.0.0.1"})()
        self.query_params = {}
        self._body = json.dumps(body if body is not None else {}).encode()

    class _URL:
        path = "/test"
    url = _URL()

    async def json(self):
        return json.loads(self._body)

    async def body(self):
        return self._body


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ───────────────────────── 1. 純函式 ────────────────────────────────────────

class CdpBaseResolutionTest(unittest.TestCase):
    def test_env_override_wins_and_normalizes(self):
        with patch.dict(os.environ, {"POCKET_BROWSER_CDP_URL":
                                     "ws://127.0.0.1:9333/devtools/browser/abc"}):
            bases, source = blv.cdp_base_candidates(home_root=_TMP)
        self.assertEqual(source, "env")
        self.assertEqual(bases, ["http://127.0.0.1:9333"],
                         "ws://…/devtools/… 要化約成 /json/list 所在的 HTTP root")

    def test_config_cdp_url_line_scan(self):
        cfg = os.path.join(_TMP, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("terminal:\n  cdp_url: 'http://wrong:1'\n"
                    "browser:\n  engine: chrome\n  cdp_url: 'http://10.0.0.5:9222'\n"
                    "  camofox:\n    user_id: ''\n")
        self.assertEqual(blv.config_cdp_url(cfg), "http://10.0.0.5:9222",
                         "只認 browser 區塊的 cdp_url,不吃別的頂層 key 底下的")

    def test_config_empty_value_falls_back_to_default_probe(self):
        cfg_dir = tempfile.mkdtemp(prefix="blv-home-")
        with open(os.path.join(cfg_dir, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("browser:\n  cdp_url: ''\n")
        with patch.dict(os.environ, {"POCKET_BROWSER_CDP_URL": ""}):
            bases, source = blv.cdp_base_candidates(home_root=cfg_dir)
        self.assertEqual(source, "default")
        self.assertEqual(bases, ["http://127.0.0.1:9222", "http://[::1]:9222"],
                         "與 hermes_cli.browser_connect 同一套雙棧探測")

    def test_missing_config_file_is_not_an_error(self):
        self.assertEqual(blv.config_cdp_url(os.path.join(_TMP, "nope.yaml")), "")


class PageRowsTest(unittest.TestCase):
    def test_filters_non_viewable_targets(self):
        rows = blv._page_rows([
            {"type": "page", "id": "A", "title": "t", "url": "https://x",
             "webSocketDebuggerUrl": "ws://h/devtools/page/A"},
            {"type": "iframe", "id": "B", "url": "https://x",
             "webSocketDebuggerUrl": "ws://h/devtools/page/B"},
            {"type": "page", "id": "C", "url": "devtools://devtools/x",
             "webSocketDebuggerUrl": "ws://h/devtools/page/C"},
            {"type": "page", "id": "D", "url": "https://busy"},  # 無 ws → 接不進去
            "garbage",
        ])
        self.assertEqual([r["id"] for r in rows], ["A"])

    def test_non_list_payload_yields_empty(self):
        self.assertEqual(blv._page_rows({"not": "a list"}), [])


class InputCommandsTest(unittest.TestCase):
    def test_tap_is_press_then_release(self):
        cmds = blv.input_commands({"type": "tap", "x": 10, "y": 20.5})
        self.assertEqual([m for m, _ in cmds],
                         ["Input.dispatchMouseEvent", "Input.dispatchMouseEvent"])
        self.assertEqual(cmds[0][1]["type"], "mousePressed")
        self.assertEqual(cmds[1][1]["type"], "mouseReleased")
        for _, p in cmds:
            self.assertEqual((p["x"], p["y"], p["button"], p["clickCount"]),
                             (10.0, 20.5, "left", 1))

    def test_scroll_is_mouse_wheel(self):
        (method, p), = blv.input_commands(
            {"type": "scroll", "x": 1, "y": 2, "dx": 0, "dy": -120})
        self.assertEqual(method, "Input.dispatchMouseEvent")
        self.assertEqual(p["type"], "mouseWheel")
        self.assertEqual((p["deltaX"], p["deltaY"]), (0.0, -120.0))

    def test_type_is_insert_text(self):
        (method, p), = blv.input_commands({"type": "type", "text": "你好"})
        self.assertEqual((method, p), ("Input.insertText", {"text": "你好"}))

    def test_bad_inputs_raise_value_error(self):
        for body in ({"type": "drag"}, {"type": "tap", "x": "a", "y": 1},
                     {"type": "tap", "x": -5, "y": 1},
                     {"type": "scroll", "x": 1, "y": 1, "dx": 0, "dy": 0},
                     {"type": "type", "text": ""},
                     {"type": "type", "text": "x" * 4097}, {}):
            with self.assertRaises(ValueError, msg=body):
                blv.input_commands(body)


class TakeoverTest(unittest.TestCase):
    def tearDown(self):
        blv._TAKEOVER.clear()

    def test_mark_activates_and_expires(self):
        self.assertFalse(blv.takeover_active("T1"))
        until = blv.takeover_mark("T1", window_s=0.05)
        self.assertGreater(until, time.time())
        self.assertTrue(blv.takeover_active("T1"))
        blv.guard_agent_op("T2")  # 別的分頁不受影響
        with self.assertRaises(blv.TakeoverActive):
            blv.guard_agent_op("T1")
        time.sleep(0.06)
        self.assertFalse(blv.takeover_active("T1"))
        blv.guard_agent_op("T1")  # 過期後放行

    def test_release(self):
        blv.takeover_mark("T1", window_s=30)
        blv.takeover_release("T1")
        self.assertFalse(blv.takeover_active("T1"))


# ───────────────────── 2. 本地假 CDP WS server ──────────────────────────────

class FakeCDPServer:
    """最小 CDP 分頁端點:回每個指令 {"id","result":{}},startScreencast 後
    逐幀送出、**等 ack 才送下一幀**(Chrome 的真實油門行為),幀送完主動
    關連線。記錄收到的指令與連線是否已關(殭屍訂閱的判準)。"""

    def __init__(self, frames: int = 0, results: dict | None = None,
                 close_when_done: bool = True):
        self.frames = frames
        #: method → result。沒列的回 {}(原本的行為),所以舊測試不受影響。
        self.results = results or {}
        #: 幀送完要不要主動關連線。靜止補幀的測試需要連線**留著**。
        self.close_when_done = close_when_done
        self.commands: list[tuple[str, dict]] = []
        self.closed = asyncio.Event()
        #: 接過幾條連線 —— 「輸入有沒有每次都新開一條 CDP」的判準。
        self.connections = 0
        self.url = None
        self._server = None

    async def __aenter__(self):
        import websockets
        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/devtools/page/FAKE"
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _send_frame(self, ws, n):
        await ws.send(json.dumps({"method": "Page.screencastFrame", "params": {
            "data": "QUJD", "sessionId": n,
            "metadata": {"deviceWidth": 390, "deviceHeight": 844,
                         "pageScaleFactor": 1.0, "offsetTop": 0,
                         "timestamp": 1000.0 + n}}}))

    async def _handler(self, ws, path=None):
        sent = 0
        self.connections += 1
        try:
            async for raw in ws:
                msg = json.loads(raw)
                method = msg.get("method")
                self.commands.append((method, msg.get("params") or {}))
                await ws.send(json.dumps({
                    "id": msg["id"], "result": self.results.get(method, {})}))
                if method == "Page.startScreencast" and self.frames:
                    sent += 1
                    await self._send_frame(ws, sent)
                elif method == "Page.screencastFrameAck":
                    if sent < self.frames:
                        sent += 1
                        await self._send_frame(ws, sent)
                    elif self.close_when_done:
                        await ws.close()  # 幀送完 → server 端收攤
        except Exception:  # noqa: BLE001 — client 斷線就是測試情境之一
            pass
        finally:
            self.closed.set()

    def methods(self):
        return [m for m, _ in self.commands]


class ScreencastTest(unittest.IsolatedAsyncioTestCase):
    async def test_frames_forwarded_with_ack_throttle(self):
        """三幀全到=每一幀的 ack 都送了(server 不收 ack 不吐下一幀)。"""
        sent = []

        async def send_json(obj):
            sent.append(obj)

        async with FakeCDPServer(frames=3) as srv:
            async with blv.CDPPage(srv.url) as page:
                n = await blv.run_screencast(page, send_json, quality=42,
                                             max_width=640, max_height=480)
        self.assertEqual(n, 3)
        frames = [f for f in sent if f["type"] == "frame"]
        self.assertEqual([f["seq"] for f in frames], [1, 2, 3], "序號要遞增")
        self.assertEqual(frames[0]["data"], "QUJD")
        self.assertEqual((frames[0]["width"], frames[0]["height"]), (390, 844))
        self.assertEqual(frames[0]["ts"], 1001.0)
        self.assertEqual(srv.methods().count("Page.screencastFrameAck"), 3)
        start = dict(srv.commands)[("Page.startScreencast")]
        self.assertEqual((start["quality"], start["maxWidth"], start["maxHeight"]),
                         (42, 640, 480), "參數要原樣進 CDP")

    async def test_cdp_error_on_start_raises(self):
        """Chrome 拒絕 startScreencast(例:已被占用)要炸 CDPError,不准
        安靜地掛在那裡等幀。"""
        import websockets

        async def refuse(ws, path=None):
            async for raw in ws:
                msg = json.loads(raw)
                await ws.send(json.dumps(
                    {"id": msg["id"],
                     "error": {"message": "Screencast already started"}}))

        server = await websockets.serve(refuse, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            async with blv.CDPPage(f"ws://127.0.0.1:{port}/") as page:
                with self.assertRaises(blv.CDPError):
                    await blv.run_screencast(page, lambda o: None)
        finally:
            server.close()
            await server.wait_closed()

    async def test_connect_refused_is_cdp_unreachable(self):
        page = blv.CDPPage("ws://127.0.0.1:1/devtools/page/NOPE")
        with self.assertRaises(blv.CDPUnreachable):
            await page.open()


# ───────────────────── 3. bridge 接線 ───────────────────────────────────────

def _fake_page(url):
    return {"id": "TARGET1", "title": "測試頁", "url": "https://example.com",
            "ws_url": url}


class SessionsEndpointTest(unittest.TestCase):
    def tearDown(self):
        blv._TAKEOVER.clear()

    def test_ok_lists_pages_without_leaking_ws_url(self):
        async def fake_fetch(home_root=None, timeout=2.0):
            return ("http://127.0.0.1:9222", "default",
                    [_fake_page("ws://127.0.0.1:9/devtools/page/TARGET1")])
        with patch.object(blv, "fetch_pages", fake_fetch):
            out = _run(bridge.v2_browser_sessions(_FakeReq()))
        self.assertEqual(out["status"], "ok")
        row, = out["sessions"]
        self.assertEqual(row, {"id": "TARGET1", "title": "測試頁",
                               "url": "https://example.com", "takeover": False},
                         "ws_url 是內部把手,不准外漏")

    def test_takeover_flag_surfaces(self):
        blv.takeover_mark("TARGET1", window_s=30)

        async def fake_fetch(home_root=None, timeout=2.0):
            return ("http://127.0.0.1:9222", "default", [_fake_page("ws://x")])
        with patch.object(blv, "fetch_pages", fake_fetch):
            out = _run(bridge.v2_browser_sessions(_FakeReq()))
        self.assertTrue(out["sessions"][0]["takeover"])

    def test_unreachable_is_loud_not_empty(self):
        async def fake_fetch(home_root=None, timeout=2.0):
            raise blv.CDPUnreachable("http://127.0.0.1:9222: ConnectError: boom",
                                     source="default",
                                     candidates=["http://127.0.0.1:9222"])
        with patch.object(blv, "fetch_pages", fake_fetch):
            out = _run(bridge.v2_browser_sessions(_FakeReq()))
        self.assertEqual(out["status"], "cdp_unreachable",
                         "Chrome 沒開必須長得跟「沒分頁」不一樣")
        self.assertIn("boom", out["detail"])
        self.assertEqual(out["sessions"], [])
        self.assertEqual(out["cdp"]["candidates"], ["http://127.0.0.1:9222"])

    def test_disabled_is_403(self):
        with patch.dict(os.environ, {"POCKET_BROWSER_LIVEVIEW_ENABLED": "0"}):
            with self.assertRaises(HTTPException) as ctx:
                _run(bridge.v2_browser_sessions(_FakeReq()))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_bad_token_is_401(self):
        with self.assertRaises(HTTPException) as ctx:
            _run(bridge.v2_browser_sessions(_FakeReq(token="wrong-token")))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_capability_declared(self):
        caps = bridge._browser_liveview_capabilities()
        self.assertTrue(caps["enabled"])
        self.assertEqual(caps["stream"], "ws-jpeg")
        self.assertEqual(caps["input"], ["tap", "scroll", "type"])
        self.assertEqual(caps["takeover"], "advisory",
                         "互斥只到 bridge 層 —— 宣告不准吹成工具層互斥")


class InputEndpointTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        blv._TAKEOVER.clear()

    async def test_tap_translates_and_marks_takeover(self):
        async with FakeCDPServer() as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            with patch.object(blv, "find_page", fake_find):
                out = await bridge.v2_browser_input(
                    "TARGET1", _FakeReq(body={"type": "tap", "x": 5, "y": 6}))
        self.assertTrue(out["ok"])
        self.assertGreater(out["takeover_until"], time.time())
        self.assertEqual(srv.methods(),
                         ["Input.dispatchMouseEvent", "Input.dispatchMouseEvent"])
        self.assertEqual(srv.commands[0][1]["type"], "mousePressed")
        self.assertEqual(srv.commands[1][1]["type"], "mouseReleased")
        self.assertTrue(blv.takeover_active("TARGET1"),
                        "輸入後接管記號要亮(sessions 列的 takeover 靠它)")
        with self.assertRaises(blv.TakeoverActive):
            blv.guard_agent_op("TARGET1")

    async def test_type_and_scroll_translate(self):
        async with FakeCDPServer() as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            with patch.object(blv, "find_page", fake_find):
                await bridge.v2_browser_input(
                    "TARGET1", _FakeReq(body={"type": "type", "text": "哈囉"}))
                await bridge.v2_browser_input(
                    "TARGET1", _FakeReq(body={"type": "scroll", "x": 1, "y": 2,
                                              "dy": -300}))
        methods = srv.methods()
        self.assertIn("Input.insertText", methods)
        self.assertEqual(dict(srv.commands)["Input.insertText"], {"text": "哈囉"})
        wheel = [p for m, p in srv.commands if p.get("type") == "mouseWheel"]
        self.assertEqual(wheel[0]["deltaY"], -300.0)

    async def test_invalid_body_is_400(self):
        with self.assertRaises(HTTPException) as ctx:
            await bridge.v2_browser_input(
                "TARGET1", _FakeReq(body={"type": "drag"}))
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_unknown_target_is_404(self):
        async def fake_find(tid, home_root=None, timeout=2.0):
            return None
        with patch.object(blv, "find_page", fake_find):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_input(
                    "GONE", _FakeReq(body={"type": "tap", "x": 1, "y": 1}))
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_cdp_unreachable_is_503(self):
        async def fake_find(tid, home_root=None, timeout=2.0):
            raise blv.CDPUnreachable("boom")
        with patch.object(blv, "find_page", fake_find):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_input(
                    "TARGET1", _FakeReq(body={"type": "tap", "x": 1, "y": 1}))
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_page_ws_dead_is_503_and_no_takeover_leak(self):
        """find 得到但分頁 WS 連不上(剛被關掉的競態)→ 503,不是 500。"""
        async def fake_find(tid, home_root=None, timeout=2.0):
            return _fake_page("ws://127.0.0.1:1/devtools/page/DEAD")
        with patch.object(blv, "find_page", fake_find):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_input(
                    "TARGET1", _FakeReq(body={"type": "tap", "x": 1, "y": 1}))
        self.assertEqual(ctx.exception.status_code, 503)


class _StreamSocket:
    """最小 WebSocket 替身(照 test_terminal_utf8_chunking 的 Socket)。"""

    def __init__(self, token=None, disconnect_after_frames=None):
        self.headers = {"authorization":
                        f"Bearer {token if token is not None else bridge.BRIDGE_TOKEN}"}
        self.query_params = {}
        self.frames = []
        self.close_code = None
        self.accepted = False
        self.client_state = bridge.WebSocketState.CONNECTED
        self._disconnect_after = disconnect_after_frames

    async def accept(self):
        self.accepted = True

    async def send_text(self, raw):
        self.frames.append(json.loads(raw))

    async def receive_text(self):
        if self._disconnect_after is None:
            await asyncio.Future()  # client 永不說話,由 CDP 端收攤
        while len([f for f in self.frames if f["type"] == "frame"]) \
                < self._disconnect_after:
            await asyncio.sleep(0.005)
        raise WebSocketDisconnect(code=1001)

    async def close(self, code=1000, **kw):
        self.close_code = code
        self.client_state = bridge.WebSocketState.DISCONNECTED


class StreamEndpointTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        blv._TAKEOVER.clear()

    async def test_hello_frames_and_clean_end_when_cdp_closes(self):
        """CDP 端送完幀關連線 → client 收到 hello + 幀 + 明確的 error 收尾;
        假 server 的連線要被確實關掉(closed event)。"""
        async with FakeCDPServer(frames=2) as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            sock = _StreamSocket()
            with patch.object(blv, "find_page", fake_find):
                await bridge.v2_browser_stream(sock, "TARGET1")
            await asyncio.wait_for(srv.closed.wait(), 5)
        self.assertTrue(sock.accepted)
        self.assertEqual(sock.frames[0]["type"], "hello")
        self.assertEqual(sock.frames[0]["target"]["id"], "TARGET1")
        self.assertEqual(
            [f["seq"] for f in sock.frames if f["type"] == "frame"], [1, 2])
        tail = sock.frames[-1]
        self.assertEqual((tail["type"], tail["code"]),
                         ("error", "BROWSER_CDP_CLOSED"),
                         "CDP 收攤要明講,不准讓 app 猜")

    async def test_client_disconnect_closes_cdp_no_zombie(self):
        """app 斷線 → bridge 必須關 CDP 連線(screencast 綁 session,
        連線關=Chrome 停送)。假 server 的 closed event 就是殭屍判準。"""
        async with FakeCDPServer(frames=9999) as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            sock = _StreamSocket(disconnect_after_frames=2)
            with patch.object(blv, "find_page", fake_find):
                await asyncio.wait_for(
                    bridge.v2_browser_stream(sock, "TARGET1"), 10)
            await asyncio.wait_for(srv.closed.wait(), 5)
        self.assertGreaterEqual(
            len([f for f in sock.frames if f["type"] == "frame"]), 2)

    async def test_unknown_target_reports_before_close(self):
        async def fake_find(tid, home_root=None, timeout=2.0):
            return None
        sock = _StreamSocket()
        with patch.object(blv, "find_page", fake_find):
            await bridge.v2_browser_stream(sock, "GONE")
        err, = [f for f in sock.frames if f["type"] == "error"]
        self.assertEqual(err["code"], "BROWSER_TARGET_NOT_FOUND")

    async def test_cdp_unreachable_reports_before_close(self):
        async def fake_find(tid, home_root=None, timeout=2.0):
            raise blv.CDPUnreachable("chrome down")
        sock = _StreamSocket()
        with patch.object(blv, "find_page", fake_find):
            await bridge.v2_browser_stream(sock, "TARGET1")
        err, = [f for f in sock.frames if f["type"] == "error"]
        self.assertEqual(err["code"], "BROWSER_CDP_UNREACHABLE")

    async def test_bad_token_rejected_1008_before_accept(self):
        sock = _StreamSocket(token="wrong-token")
        await bridge.v2_browser_stream(sock, "TARGET1")
        self.assertFalse(sock.accepted, "拒絕要在 accept 前(同 terminal)")
        self.assertEqual(sock.close_code, 1008)

    async def test_disabled_rejected_1008(self):
        sock = _StreamSocket()
        with patch.dict(os.environ, {"POCKET_BROWSER_LIVEVIEW_ENABLED": "0"}):
            await bridge.v2_browser_stream(sock, "TARGET1")
        self.assertFalse(sock.accepted)
        self.assertEqual(sock.close_code, 1008)


# ──────────── 5. 分頁生命週期(新開 / 導航 / 關閉,2026-12-02)──────────────

class TargetUrlTest(unittest.TestCase):
    def test_blank_and_scheme_completion(self):
        self.assertEqual(blv.normalize_target_url(""), "about:blank")
        self.assertEqual(blv.normalize_target_url(None), "about:blank")
        self.assertEqual(blv.normalize_target_url("about:blank"), "about:blank")
        self.assertEqual(blv.normalize_target_url("example.com"),
                         "https://example.com",
                         "位址欄不打 scheme 是常態,補 https 不是 http")
        self.assertEqual(blv.normalize_target_url(" http://10.0.0.5:8081/x "),
                         "http://10.0.0.5:8081/x",
                         "owner 面:自己的區網/本機服務要連得上")

    def test_dangerous_schemes_rejected(self):
        for bad in ("file:///etc/passwd", "javascript:alert(1)",
                    "chrome://settings", "devtools://devtools/x",
                    "data:text/html,<b>x", "ftp://host/f"):
            with self.assertRaises(ValueError, msg=bad):
                blv.normalize_target_url(bad)


class NavigationRequestTest(unittest.TestCase):
    def test_defaults_to_navigate(self):
        self.assertEqual(blv.navigation_request({"url": "example.com"}),
                         ("navigate", "https://example.com"))

    def test_reload_and_history_need_no_url(self):
        for kind in ("reload", "back", "forward"):
            self.assertEqual(blv.navigation_request({"type": kind}), (kind, ""))

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            blv.navigation_request({"type": "teleport"})
        with self.assertRaises(ValueError):
            blv.navigation_request({"type": "navigate"})  # 沒給網址


class TabLifecycleCDPTest(unittest.IsolatedAsyncioTestCase):
    async def test_create_page_returns_the_real_list_row(self):
        """回的必須是 /json/list 裡那一列 —— app 要拿 ws_url 接幀流。"""
        async with FakeCDPServer(results={"Target.createTarget":
                                          {"targetId": "NEW1"}}) as srv:
            async def fake_ws(home_root=None, timeout=2.0):
                return srv.url, "http://127.0.0.1:9333"

            async def fake_fetch(home_root=None, timeout=2.0):
                return ("http://127.0.0.1:9333", "config",
                        [{"id": "NEW1", "title": "登入", "url": "https://x/",
                          "ws_url": "ws://127.0.0.1:9/devtools/page/NEW1"}])
            with patch.object(blv, "browser_ws_url", fake_ws), \
                 patch.object(blv, "fetch_pages", fake_fetch):
                row = await blv.create_page("x.test", home_root=_TMP)
        self.assertEqual(row["id"], "NEW1")
        self.assertTrue(row["ws_url"], "ws_url 要是列表裡的真值,不是自己拼的")
        self.assertEqual(dict(srv.commands)["Target.createTarget"],
                         {"url": "https://x.test"})

    async def test_create_page_race_returns_unready_row(self):
        """Chrome 建好了但 /json/list 還沒反映:回最小列,ws_url 留空
        ——**不准假裝接得上**。"""
        async with FakeCDPServer(results={"Target.createTarget":
                                          {"targetId": "NEW2"}}) as srv:
            async def fake_ws(home_root=None, timeout=2.0):
                return srv.url, "http://127.0.0.1:9333"

            async def fake_fetch(home_root=None, timeout=2.0):
                return ("http://127.0.0.1:9333", "config", [])
            with patch.object(blv, "browser_ws_url", fake_ws), \
                 patch.object(blv, "fetch_pages", fake_fetch):
                row = await blv.create_page("https://y.test", home_root=_TMP)
        self.assertEqual(row["id"], "NEW2")
        self.assertEqual(row["ws_url"], "")

    async def test_create_page_without_target_id_raises(self):
        async with FakeCDPServer() as srv:   # createTarget 回 {} → 沒有 targetId
            async def fake_ws(home_root=None, timeout=2.0):
                return srv.url, "http://127.0.0.1:9333"
            with patch.object(blv, "browser_ws_url", fake_ws):
                with self.assertRaises(blv.CDPError):
                    await blv.create_page("https://z.test", home_root=_TMP)

    async def test_close_page_refusal_raises(self):
        async with FakeCDPServer(results={"Target.closeTarget":
                                          {"success": False}}) as srv:
            async def fake_ws(home_root=None, timeout=2.0):
                return srv.url, "http://127.0.0.1:9333"
            with patch.object(blv, "browser_ws_url", fake_ws):
                with self.assertRaises(blv.CDPError):
                    await blv.close_page("GONE", home_root=_TMP)

    async def test_history_go_stops_at_the_edge(self):
        hist = {"currentIndex": 0,
                "entries": [{"id": 1, "url": "a"}, {"id": 2, "url": "b"}]}
        async with FakeCDPServer(results={"Page.getNavigationHistory": hist}) as srv:
            async with blv.CDPPage(srv.url) as cdp:
                self.assertFalse(await blv.history_go(cdp, -1),
                                 "已經在第一筆 → 回 False,這是狀態不是錯誤")
                self.assertTrue(await blv.history_go(cdp, +1))
        self.assertEqual(dict(srv.commands)["Page.navigateToHistoryEntry"],
                         {"entryId": 2})


class TabEndpointTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        blv._TAKEOVER.clear()

    async def test_new_marks_takeover_and_hides_ws_url(self):
        async def fake_create(url="about:blank", home_root=None, **kw):
            return {"id": "NEW1", "title": "登入頁", "url": url,
                    "ws_url": "ws://127.0.0.1:9/devtools/page/NEW1"}
        with patch.object(blv, "create_page", fake_create):
            out = await bridge.v2_browser_new(
                _FakeReq(body={"url": "accounts.example.com"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["session"],
                         {"id": "NEW1", "title": "登入頁",
                          "url": "https://accounts.example.com",
                          "ready": True, "takeover": True},
                         "ws_url 是內部把手,不准外漏")
        self.assertTrue(blv.takeover_active("NEW1"),
                        "使用者開的分頁,agent 不該立刻接手")

    async def test_new_rejects_dangerous_url_with_400(self):
        with self.assertRaises(HTTPException) as ctx:
            await bridge.v2_browser_new(_FakeReq(body={"url": "file:///etc/passwd"}))
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_new_cdp_unreachable_is_503(self):
        async def boom(url="about:blank", home_root=None, **kw):
            raise blv.CDPUnreachable("Chrome 沒開")
        with patch.object(blv, "create_page", boom):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_new(_FakeReq(body={}))
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_navigate_sends_page_navigate_and_marks_takeover(self):
        async with FakeCDPServer() as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            with patch.object(blv, "find_page", fake_find):
                out = await bridge.v2_browser_navigate(
                    "TARGET1", _FakeReq(body={"url": "example.com/login"}))
        self.assertEqual((out["type"], out["moved"]), ("navigate", True))
        self.assertEqual(dict(srv.commands)["Page.navigate"],
                         {"url": "https://example.com/login"})
        self.assertTrue(blv.takeover_active("TARGET1"))

    async def test_navigate_back_at_edge_reports_not_moved(self):
        hist = {"currentIndex": 0, "entries": [{"id": 7, "url": "a"}]}
        async with FakeCDPServer(results={"Page.getNavigationHistory": hist}) as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            with patch.object(blv, "find_page", fake_find):
                out = await bridge.v2_browser_navigate(
                    "TARGET1", _FakeReq(body={"type": "back"}))
        self.assertTrue(out["ok"])
        self.assertFalse(out["moved"], "走到底是狀態,不是 4xx")

    async def test_navigate_bad_type_is_400(self):
        with self.assertRaises(HTTPException) as ctx:
            await bridge.v2_browser_navigate(
                "TARGET1", _FakeReq(body={"type": "teleport"}))
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_navigate_busy_target_is_409(self):
        """webSocketDebuggerUrl 空=已有別的 debugger 掛著,要講清楚不是 404。"""
        async def fake_find(tid, home_root=None, timeout=2.0):
            return {"id": "TARGET1", "title": "", "url": "about:blank",
                    "ws_url": ""}
        with patch.object(blv, "find_page", fake_find):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_navigate(
                    "TARGET1", _FakeReq(body={"type": "reload"}))
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_close_unknown_target_is_404_not_success(self):
        async def fake_find(tid, home_root=None, timeout=2.0):
            return None
        with patch.object(blv, "find_page", fake_find):
            with self.assertRaises(HTTPException) as ctx:
                await bridge.v2_browser_close("GONE", _FakeReq())
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_close_releases_takeover(self):
        blv.takeover_mark("TARGET1")

        async def fake_find(tid, home_root=None, timeout=2.0):
            return _fake_page("ws://127.0.0.1:9/devtools/page/TARGET1")

        async def fake_close(tid, home_root=None, **kw):
            return None
        with patch.object(blv, "find_page", fake_find), \
             patch.object(blv, "close_page", fake_close):
            out = await bridge.v2_browser_close("TARGET1", _FakeReq())
        self.assertTrue(out["ok"])
        self.assertFalse(blv.takeover_active("TARGET1"),
                         "分頁都關了,記號不該留著擋 agent")

    async def test_capability_declares_tabs(self):
        caps = bridge._browser_liveview_capabilities()
        self.assertEqual(caps["tabs"]["navigate"], list(blv.NAV_TYPES))
        self.assertTrue(caps["tabs"]["create"] and caps["tabs"]["close"])
        self.assertEqual(caps["tabs"]["schemes"], ["http", "https"])


class UrlHostTest(unittest.TestCase):
    def test_only_host_survives(self):
        self.assertEqual(
            blv.url_host("https://accounts.example.com/o/oauth2?code=SECRET"),
            "accounts.example.com",
            "日誌只能記主機名 —— 查詢字串裡是 OAuth code/state")
        self.assertEqual(blv.url_host("about:blank"), "")
        self.assertEqual(blv.url_host(None), "")


# ── 手機視窗模擬(「為什麼像遠端操作桌面」的解法) ─────────────────────────

class MobileViewportTest(unittest.IsolatedAsyncioTestCase):
    async def test_override_issues_metrics_touch_and_ua(self):
        async with FakeCDPServer() as srv:
            async with blv.CDPPage(srv.url) as page:
                await blv.apply_mobile_viewport(page, width=390, height=844, scale=3)
        cmds = dict(srv.commands)
        self.assertIn("Emulation.setDeviceMetricsOverride", cmds)
        metrics = cmds["Emulation.setDeviceMetricsOverride"]
        self.assertEqual((metrics["width"], metrics["height"]), (390, 844))
        self.assertEqual(metrics["deviceScaleFactor"], 3.0)
        self.assertTrue(metrics["mobile"], "mobile=False 的話頁面還是排桌面版")
        # 觸控:沒有它,頁面走 hover/mouse 分支,手機版選單常常點不開。
        self.assertTrue(cmds["Emulation.setTouchEmulationEnabled"]["enabled"])
        self.assertIn("iPhone", cmds["Emulation.setUserAgentOverride"]["userAgent"])

    async def test_stream_applies_override_only_when_asked(self):
        """`?mobile=1` 才套。**不給就不碰遠端視窗** —— 同一顆 Chrome 是
        agent 在用的,手機來看一眼不該把 agent 的版面改掉。"""
        async def fake_find(tid, home_root=None, timeout=2.0):
            return _fake_page(srv.url)

        async with FakeCDPServer(frames=1) as srv:
            sock = _StreamSocket()
            with patch.object(blv, "find_page", fake_find):
                await bridge.v2_browser_stream(sock, "TARGET1")
            await asyncio.wait_for(srv.closed.wait(), 5)
            self.assertNotIn("Emulation.setDeviceMetricsOverride", srv.methods())

        async with FakeCDPServer(frames=1) as srv:
            sock = _StreamSocket()
            sock.query_params = {"mobile": "1", "vw": "402", "vh": "874",
                                 "dpr": "3", "max_width": "1206", "quality": "55"}
            with patch.object(blv, "find_page", fake_find):
                await bridge.v2_browser_stream(sock, "TARGET1")
            await asyncio.wait_for(srv.closed.wait(), 5)
            cmds = dict(srv.commands)
            self.assertEqual((cmds["Emulation.setDeviceMetricsOverride"]["width"],
                              cmds["Emulation.setDeviceMetricsOverride"]["height"]),
                             (402, 874))
            # 幀參數也要一路帶到 CDP:照實際要畫的大小要,不白拿 1200px 再縮。
            self.assertEqual(cmds["Page.startScreencast"]["maxWidth"], 1206)
            self.assertEqual(cmds["Page.startScreencast"]["quality"], 55)

    async def test_override_failure_does_not_kill_the_stream(self):
        """視窗模擬失敗只是版面醜,不該讓整條串流死掉 —— 但要留痕。"""
        async def boom(*a, **kw):
            raise blv.CDPError("nope")

        async def fake_find(tid, home_root=None, timeout=2.0):
            return _fake_page(srv.url)

        async with FakeCDPServer(frames=2) as srv:
            sock = _StreamSocket()
            sock.query_params = {"mobile": "1"}
            with patch.object(blv, "find_page", fake_find), \
                 patch.object(blv, "apply_mobile_viewport", boom):
                await bridge.v2_browser_stream(sock, "TARGET1")
            await asyncio.wait_for(srv.closed.wait(), 5)
        self.assertEqual([f["seq"] for f in sock.frames if f["type"] == "frame"],
                         [1, 2], "套不上視窗也要照樣有畫面")

    def test_capability_declares_viewport(self):
        caps = bridge._browser_liveview_capabilities()
        self.assertTrue(caps["viewport"]["mobile"])
        self.assertEqual(caps["viewport"]["params"], ["vw", "vh", "dpr"])

    async def test_mouse_to_touch_conversion_requested(self):
        """我們的 tap 是 dispatchMouseEvent;只聽 touch 的頁面收不到滑鼠,
        所以要請 Chrome 把滑鼠事件轉成 touch。"""
        async with FakeCDPServer() as srv:
            async with blv.CDPPage(srv.url) as page:
                warns = await blv.apply_mobile_viewport(page, width=390, height=844)
        self.assertEqual(warns, [])
        self.assertIn("Emulation.setEmitTouchEventsForMouse", srv.methods())

# ─────────────────────────────────────────────────────────────────────────────
# 低延遲輸入 + 靜止補幀(2026-12-03)
#
# 機主實測 build 251 後的回報:「反應慢,要等一下才動」「捲動不順,一格一格
# 跳」「字糊、看不清楚」。前兩項的 bridge 側原因是**每一次輸入都新開一條到
# Chrome 的 CDP 連線**(POST /input 的形狀);第三項是動態幀的 JPEG 品質。
# 下面這些測試釘的就是這兩件事的修法,以及「單一入口」沒有因此被繞過。
# ─────────────────────────────────────────────────────────────────────────────


class _ScriptedSocket(_StreamSocket):
    """會主動說話的 client:outbox 逐則餵進 receive_text,餵完就斷線。"""

    def __init__(self, outbox, token=None):
        super().__init__(token=token)
        self._outbox = list(outbox)

    async def receive_text(self):
        if self._outbox:
            return json.dumps(self._outbox.pop(0))
        raise WebSocketDisconnect(code=1001)

    def typed(self, kind):
        return [f for f in self.frames if f.get("type") == kind]


class StreamInputChannelTest(unittest.IsolatedAsyncioTestCase):
    """輸入走幀流那條 WS。"""

    def tearDown(self):
        blv._TAKEOVER.clear()

    async def _run(self, outbox, srv):
        async def fake_find(tid, home_root=None, timeout=2.0):
            return _fake_page(srv.url)
        sock = _ScriptedSocket(outbox)
        with patch.object(blv, "find_page", fake_find):
            await bridge.v2_browser_stream(sock, "TARGET1")
        return sock

    async def test_tap_over_ws_reuses_the_stream_connection(self):
        """核心:輸入不該再開第二條 CDP 連線 —— 那一段握手就是「要等一下」。"""
        async with FakeCDPServer(close_when_done=False) as srv:
            sock = await self._run(
                [{"type": "input", "id": 7,
                  "input": {"type": "tap", "x": 12, "y": 34}}], srv)
        taps = [p for m, p in srv.commands if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in taps],
                         ["mousePressed", "mouseReleased"])
        self.assertEqual((taps[0]["x"], taps[0]["y"]), (12.0, 34.0))
        self.assertEqual(srv.connections, 1, "輸入不准新開 CDP 連線")
        acks = sock.typed("input_ack")
        self.assertEqual([a["id"] for a in acks], [7])
        self.assertGreater(acks[0]["takeover_until"], time.time())
        self.assertTrue(blv.takeover_active("TARGET1"))

    async def test_unwrapped_input_message_also_works(self):
        """{"type":"scroll",...} 不包一層也要收 —— app 端少一層包裝。"""
        async with FakeCDPServer(close_when_done=False) as srv:
            sock = await self._run(
                [{"type": "scroll", "id": 1, "x": 5, "y": 5, "dy": -120}], srv)
        wheels = [p for m, p in srv.commands
                  if m == "Input.dispatchMouseEvent"
                  and p.get("type") == "mouseWheel"]
        self.assertEqual(len(wheels), 1)
        self.assertEqual(wheels[0]["deltaY"], -120.0)
        self.assertEqual(len(sock.typed("input_ack")), 1)

    async def test_bad_input_reports_but_keeps_the_stream_alive(self):
        """一個打錯的手勢不該把整個畫面關掉。"""
        async with FakeCDPServer(close_when_done=False) as srv:
            sock = await self._run([
                {"type": "input", "id": 1, "input": {"type": "tap"}},     # 缺 x/y
                {"type": "input", "id": 2,
                 "input": {"type": "tap", "x": 1, "y": 2}},               # 好的
            ], srv)
        errs = sock.typed("input_error")
        self.assertEqual([e["id"] for e in errs], [1])
        self.assertEqual(errs[0]["code"], "BROWSER_INPUT_INVALID")
        self.assertEqual([a["id"] for a in sock.typed("input_ack")], [2])

    async def test_bad_json_is_reported_not_fatal(self):
        class Sock(_StreamSocket):
            def __init__(self):
                super().__init__()
                self._left = ["{不是 json", json.dumps(
                    {"type": "input", "id": 9,
                     "input": {"type": "tap", "x": 1, "y": 1}})]

            async def receive_text(self):
                if self._left:
                    return self._left.pop(0)
                raise WebSocketDisconnect(code=1001)

        async with FakeCDPServer(close_when_done=False) as srv:
            async def fake_find(tid, home_root=None, timeout=2.0):
                return _fake_page(srv.url)
            sock = Sock()
            with patch.object(blv, "find_page", fake_find):
                await bridge.v2_browser_stream(sock, "TARGET1")
        codes = [f.get("code") for f in sock.frames
                 if f.get("type") == "input_error"]
        self.assertEqual(codes, ["BROWSER_INPUT_BAD_JSON"])
        self.assertTrue([f for f in sock.frames
                         if f.get("type") == "input_ack"])

    async def test_ping_gets_pong(self):
        async with FakeCDPServer(close_when_done=False) as srv:
            sock = await self._run([{"type": "ping"}], srv)
        self.assertEqual(len(sock.typed("pong")), 1)

    async def test_ws_input_still_goes_through_the_single_entry_point(self):
        """§20.4 的單一入口保證搬到了 `_browser_input_dispatch`:
        WS 這條路也必須留下 browser_input 審計,而且標記 via=ws。"""
        events = []
        async with FakeCDPServer(close_when_done=False) as srv:
            with patch.object(bridge, "_log_event",
                              lambda name, **kw: events.append((name, kw))):
                await self._run([{"type": "input", "id": 1,
                                  "input": {"type": "tap", "x": 1, "y": 1}}],
                                srv)
        inputs = [kw for name, kw in events if name == "browser_input"]
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0]["via"], "ws")
        self.assertEqual(inputs[0]["kind"], "tap")
        self.assertNotIn("x", inputs[0])      # 座標不准進日誌

    async def test_invalid_input_does_not_mark_takeover(self):
        """打錯字不該把 agent 擋在門外 30 秒。"""
        async with FakeCDPServer(close_when_done=False) as srv:
            await self._run([{"type": "input", "id": 1,
                              "input": {"type": "tap"}}], srv)
        self.assertFalse(blv.takeover_active("TARGET1"))


class StillFrameTest(unittest.IsolatedAsyncioTestCase):
    """靜止補幀:螢幕不動就補一張高畫質截圖(治「字糊」)。"""

    async def _cast(self, srv, **kw):
        sent = []

        async def send_json(obj):
            sent.append(obj)

        page = blv.CDPPage(srv.url)
        await page.open()
        task = asyncio.create_task(blv.run_screencast(page, send_json, **kw))
        return sent, page, task

    async def _stop(self, page, task):
        await page.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 2)

    async def test_still_frame_after_idle_and_only_one_per_quiet_period(self):
        async with FakeCDPServer(frames=1, close_when_done=False,
                                 results={"Page.captureScreenshot":
                                          {"data": "U1RJTEw="}}) as srv:
            sent, page, task = await self._cast(srv, still_after=0.05,
                                                still_quality=88)
            try:
                for _ in range(200):                 # 等補幀出現
                    if any(f.get("still") for f in sent):
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.25)            # 再等好幾個靜止週期
            finally:
                await self._stop(page, task)
        stills = [f for f in sent if f.get("still")]
        self.assertEqual(len(stills), 1, "一段靜止期只准補一張")
        self.assertEqual(stills[0]["data"], "U1RJTEw=")
        self.assertEqual(stills[0]["width"], 390)    # 沿用最後一張動態幀的尺寸
        shots = [p for m, p in srv.commands if m == "Page.captureScreenshot"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["quality"], 88)

    async def test_off_by_default(self):
        """不開就完全不截圖 —— 舊 app 的行為一個位元都不變。"""
        async with FakeCDPServer(frames=1, close_when_done=False) as srv:
            sent, page, task = await self._cast(srv)
            try:
                await asyncio.sleep(0.2)
            finally:
                await self._stop(page, task)
        self.assertEqual([m for m, _ in srv.commands
                          if m == "Page.captureScreenshot"], [])
        self.assertFalse([f for f in sent if f.get("still")])

    async def test_screenshot_refusal_does_not_kill_the_stream(self):
        """這版 Chrome 不給截圖 → 動態幀照送,不准把串流收掉。"""
        async with FakeCDPServer(frames=1, close_when_done=False) as srv:
            srv.results["Page.captureScreenshot"] = {}      # 沒有 data
            sent, page, task = await self._cast(srv, still_after=0.03)
            try:
                await asyncio.sleep(0.2)
                self.assertFalse(task.done(), "串流不該因為截圖失敗而結束")
            finally:
                await self._stop(page, task)
        self.assertEqual([f["seq"] for f in sent if f.get("type") == "frame"],
                         [1])


class InputChannelCapabilityTest(unittest.TestCase):
    def test_capability_declares_ws_input_and_still_frames(self):
        caps = bridge._browser_liveview_capabilities()
        self.assertIn("ws", caps["input_channels"])
        self.assertIn("post", caps["input_channels"],
                      "POST 要留著 —— 舊 app 還在用")
        self.assertIn("still_after_ms", caps["still_frames"]["params"])


class RetiredDefaultTest(unittest.TestCase):
    """遠端瀏覽器已退役(2026-12-03):**沒設環境變數就必須是關的**。

    這是退役唯一會安靜回歸的東西 —— 哪天有人把預設值改回 "1",或是把
    `in (...)` 寫回 `not in (...)`,端點就會在沒有任何客戶端的情況下重新開著,
    而且不會有任何錯誤訊息。所以這條測的是**預設值**,不是「能不能關」。
    """

    @staticmethod
    def _without_flag():
        env = patch.dict(os.environ, {})
        env.start()
        os.environ.pop("POCKET_BROWSER_LIVEVIEW_ENABLED", None)
        return env

    def test_default_is_off(self):
        env = self._without_flag()
        try:
            self.assertFalse(bridge._browser_liveview_enabled(),
                             "退役功能的預設必須是關")
        finally:
            env.stop()

    def test_capabilities_say_disabled_by_default(self):
        env = self._without_flag()
        try:
            self.assertFalse(bridge._browser_liveview_capabilities()["enabled"],
                             "capabilities 要誠實回報關閉 —— app 讀 capability "
                             "不讀硬編碼,報錯的話舊 client 會以為還能用")
        finally:
            env.stop()

    def test_sessions_endpoint_403_by_default(self):
        env = self._without_flag()
        try:
            with self.assertRaises(HTTPException) as ctx:
                _run(bridge.v2_browser_sessions(_FakeReq()))
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            env.stop()

    def test_explicit_opt_in_still_works(self):
        """碼沒刪,設了變數要能復活 —— 否則「留著」就是騙人的。"""
        with patch.dict(os.environ, {"POCKET_BROWSER_LIVEVIEW_ENABLED": "1"}):
            self.assertTrue(bridge._browser_liveview_enabled())
            self.assertTrue(bridge._browser_liveview_capabilities()["enabled"])


# ⚠️ `unittest.main()` **必須留在檔尾**。2026-12-02 的 f58f534 把新測試類接在
# 這個區塊的後面,於是 `python tests/test_browser_liveview.py` 單跑時只跑到那裡
# 為止 —— 當時後面 20 條(手機視窗、WS 輸入、靜止補幀)一條都沒執行,而且畫面
# 照樣印 OK。全套走 discovery 不受影響,所以沒人發現。新測試類一律加在這行之前。
if __name__ == "__main__":
    unittest.main()

