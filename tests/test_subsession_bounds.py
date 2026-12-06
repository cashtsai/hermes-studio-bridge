"""SUBSESSIONS / _SPAWN_SECRETS 記憶體上限(技術債 4-5b)。

兩個 dict 原本永不回收:數月 launchd 進程 RAM 無上限長大,BYO api_key
永駐記憶體。回收規則:TTL(secrets 7 天、subsessions 14 天,activity 刷新)
+ 容量上限兜底;running 永不回收;被收掉的 sub 由 _subsession_hydrate 從
canonical.db 現場撈回(canonical 正本絕不動)。
"""
import _isolation  # noqa: F401
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class SpawnSecretsSweepTest(unittest.TestCase):
    def setUp(self):
        bridge._SPAWN_SECRETS.clear()
        bridge._SPAWN_SECRETS_TS.clear()

    tearDown = setUp

    def test_ttl_eviction(self):
        bridge._spawn_secret_put("sub-old", {"api_key": "k1"})
        bridge._spawn_secret_put("sub-new", {"api_key": "k2"})
        bridge._SPAWN_SECRETS_TS["sub-old"] = (
            time.time() - bridge._SPAWN_SECRETS_TTL_SECS - 60)
        n = bridge._spawn_secrets_sweep()
        self.assertEqual(n, 1)
        self.assertNotIn("sub-old", bridge._SPAWN_SECRETS)
        self.assertIn("sub-new", bridge._SPAWN_SECRETS)

    def test_get_refreshes_ttl(self):
        bridge._spawn_secret_put("sub-a", {"api_key": "k"})
        bridge._SPAWN_SECRETS_TS["sub-a"] = (
            time.time() - bridge._SPAWN_SECRETS_TTL_SECS + 3600)
        self.assertIsNotNone(bridge._spawn_secret_get("sub-a"))   # 追問
        self.assertAlmostEqual(bridge._SPAWN_SECRETS_TS["sub-a"],
                               time.time(), delta=5)
        self.assertEqual(bridge._spawn_secrets_sweep(), 0)

    def test_max_size_evicts_oldest_first(self):
        old_max = bridge._SPAWN_SECRETS_MAX
        bridge._SPAWN_SECRETS_MAX = 2
        try:
            now = time.time()
            for i, sid in enumerate(("sub-1", "sub-2", "sub-3")):
                bridge._spawn_secret_put(sid, {"i": i})
                bridge._SPAWN_SECRETS_TS[sid] = now - (100 - i)   # sub-1 最舊
            n = bridge._spawn_secrets_sweep()
            self.assertEqual(n, 1)
            self.assertNotIn("sub-1", bridge._SPAWN_SECRETS)
            self.assertEqual(len(bridge._SPAWN_SECRETS), 2)
        finally:
            bridge._SPAWN_SECRETS_MAX = old_max

    def test_missing_sid_returns_none(self):
        self.assertIsNone(bridge._spawn_secret_get("sub-nope"))


class SubsessionsSweepTest(unittest.TestCase):
    def setUp(self):
        bridge.SUBSESSIONS.clear()
        bridge._SPAWN_SECRETS.clear()
        bridge._SPAWN_SECRETS_TS.clear()

    tearDown = setUp

    @staticmethod
    def _entry(status, last_at):
        return {"name": "t", "parent": "yuanfang", "tool": "claude-code",
                "status": status, "cwd": "/tmp", "worktree": None,
                "cc_session": None, "last_user": None, "lastAt": last_at,
                "proc": None, "output": [("text", "hi")]}

    def test_running_never_evicted(self):
        stale = time.time() - bridge._SUBSESSION_TTL_SECS - 60
        bridge.SUBSESSIONS["sub-run"] = self._entry("running", stale)
        bridge.SUBSESSIONS["sub-done"] = self._entry("done", stale)
        n = bridge._subsessions_sweep()
        self.assertEqual(n, 1)
        self.assertIn("sub-run", bridge.SUBSESSIONS)
        self.assertNotIn("sub-done", bridge.SUBSESSIONS)

    def test_fresh_terminal_kept(self):
        bridge.SUBSESSIONS["sub-f"] = self._entry("done", time.time())
        self.assertEqual(bridge._subsessions_sweep(), 0)
        self.assertIn("sub-f", bridge.SUBSESSIONS)

    def test_eviction_drops_spawn_secret_too(self):
        stale = time.time() - bridge._SUBSESSION_TTL_SECS - 60
        bridge.SUBSESSIONS["sub-x"] = self._entry("done", stale)
        bridge._spawn_secret_put("sub-x", {"api_key": "k"})
        bridge._subsessions_sweep()
        self.assertNotIn("sub-x", bridge._SPAWN_SECRETS)
        self.assertNotIn("sub-x", bridge._SPAWN_SECRETS_TS)

    def test_max_size_evicts_oldest_terminal(self):
        old_max = bridge._SUBSESSION_MAX
        bridge._SUBSESSION_MAX = 2
        try:
            now = time.time()
            bridge.SUBSESSIONS["sub-old"] = self._entry("done", now - 200)
            bridge.SUBSESSIONS["sub-new"] = self._entry("done", now - 100)
            bridge.SUBSESSIONS["sub-run"] = self._entry("running", now - 900)
            self.assertEqual(bridge._subsessions_sweep(), 1)
            self.assertNotIn("sub-old", bridge.SUBSESSIONS)
            self.assertIn("sub-new", bridge.SUBSESSIONS)
            self.assertIn("sub-run", bridge.SUBSESSIONS, "running 永不回收")
        finally:
            bridge._SUBSESSION_MAX = old_max


class HydrateTest(unittest.TestCase):
    def setUp(self):
        bridge.SUBSESSIONS.clear()

    tearDown = setUp

    def test_round_trip_persist_evict_hydrate(self):
        sid = "sub-hydrate-rt"
        entry = {"name": "任務A", "parent": "yuanfang", "tool": "claude-code",
                 "status": "done", "cwd": "/tmp", "worktree": None,
                 "cc_session": "cc-123", "last_user": "hello",
                 "lastAt": time.time() - bridge._SUBSESSION_TTL_SECS - 60,
                 "proc": None,
                 "output": [("text", "**任務:** 任務A\n\n"), ("text", "done")]}
        bridge.SUBSESSIONS[sid] = entry
        self.assertTrue(bridge._subsession_persist(sid))
        self.assertEqual(bridge._subsessions_sweep(), 1)
        self.assertNotIn(sid, bridge.SUBSESSIONS)
        self.assertTrue(bridge._subsession_hydrate(sid))
        got = bridge.SUBSESSIONS[sid]
        self.assertEqual(got["name"], entry["name"])
        self.assertEqual(got["status"], "done")
        self.assertEqual(got["cc_session"], "cc-123")
        self.assertEqual(got["output"], entry["output"])

    def test_hydrated_entry_not_immediately_reswept(self):
        """hydrate 回來的列 lastAt 是舊的;回收時鐘要認 hydratedAt,否則
        下一輪 sweep(甚至 chat_completions 讀到之前)就把它再收走,追問
        掉回 persona fallback —— hydrate 要防的正是這個。"""
        sid = "sub-hydrate-fresh"
        entry = {"name": "任務B", "parent": "yuanfang", "tool": "claude-code",
                 "status": "done", "cwd": "/tmp", "worktree": None,
                 "cc_session": None, "last_user": None,
                 "lastAt": time.time() - bridge._SUBSESSION_TTL_SECS - 60,
                 "proc": None, "output": [("text", "x")]}
        bridge.SUBSESSIONS[sid] = entry
        self.assertTrue(bridge._subsession_persist(sid))
        bridge._subsessions_sweep()
        self.assertNotIn(sid, bridge.SUBSESSIONS)
        self.assertTrue(bridge._subsession_hydrate(sid))
        self.assertEqual(bridge._subsessions_sweep(), 0,
                         "剛 hydrate 的列不得被立刻再回收")
        self.assertIn(sid, bridge.SUBSESSIONS)
        # 顯示用的 lastAt 不受影響(hydratedAt 只進回收時鐘)。
        self.assertAlmostEqual(bridge.SUBSESSIONS[sid]["lastAt"],
                               entry["lastAt"], delta=5)

    def test_hydrate_unknown_sid_false(self):
        self.assertFalse(bridge._subsession_hydrate("sub-never-existed"))
        self.assertNotIn("sub-never-existed", bridge.SUBSESSIONS)

    def test_hydrate_present_sid_noop_true(self):
        bridge.SUBSESSIONS["sub-here"] = {"status": "running", "output": []}
        self.assertTrue(bridge._subsession_hydrate("sub-here"))


if __name__ == "__main__":
    unittest.main()
