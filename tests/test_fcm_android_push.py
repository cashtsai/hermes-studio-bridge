"""⑥-1 Android 推播(FCM)驗收(repo 慣例:python3 tests/test_fcm_android_push.py)。

守的是「加了第二家不准動到第一家」這件事 —— 每一條都是會悄悄把 iOS 推播
弄死的那種:

1. 憑證缺席 → `fcm_configured()` False、bridge 照常啟動、Android 裝置整批
   **skip 而不是 failure**(自架者只配一家是常態)。
2. `platform` 真的分派:ios→APNs、android→FCM,**不交叉**。
   platform 缺席/空字串退 `"ios"`(Android 進來之前這張表的全部內容)。
3. `_fcm_data`:FCM v1 的 data 只收 string→string,不轉就是整則 400。
4. 死 token 只剪 404 UNREGISTERED;**400 INVALID_ARGUMENT 不剪** ——
   它同時是「payload 寫錯」的回應,當死 token 會在一次格式失誤裡把整批
   Android 裝置清光,而且無聲。
5. h2 缺席只擋 APNs。照搬原本的整段 short-circuit 會讓一台缺 h2 的主機
   連 Android 都推不出去,而那個原因跟 Android 一點關係都沒有。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import

if __name__ != "__main__":
    import unittest as _unittest

    raise _unittest.SkipTest(
        "腳本式驗收,module 層即執行 + sys.exit,需獨立行程:"
        "python3 tests/test_fcm_android_push.py"
    )

import asyncio
import json
import os
import sqlite3
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="fcm-canon-")
os.environ["POCKET_CANON_DB"] = os.path.join(_TMP, "canonical.db")
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
# 兩家都先「缺憑證」:APNs 指到不存在的 .p8,FCM 指到不存在的 JSON。
os.environ["APNS_KEY_PATH"] = os.path.join(_TMP, "no-such-key.p8")
os.environ["POCKET_FCM_SA_PATH"] = os.path.join(_TMP, "no-such-sa.json")
os.environ.pop("POCKET_FCM_PROJECT_ID", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


client = TestClient(bridge.app)
AUTH = {"Authorization": "Bearer " + os.environ["BRIDGE_TOKEN"]}


def _reset_fcm_caches():
    bridge._fcm_sa_cache[0], bridge._fcm_sa_cache[1] = None, 0.0
    bridge._fcm_token_cache[0], bridge._fcm_token_cache[1] = None, 0.0
    bridge._fcm_disabled_logged[0] = False


# ── 1. 憑證缺席 ─────────────────────────────────────────────────────────────
check("import 成功(缺 FCM 憑證不影響啟動)", hasattr(bridge, "app"))
check("fcm_configured() False", bridge.fcm_configured() is False)
check("缺憑證時 project_id 為空", bridge.fcm_project_id() == "")

apns_calls, fcm_calls = [], []


async def _mock_apns(token, title, body, data=None, **kwargs):
    apns_calls.append({"token": token, "title": title, "body": body})
    return 200, ""


_fcm_result = [200, ""]


async def _mock_fcm(token, title, body, data=None, **kwargs):
    fcm_calls.append({"token": token, "title": title, "body": body, "data": data})
    return _fcm_result[0], _fcm_result[1]


bridge._apns_send = _mock_apns
bridge._fcm_send = _mock_fcm

r = client.post("/app/v1/push/register", headers=AUTH,
                json={"token": "tok-droid", "platform": "android"})
check("Android 註冊 200", r.status_code == 200)
check("register 逐平台回報 push_configured",
      r.json().get("push_configured") == {"ios": False, "android": False})

res = asyncio.run(bridge.push_notify("t", "b"))
check("兩家都沒配 → 整段 disabled(與加 FCM 之前一模一樣)",
      res.get("disabled") is True)
check("兩家都沒配不碰任何 sender", apns_calls == [] and fcm_calls == [])

# ── 2. 只配 FCM:Android 推得出去、iOS 整批 skip ─────────────────────────────
_SA = os.path.join(_TMP, "sa.json")
with open(_SA, "w") as f:
    json.dump({"client_email": "svc@example.iam.gserviceaccount.com",
               "private_key": "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n",
               "project_id": "pocket-test",
               "token_uri": "https://oauth2.googleapis.com/token"}, f)
os.environ["POCKET_FCM_SA_PATH"] = _SA
bridge.FCM_SA_PATH = _SA
_reset_fcm_caches()
check("憑證就位 → fcm_configured() True", bridge.fcm_configured() is True)
check("project_id 從服務帳號 JSON 讀", bridge.fcm_project_id() == "pocket-test")

client.post("/app/v1/push/register", headers=AUTH,
            json={"token": "tok-ios", "platform": "ios"})
apns_calls.clear(); fcm_calls.clear()
res = asyncio.run(bridge.push_notify("hi", "body"))
check("只配 FCM:Android 收到一則", [c["token"] for c in fcm_calls] == ["tok-droid"])
check("只配 FCM:APNs 一則都沒送", apns_calls == [])
check("只配 FCM:iOS 算 skipped 不算 failure",
      res["sent"] == 1 and res["skipped"] == 1 and res["failures"] == [])

# ── 3. 兩家都配:照 platform 分派,不交叉 ───────────────────────────────────
bridge.apns_configured = lambda: True
bridge._push_http2_problem = lambda: None
apns_calls.clear(); fcm_calls.clear()
res = asyncio.run(bridge.push_notify("hi", "body"))
check("兩家都配:各收到自己那台",
      [c["token"] for c in apns_calls] == ["tok-ios"]
      and [c["token"] for c in fcm_calls] == ["tok-droid"])
check("兩家都配:sent=2 skipped=0", res["sent"] == 2 and res["skipped"] == 0)

# platform 缺席 → 退 ios(Android 進來之前這張表的全部內容)。
con = sqlite3.connect(os.environ["POCKET_CANON_DB"])
con.execute("INSERT OR REPLACE INTO devices(token,platform,created_at) VALUES(?,?,?)",
            ("tok-legacy", "", 0.0))
con.commit(); con.close()
apns_calls.clear(); fcm_calls.clear()
asyncio.run(bridge.push_notify("hi", "body"))
check("platform 空字串退 ios(不准被當成 Android)",
      "tok-legacy" in [c["token"] for c in apns_calls]
      and "tok-legacy" not in [c["token"] for c in fcm_calls])

# ── 4. h2 缺席只擋 APNs ─────────────────────────────────────────────────────
bridge._push_http2_problem = lambda: "缺 h2 套件"
apns_calls.clear(); fcm_calls.clear()
res = asyncio.run(bridge.push_notify("hi", "body"))
check("h2 缺席:Android 照推", [c["token"] for c in fcm_calls] == ["tok-droid"])
check("h2 缺席:iOS 整批 skip、不碰 APNs", apns_calls == [] and res["sent"] == 1)
bridge._push_http2_problem = lambda: None

# ── 5. 死 token ─────────────────────────────────────────────────────────────
check("404 UNREGISTERED = 死 token",
      bridge._fcm_token_dead(404, '{"error":{"status":"UNREGISTERED"}}') is True)
check("400 INVALID_ARGUMENT 不剪(那是 payload 寫錯)",
      bridge._fcm_token_dead(400, '{"error":{"status":"INVALID_ARGUMENT"}}') is False)
check("404 但不是 UNREGISTERED 也不剪",
      bridge._fcm_token_dead(404, '{"error":{"status":"NOT_FOUND"}}') is False)
check("200 不是死 token", bridge._fcm_token_dead(200, "") is False)

_fcm_result[0], _fcm_result[1] = 404, '{"error":{"status":"UNREGISTERED"}}'
asyncio.run(bridge.push_notify("hi", "body"))
check("UNREGISTERED 把 token 從 devices 表剪掉",
      "tok-droid" not in bridge._devices())
_fcm_result[0], _fcm_result[1] = 200, ""

# ── 6. _fcm_data 轉型 ───────────────────────────────────────────────────────
d = bridge._fcm_data({"s": "x", "i": 7, "f": 1.5, "b_true": True, "b_false": False,
                      "none": None, "obj": {"k": "v"}, "arr": [1, 2]})
check("字串原樣", d["s"] == "x")
check("數字轉字串", d["i"] == "7" and d["f"] == "1.5")
check("布林轉小寫字串(不是 'True')",
      d["b_true"] == "true" and d["b_false"] == "false")
check("None 丟掉(不要送出字串 'None')", "none" not in d)
check("巢狀結構轉 JSON 字串",
      json.loads(d["obj"]) == {"k": "v"} and json.loads(d["arr"]) == [1, 2])
check("全部的值都是 str(FCM v1 的硬性要求)",
      all(isinstance(v, str) for v in d.values()))
check("_fcm_data(None) 回空 dict", bridge._fcm_data(None) == {})

print()
if fails:
    print(f"✗ {len(fails)} check(s) failed: " + ", ".join(fails))
    sys.exit(1)
print("✓ all checks passed")
