"""Apple JWKS 抓取:系統信任鏈(truststore 軟依賴)+磁碟快取 fallback(#97)。

根因實案:使用者的防毒攔截 HTTPS(自簽根憑證在系統鑰匙圈),python.org
直譯器抓 appleid.apple.com JWKS 一律 CERTIFICATE_VERIFY_FAILED,登入全死。
這組測試全程 mock 網路,不打真 Apple。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(見 tests/_isolation.py)

import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="apple-jwks-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
os.environ.setdefault("POCKET_APPLE_JWKS_CACHE", os.path.join(_TMP, "apple-jwks.json"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

JWKS_A = {"keys": [{"kid": "kid-a", "kty": "RSA", "alg": "RS256", "n": "x", "e": "AQAB"}]}
JWKS_B = {"keys": [{"kid": "kid-b", "kty": "RSA", "alg": "RS256", "n": "y", "e": "AQAB"}]}


class TestAppleJwksCache(unittest.TestCase):
    def setUp(self):
        bridge._APPLE_JWKS_MEM.clear()
        try:
            os.remove(bridge.APPLE_JWKS_CACHE_PATH)
        except FileNotFoundError:
            pass

    # ── 網路成功:落地快取 ────────────────────────────────────────────────
    def test_network_success_writes_cache(self):
        with patch.object(bridge, "_apple_fetch_jwks_network", return_value=JWKS_A) as net:
            out = bridge._apple_jwks()
        self.assertEqual(out, JWKS_A)
        self.assertEqual(net.call_count, 1)
        with open(bridge.APPLE_JWKS_CACHE_PATH, encoding="utf-8") as f:
            blob = json.load(f)
        self.assertEqual(blob["jwks"], JWKS_A)

    # ── TTL 內:記憶體命中,不再打網路 ──────────────────────────────────
    def test_memory_hit_skips_network(self):
        with patch.object(bridge, "_apple_fetch_jwks_network", return_value=JWKS_A) as net:
            bridge._apple_jwks()
            bridge._apple_jwks()
        self.assertEqual(net.call_count, 1)

    # ── 冷啟動 + TTL 內磁碟快取:不打網路 ───────────────────────────────
    def test_fresh_disk_cache_skips_network(self):
        bridge._apple_jwks_cache_write(JWKS_A)
        with patch.object(bridge, "_apple_fetch_jwks_network",
                          side_effect=AssertionError("must not hit network")):
            out = bridge._apple_jwks()
        self.assertEqual(out, JWKS_A)

    # ── 網路死 + 有過期快取:fallback 並記事件 ──────────────────────────
    def test_network_down_falls_back_to_stale_cache(self):
        bridge._apple_jwks_cache_write(JWKS_A)
        # 把快取改舊(超過 TTL),逼它先試網路
        with open(bridge.APPLE_JWKS_CACHE_PATH, encoding="utf-8") as f:
            blob = json.load(f)
        blob["fetched_at"] = time.time() - bridge.APPLE_JWKS_CACHE_TTL - 60
        with open(bridge.APPLE_JWKS_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(blob, f)
        events = []
        with patch.object(bridge, "_apple_fetch_jwks_network",
                          side_effect=OSError("CERTIFICATE_VERIFY_FAILED")), \
             patch.object(bridge, "_log_event",
                          side_effect=lambda ev, **kw: events.append(ev)):
            out = bridge._apple_jwks()
        self.assertEqual(out, JWKS_A)
        self.assertIn("apple_jwks_cache_fallback", events)

    # ── 網路死 + 無快取:照炸(上層回 401)───────────────────────────────
    def test_network_down_without_cache_raises(self):
        with patch.object(bridge, "_apple_fetch_jwks_network",
                          side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                bridge._apple_jwks()

    # ── 壞掉的快取檔當不存在 ─────────────────────────────────────────────
    def test_corrupt_cache_ignored(self):
        os.makedirs(os.path.dirname(bridge.APPLE_JWKS_CACHE_PATH), exist_ok=True)
        with open(bridge.APPLE_JWKS_CACHE_PATH, "w", encoding="utf-8") as f:
            f.write("{not json")
        with patch.object(bridge, "_apple_fetch_jwks_network", return_value=JWKS_A):
            self.assertEqual(bridge._apple_jwks(), JWKS_A)

    # ── kid 輪替:快取沒有的 kid 觸發 force_refresh 直打網路 ─────────────
    def test_unknown_kid_forces_refresh(self):
        bridge._apple_jwks_cache_write(JWKS_A)
        fake_key = object()
        with patch.object(bridge, "_apple_fetch_jwks_network", return_value=JWKS_B) as net, \
             patch("jwt.PyJWK", return_value=fake_key) as mk:
            out = bridge._apple_signing_key("kid-b")
        self.assertIs(out, fake_key)
        self.assertEqual(net.call_count, 1)
        mk.assert_called_once_with(JWKS_B["keys"][0], algorithm="RS256")

    # ── force_refresh 網路死:不退回快取,直接炸 ────────────────────────
    def test_force_refresh_failure_raises(self):
        bridge._apple_jwks_cache_write(JWKS_A)
        with patch.object(bridge, "_apple_fetch_jwks_network",
                          side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                bridge._apple_jwks(force_refresh=True)

    # ── truststore 缺席:軟回退 None(urllib 預設 context)──────────────
    def test_ssl_context_soft_fallback_without_truststore(self):
        real_import = __import__

        def no_truststore(name, *a, **kw):
            if name == "truststore":
                raise ImportError("No module named 'truststore'")
            return real_import(name, *a, **kw)

        with patch("builtins.__import__", side_effect=no_truststore):
            self.assertIsNone(bridge._apple_ssl_context())

    # ── truststore 在場:回系統信任鏈 context ───────────────────────────
    def test_ssl_context_uses_truststore_when_available(self):
        try:
            import truststore  # noqa: F401
        except ImportError:
            self.skipTest("truststore not installed in test venv")
        import truststore as ts
        self.assertIsInstance(bridge._apple_ssl_context(), ts.SSLContext)


if __name__ == "__main__":
    unittest.main()
