#!/usr/bin/env python3
"""Q3 — 同一條 serve 連線上,兩個 session 的 turn 真正重疊(不等前一個完成)。
驗:兩個 ack 都 accepted?事件交錯且 sessionId 正確?有無 sessionStreamMismatch/overloaded?
"""
import asyncio, json, uuid
from msp_probe import Probe


async def main():
    p = Probe("q3overlap")
    await p.start()
    await p.handshake()
    sid_a, _ = await p.session_start()
    sid_b, _ = await p.session_start()
    print(f"A={sid_a}\nB={sid_b}")

    # 連發兩個 turn/start,不等 terminal —— 用大 prompt 拉長 echo 回放時間
    blob = "x" * 20000
    async def start_turn(sid, tag):
        cmd = str(uuid.uuid7())
        r = await p.call("turn/start", {
            "commandId": cmd, "sessionId": sid,
            "input": [{"type": "text", "text": f"[{tag}] {blob}"}]})
        print(f"{tag} ack:", json.dumps(r.get("result") or r.get("error")))
        return (r.get("result") or {}).get("turnId")

    ta, tb = await asyncio.gather(start_turn(sid_a, "A"), start_turn(sid_b, "B"))

    # 收事件直到兩個 turn/completed 或 30s
    done = set()
    order = []
    try:
        while len(done) < 2:
            n = await asyncio.wait_for(p.notifications.get(), timeout=30)
            m = n.get("method"); prm = n.get("params", {})
            sid = prm.get("sessionId"); tid = prm.get("turnId")
            tag = "A" if sid == sid_a else ("B" if sid == sid_b else "?")
            order.append(f"{tag}:{m}")
            if m == "turn/completed":
                print(f"terminal {tag}: turnId={tid} terminal={prm.get('terminal')}")
                done.add(sid)
    except asyncio.TimeoutError:
        print("!! 30s timeout waiting terminals; done=", done)

    # 交錯判定:事件序列裡 A、B 是否互相穿插
    seq = [o.split(":")[0] for o in order if o[0] in "AB"]
    switches = sum(1 for i in range(1, len(seq)) if seq[i] != seq[i-1])
    print("event order:", " ".join(order))
    print(f"Q3 verdict: switches={switches} ({'INTERLEAVED — 真並行' if switches >= 2 else '順序化(server 串行跑 turn)'})")
    errs = [r["frame"] for r in p.frames
            if r["dir"] == "rx" and isinstance(r["frame"], dict) and r["frame"].get("error")]
    print("errors seen:", json.dumps(errs) if errs else "none")
    print("fixture:", p.fixture)
    p.proc.stdin.close(); await asyncio.sleep(1)


asyncio.run(main())
