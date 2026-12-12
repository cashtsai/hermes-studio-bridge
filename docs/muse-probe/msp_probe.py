#!/usr/bin/env python3
"""MSP 真機探測器 — 對 `muse serve` 跑 E4-E7 實驗,所有幀落 fixture。

用法:
  python3 msp_probe.py basic      # E4+E5:握手→session/start→turn→看 delta 要不要訂閱
  python3 msp_probe.py multi      # E6:同連線雙 session 交錯 turn
  python3 msp_probe.py approval   # E7a-d:逼出 approval→收據→listPending→decide
  python3 msp_probe.py bigframe   # E10:>64KiB 幀實證(_stream_limit 掛鉤必要性)

每次執行把收送幀(含方向與時戳)寫到 ./fixtures/<mode>-<ts>.ndjson
"""
import asyncio, json, os, sys, time, uuid, shutil, tempfile

MUSE = os.environ.get("MUSE_BIN") or shutil.which("muse") or os.path.expanduser("~/.local/bin/muse")
SERVE_ARGS = os.environ.get("MUSE_SERVE_ARGS", "--provider echo").split()
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
os.makedirs(OUT_DIR, exist_ok=True)


class Probe:
    def __init__(self, tag):
        self.proc = None
        self.rid = 0
        self.pending = {}
        self.frames = []  # (dir, ts, frame)
        self.notifications = asyncio.Queue()
        self.server_requests = asyncio.Queue()
        self.tag = tag
        self.fixture = os.path.join(OUT_DIR, f"{tag}-{int(time.time())}.ndjson")
        self.ws = tempfile.mkdtemp(prefix="muse-probe-ws-")

    def rec(self, direction, frame):
        row = {"dir": direction, "ts": time.time(), "frame": frame}
        self.frames.append(row)
        with open(self.fixture, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            MUSE, "serve", *SERVE_ARGS,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=open(os.path.join(OUT_DIR, f"{self.tag}-stderr.log"), "ab"),
            limit=12 * 2**20)
        asyncio.get_running_loop().create_task(self.read_loop())

    async def read_loop(self):
        while True:
            raw = await self.proc.stdout.readline()
            if not raw:
                print(f"[EOF] serve exited rc={self.proc.returncode}")
                return
            try:
                f = json.loads(raw)
            except Exception:
                self.rec("rx-nonjson", raw.decode("utf-8", "replace")[:500])
                continue
            self.rec("rx", f)
            if "id" in f and ("result" in f or "error" in f):
                fut = self.pending.pop(f["id"], None)
                if fut and not fut.done():
                    fut.set_result(f)
            elif "id" in f:
                await self.server_requests.put(f)
            else:
                await self.notifications.put(f)

    async def send(self, obj):
        self.rec("tx", obj)
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        await self.proc.stdin.drain()

    async def call(self, method, params=None, timeout=30):
        self.rid += 1
        rid = self.rid
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        await self.send(msg)
        return await asyncio.wait_for(fut, timeout)

    async def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self.send(msg)

    async def handshake(self, init_params=None):
        r = await self.call("initialize", init_params if init_params is not None else {})
        print("initialize →", json.dumps(r, ensure_ascii=False)[:800])
        if "error" in r:
            # invalidParams → 讀 schema 再試一次常見必填形
            r2 = await self.call("initialize", {
                "clientInfo": {"name": "studio_bridge_probe", "version": "0.1"}})
            print("initialize(retry) →", json.dumps(r2, ensure_ascii=False)[:800])
            r = r2
        await self.notify("initialized")
        return r

    async def session_start(self):
        cmd = str(uuid.uuid7())
        r = await self.call("session/start", {"commandId": cmd, "workspaceRoot": self.ws})
        print("session/start →", json.dumps(r, ensure_ascii=False)[:800])
        res = r.get("result") or {}
        sid = (res.get("sessionId") or res.get("session", {}).get("sessionId")
               or res.get("session", {}).get("id") or res.get("id"))
        print(f"  SID={sid}")
        return sid, r

    async def turn(self, sid, text, wait_terminal=60):
        cmd = str(uuid.uuid7())
        ack = await self.call("turn/start", {
            "commandId": cmd, "sessionId": sid,
            "input": [{"type": "text", "text": text}]})
        print("turn/start ack →", json.dumps(ack, ensure_ascii=False)[:500])
        if "error" in ack:
            return ack, []
        seen = []
        deadline = time.time() + wait_terminal
        while time.time() < deadline:
            try:
                n = await asyncio.wait_for(self.notifications.get(),
                                           timeout=max(0.1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            m = n.get("method", "")
            seen.append(m)
            if m in ("turn/completed", "turn/unqueued"):
                p = n.get("params") or {}
                print(f"  TERMINAL {m}: state={p.get('state')} turnId={p.get('turnId')}")
                break
        print("  event sequence:", seen[:40])
        return ack, seen


async def basic():
    p = Probe("basic")
    await p.start()
    init = await p.handshake()
    res = (init.get("result") or {})
    print("fingerprint:", json.dumps(res.get("schema") or res, ensure_ascii=False)[:300])
    sid, _ = await p.session_start()
    if not sid:
        print("!! session/start 沒拿到 sid,看 fixture");  return
    ack, seen = await p.turn(sid, "Reply with exactly: pong")
    deltas = [m for m in seen if m == "item/delta"]
    print(f"\nE5 verdict: item/delta 沒訂閱就到了嗎? {'YES x'+str(len(deltas)) if deltas else 'NO — 要查 view/subscribe'}")
    print("fixture:", p.fixture)
    p.proc.stdin.close()
    await asyncio.sleep(2)


async def multi():
    p = Probe("multi")
    await p.start()
    await p.handshake()
    sid1, _ = await p.session_start()
    sid2, _ = await p.session_start()
    print(f"兩個 session 同連線: {sid1} / {sid2}")
    t1 = asyncio.create_task(p.turn(sid1, "Count slowly from 1 to 5, one number per line."))
    await asyncio.sleep(0.5)
    t2 = asyncio.create_task(p.turn(sid2, "Reply with exactly: pong2"))
    r1, r2 = await asyncio.gather(t1, t2)
    print("E6 verdict: 看兩個 ack 與事件的 sessionId 是否交錯且正確(讀 fixture)")
    print("fixture:", p.fixture)
    p.proc.stdin.close(); await asyncio.sleep(2)


async def approval():
    p = Probe("approval")
    await p.start()
    await p.handshake()
    sid, _ = await p.session_start()
    turn_task = asyncio.create_task(
        p.turn(sid, "Run this exact shell command and show its output: ls", wait_terminal=90))
    # 等 server 端 approval 請求
    try:
        req = await asyncio.wait_for(p.server_requests.get(), timeout=60)
    except asyncio.TimeoutError:
        print("!! 60s 沒等到 server-initiated request;看 notifications/fixture 判斷 approval 走哪條線")
        await turn_task
        print("fixture:", p.fixture); return
    print("SERVER REQUEST:", json.dumps(req, ensure_ascii=False)[:1200])
    # E7b: 收據
    await p.send({"jsonrpc": "2.0", "id": req["id"], "result": {}})
    prm = req.get("params") or {}
    # E7c: listPending(兩種 scope 都試)
    for params in ({}, {"sessionId": sid}):
        try:
            lp = await p.call("approval/listPending", params, timeout=10)
            print(f"listPending({params}) →", json.dumps(lp, ensure_ascii=False)[:800])
        except Exception as e:
            print(f"listPending({params}) FAILED: {e}")
    # E7d: decide — 挑 allow 語意的 choiceId
    choices = (prm.get("choices") or prm.get("availableChoices") or
               (prm.get("approval") or {}).get("choices") or [])
    print("choices:", json.dumps(choices, ensure_ascii=False)[:600])
    allow = None
    for c in choices:
        cid = str(c.get("choiceId") or c.get("id") or "")
        if any(w in cid.lower() for w in ("allow", "approve", "yes", "once")):
            allow = c; break
    if allow is None and choices:
        allow = choices[0]
    if allow:
        dec = {"commandId": str(uuid.uuid7()), "sessionId": sid,
               "approvalId": prm.get("approvalId"),
               "choiceId": allow.get("choiceId") or allow.get("id")}
        if prm.get("requirementId"):
            dec["requirementId"] = prm["requirementId"]
        r = await p.call("approval/decide", dec, timeout=15)
        print("approval/decide →", json.dumps(r, ensure_ascii=False)[:600])
    await turn_task
    print("fixture:", p.fixture)
    p.proc.stdin.close(); await asyncio.sleep(2)


async def bigframe():
    p = Probe("bigframe")
    await p.start()
    await p.handshake()
    sid, _ = await p.session_start()
    # echo provider 只回聲 prompt:直接灌 100KiB prompt,一次測 TX 大幀接受 + RX 大幀回來
    bigprompt = "".join(f"line {i:05d} " + "x" * 40 + "\n" for i in range(2000))  # ~100KiB
    print(f"TX prompt bytes: {len(bigprompt)}")
    await p.turn(sid, bigprompt, wait_terminal=180)
    maxlen = max((len(json.dumps(r["frame"])) for r in p.frames if r["dir"] == "rx"), default=0)
    print(f"E10 verdict: 最大 rx 幀 {maxlen} bytes ({'>64KiB — _stream_limit 掛鉤必要' if maxlen > 65536 else '<=64KiB,再加大檔案試'})")
    print("fixture:", p.fixture)
    p.proc.stdin.close(); await asyncio.sleep(2)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "basic"
    asyncio.run({"basic": basic, "multi": multi,
                 "approval": approval, "bigframe": bigframe}[mode]())
