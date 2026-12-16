"""S1 CC jsonl digest 行為驗證 — #15 稽核補洞:cc_event_to_cards / cc_status_label
一直只有間接覆蓋(S2/S3/B3 走 codex/persona 路徑),本檔直測契約 §1/§2 的 CC 面。"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

# 這支是「腳本式驗收」(repo 慣例:python3 tests/test_carddigest_s1.py):測試邏輯直接寫在
# 模組層、用 sys.exit() 回報結果。被 `unittest discover` 匯入時,那些程式碼會在
# import 期間執行 —— 一來 SystemExit 會被 loader 記成 `_FailedTest` ERROR(就算
# 腳本自己是全過的也一樣紅),二來它在模組層設的 os.environ / monkeypatch /
# bridge 全域會照順序潑到同一批的其他測試上(bridge 早就被別人 import 過,
# `os.environ.setdefault` 這時已經不算數)。
#
# 正式行為不動,只在測試側宣告「這支要自己的行程」:被匯入就明確 skip,
# 直接執行照舊完整跑。
if __name__ != "__main__":
    import unittest as _unittest

    raise _unittest.SkipTest(
        "腳本式驗收,module 層即執行 + sys.exit,需獨立行程:"
        "python3 tests/test_carddigest_s1.py"
    )

import sys
import os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import carddigest as cd

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


# 1. user 純文字 → 1 張 text 卡;id 由 uid 衍生(重放同 id)
ev = {"type": "user", "timestamp": "2026-07-26T10:00:00Z",
      "message": {"content": "跑個測試"}}
cards = cd.cc_event_to_cards(ev, uid="u1", turn_id="t1")
check("user 文字 → 1 張 text 卡", len(cards) == 1 and cards[0]["kind"] == "text")
check("卡 id 由 uid 衍生(replay 穩定)", cards[0]["id"] == "card-cc-u1-0")
check("CC 卡一律 rev=1/final(整行事件無部分修訂)",
      cards[0]["rev"] == 1 and cards[0]["final"] is True)
from datetime import datetime, timezone
_want = datetime(2026, 7, 26, 10, tzinfo=timezone.utc).timestamp()
check("timestamp ISO8601 → epoch", cards[0]["ts"] == _want)

# 2. 管線訊息(harness/系統)不出卡
for tag in cd.PLUMBING_TAGS:
    ev = {"type": "user", "message": {"content": f"{tag} 內部管線"}}
    if cd.cc_event_to_cards(ev, uid="p1"):
        check(f"管線訊息不出卡:{tag}", False)
        break
else:
    check("管線訊息不出卡(PLUMBING_TAGS 全數)", True)

# 2b. 壓縮交接包不出卡(2026-12-16 回歸)
#     context 滿了 → CC 把前段摘要成一包,當「第一則 user 訊息」塞回新視窗。
#     它不是善彰打的字,卻**每次壓縮都漏成一顆紅泡泡**:PLUMBING_TAGS 只嗅前
#     80 字,而這包開頭是 "This session is being continued...",
#     `<system-reminder>` 要到第 153 字才出現,整個落在窗外。
#     根治靠 CC 自己寫的旗標,不靠字串比對。
_COMPACT_HEAD = ("This session is being continued from a previous conversation "
                 "that ran out of context. The summary below covers the earlier "
                 "portion of the conversation.\n\n<system-reminder>\n"
                 "<tools-used-before-summary>Bash, Read</tools-used-before-summary>\n"
                 "</system-reminder>\n\nSummary:\n1. Primary Request and Intent:\n")
check("前提:交接包的標籤真的落在 80 字窗外(沒有這條,下面兩檢查沒有意義)",
      not any(tag in _COMPACT_HEAD.lstrip()[:80] for tag in cd.PLUMBING_TAGS))
ev = {"type": "user", "timestamp": "2026-12-16T03:00:00Z",
      "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
      "message": {"content": _COMPACT_HEAD}}
check("壓縮交接包不出卡(isCompactSummary)",
      cd.cc_event_to_cards(ev, uid="c1", turn_id="t1") == [])
# 開頭換成那支 artifact 標籤(善彰 2026-12-16 截圖的那一包)照樣要擋掉
ev2 = {"type": "user", "isCompactSummary": True,
       "message": {"content": "<artifact-content-authored-by-others/>\n"
                              "The summarized conversation included Artifact "
                              "content written by people other than you.\n"
                              + _COMPACT_HEAD}}
check("壓縮交接包不出卡(開頭是 artifact 標籤的變體)",
      cd.cc_event_to_cards(ev2, uid="c2") == [])
# 旗標只擋 user:assistant 的輸出不准因為旗標被靜默吃掉
ev3 = {"type": "assistant", "isVisibleInTranscriptOnly": True,
       "message": {"content": [{"type": "text", "text": "這句要留著"}]}}
check("旗標不吃 assistant 輸出",
      len(cd.cc_event_to_cards(ev3, uid="c3")) == 1)
# 沒旗標的真人輸入不受影響(就算他真的打了這句話)
ev4 = {"type": "user", "message": {"content": _COMPACT_HEAD}}
check("沒旗標 = 照舊當成人打的字(不誤殺)",
      len(cd.cc_event_to_cards(ev4, uid="c4")) == 1)
check("is_harness_event 對非 dict 不炸",
      cd.is_harness_event(None) is False and cd.is_harness_event("x") is False)

# 3. assistant 三種 block → markdown / 💭text / tool_call
ev = {"type": "assistant", "message": {"content": [
    {"type": "text", "text": "都綠了"},
    {"type": "thinking", "thinking": "想一下"},
    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q\nxx"}},
]}}
cards = cd.cc_event_to_cards(ev, uid="a1", turn_id="t1")
check("assistant 3 blocks → 3 卡", [c["kind"] for c in cards] ==
      ["markdown", "text", "tool_call"])
check("thinking 卡帶 💭 前綴", cards[1]["body"]["text"].startswith("💭"))
check("tool_call summary 取首行", cards[2]["body"]["summary"] == "pytest -q")
check("所有卡都有 fallback_text",
      all(c["body"].get("fallback_text") for c in cards))

# 4. Edit tool_use → tool_call.patch(契約 §2;#38 深路徑不截斷)
deep = "/very/deep/nested/path/" + "x" * 200 + "/file.py"
ev = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": "Edit",
     "input": {"file_path": deep, "old_string": "a=1", "new_string": "a=2"}},
]}}
cards = cd.cc_event_to_cards(ev, uid="e1")
patch = cards[0]["body"].get("patch")
check("Edit → patch 附卡", bool(patch) and patch.get("path") == deep)
check("patch 統計 +1/-1", patch.get("adds") == 1 and patch.get("dels") == 1)
check("summary 深路徑不被 140 攔腰砍(#38)",
      cards[0]["body"]["summary"] == deep)

# 5. tool_result → tool_result 卡 + 截斷
long_out = "y" * (cd._TOOL_RESULT_MAX + 500)
ev = {"type": "user", "message": {"content": [
    {"type": "tool_result", "content": long_out},
]}}
cards = cd.cc_event_to_cards(ev, uid="r1")
check("tool_result → 1 張 tool_result 卡",
      len(cards) == 1 and cards[0]["kind"] == "tool_result")
check("tool_result 超長截斷", cards[0]["body"]["text"].endswith("…(截斷)"))

# 6. 未知事件型別 → 0 卡(向前相容)
check("未知型別不出卡", cd.cc_event_to_cards({"type": "summary"}, uid="z") == [])

# 7. cc_status_label 人話全表(契約 §1 session.status)
check("等待核准 優先於一切", cd.cc_status_label(True, {"q": "?"}, "Bash") == "等待核准")
check("待命", cd.cc_status_label(False, None) == "待命")
check("執行工具:Bash", cd.cc_status_label(True, None, "Bash") == "執行工具:Bash")
check("思考中(無輸出)", cd.cc_status_label(True, None, "", False) == "思考中")
check("回覆中(已見文字)", cd.cc_status_label(True, None, "", True) == "回覆中")

print()
if fails:
    print("FAILED:", len(fails))
    sys.exit(1)
print("ALL PASS")
