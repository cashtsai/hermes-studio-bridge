"""MuseExecClient(`muse exec --json`)降級引擎 —— JSONL 詞彙照 spec §5.3。

envelope 形狀按 spec §5.3 合成(keys = causation_id/durability/id/payload/
payload_schema_version/payload_type/record_type/recorded_at/schema_version/
sequence/stream;payload.kind 是 payload_type 的 snake_case 重複)——
echo turn 的 payload_type 順序照實測詞彙表排。

釘住:
  1. reminder-agent 的 task.lifecycle 噪音整組過濾(第二輪循環也是)
  2. run.terminal.completed 自帶**完整 final text**:deltas 一條沒到 →
     全文兜底;deltas 到了 → 不重複吐
  3. sequence counter 每行程重啟 —— client 絕不拿它排序/去重
  4. sessionId 只在 stream.kind=='session' 的 stream.id;首回合回真 sid
     → 名錄 pending 佔位換真 id
  5. 退出碼語意:130/143=cancelled、5=GATE_OFF、2=BAD_REQUEST、
     其餘=PROCESS_LOST(retryable);全部帶下一步 hint
  6. argv:一律 --disable-approval(絕不 --yolo);壞 provider 值跳過
     並留 log(寬容解析);binary 缺 → NO_BINARY 指名安裝指令
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import muse_sdk  # noqa: E402

SID = "01a2677e-8d04-7590-b128-0796e2efb417"


def env_line(seq, ptype, payload=None, stream=None,
             record_type="event") -> bytes:
    """spec §5.3 envelope(全 key 齊;payload.kind = snake_case 重複)。"""
    p = dict(payload or {})
    p.setdefault("kind", ptype.replace(".", "_"))
    e = {"causation_id": None, "durability": "durable",
         "id": f"ev-{seq}-{ptype}", "payload": p,
         "payload_schema_version": 1, "payload_type": ptype,
         "record_type": record_type,
         "recorded_at": "2026-12-12T00:00:00Z", "schema_version": 1,
         "sequence": seq,
         "stream": stream or {"kind": "session", "id": SID}}
    return (json.dumps(e, ensure_ascii=False) + "\n").encode()


def lifecycle_cycle(start_seq, agent=None) -> list[bytes]:
    """task.lifecycle 五連發(spec §5.3 第 6 條;第二輪是 reminder 噪音)。"""
    extra = {"reminderAgentId": agent} if agent else {}
    return [env_line(start_seq + i, f"task.lifecycle.{s}", extra)
            for i, s in enumerate(("proposed", "accepted",
                                   "side_effect_intent", "started",
                                   "completed"))]


class FakeExecProc:
    def __init__(self):
        self.stdout = asyncio.StreamReader(limit=12 * 2 ** 20)
        self.returncode = None
        self.killed = False

    async def wait(self):
        while self.returncode is None:
            await asyncio.sleep(0.001)
        return self.returncode

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9


class ExecBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mu-exec-")
        self.patches = [
            patch.object(muse_sdk, "_STATE_DIR", self.tmp),
            patch.object(muse_sdk, "_SESSIONS_FILE",
                         os.path.join(self.tmp, "sessions.json")),
            patch.object(muse_sdk, "_CONFIG_FILE",
                         os.path.join(self.tmp, "muse.json")),
            patch.object(muse_sdk, "_DEFAULT_CWD",
                         os.path.join(self.tmp, "workspace")),
            patch.object(muse_sdk, "_PROVIDER_ENV", ""),
            patch.object(muse_sdk, "_MODEL_ENV", ""),
            patch.object(muse_sdk, "muse_bin", lambda: "/fake/bin/muse"),
        ]
        for p in self.patches:
            p.start()
        self.logs = []
        self.client = muse_sdk.MuseExecClient(
            log=lambda ev, **kw: self.logs.append((ev, kw)))
        self.updates = []
        self.client.on_update = lambda sid, u: self.updates.append(u)

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def read_turn(self, lines, rc=None, sid=SID, key="k1", cancelled=False):
        async def run():
            proc = FakeExecProc()
            for line in lines:
                proc.stdout.feed_data(line)
            if rc is not None:
                proc.returncode = rc
                proc.stdout.feed_eof()
            if cancelled:
                self.client._cancelled.add(key)
            return await self.client._read_turn(sid, key, proc)
        return asyncio.run(run())

    def deltas(self):
        return [u["text"] for u in self.updates
                if u.get("type") == "turn_delta"]


def echo_turn_lines(text="echo: pong", with_deltas=True,
                    final_text=None) -> list[bytes]:
    """照 spec §5.3 實測順序組一回合(兩輪 lifecycle,第二輪 reminder)。"""
    final = final_text if final_text is not None else text
    lines = [
        env_line(1, "runtime.command.accepted"),
        env_line(2, "session.run.linked"),
        env_line(3, "turn.input.user", {"text": "hi"}),
        env_line(4, "run.lifecycle.started"),
        env_line(5, "task.stream.linked"),
        *lifecycle_cycle(6),
    ]
    if with_deltas:
        lines.append(env_line(11, "run.output.delta", {"text": text}))
    lines += [
        *lifecycle_cycle(12, agent="goal-reminder"),   # reminder 噪音輪
        env_line(17, "run.usage", {"inputTokens": 1},
                 stream={"kind": "exec.usage", "id": "u-1"}),
        env_line(18, "run.terminal.completed",
                 {"terminal": "completed", "reason": None, "text": final}),
    ]
    return lines


class VocabularyTest(ExecBase):
    def test_delta_streams_and_terminal_does_not_duplicate(self):
        res = self.read_turn(echo_turn_lines("echo: pong"))
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(self.deltas(), ["echo: pong"],
                         "delta 到了,終局全文不准再吐一次(會雙倍)")
        self.assertEqual(self.updates[-1],
                         {"type": "turn_terminal", "state": "completed"})

    def test_terminal_full_text_fallback_when_no_deltas(self):
        res = self.read_turn(echo_turn_lines(with_deltas=False,
                                             final_text="full final text"))
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(self.deltas(), ["full final text"],
                         "run.terminal.completed 自帶全文(spec §5.3 第 9 條)"
                         ",deltas 被吃光也要兜回來")

    def test_reminder_lifecycle_noise_is_filtered(self):
        self.read_turn(echo_turn_lines())
        kinds = {u.get("type") for u in self.updates}
        self.assertEqual(kinds, {"turn_delta", "turn_terminal"},
                         "task.lifecycle 兩輪(含 reminder 噪音)都不准外流")

    def test_sequence_counter_restart_is_tolerated(self):
        """sequence 每行程重啟(resume 後從 2 起算、與前一輪重疊)——
        client 絕不可拿它去重/排序:重複的 seq 值照到達順序輸出。"""
        lines = [
            env_line(2, "run.output.delta", {"text": "a"}),
            env_line(3, "run.output.delta", {"text": "b"}),
            env_line(2, "run.output.delta", {"text": "c"}),   # seq 重來
            env_line(3, "run.output.delta", {"text": "d"}),
            env_line(4, "run.terminal.completed",
                     {"terminal": "completed", "reason": None,
                      "text": "abcd"}),
        ]
        res = self.read_turn(lines)
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(self.deltas(), ["a", "b", "c", "d"],
                         "seq 撞號就丟幀 = 靜默吃字")

    def test_non_json_lines_are_skipped(self):
        lines = [b"warning: something on stdout\n",
                 env_line(2, "run.output.delta", {"text": "ok"}),
                 env_line(3, "run.terminal.completed",
                          {"terminal": "completed", "reason": None,
                           "text": "ok"})]
        res = self.read_turn(lines)
        self.assertEqual(res, {"stopReason": "end_turn"})
        self.assertEqual(self.deltas(), ["ok"])

    def test_real_sid_from_session_stream_binds_registry(self):
        muse_sdk.remember_session("k1", "muse-pending:k1")
        self.read_turn(echo_turn_lines(), sid="muse-pending:k1", key="k1")
        self.assertEqual(muse_sdk.get_session("k1")["acp_sid"], SID,
                         "首回合回真 sessionId → pending 佔位要換真 id")

    def test_failed_terminal_raises_with_reason_and_hint(self):
        lines = [env_line(2, "run.terminal.failed",
                          {"terminal": "failed", "reason": "model exploded"})]
        with self.assertRaises(muse_sdk.MuseError) as ctx:
            self.read_turn(lines)
        self.assertEqual(ctx.exception.code, "TURN_FAILED")
        self.assertIn("model exploded", str(ctx.exception),
                      "原因不准吞(唯一線索)")
        self.assertIn("cli-stderr.log", str(ctx.exception), "要講下一步")


class ExitCodeTest(ExecBase):
    def test_exit_130_is_cancelled(self):
        self.assertEqual(self.read_turn([], rc=130),
                         {"stopReason": "cancelled"})

    def test_exit_143_is_cancelled(self):
        self.assertEqual(self.read_turn([], rc=143),
                         {"stopReason": "cancelled"})

    def test_cancelled_flag_wins_over_exit_code(self):
        self.assertEqual(self.read_turn([], rc=0, cancelled=True),
                         {"stopReason": "cancelled"})

    def test_exit_5_is_gate_off_with_hint(self):
        with self.assertRaises(muse_sdk.MuseError) as ctx:
            self.read_turn([], rc=5)
        self.assertEqual(ctx.exception.code, "GATE_OFF")
        self.assertEqual(str(ctx.exception), muse_sdk.GATE_MSG)

    def test_exit_2_is_bad_request_naming_stderr_log(self):
        with self.assertRaises(muse_sdk.MuseError) as ctx:
            self.read_turn([], rc=2)
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        self.assertIn("cli-stderr.log", str(ctx.exception))

    def test_other_exit_is_process_lost_retryable(self):
        with self.assertRaises(muse_sdk.MuseError) as ctx:
            self.read_turn([], rc=7)
        self.assertEqual(ctx.exception.code, "PROCESS_LOST")
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("exit 7", str(ctx.exception), "退出碼是線索,要印出來")


class ArgvTest(ExecBase):
    def test_argv_always_disables_approval_never_yolo(self):
        argv = self.client._argv("muse-pending:k1", "hi")
        self.assertIn("--json", argv)
        self.assertIn("--disable-approval", argv,
                      "headless 沒有審批線可決定 —— 不帶這個就是 --yolo 行為")
        self.assertNotIn("--yolo", argv)
        self.assertNotIn("--session-id", argv,
                         "pending 佔位不是真 sid,不准當 resume 旗標送")

    def test_argv_resumes_real_session_id(self):
        argv = self.client._argv(SID, "hi")
        i = argv.index("--session-id")
        self.assertEqual(argv[i + 1], SID)

    def test_bad_provider_value_is_skipped_with_log(self):
        """寬容解析:壞 provider 值跳過該欄並留 log,不帶壞 argv 也不炸。"""
        muse_sdk.save_config(provider="bad value!;rm -rf")
        argv = self.client._argv(SID, "hi")
        self.assertNotIn("--provider", argv)
        self.assertIn("muse_config_bad_provider",
                      [ev for ev, _ in self.logs],
                      "跳過要留痕(no silent failures)")

    def test_good_provider_value_lands_in_argv(self):
        muse_sdk.save_config(provider="echo")
        argv = self.client._argv(SID, "hi")
        i = argv.index("--provider")
        self.assertEqual(argv[i + 1], "echo")


class NoBinaryTest(ExecBase):
    def test_ensure_session_raises_no_binary_with_install_hint(self):
        with patch.object(muse_sdk, "muse_bin", lambda: ""):
            with self.assertRaises(muse_sdk.MuseError) as ctx:
                asyncio.run(self.client.ensure_session("k1"))
        self.assertEqual(ctx.exception.code, "NO_BINARY")
        msg = str(ctx.exception)
        self.assertIn("brew install --cask muse-code", msg)
        self.assertIn("POCKET_MUSE_BIN", msg)

    def test_configured_false_without_binary(self):
        with patch.object(muse_sdk, "muse_bin", lambda: ""):
            self.assertFalse(self.client.configured())


class RegistryCwdTest(ExecBase):
    """exec 實際跑在 _DEFAULT_CWD —— 名錄缺 cwd 的話,bridge 的附件掃描
    根目錄(_media_session_cwd)會漏掉工作區,agent 寫的檔案永遠掛不上卡
    (media_cards_attached cards=0 的靜默病)。"""

    def test_ensure_session_records_workspace_cwd(self):
        asyncio.run(self.client.ensure_session("k1"))
        self.assertEqual(muse_sdk.get_session("k1")["cwd"],
                         muse_sdk._DEFAULT_CWD)

    def test_record_sid_defaults_cwd_to_workspace(self):
        muse_sdk.remember_session("k1", "muse-pending:k1")   # 舊名錄無 cwd
        self.read_turn(echo_turn_lines(), sid="muse-pending:k1", key="k1")
        row = muse_sdk.get_session("k1")
        self.assertEqual(row["acp_sid"], SID)
        self.assertEqual(row["cwd"], muse_sdk._DEFAULT_CWD,
                         "真 sid 綁定時要補上工作區 cwd")


class BackendFactoryTest(unittest.TestCase):
    def test_backend_default_and_tolerant_parsing(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("POCKET_MUSE_BACKEND", None)
            self.assertEqual(muse_sdk.backend(), "serve")
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "EXEC"}):
            self.assertEqual(muse_sdk.backend(), "exec")
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "garbage"}):
            self.assertEqual(muse_sdk.backend(), "serve",
                             "認不出的值回預設,不擋啟動(寬容解析鐵則)")

    def test_make_client_picks_engine(self):
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "exec"}):
            self.assertIsInstance(muse_sdk.make_client(),
                                  muse_sdk.MuseExecClient)
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "serve"}):
            self.assertIsInstance(muse_sdk.make_client(), muse_sdk.MuseClient)

    def test_bad_backend_value_logs_with_hint(self):
        """壞值照寬容解析回 serve,但**必須留痕** —— 否則「設了 exec
        (打錯字)卻一直跑 serve」在日誌裡完全查不到原因。"""
        logs = []
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "exce"}):
            client = muse_sdk.make_client(
                log=lambda ev, **kw: logs.append((ev, kw)))
        self.assertIsInstance(client, muse_sdk.MuseClient)
        self.assertEqual(logs, [("muse_config_bad_backend",
                                 {"value": "exce", "using": "serve"})])
        # 合法值不留痕(不洗版)
        logs.clear()
        with patch.dict(os.environ, {"POCKET_MUSE_BACKEND": "exec"}):
            muse_sdk.make_client(log=lambda ev, **kw: logs.append((ev, kw)))
        self.assertEqual(logs, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
