"""BRIDGE_TOKEN 啟動守門(技術債 1-2)純邏輯測試。

bridge 綁 0.0.0.0 且終端機端點預設 ON;env 一掉就會拿公開常數 "CHANGE-ME"
當唯一門鎖照常開機。守門規則:token 缺失 / CHANGE-ME / 短於 16 字 → 拒絕
啟動,除非 BRIDGE_ALLOW_INSECURE_TOKEN=1 明示逃生(本機 dev / 測試)。
這裡只測純函式,不碰 server 啟動。
"""
import _isolation  # noqa: F401
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class TokenProblemTest(unittest.TestCase):
    def test_missing(self):
        self.assertEqual(bridge._bridge_token_problem(None), "missing")
        self.assertEqual(bridge._bridge_token_problem(""), "missing")
        self.assertEqual(bridge._bridge_token_problem("   "), "missing")
        self.assertEqual(bridge._bridge_token_problem(123), "missing")

    def test_placeholder(self):
        self.assertEqual(bridge._bridge_token_problem("CHANGE-ME"),
                         "default_placeholder")
        self.assertEqual(bridge._bridge_token_problem("  CHANGE-ME  "),
                         "default_placeholder")
        # deploy plist 模板的佔位字串:25 字,長度門檻擋不住,必須指名。
        self.assertEqual(
            bridge._bridge_token_problem("REPLACE_WITH_BRIDGE_TOKEN"),
            "default_placeholder")

    def test_too_short(self):
        self.assertEqual(bridge._bridge_token_problem("a" * 15), "too_short")
        self.assertEqual(bridge._bridge_token_problem("test-unit-token"),
                         "too_short")

    def test_acceptable(self):
        self.assertIsNone(bridge._bridge_token_problem("a" * 16))
        self.assertIsNone(bridge._bridge_token_problem("x" * 50))


class EnforceTest(unittest.TestCase):
    def test_good_token_passes_without_escape_hatch(self):
        self.assertTrue(bridge._enforce_bridge_token("a" * 32, environ={}))

    def test_bad_token_refused(self):
        self.assertFalse(bridge._enforce_bridge_token("CHANGE-ME", environ={}))
        self.assertFalse(bridge._enforce_bridge_token("", environ={}))
        self.assertFalse(bridge._enforce_bridge_token("short", environ={}))

    def test_escape_hatch_allows(self):
        env = {"BRIDGE_ALLOW_INSECURE_TOKEN": "1"}
        self.assertTrue(bridge._enforce_bridge_token("CHANGE-ME", environ=env))
        self.assertTrue(bridge._enforce_bridge_token("", environ=env))

    def test_escape_hatch_must_be_exactly_1(self):
        for v in ("0", "true", "yes", ""):
            self.assertFalse(bridge._enforce_bridge_token(
                "CHANGE-ME", environ={"BRIDGE_ALLOW_INSECURE_TOKEN": v}), v)


if __name__ == "__main__":
    unittest.main()
