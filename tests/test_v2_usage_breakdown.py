"""用量拆分(工單 #30 P1-3)的守門。

Console 頂部原本只有一行「今日總計」—— 而且**它根本沒在顯示**:前端讀
`d.cost_usd`/`d.tokens`,`/app/v1/usage` 回的卻是 `{codex, claude}`,沒有一個
欄位對得上。這一檔盯拆分後的三件事:

1. **分桶發生在累加的時候**,不是事後再掃一次 transcript。分桶的鍵用
   transcript 自己的 `timestamp`,**不是** `now()` —— 增量讀取可能在幾天後才
   補讀到舊行,用 now() 會把上週的用量算進今天。
2. **趨勢補零**。沒有補零的話「那天沒跑」會被整根跳過,而那正是趨勢圖的重點。
3. **誠實面一定在**:花費是估算、只涵蓋 cc2。少一家不等於那家沒花錢。
"""
import _isolation  # noqa: F401
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="v2-usage-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import bridge  # noqa: E402


def _line(mid, model, ts, inp=10, out=5, cr=0, cw=0):
    return json.dumps({
        "type": "assistant", "timestamp": ts,
        "message": {"id": mid, "model": model,
                    "usage": {"input_tokens": inp, "output_tokens": out,
                              "cache_read_input_tokens": cr,
                              "cache_creation_input_tokens": cw}},
    })


def _local_iso(d: date, hour: int = 12) -> str:
    """本機某天的某個小時 → transcript 用的 UTC ISO 時間戳。
    測試不能硬寫 UTC 字串:跑在 UTC+13 與 UTC-11 的機器上會落到不同的本地日。"""
    local = datetime(d.year, d.month, d.day, hour).astimezone()
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestDayKey(unittest.TestCase):
    def test_local_day_not_utc_day(self):
        """使用者問的是「我今天燒了多少」。台北 08:00 之前的事在 UTC 還算昨天,
        切 UTC 會讓一整個早上的用量掛在前一天的柱子上。"""
        today = date.today()
        self.assertEqual(bridge._cc_cum_day_key(_local_iso(today, 1)),
                         today.strftime("%Y-%m-%d"))
        self.assertEqual(bridge._cc_cum_day_key(_local_iso(today, 23)),
                         today.strftime("%Y-%m-%d"))

    def test_unparseable_is_empty_not_today(self):
        """解不動就不進日桶。塞進「今天」會讓壞時間戳污染今日數字。"""
        for bad in ("", None, "not-a-time", 12345):
            self.assertEqual(bridge._cc_cum_day_key(bad), "")


class TestIngestBuckets(unittest.TestCase):
    def _st(self, lines):
        st = bridge._cc_cum_state_new()
        for line in lines:
            bridge._cc_cum_ingest_line(st, line)
        return st

    def test_split_by_model_and_day(self):
        today, yday = date.today(), date.today() - timedelta(days=1)
        st = self._st([
            _line("m1", "claude-opus-5", _local_iso(today), inp=100, out=10),
            _line("m2", "claude-opus-5", _local_iso(today), inp=200, out=20),
            _line("m3", "claude-haiku-5", _local_iso(yday), inp=7, out=3),
        ])
        self.assertEqual(st["by_model"]["claude-opus-5"]["input"], 300)
        self.assertEqual(st["by_model"]["claude-haiku-5"]["input"], 7)
        self.assertEqual(st["by_day"][today.strftime("%Y-%m-%d")]["input"], 300)
        self.assertEqual(st["by_day"][yday.strftime("%Y-%m-%d")]["input"], 7)
        # 總計不能因為分桶而重複計算
        self.assertEqual(st["input"], 307)

    def test_dedupe_applies_to_buckets_too(self):
        """streamed/retried turn 會把同一則 usage 重複寫進 log。去重只做在總計、
        漏掉桶的話拆分會比總計還大 —— 使用者看到「依模型加起來 > 總計」。"""
        line = _line("same", "claude-opus-5", _local_iso(date.today()), inp=50)
        st = self._st([line, line, line])
        self.assertEqual(st["input"], 50)
        self.assertEqual(st["by_model"]["claude-opus-5"]["input"], 50)
        self.assertEqual(sum(b["input"] for b in st["by_day"].values()), 50)

    def test_missing_model_is_bucketed_as_unknown_not_dropped(self):
        st = self._st([_line("m1", None, _local_iso(date.today()), inp=9)])
        self.assertEqual(st["by_model"]["unknown"]["input"], 9)

    def test_bad_timestamp_still_counts_in_total_and_model(self):
        """寧可少一根柱子,不要把它算到錯的一天 —— 但總計與模型桶不能跟著丟。"""
        st = self._st([_line("m1", "claude-opus-5", "garbage", inp=11)])
        self.assertEqual(st["input"], 11)
        self.assertEqual(st["by_model"]["claude-opus-5"]["input"], 11)
        self.assertEqual(st["by_day"], {})

    def test_day_bucket_is_capped(self):
        st = bridge._cc_cum_state_new()
        base = date.today() - timedelta(days=400)
        for i in range(bridge._CC_CUM_DAY_CAP + 25):
            bridge._cc_cum_ingest_line(
                st, _line(f"m{i}", "claude-opus-5", _local_iso(base + timedelta(days=i))))
        self.assertLessEqual(len(st["by_day"]), bridge._CC_CUM_DAY_CAP)
        # 丟的要是最舊的那些,不是最新的
        self.assertIn((base + timedelta(days=bridge._CC_CUM_DAY_CAP + 24)
                       ).strftime("%Y-%m-%d"), st["by_day"])


class TestIncrementalReaderStillWorks(unittest.TestCase):
    """`_cc_cum_usage_cached` 的對外形狀一位元不准變 —— 它的輸出會進**每一列**
    session row 的 meta,多吐分桶明細會讓列表熱路徑每列多揹幾 KB。"""

    def test_public_shape_has_no_buckets(self):
        path = os.path.join(_TMP, "cum.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_line("m1", "claude-opus-5", _local_iso(date.today())) + "\n")
        bridge._cc_cum_cache.clear()
        out = bridge._cc_cum_usage_cached(path)
        self.assertIsNotNone(out)
        self.assertNotIn("by_model", out)
        self.assertNotIn("by_day", out)
        self.assertEqual(out["model"], "claude-opus-5")

    def test_appending_keeps_accumulating(self):
        path = os.path.join(_TMP, "cum2.jsonl")
        today = _local_iso(date.today())
        with open(path, "w", encoding="utf-8") as f:
            f.write(_line("a", "claude-opus-5", today, inp=100) + "\n")
        bridge._cc_cum_cache.clear()
        first = bridge._cc_cum_state_cached(path)
        self.assertEqual(first["input"], 100)
        with open(path, "a", encoding="utf-8") as f:
            f.write(_line("b", "claude-opus-5", today, inp=50) + "\n")
        os.utime(path, (first["mtime"] + 2, first["mtime"] + 2))
        second = bridge._cc_cum_state_cached(path)
        self.assertEqual(second["input"], 150)
        self.assertEqual(second["by_model"]["claude-opus-5"]["input"], 150)

    def test_stale_cache_without_buckets_is_recomputed(self):
        """升級前留在記憶體裡的舊格式狀態(沒有 by_day)不能讓新欄位 KeyError。"""
        path = os.path.join(_TMP, "cum3.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_line("a", "claude-opus-5", _local_iso(date.today())) + "\n")
        bridge._cc_cum_cache[path] = {"offset": 0, "mtime": -1.0, "seen": set(),
                                      "carry": "", "input": 0, "output": 0,
                                      "cache_read": 0, "cache_write": 0,
                                      "cost": 0.0, "priced": 0, "model": None}
        st = bridge._cc_cum_state_cached(path)
        self.assertIn("by_day", st)
        self.assertEqual(st["input"], 10)


class TestTrend(unittest.TestCase):
    def test_zero_filled_oldest_first(self):
        today = date.today()
        by_day = {today.strftime("%Y-%m-%d"): {"input": 5, "output": 0,
                                               "cache_read": 0, "cache_write": 0,
                                               "cost": 0.0, "priced": 0}}
        trend = bridge._usage_trend(by_day, 7)
        self.assertEqual(len(trend), 7)
        self.assertEqual(trend[-1]["date"], today.strftime("%Y-%m-%d"))
        self.assertEqual(trend[-1]["tokens"], 5)
        self.assertTrue(all(d["tokens"] == 0 for d in trend[:-1]),
                        "沒跑的那天要補零,不能整根跳過")
        self.assertEqual([d["date"] for d in trend],
                         sorted(d["date"] for d in trend), "舊→新")

    def test_cost_only_reported_when_priced(self):
        """沒有單價的模型不准吐 `cost_usd: 0` —— 0 元會被讀成「免費」。"""
        by_day = {date.today().strftime("%Y-%m-%d"):
                  {"input": 5, "output": 0, "cache_read": 0, "cache_write": 0,
                   "cost": 0.0, "priced": 0}}
        self.assertNotIn("cost_usd", bridge._usage_trend(by_day, 1)[0])


class TestBucketPublic(unittest.TestCase):
    def test_cache_tokens_count_toward_the_total(self):
        """cache_read 一樣是讀進模型的 token,只是便宜。漏掉它會讓長對話的
        數字看起來莫名其妙地小。"""
        b = {"input": 10, "output": 5, "cache_read": 1000, "cache_write": 20,
             "cost": 0.0, "priced": 0}
        self.assertEqual(bridge._usage_bucket_public(b)["tokens"], 1035)


class TestEndpoint(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app)
        self.auth = {"Authorization": f"Bearer {bridge.BRIDGE_TOKEN}"}

    def _get(self, qs="", collected=([], {}, {})):
        with patch.object(bridge, "_usage_collect_cc2", lambda: collected):
            return self.client.get(f"/app/v2/usage/breakdown?{qs}", headers=self.auth)

    def test_requires_auth(self):
        self.assertIn(self.client.get("/app/v2/usage/breakdown").status_code,
                      (401, 403))

    def test_gaps_are_always_present(self):
        body = self._get().json()
        self.assertTrue(body["gaps"], "只涵蓋 cc2 / 花費是估算,兩條都要講")
        self.assertIs(body["cost_is_estimate"], True)
        self.assertEqual(len(body["trend"]), 7)

    def test_sessions_sorted_by_tokens_desc(self):
        rows = [{"session_id": "cc2:a", "tokens": 10},
                {"session_id": "cc2:b", "tokens": 900}]
        body = self._get(collected=(rows, {}, {})).json()
        self.assertEqual([r["session_id"] for r in body["by_session"]],
                         ["cc2:b", "cc2:a"])
        self.assertEqual(body["total"]["tokens"], 910)

    def test_days_is_clamped(self):
        self.assertEqual(len(self._get("days=1").json()["trend"]), 1)
        self.assertEqual(len(self._get("days=999").json()["trend"]), 30)
        self.assertEqual(len(self._get("days=0").json()["trend"]), 1)

    def test_collector_failure_is_empty_not_500(self):
        def boom():
            raise RuntimeError("registry 壞掉")
        with patch.object(bridge, "_usage_collect_cc2", boom):
            r = self.client.get("/app/v2/usage/breakdown", headers=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["by_session"], [])
        self.assertTrue(r.json()["gaps"])


if __name__ == "__main__":
    unittest.main()
