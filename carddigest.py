from __future__ import annotations
"""Phase 0 §2 — 伺服器端卡片 digest（Terminal Gateway 契約的核心模組）。

一份 parser、伺服器端、所有終端共享（手機 / ESP32 / e-paper 吃同一套）：
provider 原始事件 → 卡片 schema v1 + session 事件信封 {seq, ts, type, data}。

S1 = Claude Code transcript jsonl（本檔 `cc_event_to_cards`）。
S2（codex app-server 事件）/ S3（persona stream）之後各自加一個
`*_to_cards`，共用同一個 `make_card` / `SessionCardStore`。

契約權威文件：studio-os/docs/PHASE0_TERMINAL_GATEWAY_CONTRACT.md（改契約先改文件）。
鐵律：每張卡的 body 必附 `fallback_text` —— 不認得 kind 的 client 一律渲染
它，舊 client 永不壞。
"""

import asyncio
import json
import os
import hashlib
import re
import time
from collections import OrderedDict

import cjk_text
import media_artifacts
from visual_envelope import VisualEnvelopeError, normalize_visual_envelope


def _epoch(ts) -> float:
    """CC jsonl timestamp（ISO8601 或 epoch）→ epoch float；解不動就當下。"""
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str) and ts:
        try:
            from datetime import datetime
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


TS_DEFAULT_KEY = "ts_default"
"""內部旗標:標記這張卡的 ts 是「呼叫端明確給的權威時間」還是「make_card 補的
now」。`upsert_card` 只信任明確給的時間,補的 now 一律不覆寫既有卡的時間 ——
原本兩者混在一起無法分辨,才需要用 min() 一律夾住,而 min() 又跟
`_same_card` 的「ts 差 > 1s 就算變更」互相打架成 livelock(見 upsert_card)。
旗標會在 `upsert_card` 落地前被 `_take_ts_default()` 摘掉,不會外流給 app。"""


def _mark_ts(card: dict, explicit: bool) -> dict:
    """標記/清除 TS_DEFAULT_KEY。呼叫端覆寫過 ts 之後要記得標成 explicit。"""
    if explicit:
        card.pop(TS_DEFAULT_KEY, None)
    else:
        card[TS_DEFAULT_KEY] = True
    return card


def _take_ts_default(card: dict) -> bool:
    """摘掉旗標並回傳:True = 這張卡的 ts 只是 make_card 補的 now,不具權威性。"""
    return bool(card.pop(TS_DEFAULT_KEY, False))


# 掃卡片找路徑時要看的 body 欄位。`summary` 是 tool_call 卡的指令/檔名
# (CC 的 `Write /…/out.mp4` 就只出現在這裡),`detail` 是部分 provider 的
# 長版輸出。刻意不掃 `patch`(那是檔案內容,不是產出物路徑)。
_MEDIA_SCAN_TEXT_KEYS = ("text", "fallback_text", "summary", "detail")

# 單次掃描的路徑上限。長 session 的卡片庫有上千張卡,每個唯一路徑要 stat
# 一次 —— 加上限才不會讓某一輪的掃描變成幾千次 syscall。超過的下一輪再補
# (`seen` 會記住已處理的,所以不會卡在同一批)。
_MEDIA_SCAN_MAX_REFS = 200

# 「看過了」記憶的上限(兩個集合都掛在常駐 store 上)。
_MEDIA_MEMO_MAX = 20_000

# 契約 §6 說會渲染 `attachments` 的卡種。`tool_call {tool, summary, detail?,
# patch?}` / `tool_result` 不在其中 —— 但同一輪裡路徑**最常**出現的地方正是
# 它們。所以分兩輪:先給會渲染的(text/markdown),工具卡只做保底。
#
# 為什麼必須分輪:實測的 CC 形狀是「先宣告、再動手」——
#   markdown「我把報告寫到 /tmp/out.pdf」→ tool_call Write → tool_result
# 由後往前掃的話 tool_result 先搶到,而「一支檔只掛一張卡」又讓那張**會
# 渲染的** markdown 卡拿不到 → 使用者看到的還是裸路徑,而 log 卻報成功。
_MEDIA_ATTACH_RENDERED_KINDS = ("text", "markdown")


def media_refs_in_cards(store, vet, seen: set | None = None,
                        scanned_cards: set | None = None, vet_explicit=None) -> list[str]:
    """卡片庫 → 「應該掛成可點附件」的本機檔案路徑(已去重、已過安全門)。

    為什麼掃卡片而不是掃 provider 原始事件:每家 provider 的事件形狀都不同
    (CC 是 jsonl、cc2 是 SDK 物件、ACP 家族是 session/update),但**卡片形狀
    只有一種**。掃卡片 = 一份掃描器吃所有 provider,而且 seed 與 live 走的是
    同一支(回合結束重掃該 session 的卡即可,不必各自接管線)。

    `vet(ref) -> str|None` 由呼叫端注入(bridge 綁
    `media_artifacts.vet_attachable_path` + 該 session 的允許根目錄)——
    carddigest 不自己決定什麼路徑算安全,也不自己 import 權限政策。

    `vet` 的三態回傳是這支能不能正確工作的關鍵(見
    `media_artifacts.vet_attachable_path`):`str` = 收;`None` = 永久不合
    (副檔名/根目錄),記進 `seen` 永不再問;`False` = **檔案還沒出現**,
    這張卡保留重試機會(不記 `seen`、不記 `scanned_cards`)。

    為什麼非得分 False 與 None:code agent 的卡片**先出現**、檔案**後產生**
    —— `ffmpeg -i a.mov /work/out.mp4` 的工具卡在 1 秒內就落地,檔案 30 秒
    後才寫完。早期版本把兩種拒絕都記進 `seen`,於是那支 mp4 **整個 session
    再也不會被掛上**(後面的 tool_result 卡、最終摘要卡提到同一條路徑全被
    `ref in seen` 擋掉)—— 正是這個功能要治的病,只是換了個地方發生。

    效能(這支每次 cards/events 請求都會跑一遍,不能是 O(全部卡片)):
      · `seen` = 呼叫端跨回合保留的**路徑**集合(已收的 + 永久不合的)→
        同一條路徑只 vet 一次。
      · `scanned_cards` = 跨回合保留的 `id:rev` 集合 → 掃過、沒變、且沒有
        「等一下再看」的卡直接跳過,重掃是 O(新卡/改過的卡)。
    卡片由**新到舊**掃,所以 `_MEDIA_SCAN_MAX_REFS` 的額度優先給最近的卡
    (使用者要的是剛剛那支影片,不是三天前的)。
    """
    refs: list[str] = []
    vet_explicit = vet_explicit or vet   # 沒給 → 明確附檔與啟發式走同一把 vet(舊行為)
    seen = seen if seen is not None else set()
    # 兩個集合都掛在常駐 store 上,得有上限(長 session 會把每條路徑字串
    # 都留著)。清掉只是多掃一輪,不會掛錯東西。
    if len(seen) > _MEDIA_MEMO_MAX:
        seen.clear()
    if scanned_cards is not None and len(scanned_cards) > _MEDIA_MEMO_MAX:
        scanned_cards.clear()
    for card in reversed(_ordered_cards(store)):
        body = card.get("body") or {}
        if body.get("attachments"):
            continue            # live 事件帶的附件優先,不重複掛
        if card.get("kind") == "attachment" and body.get("download_url"):
            continue            # 已經有可下載網址(base64 圖那條路)
        stamp = f"{card.get('id')}:{card.get('rev')}"
        if scanned_cards is not None and stamp in scanned_cards:
            continue
        # ref → 是否「明確附檔」(True=agent 用 body.path 或 [[attach:…]] 標明,
        # 走寬鬆 vet 放行任何類型;False=啟發式從內文掃到的路徑,走嚴格 vet)。
        cand: dict = {}
        # `attachment` 卡的 body.path 是**結構化**欄位(CC/cc2 的「agent 看圖」
        # 卡就只有這個),不是內文,所以直接收 —— 不必靠文字偵測,且算明確附檔。
        explicit = body.get("path")
        if isinstance(explicit, str) and explicit:
            cand[explicit] = True
        for field in _MEDIA_SCAN_TEXT_KEYS:
            value = body.get(field)
            if not isinstance(value, str) or not value:
                continue
            for m in media_artifacts.explicit_attach_refs(value):   # [[attach:…]] = 明確
                if m:
                    cand[m] = True
            for r in media_artifacts.references_in_text(value):     # 內文路徑 = 啟發式
                if r and r not in cand:
                    cand[r] = False
        retry_later = False
        for ref, is_explicit in cand.items():
            if ref in seen:
                continue
            verdict = (vet_explicit if is_explicit else vet)(ref)
            if isinstance(verdict, str) and verdict:
                seen.add(ref)
                refs.append(ref)
                if len(refs) >= _MEDIA_SCAN_MAX_REFS:
                    # 刻意**不**標記這張卡掃過:額度用完時它可能還有沒看完的
                    # 候選,下一輪要從它繼續。
                    return refs
            elif verdict is False:
                retry_later = True      # 檔案還沒出現 → 下次再看這張卡
            else:
                seen.add(ref)           # 永久不合,不必再問
        if scanned_cards is not None and not retry_later:
            scanned_cards.add(stamp)
    return refs


def attach_captured_media(store, captured: list, *, emit: bool = False) -> int:
    """把媒體倉庫擷取到的檔案掛回**內文提到該路徑**的卡片上。

    `emit=True`(2026-11-17,live 路徑):掛完之後重新 `upsert_card`,讓
    已經在線的 app 收到 `card.upsert`(rev+1、原位替換)。預設 False 是
    seed/冷載語意 —— 原地改 body 就好,快照自然帶上,不必灌 ring。

    為什麼需要:seed 時 bridge 會把 turns 裡引用到的本機檔案擷取進倉庫(拿得到
    media_id 與下載網址),但擷取結果原本**整個被丟掉**,沒有人寫回卡片的
    attachments —— 於是 app 只看得到一行裸文字,例如 codex 的
    `:codex-file-citation{path="/…/x.pptx"}`,點不開也下載不了
    (機主 2026-10-28 回報「檔案的連結是錯誤的」)。

    比對用「卡片內文是否包含該絕對路徑」,所以同一輪多檔也能各自歸位;
    已經有 attachments 的卡不動(live 事件帶的附件優先)。回傳掛上幾張卡。

    **同一輪裡一支檔案只掛一次**(2026-11-17 實測修正):同一輪裡一張圖的
    路徑會同時出現在 `tool_call` 的 summary、`tool_result` 的輸出、以及專屬
    的 `attachment` 卡 —— 三張卡各掛一次的話使用者會看到同一張圖連續出現
    三遍(實測 amulet-hunter:vid-B.png 出現 3 次)。優先順序:
      1. `attachment` 卡(它就是為這支檔存在的,也是唯一會顯示縮圖的)
      2. `text` / `markdown` 卡 —— 契約 §6 說只有這些會渲染 `attachments`
      3. 其餘卡種(工具卡)只做保底:該輪沒有任何會渲染的卡提到它時才掛,
         免得「掛上了但 app 不顯示」而 log 報成功

    **去重只在回合內**(`(turn_id, ref)`):跨回合刻意不去重 —— codex 常在
    第 3 回合與第 18 回合引用同一份報告,只給最後一次的話使用者往上捲就
    又看到裸文字(那正是 `test_cx_file_citation_attach` 要擋的病,只是換到
    捲回去才看得到)。
    """
    if not captured:
        return 0
    # 只收**真的能下載的本機檔案**。媒體擷取會把內文裡的網址也一併收進來
    # (source_kind="url",沒有 download_url),掛上去就是一排點不開的空殼:
    # `en` / `about` / `)` / `central-lardprao)。` —— 全是網址片段與中文標點被
    # 當成檔名(機主 2026-10-29 截圖:一個 pptx 旁邊掛了 15 個垃圾)。
    # 內文裡的網址本來就會被渲染成可點連結,不需要再變成附件。
    items = [c for c in captured
             if isinstance(c, dict) and c.get("available")
             and c.get("download_url") and c.get("source_kind") != "url"]
    if not items:
        return 0
    by_ref = {str(c["source_ref"]): c for c in items if c.get("source_ref")}
    cards = _ordered_cards(store)
    touched: dict[str, dict] = {}

    def mark(card: dict) -> dict:
        body = dict(card.get("body") or {})
        card["body"] = body
        touched[card["id"]] = card
        return body

    # 「這支檔在這一輪已經有歸宿了」。key 含 turn_id → 跨回合各自歸位。
    covered: set[tuple[str, str]] = set()

    def turn_of(card: dict) -> str:
        return str(card.get("turn_id") or "")

    def card_text(body: dict) -> str:
        parts = [str(body.get(field) or "") for field in _MEDIA_SCAN_TEXT_KEYS]
        return "\n".join(p for p in parts if p)

    # ① `attachment` 卡(CC/cc2 的「agent 看了一張圖」卡)只有 body.path ——
    #    一個**本機絕對路徑**,app 根本拿不到。它不是內文,文字比對永遠對不
    #    上,所以這類卡一路都是「看得到檔名、點不開」。補上 media_id/
    #    download_url,它才真的變成附件。
    for card in cards:
        body = card.get("body") or {}
        if card.get("kind") != "attachment" or body.get("attachments"):
            continue
        ref = str(body.get("path") or "")
        hit = by_ref.get(ref)
        if hit is None:
            # body.path 對不上(相對路徑、`file://`、不同的 symlink 寫法)時
            # 退回內文比對 —— 舊版就是這樣找的,別把這條退路拆掉。
            text = card_text(body)
            ref, hit = next(
                ((r, c) for r, c in by_ref.items() if r and r in text),
                ("", None))
        if hit is None:
            continue
        if body.get("download_url"):
            # 已經可下載(base64 那條)→ 這一輪別人也不用再掛。
            covered.add((turn_of(card), ref))
            continue
        body = mark(card)
        body["media_id"] = hit.get("media_id")
        body["download_url"] = hit.get("download_url")
        body["byte_size"] = hit.get("byte_size")
        body["available"] = True
        body.setdefault("kind", hit.get("kind") or "file")
        if not body.get("mime"):
            body["mime"] = hit.get("mime") or ""
        if not body.get("filename"):
            body["filename"] = hit.get("filename") or ""
        covered.add((turn_of(card), ref))

    # ②③ 內文提到該絕對路徑 → 掛 attachments。兩輪:先給會渲染的卡種
    #     (text/markdown),工具卡只做保底。各輪都**從後往前**掃,所以同一
    #     輪內是「最後提到它的那張」拿到(最接近「這是你要的東西」的位置)。
    for rendered_pass in (True, False):
        for card in reversed(cards):
            kind = card.get("kind")
            if kind == "attachment":
                continue
            if (kind in _MEDIA_ATTACH_RENDERED_KINDS) is not rendered_pass:
                continue
            body = card.get("body") or {}
            if body.get("attachments"):
                continue
            text = card_text(body)
            if not text:
                continue
            turn = turn_of(card)
            hits = [(ref, c) for ref, c in by_ref.items()
                    if ref and (turn, ref) not in covered and ref in text]
            if not hits:
                continue
            body = mark(card)
            body["attachments"] = [dict(c) for _ref, c in hits]
            covered.update((turn, ref) for ref, _c in hits)

    if emit:
        for card in touched.values():
            try:
                store.upsert_card(card)
            except Exception:  # noqa: BLE001 — 掛附件絕不准打斷回合
                pass
    return len(touched)


def _ordered_cards(store) -> list[dict]:
    """卡片庫 → **app 實際顯示順序**的卡片清單。

    `store.order` 才是顯示順序:`chronological=True` 的 store(codex)它是
    照 ts 排過的;其餘 provider 它是到達順序 —— 兩種都正是 app 畫出來的
    順序,所以「最後提到」= 使用者看到的最後一張。直接用 `store.cards`
    的 dict 順序不行:reseed 撈到的舊歷史會插在 `order` 中間、但在 dict 裡
    接在尾端,拿它當依據會指錯卡。
    """
    cards = getattr(store, "cards", {}) or {}
    order = getattr(store, "order", None)
    if isinstance(order, list):
        out = [cards[cid] for cid in order if cid in cards]
        if len(out) == len(cards):
            return out
    return list(cards.values())


def make_card(cid: str, turn_id: str, role: str, kind: str, body: dict,
              ts: float | None = None, rev: int = 1, final: bool = True) -> dict:
    body = dict(body or {})
    body.setdefault("fallback_text", body.get("text") or "")
    # Typed visual replies are additive.  A malformed envelope must never
    # break the card stream; older clients still receive fallback_text.
    if "visual" in body:
        try:
            body["visual"] = normalize_visual_envelope(
                body["visual"], body.get("fallback_text") or body.get("text") or "")
        except VisualEnvelopeError:
            body.pop("visual", None)
    explicit_ts = ts is not None
    card = {"id": cid, "turn_id": turn_id, "role": role, "kind": kind,
            "rev": rev, "final": final, "ts": ts if explicit_ts else time.time(),
            "body": body}
    return _mark_ts(card, explicit_ts)


def _norm_visible_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _safe_source(source: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(source or "input")).strip("-") or "input"


def make_input_accepted_card(source: str, client_id: str | None, text: str,
                             attachments: list[dict] | None = None,
                             typed_text: str | None = None,
                             ts: float | None = None,
                             turn_id: str = "") -> dict:
    """Durable user card emitted when an input POST returns 200.

    The provider transcript may appear later, or not be available while the user
    switches tabs. This card gives clients an immediate stable echo that the
    later transcript user item can merge into.
    """
    source_key = _safe_source(source)
    cid_raw = str(client_id or "").strip()
    # visible 回退到 typed_text 時要剝附件註記:純發照片(text 空)的場合,
    # 否則「[附件已存到本機…]」整串變成使用者泡泡文字(2026-11-29 機主回報)。
    visible = _strip_attachment_note(text or typed_text or "")
    typed = str(typed_text or text or "").strip()
    stamp = ts if ts is not None else time.time()
    key = cid_raw or f"{visible}\0{typed}\0{stamp:.6f}"
    digest = hashlib.sha1(f"{source_key}\0{key}".encode("utf-8")).hexdigest()[:16]
    fallback = visible or "附件"
    body = {
        "text": visible,
        "fallback_text": fallback,
        "origin": "input.accepted",
    }
    if cid_raw:
        body["client_id"] = cid_raw
    if typed:
        body["typed_text"] = typed
    if attachments:
        body["attachments"] = [dict(a) for a in attachments if isinstance(a, dict)]
    card = make_card(f"card-{source_key}-input-{digest}", turn_id, "user", "text",
                     body, ts=stamp, final=True)
    # stamp 在 ts=None 時其實就是 now(只為了算 digest key 才提前取),
    # 不能因此謊報成權威時間 → 照原本的 ts 有無決定旗標。
    return _mark_ts(card, ts is not None)


def absorb_echo_into_accepted(store, card: dict) -> dict:
    """反向合併:accepted 卡到得比 transcript 回顯**晚**時,併進既有回顯卡。

    `merge_input_accepted_echo` 只處理「accepted 先、echo 後」;但 CC 的
    `_cc_paste_text` 貼上後要 settle + 驗證輪詢,這段等待期間 follower 往往已把
    jsonl user 行 digest 成卡(附件送出的 typed 文字帶長路徑 marker,驗證更久,
    幾乎每次都輸這個 race)→ accepted 後到、無人合併 → app 同一則訊息兩顆泡泡
    (2026-08-02 回報)。這裡補反向:找最近的「裸回顯」(無 client_id、非
    accepted/echo)且文字對得上(visible 或 typed),把 accepted 的
    client_id/attachments/typed_text 併進它的 id,不再開第二張卡。"""
    if not isinstance(card, dict) or card.get("role") != "user":
        return card
    body = card.get("body") or {}
    if body.get("origin") != "input.accepted":
        return card
    texts = {_norm_visible_text(body.get("text") or ""),
             _norm_visible_text(body.get("typed_text") or "")}
    texts.discard("")
    if not texts:
        return card
    cards = getattr(store, "cards", {}) or {}
    order = getattr(store, "order", []) or []
    for cid in reversed(order[-50:]):
        prev = cards.get(cid) or {}
        prev_body = prev.get("body") or {}
        if prev.get("role") != "user":
            continue
        if prev_body.get("client_id") or \
           prev_body.get("origin") in ("input.accepted", "transcript.echo"):
            continue
        if _norm_visible_text(prev_body.get("text") or "") not in texts:
            continue
        merged = dict(card)
        merged["id"] = prev["id"]
        if not merged.get("turn_id"):
            merged["turn_id"] = prev.get("turn_id", "")
        merged_body = dict(prev_body)
        merged_body.update(body)
        merged_body["origin"] = "transcript.echo"
        merged["body"] = merged_body
        return merged
    return card


def dedupe_transcript_message(store, card: dict) -> dict:
    """訊息卡按 (turn_id, role, 正規化文字) 收斂到既有卡。

    「item id 穩定」的前提只在 live 通知內部成立:thread/turns/list 回補的
    item id 是位置型(item-N),live 事件是 uuid/msg_*,同一句話兩邊 id 對不上
    → 回補每輪都開平行卡(2026-08-03 Android cx 一句多卡回報,#59 之後回補
    常駐化被放大)。id 撞不上就退而求其次用內容鍵收斂。

    只處理 user/assistant 的 text/markdown 訊息卡;tool 卡的 call id 兩邊
    一致,且同 turn 同輸出可能是真的重複執行,不碰。"""
    if not isinstance(card, dict) or card.get("role") not in ("user", "assistant"):
        return card
    if card.get("kind") not in ("text", "markdown"):
        return card
    turn = card.get("turn_id") or ""
    if not turn:
        return card
    cards = getattr(store, "cards", {}) or {}
    if card.get("id") in cards:
        return card              # 本尊已在庫:正常 rev 遞增路徑
    text = _norm_visible_text((card.get("body") or {}).get("text") or "")
    if not text:
        return card
    order = getattr(store, "order", []) or []
    for cid in reversed(order[-200:]):
        prev = cards.get(cid) or {}
        if prev.get("turn_id") != turn or prev.get("role") != card.get("role"):
            continue
        if _norm_visible_text((prev.get("body") or {}).get("text") or "") != text:
            continue
        merged = dict(card)
        merged["id"] = cid
        body = dict(prev.get("body") or {})
        body.update(card.get("body") or {})
        merged["body"] = body
        return merged
    return card


def merge_input_accepted_echo(store, card: dict) -> dict:
    """Merge a later transcript user echo into the earlier accepted card.

    Matching prefers client_id when both sides carry it, then falls back to the
    exact visible or typed text that was actually pasted/submitted.
    """
    if not isinstance(card, dict) or card.get("role") != "user":
        return card
    body = card.get("body") or {}
    incoming_text = _norm_visible_text(body.get("text") or body.get("fallback_text") or "")
    incoming_client = str(body.get("client_id") or "").strip()
    if not incoming_text and not incoming_client:
        return card
    cards = getattr(store, "cards", {}) or {}
    order = getattr(store, "order", []) or []
    for cid in reversed(order[-200:]):
        prev = cards.get(cid) or {}
        prev_body = prev.get("body") or {}
        if prev.get("role") != "user":
            continue
        prev_origin = prev_body.get("origin")
        if prev_origin == "transcript.echo":
            # 已合併過一次的回顯卡:同一 item 的 started→completed 重放、或
            # canonical 回補(item id 對不上)再送同一句時,要繼續收斂回這張,
            # 否則第一次合併把 origin 翻掉後,後續副本全數另開新卡(2026-08-03
            # Android cx 一句三卡回報)。只在同 turn 內視為同一則,不跨 turn
            # 吃掉使用者刻意重送的同文。
            if not (card.get("turn_id")
                    and card.get("turn_id") == prev.get("turn_id")):
                continue
        elif prev_origin != "input.accepted" and not prev_body.get("client_id"):
            continue
        prev_client = str(prev_body.get("client_id") or "").strip()
        prev_text = _norm_visible_text(prev_body.get("text") or "")
        prev_typed = _norm_visible_text(prev_body.get("typed_text") or "")
        matched = False
        if incoming_client and prev_client and incoming_client == prev_client:
            matched = True
        elif incoming_text and incoming_text in {prev_text, prev_typed}:
            matched = True
        if not matched:
            continue
        merged = dict(card)
        merged["id"] = prev["id"]
        if not merged.get("turn_id"):
            merged["turn_id"] = prev.get("turn_id", "")
        merged_body = dict(prev_body)
        merged_body.update(body)
        merged_body["origin"] = "transcript.echo"
        if prev_client and not merged_body.get("client_id"):
            merged_body["client_id"] = prev_client
        if prev_body.get("attachments") and not merged_body.get("attachments"):
            merged_body["attachments"] = prev_body["attachments"]
        if prev_body.get("typed_text") and not merged_body.get("typed_text"):
            merged_body["typed_text"] = prev_body["typed_text"]
        merged["body"] = merged_body
        return merged
    return card


# 與 bridge._fmt_cc_event 同一份「不是善彰打的」判定 — harness/系統管線不出卡。
PLUMBING_TAGS = ("<task-notification>", "<system-reminder>", "[Internal",
                 "<command-name>", "<local-command",
                 # harness 自動催促(模型上一輪無可見輸出時系統代打的 user 訊息)—
                 # 不是使用者打的,不該出成紅泡泡(2026-08-02 回報)。
                 "[Your previous response")

# CC 自己在 jsonl 上就標了「這行不是人打的」,比字串比對可靠:
#   isCompactSummary        壓縮交接包(context 滿了,摘要當第一則 user 訊息塞回去)
#   isVisibleInTranscriptOnly  只給 transcript 看的框架訊息
# 旗標判定必須擺在 PLUMBING_TAGS 之前 —— PLUMBING_TAGS 只嗅 content 的前 80 字,
# 而壓縮交接包開頭是 "This session is being continued from a previous
# conversation...",`<system-reminder>` 要到第 153 字才出現,整個落在窗外。
# 結果是**每次壓縮都漏成一顆紅泡泡**(2026-12-16 善彰回報「常常都會跑出來」)。
# 旗標是 CC 自己寫的欄位,它日後改文案也不會再失效。
HARNESS_EVENT_FLAGS = ("isCompactSummary", "isVisibleInTranscriptOnly")


def is_harness_event(d: dict) -> bool:
    """這行 CC transcript jsonl 事件是框架塞的,不是使用者打的字。"""
    return isinstance(d, dict) and any(bool(d.get(k)) for k in HARNESS_EVENT_FLAGS)

_TOOL_RESULT_MAX = 2000       # tool_result 卡上限（fallback 再截一半）
_THINKING_MAX = 2000
_CMD_MAX = 500                # 工具 cmd/路徑截斷上限 — 140 會把深路徑攔腰砍斷，
                              # app 的 diff chip 拿殘缺路徑去打 /filediff 就 404（#38 缺口）
_PATCH_MAX = 20_000           # tool_call.patch.text 上限（契約 §2）


def _tool_patch(name: str, inp) -> dict | None:
    """Edit/Write/MultiEdit/NotebookEdit 的 tool_use input → `tool_call.patch`
    （契約 §2）。從事件自身合成——不回讀 worktree，步驟過後再 commit 也能
    回看單步變更，replay 重放產同一份。事件裡沒有整檔上下文，故 hunk 用裸
    `@@` 分隔、無行號。"""
    if not isinstance(inp, dict):
        return None
    path = inp.get("file_path") or inp.get("notebook_path") or ""
    if name == "Edit":
        pairs = [(inp.get("old_string"), inp.get("new_string"))]
    elif name == "MultiEdit":
        pairs = [(e.get("old_string"), e.get("new_string"))
                 for e in inp.get("edits") or [] if isinstance(e, dict)]
    elif name == "Write":
        pairs = [("", inp.get("content"))]
    elif name == "NotebookEdit":
        pairs = [("", inp.get("new_source"))]
    else:
        return None
    if not path:
        return None
    hunks, adds, dels = [], 0, 0
    for old, new in pairs:
        lines = []
        for ln in str(old or "").splitlines() if old else []:
            lines.append("-" + ln)
            dels += 1
        for ln in str(new or "").splitlines() if new else []:
            lines.append("+" + ln)
            adds += 1
        if lines:
            hunks.append("@@\n" + "\n".join(lines))
    if not hunks:
        return None
    text = f"--- {path}\n+++ {path}\n" + "\n".join(hunks)
    if len(text) > _PATCH_MAX:
        text = text[:_PATCH_MAX] + "\n…(截斷)"
    return {"path": path, "text": text, "adds": adds, "dels": dels}


def _blocks_text(content) -> str:
    """tool_result 的 content（str 或 blocks）→ 純文字。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                parts.append(b["text"])
        return "\n".join(parts)
    return ""


# CC lane 圖片附件(2026-08-04):agent 看圖(Read 圖片檔)在 Pocket 一直是隱形的
# —— tool_result 的 image block 被 _blocks_text 丟掉,只剩 harness 的
# `[Image: original WxH, displayed at …]` 座標說明文字被鏡射成醜泡泡。
# 修法:tool_use 帶圖片副檔名路徑 → 多產一張 attachment 卡(app 端 kind 已實作,
# 走與 CX 圖附件同一條 path→bridge 解析線;檔案本體由既有 media capture 歸檔,
# scratchpad 清了也調得回)。座標說明行則直接濾掉。
# 限制(後續切片):MCP 工具直回 base64、無檔案路徑的圖(如 Chrome 截圖不落地)
# 仍不可見 — 那要 media store 開 bytes 入口,v1 先不做。
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp")
_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic",
               ".bmp": "image/bmp"}
_IMG_CAVEAT_RE = re.compile(r"^\[Image: original \d+x\d+.*?\]$", re.M)


def _image_path_in(inp) -> str:
    """tool_use input 裡的圖片檔路徑(file_path/path 擇一);不是圖 → ''。"""
    if not isinstance(inp, dict):
        return ""
    p = str(inp.get("file_path") or inp.get("path") or "")
    return p if p.lower().endswith(_IMAGE_EXTS) else ""


def _strip_image_caveat(text: str) -> str:
    """去掉 harness 的圖片座標說明行(那是給模型的,不是給人看的)。"""
    return _IMG_CAVEAT_RE.sub("", text).strip()


# bridge 夾給 CLI 的附件註記(「[附件已存到本機…]」,含單行帶路徑與多行列路徑
# 兩種形)——同樣是給模型的導航,不是給人看的。機主 2026-11-29 回報:純發照片
# (無說明文字)時 accepted 卡的 visible 回退到 typed_text,整串註記變成第二顆
# 泡泡。display 一律剝;typed_text 保留原文,去重匹配不受影響。
_ATT_NOTE_RE = re.compile(
    r"\s*\[附件已存到本機[^\]]*\]\n?(?:[ \t]*/\S+\n?)*")


def _strip_attachment_note(text: str) -> str:
    return _ATT_NOTE_RE.sub("", str(text or "")).strip()


# CC TUI 的貼上包裝(<pasted_content id="N">…</pasted_content id="N">)——長文
# 經 tmux 貼進 CLI 時 harness 自己包的導航標記,不是善彰打的字。transcript 回
# 顯若原樣出卡:app 端泡泡露出標籤,且文字與 input-accepted 卡對不上 → 去重
# 失效、同一則訊息畫兩份(機主 2026-12-19 截圖回報,FLiPER session 回覆引用)。
# display 一律拆包裝、只留內文;id 有無/是否成對都容錯。
_PASTED_WRAP_RE = re.compile(
    r'<pasted_content\b[^>]*\bid="([^"]+)"[^>]*>\n?(.*?)\n?'
    r'</pasted_content\s+id="\1"\s*>', re.DOTALL)
_PASTED_WRAP_NOID_RE = re.compile(
    r'<pasted_content\b[^>]*>\n?(.*?)\n?</pasted_content\s*>', re.DOTALL)


def _unwrap_pasted_content(text: str) -> str:
    s = str(text or "")
    if "<pasted_content" not in s:
        return s
    s = _PASTED_WRAP_RE.sub(lambda m: m.group(2), s)
    s = _PASTED_WRAP_NOID_RE.sub(lambda m: m.group(1), s)
    return s.strip()


class CCNativeAncestry:
    """Bounded links through non-rendered transcript metadata, never user turns."""
    def __init__(self, limit: int = 4096):
        self.limit = limit
        self.hidden = OrderedDict()

    def observe(self, event: dict, rendered: bool) -> None:
        mid = str(event.get("uuid") or "")
        if not mid:
            return
        self.hidden.pop(mid, None)
        if not rendered and event.get("type") in {"attachment", "progress", "system"}:
            self.hidden[mid] = str(event.get("parentUuid") or "")
            while len(self.hidden) > self.limit:
                self.hidden.popitem(last=False)

    def parent(self, raw_parent: str) -> str:
        parent, seen = raw_parent, set()
        while parent in self.hidden:
            if parent in seen or len(seen) >= 256:
                return raw_parent
            seen.add(parent)
            parent = self.hidden[parent]
        return parent


def tag_native_ancestry(store, d: dict, cards: list) -> None:
    """把原生 transcript 的血緣(uuid / parentUuid / 穿過隱藏事件的祖先)寫進
    這一批卡的 body。LINE 的 `ReplyTracker` 靠這三個欄位把「哪一則回覆對應
    哪一則提問」接起來 —— 沒有它,CC 的回覆在 LINE 串不回原訊息。

    ⚠️ P6(2026-12-22):這段原本長在 bridge 的 `_cc_digest_lines`(tmux 專屬)
    裡,隨那條路退役。搬進來是為了**保功能對等** —— cc2 的歷史 seed 走的是同
    一支 `cc_event_to_cards`,所以血緣標記也該在同一層,而不是哪個後端自己抄
    一份。ancestry 物件掛在 store 上,跨批次(tail 一次讀一段)仍然連得起來。

    已知落差(不是這裡能補的):cc2 的**即時**卡片來自 SDK 事件,沒有
    transcript 的 uuid/parentUuid,所以只有歷史 seed 這段有血緣。
    """
    ancestry = getattr(store, "_cc_native_ancestry", None)
    if ancestry is None:
        ancestry = store._cc_native_ancestry = CCNativeAncestry()
    ancestry.observe(d, rendered=bool(cards))
    if not d.get("uuid"):
        return
    raw_parent = str(d.get("parentUuid") or "")
    for card in cards:
        card["body"]["native_message_id"] = str(d["uuid"])
        card["body"]["native_parent_id"] = raw_parent
        card["body"]["native_link_parent_id"] = ancestry.parent(raw_parent)


def cc_event_to_cards(d: dict, uid: str, turn_id: str = "",
                      image_sink=None) -> list[dict]:
    """一行 CC transcript jsonl 事件 → 0..n 張卡。

    uid = 該事件的穩定識別（jsonl 的 'uuid'；缺了用檔案行號 fallback）——
    卡 id 由它衍生，重放/補洞時同一事件永遠產同一批 id。
    CC jsonl 每行是完整事件（無部分修訂），故卡一律 rev=1, final=True；
    rev/upsert 機制留給 S2/S3 的真串流來源用。
    """
    t = d.get("type")
    msg = d.get("message") or {}
    ts = _epoch(d.get("timestamp"))
    cards: list[dict] = []

    def cid(i: int) -> str:
        return f"card-cc-{uid}-{i}"

    if t == "user":
        # 旗標先行(見 HARNESS_EVENT_FLAGS):壓縮交接包不管 content 是字串還是
        # block 列,整則都不是善彰打的,一張卡都不出。只擋 user —— assistant 的
        # 輸出不會因為旗標被靜默吃掉。
        if is_harness_event(d):
            return []
        content = msg.get("content")
        if isinstance(content, str):
            head = content.lstrip()[:80]
            if any(tag in head for tag in PLUMBING_TAGS):
                return []
            # 拆包裝放在水管判定之後:判定看原始開頭(包裝本身不是水管標記),
            # 拆完才輪到座標/附件註記剝除,避免包裝擋住後兩道清理。
            content = _unwrap_pasted_content(content)
            content = _strip_image_caveat(content)
            content = _strip_attachment_note(content)
            if not content:            # 整則只有座標/附件註記 → 不出卡
                return []
            cards.append(make_card(cid(0), turn_id, "user", "text",
                                   {"text": content, "fallback_text": content}, ts))
        elif isinstance(content, list):
            for i, b in enumerate(content):
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    # base64 圖(MCP 工具直回、無檔案路徑;如 Chrome 截圖不落地):
                    # 有 image_sink(bridge 綁 media store capture_bytes)就入庫,
                    # 出 attachment 卡帶 media_id/download_url — 與路徑圖同一條
                    # 渲染線。sink 缺席(單元測試/舊呼叫端)行為不變。
                    if image_sink is not None:
                        for j, blk in enumerate(b.get("content") or []):
                            if not (isinstance(blk, dict) and blk.get("type") == "image"):
                                continue
                            srcb = blk.get("source") or {}
                            if srcb.get("type") != "base64" or not srcb.get("data"):
                                continue
                            try:
                                ref = image_sink(srcb.get("media_type") or "image/png",
                                                 srcb["data"])
                            except Exception:  # noqa: BLE001 — 單張失敗不斷流
                                ref = None
                            if ref:
                                cards.append(make_card(
                                    f"{cid(i)}-b64-{j}", turn_id, "assistant",
                                    "attachment",
                                    {"filename": ref.get("filename") or "image.png",
                                     "mime": ref.get("mime") or "image/png",
                                     "media_id": ref.get("media_id"),
                                     "download_url": ref.get("download_url"),
                                     "fallback_text": f"🖼 {ref.get('filename') or 'image'}"},
                                    ts))
                    txt = _blocks_text(b.get("content"))
                    if txt:
                        # grapheme 邊界截斷(見 cjk_text):卡片是使用者直接
                        # 看的文字,裸 [:n] 會留半個 emoji/落單的變體選擇器。
                        short = cjk_text.clip(txt, _TOOL_RESULT_MAX,
                                              suffix="\n…(截斷)")
                        cards.append(make_card(
                            cid(i), turn_id, "assistant", "tool_result",
                            {"text": short,
                             "fallback_text": "↳ 結果\n"
                                              + cjk_text.clip(short, 1000, suffix="")}, ts))
        return cards

    if t == "assistant":
        content = msg.get("content")
        if not isinstance(content, list):
            return []
        for i, b in enumerate(content):
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text" and b.get("text"):
                cards.append(make_card(cid(i), turn_id, "assistant", "markdown",
                                       {"text": b["text"], "fallback_text": b["text"]}, ts))
            elif bt == "thinking" and b.get("thinking"):
                think = b["thinking"][:_THINKING_MAX]
                cards.append(make_card(cid(i), turn_id, "assistant", "text",
                                       {"text": f"💭 {think}",
                                        "fallback_text": f"💭 {think}"}, ts))
            elif bt == "tool_use":
                name = b.get("name", "tool")
                inp = b.get("input") or {}
                cmd = (inp.get("command") or inp.get("file_path") or inp.get("path")
                       or inp.get("pattern") or "")
                if not cmd and isinstance(inp, dict):
                    cmd = next((str(v) for v in inp.values()
                                if isinstance(v, (str, int))), "")
                cmd = str(cmd).splitlines()[0][:_CMD_MAX] if cmd else ""
                fb = f"› 🔧 {name}" + (f" `{cmd}`" if cmd else "")
                body = {"tool": name, "summary": cmd, "fallback_text": fb}
                patch = _tool_patch(name, inp)
                if patch:
                    body["patch"] = patch
                cards.append(make_card(cid(i), turn_id, "assistant", "tool_call",
                                       body, ts))
                # agent 看圖(Read/工具帶圖片路徑)→ 補一張 attachment 卡,
                # Pocket 直接顯示縮圖(見檔頭「CC lane 圖片附件」說明)。
                img = _image_path_in(inp)
                if img:
                    fname = img.rsplit("/", 1)[-1]
                    ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                    cards.append(make_card(
                        f"{cid(i)}-img", turn_id, "assistant", "attachment",
                        {"filename": fname, "path": img,
                         "mime": _IMAGE_MIME.get(ext, "image/png"),
                         "fallback_text": f"🖼 {fname}"}, ts))
        return cards

    return []


def cc_status_label(busy: bool, prompt, last_tool: str = "",
                    saw_output: bool = False) -> str:
    """契約 §1 session.status 的人話 label —— UI 原樣顯示，不再自己猜。"""
    if prompt:
        if isinstance(prompt, dict) and prompt.get("semantic") == "notice":
            return "等待操作"
        return "等待核准"
    if not busy:
        return "待命"
    if last_tool:
        return f"執行工具:{last_tool}"
    return "回覆中" if saw_output else "思考中"


# ───────────────────────── S2：codex app-server 事件 → 卡片 ─────────────────


def _cx_user_text(content) -> str:
    """codex userMessage 的 content blocks → 純文字（同 bridge._codex_user_input_text
    的形狀，複製一小份讓本模組自包含）。"""
    parts = []
    for item in content or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t == "text" and item.get("text"):
            parts.append(item["text"])
        elif t == "localImage" and item.get("path"):
            parts.append(f"[圖片: {item['path']}]")
        elif t == "image" and item.get("url"):
            parts.append(f"[圖片: {item['url']}]")
        elif item.get("path"):
            parts.append(f"[{t or 'file'}: {item['path']}]")
    return "\n".join(parts).strip()


def _cx_attachments(content) -> list[dict]:
    out = []
    for item in content or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type") or ""
        path = item.get("path") or ""
        url = item.get("url") or ""
        if item_type == "localImage" and path:
            out.append({"kind": "image", "path": path,
                        "filename": path.rsplit("/", 1)[-1]})
        elif item_type == "image" and url:
            out.append({"kind": "image", "url": url,
                        "filename": url.rsplit("/", 1)[-1]})
        elif path:
            out.append({"kind": "file", "path": path,
                        "filename": path.rsplit("/", 1)[-1]})
    return out


def _cx_tool_label(item: dict) -> str:
    """item → status label 用的短工具名（cc_status_label 的 last_tool 位）。"""
    t = item.get("type")
    if t == "commandExecution":
        return "command"
    if t == "fileChange":
        return "fileChange"
    if t == "mcpToolCall":
        return f"{item.get('server', 'mcp')}.{item.get('tool', 'tool')}"
    if t == "dynamicToolCall":
        label = item.get("tool") or "tool"
        ns = item.get("namespace")
        return f"{ns}.{label}" if ns else label
    if t == "webSearch":
        return "webSearch"
    if t == "imageGeneration":
        return "imageGeneration"
    return ""


def _cx_coerce_ts(v):
    """codex turn/item 時間 → epoch 秒;吃 epoch(秒或毫秒)或 ISO8601 字串。"""
    if isinstance(v, (int, float)) and v > 0:
        return float(v) / 1000.0 if v > 1e12 else float(v)   # 毫秒 → 秒
    if isinstance(v, str) and v.strip():
        try:
            from datetime import datetime
            return datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    return None


def _cx_uuid7_ts(uid):
    """UUIDv7 前 48 bit = 毫秒 epoch。codex 的 turn id 明文規定是 UUIDv7,而且
    `id` 是 **required**(startedAt 反而是 optional+nullable)—— 所以這是比
    startedAt 更可靠的時間來源。實測 turn id 解出的時間與 rollout 的
    task_started.started_at 吻合到 14ms。"""
    if not isinstance(uid, str) or len(uid) < 18 or uid[14:15] != "7":
        return None                       # 版本位不是 7 → 不是 UUIDv7,別亂解
    try:
        ms = int(uid[:8] + uid[9:13], 16)
    except ValueError:
        return None
    # 合理區間守門(2020..2100),避免把隨機字串解成荒謬時間
    return ms / 1000.0 if 1.5e12 < ms < 4.1e12 else None


def _cx_item_ts(turn: dict, item: dict, index: int = 0, total: int = 0):
    """回放歷史時撈原始時間戳,避免每張卡被 make_card 蓋成 now(歷史訊息時間全變
    「現在」的根因)。都沒有回 None(→ 沿用 now,不比現狀差)。

    2026-08-11 補完(原版只涵蓋回放、且鍵名全漏):
    - codex 的數字時間欄位一律 **`*Ms` 後綴**(startedAtMs/completedAtMs),原清單
      剛好一個都沒有 → 即時通知裡明明有權威毫秒值卻永遠撈不到。
    - **ThreadItem schema 完全沒有任何時間欄位**(實證),所以 per-item 時間拿不到,
      能做到的上限是 turn 級 → 用 index/total 在 turn 的 [started, completed]
      區間線性內插,避免整串訊息時間一模一樣(那也是使用者說「時間都錯」的觀感來源)。
    - turn.startedAt 是 optional+nullable,常常缺席(舊 thread、桌面 Codex 建的
      thread、compact 過的 turn)→ 缺席時用 UUIDv7 的 turn id 解時間保底。
    """
    for src in (item, turn):
        if not isinstance(src, dict):
            continue
        for k in ("timestamp", "ts", "startedAtMs", "completedAtMs",
                  "createdAt", "created_at", "startedAt", "started_at",
                  "completedAt", "completed_at", "time", "at"):
            got = _cx_coerce_ts(src.get(k))
            if got:
                if src is turn:
                    break              # turn 級 → 交給下面做內插,不直接回
                return got
    if not isinstance(turn, dict):
        return None
    start = None
    for k in ("startedAtMs", "startedAt", "started_at", "timestamp", "createdAt"):
        start = _cx_coerce_ts(turn.get(k))
        if start:
            break
    if not start:
        start = _cx_uuid7_ts(turn.get("id"))
    if not start:
        return None
    end = None
    for k in ("completedAtMs", "completedAt", "completed_at"):
        end = _cx_coerce_ts(turn.get(k))
        if end:
            break
    # 同一 turn 的多則訊息在 [start, end] 內依序攤開;沒有 end 或只有一則就用 start。
    if end and end > start and total > 1:
        return start + (end - start) * (min(index, total - 1) / (total - 1))
    return start


def codex_item_to_cards(item: dict, turn_id: str = "",
                        phase: str = "completed",
                        ts: float | None = None,
                        index: int | None = None) -> list[dict]:
    """回放/串流 codex item → 卡片。ts 有值(回放歷史,由 _cx_item_ts 撈到)就
    覆蓋每張卡時間戳,避免歷史全被蓋成現在;None(即時串流)維持 now(正確)。"""
    cards = _codex_item_to_cards_raw(item, turn_id, phase, index=index)
    if ts:
        for c in cards:
            c["ts"] = ts
            _mark_ts(c, True)          # 呼叫端給的權威時間,不是 make_card 補的 now
    return cards


def _codex_item_to_cards_raw(item: dict, turn_id: str = "",
                             phase: str = "completed",
                             index: int | None = None) -> list[dict]:
    """一個 codex app-server item → 0..n 張卡。

    item id 是 app-server 的穩定識別 → 卡 id 由它衍生；同一 item 的
    started/delta/completed 反覆 upsert 同一張卡（rev 遞增、final 收尾）——
    這是契約 §2 rev/upsert 真串流的首個來源。started 階段 final=False，
    completed 收 final=True。
    """
    if not isinstance(item, dict):
        return []
    # 無 id 的 item(compacted/replayed rollout 常見)原本直接丟掉 → 整條 thread
    # 逐字稿有內容、v2 卡片庫卻 0 張(機主 2026-10-26 Cashcamp 顯示不出回覆)。給一個
    # **確定性**後備 id(turn_id + 位置),同一份 turns/list 每次 reseed 都一樣,不會
    # 產生重複卡。只在 seed/回放(有帶 index)補;即時串流不帶 index → 維持原行為。
    iid = item.get("id") or (f"{turn_id}-t{index}" if turn_id and index is not None else None)
    if not iid:
        return []
    t = item.get("type")
    final = phase == "completed"
    cid = f"card-cx-{iid}"
    cards: list[dict] = []

    if t == "userMessage":
        text = _cx_user_text(item.get("content") or [])
        attachments = _cx_attachments(item.get("content") or [])
        if text or attachments:
            body = {"text": text, "fallback_text": text or "附件"}
            if attachments:
                body["attachments"] = attachments
            # bridge 送 turn/start 時有帶 clientUserMessageId,回放的 item 也帶得回來
            # —— 但這裡一直沒取,於是 codex 的 echo 卡從來沒有 client_id,任何拿
            # client_id 對位 echo 的客戶端都會永遠對不到(只能退回脆弱的文字比對)。
            cid_echo = (item.get("clientUserMessageId")
                        or item.get("clientMessageId") or "")
            if cid_echo:
                body["client_id"] = str(cid_echo)
            cards.append(make_card(cid, turn_id, "user", "text",
                                   body))
        return cards

    if t == "agentMessage":
        text = item.get("text") or ""
        if text:
            cards.append(make_card(cid, turn_id, "assistant", "markdown",
                                   {"text": text, "fallback_text": text},
                                   final=final))
        return cards

    if t == "reasoning":
        summary = "\n".join(item.get("summary") or []).strip()
        if summary:
            think = summary[:_THINKING_MAX]
            cards.append(make_card(cid, turn_id, "assistant", "text",
                                   {"text": f"💭 {think}",
                                    "fallback_text": f"💭 {think}"},
                                   final=final))
        return cards

    if t == "plan":
        text = item.get("text") or ""
        if text:
            cards.append(make_card(cid, turn_id, "assistant", "markdown",
                                   {"text": text, "fallback_text": text},
                                   final=final))
        return cards

    if t == "enteredReviewMode":
        # codex 新版型別。原本落到最後的 return [] → 畫面一片空白,使用者不知道
        # 它進了審查模式(機主 2026-10-29 相容性稽核)。
        note = str(item.get("prompt") or item.get("text") or "").strip()
        body = "🔍 進入審查模式" + (f":{note[:120]}" if note else "")
        cards.append(make_card(cid, turn_id, "system", "text",
                               {"text": body, "fallback_text": body}, final=final))
        return cards

    if t == "contextCompaction":
        # 同上。壓縮會改變後續回應的上下文,使用者該看得到。
        body = "🗜️ 已壓縮對話上下文"
        cards.append(make_card(cid, turn_id, "system", "text",
                               {"text": body, "fallback_text": body}, final=final))
        return cards

    if t == "commandExecution":
        cmd = (item.get("command") or "").strip()
        cmd1 = cmd.splitlines()[0][:_CMD_MAX] if cmd else ""
        fb = f"› 🔧 command" + (f" `{cmd1}`" if cmd1 else "")
        cards.append(make_card(cid, turn_id, "assistant", "tool_call",
                               {"tool": "command", "summary": cmd1,
                                "fallback_text": fb}, final=final))
        out = (item.get("aggregatedOutput") or "").strip()
        if final and out:
            short = cjk_text.clip(out, _TOOL_RESULT_MAX, suffix="\n…(截斷)")
            cards.append(make_card(f"{cid}-r", turn_id, "assistant",
                                   "tool_result",
                                   {"text": short,
                                    "fallback_text": "↳ 結果\n"
                                    + cjk_text.clip(short, 1000, suffix="")}))
        return cards

    if t == "fileChange":
        rows = []
        for c in (item.get("changes") or [])[:20]:
            if not isinstance(c, dict):
                continue
            kind = c.get("kind") or {}
            k = kind.get("type") if isinstance(kind, dict) else str(kind)
            rows.append(f"{k or 'change'} {c.get('path', '')}")
        n = len(item.get("changes") or [])
        summary = rows[0] if len(rows) == 1 else f"{n} 檔變更"
        detail = "\n".join(rows) + (f"\n…共 {n} 檔" if n > 20 else "")
        cards.append(make_card(cid, turn_id, "assistant", "tool_call",
                               {"tool": "fileChange", "summary": summary,
                                "detail": detail,
                                "fallback_text": f"› 📝 {summary}\n{detail}"},
                               final=final))
        return cards

    if t in ("mcpToolCall", "dynamicToolCall", "webSearch", "imageGeneration"):
        label = _cx_tool_label(item)
        summary = str(item.get("query") or "")[:_CMD_MAX] if t == "webSearch" else ""
        body = {"tool": label, "summary": summary,
                "fallback_text": f"› 🔧 {label}" + (f" `{summary}`" if summary else "")}
        err = item.get("error") or {}
        if isinstance(err, dict) and err.get("message"):
            body["detail"] = f"⚠️ {err['message']}"
        cards.append(make_card(cid, turn_id, "assistant", "tool_call", body,
                               final=final))
        return cards

    return []


# ── usage_limit 錯誤分類(2026-11-06,t3code 坑清單:「quota 錯誤要分類為
# usage_limit + reset 時間」)─────────────────────────────────────────────
#
# 三家 provider 的限額錯誤長相(實盤樣本):
#   CC(Claude Code SDK ResultMessage.result):
#     "Claude AI usage limit reached|1762387200"(豎線後直接帶 reset epoch)
#     TUI 文案:"5-hour limit reached ∙ resets 3pm" /
#     "Claude usage limit reached. Your limit will reset at 7pm (Asia/Taipei)."
#   CX(codex app-server turn error / CLI):
#     "You've hit your usage limit. Try again in 4 days 2 hours." /
#     "Rate limit reached. Please try again later."(429 家族)
#   agy/Gemini(ACP error 文案):
#     "RESOURCE_EXHAUSTED: Quota exceeded for quota metric '…'" /
#     "429 … Please retry in 32.5s."(RetryInfo retryDelay)
#
# 分類是**保守白名單**:只認限額/速率/配額字樣;「context window exceeded」
# 「file too large」之類的 limit 不得誤判 —— 所以不收裸的 "limit reached",
# 只收「limit reached … reset」連體(CC TUI 的形狀)。reset 時間解析不到就
# 誠實 null,不猜。
USAGE_LIMIT_KIND = "usage_limit"

_USAGE_LIMIT_RE = re.compile(
    r"(usage[ _-]?limit"
    r"|rate[ _-]?limit"
    r"|too many requests"
    r"|resource[ _-]?exhausted"
    r"|quota"
    r"|hit your[^.\n]{0,40}\blimit"
    r"|limit reached[^.\n]{0,80}\breset)",
    re.IGNORECASE)

_RESET_EPOCH_RE = re.compile(r"limit reached\|(\d{10,13})", re.IGNORECASE)
_RESET_SECONDS_RE = re.compile(
    r"(?:resets?_in_seconds|retry[_ ]?delay)[\"']?\s*[:=]\s*[\"']?(\d+(?:\.\d+)?)",
    re.IGNORECASE)
_RESET_REL_RE = re.compile(
    # 不能用句點斷句 —— "retry in 32.5s" 的小數點會把 32.5 截成 32。
    r"(?:try again|retry|resets?|available)\s*(?:in|after)\s+([^\n]{1,60})",
    re.IGNORECASE)
_RESET_REL_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:utes?)?)?|s(?:ec(?:onds?)?)?)\b",
    re.IGNORECASE)
_RESET_CLOCK_RE = re.compile(
    r"(?:resets?|try again)\s*(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b",
    re.IGNORECASE)

_REL_UNIT_SECS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}


def parse_usage_reset_at(text: str, now: float | None = None) -> float | None:
    """限額錯誤文案 → reset 的 unix 時間;解析不到回 None(誠實 null)。"""
    t = str(text or "")
    now = time.time() if now is None else now
    m = _RESET_EPOCH_RE.search(t)
    if m:
        epoch = float(m.group(1))
        if len(m.group(1)) == 13:          # 毫秒 → 秒
            epoch /= 1000.0
        return epoch
    m = _RESET_SECONDS_RE.search(t)
    if m:
        return now + float(m.group(1))
    m = _RESET_REL_RE.search(t)
    if m:
        total = 0.0
        for num, unit in _RESET_REL_TOKEN_RE.findall(m.group(1)):
            total += float(num) * _REL_UNIT_SECS[unit[0].lower()]
        if total > 0:
            return now + total
    m = _RESET_CLOCK_RE.search(t)
    if m:
        hour = int(m.group(1)) % 12
        if m.group(3).lower() == "pm":
            hour += 12
        minute = int(m.group(2) or 0)
        lt = time.localtime(now)
        candidate = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                 hour, minute, 0, -1, -1, -1))
        if candidate <= now:
            candidate += 86400.0           # 已過 → 明天同時刻
        return candidate
    return None


def classify_error(text: str, now: float | None = None) -> dict | None:
    """錯誤文案 → 分類 meta;非限額類回 None(普通錯誤不誤判)。
    回傳形狀即卡片 body.meta 的契約:{"error_kind","reset_at"}。"""
    t = str(text or "")
    if not t or not _USAGE_LIMIT_RE.search(t):
        return None
    return {"error_kind": USAGE_LIMIT_KIND,
            "reset_at": parse_usage_reset_at(t, now)}


def codex_terminal_error(turn: dict) -> str:
    """Interpret turn/completed once for the transcript, status and notifications."""
    if not isinstance(turn, dict):
        return ""
    error = turn.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    # A failed turn need not carry details. Do not dump arbitrary provider metadata.
    return "Codex 回合執行失敗" if error or turn.get("status") == "failed" else ""


def codex_terminal_result(turn: dict, local_error: str = "") -> tuple[str, str]:
    error = codex_terminal_error(turn) or local_error
    if error:
        return "failed", error
    if isinstance(turn, dict) and turn.get("status") == "interrupted":
        return "interrupted", ""
    return "completed", ""


def error_card_body(text: str) -> tuple[dict, dict | None]:
    """error 卡 body 統一產生點:⚠️ 文案 + (命中時)分類 meta。
    回 (body, meta) —— 宿主 digest 拿 meta 去記 usage_limited 狀態。"""
    msg = str(text or "")
    body = {"text": f"⚠️ {msg}", "fallback_text": f"⚠️ {msg}"}
    meta = classify_error(msg)
    if meta:
        body["meta"] = dict(meta)
    return body, meta


def apply_usage_limited(status: dict, meta: dict | None) -> dict:
    """session.status 疊加 usage_limited phase(app Resume-at-reset 的依據)。

    只在「回合已停、也沒有在等核准」時蓋 idle/error —— busy/waiting/queued
    一律不碰(那些 phase 各自有 UI 行為,不能被蓋掉)。reset 時間已過 =
    限額大概率已解除,不再謊稱 usage_limited。"""
    if not meta:
        return status
    reset = meta.get("reset_at")
    if isinstance(reset, (int, float)) and reset < time.time():
        return status
    if status.get("busy") or status.get("prompt"):
        return status
    if status.get("phase") not in ("idle", "error"):
        return status
    status = dict(status)
    status["phase"] = "usage_limited"
    status["usage_limit_reset_at"] = reset if isinstance(reset, (int, float)) else None
    if isinstance(reset, (int, float)):
        status["label"] = "額度已達上限,約 " + time.strftime(
            "%m/%d %H:%M", time.localtime(reset)) + " 重置"
    else:
        status["label"] = "額度已達上限,重置後自動恢復"
    return status


class ApprovalCardMixin:
    """approval pending/resolved → 卡片（契約 §6），CC(tmux watcher) /
    codex(app-server) / hermes(create 流程) 三 provider 共用同一套
    upsert/resolve 邏輯 —— 不重寫三份（APPROVAL_HUB_SPEC.md §4/§6 A3）。

    宿主只需要提供：
    - `store`（卡片庫）——沒有這個屬性就代表宿主自己就是 store
      （見 `_appr_store`；S1 的 `SessionCardStore` 直接掛這個 mixin，
      不另外包一層 digest 物件）。
    - 類屬性 `_appr_prefix`（卡 id 前綴）、`_appr_source`（卡 body.source）、
      `_appr_default_title`（record 缺 title 時的預設，通常用不到——
      approvals 的統一物件一定帶 title）。
    - 選配 `prompt` 屬性 / `_status()` 方法——有就順手同步「等待核准」
      人話 label（CodexThreadDigest/PersonaDigest 都有）；CC 的
      SessionCardStore 沒有，因為它的 label 已由 `_cc_card_follower`
      依 tmux prompt 另外算好，不需要這條路再插一手。
    """
    _appr_prefix = "card-appr-"
    _appr_source = "hermes"
    _appr_default_title = "需要核准"

    def _appr_store(self):
        return getattr(self, "store", self)

    def handle_approval(self, record: dict) -> None:
        """pending approval record（bridge 的統一 approval 物件，A1 wire
        shape）→ approval 卡（契約 §6）＋（有 prompt/_status 才做的）
        「等待核准」status。"""
        if not record or not record.get("id"):
            return
        title = record.get("title") or self._appr_default_title
        store = self._appr_store()
        if hasattr(self, "prompt"):
            self.prompt = title
        body = {"approval_id": record["id"], "title": title,
                "detail": record.get("detail") or "",
                # 選項改由發起方宣告(record["options"]);沒宣告才退回二元預設。
                # 不再把「允許/拒絕」寫死在這裡——見 CHOICE_GATEWAY_CONTRACT §1。
                "options": record.get("options") or [
                    {"key": "approve", "label": "允許", "style": "primary"},
                    {"key": "deny", "label": "拒絕", "style": "danger"}],
                "source": self._appr_source,
                "fallback_text": f"🔐 {title}"}
        if record.get("turn_id"):
            body["request_turn_id"] = record["turn_id"]
        if record.get("kind") in ("question", "notice"):
            # A3:加值欄位 —— app 靠它做 question 直選/notice 單鍵;
            # 不認得就忽略(fallback 原則)。
            body["kind"] = record["kind"]
        meta = record.get("meta")
        if isinstance(meta, dict):
            # 提示層級加值欄位(CC AskUserQuestion):multiselect 決定 app 該畫
            # 單選還是複選(以及要不要走 POST /ccsessions/{name}/answer),
            # q_index/q_total 讓「第 2/3 題」顯示得出來。缺欄 = 舊卡,忽略即可。
            for _k in ("multiselect", "q_index", "q_total", "q_headers"):
                if meta.get(_k) is not None:
                    body[_k] = meta[_k]
        # codex 把同樣這幾欄放在 record **頂層**(`_build_question_record` /
        # `answer_question` 的換題路徑),不在 `meta` 巢裡 —— 所以 codex 的
        # approval 卡一直沒有題號,只有 CC 有。meta 優先、頂層補洞。
        #
        # 2026-12-26:這不只是「少顯示一個籤」。卡片上的放行鍵送決定時要帶
        # `expected_q_index`(借用機 console 的授權守門比對 body 欄位集合,
        # 少一欄直接 403),而卡片是它唯一的來源 —— 清單那條路正是出事時斷掉
        # 的那條。卡片自己帶齊,按鈕才不依賴清單有沒有跟上。
        for _k in ("multiselect", "q_index", "q_total"):
            if body.get(_k) is None and record.get(_k) is not None:
                body[_k] = record[_k]
        store.upsert_card(make_card(
            f"{self._appr_prefix}{record['id']}", store.turn_id, "system",
            "approval", body, final=False))
        if hasattr(self, "_status"):
            self._status()

    def resolve_approval(self, record: dict, status: str) -> None:
        """核准已決/失效 → 同卡收尾（options 清空、resolved 註記）。"""
        if not record or not record.get("id"):
            return
        title = record.get("title") or self._appr_default_title
        store = self._appr_store()
        if hasattr(self, "prompt"):
            self.prompt = None
        store.upsert_card(make_card(
            f"{self._appr_prefix}{record['id']}", store.turn_id, "system",
            "approval",
            {"approval_id": record["id"], "title": title,
             "options": [], "resolved": status, "source": self._appr_source,
             "fallback_text": f"🔐 {title} — {status}"}))
        if hasattr(self, "_status"):
            self._status()


class CodexThreadDigest(ApprovalCardMixin):
    """S2：一個 codex thread 的 digest。平常由 app-server 通知推進；請求端
    可用 thread/turns/list 做 canonical seed/catch-up，補桌面 Codex 寫入但
    沒有送到本 bridge notification 的狀況。item id 穩定 → seed 與 live 事件
    upsert 同一批卡 id，重疊只是 rev 遞增。
    """
    _appr_prefix = "card-cx-appr-"
    _appr_source = "codex"
    _appr_default_title = "Codex approval"

    def __init__(self):
        # CX can receive canonical catch-up cards after live app-server cards.
        # Keep its snapshot/order chronological; CC and persona stores retain
        # their existing arrival-order semantics.
        self.store = SessionCardStore(chronological=True)
        self.agent_text: dict[str, str] = {}   # itemId → delta 累積文字
        self.reason_text: dict[str, str] = {}   # itemId → delta 累積文字
        self.exec_text: dict[str, str] = {}   # itemId → delta 累積文字
        self.busy = False
        # `busy` used to be driven only by live turn notifications.  That is
        # insufficient when the desktop Codex client owns the turn: the
        # app-server broadcasts the provider status, but no local
        # `turn/started` is guaranteed to arrive for this bridge.  Keep the
        # normalized runtime state beside the digest so the card stream can
        # mirror that authoritative source.
        self.runtime_status = ""
        self.last_turn_outcome = ""
        self.turn_started_at = 0.0   # turn/started 的時間(見該處註解)
        self.prompt = None                     # pending approval title（label 素材）
        # 最近一次限額類錯誤的分類 meta({"error_kind","reset_at"});
        # None = 沒有。turn/started 清掉(新回合能跑 = 限額已解)。
        self.usage_limit: dict | None = None
        self.seeded = False
        self.seeding = False
        # 冷載 seed 會 await app-server 的 turns/list。期間仍可能收到 live
        # notification；先記下並在 canonical 舊→新卡片落地後依到達順序重播，
        # 避免「最新 live 在前、較舊 seed 歷史被 append 到尾端」污染對話順序。
        self._seed_pending: list[tuple[str, object, object]] = []
        # IDs only, replaced on each canonical page. Eviction is not a new
        # message, even when the provider supplies no usable item timestamps.
        self._last_seed_keys: set[tuple[str, str]] = set()
        self.last_seed_at = 0.0
        # thread-store 寫入鎖（這條 thread 正被桌面版 Codex/ChatGPT 佔用）。
        # 由 bridge 的 `_cx_sync_thread_lock` 灌進來；app 讀
        # session.status.locked 掛 banner + 停用輸入框，而不是讓使用者對著一個
        # 送不出去的輸入框打字。
        self.locked = False
        self.lock_reason = ""
        self.lock_message = ""
        # 已為「哪一次鎖定事件」推過卡（值＝該次鎖的 since 時戳）。以事件為身分
        # 去重，重複偵測與「開 session 時補推」都只會留下一張卡。
        self.lock_card_since = None
        # 已推過「讀不到歷史」說明卡（見 bridge._cx_feed_empty_history）。
        # 每次 TTL 重 seed 都會再走一次那條判斷，沒有這個旗標就會疊成一堆。
        self.empty_history_carded = False

    def _status(self):
        # phase 的契約(app `TerminalCardStore.statusPhase`):
        #   queued = 「訊息已收下、session **還沒**接手」
        # **不可以**拿來表示「正在跑、而且後面還有排隊」——app 的 WorkingBar
        # (回合進行中唯一的停止鍵)在 phase=="queued" 時是隱藏的
        # (CodexCardSessionView / AgentCardSessionView 皆然),而且
        # `noteServerBusy(busy && phase != "queued")` 也會把 busy 當成善意謊言
        # 不予採信。真的在跑卻標成 queued → 使用者只要排一則後續,當前回合的
        # 停止鍵就消失,再也停不下來。
        #
        # 所以:在跑就是 run,積壓量走**獨立欄位** queue_depth,人話寫進 label。
        # 「收下了但還沒開跑」(depth>0 且 not busy)才是 queued 的原義,保留。
        depth = int(getattr(self, "queue_depth", 0) or 0)
        runtime = str(getattr(self, "runtime_status", "") or "").lower()
        waiting = bool(self.prompt) or runtime == "waiting_approval"
        if runtime == "stalled":
            phase = "stalled"
            label = "執行停滯,沒有新進度"
        elif runtime == "failed":
            phase = "error"
            label = "Codex 發生錯誤"
        elif waiting:
            phase = "waiting"
            label = "等待核准"
        elif depth and not self.busy:
            phase = "queued"
            label = "已排入佇列,等待接手…"
        elif self.busy:
            phase = "run"
            label = ""
        else:
            phase = "idle"
            # Keep the card-stream terminal wording aligned with CC and the
            # existing Pocket contract: the turn event records completion;
            # the steady state is ready/idle rather than a transient banner.
            label = "已停止" if self.last_turn_outcome == "interrupted" else "待命"
        if phase == "run":
            label = cc_status_label(self.busy, self.prompt,
                                    self.store.last_tool, self.store.saw_output)
        if depth and self.busy and phase == "run":
            label = f"{label} · 另有 {depth} 則排隊"
        locked = bool(getattr(self, "locked", False))
        if locked and not self.busy:
            # 被鎖住時的 label 必須講出原因:原本 idle 的「閒置」會讓使用者以為
            # 一切正常,然後對著送不出去的輸入框打字。
            #
            # 2026-10-08 修:depth>0(有訊息在排隊)時不能講「送不出去」——
            # 佇列是真的,桌面放開鎖就會真的送出去(drain_pending),「送不出去」
            # 與同一個 status 物件裡的 phase=="queued" 自相矛盾。使用者看到
            # 「送不出去」會以為訊息沒進去、瘋狂重按,堆出一串等鎖解開後才會
            # 一次補送的過期訊息,回覆對不上當下語境(根因排查 2026-10-08)。
            if depth:
                label = f"已被桌面版 Codex 佔用,{depth} 則訊息已排隊,桌面釋放後自動送出"
            else:
                label = "已被桌面版 Codex 佔用,送不出去"
        status = {
            "busy": self.busy, "mode": None, "prompt": self.prompt,
            "phase": phase, "queue_depth": depth, "label": label,
            # `locked` 恆存在（bool）：app 可以無條件讀它決定 banner/輸入框，
            # 鎖放開時它翻回 False，banner 自己消失（不需要重啟 bridge）。
            "locked": locked,
        }
        if self.last_turn_outcome:
            status["last_turn_outcome"] = self.last_turn_outcome
        if locked:
            status["lock_reason"] = (getattr(self, "lock_reason", "")
                                     or "thread_store_conflict")
            status["lock_message"] = getattr(self, "lock_message", "") or ""
        # 回合計時(見 turn/started 那段註解)。只在真的在跑時給 —— phase
        # "queued" 的 busy 是善意謊言,回合還沒開始,給起算點就是說謊。
        if self.busy and self.turn_started_at and phase != "queued":
            status["busy_since"] = self.turn_started_at
        if waiting:
            # A provider-level wait can exist before an approval card is
            # available.  Keep it distinguishable from an idle session.
            status["blocked"] = True
        self.store.set_status(
            apply_usage_limited(status, getattr(self, "usage_limit", None)))

    def sync_runtime_status(self, runtime_status: str) -> None:
        """Project Codex app-server status into this digest.

        `CodexAppServerClient.active_turns` only covers turns started by the
        bridge.  A desktop/VS Code/CLI turn is visible through
        `thread/status/changed` and `thread/read`, so that source must also
        drive the v2 card status.  The status endpoint remains conservative:
        unknown values do not rewrite the current digest state.
        """
        normalized = str(runtime_status or "").strip().lower()
        if normalized not in {"running", "stalled", "waiting_approval",
                               "idle", "done", "failed"}:
            return
        self.runtime_status = normalized
        if normalized in {"running", "stalled", "waiting_approval"}:
            self.busy = True
            self.last_turn_outcome = ""
        else:
            self.busy = False
            if normalized in {"idle", "done", "failed"}:
                self.turn_started_at = 0.0
        self._status()

    @staticmethod
    def _same_card(prev: dict | None, card: dict) -> bool:
        if not prev:
            return False
        def comparable(c: dict) -> dict:
            d = dict(c or {})
            d.pop("rev", None)
            d.pop("ts", None)
            d.pop(TS_DEFAULT_KEY, None)
            return d
        # ts 也要納入比較:原本無條件 pop 掉 → 內容相同但時間錯的卡在
        # emit_unchanged=False 的 reseed 會被判定 unchanged 而跳過,
        # **帶著正確歷史時間的卡永遠寫不進去**,時間一旦錯就再也修不回來。
        #
        # 但判準必須與 upsert_card 的 ts 政策**完全一致**:只有在「upsert 真的
        # 會改動 ts」時才算變更。否則 reseed 判 changed → upsert 又把 ts 夾回
        # 原值 → 下一輪 reseed 再判 changed…… 每 8 秒無限重播、rev 無限成長
        # (livelock;實測 rev 1→2→3→4→5 而 ts 紋風不動)。
        # upsert 政策 = 只接受「更早的權威時間」,故:
        #   - 補的 now(TS_DEFAULT_KEY):upsert 不會動 ts → 不算變更
        #   - 權威時間但比既有的晚:min() 會夾回既有值 → 不算變更
        #   - 權威時間且比既有的早 > 1s:upsert 會採用 → 算變更
        prev_ts, new_ts = prev.get("ts"), card.get("ts")
        if (not card.get(TS_DEFAULT_KEY)
                and isinstance(prev_ts, (int, float))
                and isinstance(new_ts, (int, float))
                and new_ts < prev_ts - 1.0):
            return False
        return comparable(prev) == comparable(card)

    def seed_turns(self, turns: list, emit_unchanged: bool = True):
        """thread/turns/list 的 data（呼叫端先 reverse 成舊→新）→ 卡片庫。"""
        page_keys = set()
        for turn in turns or []:
            tid = str(turn.get("id") or "")
            items = turn.get("items") or []
            for idx, item in enumerate(items):
                # 回放歷史:帶入該 turn/item 的原始時間戳,別讓 make_card 蓋成 now
                # (「歷史訊息時間全變現在」根因)。撈不到就 None → 維持原行為。
                # index/total 讓同 turn 的多則訊息在 [started, completed] 內攤開,
                # 而不是整串同一個時間(codex 的 item 本身沒有時間欄位)。
                ts = _cx_item_ts(turn, item, index=idx, total=len(items))
                for card in codex_item_to_cards(item, turn_id=tid, ts=ts, index=idx):
                    source_key = (tid, card["id"])
                    page_keys.add(source_key)
                    card = merge_input_accepted_echo(self.store, card)
                    card = dedupe_transcript_message(self.store, card)
                    previous = self.store.cards.get(card["id"])
                    if self.store.order and len(self.store.order) >= self.store.cards_max:
                        # A position-like source ID can be reused by a newer
                        # turn after eviction. Do not overwrite its resident
                        # card with the earlier turn during the next replay.
                        if (previous and previous["turn_id"] != tid
                                and source_key in self._last_seed_keys
                                and (previous["turn_id"], card["id"]) in self._last_seed_keys):
                            continue
                        if previous is None:
                            floor = self.store.cards[self.store.order[0]]["ts"]
                            # Time can admit a late discovery inside the window.
                            # At a tie or without a clock, only admit unseen IDs.
                            if ((ts is not None and ts < floor)
                                    or (source_key in self._last_seed_keys
                                        and (ts is None or ts == floor))):
                                continue
                    # Media capture enriches a seeded card after the canonical
                    # item has been converted. Keep that server-side
                    # enrichment when the next TTL reseed reconstructs the
                    # same item; otherwise the generated card briefly loses
                    # `attachments`, `_same_card` reports a false change, and
                    # every Codex history card is emitted again on each poll.
                    previous_attachments = ((previous or {}).get("body") or {}).get(
                        "attachments")
                    generated_body = card.get("body") or {}
                    if previous_attachments and not generated_body.get("attachments"):
                        card = dict(card)
                        card["body"] = dict(generated_body)
                        card["body"]["attachments"] = [
                            dict(attachment) for attachment in previous_attachments
                        ]
                    if not emit_unchanged and self._same_card(previous, card):
                        continue
                    self.store.upsert_card(card)
        if page_keys:
            self._last_seed_keys = page_keys

    def feed_approval(self, record: dict, resolved: str = "") -> None:
        """Seed 期間也延後 approval 卡，保留 live 與歷史的到達順序。"""
        if self.seeding:
            self._seed_pending.append(("approval", dict(record or {}), resolved))
            return
        if resolved:
            self.resolve_approval(record, resolved)
        else:
            self.handle_approval(record)

    def finish_seed(self) -> None:
        """Canonical seed 完成後，依序重播等待中的 live/approval 事件。"""
        pending = self._seed_pending
        self._seed_pending = []
        # 這段同步執行，不會在兩個 replay event 之間被 asyncio 插入新的
        # bridge notification；先關閉閘門再重播，避免事件再次進 queue。
        self.seeding = False
        for kind, first, second in pending:
            if kind == "event":
                self.handle(str(first), second if isinstance(second, dict) else {})
            elif kind == "approval":
                record = first if isinstance(first, dict) else {}
                if second:
                    self.resolve_approval(record, str(second))
                else:
                    self.handle_approval(record)

    def handle(self, method: str, params: dict):
        """一則 app-server 通知 → 卡片/turn/status 事件。"""
        if self.seeding:
            self._seed_pending.append(("event", method, dict(params or {})))
            return
        if method == "turn/started":
            turn = params.get("turn") or {}
            self.store.turn_id = str(turn.get("id") or "")
            self.busy = True
            self.runtime_status = "running"
            self.last_turn_outcome = ""
            self.usage_limit = None   # 新回合開得起來 = 限額已解
            # 回合起算時間 —— 與 CC 的 `busy_since` 同一件事、同一個理由:app 的
            # WorkingBar 只有一顆脈動點,2 秒與 20 分鐘看起來一模一樣,而遠端
            # 遙控最怕分不出「在跑」和「死了」。這是 `turn/started` **事件**
            # 的時間,不是「app 第一次來看的時間」—— 後者會對跑了半小時的回合
            # 說「已 2 秒」。
            self.turn_started_at = time.time()
            self.store.saw_output = False
            self.store.last_tool = ""
            self.store.push_turn("begin", self.store.turn_id)
            self._status()
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            outcome, msg = codex_terminal_result(turn)
            self.busy = False
            self.runtime_status = {"completed": "done", "failed": "failed",
                                   "interrupted": "idle"}[outcome]
            self.last_turn_outcome = outcome
            self.prompt = None
            self.turn_started_at = 0.0     # 起算點跟著回合走,不留給下一輪
            self.store.push_turn("end", self.store.turn_id or str(turn.get("id") or ""),
                                 outcome=outcome)
            if msg:
                body, ul_meta = error_card_body(msg)
                if ul_meta:
                    self.usage_limit = ul_meta
                self.store.upsert_card(make_card(
                    f"card-cx-err-{self.store.seq}", self.store.turn_id, "system",
                    "text", body))
            self.store.turn_id = ""
            self.store.last_tool = ""
            self._status()
        elif method == "item/agentMessage/delta":
            iid = params.get("itemId")
            delta = params.get("delta") or ""
            if not iid or not delta:
                return
            text = self.agent_text.get(iid, "") + delta
            self.agent_text[iid] = text
            self.store.saw_output = True
            self.store.last_tool = ""
            self.store.upsert_card(make_card(
                f"card-cx-{iid}", self.store.turn_id, "assistant", "markdown",
                {"text": text, "fallback_text": text}, final=False))
            self._status()
        elif method in ("item/reasoning/textDelta",
                        "item/reasoning/summaryTextDelta"):
            # 長思考的逐字串流。CX 原本只接 agentMessage 的 delta,推理階段完全
            # 沒有畫面 —— 使用者看到的是一段長長的死寂,然後整塊出現(機主 2026-10-29)。
            # 沿用 CC(cc_sdk.text_delta)與 agentMessage 同一套:累積進同一張卡、
            # rev 遞增、final=False,收尾由 item/completed 的全文覆蓋為準。
            iid = params.get("itemId") or f"reasoning-{self.store.turn_id}"
            delta = params.get("delta") or params.get("text") or ""
            if not delta:
                return
            text = (self.reason_text.get(iid, "") + delta)[:_THINKING_MAX]
            self.reason_text[iid] = text
            self.store.upsert_card(make_card(
                f"card-cx-{iid}", self.store.turn_id, "assistant", "text",
                {"text": f"💭 {text}", "fallback_text": f"💭 {text}"},
                final=False))
            self._status()
        elif method == "item/commandExecution/outputDelta":
            # 指令執行的即時輸出(build/安裝這類長工具最有感)。同一張 tool_result
            # 卡累積,完成時由 item/completed 的 aggregatedOutput 覆蓋為權威全文。
            iid = params.get("itemId")
            chunk = params.get("chunk") or params.get("delta") or ""
            if not iid or not chunk:
                return
            # 尾端滾動視窗也走 grapheme 邊界:`[-n:]` 會從視窗頭部切進一個
            # 字的中間,串流每收一塊重算一次 → 頭部長期掛著半個字。
            text = cjk_text.clip_tail(self.exec_text.get(iid, "") + chunk,
                                      _TOOL_RESULT_MAX)
            self.exec_text[iid] = text
            self.store.saw_output = True
            self.store.upsert_card(make_card(
                f"card-cx-{iid}-r", self.store.turn_id, "assistant", "tool_result",
                {"text": text, "fallback_text": f"↳ 結果\n{text[:1000]}"},
                final=False))
            self._status()
        elif method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            phase = "started" if method == "item/started" else "completed"
            # 即時路徑也要帶時間:通知本身就有權威毫秒值(startedAtMs/completedAtMs),
            # 原本整個丟掉 → 全部 fallback 成 now。平時偏差小,但 finish_seed()
            # 會把 seed 期間 queue 起來的 live 事件**延後重播**,那批卡就會蓋成
            # 「重播當下」而不是事件發生時間。
            live_ts = _cx_coerce_ts(params.get("startedAtMs")
                                    or params.get("completedAtMs"))
            # ⚠️ 三個累積器都要在 item 收尾時清掉。`agent_text` 本來就 pop 了,
            # 新加的 `reason_text` / `exec_text` 一開始沒有清除點 —— 長壽 thread
            # 的 digest 會隨 item 數線性長大(每 item 最多 2KB),不會立刻出事
            # 但會慢慢長,而且偏離了同一個檔已經建立的慣例。
            # 放在型別判斷**之外**:推理與指令輸出不是 agentMessage,
            # 寫進 if 分支裡就永遠清不到。
            self.reason_text.pop(item.get("id"), None)
            self.exec_text.pop(item.get("id"), None)
            if item.get("type") == "agentMessage":
                self.agent_text.pop(item.get("id"), None)
                self.store.saw_output = True
            else:
                label = _cx_tool_label(item)
                if label:
                    self.store.last_tool = label if phase == "started" else ""
            for card in codex_item_to_cards(item, self.store.turn_id, phase=phase,
                                            ts=live_ts):
                card = merge_input_accepted_echo(self.store, card)
                card = dedupe_transcript_message(self.store, card)
                self.store.upsert_card(card)
            self._status()

    # handle_approval / resolve_approval：見 ApprovalCardMixin（A3，三 provider 共用）。


#: 里程碑鏡射 sink:bridge 啟動時設成
#: lambda session, etype, payload, ext: _event_append(session, etype, payload, external_id=ext)
#: 保持 None = 不鏡射(測試/獨立使用 carddigest 時零副作用)。
#: 回傳值契約(2026-11-06):sink 應回傳 event_log 的全域 id(int);
#: 0/None = 去重略過或失敗 —— _push 會把它放進信封的 durable_seq。
MILESTONE_SINK = None

# ── B1(2026-11-16,grok-build steal #2):transient 事件登記表 ─────────────
# bridge.EVENT_PERSISTED/EVENT_PERSIST_ONLY 的孿生表:那邊登記「蓋全域 seq
# 的持久事件」,這邊登記「只走 SSE ring 的 transient 信封」。每型別標理由,
# 新型別必須先登記 —— tests/test_event_taxonomy_b1.py 掃全部發射點,漏登記
# 直接紅。transient 絕不蓋全域 seq(理由見 bridge.py 登記表的長註解);
# 持久影子只能經 _mirror_milestone → MILESTONE_SINK → bridge._event_append
# 這一條單一 chokepoint。
RING_TRANSIENT = {
    "card.upsert": "串流 delta 高頻 upsert — 只走 ring;final=True 那一發由 "
                   "_mirror_milestone 鏡射成 persisted card.milestone(影子),"
                   "ring 信封本身永不蓋全域 seq",
    "session.status": "ring 活流版(set_status 邊緣觸發);持久影子由 "
                      "_mirror_milestone 落同名 persisted 型別",
    "turn": "ring 活流版(push_turn);持久影子同上",
    "resync": "持久補洞段結尾的游標重定信封(bridge v2_session_events 手工"
              "組裝)— 本質是指令不是事實,絕不落庫",
    "ping": "keepalive — 不進 ring、不佔 seq(SessionCardStore.ping)",
    "sessions.changed": "roster 差分推送(C1,bridge roster SSE 手工組裝)— "
                        "可由 roster 全量重建,落庫只會製造解不開的游標",
}
#: 沒登記就 _push 的型別會被記在這裡(carddigest 無 log hook,靠 bridge /
#: 測試讀這個集合);完整性測試才是真正的閘,這裡只是 runtime 留痕。
UNREGISTERED_RING_TYPES: set = set()


def emit_transient(store: "SessionCardStore", etype: str, data: dict) -> dict:
    """transient 事件的獨立發射函式(B1 型別層分流)。

    與持久軌(bridge._event_append)在**函式層**就分開:transient 走這裡
    (或 store 的 upsert_card/set_status/push_turn 三個既有語意入口),
    持久事件走 _event_append。想發一個「新型別」的 ring 事件時用這個,
    未登記直接 raise —— 新增型別的人當場被迫去登記表報到,而不是上線後
    才發現游標解不開。
    """
    if etype not in RING_TRANSIENT:
        raise ValueError(
            f"transient 事件型別未登記:{etype!r} — 先登記 carddigest.RING_TRANSIENT")
    return store._push(etype, data)


class SessionCardStore(ApprovalCardMixin):
    """契約 §1/§3 的 per-session 卡片庫 + 事件 ring buffer。

    只在 asyncio 事件圈裡存取（bridge 全程單圈），不需要鎖。
    seq per-session 嚴格遞增；ring 滿了丟最舊；`since()` 補洞、超範圍回
    None（呼叫端回 410 → app 改走 snapshot 冷載）。ping 不進 ring、不佔 seq。

    掛 `ApprovalCardMixin`：CC(S1) 沒有獨立 digest 物件，approval 卡
    （`_cc_approval_watcher` 建立/過期時）直接對 store 本身 handle_approval/
    resolve_approval（`_appr_store()` 偵測不到 `self.store` → 回傳 self）；
    CC 沒有 `prompt`/`_status()`，mixin 用 hasattr 探測就會跳過那段，
    label 仍由 `_cc_card_follower` 依 tmux prompt 另外算，不衝突。
    """
    _appr_prefix = "card-cc-appr-"
    _appr_source = "claude_code"
    _appr_default_title = "Claude Code 等待核准"

    # 容量預設(env 可調,不必改碼就能為不同機器調整):
    #   ring_max  SSE 事件環。游標落在環外 → 410 SEQ_GONE → 客戶端得整包冷載。
    #             2026-08-16 實機:一條活躍 session 的 latest_seq 已 4066,舊上限
    #             2000 表示「離開一陣子回來」幾乎必然 410 —— 冷載 200 張卡的成本
    #             遠高於補幾百個事件,體感就是每次進場都在等。
    #   cards_max 卡片庫。往前翻歷史只能翻到這裡,再往前 bridge 就沒有了。
    # 記憶體:實測平均 0.8 KB/張卡,而環裡放的是卡片**參照**不是複本,所以上限
    # 由 ring 主導 —— 8000 × 0.8KB ≈ 6.4 MB/session,13 條 ≈ 83 MB。這台 128 GB
    # 的機器完全不痛,而換來的是 410 幾乎不再發生。
    _RING_MAX_DEFAULT = int(os.environ.get("POCKET_CARD_RING_MAX", "8000"))
    _CARDS_MAX_DEFAULT = int(os.environ.get("POCKET_CARD_STORE_MAX", "2000"))

    def __init__(self, ring_max: int | None = None, cards_max: int | None = None,
                 chronological: bool = False):
        ring_max = self._RING_MAX_DEFAULT if ring_max is None else ring_max
        cards_max = self._CARDS_MAX_DEFAULT if cards_max is None else cards_max
        self.seq = 0
        self.events: list[dict] = []      # 事件信封 {seq, ts, type, data}
        self.cards: dict[str, dict] = {}  # card id → 最新 rev 的卡
        self.order: list[str] = []        # card id 到達順序（snapshot 排序）
        self.card_seq: dict[str, int] = {}  # card id → 最後 upsert 的 seq（before_seq 分頁）
        self.ring_max = ring_max
        self.cards_max = cards_max
        self.chronological = chronological
        self.status: dict = {}            # 最後一筆 session.status data
        self.turn_id = ""                 # 進行中 turn 的 id（"" = 無）
        self.subscribers = 0              # 活躍 SSE 連線數（follower 決定要不要巡 status）
        # CC input accepted 之後，Claude Code 可能把 shell 丟到背景並立刻回到
        # prompt。這時 tmux 的 busy=false 不代表這次工作已經有結果；bridge
        # 用卡片序號追蹤下一個真正的進度事件，避免 UI 落回「待命」死寂。
        self.dispatch_pending = False
        self.dispatch_started_at = 0.0
        self.dispatch_card_seq = 0
        # 人話 label 的素材（digest 時順手更新）
        self.last_tool = ""               # 本 turn 最後一個 tool_call 的工具名
        self.saw_output = False           # 本 turn 是否已出現助手文字
        # 歷史 seed 的持久鏡射抑制(ops #125 第二波,2026-12-30):
        # cc2 重啟 seed 會把 transcript 尾端重新翻卡,但卡 id 是 uuid 衍生
        # (card-cc-*),與 live 串流期間已鏡進 event_log 的同內容卡
        # (card-cc2-{name}-u36 / -tc-{toolu} …)**不同套 id** → 外鍵對不上,
        # INSERT OR IGNORE 擋不住,每次重啟 event_log 就多一份「重啟前活動
        # 窗」的副本,app 持久游標補洞一拉就是整段雙胞胎(12-30 實抓:六條
        # cc2 session 各 100+ 張)。seed 的本職是暖**記憶體 store**(冷載
        # snapshot 用),持久脊椎由 live 串流負責 —— seed 期間把鏡射關掉。
        # 外部行程寫的 transcript(宿主交換走官方 app 跑的回合)由 tail
        # follower 接手,那條**不在** seed 範圍,照常鏡射,不會漏。
        self.suppress_milestones = False
        # 檔案 tail 游標（S1 CC jsonl 來源用；seed 與 follower 共享，避免重複 digest）
        self.seeded = False
        self.tail_file = ""
        self.tail_pos = 0
        self.tail_lineno = 0
        self.tail_partial = ""
        # SSE 喚醒器:每個訂閱者一顆 asyncio.Event(_push 落 ring 當下全部
        # set,serve loop 不再 0.5s 輪詢)。不共用單顆 Event 是因為多消費者
        # 的 set/clear 有競態(A clear 掉 B 還沒看到的訊號);每人一顆 +
        # 「clear 後重驗 seq」就完全不會漏。單事件圈,不需要鎖。
        self._wakers: set = set()

    def _push(self, etype: str, data: dict) -> dict:
        if etype not in RING_TRANSIENT:      # B1:留痕不擋路(熱路徑不准炸)
            UNREGISTERED_RING_TYPES.add(etype)
        self.seq += 1
        ev = {"seq": self.seq, "ts": time.time(), "type": etype, "data": data}
        # durable_seq(2026-11-06,T3#1):這個事件若有對應的持久 event_log
        # 列,信封帶上它的全域 id;純串流 delta / 鏡射失敗 / 去重略過 → null。
        # client 以它維護「持久游標」,重啟後用 after_durable_seq 補洞,不再
        # 吃 410 冷載。鏡射必須在 append/喚醒**之前**算好 —— 信封一旦被 SSE
        # 訂閱者讀走就不能再回頭補欄位。
        ev["durable_seq"] = self._mirror_milestone(etype, data)
        self.events.append(ev)
        if len(self.events) > self.ring_max:
            del self.events[:len(self.events) - self.ring_max]
        for w in self._wakers:      # 事件落地即刻喚醒所有 SSE 訂閱者
            w.set()
        return ev

    def _mirror_milestone(self, etype: str, data: dict) -> "int | None":
        """里程碑事件鏡射進持久 event_log(2026-11-04,t3code P3-lite)。

        ring 是記憶體,bridge 重啟即歸零 → 410 冷載;持久化里程碑給重啟後
        的「這個 session 發生過什麼」一條可重放的脊椎。**刻意不鏡射串流
        delta** —— card.upsert 在 started→delta 階段 final=False、每個
        delta 都來一次,全鏡射會把 sqlite 灌爆;只收 final=True 的終態卡、
        session.status 變更(set_status 本來就 change-gated)與 turn 轉換。
        sink 由 bridge 啟動時注入(MILESTONE_SINK);沒注入、或 store 沒有
        media_session_id(不知道自己是誰)就安靜跳過 —— 鏡射永遠是加分項,
        不准拖垮熱路徑(sink 端自己吞錯)。

        回傳值(2026-11-06,T3#1):鏡射成功 → event_log 的全域 id(信封
        的 durable_seq);非里程碑 / 去重略過 / 失敗 → None。
        """
        sink = MILESTONE_SINK
        sid = getattr(self, "media_session_id", "") or ""
        if sink is None or not sid:
            return None
        # 歷史 seed 期間不落持久鏡射(ops #125 第二波)—— 理由見 __init__
        # 的 suppress_milestones 註解。記憶體 ring/卡片庫照常。
        if self.suppress_milestones:
            return None

        def _ext(local: str) -> str:
            """里程碑的 external_id **一律掛上 session**。

            event_log 的 `external_id` 是**全域** UNIQUE,但這裡鑄的 id
            (`turn:<turn_id>:<state>`、卡片內容雜湊)只在單一 session 內
            唯一 —— turn_id 來自客戶端的 cid、不同 session 撞名是常態,
            同樣內容的卡片更是。撞到的那一筆會被 INSERT OR IGNORE **靜默
            吞掉**:該 session 的持久脊椎少一節,重啟後的補洞就少一張卡/
            少一次 turn,而且沒有任何痕跡(2026-11-30 查出,症狀先出現在
            跨檔測試:兩個 session 都用 turn_id="t1" 時第二個永遠補不回)。
            前綴後跨 session 不再互吃;同一 session 內的重放冪等不變。
            """
            return f"{sid}|{local}"
        if etype == "card.upsert":
            card = (data or {}).get("card") or {}
            if not card.get("final"):
                return None
            body = card.get("body") or {}
            basis = f"{card.get('id')}|{body.get('text') or body.get('fallback_text') or ''}"
            ext = _ext("card:" + hashlib.sha1(
                basis.encode("utf-8", "replace")).hexdigest()[:20])
            return sink(sid, "card.milestone", {"card": card}, ext) or None
        if etype == "session.status":
            return sink(sid, "session.status", data, None) or None
        if etype == "turn":
            tid = (data or {}).get("turn_id") or ""
            st = (data or {}).get("state") or ""
            return sink(sid, "turn", data,
                        _ext(f"turn:{tid}:{st}") if tid else None) or None
        return None

    def attach_waker(self) -> "asyncio.Event":
        """SSE 訂閱者註冊喚醒器;斷線務必 detach_waker(不然洩漏)。"""
        w = asyncio.Event()
        self._wakers.add(w)
        return w

    def detach_waker(self, w) -> None:
        self._wakers.discard(w)

    def upsert_card(self, card: dict) -> dict:
        # 旗標是 carddigest 內部用的,落地/發事件前一律摘掉,不外流給 app。
        ts_defaulted = _take_ts_default(card)
        prev = self.cards.get(card["id"])
        if prev:
            # 重放同一事件 → rev 遞增，app 以最高 rev 原位替換。
            card = dict(card)
            card["rev"] = max(card.get("rev", 1), prev.get("rev", 1) + 1)
            # ts 政策:同一則訊息的 started→delta→completed 會反覆 upsert,而新卡
            # 多半沒帶 ts(=make_card 蓋成 now)。原本直接採新卡的 ts,於是每次重發
            # 都把歷史時間拉到「現在」;卡片又是照 ts 排序的,順序也跟著錯。
            #   1. 補的 now(TS_DEFAULT_KEY)完全沒有權威性 → 一律沿用既有時間。
            #   2. 呼叫端明確給的權威時間才納入比較,且只能往前不能往後(min):
            #      reseed 撈到的正確歷史時間可以把先前寫錯的 now 修回去,但
            #      turn 級內插算出來的「較晚」時間不該把既有的正確時間往後推。
            # 註:區分 1/2 正是加 TS_DEFAULT_KEY 的原因 —— 舊版分不出來只好一律
            # min(),而「一律 min()」跟 _same_card 的 abs() 判準會互相打架成
            # livelock(reseed 判 changed → min 夾回 → 再判 changed …)。
            prev_ts, new_ts = prev.get("ts"), card.get("ts")
            if isinstance(prev_ts, (int, float)):
                if ts_defaulted:
                    card["ts"] = prev_ts
                elif isinstance(new_ts, (int, float)):
                    card["ts"] = min(prev_ts, new_ts)
        else:
            self.order.append(card["id"])
            if not self.chronological and len(self.order) > self.cards_max:
                drop = self.order[:len(self.order) - self.cards_max]
                del self.order[:len(self.order) - self.cards_max]
                for cid in drop:
                    self.cards.pop(cid, None)
                    self.card_seq.pop(cid, None)
        self.cards[card["id"]] = card
        if self.chronological:
            # A request-time reseed may discover an older turn after live cards
            # are already present. Arrival order would put that history at the
            # tail, making the app jump backwards; stable sorting preserves the
            # arrival order for cards with the same timestamp.
            self.order.sort(key=lambda cid: (
                self.cards.get(cid, {}).get("ts")
                if isinstance(self.cards.get(cid, {}).get("ts"), (int, float))
                else float("inf"),
            ))
            if len(self.order) > self.cards_max:
                drop = self.order[:len(self.order) - self.cards_max]
                del self.order[:len(self.order) - self.cards_max]
                for cid in drop:
                    self.cards.pop(cid, None)
                    self.card_seq.pop(cid, None)
        ev = self._push("card.upsert", {"card": card})
        self.card_seq[card["id"]] = ev["seq"]
        return ev

    def set_status(self, status: dict):
        """有變才發事件（status 巡邏是輪詢，不能每 tick 都灌 ring）。"""
        if status != self.status:
            self.status = status
            return self._push("session.status", status)
        return None

    def push_turn(self, state: str, turn_id: str = "", *, outcome: str = "") -> dict:
        data = {"state": state, "turn_id": turn_id}
        if outcome:
            data["outcome"] = outcome
        return self._push("turn", data)

    def since(self, since_seq: int):
        """since_seq 之後的事件；洞（已被 ring 擠掉）或 client 領先（bridge
        重啟過）→ None，呼叫端回 410。"""
        if since_seq > self.seq:
            return None
        if self.events and since_seq + 1 < self.events[0]["seq"]:
            return None
        if not self.events and since_seq < self.seq:
            return None
        return [e for e in self.events if e["seq"] > since_seq]

    # 「對話卡」= 使用者訊息 / 散文回覆 / 審批卡 —— 使用者進場要看的脈絡。
    # 工具輸出、思考摘要等步驟卡在 console/app 都會被收束成一行「執行步驟·N」,
    # 讓它們吃掉快照額度 = 真對話被排擠(工單 #79 機主實錘:24 張卡 19 張是
    # 步驟,脈絡只剩 5 則)。kind 集合對齊 console 的 PROSE_KINDS(app.js)。
    _PROSE_KINDS = ("text", "markdown", "approval")

    def _prose_card(self, cid: str) -> bool:
        c = self.cards.get(cid) or {}
        return (c.get("role") == "user"
                or (c.get("kind") or "text") in self._PROSE_KINDS)

    def snapshot(self, limit: int = 100, before_seq: int | None = None, *,
                 before_id: str | None = None, paged: bool = False,
                 prose_limit: int | None = None) -> dict:
        """快照 = 卡片 + **當前狀態** + 游標。

        `status` 是 2026-08-14 補的契約(見 `set_status` 的長註解)。舊版快照只帶
        cards/latest_seq,而 client 收到快照後會把 SSE 續傳游標推到 `latest_seq`
        —— 那顆是**全域**事件計數,必然涵蓋 client 從沒套用過的 `session.status`
        /`turn` 事件。於是「回合結束」的狀態事件被游標跳過,SSE 補送時又被 client
        當重複丟掉,而 `set_status` 是邊緣觸發、永遠不會再送第二次 → 會話就永遠
        卡在「執行中」。快照既然已是卡片的權威來源,狀態也一併給,才能讓
        client 每次冷載/輪詢都無條件對帳回真值。
        """
        ids = self.order
        if before_id is not None:
            # Revisions advance card_seq even for old cards. Page by position,
            # never by the latest revision's SSE sequence.
            ids = ids[:ids.index(before_id)]
        if before_seq is not None:
            ids = [i for i in ids if self.card_seq.get(i, 0) < before_seq]
        if prose_limit:
            # 工單 #79:額度只數對話卡,步驟卡附帶白送;`limit` 退居總卡
            # 硬上限(防一條塞幾百張工具卡把回應撐爆)。從尾往前收,收滿
            # prose_limit 則對話(或撞到硬上限)為止。
            take = prose = 0
            for cid in reversed(ids):
                take += 1
                if self._prose_card(cid):
                    prose += 1
                    if prose >= prose_limit:
                        break
                if take >= max(1, limit):
                    break
            more = len(ids) > take
            ids = ids[-take:] if take else []
        else:
            more = len(ids) > max(1, limit)
            ids = ids[-max(1, limit):]
        return {**({"older_cursor": ids[0] if more else None} if paged else {}),
                "cards": [{**self.cards[i], "seq": self.card_seq.get(i)}
                          for i in ids if i in self.cards],
                "latest_seq": self.seq,
                # C2(2026-11-16):hasMore 升格為一等欄位(之前算了卻只在
                # paged 模式以 older_cursor 間接表達)。additive,舊 client 不讀。
                "has_more": more,
                "status": dict(self.status or {})}

    # ── C2(2026-11-16,grok steal #4):歷史拉取 — 負 offset 取尾 + 回合切片 ──

    def turn_slices(self) -> list:
        """order 裡的卡片按「使用者回合」切片 → list[list[card_id]]。

        邊界 = role=="user" 的卡開新片(照 grok session_updates 的
        turnIndex:以使用者 prompt 為回合錨點);歷史被裁掉後開頭的
        無主卡(第一張 user 卡之前)自成第 0 片 —— 裁切是事實,不假裝
        它們屬於某個看不見的回合。
        """
        slices, cur = [], []
        for cid in self.order:
            if (self.cards.get(cid) or {}).get("role") == "user" and cur:
                slices.append(cur)
                cur = []
            cur.append(cid)
        if cur:
            slices.append(cur)
        return slices

    def page(self, limit: int = 100, offset: int | None = None,
             turn_index: int | None = None) -> dict:
        """位置視窗(offset,**負值取尾**)或回合切片(turn_index,負值
        從最新回合倒數)。治「進場閃舊訊息」:client 要的是「最後一回合/
        最後 N 張」,而不是冷載整包再自己丟掉前面。

        turn_index 超出保留範圍 → IndexError(呼叫端回 409:卡片庫只保留
        最近 cards_max 張,更早的回合 bridge 已經沒有)。
        """
        limit = max(1, limit)
        base = {"latest_seq": self.seq, "status": dict(self.status or {})}
        if turn_index is not None:
            slices = self.turn_slices()
            n = len(slices)
            idx = turn_index if turn_index >= 0 else n + turn_index
            if not 0 <= idx < n:
                raise IndexError(f"turn_index {turn_index} out of range (turns={n})")
            ids = slices[idx]
            trimmed = len(ids) > limit
            ids = ids[-limit:]
            return {**base,
                    "cards": [{**self.cards[i], "seq": self.card_seq.get(i)}
                              for i in ids if i in self.cards],
                    "turn_index": idx, "turn_count": n,
                    "has_more": idx > 0 or trimmed}
        ids = self.order
        total = len(ids)
        off = int(offset or 0)
        start = max(0, total + off) if off < 0 else min(off, total)
        window = ids[start:start + limit]
        return {**base,
                "cards": [{**self.cards[i], "seq": self.card_seq.get(i)}
                          for i in window if i in self.cards],
                "window_start": start, "total_cards": total,
                "has_more": start > 0,                       # 往前還有歷史
                "has_more_after": start + limit < total}     # 往後還有(正向分頁)

    def ping(self) -> dict:
        """keepalive 信封 — 不進 ring、不佔 seq。durable_seq 恆為 null
        (ping 沒有對應的持久事件;欄位存在只為信封形狀一致)。"""
        return {"seq": self.seq, "ts": time.time(), "type": "ping", "data": {},
                "durable_seq": None}


# ───────────────── B3:studio-card 圍欄協定(persona 結構化輸出)──────────────
# persona/工具在回覆裡嵌 ```studio-card 圍欄 JSON(晨報表格、持倉 kv…),digest
# 抽成獨立結構化卡,原文位置換成 fallback_text——手機原生渲染表格,舊 client
# 看純文字,兩邊都不壞。這是 Hermes 拓撲下「persona 工具的正確呈現形態」。
#
# 圍欄格式:
#   ```studio-card
#   {"kind": "table", "title": "持倉", "columns": [...], "rows": [[...]],
#    "fallback_text": "..."}
#   ```
# kind ∈ {table, kv, text, markdown, choices, visual};fallback_text 缺了由
# digest 代生。visual 的 blocks 仍會經過 visual_envelope 正規化,不把 provider
# 私有欄位或未清理 HTML 直接交給 app。
# 壞 JSON / 不認得的 kind → 圍欄原文保留(不吞內容,fallback 鐵律)。

_SC_FENCE_RE = re.compile(r"```studio-card[ \t]*\n(.*?)\n?```", re.DOTALL)
# choices = 選擇閘道公版(docs/CHOICE_GATEWAY_CONTRACT.md):agent 吐一個
# ```studio-card {kind:"choices", options:[…]}``` → App 渲染成原生按鈕。
# body(含 options/rows)原樣過(extract 用 dict(payload)),不需另寫欄位。
_SC_KINDS = ("table", "kv", "text", "markdown", "choices", "visual")


def _studio_card_fallback(payload: dict) -> str:
    """缺 fallback_text 時的純文字代生。"""
    title = str(payload.get("title") or "").strip()
    kind = payload.get("kind")
    if kind == "table":
        lines = [title] if title else []
        cols = payload.get("columns") or []
        if cols:
            lines.append(" | ".join(str(c) for c in cols))
        rows = payload.get("rows") or []
        for r in rows[:12]:
            cells = r if isinstance(r, list) else [r]
            lines.append(" | ".join(str(x) for x in cells))
        if len(rows) > 12:
            lines.append(f"…共 {len(rows)} 列")
        return "\n".join(lines).strip() or "studio-card"
    if kind == "kv":
        items = payload.get("items")
        if isinstance(items, dict):
            pairs = list(items.items())
        elif isinstance(items, list):
            pairs = [(d.get("key"), d.get("value"))
                     for d in items if isinstance(d, dict)]
        else:
            pairs = []
        lines = ([title] if title else []) + \
            [f"{k}: {v}" for k, v in pairs[:20]]
        return "\n".join(lines).strip() or "studio-card"
    if kind == "choices":
        # 純文字降級(TG / 不認得 choices 的 client 照樣看得懂,= 契約的「文字備援」)。
        lines = [title] if title else []
        for o in payload.get("options") or []:
            if not isinstance(o, dict):
                continue
            label = str(o.get("label") or "").strip()
            if not label:
                continue
            url = str(o.get("url") or "").strip()
            send = str(o.get("send") or "").strip()
            if url:
                lines.append(f"- {label}:{url}")
            elif send:
                lines.append(f"- {label}(送「{send}」)")
            else:
                lines.append(f"- {label}")
        return "\n".join(lines).strip() or "studio-card"
    if kind == "visual":
        lines = [title] if title else []
        for block in payload.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "").strip().lower()
            if block_type in {"text", "markdown"} and block.get("text"):
                lines.append(str(block["text"]))
            elif block_type == "image":
                lines.append(f"🖼 {block.get('alt') or block.get('url') or '圖片'}")
            elif block_type in {"link", "file"}:
                lines.append(str(block.get("label") or block.get("filename")
                                 or block.get("url") or "連結"))
        return "\n".join(lines).strip() or "studio-card"
    text = str(payload.get("text") or "")
    return (f"{title}\n{text}" if title else text).strip() or "studio-card"


def extract_studio_cards(text: str) -> tuple:
    """text → (圍欄換成 fallback_text 的乾淨文字, 結構化卡 body 清單)。
    body 含 kind(呼叫端提出來當卡 kind)與 fallback_text(必附)。"""
    if not text or "```studio-card" not in text:
        return text, []
    bodies: list[dict] = []

    def _sub(m):
        try:
            payload = json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            return m.group(0)
        if not isinstance(payload, dict) or payload.get("kind") not in _SC_KINDS:
            return m.group(0)
        fb = str(payload.get("fallback_text") or "").strip() \
            or _studio_card_fallback(payload)
        body = dict(payload)
        body["fallback_text"] = fb
        bodies.append(body)
        return fb

    return _SC_FENCE_RE.sub(_sub, text), bodies


# ───────────────────────── S3:persona 事件 → 卡片 ───────────────────────────


class PersonaDigest(ApprovalCardMixin):
    """S3:一個 persona 的卡片 digest。三個來源,一個卡片庫:

    - seed:canonical messages(mid 穩定 → 卡 id,重放同 id)。
    - live turn:bridge 發起的 persona 回合(POST /app/v1/messages 的
      run_turn 掛鉤)——delta 累積同一張卡 rev 遞增(真串流),status 人話
      label 原樣透傳,turn begin/end。
    - canonical follower:寫入版本喚醒後補掃(其他路徑寫入的訊息;
      known_mids 去重,live turn 已出過卡的 reply 不會再出一張)。

    限制(v0,與 v1 messages/events 相同):只看 bridge canonical 寫入;
    TG 端直跑的 persona 回合要等該輪訊息落 canonical 才會出卡。

    A3:approval 卡走 `ApprovalCardMixin`(hermes create 流程掛鉤,見
    bridge._hp_cards_feed_approval);`self.prompt` 兼作「有 pending
    待審」旗標,`_status()` 沿用 CC/codex 同款「有 prompt → 等待核准」
    人話 label 優先序。
    """
    _appr_prefix = "card-hp-appr-"
    _appr_source = "hermes"
    _appr_default_title = "需要核准"
    _card_prefix = "card-hp-"          # 卡 id 前綴;子類(GeminiDigest)覆寫

    def __init__(self):
        self.store = SessionCardStore()
        self.known_mids: set = set()
        self.turn_text: dict[str, str] = {}   # 進行中 turn cid → 累積文字
        self.busy = False
        self.prompt = None                    # pending approval title(A3)
        self.usage_limit: dict | None = None  # 限額錯誤分類(turn_begin 清)
        self.seeded = False

    def _status(self, label: str = ""):
        self.store.set_status(apply_usage_limited({
            "busy": self.busy, "mode": None, "prompt": self.prompt,
            "phase": "run" if self.busy else "idle",
            "label": label or ("等待核准" if self.prompt else
                               ("回覆中" if self.busy else "待命")),
        }, getattr(self, "usage_limit", None)))

    def _emit_studio_cards(self, base_cid: str, bodies: list, ts=None):
        """B3:抽出的 studio-card bodies → 結構化卡(id 錨在母卡上,重放穩定)。"""
        for i, body in enumerate(bodies):
            body = dict(body)
            kind = body.pop("kind")
            if kind == "visual":
                # TerminalCardKind remains v2-compatible; visual is an
                # additive body capability on a normal markdown card.
                blocks = body.pop("blocks", None)
                body["visual"] = {
                    "version": body.pop("version", 1),
                    "blocks": blocks,
                    "fallback_text": body.get("fallback_text") or "",
                }
                kind = "markdown"
            self.store.upsert_card(make_card(f"{base_cid}-sc{i}", self.store.turn_id,
                                             "assistant", kind, body, ts=ts))

    def message_card(self, m: dict):
        """canonical message dict(_canon_messages 形狀)→ 卡;known 去重。
        assistant 內文先過 B3 studio-card 抽取(圍欄→結構化卡+fallback 文字)。"""
        mid = str(m.get("id") or "")
        if not mid or mid in self.known_mids:
            return
        self.known_mids.add(mid)
        text = m.get("content") or ""
        atts = [a for a in (m.get("attachments") or []) if isinstance(a, dict)]
        if not text and not atts:
            return
        role = "user" if m.get("role") == "user" else "assistant"
        kind = "text" if role == "user" else "markdown"
        sc_bodies = []
        if role == "assistant":
            text, sc_bodies = extract_studio_cards(text)
        fallback = text or "附件：" + "、".join(
            str(a.get("filename") or "檔案") for a in atts
        )
        body = {"text": text, "fallback_text": fallback}
        if atts:
            keep = {
                "kind", "filename", "mime", "path", "url", "media_id",
                "download_url", "source_url", "byte_size", "available",
            }
            body["attachments"] = [
                {key: value for key, value in a.items()
                 if key in keep and value is not None}
                for a in atts
            ]
        ts = _epoch(m.get("ts"))
        self.store.upsert_card(make_card(f"{self._card_prefix}{mid}", "", role, kind,
                                         body, ts=ts))
        self._emit_studio_cards(f"{self._card_prefix}{mid}", sc_bodies, ts=ts)

    def seed_messages(self, msgs: list):
        for m in msgs or []:
            self.message_card(m)

    # ── live turn 掛鉤(bridge 發起的回合)──

    def turn_begin(self, cid: str, label: str = ""):
        self.busy = True
        self.usage_limit = None   # 新回合開得起來 = 限額已解
        self.turn_text[cid] = ""
        self.store.turn_id = f"turn-{cid}"
        self.store.push_turn("begin", self.store.turn_id)
        self._status(label or "已送達 Hermes，等待回覆。")

    def turn_delta(self, cid: str, delta: str):
        if not delta:
            return
        text = self.turn_text.get(cid, "") + delta
        self.turn_text[cid] = text
        self.store.upsert_card(make_card(
            f"{self._card_prefix}turn-{cid}", f"turn-{cid}", "assistant", "markdown",
            {"text": text, "fallback_text": text}, final=False))
        self._status("回覆中")

    def turn_status(self, label: str):
        if label:
            self._status(label)

    def turn_end(self, cid: str, full_text: str, reply_mid: str = "",
                 error: str = ""):
        """回合收尾:同卡 final=True 全文覆蓋;reply 的 canonical mid 註記
        known,follower 補掃時不會再出第二張。"""
        self.turn_text.pop(cid, None)
        self.busy = bool(self.turn_text)
        if reply_mid:
            self.known_mids.add(str(reply_mid))
        if full_text:
            clean, sc_bodies = extract_studio_cards(full_text)
            self.store.upsert_card(make_card(
                f"{self._card_prefix}turn-{cid}", f"turn-{cid}", "assistant",
                "markdown", {"text": clean, "fallback_text": clean}))
            self._emit_studio_cards(f"{self._card_prefix}turn-{cid}", sc_bodies)
        if error:
            body, ul_meta = error_card_body(str(error))
            if ul_meta:
                self.usage_limit = ul_meta
            self.store.upsert_card(make_card(
                f"{self._card_prefix}turn-{cid}-err", f"turn-{cid}", "system", "text",
                body))
        self.store.push_turn("end", f"turn-{cid}", outcome="error" if error else "done")
        if self.store.turn_id == f"turn-{cid}":
            self.store.turn_id = ""
        self._status()


class GeminiDigest(PersonaDigest):
    """S5:Gemini(ACP)session 的卡片 digest。

    卡形與 PersonaDigest 完全同款(chat + 逐字 turn 卡 + approval mixin),
    只有 id 前綴與 approval 來源不同:
    - seed:gemini_provider.transcript_read 的訊息(mid 穩定 → 卡 id)。
    - live:bridge 把 ACP session/update 的 agent_message_chunk 餵進
      turn_delta,turn 結束(session/prompt 回來)呼叫 turn_end。
    - approval:session/request_permission → feed_approval(來源 "gemini")。
    """
    _appr_prefix = "card-gm-appr-"
    _appr_source = "gemini"
    _card_prefix = "card-gm-"


class GrokDigest(PersonaDigest):
    """S6:Grok Build(純 ACP)session 的卡片 digest。

    與 GeminiDigest 同構(ACP 的 session/update 形狀兩家一致 —— grok 是
    標準 ACP agent,這正是它接入成本低的原因):
    - seed:grok_sdk.transcript_read 的訊息(mid 穩定 → 卡 id)。
    - live:bridge 把 agent_message_chunk 餵進 turn_delta,
      session/prompt 回來時 turn_end。
    - approval:session/request_permission → handle_approval(來源 "grok")。
    """
    _appr_prefix = "card-gk-appr-"
    _appr_source = "grok"
    _card_prefix = "card-gk-"


class OpenCodeDigest(PersonaDigest):
    """S7:OpenCode(純 ACP)session 的卡片 digest。

    與 GrokDigest/GeminiDigest 同構 —— 2026-11-16 實測 opencode 1.19.5 的
    session/update 幀與 grok 完全同形(agent_message_chunk /
    agent_thought_chunk / tool_call / tool_call_update),這正是第三家 ACP
    provider 接入成本最低的原因:
    - seed:opencode_sdk.transcript_read 的訊息(mid 穩定 → 卡 id)。
    - live:bridge 把 agent_message_chunk 餵進 turn_delta,
      session/prompt 回來時 turn_end。
    - approval:session/request_permission → handle_approval(來源 "opencode")。
    """
    _appr_prefix = "card-oce-appr-"
    _appr_source = "opencode"
    _card_prefix = "card-oce-"


class MuseDigest(PersonaDigest):
    """S8:Muse(MSP,非 ACP)session 的卡片 digest。

    卡形與 PersonaDigest 完全同款;差異在**餵進來的方言**:muse_sdk 把 MSP
    通知(item/delta、item/*、turn/*)正規化成 muse 自己的 update 詞彙
    (turn_delta / turn_thought / turn_status / turn_terminal /
    approval_resolved / user_input / user_input_settled),bridge 的
    `_mu_on_update` 再對映到這裡的 turn_delta/turn_status —— 不偽造 ACP
    sessionUpdate 幀(spec §2.6:one honest dialect)。
    - seed:muse_sdk.transcript_read 的訊息(mid 穩定 → 卡 id)。
    - live:turn_delta 累積同一張卡,session/prompt 門面回來時 turn_end。
    - approval:MSP approval/request(durable,openclaw 模式)→
      handle_approval(來源 "muse");決議/他端決議走 resolve_approval。
    """
    _appr_prefix = "card-mu-appr-"
    _appr_source = "muse"
    _card_prefix = "card-mu-"


# ───────────────────────── S4:openclaw gateway 事件 → 卡片 ───────────────────
# 契約依據 docs/OPENCLAW_PROVIDER_SPEC.md(§2/§3)。兩個來源,一個卡片庫:
# - seed:chat.history messages(__openclaw.id 穩定 → 卡 id,重放同 id)。
# - live:gateway 廣播事件 —— `chat`(delta/final/error,正文權威)+
#   `agent`(lifecycle → turn/status;tool → tool_call 卡;assistant 流與
#   chat delta 是同一份正文,刻意不雙出)。


def _oc_msg_text(content) -> str:
    """chat.history / chat 事件的 message.content(str 或 blocks)→ 純文字。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                parts.append(b["text"])
        return "\n".join(parts)
    return ""


_OC_BLOCK_ICON = {"image": "🖼️", "audio": "🎧", "video": "🎬",
                  "document": "📄", "file": "📎"}


# 「哪些 block 算附件」用**白名單**判定,不是「非 text 就是附件」——
# 後者會把 `thinking` / `redacted_thinking` / `tool_use` / `tool_result`
# 全變成假附件,卡片上冒出「📎 thinking」這種東西。未知型別只有在帶了
# 媒體線索(source / mime / 檔名 / url / omitted)時才收,兼顧未來新型別。
_OC_MEDIA_BLOCK_TYPES = {"image", "audio", "video", "document", "file",
                         "attachment", "media", "input_image", "input_audio",
                         "input_file"}
_OC_NON_MEDIA_BLOCK_TYPES = {"text", "thinking", "redacted_thinking",
                             "reasoning", "tool_use", "tool_result",
                             "server_tool_use", "web_search_tool_result",
                             "mcp_tool_use", "mcp_tool_result",
                             "citation", "citations"}


def _oc_msg_nontext(content) -> list[dict]:
    """message.content 裡的**媒體** block → 附件摘要列。

    `_oc_msg_text` 只留 text,其餘全丟 —— 純圖片訊息因此在 `message_card`
    的 `if not text: return` 整則消失。這裡把它們撈出來當附件摘要,讓卡片
    至少帶得出 fallback_text,不再憑空不見。
    """
    out = []
    if not isinstance(content, list):
        return out
    for b in content:
        if not isinstance(b, dict):
            continue
        btype = str(b.get("type") or "")
        if not btype or btype in _OC_NON_MEDIA_BLOCK_TYPES:
            continue
        src = b.get("source") if isinstance(b.get("source"), dict) else {}
        if btype not in _OC_MEDIA_BLOCK_TYPES:
            has_hint = bool(src or b.get("mimeType") or b.get("mediaType")
                            or b.get("contentType") or b.get("fileName")
                            or b.get("filename") or b.get("url")
                            or b.get("omitted"))
            if not has_hint:
                continue
        row = {"kind": btype}
        mime = (b.get("mimeType") or b.get("mediaType") or b.get("contentType")
                or src.get("media_type") or src.get("mediaType"))
        if mime:
            row["mime"] = str(mime)
        name = (b.get("fileName") or b.get("filename") or b.get("name")
                or b.get("path") or b.get("url") or src.get("path"))
        if name:
            row["filename"] = str(name)
        # chat.history / chat 事件會把 image/audio 的 base64 剝掉,只留
        # {omitted:true, bytes:N}(靶機 session-transcript-path 實證)。
        size = (b.get("size") or b.get("sizeBytes") or b.get("bytes")
                or src.get("bytes"))
        if isinstance(size, (int, float)):
            row["size"] = int(size)
        if b.get("omitted") or src.get("omitted"):
            row["omitted"] = True
        out.append(row)
    return out


_OC_TOOL_ERROR_STATUS = {"failed", "error", "cancelled", "canceled",
                         "aborted", "incomplete", "timeout"}


def _oc_status_is_error(status) -> bool:
    return isinstance(status, str) and status.strip().lower() in _OC_TOOL_ERROR_STATUS


def _oc_tool_result_text(result) -> str:
    """`agent` tool result 的 `result`(形狀不保證)→ 可讀文字。

    gateway 的 `sanitizeToolResult` 會把 image block 的 base64 剝掉,所以
    這裡拿到的一定是可安全字串化的東西;未知形狀退 JSON,絕不整個丟掉。
    """
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, list):
        text = _oc_msg_text(result).strip()
        return text or _att_fallback_text(_oc_msg_nontext(result))
    if isinstance(result, dict):
        for k in ("text", "output", "stdout", "message", "summary", "content"):
            v = result.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list):
                text = _oc_msg_text(v).strip()
                if text:
                    return text
        try:
            return json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(result)
    return str(result)


def _att_fallback_text(atts: list) -> str:
    """附件摘要 → 一行人話 fallback(卡片沒正文時的唯一可讀內容)。"""
    if not atts:
        return ""
    bits = []
    for a in atts:
        kind = str(a.get("kind") or "")
        mime = str(a.get("mime") or "")
        icon = _OC_BLOCK_ICON.get(kind) or (
            "🖼️" if mime.startswith("image/") else "📎")
        label = str(a.get("filename") or "") or kind or mime or "附件"
        bits.append(f"{icon} {label}")
    return " ".join(bits)


def _oc_ts(ms) -> float | None:
    """OpenClaw timestamp 是 epoch 毫秒;解不動回 None(make_card 用當下)。"""
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return None
    return v / 1000.0 if v > 1e11 else v


class OpenClawDigest(ApprovalCardMixin):
    """S4:一個 openclaw session(sessionKey)的卡片 digest。

    - 正文權威 = `chat` 事件:delta 帶累積 message(缺了才用 deltaText 自累),
      同 runId upsert 同一張卡 rev 遞增;final 全文覆蓋收尾;error/aborted
      出 ⚠️ 系統卡。
    - `agent` lifecycle 驅動 turn begin/end 與人話 label;`agent` tool 流出
      tool_call 卡(靶機未觸發過,防禦性解析,未知形狀全落 fallback_text)。
    - heartbeat 回合(isHeartbeat)卡片照出(可回看),推播由 bridge 側濾。
    - 無 canonical follower:openclaw 歷史只在 seed/重連重 seed 時讀,
      live 事件靠 gateway 廣播(SPEC §6-4)。
    """
    _appr_prefix = "card-oc-appr-"
    _appr_source = "openclaw"
    _appr_default_title = "OpenClaw 等待核准"

    def __init__(self):
        self.store = SessionCardStore()
        self.known_mids: set = set()
        self.run_text: dict[str, str] = {}   # runId → 累積正文
        self.busy = False
        self.active_run = ""                 # busy 的 run 對位(見 _handle_agent)
        self.ended_runs: dict = {}           # 已收尾 runId(有界,見 _mark_run_ended)
        self.prompt = None
        self.seeded = False

    # 已收尾 run 的記憶上限(只為擋遲送事件,不需長記憶)
    _ENDED_RUNS_MAX = 64

    def _mark_run_ended(self, run: str):
        """記下「這個 run 已經收尾」——gateway 會把同一 run 的事件遲送
        (lifecycle end 之後才到的 chat delta,實測),收尾後的遲送事件
        不得再把狀態拉回忙碌。以 dict 當有界 LRU。"""
        if not run:
            return
        self.ended_runs.pop(run, None)
        self.ended_runs[run] = True
        while len(self.ended_runs) > self._ENDED_RUNS_MAX:
            self.ended_runs.pop(next(iter(self.ended_runs)))

    def _run_ended(self, run: str) -> bool:
        return bool(run) and run in self.ended_runs

    def _status(self):
        self.store.set_status({
            "busy": self.busy, "mode": None, "prompt": self.prompt,
            "phase": "run" if self.busy else "idle",
            "label": cc_status_label(self.busy, self.prompt,
                                     self.store.last_tool, self.store.saw_output),
        })

    # ── seed(chat.history,舊→新)──

    def message_card(self, m: dict):
        oc = m.get("__openclaw") or {}
        if oc.get("kind"):          # compaction 等內部列,不出卡(SPEC §2)
            return
        role = m.get("role")
        if role not in ("user", "assistant"):
            return
        text = _oc_msg_text(m.get("content"))
        atts = _oc_msg_nontext(m.get("content"))
        if not text and not atts:
            return
        mid = str(oc.get("id") or "")
        if not mid:
            # 沒有穩定 id 的列(不該發生)→ 以 ts+role 合成,重放仍穩定
            mid = f"x{int(_oc_ts(m.get('timestamp')) or 0)}-{role}"
        if mid in self.known_mids:
            return
        self.known_mids.add(mid)
        kind = "text" if role == "user" else "markdown"
        body = {"text": text,
                "fallback_text": text or _att_fallback_text(atts)}
        if atts:
            body["attachments"] = atts
        self.store.upsert_card(make_card(
            f"card-oc-h-{mid}", "", role, kind, body,
            ts=_oc_ts(m.get("timestamp"))))

    def seed_messages(self, msgs: list):
        for m in msgs or []:
            self.message_card(m)

    # ── live 事件(bridge 的 OC 客戶端餵)──

    def user_card(self, text: str, mid: str, attachments: list | None = None):
        """bridge input 路由的即時 user 回顯卡(openclaw 無 canonical 寫入點,
        chat 事件也只帶 assistant 訊息 → app 送話由這裡出卡)。

        純附件(text 空、attachments 有)一樣要出卡 —— 不然使用者送出去的圖
        連在自己這邊都看不到。"""
        atts = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
        if (not text and not atts) or mid in self.known_mids:
            return
        self.known_mids.add(mid)
        body = {"text": text,
                "fallback_text": text or _att_fallback_text(atts)}
        if atts:
            body["attachments"] = atts
        self.store.upsert_card(make_card(
            f"card-oc-u-{mid}", self.store.turn_id, "user", "text", body))

    def handle(self, event: str, payload: dict):
        if not isinstance(payload, dict):
            return
        run = str(payload.get("runId") or "")
        if event == "chat":
            self._handle_chat(run, payload)
        elif event == "agent":
            self._handle_agent(run, payload)

    def _handle_chat(self, run: str, p: dict):
        state = p.get("state")
        msg = p.get("message") or {}
        text = _oc_msg_text(msg.get("content"))
        cid = f"card-oc-{run or 'run'}"
        if state == "delta":
            full = text or (self.run_text.get(run, "") + (p.get("deltaText") or ""))
            if not full:
                return
            self.run_text[run] = full
            # delta 還在流 = 一定忙(防禦:lifecycle start 沒到/被舊 run 的
            # end 誤清時,靠這裡自癒 —— 實測 gateway 會把舊 run 的 end 遲送)。
            # 但自癒同樣要 run 對位(比照 _handle_agent 的收尾守衛):已經收尾
            # 的 run,其遲送 delta 不得把 busy 從待命拉回「回覆中」——那會卡死
            # 到下一回合才解(實測 seq:turn end → idle → final → 遲送 delta →
            # 永久回覆中)。未知/新 run 仍照舊自癒。
            if not self._run_ended(run):
                self.busy = True
                if run:
                    self.active_run = run
            self.store.saw_output = True
            self.store.last_tool = ""
            self.store.upsert_card(make_card(
                cid, self.store.turn_id, "assistant", "markdown",
                {"text": full, "fallback_text": full}, final=False))
            self._status()
        elif state == "final":
            full = text or self.run_text.pop(run, "")
            self.run_text.pop(run, None)
            if msg:
                # 「帶 message 的 final」才是回合定稿(裸 final 只是 ack,
                # SPEC §3)——定稿後這個 run 的遲送 delta 一律視為 stale。
                self._mark_run_ended(run)
            atts = _oc_msg_nontext(msg.get("content"))
            if full or atts:
                body = {"text": full,
                        "fallback_text": full or _att_fallback_text(atts)}
                if atts:
                    body["attachments"] = atts
                self.store.upsert_card(make_card(
                    cid, self.store.turn_id, "assistant", "markdown", body,
                    ts=_oc_ts(msg.get("timestamp"))))
        elif state in ("error", "aborted"):
            self.run_text.pop(run, None)
            self._mark_run_ended(run)
            if state == "aborted":
                # 中斷卡固定講「已中斷」:abort payload 常挾帶已產出的半截
                # 正文,那份文字主卡上已經有了,拿它當錯誤訊息會被讀成假錯誤
                # (實測「⚠️ 1\n2」)。只有真的錯誤訊息才蓋掉標籤。
                emsg = str(p.get("errorMessage") or "").strip() or "已中斷"
            else:
                emsg = str(p.get("errorMessage") or text or "OpenClaw 回合失敗")
            self.store.upsert_card(make_card(
                f"{cid}-err", self.store.turn_id, "system", "text",
                {"text": f"⚠️ {emsg}", "fallback_text": f"⚠️ {emsg}"}))
            self.busy = False
            self.active_run = ""
            # 回合被中斷/失敗時 gateway 不會補送 approval.resolved,
            # `self.prompt` 沒清就會永遠掛著「等待核准」—— 卡片其實已經沒了,
            # 使用者卻看到一個不會消失的待審標籤(比照 CodexThreadDigest
            # 在 turn/completed 清 prompt)。
            self.prompt = None
            self._status()

    def _handle_agent(self, run: str, p: dict):
        stream = p.get("stream")
        data = p.get("data") or {}
        if stream == "lifecycle":
            ph = data.get("phase")
            if ph == "start":
                self.busy = True
                self.active_run = run
                self.ended_runs.pop(run, None)   # 防禦:runId 若被重用
                self.store.turn_id = f"turn-{run or 'oc'}"
                self.store.saw_output = False
                self.store.last_tool = ""
                self.store.push_turn("begin", self.store.turn_id)
                self._status()
            elif ph in ("end", "error"):
                # run 對位:舊 run 的 end 可能在新 run start 之後才到
                # (abort 收尾遲送,實測),不能清掉新 run 的 busy。
                # 但不論是不是當前 run,這個 run 確實收尾了 → 先記帳,
                # 讓它之後的遲送 delta 不會復活 busy。
                self._mark_run_ended(run)
                if run and self.active_run and run != self.active_run:
                    return
                if ph == "error" and data.get("error"):
                    emsg = str(data["error"])
                    self.store.upsert_card(make_card(
                        f"card-oc-{run or 'run'}-lcerr", self.store.turn_id,
                        "system", "text",
                        {"text": f"⚠️ {emsg}", "fallback_text": f"⚠️ {emsg}"}))
                self.busy = False
                self.active_run = ""
                self.prompt = None          # 同上:run 收尾 → 待審標籤不能殘留
                self.store.push_turn("end", self.store.turn_id)
                self.store.turn_id = ""
                self.store.last_tool = ""
                self._status()
            # finishing / fallback_step:中間態,不出卡不收 turn
        elif stream == "tool":
            self._handle_tool(run, data)
        # assistant 流:與 chat delta 同一份正文,刻意不雙出(見類 docstring)

    def _handle_tool(self, run: str, data: dict):
        """`agent` 事件 stream=tool。

        gateway 的 phase 是 `start | update | result`(2026-08-11 讀靶機 dist
        `selection-*.js` 實證,**沒有 end**)。之前不分 phase 一律出 tool_call
        卡 → result 事件變成第二張沒有 args 的 tool_call 卡,而工具「回了什麼」
        永遠看不到。現在 start/update 上 tool_call、result 另出 tool_result。
        """
        phase = str(data.get("phase") or "")
        name = str(data.get("name") or data.get("tool") or
                   data.get("toolName") or "tool")
        tid = str(data.get("toolCallId") or data.get("itemId") or
                  data.get("id") or f"{self.store.seq}")
        cid = f"card-oc-{run or 'run'}-t{tid}"
        if phase == "result":
            is_err = bool(data.get("isError")) or \
                _oc_status_is_error(data.get("status"))
            text = _oc_tool_result_text(data.get("result"))
            if not text:
                text = str(data.get("toolErrorSummary") or data.get("meta") or "")
            if not text:
                text = "(工具無輸出)" if not is_err else "(工具失敗,無訊息)"
            short = cjk_text.clip(text, _TOOL_RESULT_MAX, suffix="\n…(截斷)")
            mark = "⚠️ " if is_err else ""
            self.store.upsert_card(make_card(
                f"{cid}-r", self.store.turn_id, "assistant", "tool_result",
                {"text": short, "tool": name, "is_error": is_err,
                 "fallback_text": f"↳ {mark}{name}\n"
                                  + cjk_text.clip(short, 1000, suffix="")}))
            self.store.saw_output = True
            self.store.last_tool = ""
            self._status()
            return
        args = data.get("args") or data.get("input") or {}
        summary = ""
        if isinstance(args, dict):
            summary = next((str(v) for v in args.values()
                            if isinstance(v, (str, int))), "")
        elif isinstance(args, str):
            summary = args
        if not summary and phase == "update":
            summary = _oc_tool_result_text(data.get("partialResult"))
        summary = summary.splitlines()[0][:_CMD_MAX] if summary else ""
        self.store.last_tool = name
        fb = f"› 🔧 {name}" + (f" `{summary}`" if summary else "")
        self.store.upsert_card(make_card(
            cid, self.store.turn_id, "assistant", "tool_call",
            {"tool": name, "summary": summary, "fallback_text": fb}))
        self._status()
