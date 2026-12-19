"""CC lane 貼上包裝拆除(fix/cc-pasted-content-unwrap)測試。

病史(機主 2026-12-19 截圖,FLiPER session):app 用「回覆內容」送出
blockquote+本文,bridge 經 tmux 貼進 CC TUI 時被 harness 包成
<pasted_content id="N">…</pasted_content id="N">。transcript 回顯原樣出卡 →
app 泡泡露出標籤,且文字與 input-accepted 卡對不上 → 去重失效,同一則
訊息畫兩份。

1. 包裝整則訊息 → 卡文字 = 內文(無標籤),與 app 送出原文一致。
2. 關閉標籤無 id → 一樣拆得掉(容錯)。
3. 無包裝 → 原樣不動。
4. merge_input_accepted_echo:拆包裝後的回顯與 accepted 卡文字對位成功,
   收斂回同一張卡(不再開第二顆泡泡)。
5. 水管訊息(<system-reminder> 開頭)仍被濾掉,不受拆包裝影響。
"""
import _isolation  # noqa: F401  # 測試隔離閂:必須是第一個 import(2026-08-15 事故防線,見 tests/_isolation.py)

# 腳本式驗收(repo 慣例:python3 tests/test_carddigest_cc_pasted_wrap.py),
# 被 unittest discover 匯入時明確 skip,理由同 test_carddigest_cc_images.py。
if __name__ != "__main__":
    import unittest as _unittest

    raise _unittest.SkipTest(
        "腳本式驗收,module 層即執行 + sys.exit,需獨立行程:"
        "python3 tests/test_carddigest_cc_pasted_wrap.py"
    )

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import carddigest as cd  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


SENT = "> 三件事都上線了:\n> | 洞 | 修法 |\n\n那幫我合啟出"
WRAPPED = f'<pasted_content id="6497">\n{SENT}\n</pasted_content id="6497">'


def user_event(content, uuid="u1"):
    return {"type": "user", "uuid": uuid, "timestamp": "2026-12-19T06:28:00Z",
            "message": {"role": "user", "content": content}}


# 1. 包裝整則 → 內文,無標籤
cards = cd.cc_event_to_cards(user_event(WRAPPED), "u1")
check("wrapped → 1 card", len(cards) == 1)
txt = (cards[0].get("body") or {}).get("text") if cards else ""
check("wrapped → inner text only", txt == SENT)
check("wrapped → no tag leakage", "pasted_content" not in (txt or ""))

# 2. 關閉標籤無 id → 容錯拆除
noid = f'<pasted_content id="7">\n{SENT}\n</pasted_content>'
cards2 = cd.cc_event_to_cards(user_event(noid, "u2"), "u2")
txt2 = (cards2[0].get("body") or {}).get("text") if cards2 else ""
check("closing tag without id still unwraps", txt2 == SENT)

# 3. 無包裝 → 原樣
cards3 = cd.cc_event_to_cards(user_event(SENT, "u3"), "u3")
txt3 = (cards3[0].get("body") or {}).get("text") if cards3 else ""
check("plain text untouched", txt3 == SENT)

# 4. 拆包裝後 echo 與 accepted 卡收斂成同一張
accepted = cd.make_input_accepted_card("cc.flipr", None, SENT, ts=1.0)
store = types.SimpleNamespace(cards={accepted["id"]: accepted},
                              order=[accepted["id"]])
echo = cd.cc_event_to_cards(user_event(WRAPPED, "u4"), "u4")[0]
merged = cd.merge_input_accepted_echo(store, echo)
check("echo merges into accepted card", merged.get("id") == accepted["id"])
check("merged origin = transcript.echo",
      (merged.get("body") or {}).get("origin") == "transcript.echo")

# 5. 水管訊息照濾
plumb = cd.cc_event_to_cards(user_event("<system-reminder>x</system-reminder>",
                                        "u5"), "u5")
check("plumbing still filtered", plumb == [])

print()
if fails:
    print(f"{len(fails)} FAILED: {fails}")
    sys.exit(1)
print("all pass")
sys.exit(0)
