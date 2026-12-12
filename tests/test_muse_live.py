"""S8 Muse provider — 真 binary 層(echo provider,預設 skip)。

跑法(openclaw live 層同款的 opt-in 慣例;echo provider 零認證、零網路):
    MUSE_LIVE=1 POCKET_MUSE_BIN=/path/to/muse python tests/test_muse_live.py

驗:真握手(clientInfo + schema fingerprint)、session/start(server 鑄
UUIDv7)、turn/start → item/delta → turn/completed 的完整回合(serve 引擎
常駐行程),以及 exec 引擎的 JSONL 單回合。echo 回覆 = "echo: <輸入>"。

MUSE_LIVE 沒設 → unittest skip;設了但 binary 不在 → tests/_requires.py
的誠實跳過(exit 77,不是紅也不是假綠)。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import _requires  # noqa: E402

LIVE = os.environ.get("MUSE_LIVE") == "1"
if LIVE:
    # 隔離閂把 POCKET_MUSE_BIN 預設導到不存在的路徑(setdefault)——
    # live 跑必須由呼叫端明確指 binary,缺了就誠實跳過。
    _requires.executable(
        os.path.expanduser(os.environ.get("POCKET_MUSE_BIN") or ""),
        "MUSE_LIVE=1 需要真 muse binary(POCKET_MUSE_BIN=/path/to/muse)")
    # echo provider:未登入全功能(spec §5.4),真機層不碰任何帳號。
    os.environ["MUSE_PROVIDER"] = "echo"

import muse_sdk  # noqa: E402


@unittest.skipUnless(LIVE, "MUSE_LIVE=1 才跑真 muse binary(echo provider)")
class LiveEchoServeTests(unittest.TestCase):
    def test_serve_two_turns_one_process(self):
        async def run():
            client = muse_sdk.MuseClient()
            self.assertTrue(client.configured())
            got = []
            client.on_update = lambda sid, u: got.append(u)

            sid = await client.ensure_session("live-echo-k1")
            import uuid as _uuid
            self.assertEqual(_uuid.UUID(sid).version, 7,
                             "server 鑄的 sessionId 必須是 UUIDv7")

            res = await client.call(
                "session/prompt",
                {"sessionId": sid,
                 "prompt": [{"type": "text",
                             "text": "Reply with exactly: pong"}]})
            self.assertEqual(res, {"stopReason": "end_turn"})
            text = "".join(u.get("text", "") for u in got
                           if u.get("type") == "turn_delta")
            self.assertIn("pong", text, f"echo 正文沒到手:{got!r}")

            # 第二輪:同 session 同行程續用(one serve, many turns)
            got.clear()
            res2 = await client.call(
                "session/prompt",
                {"sessionId": sid,
                 "prompt": [{"type": "text", "text": "second turn"}]})
            self.assertEqual(res2, {"stopReason": "end_turn"})
            text2 = "".join(u.get("text", "") for u in got
                            if u.get("type") == "turn_delta")
            self.assertIn("second turn", text2)
            await client._drop_proc()
        asyncio.new_event_loop().run_until_complete(run())


@unittest.skipUnless(LIVE, "MUSE_LIVE=1 才跑真 muse binary(echo provider)")
class LiveEchoExecTests(unittest.TestCase):
    def test_exec_single_turn(self):
        async def run():
            client = muse_sdk.MuseExecClient()
            self.assertTrue(client.configured())
            got = []
            client.on_update = lambda sid, u: got.append(u)
            sid = await client.ensure_session("live-echo-exec-k1")
            res = await client.call(
                "session/prompt",
                {"sessionId": sid,
                 "prompt": [{"type": "text",
                             "text": "Reply with exactly: pong"}]},
                timeout=120)
            self.assertEqual(res, {"stopReason": "end_turn"})
            text = "".join(u.get("text", "") for u in got
                           if u.get("type") == "turn_delta")
            self.assertIn("pong", text, f"exec 正文沒到手:{got!r}")
        asyncio.new_event_loop().run_until_complete(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
