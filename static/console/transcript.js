// Agent trace markup is data, never HTML. Keep fenced examples in the reply.
function replySegments(text) {
  const parts = [];
  const tags = /(?:^|\n)[ \t]{0,3}(\x60{3,}|~{3,})[^\n]*|<(\/?)(details|think)\b[^>]*>/gi;
  let start = 0, inner = 0, depth = 0, type = "", fence = "";
  function fold(end) {
    const content = text.slice(inner, end);
    const heading = type === "details" && /^\s*<summary\b[^>]*>([\s\S]*?)<\/summary>/i.exec(content);
    parts.push({ label: heading ? heading[1].trim() || "執行步驟" : type === "think" ? "思考摘要" : "執行步驟",
      text: (heading ? content.slice(heading[0].length) : content).trim() });
  }
  for (const m of text.matchAll(tags)) {
    if (m[1]) {
      if (!fence) fence = m[1];
      else if (m[1][0] === fence[0] && m[1].length >= fence.length &&
               m[0].trim() === m[1]) fence = "";
      continue;
    }
    if (fence) continue;
    const tag = m[3].toLowerCase();
    if (!depth && !m[2]) {
      // An inline code example mentioning <details> isn't an execution trace.
      if (tag === "details" && !/^\s*<summary\b/i.test(text.slice(m.index + m[0].length, m.index + m[0].length + 128))) continue;
      parts.push({ text: text.slice(start, m.index) });
      type = tag; depth = 1; inner = m.index + m[0].length;
    } else if (depth && tag === type) {
      if (!m[2]) depth++;
      else if (--depth === 0) { fold(m.index); start = m.index + m[0].length; }
    }
  }
  if (depth) fold(text.length);
  else parts.push({ text: text.slice(start) });
  return parts.filter(p => p.label || p.text.trim());
}

// CC 把多行輸入(bridge 走 tmux bracketed paste)一律包成 <pasted_content id=…>
// —— 那是 Claude Code 的貼上管線,不是使用者打的字。顯示端拆掉包裝(含嵌套
// 轉義形 <\pasted_content / <\/pasted_content),只留內容;copy/reply 拿到的
// 也是拆過的乾淨文字(cardText 不動,這裡是唯一消費點之前的過濾)。
function stripPasteWrap(text) {
  if (!/<\\?\/?pasted_content\b/.test(text)) return text;
  return text.replace(/<\\?\/?pasted_content\b[^>]*>/g, "")
    .replace(/\n{3,}/g, "\n\n").trim();
}

// 對齊手機版 StudioReply.splitLeadingQuote:開頭連續 "> " 行=引文,之後要嘛
// 整則結束,要嘛必須隔空行再接正文;格式不符原文返還,絕不誤拆正文開頭
// 恰好帶 ">" 的訊息。
function splitLeadingQuote(text) {
  const lines = text.split("\n");
  if (!lines[0] || !lines[0].startsWith(">")) return { quote: null, body: text };
  const q = [];
  let i = 0;
  while (i < lines.length && lines[i].startsWith(">")) {
    let l = lines[i].slice(1);
    if (l.startsWith(" ")) l = l.slice(1);
    q.push(l); i++;
  }
  if (i < lines.length) {
    if (lines[i].trim() !== "") return { quote: null, body: text };
    while (i < lines.length && lines[i].trim() === "") i++;
  }
  return { quote: q.join("\n"), body: lines.slice(i).join("\n") };
}

// 每則訊息泡下方的動作列(對齊手機版):時間戳常駐小字,動作鈕 hover 才現。
// 按鈕走 #cards 的事件代理(app.js wire()),這裡只畫靜態結構。
function messageActionsHtml(c) {
  return '<div class="msg-actions" data-card="' + esc(c.id) + '">' +
    '<span class="msg-time">' + esc(cardTime(c.ts)) + '</span>' +
    '<button type="button" class="msg-act" data-act="reply" title="引用這則回覆">回覆</button>' +
    '<button type="button" class="msg-act" data-act="copy" title="複製原始文字">複製</button>' +
    '<button type="button" class="msg-act" data-act="share" title="分享/複製全文">分享</button></div>';
}

// ── 卡片流裡的放行卡(kind === "approval")───────────────────────────────
//
// 2026-12-26 排查:bridge 的 approval 卡 **body 裡本來就帶著 options**
// (carddigest.handle_approval),手機版 `CardStreamView.swift` 的
// `case .approval` 會把它畫成按鈕;console 這邊卻沒有任何 approval 分支,
// 一路掉到 `cardBodyHtmlCached` → `cardText` → 只吐 `fallback_text`,
// 於是整張卡退化成一行「🔐 xxx 需要你的確認」,選項被靜默丟掉。
//
// 後果不是「少一個入口」而是「沒有入口」:console 唯一能按的地方是頂部那條
// `#approval` bar,而它讀的是 **另一條資料路**(`/app/v2/sessions` 的
// `meta.approval`)。那條路一斷(清單沒這列、provider 標 degraded、借用機的
// 能力守門把 approve 拿掉…),畫面上就只剩這張沒有按鈕的卡 —— 使用者看得到
// 「它在等我」,卻只能改用手機 App 點。
//
// 所以卡片要能自己成交:identity(approval_id)、選項、題號全在 body 裡,
// 不向清單借。按鈕走 #cards 的事件代理(app.js wire()),這裡只畫靜態結構。
const APPROVAL_CARD_DONE = {
  approved: "已允許", rejected: "已拒絕", denied: "已拒絕", answered: "已作答",
  acknowledged: "已知道了", expired: "已失效", cancelled: "已取消",
};
function approvalCardHtml(c) {
  const b = c.body || {};
  const aid = String(b.approval_id || c.id);
  const title = String(b.title || b.fallback_text || "等待你放行");
  const opts = (Array.isArray(b.options) ? b.options : []).filter(
    (o) => o && o.key !== undefined && o.key !== null && String(o.key) !== "");
  // 已決:resolve_approval 會把同一張卡 upsert 成 options:[] + resolved:<status>;
  // 別的端答掉時 `approval.resolved` 事件也會把 aid 記進 resolvedApprovals。
  const resolved = String(b.resolved || "");
  const done = !!resolved || resolvedApprovals.has(aid);
  const icon = APPROVAL_ICON[String(b.kind || "")] || "🔐";
  const progress = Number.isInteger(b.q_total) && b.q_total > 1
    ? (Number.isInteger(b.q_index) ? "第 " + (b.q_index + 1) + "/" + b.q_total + " 題"
                                   : "共 " + b.q_total + " 題")
    : "";
  const tag = done ? (APPROVAL_CARD_DONE[resolved] || "已處理") : progress;
  // 複選(CC 的 AskUserQuestion)不在這裡成交:它要「勾好整組再送」,
  // 送出走的是 `/ccsessions/{name}/answer`,語意與單鍵即送完全不同。
  // 盲接成單選會把使用者勾的其他項 toggle 掉(ap-check 那段註解記的就是
  // 這個教訓),所以這裡誠實地指路,不畫一顆會答錯的鍵。
  const multi = b.multiselect === true;
  const head = '<div class="ap-head"><span class="ap-icon">' + icon + "</span>" +
    '<span class="ap-title">' + esc(title) + "</span>" +
    (tag ? '<span class="ap-progress">' + esc(tag) + "</span>" : "") + "</div>";
  const detail = b.detail
    ? '<pre class="ap-detail">' + esc(String(b.detail)) + "</pre>" : "";
  if (done) return head + detail;
  if (!opts.length)
    return head + detail +
      '<p class="ap-hint">這項核准沒有附選項，請用上方待審核列或 App 作答</p>';
  if (multi)
    return head + detail +
      '<p class="ap-hint">這是複選題 —— 請用上方待審核列或 App 作答</p>';
  const qi = Number.isInteger(b.q_index) ? String(b.q_index) : "";
  // 送出中整排停用 —— 決定在途時 SSE 可能先推一次無關的 upsert 把卡重畫,
  // 沒有這個旗標,按鈕會在收據回來前自己復活,連點就是送出兩個決定。
  const busy = deciding.has(state.current) ? " disabled" : "";
  const buttons = opts.map((o) =>
    '<button type="button"' + busy + ' class="ap-btn ' + approvalStyleClass(String(o.style || "")) +
    '" data-approve-key="' + esc(String(o.key)) + '"' +
    (o.description ? ' title="' + esc(String(o.description)) + '"' : "") + ">" +
    esc(approvalOptionLabel({ key: String(o.key), label: String(o.label == null || o.label === "" ? o.key : o.label) })) +
    "</button>").join("");
  return head + detail +
    '<div class="ap-actions apc-actions" data-approval="' + esc(aid) +
    '" data-qindex="' + esc(qi) + '">' + buttons + "</div>";
}

// 一張步驟卡 → 語意圖示:讀=👁 改=✎ 跑=▸ 查網=🌐 思考=🧠 其他工具=🔧。
function stepIcon(c) {
  const k = String(c.kind || "");
  if (k === "thinking" || k === "reasoning" || k === "text") return "🧠";
  const b = c.body || {};
  const tool = String(b.tool || b.name || b.tool_name || "").toLowerCase();
  if (/web|fetch|http|browser|url|curl|google/.test(tool)) return "🌐";  // 先於 read:WebSearch 含 "search"
  if (/read|view|cat|grep|glob|\bls\b|find|search/.test(tool)) return "👁";
  if (/write|edit|apply|create|patch|update|mkdir|rm\b|mv\b/.test(tool)) return "✎";
  if (/bash|shell|run|exec|command|terminal|sh\b/.test(tool)) return "▸";
  return "🔧";
}

function renderTurnContent(turn, node) {
  const wasOpen = new Set(Array.from(node.querySelectorAll("details[open]"), d => d.dataset.key));
  const body = document.createDocumentFragment();
  function details(key, label, content) {
    const d = document.createElement("details"), summary = document.createElement("summary");
    d.dataset.key = key; d.className = "trace"; summary.textContent = label; d.append(summary);
    const fill = () => {
      if (!d.open || d.children.length > 1) return;
      const pre = document.createElement("pre"); pre.textContent = content(); d.append(pre);
    };
    d.addEventListener("toggle", fill);
    if (wasOpen.has(key)) { d.open = true; fill(); }
    body.append(d);
  }
  let steps = [];
  function flush() {
    if (!steps.length) return;
    const group = steps; steps = [];
    // 工具語意圖示(對齊手機/t3code):一眼看出這組步驟在讀/改/跑/查,不只是「N 步」。
    const icons = Array.from(new Set(group.map(stepIcon))).join(" ");
    details(group[0].id + ":steps", (icons ? icons + "  " : "") + "執行步驟 · " + group.length,
      () => group.map(c => cardText(c)).join("\n\n"));
  }
  function bubble(c, html, actions = true) {
    const div = document.createElement("div");
    div.className = "card " + turn.role + (PROSE_KINDS.has(c.kind || "text") ? "" : " mono") +
      (c.final === false ? " streaming" : "");
    div.dataset.card = c.id;
    div.innerHTML = '<div class="card-body">' + html + "</div>";
    body.append(div);
    if (actions) {
      const row = document.createElement("div");
      row.innerHTML = messageActionsHtml(c);
      row.firstElementChild.classList.add(turn.role === "user" ? "from-user" : "from-agent");
      body.append(row.firstElementChild);
    }
  }
  function approvalBubble(c) {
    const div = document.createElement("div");
    div.className = "card agent card-approval";
    div.dataset.card = c.id;
    div.innerHTML = approvalCardHtml(c);
    body.append(div);
  }
  for (const c of turn.cards) {
    const text = cardText(c);
    // 放行卡:自己一張,不走泡泡、不掛 回覆/複製/分享 尾列(那三顆對一張
    // 「要你決定」的卡沒有意義,而且會把按鈕擠到看起來像在討論)。
    if (c.kind === "approval") { flush(); approvalBubble(c); continue; }
    if (turn.role !== "user" && (["tool_call","tool_result","thinking","reasoning"].includes(c.kind) ||
        (c.kind === "text" && /^💭\s/u.test(text)))) { steps.push(c); continue; }
    flush();
    if (turn.role !== "user" && /<(?:details|think)\b/i.test(text)) {
      // 2026-12-26(#49):人格回覆常見形狀=視覺卡 + 思考 <details>,散文段為零。
      // 原本視覺泡 actions=false、動作列只掛「最後一個散文段」,於是整個回合
      // 連一顆 回覆/複製/分享 都沒有(機主實錘)。改成:動作列掛最後一個散文
      // 泡;一個散文段都沒有時,掛到視覺泡上(cardText 對視覺卡本來就會吐
      // fallback_text,三顆按鈕都有東西可拿)。
      const parts = replySegments(text);
      const lastProse = parts.reduce((acc, p, i) => (p.label ? acc : i), -1);
      const visual = visualReplyHtml(c);
      if (visual) bubble(c, visual, lastProse < 0);
      parts.forEach((p, i) => {
        if (p.label) details(c.id + ":" + i, p.label, () => p.text);
        else bubble(c, proseHtml(c, p.text.trim()), i === lastProse);
      });
    } else if (turn.role === "user") {
      // 手機版同款:引文渲染成泡泡上方小卡,不把 "> " 原文牆糊進泡泡;
      // pasted_content 包裝一律拆掉再顯示。
      const clean = stripPasteWrap(text);
      const sq = splitLeadingQuote(clean);
      if (sq.quote !== null || clean !== text) {
        bubble(c, (sq.quote !== null ? '<div class="user-quote">' + esc(sq.quote) + "</div>" : "") +
          proseHtml(c, sq.body) + attachmentsHtml(c));
      } else bubble(c, cardBodyHtmlCached(c));
    } else bubble(c, cardBodyHtmlCached(c));
  }
  flush();
  const meta = document.createElement("div"); meta.className = "turn-meta";
  meta.innerHTML = '<span class="turn-who">' + (turn.role === "user" ? "你" : "Agent") + '</span>';
  node.replaceChildren(meta, body);
}

// 串流尾塊快修(交付 3/5):delta 進來時,若回合裡只有「最後那顆散文泡」在長,
// 就地換它的 body,不整回合重建 —— 已完成的訊息(含 markdown 渲染結果)不重算。
function patchStreamingTail(turn, node) {
  const prev = node._cards;
  if (!prev || prev.length !== turn.cards.length) return false;
  for (let i = 0; i < prev.length - 1; i++) if (prev[i] !== turn.cards[i]) return false;
  const c = turn.cards[turn.cards.length - 1];
  if (turn.role === "user" || !PROSE_KINDS.has(c.kind || "text")) return false;
  const text = cardText(c);
  if (/<(?:details|think)\b/i.test(text) || /^💭\s/u.test(text)) return false;
  if ((c.body || {}).visual) return false;
  const cards = node.querySelectorAll('.card[data-card]');
  const el = cards[cards.length - 1];
  if (!el || el.dataset.card !== c.id || !el.firstElementChild) return false;
  el.className = "card " + turn.role + (c.final === false ? " streaming" : "");
  el.firstElementChild.innerHTML = cardBodyHtmlCached(c);
  const time = node.querySelector('.msg-actions[data-card="' + (window.CSS && CSS.escape ?
    CSS.escape(c.id) : c.id) + '"] .msg-time');
  if (time) time.textContent = cardTime(c.ts);
  return true;
}
