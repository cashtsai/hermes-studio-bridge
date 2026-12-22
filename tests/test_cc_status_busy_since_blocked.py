"""CC status 要讓手機看得出「在跑多久」與「在等人」。

2026-10-12 上架前的信任度稽核,兩個洞:

**① 分不出「在跑」和「死了」。** app 的 WorkingBar 只有一顆脈動點,2 秒與
20 分鐘長得一模一樣。遠端遙控最怕的就是這個 —— 使用者的唯一選項是走回電腦
前看,而那正好推翻 Pocket 的定位。bridge 本來就在 UserPromptSubmit hook 裡
知道回合何時開始,只是沒回給 app。

**② 隱形卡住(2026-08-18 事故)。** pane 停在一個 `_cc_prompt` 接不住的確認
框(當時是 `Switch model?`)→ hook 說不忙、prompt 回 None → 回給 app 的狀態
與「真的閒置」**逐欄相同**。使用者在 App 送的每個指令都進不去 modal,他以為
在改模型,其實一次都沒生效,只覺得「session 叫不起來」。
`_cc_pane_blocked` 這支判讀函式 2026-08-16 就寫好了,但在這刀之前**沒有任何
生產呼叫點**,所以洞一直開著。

釘住的事:
  ‧ busy_since 來自 UserPromptSubmit,不是「我第一次看到它在忙」
  ‧ 不知道就不報(省略欄位),不給一個會對長回合說「已 2 秒」的數字
  ‧ Stop → 清掉;看到 busy=False 也清掉(防 Stop hook 漏掉)
  ‧ blocked 只在 prompt 解不出、又不忙、又被 cc_detect 判為 blocked 時為真
    —— 不猜選項(猜了就是替使用者按鈕)
"""
import _isolation  # noqa: F401

import asyncio
import os
import sys
import tempfile
import time
import unittest

_TMP = tempfile.mkdtemp(prefix="cc-status-busy-")
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))
os.environ.setdefault("BRIDGE_TOKEN", "test-unit-token")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import cc_detect  # noqa: E402

NAME = "unit-cc-status"

# 2026-08-18 事故的那個框(model_switch_confirm 規則)。
BLOCKED_PANE = """\
────────────────────────────────────────
 Switch model?
 ❯ 1. Yes, switch to sonnet
   2. No, go back
   Enter to confirm · Esc to cancel
"""

IDLE_PANE = """\
────────────────────────────────────────
 ❯
   ? for shortcuts
"""


class _Harness(unittest.TestCase):
    """把 _cc_status_core 的外部依賴全換掉,只留要測的那段邏輯。"""

    def setUp(self):
        self.pane = IDLE_PANE
        self.hook = None
        self._saved = {}
        for attr, fn in (
            ("_tmux_alive", lambda name: self._alive),
            ("_tmux_capture_cached", lambda name: self.pane),
            ("_cc_fresh_hook_state", lambda name: self.hook),
            ("_cc_prompt", lambda pane: None),
            ("_cc_conf_rows", lambda: []),
            ("_cc_refine_q_index", lambda name, prompt: None),
        ):
            self._saved[attr] = getattr(bridge, attr)
        self._alive = True

        async def _alive_stub(name):
            return self._alive

        async def _capture_stub(name):
            return self.pane

        async def _refine_stub(name, prompt):
            return None

        bridge._tmux_alive = _alive_stub
        bridge._tmux_capture_cached = _capture_stub
        bridge._cc_fresh_hook_state = lambda name: self.hook
        bridge._cc_prompt = lambda pane: None
        bridge._cc_conf_rows = lambda: []
        bridge._cc_refine_q_index = _refine_stub
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def tearDown(self):
        for attr, fn in self._saved.items():
            setattr(bridge, attr, fn)
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def status(self):
        return asyncio.run(bridge._cc_status_core(NAME))


class BusySinceTest(_Harness):

    def test_busy_since_comes_from_hook_turn_start(self):
        started = time.time() - 300          # 跑了 5 分鐘
        bridge._CC_TURN_STARTED_AT[NAME] = started
        self.hook = {"busy": True, "updated_at": time.time()}
        st = self.status()
        self.assertTrue(st["busy"])
        self.assertAlmostEqual(st["busy_since"], started, places=3,
                               msg="必須是回合真正的起算點,不是「現在」")

    def test_unknown_start_is_omitted_not_faked(self):
        """bridge 重啟後、或回合從 Mac 直接起的,我們不知道起算點。

        這時**不給數字**:一個對跑了半小時的回合說「已 2 秒」的計時器,比沒有
        計時器更傷 —— 它會讓使用者以為剛送出去,然後等更久。
        """
        self.hook = {"busy": True, "updated_at": time.time()}
        st = self.status()
        self.assertTrue(st["busy"])
        self.assertNotIn("busy_since", st)

    def test_hook_ttl_does_not_erase_the_timer(self):
        """_CC_HOOK_STATE 有 600 秒 TTL;長回合過了 10 分鐘正是最需要
        「它還活著」訊號的時候,所以起算點刻意存在另一份沒有 TTL 的 dict。"""
        started = time.time() - 3600
        bridge._CC_TURN_STARTED_AT[NAME] = started
        self.hook = None                      # TTL 過期 → 回退 pane 判讀
        self.pane = "esc to interrupt"        # pane 說在忙
        st = self.status()
        self.assertTrue(st["busy"], "pane 說在忙就是在忙")
        self.assertAlmostEqual(st["busy_since"], started, places=3)

    def test_idle_poll_clears_a_leaked_start(self):
        """Stop hook 漏掉的防線:看到 busy=False 就清掉。

        沒有這條,下一個回合會繼承一個過早的起算點,畫面謊報「已 3 小時」。
        """
        bridge._CC_TURN_STARTED_AT[NAME] = time.time() - 9999
        self.hook = {"busy": False, "updated_at": time.time()}
        st = self.status()
        self.assertFalse(st["busy"])
        self.assertNotIn("busy_since", st)
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)

    def test_dead_tmux_clears_start(self):
        bridge._CC_TURN_STARTED_AT[NAME] = time.time()
        self._alive = False
        st = self.status()
        self.assertFalse(st["running"])
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)


class BlockedTest(_Harness):

    def test_the_2026_08_18_pane_is_reported_as_blocked(self):
        self.pane = BLOCKED_PANE
        self.hook = {"busy": False, "updated_at": time.time()}
        st = self.status()
        self.assertFalse(st["busy"])
        self.assertIsNone(st["prompt"], "前提:_cc_prompt 接不住這個框")
        self.assertTrue(st["blocked"],
                        "它在等人 —— 這正是「session 叫不起來」的那個狀態")

    def test_cc_detect_really_classifies_that_pane_as_blocked(self):
        """前提自檢:上面那條靠的是 manifest 規則,規則漂了這裡會先紅。"""
        self.assertEqual(cc_detect.classify(BLOCKED_PANE)["state"], "blocked")


    def test_plain_idle_is_not_blocked(self):
        """不得誤報 —— 誤報的代價是使用者去找一個不存在的確認框。"""
        self.pane = IDLE_PANE
        self.hook = {"busy": False, "updated_at": time.time()}
        self.assertFalse(self.status()["blocked"])

    def test_busy_is_never_blocked(self):
        self.pane = BLOCKED_PANE
        self.hook = {"busy": True, "updated_at": time.time()}
        self.assertFalse(self.status()["blocked"], "在跑就不是在等人")

    def test_parsed_prompt_wins_over_blocked(self):
        """解得出選項 → app 已經有答題卡可按,不要再多一條「它在等人」。"""
        self.pane = BLOCKED_PANE
        self.hook = {"busy": False, "updated_at": time.time()}
        bridge._cc_prompt = lambda pane: {"semantic": "permission",
                                          "options": ["Yes", "No"]}
        self.assertFalse(self.status()["blocked"])

    def test_blocked_field_always_present(self):
        """app 可以無條件讀這欄,不必區分「沒這欄」與「False」。"""
        self.hook = {"busy": False, "updated_at": time.time()}
        self.assertIn("blocked", self.status())


class WiringTest(unittest.TestCase):
    """這個 class **不** stub 任何東西 —— 問的是真貨。"""

    def test_real_cc_prompt_cannot_parse_the_blocked_pane(self):
        """**前提的真正自檢。**

        BlockedTest 把 `_cc_prompt` 換成回 None 的假貨。如果真貨其實解得出這個
        框,那整條修就是在補一個不存在的洞 —— 而測試會一直綠。這條直接問真貨。
        """
        self.assertIsNone(bridge._cc_prompt(BLOCKED_PANE),
                          "真的 _cc_prompt 若解得出來,blocked 這條就沒必要")
        self.assertFalse(bridge._cc_pane_busy(BLOCKED_PANE))
        self.assertTrue(bridge._cc_pane_blocked(BLOCKED_PANE))


    def test_hook_commit_records_and_clears_turn_start(self):
        body = {"cwd": "/tmp", "last_assistant_message": "done"}
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)
        bridge._cc_hook_commit(NAME, "UserPromptSubmit", body, "", "test")
        self.assertIn(NAME, bridge._CC_TURN_STARTED_AT)
        bridge._cc_hook_commit(NAME, "Stop", body, "", "test")
        self.assertNotIn(NAME, bridge._CC_TURN_STARTED_AT)

    def test_new_turn_resets_the_clock(self):
        bridge._CC_TURN_STARTED_AT[NAME] = time.time() - 9999
        bridge._cc_hook_commit(NAME, "UserPromptSubmit", {"cwd": "/tmp"}, "", "t")
        self.assertLess(time.time() - bridge._CC_TURN_STARTED_AT[NAME], 5,
                        "新輸入 = 新回合,舊起算點必須被覆寫")
        bridge._CC_TURN_STARTED_AT.pop(NAME, None)

    def test_v2_card_follower_forwards_both_fields(self):
        """**出貨版的 CC 畫面走卡片流**,不是 v1 /ccsessions status。

        follower 的 status 是逐欄手組的 —— 漏掉這兩欄,整個修就只在使用者關掉
        卡片流旗標時才有效(= 沒人看得到的修)。這正是 `_cc_pane_blocked` 當年
        的下場:函式寫好了,沒接線,洞開兩個月。
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('status["busy_since"] = st["busy_since"]', src)
        self.assertIn('status["blocked"] = True', src)

    def test_pane_blocked_has_a_production_call_site(self):
        """這支 2026-08-16 寫好但沒人呼叫,洞因此開到 10-13。別再變孤兒。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertGreaterEqual(src.count("_cc_pane_blocked("), 2,
                                "定義 + 至少一個呼叫點")


class ModelFieldTest(_Harness):
    """status 要帶 `model`(現用模型)。沒有它,app 設定面板的模型 picker
    只在「切換成功回讀後」才有值 → 首次開面板三選項全不亮,看起來像點了
    沒反應(2026-11-02 機主回報)。來源是 model pin = spawn 實際帶的 --model
    / live 切換後寫回的值。"""

    def setUp(self):
        super().setUp()
        self._saved_pin = bridge._cc_read_pin
        self._model = ""
        bridge._cc_read_pin = lambda d, n: (
            self._model if d == bridge._CC_MODEL_PIN_DIR else "")

    def tearDown(self):
        bridge._cc_read_pin = self._saved_pin
        super().tearDown()

    def test_model_pin_surfaces_in_status(self):
        self._model = "opus"
        self.hook = {"busy": False, "updated_at": time.time()}
        self.assertEqual(self.status().get("model"), "opus")

    def test_no_pin_omits_model_not_empty(self):
        """沒 pin(跟隨 CLI 預設)→ **省略**欄位,不回空字串 —— app 自己退回
        「未知」不亂標一個選項。"""
        self._model = ""
        self.hook = {"busy": False, "updated_at": time.time()}
        self.assertNotIn("model", self.status())

    def test_custom_model_passes_through(self):
        self._model = "claude-sonnet-4-6"
        self.hook = {"busy": False, "updated_at": time.time()}
        self.assertEqual(self.status().get("model"), "claude-sonnet-4-6")


class ModelSwitchPersistsTest(unittest.TestCase):
    """模型切換成功後要**落地** —— 否則 status 永遠讀到舊值(修的另一半),
    而且 session 重啟會彈回預設模型。

    ⚠️ P6(2026-12-22):原本釘的是 tmux 路徑「切完要寫 `~/.config/ccsess/model`
    的 pin」。那條路連同 `/model` 打進 TUI 整支刪了,約束本身沒退休 —— cc2 的
    落地點是 registry(`apply_runtime_settings` 結尾的 `self.registry.save()`),
    這裡改釘那一處。"""

    def test_apply_runtime_settings_saves_the_registry(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "cc_sdk.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("async def apply_runtime_settings(")
        j = src.index("\n    async def ", i + 10)
        self.assertIn("self.registry.save()", src[i:j],
                      "切了模型/模式卻不落地 = 重啟彈回舊值")

    def test_v1_model_endpoint_goes_through_it(self):
        """v1 `/ccsessions/{name}/model` 必須走同一支轉接,不可以自己改欄位
        (自己改 = 繞過落地那一步,就是上面那個 bug 的復發形狀)。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "bridge.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index('@app.post("/ccsessions/{name}/model")')
        j = src.index("\n\n\n", i)
        self.assertIn("_v2_cc2_model_compat(name, request)", src[i:j])


class CodexTurnStartedAtTest(unittest.TestCase):
    """CX 也要有回合計時 —— 不然 CC 有、CX 沒有,同一支 App 兩套體驗。

    資料本來就在(`turn/started` 早就記了 `CODEX_APP.turn_started_at`),缺的
    只是回給 app 這一步。
    """

    def setUp(self):
        self.tid = "th-unit-cx"
        CODEX_APP = bridge.CODEX_APP
        self._saved_active = dict(CODEX_APP.active_turns)
        self._saved_started = dict(CODEX_APP.turn_started_at)
        self._saved_rs = CODEX_APP.runtime_status
        self._saved_alive = CODEX_APP.is_server_alive
        CODEX_APP.is_server_alive = lambda: True

    def tearDown(self):
        CODEX_APP = bridge.CODEX_APP
        CODEX_APP.active_turns.clear(); CODEX_APP.active_turns.update(self._saved_active)
        CODEX_APP.turn_started_at.clear(); CODEX_APP.turn_started_at.update(self._saved_started)
        CODEX_APP.runtime_status = self._saved_rs
        CODEX_APP.is_server_alive = self._saved_alive

    def _summary(self, runtime="running"):
        bridge.CODEX_APP.runtime_status = lambda tid, raw="": runtime
        return bridge._codex_enrich_summary({"thread_id": self.tid, "status": runtime})

    def test_active_turn_reports_its_start(self):
        started = time.time() - 420
        bridge.CODEX_APP.active_turns[self.tid] = "turn-1"
        bridge.CODEX_APP.turn_started_at[self.tid] = started
        s = self._summary()
        self.assertTrue(s["activeTurn"])
        self.assertAlmostEqual(s["turnStartedAt"], started, places=3)

    def test_provider_started_turn_gets_no_fake_start(self):
        """provider 自己起的回合(桌面版/VS Code/CLI)我們沒有 turn/started。

        上一輪的殘值絕不可以頂上去 —— 那會對剛開始的回合說「已 3 小時」。
        """
        bridge.CODEX_APP.turn_started_at[self.tid] = time.time() - 9999
        bridge.CODEX_APP.active_turns.pop(self.tid, None)   # 我們沒看到 turn/started
        s = self._summary(runtime="running")
        self.assertTrue(s["activeTurn"], "provider 說 running 仍算在跑")
        self.assertNotIn("turnStartedAt", s, "但不得給一個我們其實不知道的起算點")

    def test_idle_thread_has_no_start(self):
        bridge.CODEX_APP.active_turns.pop(self.tid, None)
        bridge.CODEX_APP.turn_started_at.pop(self.tid, None)
        s = self._summary(runtime="idle")
        self.assertNotIn("turnStartedAt", s)

    def test_turn_completed_clears_the_start(self):
        src = open(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "bridge.py"), encoding="utf-8").read()
        self.assertIn("self.turn_started_at.pop(tid, None)", src,
                      "turn/completed 必須清掉起算點,否則殘值會被下一輪繼承")


class CodexDigestBusySinceTest(unittest.TestCase):
    """CX 的卡片流 status 也要帶 busy_since。

    出貨版的 CX 畫面走卡片流(CodexCardSessionView),它讀的是
    `session.status`,不是 v1 的 session 列表 —— 只改 `_codex_enrich_summary`
    會是一個看不到的修(同 CC 那條的教訓)。
    """

    def _digest(self):
        import carddigest
        return carddigest.CodexThreadDigest()

    def test_turn_started_sets_busy_since(self):
        d = self._digest()
        d.seeded = True
        d.handle("turn/started", {"turn": {"id": "t1"}})
        st = d.store.status
        self.assertTrue(st["busy"])
        self.assertAlmostEqual(st["busy_since"], d.turn_started_at, places=3)
        self.assertLess(time.time() - st["busy_since"], 5)

    def test_turn_completed_drops_busy_since(self):
        d = self._digest()
        d.seeded = True
        d.handle("turn/started", {"turn": {"id": "t1"}})
        d.handle("turn/completed", {"turn": {"id": "t1"}})
        st = d.store.status
        self.assertFalse(st["busy"])
        self.assertNotIn("busy_since", st,
                         "回合結束仍留著 → 下一輪會繼承過早的起算點")


if __name__ == "__main__":
    unittest.main(verbosity=2)
