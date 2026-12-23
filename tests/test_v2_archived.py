"""封存清單端點(工單 #30 P1-2)的守門。

封存原本是**單程票**:按下去那條會話就從清單消失,而「解除封存」雖然一直都在
(`POST …/archive` 收 `{"archived": false}`),卻沒有任何地方列得出「我封存過
哪些」。這一檔盯三件事:

1. **`/app/v2/archived` 只回封存列**。這正是不沿用
   `GET /app/v2/sessions?archived=true` 的理由 —— 後者的 `archived` 參數只被
   cc2 那一段看,其餘 provider 照樣無條件把**活著的**列塞進去,拿它當封存
   清單會在「已封存」區畫出一堆根本沒封存的會話。
2. **四家 SDK provider 的 `list_sessions(archived_only)` 互為反面**。
   預設列未封存、`True` 列封存,兩邊不准同時出現同一列,也不准同時漏掉。
3. **缺格要指名**。列不出封存的 provider 必須出現在 `gaps` 並附理由
   (同 `_V2_SESSION_OPS` 的 `_V2_OPS_KNOWN_GAPS` 紀律:沒理由的缺格是債)。
"""
import _isolation  # noqa: F401
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="v2-archived-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import bridge  # noqa: E402
import gemini_provider  # noqa: E402
import grok_sdk  # noqa: E402
import muse_sdk  # noqa: E402
import opencode_sdk  # noqa: E402

_SDK_MODULES = (gemini_provider, grok_sdk, opencode_sdk, muse_sdk)


class TestListSessionsArchivedOnly(unittest.TestCase):
    """四家的名錄形狀一致 → 用同一組斷言掃過去。各寫一份的下場就是
    下一次加欄位時有三家跟上、一家忘記。"""

    ROWS = {
        "live": {"id": "live", "title": "活著的", "last": 200.0},
        "old": {"id": "old", "title": "封存的", "last": 100.0, "archived": True},
    }

    def test_default_hides_archived_and_flag_shows_only_archived(self):
        for mod in _SDK_MODULES:
            with self.subTest(module=mod.__name__), \
                 patch.object(mod, "_load_sessions", lambda: dict(self.ROWS)):
                live = [r["id"] for r in mod.list_sessions()]
                arch = [r["id"] for r in mod.list_sessions(True)]
                self.assertEqual(live, ["live"], "預設不列封存")
                self.assertEqual(arch, ["old"], "archived_only 只列封存")
                self.assertEqual(set(live) & set(arch), set(),
                                 "同一列不准兩邊都出現")

    def test_partition_is_total(self):
        """兩邊加起來要等於全部 —— 漏掉的列會變成「看不到也找不回來」。"""
        rows = {f"s{i}": {"id": f"s{i}", "last": float(i),
                          **({"archived": True} if i % 3 == 0 else {})}
                for i in range(9)}
        for mod in _SDK_MODULES:
            with self.subTest(module=mod.__name__), \
                 patch.object(mod, "_load_sessions", lambda: dict(rows)):
                got = {r["id"] for r in mod.list_sessions()} | \
                      {r["id"] for r in mod.list_sessions(True)}
                self.assertEqual(got, set(rows))

    def test_truthiness_not_identity(self):
        """`archived` 在舊檔案裡可能是 0/1/"" 而不是 bool —— 用 `bool()` 比較,
        不是 `is True`。否則舊名錄的封存列會兩邊都不出現。"""
        rows = {"a": {"id": "a", "archived": 1}, "b": {"id": "b", "archived": 0},
                "c": {"id": "c", "archived": ""}}
        for mod in _SDK_MODULES:
            with self.subTest(module=mod.__name__), \
                 patch.object(mod, "_load_sessions", lambda: dict(rows)):
                self.assertEqual([r["id"] for r in mod.list_sessions(True)], ["a"])
                self.assertEqual(sorted(r["id"] for r in mod.list_sessions()),
                                 ["b", "c"])


class TestArchivedGaps(unittest.TestCase):
    def test_every_gap_has_a_reason(self):
        self.assertTrue(bridge._V2_ARCHIVED_GAPS)
        for provider, reason in bridge._V2_ARCHIVED_GAPS.items():
            self.assertTrue(reason.strip(), f"{provider} 的缺格沒有理由")

    def test_gaps_and_listers_do_not_overlap(self):
        """同一家不能「既列得出來、又宣告列不出來」—— 那表示有人加了實作卻
        忘了把缺格拿掉,清單底下會永遠掛一條假的「不支援」。"""
        listers = ({p for p, _g, _m in bridge._V2_ARCHIVED_SDK}
                   # cc2 與 delegation 是 inline 列法(不走 _V2_ARCHIVED_SDK
                   # 名錄表):cc2 讀 registry、delegation 讀 delegations 表
                   # (_delegation_archived_v2_rows,工單 #36)。
                   | {"cc2", "delegation"})
        self.assertEqual(listers & set(bridge._V2_ARCHIVED_GAPS), set())

    def test_every_archive_capable_provider_is_listed_or_excused(self):
        """`_V2_SESSION_OPS["archive"]` 有格 = 封得起來 → 就必須「列得出來」
        或「在 gaps 裡有理由」。少了這條,下一家接上 archive 的 provider 會
        安靜地變成單程票。"""
        listers = ({p for p, _g, _m in bridge._V2_ARCHIVED_SDK}
                   # cc2 與 delegation 是 inline 列法(不走 _V2_ARCHIVED_SDK
                   # 名錄表):cc2 讀 registry、delegation 讀 delegations 表
                   # (_delegation_archived_v2_rows,工單 #36)。
                   | {"cc2", "delegation"})
        for provider in bridge._V2_SESSION_OPS["archive"]:
            with self.subTest(provider=provider):
                self.assertTrue(
                    provider in listers or provider in bridge._V2_ARCHIVED_GAPS,
                    f"{provider} 封得起來卻既列不出來也沒有理由")


class TestEndpoint(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(bridge.app)
        self.auth = {"Authorization": f"Bearer {bridge.BRIDGE_TOKEN}"}

    def _get(self, qs="limit=100", rows=None):
        async def fake_sdk(provider, _gate, _mod, cap):
            return list((rows or {}).get(provider, []))[:cap]
        with patch.object(bridge.cc_sdk, "enabled", lambda: False), \
             patch.object(bridge, "_v2_archived_sdk_rows", fake_sdk):
            return self.client.get(f"/app/v2/archived?{qs}", headers=self.auth)

    def test_requires_auth(self):
        r = self.client.get("/app/v2/archived")
        self.assertIn(r.status_code, (401, 403))

    def test_shape_and_gaps_are_always_present(self):
        body = self._get().json()
        self.assertEqual(body["sessions"], [])
        self.assertTrue(body["gaps"], "清單是空的不等於沒封存過東西,要講")
        self.assertTrue(all(g["provider"] and g["reason"] for g in body["gaps"]))
        self.assertEqual(body["degraded_providers"], [])

    def test_newest_first_across_providers(self):
        rows = {
            "gemini": [{"id": "gemini:a", "provider": "gemini", "title": "舊",
                        "status": "archived", "last_event_at": 100.0}],
            "muse": [{"id": "muse:b", "provider": "muse", "title": "新",
                      "status": "archived", "last_event_at": 900.0}],
        }
        body = self._get(rows=rows).json()
        self.assertEqual([s["id"] for s in body["sessions"]],
                         ["muse:b", "gemini:a"])

    def test_one_broken_provider_is_degraded_not_a_500(self):
        async def boom(provider, _gate, _mod, _cap):
            if provider == "grok":
                raise RuntimeError("名錄壞掉")
            return [{"id": f"{provider}:x", "provider": provider,
                     "status": "archived", "last_event_at": 1.0}]
        with patch.object(bridge.cc_sdk, "enabled", lambda: False), \
             patch.object(bridge, "_v2_archived_sdk_rows", boom):
            r = self.client.get("/app/v2/archived", headers=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["degraded_providers"], ["grok"])
        self.assertEqual(len(r.json()["sessions"]), 3)

    def test_limit_is_capped(self):
        rows = {"muse": [{"id": f"muse:{i}", "provider": "muse",
                          "status": "archived", "last_event_at": float(i)}
                         for i in range(300)]}
        self.assertEqual(len(self._get("limit=5", rows=rows).json()["sessions"]), 5)
        self.assertLessEqual(len(self._get("limit=9999", rows=rows).json()["sessions"]), 200)


class TestSdkRowStatus(unittest.TestCase):
    def test_rows_carry_the_archived_vocabulary(self):
        """狀態字彙要與 cc2 的封存列一致(`status:"archived"`)—— 前端只認
        一套字,兩套會讓封存列在某些 provider 上顯示成「閒置」。"""
        rows = [{"id": "k1", "title": "封存的", "last": 10.0, "archived": True}]

        async def run():
            with patch.object(gemini_provider, "_load_sessions",
                              lambda: {"k1": rows[0]}), \
                 patch.object(bridge.GEMINI, "configured", lambda: True):
                return await bridge._v2_archived_sdk_rows(
                    "gemini", "GEMINI", "gemini_provider", 50)
        import asyncio
        out = asyncio.run(run())
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "archived")
        self.assertIs(out[0]["meta"]["archived"], True)

    def test_unconfigured_provider_is_empty_not_error(self):
        async def run():
            with patch.object(bridge.GEMINI, "configured", lambda: False):
                return await bridge._v2_archived_sdk_rows(
                    "gemini", "GEMINI", "gemini_provider", 50)
        import asyncio
        self.assertEqual(asyncio.run(run()), [])


if __name__ == "__main__":
    unittest.main()
