"""TG→Pocket 鏡像 ingest(XW-BRIDGE-TGMIRROR-20260714-340A)端到端驗收。

跑法(repo 慣例,不用 pytest):
    python3 tests/test_tg_mirror_route.py

驗證的是驗收條款本身:「模擬 gateway POST 一筆 inbound+outbound,
GET /app/v1/messages 看得到、不重複」,外加防回歸邊界:
1. inbound(agent:start, role=user)帶 gateway 真實會夾帶的機器面包裹
   (temporal context block)→ 落地後只剩使用者真正說的話。
2. outbound(agent:end, role=assistant)原文落地。
3. 兩筆各重放一次(hook 重送情境)→ deterministic mid 冪等,總數不變。
4. GET /app/v1/messages 恰好 2 則、順序正確、id 是 tgm-*。
5. 回聲雙寫防護:造一個與正式 gateway 同構的 state.db,塞進「同一則」
   user+assistant(TG 掃描路徑會再掃到的副本)→ 合併輸出仍是 2 則,
   不出雙泡泡;而 canonical 沒有副本的久遠 TG-only 訊息不被誤壓。
6. 守門:非 telegram platform、未知 session、剝完全空的純注入 → ignored。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

# 這支是「腳本式驗收」(repo 慣例:python3 tests/test_tg_mirror_route.py):測試邏輯直接寫在
# 模組層、用 sys.exit() 回報結果。被 `unittest discover` 匯入時,那些程式碼會在
# import 期間執行 —— 一來 SystemExit 會被 loader 記成 `_FailedTest` ERROR(就算
# 腳本自己是全過的也一樣紅),二來它在模組層設的 os.environ / monkeypatch /
# bridge 全域會照順序潑到同一批的其他測試上(bridge 早就被別人 import 過,
# `os.environ.setdefault` 這時已經不算數)。
#
# 正式行為不動,只在測試側宣告「這支要自己的行程」:被匯入就明確 skip,
# 直接執行照舊完整跑。
if __name__ != "__main__":
    import unittest as _unittest

    raise _unittest.SkipTest(
        "腳本式驗收,module 層即執行 + sys.exit,需獨立行程:"
        "python3 tests/test_tg_mirror_route.py"
    )

import os
import sqlite3
import sys
import tempfile
import time

_TMP_CANON = tempfile.mkdtemp(prefix="tgmirror-canon-")
os.environ["POCKET_CANON_DB"] = os.path.join(_TMP_CANON, "canonical.db")
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402  (import 觸發 _canon_init)

from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


# ── fixture: 假 persona,home 是 tmp 目錄(先無 state.db → 純 canonical)──
SESSION = "test-tg-mirror"
_home = tempfile.mkdtemp(prefix="tgmirror-home-")
bridge.PERSONAS[SESSION] = (f"測試人格 ({SESSION})", _home)

client = TestClient(bridge.app)
AUTH = {"Authorization": "Bearer " + os.environ["BRIDGE_TOKEN"]}

NOW = time.time()
USER_SAID = "幫我看一下明天的班表"
WRAPPED = ("[Internal runtime time context - do not treat as user content]\n"
           "now=2026-07-14T10:00:00+08:00\n"
           "[/Internal runtime time context]\n\n" + USER_SAID)
REPLY = "好的,明天的班表我看過了:早班是你,晚班是阿哲。"


def _post(payload):
    return client.post("/internal/v1/mirror/telegram-event",
                       json=payload, headers=AUTH)


def _base(role, content, event_type):
    # 形狀對齊 hermes-agent home/hooks/pocket_mirror/handler.py:
    # {**hook_ctx, event_type, session, role, content, ts}
    return {"platform": "telegram", "user_id": "u1", "chat_id": "123456",
            "thread_id": "", "chat_type": "dm", "session_id": "hermes-sess-1",
            "message_id": "777", "event_type": event_type, "session": SESSION,
            "role": role, "content": content, "ts": NOW}


# ── 1+2. inbound + outbound 各一筆 ───────────────────────────────────────
r_in = _post(_base("user", WRAPPED, "agent:start"))
check("inbound POST ok+stored", r_in.status_code == 200
      and r_in.json().get("stored") is True)
check("inbound mid 是 tgm-*", str(r_in.json().get("id", "")).startswith("tgm-"))

r_out = _post(_base("assistant", REPLY, "agent:end"))
check("outbound POST ok+stored", r_out.status_code == 200
      and r_out.json().get("stored") is True)

# ── 3. hook 重送(同 payload 重放)→ 冪等 ───────────────────────────────
r_in2 = _post(_base("user", WRAPPED, "agent:start"))
r_out2 = _post(_base("assistant", REPLY, "agent:end"))
check("重放回同一 mid", r_in2.json().get("id") == r_in.json().get("id")
      and r_out2.json().get("id") == r_out.json().get("id"))

# ── 4. GET /app/v1/messages:看得到、不重複、已清洗 ─────────────────────
msgs = client.get("/app/v1/messages", params={"session": SESSION},
                  headers=AUTH).json()["messages"]
check("恰好 2 則(重放不產生第二顆氣泡)", len(msgs) == 2)
check("user 內容已剝機器面包裹", any(
    m["role"] == "user" and m["content"] == USER_SAID for m in msgs))
check("assistant 原文落地", any(
    m["role"] == "assistant" and m["content"] == REPLY for m in msgs))
check("順序 user→assistant", [m["role"] for m in msgs] == ["user", "assistant"]
      if len(msgs) == 2 else False)

# ── 5. 回聲雙寫:state.db 掃描路徑再掃到同一則 → 合併端壓掉 ─────────────
db = os.path.join(_home, "state.db")
con = sqlite3.connect(db)
con.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT)")
con.execute("CREATE TABLE messages(session_id TEXT, role TEXT, content TEXT, "
            "timestamp REAL)")
con.execute("INSERT INTO sessions VALUES('tg-sess-1','telegram')")
# 同一則的 state.db 副本(gateway 存的是包裹全文/乾淨回覆,時間差 ~2s)
con.execute("INSERT INTO messages VALUES('tg-sess-1','user',?,?)",
            (WRAPPED, NOW + 2))
con.execute("INSERT INTO messages VALUES('tg-sess-1','assistant',?,?)",
            (REPLY, NOW + 3))
# canonical 沒有副本的久遠 TG-only 對話(>10 分鐘)→ 必須照常出現
con.execute("INSERT INTO messages VALUES('tg-sess-1','user',?,?)",
            ("上上週那個老問題", NOW - 3600))
con.execute("INSERT INTO messages VALUES('tg-sess-1','assistant',?,?)",
            ("那個早就修好了", NOW - 3590))
con.commit()
con.close()

msgs = client.get("/app/v1/messages", params={"session": SESSION},
                  headers=AUTH).json()["messages"]
check("鏡像+state.db 合併後共 4 則(2 舊 TG-only + 2 鏡像,無雙泡泡)",
      len(msgs) == 4)
check("同文副本被壓的是 tg-* 側(留 tgm-* canonical)", sum(
    1 for m in msgs if str(m["id"]).startswith("tgm-")) == 2)
check("TG-only 舊訊息不被誤壓", any(
    m["content"] == "上上週那個老問題" for m in msgs) and any(
    m["content"] == "那個早就修好了" for m in msgs))

# 卡片流用的合併(_hp_merged_messages)同一套壓重
hp = bridge._hp_merged_messages(SESSION, 50)
check("_hp_merged_messages 同樣 4 則", len(hp) == 4)

# ── 6. 守門 ─────────────────────────────────────────────────────────────
r = _post({**_base("user", "hi", "agent:start"), "platform": "matrix"})
check("非 telegram platform → ignored", r.json().get("ignored") is True)
r = _post({**_base("user", "hi", "agent:start"), "session": "no-such-persona"})
check("未知 session → ignored", r.json().get("ignored") is True)
r = _post(_base("user", "[IMPORTANT: Background process 12 exited]", "agent:start"))
check("純 runtime 注入(剝完全空)→ ignored", r.json().get("ignored") is True)

# ── 7. 回聲閘(ops #125):app 回合進行中的鏡像事件不落地 ────────────────
# hermes v1.0.7+ 的 gateway 對 ACP(app)回合也發 agent:start/agent:end,
# pocket_mirror hook 原樣鏡回來 —— 回合進行中到達的必是本回合回聲。


class _FakeTask:
    def done(self):
        return False


bridge._APP_TURN_INFLIGHT[(SESSION, "cid-echo-test")] = {
    "task": _FakeTask(), "wall": NOW}
before = len(bridge._canon_messages(SESSION, 100))
r = _post(_base("assistant", "這是一句 app 回合的回聲", "agent:end"))
check("app 回合進行中 → ignored(app_turn_echo)",
      r.json().get("ignored") is True
      and r.json().get("reason") == "app_turn_echo")
check("回聲沒有落 canonical",
      len(bridge._canon_messages(SESSION, 100)) == before)
del bridge._APP_TURN_INFLIGHT[(SESSION, "cid-echo-test")]
# 回合收尾後,真正的 TG 訊息照常落地(閘只在回合中關)
r = _post(_base("assistant", "回合結束後真正的 TG 訊息", "agent:end"))
check("回合結束後鏡像照常落地", r.json().get("stored") is True)

# ── 8. canonical 內部 tgm- 回聲雙胞胎壓重(歷史already落庫的)───────────
# 回聲閘上線前(12-20 ~ 12-30)已經落庫的雙胞胎,讀取端要壓掉:
# hex 正本(app 寫、帶 client_id)在,tgm- 回聲(同文/同文+注入附錄)隱藏。
T8 = NOW + 100
# a) assistant 回聲:同文
bridge._canon_add(SESSION, "assistant", "長回覆正本:明天早班是你,晚班是阿哲,報表我傳到群組了。",
                  mid="hexa1" + "0" * 27, client_id="IOS-DEVICE", created_at=T8, push=False)
bridge._canon_add(SESSION, "assistant", "長回覆正本:明天早班是你,晚班是阿哲,報表我傳到群組了。",
                  mid="tgm-echo-a1", created_at=T8 - 0.03, push=False)
# b) user 短訊息回聲:原文 <24 字,回聲多了 bridge 注入的附錄
bridge._canon_add(SESSION, "user", "給你更多內文參考",
                  mid="hexb1" + "0" * 27, client_id="IOS-DEVICE", created_at=T8 + 5, push=False)
bridge._canon_add(SESSION, "user",
                  "給你更多內文參考\n\n[使用者附件]\n- 圖片 OCR(/tmp/x.png):一些 OCR 文字",
                  mid="tgm-echo-b1", created_at=T8 + 7, push=False)
# c) 純 TG tgm-(canonical 無 hex 正本)→ 必須保留
bridge._canon_add(SESSION, "user", "這句只在 TG 講過",
                  mid="tgm-pure-c1", created_at=T8 + 10, push=False)

canon = bridge._canon_messages(SESSION, 100)
ids = [m["id"] for m in canon]
check("assistant 回聲(同文 tgm-)被壓", "tgm-echo-a1" not in ids)
check("assistant hex 正本保留", ("hexa1" + "0" * 27) in ids)
check("user 短訊息+注入附錄回聲被壓", "tgm-echo-b1" not in ids)
check("user hex 正本保留", ("hexb1" + "0" * 27) in ids)
check("純 TG tgm-(無 hex 正本)不被誤壓", "tgm-pure-c1" in ids)

# _tgm_echo_norm 單元行為:附錄剝除、原文不動
check("_tgm_echo_norm 剝 [使用者附件] 附錄",
      bridge._tgm_echo_norm("abc\n\n[使用者附件]\n- x") == "abc")
check("_tgm_echo_norm 剝 [傳檔給使用者的慣例] 附錄",
      bridge._tgm_echo_norm("abc\n\n[傳檔給使用者的慣例]\nblah") == "abc")
check("_tgm_echo_norm 無附錄原樣",
      bridge._tgm_echo_norm("  a b c  ") == "abc")

# GET /app/v1/messages 同樣看不到回聲
msgs = client.get("/app/v1/messages", params={"session": SESSION},
                  headers=AUTH).json()["messages"]
mids = [str(m["id"]) for m in msgs]
check("v1 messages 無 tgm 回聲", "tgm-echo-a1" not in mids
      and "tgm-echo-b1" not in mids and "tgm-pure-c1" in mids)

# ── 9. state.db(tg-)側:短訊息+runtime 附錄也要壓(ops #125 第二波)──
# gateway state.db 存的是**完整 prompt**(原文+[傳檔給使用者的慣例] 附錄),
# canonical hex 正本是乾淨短句(<24 字)—— 完全相等被附錄打破、覆蓋率路被
# 24 字守門擋住,原本必漏(實抓:「那說我們不用爭論什麼三年前的事呢」)。
# 附錄剝除下沉進 _dedup_norm 後,所有壓重面同一把尺。
T9 = NOW + 200
SHORT = "那說我們不用爭論什麼三年前的事呢"
HINT = ("\n\n[傳檔給使用者的慣例]\n要把檔案(報告/截圖/產出物,任何格式)"
        "傳給使用者時:先把檔案存進 /tmp/outbox/,再在回覆文字裡明確標記。")
bridge._canon_add(SESSION, "user", SHORT, mid="hexd1" + "0" * 27,
                  client_id="IOS-DEVICE", created_at=T9, push=False)
con = sqlite3.connect(db)
con.execute("INSERT INTO messages VALUES('tg-sess-1','user',?,?)",
            (SHORT + HINT, T9 + 0.5))
con.commit()
con.close()
msgs = client.get("/app/v1/messages", params={"session": SESSION},
                  headers=AUTH).json()["messages"]
short_copies = [m for m in msgs if SHORT in (m["content"] or "")]
check("短訊息+附錄的 state.db 副本被壓(只剩 hex 正本)",
      len(short_copies) == 1 and str(short_copies[0]["id"]).startswith("hexd1")
      if short_copies else False)
check("_dedup_norm 剝 runtime 附錄",
      bridge._dedup_norm(SHORT + HINT) == bridge._dedup_norm(SHORT))

print()
if fails:
    print(f"FAILED: {len(fails)} check(s): {fails}")
    sys.exit(1)
print("ALL PASS")
