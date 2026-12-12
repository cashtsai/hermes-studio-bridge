"""MuseClient(muse_sdk)—— MSP 傳輸層的行為測試。

子程序以假物件頂替(monkeypatch asyncio.create_subprocess_exec),stdout
餵的是 **2026-12-12 真跑 `muse serve --provider echo`(muse-code 1.4.28)
錄下的 frame**(docs/muse-probe/fixtures/*.ndjson;家目錄路徑已清洗為
/Users/you,協定結構一個 byte 不動)。echo 開不出 approval,審批幀按
spec §5(byte 驗證過的 schema)合成,來源已標注。

釘住(對應 spec §5 VERIFIED FACTS):
  1. initialize 必帶 clientInfo(name 合 ^[a-z0-9_]+$);`initialized`
     通知幀**不帶 params**(byte 對齊 probe 實錄)
  2. commandId 是 client 鑄的 UUIDv7(v4 會被 server 拒)
  3. turn/start 的 ack 只是 admission —— waiter 以 ack 的 turnId re-key
     (queued submit 的 turnId 可能 != commandId),終局先到也不漏
     (_recent_terminals ring buffer)
  4. 終局欄位名是 `terminal`(不是 state);turn/completed 與
     turn/unqueued 都要摺
  5. 零 view/subscribe 之下 delta 照常到達(client 不准發 view/*)
  6. 單幀 >64KiB(實測 67,696B)—— _stream_limit 必須調大,預設 64KiB
     的 readline 必炸(load-bearing 的對照組也釘在這)
  7. approval/decide 五欄全 required,requirementId 是 **OBJECT**
     (ApprovalRequirementRef);approval/listPending 是 per-session
  8. -32001/-32031 退避重試、TIMEOUT 重連重放都用 **同一個 commandId**
  9. session 蒸發(-32020)→ 同 key 換新 sid;-32021 → SESSION_IN_USE
  10. 行程斷線 → waiter 收 PROCESS_LOST(retryable),不是無限等
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import json
import os
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import muse_sdk  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FIXDIR = os.path.join(_ROOT, "docs", "muse-probe", "fixtures")
_BASIC = "basic-1797032676.ndjson"
_BIGFRAME = "bigframe-1797032741.ndjson"


def _entries(name):
    with open(os.path.join(_FIXDIR, name), encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_exchanges(name):
    """fixture → {method: [(pre_notifs, result, error, post_notifs), …]}。

    pre = 回應前到的通知(session/started 先於 session/start 的 result);
    post = 回應後、下一個 tx 前的通知(deltas / turn/completed 都在這)——
    餵進假行程時照 wire 原順序重播。"""
    seq = [(e["dir"], e["frame"]) for e in _entries(name)]
    exchanges: dict = {}
    idx, n = 0, len(seq)
    while idx < n:
        d, f = seq[idx]
        if not (d == "tx" and "id" in f and "method" in f):
            idx += 1
            continue
        method, rid = f["method"], f["id"]
        pre, result, error, post = [], None, None, []
        idx += 1
        while idx < n:
            d2, f2 = seq[idx]
            if d2 == "tx":
                break
            if f2.get("id") == rid:
                result, error = f2.get("result"), f2.get("error")
                idx += 1
                break
            pre.append(f2)
            idx += 1
        while idx < n:
            d2, f2 = seq[idx]
            if d2 == "tx":
                break
            post.append(f2)
            idx += 1
        exchanges.setdefault(method, []).append((pre, result, error, post))
    return exchanges


def replay_script(name):
    """fixture → FakeProc script(每個 method 一條 queue,照序重播)。

    probe 的第一發 initialize 是故意送空 params 換 -32602 —— 我們的
    client 永遠帶 clientInfo,所以跳過那一個 exchange。"""
    queues = {m: list(x) for m, x in load_exchanges(name).items()}
    q = queues.get("initialize") or []
    if q and q[0][2] and q[0][2].get("code") == -32602:
        q.pop(0)

    def make(method):
        def handler(req):
            mq = queues.get(method) or []
            if not mq:
                return ([], None,
                        {"code": -32601, "message": f"exhausted: {method}"},
                        [])
            return mq.pop(0)
        return handler
    return {m: make(m) for m in queues}


#: 真機 initialize 回應(原樣,studio_bridge_probe 錄的)。
REAL_INIT = load_exchanges(_BASIC)["initialize"][1][1]
#: 真機 session/start 回的 sessionId(server 鑄的 UUIDv7)。
REAL_SID = REAL_INIT and load_exchanges(_BASIC)[
    "session/start"][0][1]["session"]["sessionId"]


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc
        self.frames: list[dict] = []     # client 寫出的每一幀
        self.raw_lines: list[str] = []   # 原始 byte 形狀(byte-level 斷言用)

    def write(self, data: bytes):
        for line in data.decode().splitlines():
            if not line.strip():
                continue
            self.raw_lines.append(line)
            f = json.loads(line)
            self.frames.append(f)
            self.proc._on_client_frame(f)

    async def drain(self):
        pass

    def close(self):
        pass


class FakeProc:
    """腳本化的 `muse serve` 替身。script: method -> handler(req)。
    handler 回 (pre_notifs, result|None, error|None, post_notifs);
    回 None = 不回應(TIMEOUT 路徑用)。"""

    def __init__(self, script, limit=2 ** 16):
        self.script = script
        self.stdout = asyncio.StreamReader(limit=limit)
        self.stdin = FakeStdin(self)
        self.returncode = None

    def feed(self, obj: dict):
        self.stdout.feed_data((json.dumps(obj) + "\n").encode())

    def feed_raw(self, data: bytes):
        self.stdout.feed_data(data)

    def _on_client_frame(self, f: dict):
        method = f.get("method")
        if method is None or "id" not in f:
            return                       # notification / request 的回覆
        handler = self.script.get(method)
        if handler is None:
            self.feed({"jsonrpc": "2.0", "id": f["id"],
                       "error": {"code": -32601,
                                 "message": f"method not found: {method}"}})
            return
        out = handler(f)
        if out is None:
            return                       # 刻意沉默(逾時測試)
        pre, result, error, post = out
        for notif in pre:
            self.feed(notif)
        if error is not None:
            self.feed({"jsonrpc": "2.0", "id": f["id"], "error": error})
        elif result is not None:
            self.feed({"jsonrpc": "2.0", "id": f["id"], "result": result})
        for notif in post:
            self.feed(notif)

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()


class Harness:
    """一條測試用 client + 假行程(muse_sdk 的檔案常數全導 tmp)。"""

    def __init__(self, script):
        self.tmp = tempfile.mkdtemp(prefix="mu-client-")
        self.script = script
        self.proc = None
        self.spawned = []
        self.logs: list[tuple] = []
        self.patches = [
            patch.object(muse_sdk, "_STATE_DIR", self.tmp),
            patch.object(muse_sdk, "_SESSIONS_FILE",
                         os.path.join(self.tmp, "sessions.json")),
            patch.object(muse_sdk, "_CONFIG_FILE",
                         os.path.join(self.tmp, "muse.json")),
            patch.object(muse_sdk, "_DEFAULT_CWD",
                         os.path.join(self.tmp, "workspace")),
            patch.object(muse_sdk, "_AUTH_FILE",
                         os.path.join(self.tmp, "auth.json")),
            patch.object(muse_sdk, "_PROVIDER_ENV", ""),
            patch.object(muse_sdk, "_MODEL_ENV", ""),
            patch.object(muse_sdk, "muse_bin", lambda: "/fake/bin/muse"),
        ]

        async def fake_spawn(*argv, **kw):
            self.spawned.append((argv, kw))
            # limit 用 _ensure_proc 真正傳進來的值 —— 測的就是這個掛鉤。
            self.proc = FakeProc(self.script, limit=kw.get("limit") or 2 ** 16)
            return self.proc
        self.patches.append(patch.object(
            muse_sdk.asyncio, "create_subprocess_exec", fake_spawn))

    def __enter__(self):
        for p in self.patches:
            p.start()
        self.client = muse_sdk.MuseClient(log=self._log)
        return self

    def _log(self, event, **kw):
        self.logs.append((event, kw))

    def __exit__(self, *a):
        for p in self.patches:
            p.stop()
        return False

    def sent(self, method):
        return [f for f in self.proc.stdin.frames if f.get("method") == method]

    def log_events(self, name):
        return [kw for ev, kw in self.logs if ev == name]


def _ack(req, turn_id=None, disposition="started"):
    cmd = req["params"]["commandId"]
    return {"commandId": cmd, "disposition": disposition,
            "startedNewTurn": True, "status": "accepted",
            "turnId": turn_id or cmd}


def _terminal(sid, tid, terminal="completed", extra=None):
    p = {"sessionId": sid, "turnId": tid, "terminal": terminal,
         "durationMs": 1}
    p.update(extra or {})
    return {"jsonrpc": "2.0", "method": "turn/completed", "params": p}


def _start_script(sid=REAL_SID):
    """最小握手腳本(initialize/session/start 用真機幀)。"""
    ex = load_exchanges(_BASIC)
    return {
        "initialize": lambda req: ([], REAL_INIT, None, []),
        "session/start": lambda req: (ex["session/start"][0][0],
                                      ex["session/start"][0][1], None, []),
    }


class UuidV7Test(unittest.TestCase):
    def test_uuid7_is_version_7(self):
        a, b = muse_sdk.uuid7(), muse_sdk.uuid7()
        self.assertNotEqual(a, b)
        self.assertEqual(uuid.UUID(a).version, 7,
                         "server 端 UUIDv7-enforced,v4 會被拒(spec §5.2)")
        self.assertEqual(uuid.UUID(b).variant, uuid.RFC_4122)


class FixtureReplayTest(unittest.TestCase):
    """用 basic fixture 原樣重播整回合 —— 握手、admission、delta 正規化、
    終局摺疊一次驗到底。"""

    def test_full_turn_against_recorded_frames(self):
        with Harness(replay_script(_BASIC)) as h:
            got = []
            h.client.on_update = lambda sid, u: got.append(u)

            async def main():
                sid = await h.client.ensure_session("k1")
                res = await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "hi"}]})
                return sid, res
            sid, res = asyncio.run(main())

            # 1. session/start 回的 sid 是真機 UUIDv7,名錄記下 key↔sid
            self.assertEqual(sid, REAL_SID)
            self.assertEqual(uuid.UUID(sid).version, 7)
            self.assertEqual(muse_sdk.get_session("k1")["acp_sid"], REAL_SID)

            # 2. 終局摺疊:turn/completed terminal:'completed' → end_turn
            self.assertEqual(res, {"stopReason": "end_turn"})

            # 3. delta 正規化:item/started(agentMessage)登記 kind 之後
            #    item/delta → turn_delta,正文原樣
            deltas = [u for u in got if u.get("type") == "turn_delta"]
            self.assertEqual([d["text"] for d in deltas],
                             ["echo: Reply with exactly: pong"])
            kinds = [u.get("type") for u in got]
            self.assertIn("turn_status", kinds)
            self.assertEqual(
                [u for u in got if u.get("type") == "turn_terminal"][-1],
                {"type": "turn_terminal", "state": "completed"})

            # 4. 零 view/subscribe:delta 是自動到的,client 不准去訂閱
            views = [f for f in h.proc.stdin.frames
                     if str(f.get("method") or "").startswith("view/")
                     or "subscribe" in str(f.get("method") or "")]
            self.assertEqual(views, [], "spec §5 E5:auto-subscribe,"
                                        "client 發 view/* 就是畫蛇添足")

            # 5. commandId 全是 UUIDv7
            for m in ("session/start", "turn/start"):
                for f in h.sent(m):
                    self.assertEqual(
                        uuid.UUID(f["params"]["commandId"]).version, 7, m)

    def test_handshake_byte_shapes(self):
        with Harness(replay_script(_BASIC)) as h:
            asyncio.run(h.client.ensure_session("k1"))
            inits = h.sent("initialize")
            self.assertEqual(len(inits), 1)
            info = inits[0]["params"]["clientInfo"]
            import re
            self.assertRegex(info["name"], r"^[a-z0-9_]+$",
                             "clientInfo.name 不合形 server 直接 -32602")
            self.assertTrue(info.get("version"))
            # initialized 通知:幀裡**沒有 params**(byte 對齊 probe 實錄)
            raw = [ln for ln in h.proc.stdin.raw_lines
                   if '"initialized"' in ln]
            self.assertEqual(len(raw), 1)
            frame = json.loads(raw[0])
            self.assertNotIn("params", frame,
                             "initialized 帶 params 就不是實證過的幀形")
            self.assertEqual(frame,
                             {"jsonrpc": "2.0", "method": "initialized"})

    def test_fingerprint_mismatch_logs_loudly_but_continues(self):
        init = json.loads(json.dumps(REAL_INIT))
        init["schema"]["fingerprint"] = "sha256:deadbeef"
        script = replay_script(_BASIC)
        script["initialize"] = lambda req: ([], init, None, [])
        with Harness(script) as h:
            sid = asyncio.run(h.client.ensure_session("k1"))
            self.assertEqual(sid, REAL_SID, "不符要繼續跑(open-set 紀律)")
            self.assertTrue(h.log_events("muse_schema_fingerprint_mismatch"),
                            "但必須大聲 log")

    def test_unknown_notification_logged_once_per_method(self):
        with Harness(replay_script(_BASIC)) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                for _ in range(3):
                    h.proc.feed({"jsonrpc": "2.0",
                                 "method": "muse/futureThing",
                                 "params": {"sessionId": sid}})
                await asyncio.sleep(0.05)
            asyncio.run(main())
            hits = [kw for kw in h.log_events("muse_unknown_notification")
                    if kw.get("method") == "muse/futureThing"]
            self.assertEqual(len(hits), 1, "未知通知忽略,但留一次痕")


class BigFrameTest(unittest.TestCase):
    """spec §5.2:實測最大 rx frame 67,696B > 64KiB —— _stream_limit 掛鉤
    是 load-bearing。"""

    def test_bigframe_fixture_really_exceeds_default_limit(self):
        big = max(len(json.dumps(e["frame"]).encode())
                  for e in _entries(_BIGFRAME) if e["dir"] == "rx")
        self.assertGreater(big, 2 ** 16,
                           "fixture 退化成小幀的話這整組測試在測空氣")

    def test_replay_bigframe_through_client(self):
        with Harness(replay_script(_BIGFRAME)) as h:
            got = []
            h.client.on_update = lambda sid, u: got.append(u)

            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "big"}]})
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "end_turn"})
            # spawn 真的帶了調大的 limit(12 MiB)
            self.assertEqual(h.spawned[0][1]["limit"], 12 * 2 ** 20)
            deltas = [u for u in got if u.get("type") == "turn_delta"]
            self.assertTrue(deltas)
            self.assertGreater(max(len(d["text"]) for d in deltas), 60000,
                               ">64KiB 的 delta 要原樣到手,一個字不少")

    def test_default_64k_reader_chokes_on_recorded_frame(self):
        """對照組:asyncio 預設 limit 下,真機大幀直接炸 readline ——
        證明 _stream_limit 不是 cargo cult。"""
        line = max((json.dumps(e["frame"]) + "\n"
                    for e in _entries(_BIGFRAME) if e["dir"] == "rx"),
                   key=len).encode()

        async def choke():
            r = asyncio.StreamReader(limit=2 ** 16)
            r.feed_data(line)
            r.feed_eof()
            await r.readline()
        with self.assertRaises((ValueError, asyncio.LimitOverrunError)):
            asyncio.run(choke())


class AckRekeyTest(unittest.TestCase):
    """turn/start ack = admission only;waiter 要 re-key 到 ack 的 turnId。"""

    def test_queued_turn_id_differs_and_terminal_races_ahead(self):
        """queued submit:ack.turnId != commandId,而且終局在 re-key 前就
        到了(post 先於 result 處理完)—— ring buffer 必須接住。"""
        queued_tid = muse_sdk.uuid7()

        def turn_start(req):
            sid = req["params"]["sessionId"]
            # 終局(用 pre-mint 的 turnId)排在 ack **之前** 餵 —— 最壞競態
            return ([_terminal(sid, queued_tid)],
                    _ack(req, turn_id=queued_tid, disposition="queued"),
                    None, [])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "end_turn"})
            cmd = h.sent("turn/start")[0]["params"]["commandId"]
            self.assertNotEqual(cmd, queued_tid,
                                "測試前提:queued 的 turnId 必須 != commandId")

    def test_unqueued_folds_to_cancelled(self):
        def turn_start(req):
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req, disposition="queued"), None,
                    [{"jsonrpc": "2.0", "method": "turn/unqueued",
                      "params": {"sessionId": sid, "turnId": tid}}])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "cancelled"},
                             "turn/unqueued 也是終局,waiter 必須摺")

    def test_failed_auth_required_carries_login_guidance(self):
        def turn_start(req):
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None,
                    [_terminal(sid, tid, terminal="failed",
                               extra={"error": {"kind": "authRequired",
                                                "message": "login needed",
                                                "retryable": False}})])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(main())
            self.assertEqual(ctx.exception.code, "TURN_authRequired")
            self.assertIn("muse login", str(ctx.exception),
                          "auth 失敗要帶登入指引(下一步)")


class RetrySameCommandIdTest(unittest.TestCase):
    """-32001/-32031 退避、TIMEOUT 重放 —— 都必須用同一個 commandId
    (exactly-once 全靠它)。"""

    def _run_retry(self, first_error):
        calls = []

        def turn_start(req):
            calls.append(req["params"]["commandId"])
            if len(calls) == 1:
                return ([], None, first_error, [])
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None, [_terminal(sid, tid)])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1],
                         "重試換 commandId = 可能重複套用(exactly-once 破功)")

    def test_overloaded_32001_backs_off_and_replays_same_command_id(self):
        self._run_retry({"code": -32001, "message": "overloaded"})

    def test_backpressured_32031_backs_off_and_replays_same_command_id(self):
        self._run_retry({"code": -32031, "message": "backpressured",
                         "data": {"capacity": 4}})

    def test_session_not_loaded_resumes_then_retries_same_command_id(self):
        """spec §1.8:-32024 sessionNotLoaded → session/resume 後**同
        commandId** 重試一次。重連重放落在新 host 上時 session 必然沒載
        (_on_proc_reset 清 _loaded),少這一步,重放對 turn/start 必死。"""
        calls = []

        def turn_start(req):
            calls.append(req["params"]["commandId"])
            if len(calls) == 1:
                return ([], None, {"code": -32024,
                                   "message": "session not loaded"}, [])
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None, [_terminal(sid, tid)])

        def resume(req):
            return ([], {}, None, [])
        script = {**_start_script(), "turn/start": turn_start,
                  "session/resume": resume}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
            resumes = h.sent("session/resume")
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1], "重試必須同 commandId")
        self.assertEqual(len(resumes), 1, "-32024 重試前要先 session/resume")
        self.assertEqual(resumes[0]["params"]["sessionId"], REAL_SID)

    def test_daemon_draining_drops_proc_and_replays_same_command_id(self):
        """spec §1.8:-32039 daemonDraining → **收掉行程**、respawn 重新
        握手後同 commandId 重放 —— 不收行程的話,重放只會打回同一顆
        draining daemon,白白燒掉唯一一次重放。"""
        calls = []

        def turn_start(req):
            calls.append(req["params"]["commandId"])
            if len(calls) == 1:
                return ([], None, {"code": -32039,
                                   "message": "daemon draining"}, [])
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None, [_terminal(sid, tid)])

        def resume(req):
            return ([], {}, None, [])
        script = {**_start_script(), "turn/start": turn_start,
                  "session/resume": resume}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
            spawned = len(h.spawned)
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(calls[0], calls[1], "重放必須同 commandId")
        self.assertEqual(spawned, 2,
                         "-32039 必須收掉 draining 行程、respawn 再重放")

    def test_timeout_reconnect_replays_same_command_id(self):
        calls = []

        def turn_start(req):
            calls.append(req["params"]["commandId"])
            if len(calls) == 1:
                return None              # 沉默 → client 端 TIMEOUT
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None, [_terminal(sid, tid)])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h, \
                patch.object(muse_sdk, "_CALL_TIMEOUT", 0.2):
            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(calls[0], calls[1], "重放必須同 commandId")


class SessionLifecycleTest(unittest.TestCase):
    def test_resume_uses_exclude_items_and_reseeds(self):
        resumes, listed = [], []

        def resume(req):
            resumes.append(req["params"])
            return ([], {}, None, [])

        def list_pending(req):
            listed.append(req["params"])
            return ([], {"approvals": [], "userInputs": []}, None, [])
        script = {**_start_script(), "session/resume": resume,
                  "approval/listPending": list_pending}
        with Harness(script) as h:
            muse_sdk.remember_session("k1", "sid-old", cwd=h.tmp)

            async def main():
                sid = await h.client.ensure_session("k1")
                await asyncio.sleep(0.05)   # 讓 reseed task 跑完
                return sid
            sid = asyncio.run(main())
            self.assertEqual(sid, "sid-old")
            self.assertEqual(resumes[0]["sessionId"], "sid-old")
            self.assertTrue(resumes[0]["excludeItems"],
                            "bridge 自持逐字稿,不需要 muse replay 歷史")
            self.assertEqual(h.sent("session/start"), [],
                             "載得回就不准另開新 session(歷史會分家)")
            # reseed 是 per-session 的 listPending(spec Q8)
            self.assertEqual(listed, [{"sessionId": "sid-old"}])

    def test_evaporated_session_reopens_new_sid_same_key(self):
        def resume(req):
            return ([], None, {"code": -32020, "message": "unknown session"},
                    [])
        script = {**_start_script(), "session/resume": resume}
        with Harness(script) as h:
            muse_sdk.remember_session("k1", "sid-gone", cwd=h.tmp)
            sid = asyncio.run(h.client.ensure_session("k1"))
            self.assertEqual(sid, REAL_SID)
            self.assertEqual(muse_sdk.get_session("k1")["acp_sid"], REAL_SID,
                             "名錄要換 sid 續命,bridge 端歷史不動")

    def test_session_in_use_raises_with_next_action(self):
        def resume(req):
            return ([], None,
                    {"code": -32021, "message": "session in use",
                     "data": {"kind": "sessionInUse"}}, [])
        script = {**_start_script(), "session/resume": resume}
        with Harness(script) as h:
            muse_sdk.remember_session("k1", "sid-busy", cwd=h.tmp)
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(h.client.ensure_session("k1"))
            self.assertEqual(ctx.exception.code, "SESSION_IN_USE")
            self.assertIn("關掉", str(ctx.exception),
                          "錯誤要講下一步(去關那個 TUI),不是裸碼")

    def test_no_binary_message_names_install_command(self):
        with Harness(_start_script()) as h:
            with patch.object(muse_sdk, "muse_bin", lambda: ""):
                with self.assertRaises(muse_sdk.MuseError) as ctx:
                    asyncio.run(h.client.ensure_session("k1"))
            self.assertEqual(ctx.exception.code, "NO_BINARY")
            msg = str(ctx.exception)
            self.assertIn("brew install --cask muse-code", msg)
            self.assertIn("POCKET_MUSE_BIN", msg)
            self.assertEqual(h.spawned, [], "未安裝不准白開行程")

    def test_exit_5_maps_to_gate_off(self):
        holder = {}

        def init(req):
            # serve 進門就被 gate 擋(exit 5):不回應、行程收掉。
            # fake_spawn 在 initialize 寫出前就設好 h.proc,closure 拿得到。
            proc = holder["h"].proc
            proc.returncode = 5
            proc.stdout.feed_eof()
            return None
        with Harness({"initialize": init}) as h:
            holder["h"] = h
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(h.client.ensure_session("k1"))
            self.assertEqual(ctx.exception.code, "GATE_OFF",
                             "exit 5 必須翻成 GATE_OFF,不是安靜重試")
            self.assertIn("POCKET_MUSE_BACKEND=exec", str(ctx.exception),
                          "gate 關了要指出降級引擎這條路")

    def test_exit5_evidence_cleared_after_successful_connect(self):
        """GATE_OFF 的證據(_last_exit=5)在成功連上後必須作廢 —— 否則
        之後一次單純的握手逾時會撿到陳年 exit 5,把人指去修錯的東西
        (加 SDK tier / 換 exec),而真正的問題是 hang。"""
        holder = {}
        n = {"i": 0}
        ex = load_exchanges(_BASIC)

        def init(req):
            n["i"] += 1
            if n["i"] == 1:
                proc = holder["h"].proc
                proc.returncode = 5
                proc.stdout.feed_eof()
                return None               # 第一次:gate 擋(exit 5)
            if n["i"] == 2:
                return ([], REAL_INIT, None, [])   # 第二次:正常連上
            return None                   # 第三次:行程活著但 hang(逾時)
        script = {"initialize": init,
                  "session/start": lambda req: (ex["session/start"][0][0],
                                                ex["session/start"][0][1],
                                                None, [])}
        with Harness(script) as h, \
                patch.object(muse_sdk, "_SPAWN_TIMEOUT", 0.2):
            holder["h"] = h

            async def main():
                codes = []
                try:
                    await h.client.ensure_session("k1")
                except muse_sdk.MuseError as e:
                    codes.append(str(e.code))
                await h.client.ensure_session("k1")   # 成功連上
                await h.client._drop_proc()           # 之後行程沒了
                try:
                    await h.client.ensure_session("k1")
                except muse_sdk.MuseError as e:
                    codes.append(str(e.code))
                return codes
            codes = asyncio.run(main())
        self.assertEqual(codes[0], "GATE_OFF")
        self.assertEqual(codes[1], "TIMEOUT",
                         "陳年 exit5 不准把單純逾時誤報成 GATE_OFF")

    def test_process_lost_mid_turn_fails_waiter_retryable(self):
        def turn_start(req):
            return ([], _ack(req), None, [])   # ack 之後不給終局
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                task = asyncio.create_task(h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]}))
                await asyncio.sleep(0.05)
                h.proc.kill()                  # 行程死在回合中
                return await task
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(main())
            self.assertEqual(ctx.exception.code, "PROCESS_LOST")
            self.assertTrue(ctx.exception.retryable,
                            "斷線是 retryable —— 不標,上層就放棄重試")

    def test_cancel_targets_explicit_turn_id(self):
        cancels = []

        def turn_start(req):
            return ([], _ack(req), None, [])

        def turn_cancel(req):
            cancels.append(req["params"])
            return ([], {"status": "accepted"}, None, [])
        script = {**_start_script(), "turn/start": turn_start,
                  "turn/cancel": turn_cancel}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                task = asyncio.create_task(h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]}))
                await asyncio.sleep(0.05)
                await h.client.cancel("k1")
                tid = h.sent("turn/start")[0]["params"]["commandId"]
                h.proc.feed(_terminal(sid, tid, terminal="cancelled"))
                return await task
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "cancelled"})
            self.assertEqual(len(cancels), 1)
            self.assertEqual(cancels[0]["turnId"],
                             h.sent("turn/start")[0]["params"]["commandId"],
                             "cancel 要指名道姓,target-less stop 會打錯 turn")

    def test_cancel_without_active_turn_is_noop(self):
        with Harness(_start_script()) as h:
            async def main():
                await h.client.ensure_session("k1")
                await h.client.cancel("k1")
            asyncio.run(main())
            self.assertEqual(h.sent("turn/cancel"), [],
                             "沒有在途 turn 絕不掃射")


class ApprovalTest(unittest.TestCase):
    """審批幀 echo 開不出 —— 形狀按 spec §5 Q4/Q8(byte 驗證過的 schema)
    合成。"""

    def test_parked_turn_survives_turn_timeout(self):
        def turn_start(req):
            return ([], _ack(req), None, [])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h, \
                patch.object(muse_sdk, "_TURN_TIMEOUT", 0.05):
            got = []
            h.client.on_update = lambda sid, u: got.append(u)

            async def main():
                sid = await h.client.ensure_session("k1")
                task = asyncio.create_task(h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]}))
                await asyncio.sleep(0.02)
                tid = h.sent("turn/start")[0]["params"]["commandId"]
                h.proc.feed({"jsonrpc": "2.0", "method": "approval/requested",
                             "params": {"sessionId": sid, "turnId": tid,
                                        "approvalId": "ap-1"}})
                await asyncio.sleep(0.15)   # 超過 _TURN_TIMEOUT 三倍
                self.assertFalse(task.done(),
                                 "審批 park 住的 turn 不准被逾時收掉"
                                 "(審批永不過期是協定語意)")
                h.proc.feed({"jsonrpc": "2.0", "method": "approval/resolved",
                             "params": {"sessionId": sid, "turnId": tid,
                                        "approvalId": "ap-1",
                                        "decision": "approved",
                                        "resolvedBy": "client"}})
                h.proc.feed(_terminal(sid, tid))
                return await task
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "end_turn"})
            resolved = [u for u in got if u.get("type") == "approval_resolved"]
            self.assertEqual(resolved,
                             [{"type": "approval_resolved",
                               "approval_id": "ap-1",
                               "decision": "approved",
                               "resolved_by": "client"}])

    def test_unparked_turn_times_out_with_next_action(self):
        def turn_start(req):
            return ([], _ack(req), None, [])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h, \
                patch.object(muse_sdk, "_TURN_TIMEOUT", 0.05):
            async def main():
                sid = await h.client.ensure_session("k1")
                await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(main())
            self.assertEqual(ctx.exception.code, "TIMEOUT")
            self.assertTrue(ctx.exception.retryable)
            self.assertIn("中斷", str(ctx.exception), "hint 要講下一步")

    def test_decide_sends_all_five_params_with_requirement_ref_object(self):
        decides = []

        def decide(req):
            decides.append(req["params"])
            return ([], {"terminal": True}, None, [])
        script = {**_start_script(), "approval/decide": decide}
        with Harness(script) as h:
            ref = {"approvalId": "ap-7", "sourceIndex": 0}

            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.decide_approval(
                    sid, "ap-7", ref, "choice-allow")
            res = asyncio.run(main())
            self.assertEqual(res, {"terminal": True})
            p = decides[0]
            self.assertEqual(
                set(p), {"approvalId", "choiceId", "commandId",
                         "requirementId", "sessionId"},
                "approval/decide 五欄全 required(spec Q8),一欄不多不少")
            self.assertEqual(p["requirementId"], ref,
                             "requirementId 是 OBJECT(ApprovalRequirementRef)"
                             ",傳字串 server 直接拒")
            self.assertIsInstance(p["requirementId"], dict)
            self.assertEqual(uuid.UUID(p["commandId"]).version, 7)

    def test_reseed_lists_pending_per_session_and_replays_requests(self):
        listed, seen = [], []
        ap = {"approvalId": "ap-9", "turnId": "t-9", "sessionId": REAL_SID,
              "availableChoices": [
                  {"choiceId": "c1", "decision": "approved", "label": "Allow",
                   "scope": "once"}],
              "currentRequirementId": {"approvalId": "ap-9", "sourceIndex": 0}}
        ui = {"userInputId": "ui-3", "turnId": "t-9", "sessionId": REAL_SID,
              "questions": [{"question": "哪個?"}], "toolName": "AskUser"}

        def list_pending(req):
            listed.append(req["params"])
            return ([], {"approvals": [ap], "userInputs": [ui]}, None, [])
        script = {**_start_script(), "approval/listPending": list_pending}
        with Harness(script) as h:
            async def on_request(frame):
                seen.append(frame)
                return None
            h.client.on_request = on_request

            async def main():
                sid = await h.client.ensure_session("k1")
                await h.client._reseed_approvals(sid)
                # ⚠️ parked 簿記要在 loop 收攤前看:asyncio.run 的 teardown
                # 會取消 read_loop → _drop_proc → _on_proc_reset 清掉它。
                return dict(h.client._approval_parked)
            parked = asyncio.run(main())
            self.assertEqual(listed, [{"sessionId": REAL_SID}],
                             "listPending 是 per-session(spec Q8),"
                             "不是全域的")
            self.assertEqual([f["method"] for f in seen],
                             ["approval/request", "userInput/request"],
                             "pending 要以合成 request 幀走 on_request 重播")
            self.assertEqual(seen[0]["params"]["approvalId"], "ap-9")
            self.assertEqual(parked.get("t-9"), {"ap-9"},
                             "reseed 也要做 parked 簿記(waiter 續命靠它)")


class ReminderNoiseTest(unittest.TestCase):
    """serve 引擎的 reminder-agent 噪音過濾(exec 引擎的 task.lifecycle
    過濾同義;spec §5.3 點名)。fixtures 實錄:每回合都有 reminderChild
    item 進 session view —— 它的 delta 外流就會黏進使用者的回覆卡。"""

    def test_reminder_child_deltas_are_suppressed(self):
        updates = []

        def turn_start(req):
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]

            def mk(m, p):
                return {"jsonrpc": "2.0", "method": m, "params": p}
            post = [
                mk("item/started", {"sessionId": sid,
                                    "item": {"itemId": "it-rem",
                                             "kind": "reminderChild"}}),
                mk("item/delta", {"sessionId": sid, "itemId": "it-rem",
                                  "field": "text", "delta": "內部提醒噪音"}),
                mk("item/started", {"sessionId": sid,
                                    "item": {"itemId": "it-msg",
                                             "kind": "agentMessage"}}),
                mk("item/delta", {"sessionId": sid, "itemId": "it-msg",
                                  "field": "text", "delta": "正文"}),
                _terminal(sid, tid),
            ]
            return ([], _ack(req), None, post)
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            h.client.on_update = lambda sid, u: updates.append(u)

            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
        self.assertEqual(res, {"stopReason": "end_turn"})
        texts = [u["text"] for u in updates if u.get("type") == "turn_delta"]
        self.assertEqual(texts, ["正文"],
                         "reminderChild 的 delta 不准外流成回覆正文")


class MalformedFrameTest(unittest.TestCase):
    """毒丸不斷流:壞行/壞形狀之後,流必須活著把終局送到。"""

    def test_garbage_lines_do_not_kill_the_stream(self):
        def turn_start(req):
            return ([], _ack(req), None, [])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            async def main():
                sid = await h.client.ensure_session("k1")
                task = asyncio.create_task(h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]}))
                await asyncio.sleep(0.05)
                tid = h.sent("turn/start")[0]["params"]["commandId"]
                h.proc.feed_raw(b"this is not json\n")
                h.proc.feed_raw(b"[1, 2, 3]\n")        # JSON 但不是 dict
                h.proc.feed({"jsonrpc": "2.0", "method": "item/delta",
                             "params": "not-a-dict"})  # params 壞形狀
                h.proc.feed(_terminal(sid, tid))
                return await task
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "end_turn"},
                             "壞幀吃掉終局 = 靜默斷流,本 repo 最忌諱的病")

    def test_on_update_poison_pill_does_not_break_stream(self):
        def turn_start(req):
            sid = req["params"]["sessionId"]
            tid = req["params"]["commandId"]
            return ([], _ack(req), None, [
                {"jsonrpc": "2.0", "method": "item/started",
                 "params": {"sessionId": sid,
                            "item": {"itemId": "i1", "kind": "agentMessage",
                                     "revision": 1, "turnId": tid}}},
                {"jsonrpc": "2.0", "method": "item/delta",
                 "params": {"sessionId": sid, "itemId": "i1",
                            "field": "text", "delta": "boom"}},
                _terminal(sid, tid)])
        script = {**_start_script(), "turn/start": turn_start}
        with Harness(script) as h:
            def bad_handler(sid, u):
                raise RuntimeError("poison")
            h.client.on_update = bad_handler

            async def main():
                sid = await h.client.ensure_session("k1")
                return await h.client.call(
                    "session/prompt",
                    {"sessionId": sid,
                     "prompt": [{"type": "text", "text": "x"}]})
            res = asyncio.run(main())
            self.assertEqual(res, {"stopReason": "end_turn"})
            self.assertTrue(h.log_events("muse_on_update_error"),
                            "吞例外要留痕(no silent failures)")


class ChoiceNormalizationTest(unittest.TestCase):
    """_mu_normalize_choices:server-minted ApprovalChoice → {key,label,style},
    label 永不留白(空白按鈕事故的防線)。"""

    def test_label_fallback_chain(self):
        out = muse_sdk._mu_normalize_choices([
            {"choiceId": "c1", "decision": "approved", "label": "Allow once",
             "scope": "once"},
            {"choiceId": "c2", "decision": "denied", "label": ""},
            {"choiceId": "c3", "decision": "someFutureDecision", "label": ""},
            {"choiceId": "", "decision": "approved", "label": "no id"},
            "not-a-dict",
        ])
        self.assertEqual(out, [
            {"key": "c1", "label": "Allow once", "style": "primary"},
            {"key": "c2", "label": "拒絕", "style": "deny"},
            {"key": "c3", "label": "c3", "style": "secondary"},
        ])
        self.assertTrue(all(o["label"] for o in out), "label 絕不留白")

    def test_decision_styles_cover_spec_enum(self):
        for decision, style in (("approved", "primary"),
                                ("approvedForSession", "primary"),
                                ("approvedPolicyAmendment", "primary"),
                                ("denied", "deny"),
                                ("deniedPolicyAmendment", "deny"),
                                ("abort", "deny"),
                                ("timedOut", "secondary")):
            out = muse_sdk._mu_normalize_choices(
                [{"choiceId": "c", "decision": decision, "label": "L"}])
            self.assertEqual(out[0]["style"], style, decision)


class UserInputCardTest(unittest.TestCase):
    def test_auto_resolution_ms_absent_is_safe(self):
        card = muse_sdk.user_input_card(
            {"userInputId": "ui-1", "toolName": "AskUser", "turnId": "t-1",
             "questions": [{"question": "q1"}, {"question": "q2"}]})
        self.assertIsNone(card["auto_settle_s"],
                          "autoResolutionMs 缺席 = 不會自動結束(spec Q13),"
                          "不可以編一個數字出來")
        self.assertEqual(card["questions"], ["q1", "q2"])

    def test_auto_resolution_ms_scales_by_question_count(self):
        card = muse_sdk.user_input_card(
            {"userInputId": "ui-1",
             "questions": [{"question": "a"}, {"question": "b"}],
             "autoResolutionMs": 5000})
        self.assertEqual(card["auto_settle_s"], 10,
                         "timeout = 值 × 問題數(spec Q13)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
