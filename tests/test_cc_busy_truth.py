"""CC 的 busy 真相:hook 漏發終止事件時,bridge 不准繼續謊報「回覆中」。

2026-12-06 機主實機回報(build 257):送出訊息後 app 的「回覆中」亮了十分鐘
才翻面,而 Claude Code 那輪其實早就因為上游 API 串流中斷結束了。

根因鏈(bridge.out.log 實證):
  ‧ app 的「回覆中」**完全**由 bridge 的 `session.status.busy` 驅動;
  ‧ bridge 對 CC 的 busy 真相來源是 Claude Code 的 hook;
  ‧ 串流中斷那輪 CC **沒發 Stop hook**(同一份 log 當天 470 次
    UserPromptSubmit 只對上 413 次 Stop —— 漏發是常態,不是意外);
  ‧ `_cc_status_core` 只要 hook state 還「新鮮」就**完全不看 pane**,而新鮮期
    `_CC_HOOK_TTL` 是 600 秒 —— 實測 06:26:39Z UserPromptSubmit →
    06:36:43Z 才 turnend_push,相距 604 秒,正好是 TTL 到期後靠 pane 翻的。

兩刀:
  **第一刀(精準)** CC 寫進 transcript 的那一行自帶終止旗標
  (`isApiErrorMessage` / `apiError` / `streamCutCause` /
  `truncatedAfterOutput`),兩個 repo 原本 grep 命中 0 —— 完全沒人消費。
  認下來 → follower 下一圈(≤1s)就送 `turn.end` + `status{busy:false}`。

  **第二刀(通殺)** 不管 hook 為什麼漏:hook 說 busy、但 pane 連續
  `_CC_PANE_IDLE_GRACE` 秒掃不到 spinner → 信 pane。
  刻意**不**把 `_CC_HOOK_TTL` 調小了事 —— 那只是把假忙碌縮短,沒解決
  「hook 遮蔽事實」這個結構問題。
"""
import _isolation  # noqa: F401

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

_TMP = tempfile.mkdtemp(prefix="cc-busy-truth-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import carddigest  # noqa: E402

NAME = "unit-cc-busy-truth"

IDLE_PANE = """\
────────────────────────────────────────
 ❯
   ? for shortcuts
"""

BUSY_PANE = """\
 · Fermenting… (1m 51s · ↓ 6.5k tokens)
   esc to interrupt
"""

# 卡在等人按的框(cc_detect 判 blocked,不是 idle)。
BLOCKED_PANE = """\
────────────────────────────────────────
 Switch model?
 ❯ 1. Yes, switch to sonnet
   2. No, go back
   Enter to confirm · Esc to cancel
"""


def _api_error_line(ts: str, *, flagged: bool = True) -> str:
    """CC 2.1.x 真的寫進 transcript 的那一行(欄位照抄實機樣本)。"""
    return json.dumps({
        "parentUuid": "02109f03-b322-4d51-a2ea-4df41c172662",
        "isSidechain": False,
        "type": "assistant",
        "uuid": "8514d764-cd95-4d80-ab08-d08ab00c94a9",
        "timestamp": ts,
        "message": {"id": "c2ea9ac7", "model": "<synthetic>",
                    "role": "assistant", "stop_reason": "stop_sequence",
                    "content": [{"type": "text", "text": "API Error"}]},
        "apiError": "connection_failed" if flagged else None,
        "error": "server_error" if flagged else None,
        "truncatedAfterOutput": True if flagged else None,
        "isApiErrorMessage": bool(flagged),
        "streamCutCause": "stale_connection" if flagged else None,
        "sessionId": "b76fe7a2-3be4-4ef4-9a67-33fd52482632",
        "cwd": "/tmp",
    })


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace(
        "+00:00", "Z")


class _StoreHarness(unittest.TestCase):
    """`_cc_digest_lines` 的媒體庫副作用與本刀無關,換成假貨免得排程進背景。"""

    def setUp(self):
        self._saved = {k: getattr(bridge, k) for k in
                       ("_schedule_media_capture", "_schedule_media_attach")}
        bridge._schedule_media_capture = lambda sid, payloads: None
        bridge._schedule_media_attach = lambda store, sid: None
        bridge._CC_HOOK_STATE.pop(NAME, None)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)
        self.store = carddigest.SessionCardStore()
        self.store.media_session_id = f"claude_code:{NAME}"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(bridge, k, v)
        bridge._CC_HOOK_STATE.pop(NAME, None)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def digest(self, *lines):
        return bridge._cc_digest_lines(self.store, list(lines), "/tmp/x.jsonl", 0)

    def mark_busy(self, started_ago: float = 30.0):
        now = time.time()
        bridge._CC_HOOK_STATE[NAME] = {"busy": True, "updated_at": now,
                                       "source": "hook"}
        bridge._CC_TURN_STARTED_AT[NAME] = now - started_ago


class ApiErrorStopTest(_StoreHarness):
    """第一刀:transcript 的終止旗標 → hook state 立刻打平。"""

    def test_api_error_line_is_recognised(self):
        self.digest(_api_error_line(_iso(time.time())))
        self.assertGreater(getattr(self.store, "api_error_at", 0.0), 0.0,
                           "這一行自帶終止旗標,不能再像以前一樣整個丟掉")
        self.assertEqual(self.store.api_error_kind, "connection_failed")

    def test_timestamp_comes_from_the_line_not_from_now(self):
        """起算點必須是**那一行自己的** timestamp。

        冷啟 seed 會掃到 transcript 尾端的歷史錯誤;拿 now 當起算點,會讓一個
        真的在跑的回合被一行三天前的錯誤翻掉。
        """
        ts = time.time() - 86400
        self.digest(_api_error_line(_iso(ts)))
        self.assertAlmostEqual(self.store.api_error_at, ts, delta=1.0)

    def test_flattens_a_busy_hook_state(self):
        self.mark_busy()
        self.digest(_api_error_line(_iso(time.time())))
        self.assertTrue(bridge._cc_api_error_stop(NAME, self.store))
        st = bridge._CC_HOOK_STATE[NAME]
        self.assertFalse(st["busy"])
        self.assertEqual(st["source"], "api_error",
                         "要與真 hook 區分 —— 這是推論,不是 CLI 說的")
        self.assertIn(NAME, bridge._CC_TURN_STARTED_AT,
                      "推論翻面**不准**清掉 busy_since 的起算點:反向逃生門隨時"
                      "會撤銷這個推論,清掉就再也回不來(WorkingBar 退化成一顆"
                      "分不出死活的脈動點)")

    def test_flatten_is_idempotent(self):
        """同一行只准翻一次 —— follower 每秒跑一圈,不然每圈都在重寫狀態。"""
        self.mark_busy()
        self.digest(_api_error_line(_iso(time.time())))
        self.assertTrue(bridge._cc_api_error_stop(NAME, self.store))
        self.mark_busy()                      # 假裝下一輪真的開始忙了
        self.assertFalse(bridge._cc_api_error_stop(NAME, self.store),
                         "舊的那一行不准再翻掉新回合")
        self.assertTrue(bridge._CC_HOOK_STATE[NAME]["busy"])

    def test_historic_error_does_not_kill_the_current_turn(self):
        """seed 掃到的歷史錯誤比這輪的起算點還早 → 不准翻。"""
        self.mark_busy(started_ago=30.0)
        self.digest(_api_error_line(_iso(time.time() - 3600)))
        self.assertFalse(bridge._cc_api_error_stop(NAME, self.store))
        self.assertTrue(bridge._CC_HOOK_STATE[NAME]["busy"])

    def test_non_error_line_is_ignored(self):
        """`isApiErrorMessage: false` 的合成助手訊息是**正常**的 —— 實機
        transcript 裡兩種都有,把 false 當真就會把好端端的回合砍斷。"""
        self.mark_busy()
        self.digest(_api_error_line(_iso(time.time()), flagged=False))
        self.assertEqual(getattr(self.store, "api_error_at", 0.0), 0.0)
        self.assertFalse(bridge._cc_api_error_stop(NAME, self.store))
        self.assertTrue(bridge._CC_HOOK_STATE[NAME]["busy"])

    def test_idle_session_needs_no_fixup(self):
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "hook"}
        self.digest(_api_error_line(_iso(time.time())))
        self.assertFalse(bridge._cc_api_error_stop(NAME, self.store))


class _StatusHarness(unittest.TestCase):
    """把 `_cc_status_core` 的外部依賴換掉,只留 busy 判讀那段。"""

    def setUp(self):
        self.pane = IDLE_PANE
        self.title = ""
        self._alive = True
        self._saved = {k: getattr(bridge, k) for k in
                       ("_tmux_alive", "_tmux_capture_cached", "_cc_prompt",
                        "_cc_conf_rows", "_cc_refine_q_index",
                        "_tmux_pane_title_cached")}

        async def _alive_stub(name):
            return self._alive

        async def _capture_stub(name):
            return self.pane

        async def _title_stub(name):
            return self.title

        async def _refine_stub(name, prompt):
            return None

        bridge._tmux_alive = _alive_stub
        bridge._tmux_capture_cached = _capture_stub
        bridge._tmux_pane_title_cached = _title_stub
        bridge._cc_prompt = lambda pane: None
        bridge._cc_conf_rows = lambda: []
        bridge._cc_refine_q_index = _refine_stub
        self.reset_state()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(bridge, k, v)
        self.reset_state()

    def reset_state(self):
        bridge._CC_PANE_IDLE_SINCE.pop(NAME, None)
        bridge._CC_PANE_IDLE_SAMPLES.pop(NAME, None)
        bridge._CC_BUSY_FIXUP_LOGGED.pop(NAME, None)
        bridge._CC_HOOK_STATE.pop(NAME, None)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def status(self):
        return asyncio.run(bridge._cc_status_core(NAME))

    def busy_hook(self, age: float = 0.0) -> dict:
        """hook 說「在忙」,`age` 秒前說的。"""
        st = {"busy": True, "updated_at": time.time() - age, "source": "hook"}
        bridge._CC_HOOK_STATE[NAME] = st
        bridge._CC_TURN_STARTED_AT[NAME] = st["updated_at"]
        return st

    def pane_idle_since(self, ago: float, samples: int | None = None) -> None:
        """連續閒置的殘值:起算點 `ago` 秒前,外加已經累積的獨立取樣張數。

        張數要一起給 —— 兜底除了秒數還要求至少 `_CC_BUSY_MIN_IDLE_SAMPLES` 張
        **不同**的 pane 擷取都說閒置(見該常數的註解:稀疏輪詢下「連續 K 秒」
        本身只保證兩個樣本,而單張畫面在 TUI 重繪中途就足以騙人)。
        """
        bridge._CC_PANE_IDLE_SINCE[NAME] = time.time() - ago
        if samples is None:
            samples = bridge._CC_BUSY_MIN_IDLE_SAMPLES
        if samples > 0:
            bridge._CC_PANE_IDLE_SAMPLES[NAME] = (samples, -2.0)


class ApiErrorStatusTest(_StatusHarness):
    """打平之後,status 真的要回 busy=False(= follower 會送 turn.end)。"""

    def test_status_turns_false_after_the_flatten(self):
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.assertFalse(self.status()["busy"])

    def test_soft_idle_is_revoked_while_the_pane_still_spins(self):
        """反向逃生門:`api_error` 的 busy=False 是**推論**。

        pane 還在轉(例如 CC 自己重試成功、回合其實還活著)就以 pane 為準 ——
        否則我們的推論會把事實遮到 TTL 到期,變成方向相反的同一個病。
        """
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = BUSY_PANE
        self.assertTrue(self.status()["busy"])

    def test_real_stop_hook_is_not_revoked_by_a_stale_pane(self):
        """CLI 真的發了 Stop → 那是事實,不給 pane 翻案(pane 擷取有 5 秒快取,
        剛結束那一瞬間常常還留著 spinner)。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "hook"}
        self.pane = BUSY_PANE
        self.assertFalse(self.status()["busy"])


class PaneOverrideTest(_StatusHarness):
    """第二刀(通殺):hook 說 busy、pane 連續 K 秒閒置 → 信 pane。

    不管 hook 為什麼漏(API 錯誤、CLI 當掉、hook curl 逾時、session 被外部
    kill…)都一體適用 —— 這是第一刀的通用兜底。
    """

    def test_pane_idle_past_the_grace_wins_over_a_busy_hook(self):
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.assertFalse(self.status()["busy"],
                         "pane 連續閒置超過寬限 → 不准再謊報回覆中")

    def test_brief_idle_does_not_flip(self):
        """寬限期內一律維持 busy —— 單次擷取抖動不足以翻面。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(2.0)
        self.assertTrue(self.status()["busy"])

    def test_busy_pane_keeps_busy_true(self):
        """反方向:pane 仍在轉 → 維持 true,而且連續計時要歸零重算。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(9999)            # 上一輪留下的殘值
        self.pane = BUSY_PANE
        self.assertTrue(self.status()["busy"])
        self.assertNotIn(NAME, bridge._CC_PANE_IDLE_SINCE,
                         "pane 一忙就該歸零,不然殘值會翻掉下一輪")
        self.assertNotIn(NAME, bridge._CC_PANE_IDLE_SAMPLES,
                         "張數也要一起歸零 —— 只清秒數等於留著湊好的樣本數")

    def test_streak_cannot_predate_the_hooks_busy_moment(self):
        """新回合剛開跑的保護。

        UserPromptSubmit 回來後 spinner 要 ~0.5-2.5s 才畫出來。沒有「計時起點
        不得早於 hook 說開始忙」這個下限,上一輪殘留的閒置計時會讓每個新回合
        第一次輪詢就被翻掉 —— 那會是比原 bug 更嚴重的回歸。
        """
        self.busy_hook(age=0.5)               # 0.5 秒前才說開始忙
        self.pane_idle_since(9999)            # 但閒置計時殘值很舊
        self.assertTrue(self.status()["busy"])

    def test_blocked_pane_is_not_idle(self):
        """卡權限/確認框的回合還活著 —— 不納入兜底。

        「它在等人」這件事另有 `st["blocked"]` 在報;把它翻成閒置只會把一個
        turn 拆成兩段,還會多推一次「回來看」的推播。
        """
        self.busy_hook(age=120.0)
        self.pane_idle_since(9999)
        self.pane = BLOCKED_PANE
        self.assertTrue(self.status()["busy"])

    def test_blank_pane_is_not_idle(self):
        """tmux 逾時 / capture 失敗都回 ""(見 `_tmux_run` 的 rc=124 路徑),
        而 cc_detect 把空字串判成 idle —— 不擋的話 tmux 打個嗝就能把真忙碌的
        回合翻成閒置。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(9999)
        self.pane = ""
        self.assertTrue(self.status()["busy"])

    def test_override_is_not_written_back_and_self_corrects(self):
        """兜底刻意不回寫 `_CC_HOOK_STATE`。

        它是推論,寫進去就會變成方向相反的同一個病(下一輪真的忙起來時被自己
        的推論遮住)。不回寫的附帶好處:pane 一轉起來 busy 自動回 True,不需要
        任何解除機制。
        """
        hook = self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.assertFalse(self.status()["busy"])
        self.assertTrue(bridge._CC_HOOK_STATE[NAME]["busy"],
                        "hook state 必須原封不動")
        self.assertEqual(bridge._CC_HOOK_STATE[NAME]["updated_at"],
                         hook["updated_at"])
        self.pane = BUSY_PANE
        self.assertTrue(self.status()["busy"], "pane 一轉回來就該自己修正")

    def test_fresh_idle_hook_still_wins_over_a_busy_pane(self):
        """只做單向 —— hook 說不忙就是不忙,不給 pane 翻案(pane 有 5 秒快取,
        回合剛結束那一瞬間常常還留著 spinner)。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "hook"}
        self.pane = BUSY_PANE
        self.assertFalse(self.status()["busy"])


class IdleSampleFloorTest(_StatusHarness):
    """第二輪補洞(warning 2):秒數之外要有「至少 N 次獨立取樣」。

    沒有訂閱者時 follower 走低頻巡,兩次取樣可能相隔十幾秒 —— 於是「連續 10 秒
    閒置」實際只有兩個樣本,而 TUI 重繪中途、tmux 回半截畫面都是**單張**就足以
    騙人。只靠秒數的話,那一張畫面就能把一個活著的回合翻成閒置。
    """

    def test_one_sample_is_never_enough(self):
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2, samples=0)
        self.assertTrue(self.status()["busy"],
                        "秒數到了但只看過一張畫面 → 不准翻面")

    def test_a_second_independent_sample_lets_it_flip(self):
        """反方向:同一條件再取一次樣就該翻 —— 門檻是「要兩張」,不是「不准翻」。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2, samples=0)
        self.assertTrue(self.status()["busy"])
        self.assertFalse(self.status()["busy"])

    def test_same_cached_pane_twice_counts_as_one_sample(self):
        """同一張快取 pane 被看兩次只算一個樣本。

        首頁列表(`_cc_row_build`)與 status 共用這份狀態,也共用 `_PANE_CACHE`
        的那張 pane —— 不按擷取戳去重的話,兩條路徑會互相幫對方湊樣本數,
        「兩次獨立取樣」就退化成「兩次呼叫」。
        """
        self.busy_hook(age=120.0)
        bridge._CC_PANE_IDLE_SINCE[NAME] = time.time() - 9999
        for _ in range(5):
            idle_s, seen = bridge._cc_pane_idle_streak(
                NAME, IDLE_PANE, bridge._CC_HOOK_STATE[NAME], captured_at=1234.5)
        self.assertEqual(seen, 1, "五次呼叫、同一張擷取 → 仍然只有一個樣本")
        _, seen2 = bridge._cc_pane_idle_streak(
            NAME, IDLE_PANE, bridge._CC_HOOK_STATE[NAME], captured_at=1240.0)
        self.assertEqual(seen2, 2, "換了一張新擷取才加一")


class OscTitleSignalTest(_StatusHarness):
    """第二輪補洞(warning 1):兜底判讀要把 OSC 標題餵進 cc_detect。

    cc_detect 自己的 manifest 把 `osc_title_working`(braille/半圓 spinner 前綴)
    排在優先序 1100 —— 最高,註解寫明「比 pane 內容穩定得多」。第一輪的
    `_cc_pane_idle_for` 卻只傳 pane,等於兜底自願放棄最可靠的那個訊號源。

    成本問清楚了:一次 `tmux display-message`。`_cc_status_core` 是熱路徑(卡片
    follower 每秒一圈、模式切換迴圈最多連按 6 次、審批決策也會打),所以**不**
    無條件抓:只在 hook 與 pane 意見相左、也就是正要拿推論蓋掉對方的那一刻才抓
    (`get_title` 是 lazy 取得器),抓到的再由 `_CC_TITLE_CACHE`(與 pane 同
    `_PANE_CACHE_TTL`)墊著。首頁列表本來就每輪抓一次 title 給 `claudeTitle`,
    改走同一份快取後那條路的 tmux 呼叫反而變少。
    """

    def test_spinner_in_the_title_blocks_the_flip(self):
        """pane 看起來閒置、標題還在轉 → 不准翻面(這正是「pane 內容不可靠、
        標題可靠」的那種畫面:TUI 還沒把 spinner 畫進 pane)。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.title = "⠂ Fermenting…"
        self.assertTrue(self.status()["busy"])

    def test_idle_title_does_not_block_the_flip(self):
        """✳ 前綴 = 回合結束後的靜態標記 → 照翻。"""
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.title = "✳ 做完了"
        self.assertFalse(self.status()["busy"])

    def test_title_revokes_an_inferred_idle(self):
        """另一個方向:推論說 idle、pane 看起來不忙,標題還在轉 → 翻案。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = IDLE_PANE
        self.title = "⠂ Fermenting…"
        self.assertTrue(self.status()["busy"])

    def title_calls(self, fn):
        calls = []
        inner = bridge._tmux_pane_title_cached

        async def _counting(name):
            calls.append(name)
            return await inner(name)

        bridge._tmux_pane_title_cached = _counting
        try:
            fn()
        finally:
            bridge._tmux_pane_title_cached = inner
        return calls

    def test_title_is_only_fetched_at_the_last_moment(self):
        """門檻還沒滿足就不抓 —— 「hook 說 busy、pane 也在轉」那種平常的輪詢
        用不到標題,而 `_cc_status_core` 是熱路徑。"""
        self.busy_hook(age=120.0)
        self.pane = BUSY_PANE
        self.assertEqual(self.title_calls(self.status), [])
        self.reset_state()
        self.busy_hook(age=120.0)             # pane 閒置但連續時間還不夠
        self.pane_idle_since(1.0)
        self.assertEqual(self.title_calls(self.status), [])

    def test_title_is_fetched_when_the_flip_is_imminent(self):
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.assertEqual(self.title_calls(self.status), [NAME],
                         "要翻面的那一刻必須抓一次標題當最後一道否決權")

    def test_no_hook_state_stays_pane_only(self):
        """沒有 hook state 就**不抓** title。

        這條釘的是成本那一半:那條路沒有任何推論要防(= 修前行為),無條件抓
        等於替每個 session 的每次輪詢加一次 tmux round-trip,而
        `_cc_status_core` 是熱路徑。寫成測試是因為「順手多抓一次」看起來總是
        無害 —— 直到它乘上 50 條 session × 每秒一圈。
        """
        self.pane = IDLE_PANE
        self.title = "⠂ Fermenting…"
        calls = self.title_calls(lambda: self.assertFalse(self.status()["busy"]))
        self.assertEqual(calls, [], "沒有 hook state → 一次 title 都不該抓")


class BusySinceSurvivesTest(_StatusHarness):
    """第二輪補洞(warning 3):誤翻不准把 `busy_since` 弄死。

    `_cc_status_core` 原本「看到不忙就 pop `_CC_TURN_STARTED_AT`」。兜底翻面是
    **推論**,下一圈 pane 一轉回來 busy 就自動變回 True —— 但起算點已經被 pop,
    app 的 WorkingBar 從「跳動的秒數」退化成一顆分不出「在跑」與「死了」的
    脈動點,而那顆點正是這整條線要修掉的東西。
    """

    def test_override_keeps_busy_since_and_restores_it(self):
        hook = self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        self.assertFalse(self.status()["busy"])
        self.assertIn(NAME, bridge._CC_TURN_STARTED_AT,
                      "推論翻面不得破壞起算點")
        self.pane = BUSY_PANE                 # pane 轉回來 → 兜底自動撤銷
        st = self.status()
        self.assertTrue(st["busy"])
        self.assertAlmostEqual(st["busy_since"], hook["updated_at"], delta=0.01,
                               msg="撤銷後要報回原本的起算點,不是從現在重算")

    def test_soft_idle_revoked_still_has_busy_since(self):
        """api_error 推論被撤銷的那條路同理(`_cc_api_error_stop` 也不准 pop)。"""
        bridge._CC_TURN_STARTED_AT[NAME] = time.time() - 300
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = BUSY_PANE
        st = self.status()
        self.assertTrue(st["busy"])
        self.assertIn("busy_since", st)

    def test_real_idle_still_clears_the_start_time(self):
        """反方向:真的閒置(hook 說不忙、或根本沒 hook state)照清 —— 不然殘值
        會被下一個沒有 hook 的回合誤報成「已經跑了半小時」。"""
        bridge._CC_TURN_STARTED_AT[NAME] = time.time() - 300
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "hook"}
        self.assertFalse(self.status()["busy"])
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)

    def test_no_hook_state_idle_clears_the_start_time(self):
        bridge._CC_TURN_STARTED_AT[NAME] = time.time() - 300
        self.assertFalse(self.status()["busy"])
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)


class SharedVerdictTest(_StatusHarness):
    """BLOCKER 2:`_cc_status_core` 與 `_cc_row_build` 必須得到**相同**結論。

    第一輪只修了 status。`_cc_row_build`(首頁列表那一行的 running 動畫)有一份
    與修前 status 一模一樣的遮蔽邏輯(`if hook_state: busy = bool(...)`,完全
    不看 pane),所以列表照樣假忙碌到 `_CC_HOOK_TTL` 到期。
    現在兩處都走 `_cc_busy_verdict`;這個 class 釘的是「同一份輸入、兩條路徑、
    同一個結論」—— 日後誰再拷一份出去就會先紅。
    """

    def setUp(self):
        super().setUp()
        self._saved_row = {k: getattr(bridge, k) for k in
                           ("_cc_session_jsonl", "_cc_last_activity",
                            "_cc_session_head", "_cc_pane_title",
                            "_cc_context_usage_cached")}

        async def _jsonl_stub(name, workdir):
            return None

        async def _pane_title_stub(name):
            return None

        bridge._cc_session_jsonl = _jsonl_stub
        bridge._cc_pane_title = _pane_title_stub
        bridge._cc_last_activity = lambda jsonl: (None, None)
        bridge._cc_session_head = lambda jsonl: (None, None)
        bridge._cc_context_usage_cached = lambda jsonl: None

    def tearDown(self):
        for k, v in self._saved_row.items():
            setattr(bridge, k, v)
        super().tearDown()

    def row(self):
        row, _reliable = asyncio.run(bridge._cc_row_build(NAME, "/tmp"))
        return row

    def both(self):
        """兩條路徑各跑一次。狀態(連續閒置計時/張數)刻意共用 —— 生產上它們
        就是共用的,分開重置會把「互相湊樣本數」這個坑藏起來。"""
        return self.status()["busy"], self.row()["busy"]

    def test_fake_busy_hook_is_overridden_on_both_paths(self):
        self.busy_hook(age=120.0)
        self.pane_idle_since(bridge._CC_PANE_IDLE_GRACE + 2)
        s, r = self.both()
        self.assertEqual((s, r), (False, False),
                         "hook 漏發終止事件時,首頁列表不准還在轉")

    def test_real_busy_agrees_on_both_paths(self):
        self.busy_hook(age=5.0)
        self.pane = BUSY_PANE
        s, r = self.both()
        self.assertEqual((s, r), (True, True))

    def test_blocked_pane_agrees_on_both_paths(self):
        self.busy_hook(age=120.0)
        self.pane_idle_since(9999)
        self.pane = BLOCKED_PANE
        s, r = self.both()
        self.assertEqual((s, r), (True, True))

    def test_row_build_has_no_second_copy_of_the_masking_logic(self):
        """結構防線:整份 bridge.py 只准有一個地方做這個判斷。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as f:
            src = f.read()
        needle = 'busy = bool(hook_state.get("busy"))'
        v0 = src.find("async def _cc_busy_verdict(")
        v1 = src.find("\nasync def ", v0 + 10)
        at, hits = src.find(needle), []
        while at >= 0:
            hits.append(at)
            at = src.find(needle, at + 1)
        self.assertTrue(hits, "遮蔽邏輯本體不見了?")
        for at in hits:
            self.assertTrue(v0 < at < v1,
                            "hook 遮蔽的判斷只准住在 _cc_busy_verdict 裡 —— "
                            "外面多一份就是下次「又只修一邊」的種子")
        i = src.find("async def _cc_row_build(")
        j = src.find("async def _cc_row_task(", i)
        self.assertIn("_cc_busy_verdict(", src[i:j])


class InterruptSoftIdleTest(unittest.TestCase):
    """BLOCKER 1:停止鈕不准靠**推論**出來的 idle 謊報成功。

    `_cc_interrupt_core` 的 P0 捷徑是「hook state 新鮮且 busy is False → 不送
    Escape,直接回 {interrupted: True}」。第一刀把推論出來的
    `{busy: False, source: "api_error"}` 寫進了 `_CC_HOOK_STATE`,於是回合其實
    還活著時使用者按停止 → 我們回報成功、一個 Escape 都沒送 = **使用者以為停了,
    其實還在跑**。那比假忙碌嚴重:假忙碌只是顯示錯,這個是控制權失效。
    """

    def setUp(self):
        self.pane = IDLE_PANE
        self.title = ""
        self.sent = []
        self._saved = {k: getattr(bridge, k) for k in
                       ("_tmux_alive", "_tmux_run", "_cc_capture_pane_fresh",
                        "_cc_pane_title_fresh")}

        async def _alive_stub(name):
            return True

        async def _run_stub(*argv, **kw):
            self.sent.append(argv)
            if argv and argv[0] == "send-keys":
                self.pane = IDLE_PANE         # Escape 真的打中了
            return (0, "", "")

        async def _fresh_stub(name):
            return self.pane

        async def _title_stub(name):
            return self.title

        bridge._tmux_alive = _alive_stub
        bridge._tmux_run = _run_stub
        bridge._cc_capture_pane_fresh = _fresh_stub
        bridge._cc_pane_title_fresh = _title_stub
        bridge._CC_HOOK_STATE.pop(NAME, None)

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(bridge, k, v)
        bridge._CC_HOOK_STATE.pop(NAME, None)

    def interrupt(self):
        return asyncio.run(bridge._cc_interrupt_core(NAME))

    def escapes(self):
        return [a for a in self.sent if a and a[0] == "send-keys"]

    def test_inferred_idle_with_a_spinning_pane_really_sends_escape(self):
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = BUSY_PANE
        res = self.interrupt()
        self.assertTrue(self.escapes(),
                        "推論說閒置、pane 還在轉 → 停止鍵必須真的送 Escape")
        self.assertTrue(res["interrupted"])
        self.assertNotEqual(res.get("reason"), "already_idle")

    def test_inferred_idle_blocked_pane_also_sends_escape(self):
        """卡在等人按的框也還活著(cc_detect 判 blocked,不是 idle)。
        pane 不是「明確閒置」就不准走捷徑。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = BLOCKED_PANE
        self.interrupt()
        self.assertTrue(self.escapes())

    def test_inferred_idle_with_a_spinner_only_in_the_title(self):
        """OSC 標題是最穩的忙碌訊號 —— 這條捷徑也要看它(pane 剛被重繪成乾淨
        畫面時,標題還留著 spinner)。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = IDLE_PANE
        self.title = "⠂ Fermenting…"
        self.interrupt()
        self.assertTrue(self.escapes())

    def test_inferred_idle_with_an_idle_pane_keeps_the_shortcut(self):
        """推論 + pane 也確認閒置 → 維持捷徑(連按兩次停止鍵不該多送 Escape)。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "api_error"}
        self.pane = IDLE_PANE
        res = self.interrupt()
        self.assertFalse(self.escapes())
        self.assertEqual(res["reason"], "already_idle")

    def test_real_stop_hook_keeps_the_shortcut_without_touching_tmux(self):
        """真 hook 的 Stop + idle → 完全不動 tmux(原本的 P0 行為,不准回歸:
        盲送 Escape 會打進新 turn 的工具執行期,過去實測卡過 13.5 小時)。"""
        bridge._CC_HOOK_STATE[NAME] = {"busy": False, "updated_at": time.time(),
                                       "source": "hook"}
        self.pane = BUSY_PANE                 # 就算 pane 還留著 spinner 也不翻案
        res = self.interrupt()
        self.assertEqual(res["reason"], "already_idle")
        self.assertEqual(self.sent, [], "一個 tmux 呼叫都不該發生")

    def test_busy_hook_still_sends_escape(self):
        bridge._CC_HOOK_STATE[NAME] = {"busy": True, "updated_at": time.time(),
                                       "source": "hook"}
        self.pane = BUSY_PANE
        self.interrupt()
        self.assertTrue(self.escapes())


class GraceConstantTest(unittest.TestCase):
    """K 的取法要有保證,不能是一個隨手寫的魔術數字。"""

    def test_grace_covers_at_least_two_independent_pane_captures(self):
        """pane 擷取有 `_PANE_CACHE_TTL` 秒快取 —— K 小於 2×TTL 的話,「連續 K
        秒閒置」可能從頭到尾都在看**同一張**快取 pane。這條釘住的是:有人調小
        K 或調大快取 TTL 時會先紅,而不是安靜地退化成一次擷取就翻面。"""
        self.assertGreaterEqual(bridge._CC_PANE_IDLE_GRACE,
                                bridge._PANE_CACHE_TTL * 2)

    def test_grace_is_two_orders_below_the_hook_ttl(self):
        self.assertLess(bridge._CC_PANE_IDLE_GRACE,
                        bridge._CC_HOOK_TTL / 10)

    def test_hook_ttl_was_not_just_shrunk_instead(self):
        """把 TTL 調小只是把假忙碌縮短,沒解決「hook 遮蔽事實」;而且 TTL 另有
        用途(長回合要靠它撐住「它還活著」的訊號,見 `_CC_TURN_STARTED_AT`
        的註解)。這條擋的是日後有人想走這條捷徑。"""
        self.assertEqual(bridge._CC_HOOK_TTL, 600.0)


class FollowerWiringTest(unittest.TestCase):
    """接線自檢 —— 出貨版的 CC 畫面走卡片流 follower,不是 v1
    `/ccsessions/{name}/status`。漏接線就等於沒修(`_cc_pane_blocked` 當年
    函式寫好沒人呼叫,洞開兩個月)。"""

    def setUp(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as f:
            self.src = f.read()

    def test_follower_flattens_before_reading_status(self):
        i = self.src.find("_cc_api_error_stop(name, store)")
        j = self.src.find("st = await _cc_status_core(name)", i)
        self.assertGreater(i, 0, "follower 必須呼叫 _cc_api_error_stop")
        self.assertGreater(j, i, "且必須在取 st 之前 —— 順序反了就慢一圈")

    def test_status_core_consults_the_pane_even_with_a_fresh_hook(self):
        """修之前 `_cc_status_core` 只要 hook state 新鮮就**完全不看 pane**。
        這條釘住兜底還在線上 —— 這個函式是 v1 status 與卡片流 follower 共用的
        同一份真相,補在這裡兩條路一起受益。"""
        i = self.src.find("async def _cc_status_core(")
        j = self.src.find("async def _cc_status_core", i + 10)
        body = self.src[i:j if j > i else i + 6000]
        self.assertIn("_cc_busy_verdict(", body)
        verdict = self.src[self.src.find("def _cc_busy_verdict("):][:4000]
        self.assertIn("_CC_PANE_IDLE_GRACE", verdict)
        self.assertIn("_CC_BUSY_MIN_IDLE_SAMPLES", verdict)

    def test_interrupt_does_not_trust_an_inferred_idle(self):
        """BLOCKER 1 的接線自檢:停止鍵的 already_idle 捷徑必須先排除推論來源。
        `_CC_SOFT_IDLE_SOURCES` 沒出現在 `_cc_interrupt_core` 裡,就代表那條
        捷徑又在照單全收 bridge 自己寫進去的 busy=False。"""
        i = self.src.find("async def _cc_interrupt_core(")
        j = self.src.find("\n_CC_BUSY_RE", i)
        body = self.src[i:j if j > i else i + 8000]
        self.assertIn("_CC_SOFT_IDLE_SOURCES", body)
        self.assertLess(body.find("_CC_SOFT_IDLE_SOURCES"),
                        body.find('"reason": "already_idle"'),
                        "判斷要在回報成功之前")

    def test_the_terminal_flags_are_actually_consumed(self):
        """這些欄位在修之前兩個 repo grep 命中 0。別再變成沒人消費的旗標。"""
        self.assertIn('d.get("isApiErrorMessage")', self.src)
        self.assertIn('d.get("apiError")', self.src)


class TerminalHookEventsTest(unittest.TestCase):
    """第二道終止訊號:`StopFailure` / `Interrupt`。

    2026-12-06 查 Claude Code 2.1.337 的 hook 事件表(從 CLI 二進位的事件清單
    與內建說明讀出,見 commit 說明)確認:
      ‧ `Stop` 的語意是「Right before Claude concludes its response」= **正常**
        收尾;
      ‧ `StopFailure` 官方說明原文「Fires **instead of** Stop when an API error
        (rate limit, auth failure, etc.) ended the turn. Fire-and-forget」——
        所以上游 API 錯誤結束的那一輪根本不會有 Stop,只裝 Stop 等於對這一整類
        結束瞎了,正是這次假忙碌的 hook 側根因;
      ‧ `Interrupt` 帶 source(user|session|system)= 回合被誰停掉。
    同一份事件表裡沒有別的「回合結束」候選 —— SessionEnd 是整個 session 收掉,
    Notification 是通知,都不能當回合終止訊號。
    """

    def setUp(self):
        bridge._CC_HOOK_STATE.pop(NAME, None)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def tearDown(self):
        bridge._CC_HOOK_STATE.pop(NAME, None)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def test_the_three_terminal_events_are_tracked(self):
        for ev in ("Stop", "StopFailure", "Interrupt"):
            self.assertIn(ev, bridge._CC_TERMINAL_HOOK_EVENTS)
            self.assertIn(ev, bridge._CC_TRACKED_HOOK_EVENTS)
        self.assertIn("UserPromptSubmit", bridge._CC_TRACKED_HOOK_EVENTS)

    def test_stop_failure_ends_the_turn(self):
        bridge._cc_hook_commit(NAME, "UserPromptSubmit", {"cwd": "/tmp"}, "", "t")
        self.assertTrue(bridge._CC_HOOK_STATE[NAME]["busy"])
        st = bridge._cc_hook_commit(
            NAME, "StopFailure",
            {"cwd": "/tmp", "error": "connection_failed",
             "last_assistant_message": "一半就斷了"}, "", "t")
        self.assertFalse(st["busy"])
        self.assertEqual(st["last_assistant_message"], "一半就斷了",
                         "StopFailure 的 payload 也帶這欄,別丟掉")
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)

    def test_interrupt_ends_the_turn(self):
        bridge._cc_hook_commit(NAME, "UserPromptSubmit", {"cwd": "/tmp"}, "", "t")
        st = bridge._cc_hook_commit(NAME, "Interrupt",
                                    {"cwd": "/tmp", "source": "user"}, "", "t")
        self.assertFalse(st["busy"])
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)

    def test_extra_hooks_are_version_gated(self):
        """不認得的事件名會讓 CC 的 settings schema 檢查整個 hooks 物件報
        unrecognized_keys —— 連本來好的 UserPromptSubmit/Stop 都可能一起失效。
        所以舊 CLI 維持原本兩個(= 現狀,不回歸),版本問不到也走保守路。"""
        saved = list(bridge._CC_CLI_VERSION_CACHE)
        try:
            bridge._CC_CLI_VERSION_CACHE[:] = [(2, 1, 337)]
            self.assertEqual(bridge._cc_hook_events_to_install(),
                             bridge._CC_TRACKED_HOOK_EVENTS)
            bridge._CC_CLI_VERSION_CACHE[:] = [(2, 1, 200)]
            self.assertEqual(bridge._cc_hook_events_to_install(),
                             ("UserPromptSubmit", "Stop"))
            bridge._CC_CLI_VERSION_CACHE[:] = [None]
            self.assertEqual(bridge._cc_hook_events_to_install(),
                             ("UserPromptSubmit", "Stop"),
                             "問不到版本就保守 —— 寧可少一道訊號")
        finally:
            bridge._CC_CLI_VERSION_CACHE[:] = saved

    def test_installed_settings_carry_every_tracked_event(self):
        """真的寫出去那一步也要驗 —— 事件表改了但寫入迴圈沒跟上,就是
        「函式寫好了沒接線」的老病。"""
        saved = list(bridge._CC_CLI_VERSION_CACHE)
        wd = tempfile.mkdtemp(prefix="cc-hooks-")
        try:
            bridge._CC_CLI_VERSION_CACHE[:] = [(2, 1, 337)]
            bridge._cc_native_hooks(wd)
            with open(os.path.join(wd, ".claude", "settings.json"),
                      encoding="utf-8") as f:
                hooks = json.load(f)["hooks"]
            for ev in bridge._CC_TRACKED_HOOK_EVENTS:
                self.assertIn(ev, hooks)
            # 重跑不該越疊越多(原本就有的冪等性,別被這刀弄壞)。
            bridge._cc_native_hooks(wd)
            with open(os.path.join(wd, ".claude", "settings.json"),
                      encoding="utf-8") as f:
                again = json.load(f)["hooks"]
            self.assertEqual({k: len(v) for k, v in again.items()},
                             {k: len(v) for k, v in hooks.items()})
        finally:
            bridge._CC_CLI_VERSION_CACHE[:] = saved

    def test_this_box_really_has_the_extra_events(self):
        """前提自檢:閘門訂在 2.1.337 是因為那版實測有這兩個事件。這台的 CLI
        若比閘門舊,上面那些就只是在測一條永遠走不到的路 —— 讓它說出來。"""
        ver = bridge._cc_cli_version()
        if not ver:
            self.skipTest("問不到 claude --version(這台沒裝 CLI)")
        self.assertGreaterEqual(ver, bridge._CC_EXTRA_HOOK_MIN_VERSION,
                                f"這台是 {ver},比閘門舊 → 實機不會裝到新 hook")


if __name__ == "__main__":
    unittest.main(verbosity=2)
