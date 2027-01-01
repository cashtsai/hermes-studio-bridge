// Pocket 桌面 Web 主控台(1-1)。純 vanilla JS,無 build。
// 控制路徑全部走 bridge 既有 v2 端點。見 SPEC_DESKTOP_CONSOLE_20261006。
"use strict";

const TOKEN_KEY = "pocket.console.token";
const LOGOUT_EVENT = "pocket.console.logout";
const RESUME_KEY = "pocket.console.personal-work";
let ownerFingerprint = "", firstList = true;
const $ = (id) => document.getElementById(id);

const state = {
  token: null,
  sessions: [],
  host: "", degraded: [], listHealth: "loading",
  current: null,      // 目前選的 session id
  cards: [],          // 目前 session 的卡片
  latestSeq: 0,
  stopStream: null,   // 當前 session SSE 的中止函式
  view: 0,            // A -> B -> A must invalidate the first A response too.
  listFilter: "all",  // 清單篩選:all / attn(需要我) / unread
  listQuery: "",      // 清單搜尋字串
};
const drafts = new Map();  // Page memory only, never persisted on a borrowed device.
// Only the newest preview/incoming message and monotonic read cursor per session.
// Keep these separate from list snapshots: an older HTTP response must not undo SSE.
const listActivity = new Map();
const previewSegmenter = typeof Intl.Segmenter === "function" ? new Intl.Segmenter(undefined, {granularity:"grapheme"}) : null;
let listActivityFrame = null;
function clipPreview(text, max = 140) {
  let result = "", count = 0;
  for (const part of previewSegmenter ? previewSegmenter.segment(text) : text) {
    if (count++ === max) return result + "…";
    result += part.segment ?? part;
  }
  return result;
}
function listActivityFor(id) {
  if (!listActivity.has(id)) listActivity.set(id, {readSeq:0, readAt:0});
  return listActivity.get(id);
}
function sessionPreview(s) {
  return listActivity.get(s.id)?.latest?.text || s.last_turn_summary || s.subtitle || "";
}
function sessionUnread(s) {
  const a = listActivity.get(s.id), m = a?.incoming;
  return !!m && m.seq > a.readSeq && (!m.at || m.at > a.readAt);
}
function applyReadState(id, cursor) {
  if (!cursor || !Number.isSafeInteger(cursor.version)) return;
  const a = listActivityFor(id);
  a.readSeq = Math.max(a.readSeq, Number(cursor.last_read_seq) || 0);
  a.readAt = Math.max(a.readAt, activityTime(cursor.last_read_ts));
  if (cursor.version < (a.snapshotVersion || 0)) return;
  const next = cursor.incoming_seq > 0 ?
    {seq:cursor.incoming_seq, at:activityTime(cursor.incoming_ts)} : null;
  if (cursor.version > (a.snapshotVersion || 0)) {
    // #122:version 前進 → 伺服器重算過的 incoming 是權威值,必須允許「下修」。
    // max-only 會讓 live 收到的去重雙胞胎 message.upsert 把 incoming 抬到卡片流
    // 上看不到的 ts,之後任何已讀回報都收不回來 = 未讀永遠清不掉。
    a.incoming = next;
  } else if (next && (!a.incoming || next.at > a.incoming.at ||
      (next.at === a.incoming.at && next.seq > a.incoming.seq))) {
    a.incoming = next;  // 同 version 重送:維持只進不退,避免並發快照互相打架
  }
  a.snapshotVersion = cursor.version;
}
function unreadMark(s) {
  return sessionUnread(s) ? '<span class="unread-mark">未讀</span>' : "";
}
function applyListEvent(event) {
  if (!["message.upsert", "read_cursor.update"].includes(event.type)) return false;
  const data = event.data || {}, key = event.session || data.session;
  if (typeof key !== "string" || !key) return false;
  const id = key.includes(":") ? key : "hermes:" + key;
  const a = listActivityFor(id);
  if (event.type === "read_cursor.update") {
    const cursor = data.global || data;
    const seq = Number(cursor.last_read_seq);
    if (Number.isSafeInteger(seq) && seq > a.readSeq) a.readSeq = seq;
    a.readAt = Math.max(a.readAt, activityTime(cursor.last_read_ts));
  } else {
    const m = data.message;
    if (!m || !["user", "assistant", "agent"].includes(m.role)) return true;
    const raw = typeof m.content === "string" ? m.content : "";
    const text = (m.role === "user" ? raw : visibleReplyText({role:"agent", kind:"text", body:{text:raw}}))
      .replace(/\s+/g, " ").trim();
    if (!text && !m.attachments?.length) return true;
    const next = {id:m.id, at:activityTime(m.ts), seq:event.seq,
      text:clipPreview(text || "附件")};
    // A late edit of yesterday's message must not displace today's preview.
    const newer = previous => !previous || next.at > previous.at ||
      (next.at === previous.at && next.seq > previous.seq) || (next.id && next.id === previous.id);
    if (newer(a.latest)) a.latest = next;
    if (m.role !== "user" && newer(a.incoming)) a.incoming = next;
  }
  if (listActivityFrame === null) listActivityFrame = requestAnimationFrame(() => {
    listActivityFrame = null;
    if (!signingOut) { renderSessions(); renderHome(); }
  });
  return true;
}
function draftFor(id) {
  if (!drafts.has(id)) drafts.set(id, { text: "", atts: [], reading: 0, pending: null, notice: "", quote: "" });
  return drafts.get(id);
}
function currentView(view) { return !signingOut && view === state.view; }

// The preference belongs to this login, not just this browser origin.
function forgetWork() {
  try { localStorage.removeItem(RESUME_KEY); } catch (_) {}
}
function personalDevice() {
  try {
    return !signingOut && !borrowed() && !!ownerFingerprint && state.listHealth === "ready" &&
      localStorage.getItem(TOKEN_KEY) === state.token;
  } catch (_) { return false; }
}
function resumePreference() {
  if (!personalDevice()) return null;
  try {
    const pref = JSON.parse(localStorage.getItem(RESUME_KEY));
    return pref?.owner === ownerFingerprint ? pref : null;
  } catch (_) { return null; }
}
function rememberWork(id) {
  if (!personalDevice()) return;
  try { localStorage.setItem(RESUME_KEY, JSON.stringify({owner:ownerFingerprint, id})); }
  catch (_) { toast("這個瀏覽器無法記住工作", true); }
}
async function identifyPersonalLogin() {
  try {
    if (borrowed() || !crypto.subtle || localStorage.getItem(TOKEN_KEY) !== state.token) return;
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(state.token));
    ownerFingerprint = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,"0")).join("");
  } catch (_) {} // No secure storage/crypto: still usable without personal resume.
}

// ───────────────────────── bootstrap(取得 token)─────────────────────────
const CLAIM_COOKIE = "pocket_console_claim";

/** 讀一枚 cookie(claim cookie 刻意非 HttpOnly,就是要給這裡讀)。 */
function readCookie(name) {
  const hit = document.cookie.split("; ").find((c) => c.startsWith(name + "="));
  return hit ? decodeURIComponent(hit.slice(name.length + 1)) : "";
}

/** 用完就地抹掉 —— 碼本來就是一次性,留著只是多一個可被 XSS 撿走的東西。 */
function dropCookie(name) {
  document.cookie = name + "=; Max-Age=0; path=/console; SameSite=Strict";
}

/** 一次性配對碼 → pdev- token(/pair/claim 不需 bearer)。 */
async function claimToken(code) {
  const r = await fetch("/pair/claim", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, device_name: "Console", platform: "web" }),
  });
  const claim = await r.json().catch(() => ({}));
  if (!claim.token) throw new Error(claim.detail || "claim 無 token");
  return claim;
}

async function bootstrap() {
  // ① 主路徑(2026-10-19 起):在輸入頁打對碼 → bridge 303 回本頁,並種一枚
  //    60 秒的一次性 claim cookie。網址上**不留碼**,所以要從 cookie 取。
  const cookieCode = readCookie(CLAIM_COOKIE);
  // ② 相容路徑:舊的 /console?boot=… 連結(書籤/捷徑)仍要能用。
  const boot = new URLSearchParams(location.search).get("boot");
  const remote = document.body.dataset.consoleAccess === "remote";
  // Never resume an unscoped token left by an older release on a borrowed PC.
  if (remote) { forgetWork(); localStorage.removeItem(TOKEN_KEY); }

  if (!cookieCode && !boot) {
    const saved = sessionStorage.getItem(TOKEN_KEY) || (!remote && localStorage.getItem(TOKEN_KEY));
    if (saved) { state.token = saved; return true; }
    if (remote) {
      const r = await fetch("/console/session/resume", {method:"POST", credentials:"same-origin", cache:"no-store"});
      if (r.ok) {
        const claim = await r.json();
        if (claim.scope === "console-remote" && claim.token) {
          state.token = claim.token;
          sessionStorage.setItem(TOKEN_KEY, state.token);
          return true;
        }
      }
    }
    location.replace("/console?signin=1");
    return false;
  }

  try {
    let code = cookieCode;
    if (!code) {
      // 舊路徑才需要自己鑄碼;cookie 那枚是 bridge 已經鑄好的,不可重鑄。
      const qr = await (await fetch("/pair/qr.json?boot=" + encodeURIComponent(boot))).json();
      if (!qr.ok) throw new Error(qr.error || "鑄碼失敗");
      code = new URLSearchParams(qr.payload.split("?")[1]).get("code");
      if (!code) throw new Error("payload 無 code");
    }
    const claim = await claimToken(code);
    if (remote && claim.scope !== "console-remote") throw new Error("主機尚未支援受限瀏覽器登入");
    if (claim.scope === "console-remote") document.body.dataset.consoleAccess = "remote";
    state.token = claim.token;
    forgetWork();
    sessionStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(TOKEN_KEY);
    (claim.scope === "console-remote" ? sessionStorage : localStorage).setItem(TOKEN_KEY, state.token);
    sessionStorage.removeItem(LOGOUT_EVENT);
    if (cookieCode) dropCookie(CLAIM_COOKIE);
    // 舊路徑:把 ?boot= 從網址列抹掉(別留在歷史/Referer)
    if (boot) history.replaceState(null, "", location.pathname);
    return true;
  } catch (err) {
    if (cookieCode) dropCookie(CLAIM_COOKIE);   // 壞/過期的碼不要留著重試
    fatalAuth("配對失敗:" + err.message + "（重新整理可回到輸入頁重試）");
    return false;
  }
}

function fatalAuth(msg) {
  $("session-list").innerHTML = '<div class="empty err">' + esc(msg) + "</div>";
  $("home-notice").textContent = msg;
  setConn(false, "未配對");
}

let signingOut = false;
let leaveRequest = false;
async function leaveConsole(broadcast = false) {
  if (leaveRequest) return;
  signingOut = true;
  window.PocketSessionOps?.leave();
  window.PocketReports?.close();
  forgetWork();
  writeHash(null);
  leaveRequest = true;
  $("app").classList.add("hidden");
  $("app").inert = true;
  $("logout-screen").classList.remove("hidden");
  $("logout-state").textContent = "正在登出這台電腦…";
  $("retry-logout").hidden = true;
  sessionStorage.setItem(LOGOUT_EVENT, "pending");
  if (broadcast) localStorage.setItem(LOGOUT_EVENT, String(Date.now()));
  if (state.stopStream) state.stopStream();
  clearTimeout(snapshotRetry);
  if (state.stopList) state.stopList();
  syncBusyBar(false);
  listActivity.clear();
  cancelAnimationFrame(listActivityFrame); listActivityFrame = null;
  stopBlink();
  try {
    if (state.token) {
      const r = await fetch("/console/logout", {
        method: "POST", headers: { Authorization: "Bearer " + state.token },
        credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(8000),
      });
      const result = await r.json();
      if (!(r.ok && result.revoked === true) && !(r.status === 401 && result.revoked === false)) {
        throw new Error("logout not acknowledged");
      }
    }
    localStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(LOGOUT_EVENT);
    // 押著沒送的訊息不留在登出後的機器上(內容是使用者打的字)。
    holdQueues.clear();
    try { localStorage.removeItem(QUEUE_KEY); } catch (_) {}
    state.token = null;
    location.replace("/console?signin=1");
  } catch (_) {
    $("logout-state").textContent = "畫面已鎖定，尚未確認登出。請連線後重試，或在手機上撤銷這台電腦。";
    $("retry-logout").hidden = false;
  } finally { leaveRequest = false; }
}

// ───────────────────────── API helpers ─────────────────────────
async function api(path, opts) {
  if (signingOut) throw new Error("已鎖定");
  opts = opts || {};
  opts.headers = Object.assign({ "Authorization": "Bearer " + state.token }, opts.headers || {});
  const r = await fetch(path, opts);
  if (r.status === 401) { void leaveConsole(); throw new Error("401"); }
  return r;
}
async function apiJSON(path, opts) {
  const r = await api(path, opts);
  if (!r.ok) throw Object.assign(new Error(String(r.status)), { status: r.status, code: r.headers.get("X-Error-Code") });
  return r.json();
}

// ───────────────────────── session 列表 ─────────────────────────
const PROVIDER_LABEL = { claude_code: "CC", codex: "CX", hermes: "人格", gemini: "Gemini", openclaw: "OC", cc2: "CC" };

let listRequest = 0;
async function loadSessions(resetOrder = false) {
  const request = ++listRequest;
  const statusRevision = state.statusRevision;
  try {
    const d = await apiJSON("/app/v2/sessions");
    if (request !== listRequest || signingOut) return;
    if (!Array.isArray(d.sessions)) throw new Error("無效的工作清單");
    if (d.console_scope === "console-remote") {
      document.body.dataset.consoleAccess = "remote";
      forgetWork();
      if (localStorage.getItem(TOKEN_KEY) === state.token) {
        sessionStorage.setItem(TOKEN_KEY, state.token);
        localStorage.removeItem(TOKEN_KEY);
      }
    }
    const liveRows = new Map(state.sessions.map(s => [s.id, s]));
    state.sessions = d.sessions.map(s => {
      const live = liveRows.get(s.id);
      return live?._statusRevision > (statusRevision || 0)
        ? {...s, status:live.status, meta:{...s.meta, ...live.meta}, _statusRevision:live._statusRevision} : s;
    });
    if (resetOrder === true) { sessionOrder.clear(); freshOrder.clear(); }
    // 最新的活動時間**每次都收**（修 ①）。要不要真的拿去重排，交給
    // renderSessions 裡的 commitOrderIfIdle 判斷 —— 收資料與套用次序分開。
    for (const s of state.sessions) freshOrder.set(s.id, activityTime(s.last_event_at));
    for (const s of state.sessions) applyReadState(s.id, s.read_state);
    state.host = d.host_name || location.hostname;
    state.listHealth = "ready";
    const degraded = state.degraded = d.degraded_providers || [];
    if (borrowed() && state.current && !canUse("replay")) {
      window.PocketConsoleMode?.set("agents"); showHome();
    }
    const gainedChanges = !document.body.classList.contains("can-view-changes") && canUse("changes");
    syncControls();
    if (borrowed() && gainedChanges && state.current) window.PocketConsoleRail?.load();
    if (borrowed() && state.current && state.snapshotView === state.view) {
      if (!canUse("follow") && state.stopStream) {
        state.stopStream(); state.stopStream = null; setStreamHealth("對話快照");
      } else if (canUse("follow") && !state.stopStream) subscribeCards(state.current, state.view);
    }
    renderSessions();
    autoAssignFolders();   // 新 session 落進 workdir 對得上的資料夾
    renderHome();
    renderAwaiting();
    renderApproval();
    // 交付 4 實錘修法:開著的對話,標頭狀態要跟著「清單的」狀態走 ——
    // 手機那頭發起的回合,有些 provider 的忙/閒只反映在列表 status,
    // per-session 事件沒跟上時,這裡就是唯一會把「閒置」翻成「執行中」的路。
    // An in-flight list snapshot must not undo a newer status event.
    // Equivalent phases (run/running) retain details omitted by the thin list.
    const cur = currentSession();
    if (cur && state.snapshotView === state.view && statusRevision === state.statusRevision) {
      const samePhase = (PHASE_LABEL[cur.status] || cur.status) === (PHASE_LABEL[state.phase] || state.phase);
      updateStatusChip(cur.status, {...(samePhase ? state.statusMeta : {}), ...cur.meta});
    }
    setConn(true, degraded.length ? ("降級:" + degraded.join(",")) : "已連線");
    const pref = resumePreference();
    const want = !state.current && (hashSession() || (firstList && pref?.id));
    firstList = false;
    if (want && state.sessions.some(s => s.id === want)) openSession(want);
  } catch (err) {
    if (request !== listRequest || signingOut) return;
    state.listHealth = "failed";
    syncControls();
    renderHome(); renderSessions(); renderAwaiting(); renderApproval();
    setConn(false, "取列表失敗");
  }
}

// 組內分層排序:需要你(actionable)> 執行中 > 一般。
function sessionRank(s) {
  if (actionable(s)) return 0;
  if (s.status === "needs_input") return 0;
  return ["run", "running", "busy", "queued", "dispatching"].includes(s.status) ? 1 : 2;
}

// 列表位置的「降級遲滯」。CC 在工具步驟之間會短暫回 idle,排序立刻把那列
// 往下丟、下一步開跑又彈回來 —— 2026-11-13 機主回報「執行中跑上去又跑下來」
// 就是這個。規則:**升級(變更緊急)立即生效**,降級要連續維持 15 秒才算數;
// 同級之內按最近活動排,再用 id 墊底,讓次序完全確定(原本同級順序跟著
// 資料到達順序飄)。
const RANK_DEMOTE_MS = 15000;
const rankMemo = new Map();   // id → { rank, pending, since }

// 同級之內的「最近活動」次序。
//
// ⚠️ 2027-01-01（修 ①）：以前 `sessionOrder` **只在開頁或按 ↻ 時寫一次**，
// 之後整個頁面生命週期都不再更新 —— 所以剛收到新回覆的那條**不會往上移**，
// 切去別的分頁再回來也不會。機主回報「工作階段列表的工作邏輯有點奇怪」
// 就是這個：清單顯示的是**開頁當下**的次序，不是現在的。
//
// 但那個凍結不是憑空來的：2026-11-13 機主回報過「執行中跑上去又跑下來」，
// 在手要按下去的瞬間列被抽走。所以**不能**直接改成「隨時重排」。
//
// 現在分成兩份：`freshOrder` 永遠跟著伺服器更新，`sessionOrder` 是**真的套用
// 在排序上**的那份；只有在「使用者沒有正在用這份清單」時才把前者搬進後者。
// 游標移開／焦點離開時補做一次並重畫。
// 換句話說：**不在游標底下重排**，而不是**永遠不重排**。
const sessionOrder = new Map();   // 已套用
const freshOrder = new Map();     // 伺服器最新，等安全時機才套用

// 「正在用這份清單」= 焦點在裡面，或游標停在上面。
//
// 清單元素由呼叫端傳進來，**不在這裡用 id 去全域找** —— 呼叫端
// （renderSessions / settle）手上本來就有它，多一次 getElementById 既無謂，
// 也會讓這段只能在有完整 document 的環境裡跑。
function listInteracting(el) {
  if (!el) return false;
  // :hover 在觸控裝置上可能永遠為假 —— 那正好，觸控本來就沒有「游標停著」。
  if (typeof el.matches === "function") {
    try { if (el.matches(":hover")) return true; } catch { /* 選擇器不支援 */ }
  }
  if (typeof document === "undefined" || !document.activeElement) return false;
  return typeof el.contains === "function" && el.contains(document.activeElement);
}

// 回傳「有沒有真的變動」，讓呼叫端決定要不要重畫（沒變就別重畫）。
function commitOrderIfIdle(el) {
  if (listInteracting(el)) return false;
  let changed = false;
  for (const [id, t] of freshOrder) {
    if (sessionOrder.get(id) !== t) { sessionOrder.set(id, t); changed = true; }
  }
  return changed;
}

function stickyRank(s, now) {
  const raw = sessionRank(s);
  const memo = rankMemo.get(s.id);
  if (!memo || raw < memo.rank) {           // 升級或首見:立即生效並記住
    rankMemo.set(s.id, { rank: raw, pending: null, since: now });
    return raw;
  }
  if (raw === memo.rank) { memo.pending = null; return raw; }
  if (memo.pending !== raw) { memo.pending = raw; memo.since = now; }
  // 降級:15 秒內先維持原位;過了才真的掉下去。
  if (now - memo.since < RANK_DEMOTE_MS) return memo.rank;
  rankMemo.set(s.id, { rank: raw, pending: null, since: now });
  return raw;
}

// 釘選:置頂於所屬 provider 群組。手機沒有「釘選」概念,這是桌面大螢幕的
// 便利——常盯的那幾條固定在上面,不被其他列推走。
//
// ⚠️ 2026-12-22(工單 #30 P2-2):真相從 localStorage **搬到伺服器**
//(`/app/v2/console/prefs`)。以前換一台電腦、換個瀏覽器、清一次快取就全沒了。
//
// localStorage **留著當本機快取**,不是備份:
//   ‧ 開頁的第一幀就要畫對 —— 等伺服器回來才畫會看到釘選列「跳一下」。
//   ‧ 遠端(relay/console-remote)授權 2026-12-26 起(工單 #55)**讀得到、
//     寫不到** prefs 端點:GET 進了 `_CONSOLE_GET` 白名單,所以借來的瀏覽器
//     看得到主機的釘選/資料夾/模板;POST 仍然 403(刻意的:借來的瀏覽器
//     不該改主機的偏好)。遠端做的改動由下面 savePrefs 的 403 靜默分支
//     退回 localStorage —— 只活在那台瀏覽器,功能照舊只是不回寫主機。
const PIN_KEY = "pocket-console-pins";
let pinnedIds = null;
let prefsReady = false;        // 伺服器那份是否已經接手
function pins() {
  if (pinnedIds) return pinnedIds;
  try { pinnedIds = new Set(JSON.parse(localStorage.getItem(PIN_KEY)) || []); }
  catch (_) { pinnedIds = new Set(); }
  return pinnedIds;
}
function cachePins() {
  try { localStorage.setItem(PIN_KEY, JSON.stringify(Array.from(pins()))); }
  catch (_) {}
}
function isPinned(id) { return pins().has(id); }
function togglePin(id) {
  const p = pins();
  if (p.has(id)) p.delete(id); else p.add(id);
  cachePins();
  renderSessions();            // 先畫,不等網路 —— 釘選要「按下去就動」
  void savePrefs({pins: Array.from(p)});
}

// ── 伺服器端偏好(P2-1 資料夾 / P2-2 釘選 / P2-3 Prompt 模板)──────────
// 一份檔、一支讀、一支寫。三個各開一套的下場是三份幾乎一樣的讀寫程式碼。
const prefs = {folders: [], assignments: {}, templates: [], limits: {}};
async function loadPrefs() {
  try {
    const d = await apiJSON("/app/v2/console/prefs", {cache: "no-store"});
    prefs.folders = Array.isArray(d.folders) ? d.folders : [];
    prefs.assignments = (d.assignments && typeof d.assignments === "object") ? d.assignments : {};
    prefs.templates = Array.isArray(d.templates) ? d.templates : [];
    prefs.limits = d.limits || {};
    // 伺服器那份是真相 —— 但只在**真的拿到**之後才接手。拿不到就繼續用
    // 本機快取那份,不要把使用者既有的釘選清成空的。
    pinnedIds = new Set(Array.isArray(d.pins) ? d.pins : []);
    prefsReady = true;
    cachePins();
    renderSessions();
    autoAssignFolders();   // 開頁時清單可能已經先到了,這裡補跑一次
  } catch (err) {
    // 403 = 遠端授權讀不到 prefs(預期中,見上面的註解);其餘才算意外。
    if (err.status !== 401 && err.status !== 403) reportConsoleError("loadPrefs", err);
  }
}
async function savePrefs(patch) {
  if (!prefsReady) return;     // 沒接手過就不要往上寫,免得拿本機快取蓋掉主機
  try {
    await apiJSON("/app/v2/console/prefs", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(patch),
    });
  } catch (err) {
    if (err.status === 401 || err.status === 403) return;
    // 寫失敗要講 —— 使用者以為釘好了、換台電腦卻沒有,比當場報錯更難查。
    toast("偏好存到主機失敗（這台電腦上仍然有效）", true);
    reportConsoleError("savePrefs", err);
  }
}


// ── P2-1 資料夾/專案分組(工單 #30,2026-12-22)────────────────────────
//
// 資料夾是 **console 自己的分組**,不是主機上的目錄:它只回答「把常一起看的
// 會話放在一起」。`workdir` 只拿來**猜**新 session 該落在哪一格 —— 所以
// bridge 那邊刻意不驗證這條路徑存不存在(驗了就等於拿偏好檔去探測主機檔案
// 系統,而那支端點的授權等級不該有那個能力)。
//
// 分組方式本身(依工具/依資料夾)存 localStorage 而**不是**伺服器:那是
// 「這個螢幕現在想怎麼看」,不是跨裝置的資產。釘選/資料夾/模板才是資產。
const GROUP_KEY = "pocket-console-group";
const FOLDER_UNASSIGNED = "folder:";
function groupMode() {
  try { return localStorage.getItem(GROUP_KEY) === "folder" ? "folder" : "provider"; }
  catch (_) { return "provider"; }
}
function setGroupMode(mode) {
  try { localStorage.setItem(GROUP_KEY, mode); } catch (_) {}
  $("sess-groups").querySelectorAll(".sf-chip").forEach((n) =>
    n.classList.toggle("active", n.dataset.group === mode));
  const el = $("session-list");
  el._provGroups = null; el.innerHTML = "";   // 換分組 = 換群組身分,整組重建
  renderSessions();
}
function folderOf(s) {
  return prefs.assignments[s.id] ? "folder:" + prefs.assignments[s.id] : FOLDER_UNASSIGNED;
}
function folderName(id) {
  return prefs.folders.find(f => f.id === id)?.name || "";
}

// 新 session 自動落到對的資料夾(交辦單:「資料夾預設值由新 session 繼承」)。
// 比對 workdir **正規化後**的字串:同一個專案在不同列上可能一個帶結尾斜線、
// 一個不帶,不正規化就會各自落在不同格(而且使用者看不出為什麼)。
function normDir(p) { return String(p || "").replace(/\/+$/, "").toLowerCase(); }
function autoAssignFolders() {
  if (!prefsReady || !prefs.folders.length) return;
  const byDir = new Map(prefs.folders.filter(f => f.workdir)
    .map(f => [normDir(f.workdir), f.id]));
  if (!byDir.size) return;
  const patch = {};
  for (const s of state.sessions) {
    if (prefs.assignments[s.id]) continue;        // 使用者手動放過的不碰
    const fid = byDir.get(normDir(s.meta?.workdir));
    if (fid) patch[s.id] = fid;
  }
  if (!Object.keys(patch).length) return;
  Object.assign(prefs.assignments, patch);
  void savePrefs({assignments: prefs.assignments});
  renderSessions();
}

function assignFolder(sessionId, folderId) {
  if (folderId) prefs.assignments[sessionId] = folderId;
  else delete prefs.assignments[sessionId];
  void savePrefs({assignments: prefs.assignments});
  if (groupMode() === "folder") {
    const el = $("session-list");
    el._provGroups = null; el.innerHTML = "";    // 列換了群組 → 重建
  }
  renderSessions();
}

async function createFolder(name, workdir) {
  const clean = String(name || "").trim();
  if (!clean) return null;
  const max = prefs.limits.folders || 100;
  if (prefs.folders.length >= max) { toast("資料夾已達上限 " + max + " 個", true); return null; }
  // id 用時間戳 + 亂數:名稱可以改、可以重複,id 不行。拿名稱當 id 的話
  // 改個名字就等於把裡面的 session 全丟出去(assignments 指向舊名)。
  const id = "f" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  prefs.folders.push(workdir ? {id, name: clean, workdir} : {id, name: clean});
  await savePrefs({folders: prefs.folders});
  return id;
}
async function removeFolder(folderId) {
  prefs.folders = prefs.folders.filter(f => f.id !== folderId);
  for (const [sid, fid] of Object.entries(prefs.assignments))
    if (fid === folderId) delete prefs.assignments[sid];
  // 兩個鍵一起送 —— 分開送的話中間那一瞬間 assignments 會指向已不存在的
  // 資料夾,而伺服器會把那些分派整批丟掉(它的清洗規則正是如此)。
  await savePrefs({folders: prefs.folders, assignments: prefs.assignments});
  const el = $("session-list");
  el._provGroups = null; el.innerHTML = "";
  renderSessions();
}

function openFolderPick(s) {
  if (!s) return;
  const dlg = $("folder-pick"), body = $("folder-pick-body");
  if (!dlg) return;
  const current = prefs.assignments[s.id] || "";
  body.replaceChildren();
  const head = document.createElement("p");
  head.className = "usage-empty";
  head.textContent = "「" + (s.title || s.id) + "」要放進哪個資料夾？";
  body.append(head);
  const list = document.createElement("div");
  list.className = "folder-list";
  const row = (fid, label, note) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "folder-row" + (fid === current ? " on" : "");
    b.innerHTML = '<span class="folder-name">' + esc(label) + '</span>' +
      (note ? '<small>' + esc(note) + '</small>' : '');
    b.addEventListener("click", () => { assignFolder(s.id, fid); dlg.close(); });
    return b;
  };
  list.append(row("", "未分類", current ? "從目前的資料夾移出" : ""));
  for (const f of prefs.folders) list.append(row(f.id, f.name, f.workdir || ""));
  body.append(list);
  const add = document.createElement("button");
  add.type = "button"; add.className = "btn-ghost";
  add.textContent = "＋ 新增資料夾並放進去";
  add.addEventListener("click", async () => {
    const name = prompt("資料夾名稱");
    if (!name) return;
    // 預設用這條 session 的 workdir —— 同一個專案的下一條新 session 就會
    // 自己落進來(這正是交辦單要的「預設值由新 session 繼承」)。
    const fid = await createFolder(name, s.meta?.workdir || "");
    if (fid) { assignFolder(s.id, fid); dlg.close(); }
  });
  body.append(add);
  if (prefs.folders.length) {
    const manage = document.createElement("p");
    manage.className = "usage-gaps";
    manage.textContent = "ⓘ 要刪資料夾:在「依資料夾」檢視下，群組標頭右側有刪除鈕。" +
      "刪資料夾不會刪對話，只是把它們放回「未分類」。";
    body.append(manage);
  }
  if (!dlg.open) dlg.showModal();
}

// 清單篩選/搜尋:all=全部、attn=需要我(actionable/needs_input=rank 0)、unread=未讀。
// 搜尋沿用 ⌘K 的 workMatches(含 CJK 摺疊),比對 title/id/provider/workdir。
//
// ⚠️ 2027-01-01（修 ④）：`ranks` 由呼叫端（renderSessions）算好一次傳進來，
// **排序與篩選必須看同一份**。以前篩選用的是生的 `sessionRank`、排序用的是
// 帶 15 秒遲滯的 `stickyRank`，兩套判定會不一致 —— 開著「需要我」時，某列
// 可能位置還在上面、人已經被濾掉（或反過來），消失的時機跟看起來該消失的
// 時機差 15 秒。判定只能有一個來源。
function sessionVisible(s, ranks) {
  const f = state.listFilter;
  if (f === "attn" && ranks.get(s.id) !== 0) return false;
  if (f === "unread" && !sessionUnread(s)) return false;
  if (state.listQuery && !workMatches(s, state.listQuery)) return false;
  return true;
}

// `ranks` 省略時自己算一份 —— 與 2027-01-01 以前的行為**逐位元相同**，
// 既有單元測試（console_delivery_sort）用兩個參數呼叫，契約不變。
// 正式路徑（renderSessions）一定要傳，那份才是與篩選共用的同一份（④）。
function sortSessions(rows, now,
                      ranks = new Map(rows.map(s => [s.id, stickyRank(s, now)])),
                      recentlyDone = new Set()) {
  // 首見的列要有個次序值才排得動（freshOrder 還沒收到就退回它自己的時間戳）。
  for (const s of rows) if (!sessionOrder.has(s.id)) {
    sessionOrder.set(s.id, freshOrder.get(s.id) ?? activityTime(s.last_event_at));
  }
  // 「剛完成」只在**同一層之內**把列排到前面（App 的 `normalDone + normalRest`）。
  // 它不是獨立的一層，也不會把列拉過「需要你」或「進行中」—— 否則剛跑完的
  // 東西會蓋過真正在等你的東西。
  const done = (id) => (recentlyDone.has(id) ? 0 : 1);
  return rows.sort((a, b) =>
    ((isPinned(b.id) ? 1 : 0) - (isPinned(a.id) ? 1 : 0)) ||
    (ranks.get(a.id) - ranks.get(b.id)) ||
    (done(a.id) - done(b.id)) ||
    (sessionOrder.get(b.id) - sessionOrder.get(a.id)) ||
    (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

// ── 「剛完成」層（2027-01-02）──────────────────────────────────────
//
// 機主回報：「執行中的時候會跑到最上面，結果執行完的時候他的排序會跑到
// 原本的地方，我覺得很困惑，他的邏輯跟 app 內不一樣」。
//
// `✅已驗` App 端（`Pocket iOS/Studio/SettleLifecycle.swift` 的
// `InboxLayering.layout` + `InboxDoneTracker`，依據
// `docs/T3CODE_UX_RESEARCH_20261106`）的語意是：
//   · 列先按「釘選 → 最近活動」排好，**分層只決定落在哪一區，不改層內次序**
//   · **進行中 → 閒置 = 剛完成 → 浮回「一般」層的頂部並帶完成標記**
//   · 標記活 10 分鐘，或被點開就清
//
// Console 以前沒有「剛完成」這一層：執行完就直接掉回 idle 層，落在它**原本
// 的位置** —— 這就是困惑的來源。現在補上，語意與 App 對齊。
//
// 純狀態機、吃輪詢差分，不需要任何新端點（與 App 同一套作法）。
const INBOX_DONE_KEEP_MS = 600000;            // 10 分鐘，與 App 的 keep 相同
const doneTracker = { working: new Set(), doneAt: new Map() };

// 餵這一輪的「進行中」集合；回傳目前仍新鮮的「剛完成」集合。
function updateDoneTracker(busyIds, now) {
  for (const id of doneTracker.working) {
    if (!busyIds.has(id)) doneTracker.doneAt.set(id, now);   // 上輪忙、這輪不忙
  }
  doneTracker.working = busyIds;
  for (const [id, at] of doneTracker.doneAt) {
    if (now - at >= INBOX_DONE_KEEP_MS) doneTracker.doneAt.delete(id);
  }
  return new Set(doneTracker.doneAt.keys());
}
// 使用者點開了 → 完成標記已經被看見，清掉（同 App 的 markSeen）。
function markDoneSeen(id) { doneTracker.doneAt.delete(id); }

// 群組順序:固定，且**與有沒有在篩選無關**。
//
// ⚠️ 2027-01-01（修 ②③）：以前沒篩選時群組是預置的四個工具（固定次序），
// 一旦按下「需要我」或「未讀」就改成「資料到達順序」—— 所以按一下篩選，
// 整排群組會重新洗牌（②）。而第五個以後的工具（OpenClaw / Grok / OpenCode）
// 因為從來不在預置名單裡，永遠跟著 API 回傳順序飄（③）。
// 現在一律照本表排；表內沒有的未知來源排到最後，並按鍵名排序，
// 讓次序**完全確定**，不受資料到達順序影響。
const PROVIDER_ORDER = ["hermes", "claude_code", "codex", "gemini",
                        "openclaw", "grok", "opencode"];
function providerSortKey(p) {
  const i = PROVIDER_ORDER.indexOf(p);
  return i === -1 ? PROVIDER_ORDER.length : i;   // 未知來源墊底
}
function orderProviderGroups(byProv) {
  const keys = Array.from(byProv.keys()).sort((a, b) =>
    providerSortKey(a) - providerSortKey(b) ||
    (a < b ? -1 : a > b ? 1 : 0));
  const out = new Map();
  for (const k of keys) out.set(k, byProv.get(k));
  return out;
}

const PROVIDER_NAV = {
  hermes: { code: "H", name: "Hermes" },
  claude_code: { code: "CC", name: "Claude Code" },
  codex: { code: "CX", name: "Codex" },
  gemini: { code: "GM", name: "Gemini" },
  openclaw: { code: "OC", name: "OpenClaw" },
  grok: { code: "GR", name: "Grok" },
  opencode: { code: "OP", name: "OpenCode" },
};
function providerIdentity(provider) {
  // 群組鍵在「依資料夾」檢視下是 `folder:<id>`(或 `folder:` = 未分類)——
  // 群組標頭的渲染與 reconciler 完全共用,所以身分也從同一個入口出。
  if (String(provider || "").startsWith("folder:")) {
    const id = String(provider).slice(7);
    return { code: id ? "▣" : "—", name: id ? (folderName(id) || "（已刪除）") : "未分類" };
  }
  const key = provider === "cc2" ? "claude_code" : provider;
  return Object.hasOwn(PROVIDER_NAV, key) ? PROVIDER_NAV[key]
    : { code: "?", name: String(provider || "未知來源") };
}

// 一列的內容 HTML(.session-row 的內部)。當這串與上次相同 → 完全不碰 DOM。
function sessionRowHTML(s) {
  const active = s.id === state.current;
  const locked = s.meta && s.meta.locked ? ' 🔒' : "";
  const pinned = isPinned(s.id);
  const provider = providerIdentity(s.provider);
  return '<button type="button" class="sess' + (active ? " active" : "") + (pinned ? " pinned" : "") +
    '" data-id="' + esc(s.id) + '" aria-current="' + (active ? "true" : "false") + '">' +
    '<span class="sess-name">' + esc(s.title || s.id) + locked + unreadMark(s) +
    (renderSessions._done?.has(s.id) && !active
      ? '<span class="sess-done" title="剛跑完，還沒打開過">剛完成</span>' : "") + "</span>" +
    '<span class="sess-sub"><span class="sess-provider" title="' + esc(provider.name) +
    '" aria-label="' + esc(provider.name) + '">' + esc(provider.code) + '</span><span class="st st-' + esc(s.status || "idle") + '">' +
    (phaseGlyph(s) ? esc(phaseGlyph(s)) + " " : "") + esc(workPhase(s)) +
    '</span><span class="sess-preview">' + esc(sessionPreview(s)) + "</span></span></button>" +
    '<button type="button" class="sess-pin' + (pinned ? " on" : "") + '" data-id="' + esc(s.id) +
    '" title="' + (pinned ? "取消釘選" : "釘選到頂") + '" aria-label="' + (pinned ? "取消釘選" : "釘選") +
    '">' + (pinned ? "★" : "☆") + "</button>" +
    (window.PocketSessionOps?.menuButton(s) || "");
}

// 有引導的空狀態(對齊手機/商業級產品):圖示 + 人話標題 + 下一步,必要時給動作鈕。
// 取代原本一行乾字的「沒有 session」。
function listEmptyHTML(icon, title, hint, action = "") {
  return '<div class="list-empty"><div class="list-empty-ic" aria-hidden="true">' + icon + "</div>" +
    '<div class="list-empty-title">' + esc(title) + "</div>" +
    '<div class="list-empty-hint">' + esc(hint) + "</div>" + action + "</div>";
}

// 清單點選改用「事件委派」:一個掛在容器上的 listener,不再逐列掛/重掛 ——
// keyed diff 會重用列節點,逐列掛 handler 會在就地更新時連同按鈕一起丟掉。
function bindSessionListClicks(el) {
  if (el._clickBound) return;
  el._clickBound = true;
  // 修 ①：游標移開／焦點離開 → 這時候重排是安全的，補做一次。
  // 不加這兩個，「不在游標底下重排」就會變成「只要滑過一次就永遠不重排」。
  // 只有真的有變動才重畫（commitOrderIfIdle 回傳 false 就什麼都不做）。
  const settle = () => { if (commitOrderIfIdle(el)) renderSessions(); };
  el.addEventListener("mouseleave", settle);
  el.addEventListener("focusout", (ev) => {
    // 焦點還在清單內（列與列之間移動）不算離開。
    if (ev.relatedTarget && el.contains(ev.relatedTarget)) return;
    settle();
  });
  el.addEventListener("click", (ev) => {
    if (ev.target.closest(".list-empty-new")) { $("newsess").classList.remove("hidden"); return; }
    if (ev.target.closest(".list-empty-clear")) {   // 清除篩選 → 回全部
      state.listQuery = ""; state.listFilter = "all";
      const q = $("sess-q"); if (q) q.value = "";
      $("sess-filters")?.querySelectorAll(".sf-chip").forEach((c) =>
        c.classList.toggle("active", (c.dataset.filter || "all") === "all"));
      renderSessions(); return;
    }
    const del = ev.target.closest(".folder-del");  // 群組標頭上的刪資料夾鈕
    if (del && el.contains(del)) {
      ev.preventDefault(); ev.stopPropagation();
      const fid = del.dataset.folder;
      if (confirm("刪除資料夾「" + (folderName(fid) || fid) + "」？\n" +
                  "對話不會被刪除，只會回到「未分類」。")) void removeFolder(fid);
      return;
    }
    const pin = ev.target.closest(".sess-pin");   // 釘選鈕也是 .session-row 的兄弟,先攔
    if (pin && el.contains(pin)) { ev.preventDefault(); ev.stopPropagation(); togglePin(pin.dataset.id); return; }
    const btn = ev.target.closest(".sess");   // ops 選單鈕是 .session-row 的兄弟,不在 .sess 內 → 不會誤觸
    if (btn && el.contains(btn)) openSession(btn.dataset.id);
  });
}

function renderSessions() {
  const el = $("session-list");
  bindSessionListClicks(el);
  const focusedId = el.contains(document.activeElement) ? document.activeElement.dataset.id : null;
  if (!state.sessions.length) {
    el._provGroups = null;        // 下次有 session 時重建群組結構
    el._orderedIds = null;
    el.innerHTML = (state.listHealth === "failed" || state.degraded.length)
      ? listEmptyHTML("⚠️", "清單暫時不完整",
          "部分服務連不上。按 ↻ 重新整理,或檢查橋接是否在線。")
      : listEmptyHTML("✦", "還沒有 session",
          "按 ＋ 開第一條工作,或用右上角掃碼把手機上的工作接過來。",
          '<button type="button" class="list-empty-btn list-empty-new">＋ 開第一條工作</button>');
    return;
  }
  // 篩選/搜尋。有在篩時,只顯示有命中的 provider 群組(空群組不顯示「無對話」,
  // 否則一篩就滿屏空群組);零命中給明確訊息 + 清除鈕,不是一片空白。
  const filtering = !!(state.listQuery || (state.listFilter && state.listFilter !== "all"));
  // 緊急度**一次算完、排序與篩選共用**（修 ④），並在使用者沒在操作清單時
  // 把最新的活動次序搬進來（修 ①）。兩者都必須在 filter/sort 之前做完。
  const now = Date.now();
  const ranks = new Map(state.sessions.map(s => [s.id, stickyRank(s, now)]));
  // rank 1 = 進行中（run/running/busy/queued/dispatching）。用算好的 ranks 當
  // busy 來源，才不會出現「排序覺得它在跑、完成追蹤覺得它停了」兩套看法。
  const busyIds = new Set();
  for (const [id, r] of ranks) if (r === 1) busyIds.add(id);
  const recentlyDone = updateDoneTracker(busyIds, now);
  commitOrderIfIdle(el);
  const visible = filtering ? state.sessions.filter(s => sessionVisible(s, ranks)) : state.sessions;
  if (!visible.length) {
    el._provGroups = null;
    el._orderedIds = null;
    const what = state.listQuery ? ('「' + esc(state.listQuery) + '」')
      : (state.listFilter === "attn" ? "「需要我」" : "「未讀」");
    el.innerHTML = listEmptyHTML("⌕", "找不到符合的 session",
      "目前的篩選 " + what + " 沒有命中任何工作。",
      '<button type="button" class="list-empty-btn list-empty-clear">清除篩選</button>');
    return;
  }
  // FLIP 前置:記住每列現在的位置,重畫後只對「真的移動了」的列補一段位移動畫。
  const oldTops = new Map(Array.from(el.querySelectorAll(".session-row"),
    (n) => [n.dataset.id, n.getBoundingClientRect().top]));
  const folders = groupMode() === "folder";
  // 固定的空群組只在「依工具」檢視下預置(四個常駐工具,空的也要看得到)。
  // 依資料夾時不預置空資料夾 —— 一個沒有任何會話的資料夾在清單上只是噪音,
  // 它仍然存在(指派對話框裡找得到),只是不佔一格。
  let byProv = filtering || folders ? new Map()
    : new Map(["hermes", "claude_code", "codex", "gemini"].map(p => [p, []]));
  for (const s of visible) {
    const p = folders ? folderOf(s)
      : (s.provider === "cc2" ? "claude_code" : s.provider);
    if (!byProv.has(p)) byProv.set(p, []);
    byProv.get(p).push(s);
  }
  if (folders) {
    // 未分類排最後 —— 它是「還沒整理的那堆」,不該擋在整理好的前面。
    const rest = byProv.get(FOLDER_UNASSIGNED);
    if (rest) { byProv.delete(FOLDER_UNASSIGNED); byProv.set(FOLDER_UNASSIGNED, rest); }
  } else {
    // 依工具檢視:群組一律照 PROVIDER_ORDER 排（修 ②③）。
    // 上面的預置只決定「空群組要不要看得到」，**不該順便決定次序** ——
    // 以前次序是預置的副作用，所以一篩選（不預置）就整排洗牌。
    byProv = orderProviderGroups(byProv);
  }
  for (const rows of byProv.values()) sortSessions(rows, now, ranks, recentlyDone);
  // 讓列自己知道要不要畫「剛完成」標記 —— sessionRowHTML 只拿得到 session，
  // 拿不到這一輪算出來的集合，所以在這裡掛上去（keyed diff 比對的是產出的
  // HTML 字串，所以標記消失時那一列會正確地就地更新）。
  renderSessions._done = recentlyDone;

  reconcileSessionList(el, byProv);

  // FLIP:只有「真的換了位置」的列(= rank 變動,已稀有)會動;就地更新內容的
  // 列節點不動 → 不閃、不丟 scroll、不播無謂動畫。
  if (!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
    el.querySelectorAll(".session-row").forEach((n) => {
      const was = oldTops.get(n.dataset.id);
      if (was === undefined || !n.animate) return;
      const delta = was - n.getBoundingClientRect().top;
      if (Math.abs(delta) > 1) n.animate(
        [{ transform: "translateY(" + delta + "px)" }, { transform: "none" }],
        { duration: 180, easing: "ease-out" });
    });
  }
  // 焦點復原:只有被「就地重建內容」的那一列才會掉焦點(重用+移動的不會)。
  if (focusedId && !el.contains(document.activeElement)) {
    for (const b of el.querySelectorAll(".sess")) {
      if (b.dataset.id === focusedId) { b.focus({ preventScroll: true }); break; }
    }
  }
}

// keyed diff:容器內一個 provider 一個 .prov-group;群組內一列一個 .session-row
// (以 session id 為 key)。只對「內容真的變了」的列改 innerHTML、只移動「真的
// 換位」的列,其餘完全不碰 DOM —— 這是消除閃爍/頭暈/丟 scroll 的關鍵。
function reconcileSessionList(el, byProv) {
  let groupEls = el._provGroups;
  if (!groupEls) { el.innerHTML = ""; el._provGroups = groupEls = new Map(); }
  // 移除已不存在的 provider 群組
  for (const [prov, g] of groupEls) {
    if (!byProv.has(prov)) { g.remove(); groupEls.delete(prov); }
  }
  let prevGroup = null;
  for (const [prov, rows] of byProv) {
    let g = groupEls.get(prov);
    if (!g) {
      g = document.createElement("div");
      g.className = "prov-group";
      g.dataset.provider = prov;
      g.setAttribute("role", "group");
      g.setAttribute("aria-label", providerIdentity(prov).name);
      g._head = document.createElement("h3");
      g.appendChild(g._head);
      g._rows = new Map();   // id → .session-row
      g._empty = null;
      groupEls.set(prov, g);
    }
    // 把群組排到正確位置(順序固定,幾乎不會動)
    const want = prevGroup ? prevGroup.nextSibling : el.firstChild;
    if (want !== g) el.insertBefore(g, want);
    prevGroup = g;
    // 群組標頭(降級態)
    const dim = state.degraded.includes(prov) || (prov === "claude_code" && state.degraded.includes("cc2"));
    const provider = providerIdentity(prov);
    // 依資料夾檢視時,真的資料夾(不是「未分類」)標頭帶一顆刪除鈕。
    // 刪資料夾**不刪對話** —— 文案要講,否則沒人敢按。
    const folderId = prov.startsWith("folder:") ? prov.slice(7) : "";
    const headHTML = '<span class="prov-code" aria-hidden="true">' + esc(provider.code) +
      '</span><span class="prov-name">' + esc(provider.name) + '</span>' +
      '<span class="prov-count" aria-label="' + rows.length + ' 個對話">' + rows.length + '</span>' +
      (dim ? '<span class="prov-warning" role="img" aria-label="連線異常，清單可能不完整" title="連線異常，清單可能不完整">⚠</span>' : "") +
      (folderId ? '<button type="button" class="folder-del" data-folder="' + esc(folderId) +
        '" title="刪除這個資料夾（不會刪對話，裡面的會話會回到「未分類」）"' +
        ' aria-label="刪除資料夾">×</button>' : "");
    const headCls = "prov-head" + (dim ? " degraded" : "");
    if (g._head.className !== headCls) g._head.className = headCls;
    if (g._head._sig !== headHTML) { g._head.innerHTML = headHTML; g._head._sig = headHTML; }
    reconcileRows(g, rows, dim);
  }
  // j/k 導航的完整順序(含增量視窗外的列)—— 讀 DOM 只看得到窗內。
  el._orderedIds = Array.from(byProv.values(), rows => rows.map(s => s.id)).flat();
}

// 刀④:群組內增量渲染。排序/rank/未讀全在資料層算好,只有「畫出來的」列數
// 設上限 —— 視窗外的列摺進群組尾端一顆「顯示更多」鈕。刻意**不用**
// IntersectionObserver 自動展開:哨兵在群組與群組之間,捲去下一組會路過它,
// 自動展開等於永遠到不了下一組。鍵盤 j/k 的目標在窗外時由 moveSelection 展窗。
const LIST_RENDER_CHUNK = 40, LIST_RENDER_SLACK = 8;
function reconcileRows(g, rows, dim) {
  g._orderedIds = rows.map(s => s.id);
  if (!g._limit) g._limit = LIST_RENDER_CHUNK;
  // 展開中的那一列(state.current)永遠要在窗內 —— 不然 aria-current/高亮會消失。
  const curAt = rows.findIndex(s => s.id === state.current);
  if (curAt >= g._limit) g._limit = curAt + 1;
  // 差一點點就全畫(不為了尾巴 3 列擺一顆「顯示更多」)。
  const windowed = rows.length > g._limit + LIST_RENDER_SLACK ? rows.slice(0, g._limit) : rows;
  const hidden = rows.length - windowed.length;
  const rowMap = g._rows, desired = new Set(windowed.map(s => s.id));
  for (const [id, node] of rowMap) {
    if (!desired.has(id)) { node.remove(); rowMap.delete(id); }
  }
  if (g._empty) { g._empty.remove(); g._empty = null; }
  if (g._more && (!rows.length || !hidden)) { g._more.remove(); g._more = null; }
  if (!rows.length) {
    g._empty = document.createElement("div");
    g._empty.className = "provider-empty";
    g._empty.textContent = dim ? "暫時無法讀取" : "無對話";
    g.appendChild(g._empty);
    return;
  }
  let prev = g._head;
  for (const s of windowed) {
    const html = sessionRowHTML(s);
    let node = rowMap.get(s.id);
    if (!node) {
      node = document.createElement("div");
      node.className = "session-row";
      node.dataset.id = s.id;
      node.innerHTML = html;
      node._sig = html;
      rowMap.set(s.id, node);
    } else if (node._sig !== html) {   // 內容變了才就地重建這一列
      node.innerHTML = html;
      node._sig = html;
    }
    if (prev.nextSibling !== node) g.insertBefore(node, prev.nextSibling);
    prev = node;
  }
  if (hidden > 0) {
    if (!g._more) {
      g._more = document.createElement("button");
      g._more.type = "button";
      g._more.className = "sess-more-rows";
      g._more.addEventListener("click", () => { g._limit += LIST_RENDER_CHUNK; renderSessions(); });
    }
    g._more.textContent = "顯示更多（還有 " + hidden + " 條）";
    g.appendChild(g._more);   // 恆為群組最後一個節點
  }
}

function activityTime(value) {
  const ms = typeof value === "number" ? (value < 1e12 ? value * 1000 : value)
    : typeof value === "string" && /^\d{4}-\d\d-\d\dT/.test(value) ? Date.parse(value) : NaN;
  return ms > 0 && Number.isFinite(new Date(ms).getTime()) ? ms : 0;
}

// 搜尋字串正規化(⌘K 面板 / 工作清單過濾)。照 dsh 的 text-search:
//   NFKD → 去組合記號 → NFKC → lowercase
// 一次解掉三類中日文搜尋落空:
//   ‧ 全形/半形不摺疊 ——「ＣＣ」搜不到 "CC"、「ｐｏｃｋｅｔ」搜不到 "pocket"
//   ‧ 相容字形 ——「㈱」「㎝」「①」與其展開形搜不到彼此
//   ‧ 組合記號 —— 片假名濁音(か+゙ vs が)、拉丁變音(é vs e)兩種寫法互搜
// 中文**不用**切詞:漢字之間沒有空白,每個漢字自己就是詞邊界,所以
// 子字串比對(includes)本來就是對的做法 —— 真正缺的只有上面這層摺疊。
const COMBINING_MARKS = /\p{M}+/gu;
function foldSearchText(value) {
  const s = String(value == null ? "" : value);
  try {
    return s.normalize("NFKD").replace(COMBINING_MARKS, "").normalize("NFKC").toLowerCase();
  } catch (_) {           // normalize 不可用/輸入含孤立 surrogate → 至少別炸
    return s.toLowerCase();
  }
}
function workMatches(s, query) {
  const fields = [s.title, s.id, s.provider, PROVIDER_LABEL[s.provider], s.subtitle, s.meta?.workdir,
    s.provider === "claude_code" || s.provider === "cc2" ? "Claude Code" : ""].map(foldSearchText);
  // 全形空白(U+3000)也算詞間空白 —— \s 在 JS 已涵蓋,摺疊後更穩。
  return foldSearchText(query).trim().split(/\s+/).filter(Boolean)
    .every(term => fields.some(field => field.includes(term)));
}

const PHASE_LABEL = { idle: "閒置", done: "已完成", running: "執行中", run: "執行中",
  busy: "執行中", failed: "失敗", stalled: "停滯", waiting_approval: "等待核准", queued: "排隊中",
  usage_limited: "用量受限", error: "錯誤", waiting: "等待中", needs_input: "需要你",
  dead: "已停止", completed: "已完成", dispatching: "派送中", dormant: "暫無活動" };
// phase → 符號(對齊手機/t3code:色由 st-<phase> CSS 給,符號由這張表給,兩者合成
// 「一眼辨狀態」)。閒置/等待類刻意無符號 —— 沒消息就別畫,安靜是好事。
const PHASE_GLYPH = {
  needs_input: "✋", waiting_approval: "✋",
  running: "●", run: "●", busy: "●", dispatching: "●", queued: "⋯",
  usage_limited: "⏳", done: "✓", completed: "✓",
  failed: "✕", error: "✕", dead: "✕", stalled: "⚠",
};
function phaseGlyph(statusOrSession, locked) {
  const s = typeof statusOrSession === "string" ? null : statusOrSession;
  if (s ? s.meta?.locked : locked) return "🔒";
  return PHASE_GLYPH[s ? s.status : statusOrSession] || "";
}
const activityFormat = new Intl.DateTimeFormat("zh-TW",
  { year:"numeric", month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit", hour12:false });
function workPhase(s) {
  if (s.meta?.locked) return "被佔用";
  if (s.status === "waiting_approval" && !actionable(s)) {
    const a = s.meta?.approval, aid = approvalIdOf(s.meta), exp = activityTime(a?.expires_at);
    if (aid && handledApproval.get(s.id) === aid || a?.status && a.status !== "pending") return "核准已結束";
    if (exp && exp <= Date.now()) return "核准已逾時";
    return "待主機確認";
  }
  return PHASE_LABEL[s.status] || s.status || "狀態未知";
}
function workRow(s) {
  const time = Math.max(activityTime(s.last_event_at), listActivity.get(s.id)?.latest?.at || 0);
  const detail = [sessionPreview(s) || s.meta?.workdir, s.id].filter(Boolean).join(" · ");
  const phase = workPhase(s);
  return '<button type="button" class="work-row" data-id="' + esc(s.id) + '">' +
    '<span class="work-provider">' + esc(PROVIDER_LABEL[s.provider] || s.provider) + '</span>' +
    '<span class="work-text"><strong>' + esc(s.title || s.id) + unreadMark(s) + '</strong><small>' + esc(detail) +
    '</small></span><span class="work-state st-' + esc(s.status || "idle") + '">' + esc(phase) +
    (time ? '<small>' + esc(activityFormat.format(time)) + '</small>' : '') + '</span></button>';
}

function renderHome() {
  if (state.current || signingOut) return;
  const ready = state.listHealth === "ready", partial = state.degraded.length > 0;
  $("home-host").textContent = state.host ? "主機 · " + state.host : "";
  $("home-notice").textContent = !ready ? (state.listHealth === "loading" ? "正在取得主機清單…" :
    "無法更新主機清單；先前的資料可能已過時。") : partial
    ? "部分服務暫時無法更新：" + state.degraded.join("、") : "";
  const q = $("home-q").value.trim();
  $("home-groups").classList.toggle("hidden", !!q);
  $("home-results").classList.toggle("hidden", !q);
  const rows = (id, sessions, empty) => {
    const el = $(id);
    const html = sessions.length ? sessions.map(workRow).join("") : '<p class="work-empty">' + esc(empty) + '</p>';
    if (el.innerHTML !== html) el.innerHTML = html;
  };
  if (q) {
    rows("home-results", state.sessions.filter(s => workMatches(s, q)),
      ready && !partial ? "沒有符合的工作" : "尚無符合的可用資料");
    contentSearchQuery(q, () => renderHome());
    $("home-content").classList.toggle("hidden", !renderContentHits("home-content"));
    return;
  }
  $("home-content").classList.add("hidden");
  const recent = state.sessions.filter(s => activityTime(s.last_event_at))
    .sort((a,b) => activityTime(b.last_event_at) - activityTime(a.last_event_at));
  rows("recent-list", recent.slice(0, 5), ready && !partial ? "尚無可確認的活動時間" : "尚無最近活動資料");
  rows("pending-list", state.sessions.filter(actionable), ready && !partial
    ? "目前沒有可處理的核准" : "待處理清單尚不完整");
}

function showHome() {
  window.PocketReports?.close();
  ++state.view;
  resetHistory();
  if (state.stopStream) { state.stopStream(); state.stopStream = null; }
  state.current = null; state.cards = []; state.latestSeq = 0;
  state.busy = false; state.phase = "idle"; bodyHtmlCache.clear(); syncBusyBar(false);
  syncControls();
  writeHash(null);
  for (const id of ["stream-head", "approval", "cards", "composer", "delivery", "atts", "queued"]) $(id).classList.add("hidden");
  $("cards").replaceChildren();
  $("main").classList.add("at-home");
  $("handoff").classList.remove("hidden");
  renderSessions(); renderHome();
  if (!mobileConsole()) $("home-q").focus({preventScroll:true});
}

// ───────────────────────── 卡片流 ─────────────────────────
let snapshotRetry;
let historyAbort, olderCursor = null, loadingOlder = false;
function resetHistory() {
  $("new-reply").hidden = true;
  cardScroll.replyView = null;
  resetCardWindow();
  historyAbort?.abort();
  historyAbort = new AbortController();
  olderCursor = null;
  loadingOlder = false;
  updateOlderButton();
}
function updateOlderButton() {
  const b = $("earlier-cards");
  b.hidden = !olderCursor && !(state.current && canUse("history"));
  b.disabled = loadingOlder;
  b.textContent = loadingOlder ? "載入中…" : olderCursor ? "更早訊息" : "更早訊息（逐字稿）";
  b.classList.toggle("working", loadingOlder);
}
function mobileConsole() { return window.matchMedia("(max-width:760px)").matches; }
function focusComposer() {
  if (!$("composer").classList.contains("hidden") && !mobileConsole())
    $("input").focus({preventScroll:true});
}
function openSession(id, preserveMode = false, focusInput = true) {
  if (signingOut) return;
  if (id !== state.current) window.PocketReports?.close();
  ensureNotifyPermission();                   // 開對話是使用者手勢 → 這時才問通知權限
  resetForceStop();                           // 換對話,收掉上一條的強制停止升級
  if (borrowed() && !state.sessions.find(s => s.id === id)?.capabilities?.includes("replay")) {
    toast("這台電腦無權讀取此對話", true); return;
  }
  if (state.current === id && state.snapshotView === state.view && !preserveMode) {
    window.PocketConsoleMode?.set("agents"); if (focusInput) focusComposer(); return;
  }
  const view = ++state.view;
  resetHistory();
  clearTimeout(snapshotRetry);
  if (state.stopStream) { state.stopStream(); state.stopStream = null; }
  state.current = id;
  markDoneSeen(id);            // 打開了 → 「剛完成」標記已看見（同 App 的 markSeen）
  if (resumePreference()) rememberWork(id);
  state.cards = []; state.latestSeq = 0; bodyHtmlCache.clear(); busyStartAt = 0;
  if (!preserveMode) window.PocketConsoleMode?.set("agents");
  $("main").classList.remove("at-home");
  $("handoff").classList.add("hidden");
  $("cards").classList.remove("hidden");
  renderSessions();
  writeHash(id);                           // 深連結:可加書籤 / 重整不掉頁
  $("stream-head").classList.remove("hidden");
  $("composer").classList.remove("hidden");
  setStreamHealth("連線中", true);
  showDraft(id);
  renderQueue();               // 換對話 → 押件清單跟著換(上一條的不能留在畫面上)
  const s = state.sessions.find((x) => x.id === id) || {};
  $("sh-provider").textContent = PROVIDER_LABEL[s.provider] || s.provider || "";
  $("sh-name").textContent = s.title || id;
  updateStatusChip(s.status, s.meta);
  syncControls();
  if (focusInput && !preserveMode) focusComposer();
  renderApproval();
  $("cards").innerHTML = '<div class="placeholder working" role="status">讀取最近訊息…</div>';
  cardScroll.follow = true;
  cardScroll.top = $("cards").scrollTop;
  void loadCardSnapshot(id, view);
  if (window.PocketConsoleRail) window.PocketConsoleRail.load();
}


// ── 2026-11-11 黑盒子:console 的 JS 錯誤自己寄回 bridge(/clientlog),
//    不然遠端使用者炸在哪永遠只能用猜的。節流:同 key 60 秒一次。
const _errReported = new Map();
function reportConsoleError(where, err) {
  try {
    const key = where + ":" + String(err && err.message).slice(0, 80);
    const now = Date.now();
    if ((_errReported.get(key) || 0) > now - 60000) return;
    _errReported.set(key, now);
    const body = JSON.stringify({ context: "console." + where, level: "error",
      msg: String(err && err.message).slice(0, 300),
      detail: String(err && err.stack).slice(0, 900),
      build: "console", ua: navigator.userAgent.slice(0, 120) });
    fetch("/clientlog", { method: "POST", headers: Object.assign(
      { "Content-Type": "application/json" },
      state.token ? { Authorization: "Bearer " + state.token } : {}), body }).catch(() => {});
  } catch (_) {}
}
window.addEventListener("error", e => reportConsoleError("window", e.error || { message: e.message, stack: e.filename + ":" + e.lineno }));
window.addEventListener("unhandledrejection", e => reportConsoleError("promise", e.reason || {}));

// 舊瀏覽器沒有 AbortSignal.any / AbortSignal.timeout(各 Chrome 116/103+)。
// 有就雙訊號,沒有就退 historyAbort 單訊號 —— 寧可少逾時,不可整頁炸。
function snapshotSignal() {
  try {
    if (AbortSignal.any && AbortSignal.timeout)
      return AbortSignal.any([historyAbort.signal, AbortSignal.timeout(15000)]);
  } catch (_) {}
  return historyAbort.signal;
}

// 渲染保底:富渲染炸掉時至少把文字放上去(純 textContent,零解析)。
function renderCardsPlain() {
  const host = $("cards");
  host.replaceChildren();
  for (const c of state.cards.slice(-50)) {
    const d = document.createElement("div");
    d.className = "card-plain";
    d.textContent = ((c.body && (c.body.fallback_text || c.body.text)) || c.kind || "");
    host.appendChild(d);
  }
}

async function loadCardSnapshot(id, view, delay = 1000) {
  if (!currentView(view)) return;
  try {
    // 工單 #79:額度只數對話卡(prose_limit),收束的執行步驟白送不佔窗 ——
    // 否則 19 張步驟卡一收束,24 的額度只剩 5 則真對話,脈絡全靠狂按
    // 「更早訊息」。limit 仍是總卡硬上限(防步驟爆多的 session 一次抱太多)。
    const snap = await apiJSON("/app/v2/sessions/" + encodeURIComponent(id) + "/cards?limit=240&prose_limit=28&history_page=true",
      { cache: "no-store", signal: snapshotSignal() });
    if (!currentView(view)) return;
    if (!Array.isArray(snap.cards) || !Number.isSafeInteger(snap.latest_seq) || snap.latest_seq < 0)
      throw new Error("無效的卡片回應");
    state.cards = snap.cards || [];
    state.latestSeq = snap.latest_seq || 0;
    olderCursor = snap.older_cursor || null;
    updateOlderButton();
    // 渲染炸 ≠ 網路斷:掉進下面的 catch 會變成「連線中斷,正在補接」無限
    // 重抓(2026-11-11 機主實錘的卡死路徑)。渲染錯誤要顯性+回報+保底,
    // 且**不能擋住訂閱** —— 靜默失敗是最大病原。
    try { renderCards(); }
    catch (renderErr) {
      reportConsoleError("renderCards", renderErr);
      setStreamHealth("顯示層發生錯誤(已回報),改用純文字顯示");
      try { renderCardsPlain(); } catch (_) {}
    }
    if (snap.status && snap.status.phase) updateStatusChip(snap.status.phase, snap.status);
    confirmEcho(id, state.cards);
    state.snapshotView = view;
    consumeCardJump();        // 從搜尋命中點進來的:捲到那則訊息
    window.PocketSessionOps?.scheduleRead();
    if (canUse("follow")) subscribeCards(id, view);
    else setStreamHealth("對話快照");
  } catch (err) {
    if (!currentView(view)) return;
    if (err.status >= 400 && err.status < 500 && ![408, 429].includes(err.status)) {
      setStreamHealth("卡片無法讀取：" + err.status);
      $("cards").replaceChildren();
      return;
    }
    reportConsoleError("snapshot", err);
    setStreamHealth("連線中斷，正在補接", true);
    snapshotRetry = setTimeout(() => loadCardSnapshot(id, view, Math.min(delay * 2, 15000)), delay);
  }
}

// ───────────────────────── 待審核(P0:唯一的硬阻塞)─────────────────────────
// 偵測不需要新端點:pending 待審核已經在 session.meta 裡
//   ‧ meta.prompt   —— CC 的選單/權限提示 {title, options:[{key,label}]}
//   ‧ meta.approval —— 統一的審核列(hermes / openclaw / CC watcher 建的)
// 動作走 /app/v2/sessions/{id}/approve,三 provider 的 body 形狀不同:
//   ‧ CC      {key}
//   ‧ CX      {approve: bool}
//   ‧ hermes / openclaw {approval_id, key|approve}
//   ‧ 有 approval_id 時一律帶上 —— bridge 會走統一的 _approval_decide_core
async function loadOlderCards() {
  const { current: id, view } = state, cursor = olderCursor;
  if (loadingOlder || !canUse("replay")) return;
  if (!cursor) { if (canUse("history")) window.PocketSessionOps?.history(currentSession()); return; }
  loadingOlder = true; updateOlderButton();
  try {
    const page = await apiJSON("/app/v2/sessions/" + encodeURIComponent(id) +
      "/cards?limit=240&prose_limit=40&before_id=" + encodeURIComponent(cursor), {
        cache: "no-store", signal: AbortSignal.any([historyAbort.signal, AbortSignal.timeout(15000)])
      });
    if (!currentView(view) || olderCursor !== cursor) return;
    if (!Array.isArray(page.cards)) throw new Error("invalid page");
    const known = new Set(state.cards.map(c => c.id));
    const fresh = page.cards.filter(c => !known.has(c.id));
    state.cards = fresh.concat(state.cards);
    olderCursor = page.older_cursor || null;
    // 使用者按了「更早訊息」就是要看它們:視窗錨移到本頁最舊那張,整頁入窗。
    if (fresh.length) cardRenderFirstId =
      fresh.reduce((p, c) => ((c.ts || 0) < (p.ts || 0) ? c : p)).id;
    renderCards(true); // Paging never advances the live SSE cursor.
  } catch (err) {
    if (!currentView(view) || olderCursor !== cursor) return;
    if (err.status === 409 && canUse("history")) {
      olderCursor = null; window.PocketSessionOps?.history(currentSession());
    } else {
      if (err.status === 409) olderCursor = null;
      toast(err.status === 409 ? "主機沒有可接續的逐字稿" : "更早訊息讀取失敗", true);
    }
  } finally {
    if (currentView(view)) { loadingOlder = false; updateOlderButton(); }
  }
}
function currentSession() {
  return state.sessions.find((x) => x.id === state.current) || null;
}

function borrowed() { return document.body.dataset.consoleAccess === "remote"; }

// ── 能力驅動(fail-open + hide-only,抄 iOS `ProviderCapsStore`)──────────
//
// 舊版 `canUse` 的第一個條件是 `!borrowed()` → 在自己家的 console 上**無條件
// 放行**,bridge 每列都給的 per-session `capabilities` 完全沒作用(宣告了
// 也沒人讀)。改成兩種語意分開:
//
//   · 借用的電腦(console-remote):`capabilities` 是**授權**白名單 ——
//     沒宣告 = 不准。這條不動(安全面,fail-closed 是對的)。
//   · 自己的電腦:`capabilities` 是**能力**宣告 —— fail-open + hide-only。
//     不知道(清單還沒就緒 / 這一列沒帶 capabilities)→ 放行,行為與今天
//     一個像素不差;只有「明確宣告了、而且就是沒有這一項」才隱藏。
//
// `CAP_VOCAB` 是「缺席才有意義」的詞彙白名單 —— **不在表內的能力一律放行**。
// 為什麼需要這張表:per-session `capabilities` 的缺席不是每個詞都代表
// 「不支援」。
//   · `changes` 只有 `_console_remote_list()` 會加(借用機的檔案授權旗標),
//     本機清單永遠不帶 → 放進表內等於把本機的「變更」檢視整個藏掉。
//   · `interrupt` 在 hermes 人格列沒宣告(bridge.py:22067),但
//     `/app/v2/sessions/{id}/interrupt` 的 `hp` 分支是**真的通**的
//     (bridge.py:23066)→ 放進表內會藏掉一個現在就能用的功能。
// 兩個都是「本機模式不該突然藏掉原本能用的東西」的實例,所以刻意缺席。
const CAP_VOCAB = new Set(["input", "attachments", "replay", "follow", "approve",
  "rename", "archive", "history", "config_read", "config_write", "compact", "read_cursor"]);
const OP_CAP_VOCAB = new Set(["rename", "archive", "history", "config_read", "config_write", "compact", "read_cursor"]);
function canUse(cap, session = currentSession()) {
  const caps = session?.capabilities;
  if (borrowed()) return !!(state.listHealth === "ready" && caps?.includes(cap));
  if (state.listHealth !== "ready" || !CAP_VOCAB.has(cap)) return true;   // 不知道 → 不藏
  if (OP_CAP_VOCAB.has(cap)) {
    // Session capabilities predate these ops; only the provider matrix can deny them.
    const declared = typeof window === "undefined" ? undefined : window.PocketSessionOps?.capability(cap, session);
    return declared !== false;
  }
  return !Array.isArray(caps) || caps.includes(cap);
}
function syncControls() {
  window.PocketSessionOps?.syncControls();
  updateOlderButton();
  $("personal-work").hidden = !personalDevice();
  $("remember-work").checked = !!resumePreference();
  // 變更檢視的收斂只在借用機上做 —— `changes` 是 console-remote 專屬的授權
  // 旗標(見 CAP_VOCAB 註解),本機沒有「被收回」這回事。
  if (borrowed()) {
    const changes = canUse("changes");
    if (!changes && document.body.classList.contains("can-view-changes")) {
      for (const id of ["rail-list","ch-list","ch-diff"]) $(id).replaceChildren();
    }
    document.body.classList.toggle("can-view-changes", changes);
    if (!changes && !$("changes-view").classList.contains("hidden")) window.PocketConsoleMode?.set("agents");
  }
  if (state.current) {
    $("composer").classList.toggle("hidden", !canUse("input"));
    $("attach").classList.toggle("hidden", !canUse("attachments"));
    $("interrupt").classList.toggle("hidden", !(canUse("interrupt") && state.busy));
    $("read-only").classList.toggle("hidden", canUse("input"));
    // 同一個節點現在兩種模式共用 —— 本機看到它代表「這個 provider 沒宣告
    // input」,講成「這台電腦只能閱讀」會把人帶到錯的方向。
    $("read-only").textContent = state.listHealth === "failed" ? "清單未更新，暫停操作"
      : borrowed() ? "這台電腦只能閱讀此對話" : "這個對話目前不接受輸入";
  } else $("read-only").classList.add("hidden");
}

function approvalIdOf(meta) {
  const a = meta && meta.approval;
  if (!a) return null;
  return a.aid || a.id || a.approval_id || null;
}

const deciding = new Set();
const handledApproval = new Map();
// approval.resolved(bridge.py:3093)收到即收卡 —— 不留懸空:別的端答掉了,
// 這裡不該還掛著一顆按下去吃 409 的按鈕。只存 aid,上限防無限長大。
const resolvedApprovals = new Set();
function noteApprovalResolved(aid) {
  if (!aid) return;
  if (resolvedApprovals.size > 400) resolvedApprovals.clear();
  resolvedApprovals.add(String(aid));
}
let approvalExpiry;
function actionable(s) {
  if (!s || state.listHealth !== "ready" || state.degraded.includes(s.provider)) return false;
  const a = s.meta?.approval, aid = approvalIdOf(s.meta);
  // 借用機:白名單(沒宣告=不准)。本機:宣告了卻沒 approve 才擋(見 canUse)。
  if ((borrowed() || Array.isArray(s.capabilities)) && !s.capabilities?.includes("approve")) return false;
  if (a?.status && a.status !== "pending") return false;
  if (aid && resolvedApprovals.has(String(aid))) return false;
  const exp = activityTime(a?.expires_at);
  if (exp && exp <= Date.now()) return false;
  if (aid) return handledApproval.get(s.id) !== JSON.stringify([aid, s.meta.approval?.q_index ?? null]);
  return document.body.dataset.consoleAccess !== "remote" && !!s.meta?.prompt?.options?.length;
}

// ── 審批的單一讀取點 ───────────────────────────────────────────────────
// 三個資料源(CC 的 `meta.prompt`、統一物件 `meta.approval`、借用機的
// `meta.console_options`)在這裡收斂成一個形狀,下游只讀這一份,不再各自長 if。
//
// options 以 prompt 為主(直接解 pane,比 watcher 寫的 DB 列新鮮),但**把統一
// 物件的 style/description 依 key 疊回去**:`style` 只有統一物件有
// (`_cc_approval_payload` 標的),丟掉它就等於丟掉「哪顆是拒絕」——
// 那正是鍵盤 `d` 會按到選單最後一項的真兇。
const APPROVAL_RISK = {
  low: ["低風險", "low"], medium: ["中風險", "medium"], high: ["高風險", "high"],
  normal: ["一般", "low"], danger: ["高風險", "high"],   // gemini 用的字彙
};
const APPROVAL_ICON = { question: "❓", notice: "🔔" };
const APPROVAL_MAX_OPTS = 24;   // 防爆上限;超過的部分**明示**,不靜默吃掉

function approvalView(s) {
  const meta = (s && s.meta) || {};
  const prompt = meta.prompt || null;
  const a = meta.approval || null;
  const am = (a && a.meta) || {};
  const base = borrowed() ? meta.console_options
    : (prompt?.options?.length ? prompt.options : a?.options);
  const styled = new Map((a?.options || []).map(o => [String(o.key), o]));
  const options = (Array.isArray(base) ? base : [])
    .filter(o => o && o.key !== undefined && o.key !== null && String(o.key) !== "")
    .map(o => {
      const ref = styled.get(String(o.key)) || {};
      const checked = o.checked !== undefined ? o.checked : ref.checked;
      return {
        key: String(o.key),
        label: String(o.label == null || o.label === "" ? o.key : o.label),
        style: String(o.style || ref.style || ""),
        description: String(o.description || ref.description || ""),
        checked: checked === undefined || checked === null ? null : !!checked,
      };
    });
  const int = v => (Number.isInteger(v) ? v : null);
  const firstBool = (...xs) => { for (const x of xs) if (typeof x === "boolean") return x; return false; };
  return {
    identity: [s?.id, approvalIdOf(meta)],
    title: String(prompt?.title || a?.title || "等待你放行"),
    detail: String(a?.detail || ""),
    risk: String(a?.risk || "").toLowerCase(),
    kind: String(a?.kind || (prompt?.semantic === "question" ? "question" : prompt ? "permission" : "")),
    options,
    multiselect: firstBool(prompt?.multiselect, am.multiselect, a?.multiselect),
    qIndex: int(prompt?.q_index ?? am.q_index ?? a?.q_index),
    qTotal: int(prompt?.q_total ?? am.q_total ?? a?.q_total),
    submitLabel: String(prompt?.submit_label || ""),
    // ⚠️ wire 用的 q_index **只認統一物件頂層那顆**(codex question 專屬)。
    // 借用機的授權守門比對 body 欄位集合(bridge.py:22647),對 CC 多送一個
    // expected_q_index 會直接 403 —— 顯示用的 qIndex 不准流到線上。
    wireQIndex: int(a?.q_index),
  };
}

// 只有 CC 的 TUI 數字鍵該顯示前綴。`approve_for_session`/`allow-always`/`ack`
// 這類內部識別字印在按鈕上只是雜訊(「ack. 知道了」)。
function approvalOptionLabel(o) {
  return (/^[0-9]$/.test(o.key) ? o.key + ". " : "") + o.label;
}
// bridge 產 options 時就標好語意(APPROVAL_HUB_SPEC §1:`style: danger` =
// 否決類)。這裡只做映射,**不猜 label**。`deny` 是舊字彙,等同 danger。
function approvalStyleClass(style) {
  if (style === "primary" || style === "success") return "ap-yes";
  if (style === "danger" || style === "deny") return "ap-no ap-danger";
  return "ap-neutral";
}

// 複選的勾選狀態。identity 必須含題目/題號 —— 多題 ask 的選項鍵恆為 1|2|3,
// 只看鍵會偵測不到換題、把上一題的勾選帶著送出(iOS 同款教訓)。
let msIdentity = null, msSelected = null;
function msReset() { msIdentity = null; msSelected = null; }
function msState(view) {
  const id = JSON.stringify([view.identity, view.qIndex, view.title, view.options.map(o => o.key)]);
  if (msIdentity !== id || !msSelected) {
    msIdentity = id;
    // 用終端當下的勾選播種:使用者可能已在 tmux 裡勾過幾個,從空集合開始送出
    // 會把那些 toggle 掉(/answer 收的是「作答後應該被勾選的完整集合」)。
    msSelected = new Set(view.options.filter(o => o.checked === true).map(o => o.key));
  }
  return msSelected;
}

function renderApproval() {
  clearTimeout(approvalExpiry);
  const bar = $("approval");
  const s = window.PocketSessionOps?.approvalSession() || currentSession();
  if (!actionable(s)) { bar.classList.add("hidden"); msReset(); return; }
  const meta = s.meta || {};
  const aid = approvalIdOf(meta);
  const view = approvalView(s);
  const index = view.wireQIndex;

  const expires = activityTime(meta.approval?.expires_at);
  if (expires) approvalExpiry = setTimeout(() => { renderApproval(); renderAwaiting(); renderHome(); }, Math.min(Math.max(1, expires - Date.now() + 1), 2147483647));
  bar.classList.remove("hidden");
  $("ap-icon").textContent = APPROVAL_ICON[view.kind] || "🔐";
  $("ap-title").textContent = view.title;

  // risk / detail:規範欄位,bridge 每家都填 —— 不顯示就是盲簽。
  const risk = APPROVAL_RISK[view.risk];
  const riskEl = $("ap-risk");
  riskEl.className = "ap-risk" + (risk ? " ap-risk-" + risk[1] : "");
  riskEl.textContent = risk ? risk[0] : "";
  riskEl.classList.toggle("hidden", !risk);

  const detailEl = $("ap-detail");
  detailEl.textContent = view.detail;
  detailEl.classList.toggle("hidden", !view.detail);

  // 「第 2/3 題」—— 使用者唯一能知道「還有幾題」的地方。
  const prog = $("ap-progress");
  prog.textContent = !(view.qTotal > 1) ? ""
    : view.qIndex === null ? "共 " + view.qTotal + " 題"
    : "第 " + (view.qIndex + 1) + "/" + view.qTotal + " 題";
  prog.classList.toggle("hidden", !prog.textContent);

  const box = $("ap-actions");
  box.replaceChildren();
  const shown = view.options.slice(0, APPROVAL_MAX_OPTS);
  const hidden = view.options.length - shown.length;
  $("ap-more").textContent = hidden > 0 ? "還有 " + hidden + " 個選項沒顯示，請在終端機或 App 作答" : "";
  $("ap-more").classList.toggle("hidden", hidden <= 0);

  let hint = "";
  if (!view.options.length) {
    // 沒有 options 的審批(codex 二元核准)才用寫死的兩鍵。
    const yes = document.createElement("button");
    yes.className = "ap-btn ap-yes"; yes.textContent = "核准";
    yes.addEventListener("click", () => decide(s.id, aid, index, { approve: true }, yes));
    const no = document.createElement("button");
    no.className = "ap-btn ap-no ap-danger"; no.textContent = "否決";
    no.addEventListener("click", () => decide(s.id, aid, index, { approve: false }, no));
    box.append(yes, no);
  } else if (view.multiselect) {
    // ── P0-1:AskUserQuestion 複選 ──
    // 舊版把每個選項當「點了就送」→ 送 {key:"3"} 走 `_cc_key_core`,那是
    // **只按一個數字鍵 = 只 toggle 一個框、永遠不按送出**:畫面完全沒變,
    // 再點一次還把前一次取消。正解是 bridge 早就備好的
    // `POST /ccsessions/{name}/answer`(keys = 作答後應被勾選的完整集合)。
    const picked = msState(view);
    const anyBox = view.options.some(o => o.checked !== null);
    const isBox = o => !anyBox || o.checked !== null;   // 一列 checked 都沒送 → 全部可勾
    const ccName = s.provider === "claude_code" ? s.id.slice(s.id.indexOf(":") + 1) : "";
    const canAnswer = !borrowed() && !!ccName && (!s._hub || s._hubPromptCurrent);
    for (const o of shown) {
      const b = document.createElement("button");
      if (!isBox(o)) {
        // 純動作列(「自行輸入…」/「與 Claude 討論」):TUI 語意就是單鍵即送。
        b.className = "ap-btn ap-neutral";
        b.textContent = approvalOptionLabel(o);
        b.addEventListener("click", () => decide(s.id, aid, index, { key: o.key }, b));
      } else {
        const on = picked.has(o.key);
        b.className = "ap-btn ap-check" + (on ? " on" : "");
        b.setAttribute("aria-pressed", on ? "true" : "false");
        b.textContent = (on ? "☑ " : "☐ ") + approvalOptionLabel(o);
        b.disabled = !canAnswer;
        b.addEventListener("click", () => {        // 純前端 toggle,不打網路
          if (picked.has(o.key)) picked.delete(o.key); else picked.add(o.key);
          renderApproval();
        });
      }
      if (o.description) b.title = o.description;
      box.appendChild(b);
    }
    const keys = view.options.filter(o => isBox(o) && picked.has(o.key)).map(o => o.key);
    const sub = document.createElement("button");
    sub.className = "ap-btn ap-submit";
    sub.textContent = (view.submitLabel || "送出") + (keys.length ? "（已選 " + keys.length + " 項）" : "");
    sub.disabled = !keys.length || !canAnswer;
    sub.addEventListener("click", () => answerMulti(s.id, ccName, keys, sub));
    box.appendChild(sub);
    hint = s._hub && !s._hubPromptCurrent ? "此待審項目不是終端目前的題目，請重新整理清單確認"
      : canAnswer ? "可複選 —— 勾好後按送出"
      : "這張是複選題，請在本機 console、App 或終端機作答";
  } else {
    for (const o of shown) {
      const b = document.createElement("button");
      b.className = "ap-btn " + approvalStyleClass(o.style);
      b.textContent = approvalOptionLabel(o);
      if (o.description) b.title = o.description;
      b.addEventListener("click", () => decide(s.id, aid, index, { key: o.key }, b));
      box.appendChild(b);
    }
  }
  $("ap-hint").textContent = hint;
  $("ap-hint").classList.toggle("hidden", !hint);
  if (["not_resumable", "none"].includes(meta.approval?.response_capability)) {
    box.querySelectorAll("button").forEach(b => b.disabled = true);
    $("ap-hint").textContent = "主機已無等待中的請求，無法作答";
    $("ap-hint").classList.remove("hidden");
  }
  if (deciding.has(s.id)) box.querySelectorAll("button").forEach(b => b.disabled = true);
}

// P0-1 的送出路徑。body 的 `keys` 是**作答後應該被勾選的完整集合**
// (bridge.py:20971 的 docstring:TUI 數字是 toggle,盲送會把使用者已勾的
// 切掉),`submit=true` 讓 bridge 走到內嵌送出鈕按下去。
// 這條路只有本機 console 走得到 —— console-remote 的路徑白名單只開
// `/app/v2/sessions/{id}/{op}`(bridge.py:947),所以借用機不畫送出鈕。
async function answerMulti(id, name, keys, btn) {
  if (!id || id !== state.current || deciding.has(id) || signingOut) return;
  const session = window.PocketSessionOps?.approvalSession() || currentSession();
  if (!name || !keys.length || borrowed() || !actionable(session) || (session._hub && !session._hubPromptCurrent) ||
      ["not_resumable", "none"].includes(session.meta?.approval?.response_capability)) return;
  deciding.add(id);
  const box = $("ap-actions");
  box.querySelectorAll("button").forEach((b) => (b.disabled = true));
  if (btn) btn.classList.add("ap-busy");
  try {
    const r = await api("/ccsessions/" + encodeURIComponent(name) + "/answer", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ keys, submit: true }),
    });
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      const code = (e.error && e.error.code) || "";
      if (r.status === 409 && ["PROMPT_STALE", "STALE_QUESTION"].includes(code))
        throw new Error("這個問題已經換頁或結束，請看最新訊息");
      // 老 bridge 沒鋪這條路 → **老實說**,不降級送單鍵(送了就是在複選選單
      // 裡亂 toggle,還回報成功 —— app 側同一個拍板,見 CCCardSessionView)。
      if ([404, 405].includes(r.status) && code !== "SESSION_NOT_FOUND")
        throw new Error("這台 bridge 還沒支援複選作答，請更新 bridge 或改在終端機作答");
      throw new Error((e.error && e.error.message) || ("HTTP " + r.status));
    }
    const receipt = await r.json().catch(() => ({}));
    if (!signingOut && state.current === id)
      toast(receipt.submitted === false ? "已送出，請接著答下一題" : "已送出選擇");
  } catch (err) {
    if (!signingOut && state.current === id) toast("無法送出選擇：" + err.message);
  } finally {
    deciding.delete(id);
    msReset();            // 下一輪照終端現況重新播種
    if (!signingOut) { renderApproval(); renderAwaiting(); renderHome(); loadSessions(); }
  }
}

async function decide(id, aid, index, choice, btn) {
  const session = window.PocketSessionOps?.approvalSession() || currentSession();
  if (!id || id !== state.current || deciding.has(id) || signingOut) return;
  // 工單 #75:下面三個守門原本**靜默 return** —— 使用者按了什麼都沒發生,
  // 體感是「console 壞掉」(12-27 機主實錘:過期提問卡按了沒反應)。守門
  // 照舊,但要說出口,並且順手重新對帳把殭屍卡收掉。
  if (!actionable(session)) {
    toast("這張卡現在答不了（可能已過期或已被處理），正在重新同步…", true);
    loadSessions(); return;
  }
  if (["not_resumable", "none"].includes(session.meta?.approval?.response_capability)) {
    toast("這張卡已無法作答（多半已過期）——需要的話請 agent 重新問一次", true);
    loadSessions(); return;
  }
  if (!aid && document.body.dataset.consoleAccess === "remote") {
    toast("遠端唯讀連線無法代答這張卡", true); return;
  }
  deciding.add(id);
  const body = Object.assign({}, choice, aid ? { approval_id: aid } : {});
  if (Number.isInteger(index)) body.expected_q_index = index;
  const step = JSON.stringify([aid, index ?? null]);
  // 樂觀:整排先停用,避免連點送出兩個決定
  const box = $("ap-actions");
  box.querySelectorAll("button").forEach((b) => (b.disabled = true));
  if (btn) btn.classList.add("ap-busy");
  try {
    const path = session?._hub ? "/app/v1/approvals/" + encodeURIComponent(aid) + "/decision"
      : "/app/v2/sessions/" + encodeURIComponent(id) + "/approve";
    const r = await api(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      if (aid && r.status === 409 && ["STALE_QUESTION", "APPROVAL_NOT_PENDING"].includes(e.error?.code))
        handledApproval.set(id, step);
      throw new Error((e.error && e.error.message) || ("HTTP " + r.status));
    }
    const receipt = await r.json();
    if (aid) handledApproval.set(id, step);
    if (session?._hub && aid) window.PocketSessionOps?.resolved(aid, receipt);
    if (!signingOut && state.current === id) toast(receipt.status === "next_question" ? "已送出，請接著答下一題"
      : receipt.idempotent ? "這項核准已處理" : "已送出決定");
  } catch (err) {
    if (!signingOut && state.current === id) toast("無法確認決定：" + err.message, true);
  } finally {
    deciding.delete(id);
    msReset();
    if (!signingOut) { renderApproval(); renderAwaiting(); renderHome(); loadSessions(); }
  }
}

// 卡片流放行鍵的送出路徑(2026-12-26)。
//
// 與 `decide()` 的差別只有一處,但那一處就是全部:**不看 `actionable(session)`**。
// `actionable` 讀的是 `/app/v2/sessions` 回來的 `meta.approval` 與
// `capabilities` —— 那條路斷掉的時候(清單沒列到、provider 標 degraded、
// 借用機的能力守門把 approve 拿掉),卡片還在、還是 pending、bridge 也還等著,
// 但畫面上沒有任何一顆能按的鍵。這顆鍵的 identity 全部來自卡片本身,
// 所以清單壞了它照樣成交;真的不該放行時,由 bridge 的授權守門回 403/409
// 並且**說出理由**,而不是在前端靜默消失 —— 看得見的錯誤遠比看不見的空白便宜。
async function decideFromCard(aid, index, key, btn) {
  const id = state.current;
  if (!aid || !key || !id || signingOut || deciding.has(id)) return;
  if (resolvedApprovals.has(String(aid))) { toast("這項核准已處理"); return; }
  deciding.add(id);
  const box = btn?.closest(".apc-actions");
  box?.querySelectorAll("button").forEach((b) => (b.disabled = true));
  btn?.classList.add("ap-busy");
  const body = { key: String(key), approval_id: String(aid) };
  if (Number.isInteger(index)) body.expected_q_index = index;
  try {
    const r = await api("/app/v2/sessions/" + encodeURIComponent(id) + "/approve", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      // 別的端先答了 / 題目換了 → 這張卡就地收掉,不要留一顆按下去再吃一次 409 的鍵。
      if (["STALE_QUESTION", "APPROVAL_NOT_PENDING"].includes(e.error?.code))
        noteApprovalResolved(aid);
      throw new Error((e.error && e.error.message) || ("HTTP " + r.status));
    }
    const receipt = await r.json();
    if (["approved", "denied", "rejected", "answered", "acknowledged", "expired"]
        .includes(receipt.status)) noteApprovalResolved(aid);
    if (!signingOut && state.current === id)
      toast(receipt.status === "next_question" ? "已送出，請接著答下一題"
        : receipt.idempotent ? "這項核准已處理" : "已送出決定");
  } catch (err) {
    if (!signingOut && state.current === id) toast("無法確認決定：" + err.message, true);
  } finally {
    deciding.delete(id);
    if (!signingOut) { renderCards(); renderApproval(); renderAwaiting(); renderHome(); loadSessions(); }
  }
}

// 跨 session 彙總:本機從 hub 計算 approval 數;借用機僅看授權 session,不讀全域 hub。
function renderAwaiting() {
  if (window.PocketSessionOps?.renderAwaiting()) return;
  const n = state.sessions.filter(actionable).length;
  const el = $("awaiting");
  $("awaiting-n").textContent = String(n);
  el.classList.toggle("hidden", n === 0);
  notifyAwaiting(n);
}

// 點徽章 → 跳到第一條在等的 session
function jumpToAwaiting() {
  if (window.PocketSessionOps?.toggleHub()) return;
  const s = state.sessions.find(actionable);
  if (s) openSession(s.id);
}

function subscribeCards(id, view) {
  let resyncing = false;
  function resync() {
    if (!currentView(view) || resyncing) return;
    resyncing = true;
    // A list refresh must not resubscribe with the expired cursor during snapshot backoff.
    state.snapshotView = null;
    if (state.stopStream) { state.stopStream(); state.stopStream = null; }
    setStreamHealth("正在同步", true);
    void loadCardSnapshot(id, view);
  }
  const url = () => "/app/v2/sessions/" + encodeURIComponent(id) +
              "/events?since_seq=" + state.latestSeq + "&profile=phone";
  state.stopStream = sseStream(url, state.token, {
    onEvent: (evt) => {
      if (!currentView(view)) return;
      const envelope = evt.data || {}, payload = envelope.data || {}, seq = envelope.seq;
      if (!Number.isSafeInteger(seq)) return;
      // seq 是**全域** event_log 序號:別的 session 的事件會在中間佔號,
      // 本 lane 看到的序號天生有洞。「不連號就 resync」= 永遠在重同步
      // (2026-11-10 機主實錘:進 session 卡死在「連線中斷,正在補接」)。
      // 正解同 app 端 TerminalCardStore:只要往前就收,洞是正常的;
      // 真正的斷層由 410/resync 協定負責。
      if (envelope.type === "ping") {
        // ping 帶全域尖端,僅用來推進重連游標,絕不觸發 resync。
        if (seq > state.latestSeq) state.latestSeq = seq;
        return;
      }
      if (seq <= state.latestSeq) return;
      if (envelope.type === "card.upsert" && payload.card) {
        upsertCard(payload.card);
        confirmEcho(id, [payload.card]);
      } else if (envelope.type === "session.status") {
        updateStatusChip(payload.phase, payload);
        reflectSessionStatus(id, payload.phase, payload);
        scheduleListRefresh();
      } else if (envelope.type === "turn") {
        // turn begin/end 是最早的忙/閒轉場訊號(session.status 是輪詢巡出來
        // 的,可能晚幾拍)。先翻狀態,之後的 status 事件再帶 label 蓋細節。
        if (payload.state === "begin") {
          updateStatusChip("run", { busy: true });
          reflectSessionStatus(id, "running");
        } else if (payload.state === "end") {
          updateStatusChip(payload.outcome === "failed" ? "failed" : "idle", {});
          reflectSessionStatus(id, payload.outcome === "failed" ? "failed" : "idle");
          scheduleListRefresh();
        }
      }
      state.latestSeq = seq;
    },
    onGone: resync,
    onOpen: () => { if (currentView(view)) setStreamHealth(""); },
    onError: () => { if (currentView(view)) setStreamHealth("連線中斷，正在補接", true); },
    onDenied: code => {
      if (!currentView(view)) return;
      state.stopStream = null;
      if (code === 401) void leaveConsole();
      else setStreamHealth("無權讀取");
    },
  });
}

function visibleReplyText(card) {
  if (!card || card.role === "user" || !PROSE_KINDS.has(card.kind || "text")) return "";
  const text = cardText(card);
  if (/^💭\s/u.test(text)) return "";
  return /<(?:details|think)\b/i.test(text)
    ? replySegments(text).filter(p => !p.label).map(p => p.text).join("") : text;
}

function upsertCard(card) {
  const i = state.cards.findIndex((c) => c.id === card.id);
  if (!cardScroll.follow && $("new-reply").hidden) {
    const reply = visibleReplyText(card);
    if (reply && reply !== visibleReplyText(state.cards[i])) cardScroll.replyView = state.view;
  }
  if (i >= 0) state.cards[i] = card; else state.cards.push(card);
  if (state.frameView === state.view) return;
  const view = state.frameView = state.view;
  requestAnimationFrame(() => {
    if (!currentView(view)) return;
    state.frameView = null; renderCards();
    if (cardScroll.replyView === view) {
      if (!cardScroll.follow) $("new-reply").hidden = false;
      cardScroll.replyView = null;
    }
  });
}

// 視覺卡(body.visual.blocks)的純文字萃取:複製/回覆/分享要的是「可貼走的文字」,
// 不是 HTML。人格(hermes)的回覆多是視覺卡 —— 文字住在 blocks / visual.fallback_text,
// 不在 body.text。少了這條,cardText 對人格訊息回空字串,三個動作全拿到空的 → 看似壞掉。
function visualText(visual) {
  if (!visual || typeof visual !== "object") return "";
  const fromBlocks = Array.isArray(visual.blocks) ? visual.blocks.map((b) => {
    if (!b || typeof b !== "object") return "";
    const type = String(b.type || "").toLowerCase();
    if (type === "text" || type === "markdown") return b.text || "";
    if (type === "html") return b.fallback_text || b.text || "";
    if (type === "link" || type === "file") return b.label || b.filename || b.url || b.download_url || "";
    if (type === "image") return b.alt || "";
    return "";
  }).filter(Boolean).join("\n").trim() : "";
  return fromBlocks || String(visual.fallback_text || "").trim();
}

function cardText(c) {
  const b = c.body || {};
  return b.text || b.fallback_text || b.typed_text ||
    (b.visual ? visualText(b.visual) : "") ||
    (typeof c.body === "string" ? c.body : "");
}

function safeHttpUrl(value) {
  try {
    const url = new URL(String(value || ""));
    return (url.protocol === "http:" || url.protocol === "https:") ? esc(url.href) : "";
  } catch (e) { return ""; }
}

// Typed visual replies are additive.  Keep HTML blocks as text so an old or
// compromised provider payload cannot turn the web console into an HTML sink.
function visualReplyHtml(c) {
  const visual = (c.body || {}).visual;
  if (!visual || !Array.isArray(visual.blocks)) return "";
  const blocks = visual.blocks.map((b) => {
    if (!b || typeof b !== "object") return "";
    const type = String(b.type || "").toLowerCase();
    if (type === "image") {
      const url = safeHttpUrl(b.url || b.download_url);
      return url ? '<img class="visual-image" loading="lazy" src="' + url +
        '" alt="' + esc(b.alt || "圖片") + '">' : "";
    }
    if (type === "link" || type === "file") {
      const url = safeHttpUrl(b.url || b.download_url);
      if (!url) return "";
      const label = esc(b.label || b.filename || (type === "file" ? "檔案" : "開啟連結"));
      return '<a class="visual-link" href="' + url +
        '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
    }
    if (type === "text" || type === "markdown" || type === "html") {
      const text = type === "html" ? (b.fallback_text || b.text || b.html) : b.text;
      if (!text) return "";
      if (type === "markdown" && window.PocketMarkdown)
        return '<div class="visual-text md">' + PocketMarkdown.render(text) + "</div>";
      return '<div class="visual-text">' + esc(text).replace(/\n/g, "<br>") + "</div>";
    }
    return "";
  }).filter(Boolean).join("");
  if (!blocks) return "";
  const fallback = visual.fallback_text ?
    '<div class="visual-fallback">' + esc(visual.fallback_text).replace(/\n/g, "<br>") + "</div>" : "";
  return '<div class="visual-reply">' + blocks + fallback + "</div>";
}

// 散文(agent 的 text/markdown 卡)走 md.js 全功能渲染;使用者訊息與等寬卡
// 只做「轉義 + 裸網址連結化 + 換行」—— 打什麼看到什麼,與手機版一致。
// md.js 沒載成功時退回舊的純轉義路徑,訊息永遠不會變成 HTML 水槽。
// agent 的明確附檔標記 [[attach:/路徑]] 只是給 bridge 看的信號,顯示時濾掉
// (檔案已另外掛成附件泡泡)——不然使用者會看到一串生的標記文字。媒體掃描讀的
// 是 body 原文、不經這裡,所以濾掉只影響「人看的」那層。
const ATTACH_MARKER_RE = /\[\[attach:[^\]\n]+\]\]/g;
function proseHtml(c, text) {
  text = String(text == null ? "" : text).replace(ATTACH_MARKER_RE, "").replace(/[ \t]+\n/g, "\n").trim();
  const md = window.PocketMarkdown;
  if (!md) return esc(text).replace(/\n/g, "<br>");
  if (c.role !== "user" && PROSE_KINDS.has(c.kind || "text"))
    return '<div class="md">' + md.render(text) + "</div>";
  return md.renderText(text);
}


// ─────────── P1-4:程式碼語法上色(工單 #30,2026-12-22)───────────
//
// highlight.js **收進 repo**(static/console/highlight.min.js,BSD-3-Clause,
// 來源與 SHA 見 highlight-LICENSE.txt),不掛 CDN:
//   ‧ Console 經 relay 服務,CSP 的 script-src 鎖 'self' —— CDN 本來就被擋。
//   ‧ Console 可能在離線/內網開(同一個理由讓 JetBrainsMono 也收進來了)。
//
// **惰性載入**:127 KB 不該在每次開頁時付,只有真的出現程式碼區塊才去拉。
// 失敗就安靜留在純文字 —— md.js 吐的本來就是 esc 過的可讀文字,上色是加分項
// 不是顯示前提,所以這裡刻意不報錯、不擋畫面。
//
// 主題不收 highlight.js 的 theme CSS,改在 style.css 把 .hljs-* 對到 console
// 自己的語意 token —— 收上游主題反而會與三個主題打架。
let hljsLoad = null;
function loadHighlighter() {
  if (window.hljs) return Promise.resolve(window.hljs);
  if (hljsLoad) return hljsLoad;
  hljsLoad = new Promise((resolve) => {
    const tag = document.createElement("script");
    tag.src = "/console/static/highlight.min.js";
    tag.async = true;
    tag.addEventListener("load", () => resolve(window.hljs || null));
    // 載不到(離線第一次 / 檔案被擋)→ 回 null,不是 reject:呼叫端不該為了
    // 「上色失敗」寫一條錯誤處理路徑,它本來就該什麼都不做。
    tag.addEventListener("error", () => resolve(null));
    document.head.appendChild(tag);
  });
  return hljsLoad;
}

// 掃 root 底下還沒上色的程式碼區塊並上色。重入安全:上過色的帶
// `data-hl` 標記,renderCards 的 keyed diff 重用節點時不會重複上色
//(重複上色會把 hljs 自己產生的 <span> 當成原始碼再解析一次)。
async function highlightCode(root) {
  const pending = (root || document).querySelectorAll(
    'pre.md-pre > code[class^="language-"]:not([data-hl])');
  if (!pending.length) return;
  const hljs = await loadHighlighter();
  if (!hljs) return;
  for (const el of pending) {
    if (el.dataset.hl) continue;          // await 期間可能已被別輪處理掉
    el.dataset.hl = "1";
    const lang = (el.className.match(/language-([\w+#.-]+)/) || [])[1];
    // 不認得的語言(例如 ```mermaid)→ 留純文字。hljs 的 auto-detect 在
    // 短片段上常猜錯,猜錯的上色比沒上色更誤導,所以**不開** auto。
    if (!lang || !hljs.getLanguage(lang)) continue;
    try {
      el.innerHTML = hljs.highlight(el.textContent, {language: lang,
                                                     ignoreIllegals: true}).value;
      el.classList.add("hljs");
    } catch (err) {
      reportConsoleError("highlightCode", err);   // 上色炸了不准吃掉原文
      el.textContent = el.textContent;            // 保底:原文原樣留著
    }
  }
}

function fmtBytes(n) {
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

// 卡片附件(bridge carddigest 掛的 body.attachments):圖片縮圖內嵌(經
// authed fetch → blob,見 hydrateCardMedia —— <img> 自己帶不了 Bearer),
// 其他檔案一列 chip。download_url 只認自家 /app/v2/artifacts/ 路徑,
// 不讓一張壞卡誘使 Console 把 token 打到任意位址。
function attachmentsHtml(c) {
  const atts = (c.body || {}).attachments;
  if (!Array.isArray(atts) || !atts.length) return "";
  const parts = atts.map((a) => {
    if (!a || typeof a !== "object") return "";
    const name = String(a.filename || String(a.path || "").split("/").pop() || "附件");
    const local = typeof a.download_url === "string" &&
      a.download_url.startsWith("/app/v2/artifacts/") ? a.download_url : "";
    const ext = safeHttpUrl(a.url || a.source_url);
    const size = fmtBytes(a.byte_size);
    if (local && /\.(md|markdown)$/i.test(name) && c.role !== "user")
      return '<button type="button" class="att-chip report-link" data-report-ref="' + esc(local) +
        '" title="閱讀報告">📄 ' + esc(name) + '</button>';
    if (a.kind === "image" && local && a.available !== false)
      return '<figure class="att-media"><img class="att-img" alt="' + esc(name) +
        '" data-src="' + esc(local) + '"><figcaption>' + esc(name) + "</figcaption></figure>";
    const icon = { image: "🖼️", video: "🎬", audio: "🎵" }[a.kind] || "📄";
    const label = icon + ' <span class="att-name">' + esc(name) + "</span>" +
      (size ? ' <small>' + size + "</small>" : "");
    if (local) return '<button type="button" class="att-chip" data-dl="' + esc(local) +
      '" data-name="' + esc(name) + '" title="下載">' + label + "</button>";
    if (ext) return '<a class="att-chip" href="' + ext +
      '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
    return '<span class="att-chip att-dead" title="' + esc(a.path || "來源未封存") + '">' +
      label + "</span>";
  }).filter(Boolean).join("");
  return parts ? '<div class="card-atts">' + parts + "</div>" : "";
}

function cardBodyHtml(c) {
  const visual = visualReplyHtml(c);
  const text = cardText(c);
  const body = c.body || {};
  // visual cards normally carry fallback_text but no duplicate plain text.
  const plain = body.text || body.typed_text || (typeof body === "string" ? body : "");
  const main = visual
    ? (plain ? '<div class="visual-plain">' + proseHtml(c, plain) + "</div>" : "")
    : proseHtml(c, text);
  return visual + main + attachmentsHtml(c);
}

// 已完成卡片的渲染結果不重算(交付 3):markdown 轉換只對「串流中的尾塊」
// 每個 delta 跑一次;final 卡以 id+內容簽名快取,重畫回合時直接取。
const bodyHtmlCache = new Map();
function cardBodyHtmlCached(c) {
  if (c.final === false) return cardBodyHtml(c);
  const atts = (c.body || {}).attachments;
  const sig = cardText(c) + "\x00" + (Array.isArray(atts) ? atts.length : 0);
  const hit = bodyHtmlCache.get(c.id);
  if (hit && hit.sig === sig) return hit.html;
  const html = cardBodyHtml(c);
  bodyHtmlCache.set(c.id, { sig, html });
  return html;
}

// ── 圖片/檔案的 authed 載入 ──────────────────────────────────────────────
// Borrowed browsers download through the current session's replay grant.
// Never send credentials to an attachment-supplied external URL.
function attachmentRequestUrl(url) {
  const match = /^\/app\/v2\/artifacts\/(med_[a-f0-9]{32})$/.exec(String(url || ""));
  if (!match) throw new Error("附件網址無效");
  if (!borrowed()) return url;
  if (!state.current) throw new Error("請先開啟對話");
  return "/app/v2/sessions/" + encodeURIComponent(state.current) +
    "/attachments?media_id=" + match[1];
}

async function attachmentBlob(url) {
  const r = await api(url, { cache: "no-store" });
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.blob();
}

// Image cache keys include session identity. Downloads always recheck access.
const mediaCache = new Map();
const MEDIA_CACHE_MAX = 48;
async function mediaBlobUrl(url) {
  url = attachmentRequestUrl(url);
  const hit = mediaCache.get(url);
  if (hit) return hit.promise;
  const promise = (async () => {
    return URL.createObjectURL(await attachmentBlob(url));
  })();
  mediaCache.set(url, { promise });
  if (mediaCache.size > MEDIA_CACHE_MAX) {
    const [oldKey, old] = mediaCache.entries().next().value;
    mediaCache.delete(oldKey);
    old.promise.then((u) => URL.revokeObjectURL(u), () => {});
  }
  try { return await promise; }
  catch (err) { mediaCache.delete(url); throw err; }
}

function hydrateCardMedia() {
  $("cards").querySelectorAll("img.att-img[data-src]").forEach((img) => {
    const url = img.dataset.src;
    delete img.dataset.src;
    mediaBlobUrl(url).then((blobUrl) => {
      if (!img.isConnected) return;
      img.addEventListener("load", () => {
        // 縮圖載入會長高:貼底閱讀中就跟著貼住,不要讓圖把對話頂歪。
        const el = $("cards");
        if (cardScroll.follow) { el.scrollTop = el.scrollHeight; cardScroll.top = el.scrollTop; }
      }, { once: true });
      img.src = blobUrl;
    }).catch(() => {
      img.closest(".att-media")?.classList.add("att-broken");
      img.alt = "圖片載入失敗";
    });
  });
}

async function downloadAttachment(url, name) {
  try {
    const blobUrl = URL.createObjectURL(await attachmentBlob(attachmentRequestUrl(url)));
    const a = document.createElement("a");
    a.href = blobUrl; a.download = name || "attachment";
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
  } catch (err) { toast("下載失敗:" + err.message, true); }
}

async function copyText(text, doneMsg) {
  try {
    if (navigator.clipboard && window.isSecureContext !== false)
      await navigator.clipboard.writeText(text);
    else {
      const ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    toast(doneMsg || "已複製");
  } catch (_) { toast("無法複製(瀏覽器不允許)", true); }
}

// 訊息動作列(交付 6):回覆=引用塞進輸入框;複製=原始文字;分享=系統分享
// (navigator.share),沒有就退「複製全文」。轉貼到別條 session 需要後端支
// 援,先不硬造。
function handleMessageAction(act, cardId) {
  const card = state.cards.find((c) => c.id === cardId);
  if (!card) { toast("這則訊息已不在目前視窗", true); return; }
  const text = typeof stripPasteWrap === "function" ? stripPasteWrap(cardText(card)) : cardText(card);
  if (act === "copy") { void copyText(text); return; }
  if (act === "reply") {
    if (!canUse("input")) { toast("這台電腦無法在此對話輸入", true); return; }
    // 手機版同款(2026-11-27 機主回報「塞輸入框很難操作」):引文掛在
    // composer 上方的小列,輸入框保持乾淨;送出時才組成 "> " blockquote
    // (wire 契約與 iOS composeWithQuote 一致,模型拿到的形狀不變)。
    const d = draftFor(state.current);
    const clean = typeof stripPasteWrap === "function" ? stripPasteWrap(text) : text;
    d.quote = clipPreview(clean.trim(), 600);   // grapheme 安全 + 省略號(棘輪 js-naked-truncation)
    showDraft(state.current);
    $("input").focus();
    return;
  }
  if (act === "share") {
    if (navigator.share) navigator.share({ text }).catch(() => {});
    else void copyText(text, "已複製全文(此瀏覽器無系統分享)");
  }
}

// ───────────────────────── 主題(與 App 的 PocketPalettes 同名同值)─────────────
// App 端三個 preset:pocket(預設,奶油暖底)/ white / dark。console 不能讀手機上
// 的選擇(不同裝置),所以本機記一份,預設與 App 預設相同。
const THEMES = ["pocket", "white", "dark"];
// 工單 #72:三個主題各自是一整套視覺語言(不只換色票),標籤跟著叫人話名。
const THEME_LABEL = { pocket: "本色", white: "工作台", dark: "指揮艙" };

function applyTheme(id) {
  const t = THEMES.includes(id) ? id : "pocket";
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("pocket-console-theme", t); } catch (e) {}
  // PWA 的狀態列/標題列顏色跟著主題走(standalone 模式下看得出來)。
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.content = getComputedStyle(document.documentElement)
      .getPropertyValue("--bg").trim() || "#FFF2D6";
  }
  const btn = $("theme-btn");
  if (btn) btn.title = "樣式:" + THEME_LABEL[t] + "（點擊切換:本色／工作台／指揮艙）";
  remermaidForTheme();    // 已畫出來的 mermaid 圖跟著換主題(P3-3)
}

function cycleTheme() {
  const now = document.documentElement.dataset.theme || "pocket";
  applyTheme(THEMES[(THEMES.indexOf(now) + 1) % THEMES.length]);
}

// 散文類 kind 用無襯線讀;其餘(工具輸出/diff/log)才等寬。
const PROSE_KINDS = new Set(["text", "markdown"]);

function cardTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  if (isNaN(d)) return "";
  const hhmm = String(d.getHours()).padStart(2, "0") + ":" +
               String(d.getMinutes()).padStart(2, "0");
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  return sameDay ? hhmm : (d.getMonth() + 1) + "/" + d.getDate() + " " + hhmm;
}

// 依 turn_id 把卡片收成一個個回合;turn_id 缺漏時以「連續同 role」退而求其次,
// 至少不會把一來一往黏成一整片。
function groupTurns(cards) {
  const turns = [];
  for (const c of cards) {
    const role = c.role === "user" ? "user" : "agent";
    const key = c.turn_id != null ? "t:" + c.turn_id : null;
    const last = turns[turns.length - 1];
    const sameTurn = last && last.role === role &&
                     (key != null ? last.key === key : last.key == null);
    if (sameTurn) last.cards.push(c);
    else turns.push({ key, role, cards: [c] });
  }
  return turns;
}

// ── 刀④:卡片流視窗化(長對話不整串進 DOM)─────────────────────────────
// 資料層(state.cards)永遠完整 —— 收據比對(confirmEcho)、已讀回報、純文字
// 保底都照舊讀全量;只有「畫出來的」範圍被限制在尾端一個視窗。視窗之外的
// 更早卡片摺進頂端一顆哨兵鈕:點擊展開一段,支援 IntersectionObserver 的
// 瀏覽器捲到頂也會自動展開(展開走翻頁的 prepend 錨定,不跳不閃)。
// 貼底跟讀時視窗收斂回上限 —— 長串流/深翻頁離開後,DOM 不永久變大。
const CARD_RENDER_MAX = 200, CARD_RENDER_CHUNK = 100;
let cardRenderFirstId = null;   // 視窗首卡錨(卡片 id,不是索引 —— 插入不漂移)
function orderedCards() { return state.cards.slice().sort((a, b) => (a.ts || 0) - (b.ts || 0)); }
function resetCardWindow() {
  const el = $("cards");
  cardRenderFirstId = null;
  if (el._olderIO) el._olderIO.disconnect();
  if (el._olderSentinel) el._olderSentinel.remove();
  el._olderIO = el._olderSentinel = null;
}
function revealOlderCards() {
  const ordered = orderedCards();
  const start = cardRenderFirstId ? ordered.findIndex((c) => c.id === cardRenderFirstId) : -1;
  if (start <= 0) return;
  cardRenderFirstId = ordered[Math.max(0, start - CARD_RENDER_CHUNK)].id;
  renderCards(true);   // 展開=向上補一段,沿用翻頁的捲動錨定
}
function olderSentinel(el) {
  if (!el._olderSentinel) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "cards-older"; b.dataset.key = "__older__";
    b.addEventListener("click", revealOlderCards);
    if (typeof IntersectionObserver === "function") {
      el._olderIO = new IntersectionObserver((entries) => {
        if (entries.some((x) => x.isIntersecting)) revealOlderCards();
      }, { root: el });
      el._olderIO.observe(b);
    }
    el._olderSentinel = b;
  }
  return el._olderSentinel;
}

const cardScroll = { follow: true, top: 0, replyView: null };
function trackCardScroll(el) {
  if (!el.clientHeight || el.scrollTop === cardScroll.top) return;
  cardScroll.top = el.scrollTop;
  // scrollTop can be fractional; this is rounding tolerance, not a follow zone.
  cardScroll.follow = el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
  if (cardScroll.follow) $("new-reply").hidden = true;
  window.PocketSessionOps?.scheduleRead();
}

function renderCards(prepending = false) {
  const el = $("cards");
  const oldHeight = el.scrollHeight, oldTop = el.scrollTop;
  trackCardScroll(el); // Native scrolling can precede its queued scroll event.
  const follow = !prepending && cardScroll.follow;
  const oldNodes = new Map(Array.from(el.children, n => [n.dataset.key, n]));
  oldNodes.delete("__older__");   // 哨兵自己管生滅,不走 keyed diff
  const firstVisible = follow ? null : Array.from(el.children).find(n =>
    n.getBoundingClientRect().bottom > el.getBoundingClientRect().top);
  const anchorTop = firstVisible?.getBoundingClientRect().top;
  if (!state.cards.length) { resetCardWindow(); el.innerHTML = '<div class="placeholder">（還沒有卡片）</div>'; return; }
  const ordered = orderedCards();
  // 視窗起點:跟著錨卡走(id,不隨插入漂移);貼底跟讀時收斂回上限,被翻走的
  // 舊卡退出 DOM。往上閱讀中(非 follow)絕不前移起點 —— 移了會把讀者腳下的
  // 列抽掉。
  let start = cardRenderFirstId ? ordered.findIndex((c) => c.id === cardRenderFirstId) : -1;
  if (start < 0) start = Math.max(0, ordered.length - CARD_RENDER_MAX);
  if (follow) start = Math.max(start, ordered.length - CARD_RENDER_MAX);
  cardRenderFirstId = ordered.length > start ? ordered[start].id : null;
  let cursor = el.firstElementChild;
  if (cursor && cursor === el._olderSentinel) cursor = cursor.nextElementSibling;
  for (const turn of groupTurns(ordered.slice(start))) {
    const key = turn.cards[0].id;
    const node = oldNodes.get(key) || document.createElement("div");
    oldNodes.delete(key);
    node.className = "turn " + turn.role; node.dataset.key = key;
    if (!node._cards || turn.cards.length !== node._cards.length ||
        turn.cards.some((c, i) => node._cards[i] !== c)) {
      // 串流 delta 走尾塊快修;結構變了(新卡、分段、visual)才整回合重建。
      if (!patchStreamingTail(turn, node)) renderTurnContent(turn, node);
      node._cards = turn.cards;
      // 內容重建了 → 數學式要重算。記號掛在 .turn 的 dataset 上,而 innerHTML
      // 重建只換掉子節點、不會動 dataset,不清就等於這個回合從此沒有數學式。
      delete node.dataset.math;
    }
    if (node !== cursor) el.insertBefore(node, cursor);
    cursor = node.nextElementSibling;
  }
  for (const n of oldNodes.values()) n.remove();
  // 頂端哨兵:只在還有被折疊的更早卡片時存在,文案帶數量(不靜默吃掉)。
  if (start > 0) {
    const b = olderSentinel(el);
    b.textContent = "顯示更早的 " + start + " 則訊息";
    if (el.firstChild !== b) el.insertBefore(b, el.firstChild);
  } else if (el._olderSentinel) {
    if (el._olderIO) el._olderIO.disconnect();
    el._olderSentinel.remove();
    el._olderIO = el._olderSentinel = null;
  }
  if (follow) el.scrollTop = el.scrollHeight;
  else if (firstVisible?.isConnected) el.scrollTop += firstVisible.getBoundingClientRect().top - anchorTop;
  else if (prepending) el.scrollTop = oldTop + el.scrollHeight - oldHeight;
  cardScroll.top = el.scrollTop; // Our anchor correction is not a reader gesture.
  hydrateCardMedia();
  void highlightCode($("cards"));   // 程式碼上色:惰性、失敗就留純文字
  void renderDiagrams($("cards"));  // ```mermaid → SVG(P3-3):惰性、失敗就留原始碼
  void renderMath($("cards"));      // $…$ → KaTeX(P3-3):惰性、失敗就留原文
  window.PocketSessionOps?.scheduleRead();
}

function setStreamHealth(label, working = false) {
  const el = $("stream-health");
  el.textContent = label; el.classList.toggle("working", working);
}
function statusText(phase, meta = {}) {
  const queue = Number.isSafeInteger(meta.queue_depth) && meta.queue_depth > 0 ? meta.queue_depth : 0;
  if (meta.locked) return meta.lock_message || ("被佔用" + (queue ? " · " + queue + " 則訊息排隊中" : ""));
  let text = PHASE_LABEL[phase] || phase || "狀態未知";
  if (queue) text += " · " + queue + " 則訊息排隊中";
  const reset = activityTime(meta.usage_limit_reset_at);
  if (phase === "usage_limited" && reset) text += " · " + activityFormat.format(reset) + " 重置";
  return text;
}
function updateStatusChip(phase, meta = {}) {
  meta = meta || {};
  const wasBusy = state.busy;                 // 完成偵測:忙 → 不忙 = 這回合做完了
  const chip = $("sh-status");
  const locked = !!meta.locked;
  const label = statusText(phase, meta);
  const g = phaseGlyph(phase, locked);
  chip.textContent = (g ? g + " " : "") + label;
  chip.className = "status-chip st-" + (locked ? "locked" : phase || "idle");
  state.statusRevision = (state.statusRevision || 0) + 1;
  state.statusMeta = meta;
  state.phase = phase || "idle";
  state.busy = ["run", "running", "busy", "dispatching"].includes(phase);
  chip.classList.toggle("working", state.busy && !locked);
  $("interrupt").classList.toggle("hidden", !state.busy || !canUse("interrupt"));
  // 交付 4:輕量活動列。busy / 排隊中都算「在忙」;phase label(bridge 的
  // 人話 label,例如「正在執行 Read…」)有就用,elapsed 以 busy_since 起算。
  state.statusLabel = (typeof meta.label === "string" && meta.label) || "";
  state.statusDetail = label;
  state.activityShimmer = !!state.statusLabel && state.busy && !locked;
  const working = !locked && (state.busy || phase === "queued");
  if (working) {
    const since = activityTime(meta && meta.busy_since);
    if (since) busyStartAt = since;
    else if (!busyStartAt) busyStartAt = Date.now();
  } else busyStartAt = 0;
  syncBusyBar(working);
  // 閒下來就放行押著的訊息 —— 與 App 的 drainNext 同一個位置、同一套判斷
  // (讀的是畫面上那個忙碌狀態,不是另一份)。drainQueue 自己擋 locked 與重入。
  if (!working) void drainQueue(state.current);
  // 回合完成(忙→不忙、非鎖定、非需你處理):完成音＋通知(分頁隱藏才發通知)。
  if (wasBusy && !state.busy && !locked && phase !== "needs_input" && phase !== "waiting_approval") {
    resetForceStop();                         // 停止已自然達成,收掉強制停止升級
    soundDone();
    maybeNotify("回合完成", currentSession()?.title ? (currentSession().title + " 已完成") : "工作已完成");
  }
  // 限額:排一個「重置時提醒可以繼續了」(對齊手機的 Resume;真正自動續跑需後端)。
  if (phase === "usage_limited") {
    const reset = activityTime(meta.usage_limit_reset_at);
    if (reset && reset !== usageResumeAt) {
      usageResumeAt = reset;
      clearTimeout(usageResumeTimer);
      const ms = reset - Date.now();
      if (ms > 0 && ms < 6 * 3600 * 1000) usageResumeTimer = setTimeout(() => {
        soundNeedsInput();
        maybeNotify("可以繼續了", "用量限額已重置,這條可以恢復執行");
      }, ms);
    }
  } else if (usageResumeAt) { usageResumeAt = 0; clearTimeout(usageResumeTimer); usageResumeTimer = null; }
}
let usageResumeTimer = null, usageResumeAt = 0;

let busyTimer = null, busyStartAt = 0, busyShowTimer = null, busyHideTimer = null, busySession = null;
function syncBusyBar(on) {
  const bar = $("workbar");
  on = !!on && !!state.current && !signingOut;
  const hide = () => {
    clearInterval(busyTimer); busyTimer = null;
    bar.classList.add("hidden");
    $("workbar-label").classList.remove("activity-shimmer");
  };
  if (busySession !== state.current || signingOut) {
    clearTimeout(busyShowTimer); busyShowTimer = null;
    clearTimeout(busyHideTimer); busyHideTimer = null;
    hide(); busySession = state.current;
  }
  if (!on) {
    clearTimeout(busyShowTimer); busyShowTimer = null;
    clearInterval(busyTimer); busyTimer = null;
    $("workbar-label").classList.remove("activity-shimmer");
    if (!bar.classList.contains("hidden") && !busyHideTimer) {
      busyHideTimer = setTimeout(() => { busyHideTimer = null; hide(); }, 300);
    }
    return;
  }
  clearTimeout(busyHideTimer); busyHideTimer = null;
  const tick = () => {
    const detail = state.statusMeta?.queue_depth > 0 ? state.statusDetail : "";
    $("workbar-label").textContent = [state.statusLabel, detail].filter(Boolean).join(" · ") ||
      (state.phase === "queued" ? "已排入佇列…" : "Agent 工作中…");
    $("workbar-label").classList.toggle("activity-shimmer", state.activityShimmer);
    const secs = Math.max(0, Math.round((Date.now() - busyStartAt) / 1000));
    $("workbar-elapsed").textContent = secs >= 60
      ? Math.floor(secs / 60) + " 分 " + (secs % 60) + " 秒" : secs + " 秒";
  };
  const show = () => {
    busyShowTimer = null;
    bar.classList.remove("hidden"); tick();
    if (!busyTimer) busyTimer = setInterval(tick, 1000);
  };
  if (!bar.classList.contains("hidden")) show();
  else if (!busyShowTimer) busyShowTimer = setTimeout(show, 1500);
}

// 別的客戶端(手機)發起的回合也要亮:per-session 事件一到,先就地改掉
// 列表裡那一列的狀態再排程抓清單,不等 800ms debounce。
function reflectSessionStatus(id, phase, meta) {
  const s = state.sessions.find((x) => x.id === id);
  if (!s || !phase) return;
  if (meta) s.meta = {...s.meta, ...meta};
  else if (s.status === phase) return;
  s.status = phase;
  s._statusRevision = state.statusRevision;
  renderSessions(); renderHome();
}

// ───────────────────────── 送出 / 中斷 ─────────────────────────
function showDraft(id) {
  if (signingOut || state.current !== id) return;
  const d = draftFor(id), pending = d.pending;
  $("input").value = d.text;
  $("input").readOnly = !!pending;
  $("attach").disabled = !!pending;
  $("send").disabled = !!pending || d.reading > 0;
  const qb = $("quote-bar");
  if (qb) {
    qb.classList.toggle("hidden", !d.quote);
    $("quote-text").textContent = d.quote;
  }
  $("delivery").classList.toggle("hidden", !d.notice);
  $("delivery-text").textContent = d.notice;
  $("delivery-text").classList.toggle("working", ["checking","sending","verifying"].includes(pending?.phase));
  $("check-delivery").hidden = !pending || pending.phase !== "unknown";
  // 「重新送出」只在送達狀態不明時出現 —— 帶同一個 client_id,主機端有
  // (session, client_id) 冪等閘,第一次其實有送到的話只會回放結果、不會執行兩次。
  $("retry-delivery").hidden = !pending || pending.phase !== "unknown";
  // 自動確認(verifying)期間查詢鈕不用出(機器正在查),但「結束追蹤」要
  // 可按,讓使用者在等待間隔及網路查詢期間都能退出。
  $("forget-delivery").hidden = !pending || !["unknown", "verifying"].includes(pending.phase);
  renderAtts(); autosize();
}

function finishInput(id, d, notice) {
  d.pending = null; d.text = ""; d.atts = []; d.notice = notice; d.quote = "";
  showDraft(id);
}

// 佇列:忙碌時押在 console 這一端,而不是直接丟進主機的佇列。
//
// 機主 2027-01-02 回報:「排入佇列都不知道啥時才會真的排進去,然後正在佇列的
// 訊息也看不見」。根因是兩種佇列被混成同一句話:
//   ‧ 主機佇列 —— 以前 console 的唯一行為。POST 出去、bridge 回 `queued`,
//     訊息已經在主機手上 → 看不見,**也取消不掉**。App 的 QueuedStrip 對人格
//     那條線同樣只傳 nil(不給取消鈕),就是這個理由:「client 無法安全取消」。
//   ‧ 本機佇列 —— App 的 CC / CX 走的路:忙碌時不往對面貼字,押在 client 端
//     (StudioSendLedger 的 `.queuedLocal`),閒下來再一則一則放行。押著的東西
//     看得見、取消得掉。
// console 照抄第二種。第一種保留成「立刻送出」那顆鈕 —— 按下去就是交給主機,
// 而且**講明按了之後不能取消**,而不是讓人在不知情的狀況下掉進去。
//
// 附件不押:`d.atts` 是 data URL(單檔可到 8MB),押著就得進 localStorage,
// 會撐爆配額。帶附件的訊息維持舊行為直送主機佇列 —— 比「押著但重新整理就
// 沒了」誠實。
const QUEUE_KEY = "pocket-console-queue";
const QUEUE_MAX = 20;                  // 每條 session 的押件上限(防呆,不是配額)
const QUEUE_TEXT_MAX = 20000;          // 單則上限;超過就不押(localStorage 配額)
const holdQueues = new Map();          // session id → [{cid, content, text, at}]
const draining = new Set();            // 正在放行的 session(防重入)
let holdQueuesLoaded = false;

// 押件只存純文字,所以整份放 localStorage 是安全的;讀失敗就當沒有(壞掉的
// 快取不該讓整個 console 開不起來)。
function loadHoldQueues() {
  if (holdQueuesLoaded) return;
  holdQueuesLoaded = true;
  try {
    const raw = JSON.parse(localStorage.getItem(QUEUE_KEY));
    if (!raw || typeof raw !== "object") return;
    for (const [id, items] of Object.entries(raw)) {
      if (!Array.isArray(items)) continue;
      const clean = items.filter(it => it && typeof it.cid === "string"
        && typeof it.content === "string").slice(0, QUEUE_MAX);
      if (clean.length) holdQueues.set(id, clean);
    }
  } catch (_) { /* 壞掉的快取 = 沒有佇列 */ }
}

function saveHoldQueues() {
  try {
    const out = {};
    for (const [id, items] of holdQueues) if (items.length) out[id] = items;
    if (Object.keys(out).length) localStorage.setItem(QUEUE_KEY, JSON.stringify(out));
    else localStorage.removeItem(QUEUE_KEY);
  } catch (_) { /* 配額滿/隱私模式:佇列退回只活在這個分頁,功能照舊 */ }
}

function queueFor(id) {
  loadHoldQueues();
  if (!holdQueues.has(id)) holdQueues.set(id, []);
  return holdQueues.get(id);
}
function queueDepth(id) { return id ? queueFor(id).length : 0; }

// 人話要回答的是「什麼時候才會真的送出去」,不是「有東西在排隊」。
function queueLabel(n) {
  if (n <= 0) return "";
  return n > 1
    ? "已押著 " + n + " 則 · 這輪執行完依序送出"
    : "已押著 1 則 · 這輪執行完才送出";
}

// 押不押得住:只有「看得到狀態而且正在忙」的那條 session 才押。帶附件、
// 被別人佔用(locked)、不是當前這條 → 維持舊行為直送。
function shouldHold(id, hasAtts) {
  if (!id || hasAtts) return false;
  if (id !== state.current) return false;
  if (state.statusMeta && state.statusMeta.locked) return false;
  return state.busy === true || state.phase === "queued";
}

// 回傳 false = 沒押住(上限/太長),呼叫端要退回直送,不能靜默吃掉。
function holdMessage(id, item) {
  const q = queueFor(id);
  if (q.length >= QUEUE_MAX) return false;
  if (typeof item.content !== "string" || item.content.length > QUEUE_TEXT_MAX) return false;
  q.push(item);
  saveHoldQueues();
  return true;
}

// cid 省略 = 整條清空。回傳真的被取消的則數(呼叫端用來決定要不要出提示)。
function cancelQueued(id, cid) {
  const q = queueFor(id);
  const before = q.length;
  if (cid === undefined) q.length = 0;
  else {
    const i = q.findIndex(it => it.cid === cid);
    if (i >= 0) q.splice(i, 1);
  }
  if (q.length !== before) saveHoldQueues();
  return before - q.length;
}

function takeNextQueued(id) {
  const q = queueFor(id);
  const item = q.shift();
  if (item) saveHoldQueues();
  return item || null;
}

// 押著的訊息要**看得見**。刻意不塞進卡片流:那條路是 keyed diff 的熱路徑
// (renderCards 會把任何不在 key 表裡的節點移掉),而且押件根本不是主機的卡片,
// 混進去等於在逐字稿裡偽造一則還沒發生的訊息。放在輸入框正上方,跟 App 的
// QueuedStrip 同一個位置、同一套說法。
function renderQueue() {
  const box = $("queued");
  if (!box) return;
  const id = state.current;
  const items = id ? queueFor(id) : [];
  box.classList.toggle("hidden", !items.length);
  if (!items.length) return;
  $("queued-label").textContent = queueLabel(items.length);
  const list = $("queued-list");
  list.innerHTML = items.map((it, i) =>
    '<li class="queued-item"><span class="queued-n">' + (i + 1) + "</span>" +
    '<span class="queued-text" title="' + esc(it.content) + '">' + esc(it.content) + "</span>" +
    '<button type="button" class="queued-x" data-cid="' + esc(it.cid) +
    '" title="取消這則" aria-label="取消這則">×</button></li>').join("");
  list.querySelectorAll(".queued-x").forEach((b) =>
    b.addEventListener("click", () => {
      if (cancelQueued(id, b.dataset.cid)) toast("已取消 1 則(沒有送出去)");
      renderQueue();
    }));
}

// 閒下來放行押著的訊息,一次一則。`force` = 使用者按了「立刻送出」,不等閒置
// (等於明示改走主機佇列)。
//
// 為什麼「送達狀態不明」就停:那一則可能其實已經在對面跑了,這時再放行第二則
// 會把順序弄反,而且使用者正被問「要不要重送」。停下來等人決定。
async function drainQueue(id, force = false) {
  if (!id || signingOut || draining.has(id) || !queueDepth(id)) return;
  if (!canUse("input")) return;
  draining.add(id);
  try {
    const d = draftFor(id);
    while (queueDepth(id)) {
      if (d.pending || d.reading) break;
      if (!force && (id !== state.current || state.busy || state.phase === "queued"
                     || (state.statusMeta && state.statusMeta.locked))) break;
      const item = takeNextQueued(id);
      if (!item) break;
      renderQueue();
      const p = { cid: item.cid, phase: "sending", startedAt: Date.now(), content: item.content };
      d.pending = p; d.notice = "送出中…"; showDraft(id);
      await postInput(id, d, p);
      if (d.pending === p) break;   // 還在追蹤(狀態不明)→ 不疊第二則
    }
  } finally {
    draining.delete(id);
    renderQueue();
  }
}

// 「立刻送出」:把押著的全部交給主機排隊。必須先講明代價 —— 進了主機佇列就
// 取消不掉了(這正是本機佇列存在的理由),所以這裡問一次再動手。
function flushQueue() {
  const id = state.current;
  const n = queueDepth(id);
  if (!n) return;
  if (!confirm("立刻把這 " + n + " 則交給主機排隊?\n\n主機會在目前這輪之後依序執行。"
             + "交出去之後就**不能再取消**（只能中斷執行中的那一輪）。")) return;
  void drainQueue(id, true);
}

function confirmEcho(id, cards) {
  const d = draftFor(id);
  if (d.pending && cards.some(c => c.role === "user" && c.body?.client_id === d.pending.cid)) {
    finishInput(id, d, "主機已收到");
    return true;
  }
  return false;
}

async function checkDelivery() {
  const id = state.current, d = draftFor(id), p = d.pending;
  if (!p || p.phase !== "unknown") return;
  p.phase = "checking"; d.notice = "正在查詢送達紀錄…"; showDraft(id);
  try {
    const snap = await apiJSON("/app/v2/sessions/" + encodeURIComponent(id) + "/cards?limit=100",
      { signal: AbortSignal.timeout(15000), cache: "no-store" });
    if (d.pending !== p || confirmEcho(id, snap.cards || [])) return;
    d.notice = "目前未找到收據，可按「重新送出」（同一識別碼，不會重複執行）。";
  } catch (_) {
    if (d.pending !== p) return;
    d.notice = "暫時無法確認送達。未重新送出。";
  }
  p.phase = "unknown"; showDraft(id);
}

async function sendInput(text) {
  const id = state.current;
  if (!id || signingOut || !canUse("input")) return;
  const d = draftFor(id);
  if (d.atts.length && !canUse("attachments")) { toast("這條對話不允許附件，請先移除", true); return; }
  if (d.pending || d.reading || (!text.trim() && !d.atts.length && !d.quote)) return;
  d.text = text;
  // 引文在送出這一刻才接上(與 iOS composeWithQuote 同形:blockquote+空行+正文);
  // d.text 永遠只存使用者打的字,失敗重試時輸入框不會長出引文牆。
  const content = d.quote
    ? d.quote.split("\n").map((l) => "> " + l).join("\n") + (text.trim() ? "\n\n" + text : "")
    : text;
  if (!navigator.onLine) { d.notice = "目前離線，訊息尚未送出"; showDraft(id); return; }
  const cid = crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(
    new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
  // 忙碌中 → 押在這一端(看得見、取消得掉),而不是丟進主機佇列。押不住
  // (到上限/太長)就退回直送,並說清楚為什麼 —— 靜默直送才是原本那個坑。
  if (shouldHold(id, d.atts.length > 0)) {
    if (holdMessage(id, { cid, content, at: Date.now() })) {
      d.text = ""; d.quote = "";
      d.notice = "已押著,這輪執行完才送出(可取消)";
      showDraft(id); renderQueue();
      return;
    }
    toast("本機佇列已滿或這則太長,改為直接交給主機排隊(不能取消)", true);
  }
  // content(含引文)掛在 pending 上 —— 「重新送出」要帶**同一份**組好的內容,
  // 不能在重送時從 d.quote 重組(使用者可能已清掉引文列)。
  const p = { cid, phase: "sending", startedAt: Date.now(), content };
  d.pending = p; d.notice = "送出中…"; showDraft(id);
  await postInput(id, d, p);
}

// 實際把草稿 POST 出去。sendInput(第一次)與 retryDelivery(重送)共用 ——
// 兩者帶**同一個** client_id,主機端的 (session, client_id) 冪等閘保證不會執行兩次。
async function postInput(id, d, p) {
  try {
    const r = await api("/app/v2/sessions/" + encodeURIComponent(id) + "/input", {
      method: "POST", headers: { "Content-Type": "application/json" },
      signal: AbortSignal.timeout(90000),
      body: JSON.stringify({ content: p.content, client_id: p.cid, ...(d.atts.length ? { attachments: d.atts } : {}) }),
    });
    const ack = await r.json();
    if (d.pending !== p) return; // SSE may acknowledge first, freeing the next draft.
    if ([400, 403, 404, 413, 422].includes(r.status) && ack.error?.code) {
      d.pending = null; d.notice = "主機拒絕送出：" + (ack.error.message || r.status);
      showDraft(id); return;
    }
    if (!r.ok || ack.ok !== true || (ack.session_id && ack.session_id !== id)) throw new Error();
    finishInput(id, d, ack.queued || ack.delivery === "queued" ? "已排入佇列" : "主機已收到");
  } catch (_) {
    if (d.pending !== p) return;
    // POST 逾時/斷線 ≠ 沒送到 —— CC 的投遞走 tmux,慢起來會超過 90s,而指令
    // 其實已經在跑(2026-11-13 機主回報「多次送出好像沒成功」,就是每次都
    // 被丟進手動確認)。所以先**自動**查收據(憑 client_id 比對),三次都
    // 找不到才降級成手動的「查詢送達/結束追蹤/重新送出」。
    autoVerifyDelivery(id, d, p);
  }
}

// 「重新送出」:主機忙碌(執行中)時 POST 走 tmux 常拖過 90s 逾時,訊息會卡在
// 「狀態不明」。這顆鈕用**原本那個** client_id 再送一次 —— 10 分鐘內主機只會
// 回放第一次的結果(或繼續排隊),不會把指令執行兩次;超過去重時限才需要人判斷。
async function retryDelivery() {
  const id = state.current, d = draftFor(id), p = d.pending;
  if (!p || p.phase !== "unknown") return;
  const ageMin = (Date.now() - (p.startedAt || Date.now())) / 60000;
  if (ageMin > 9 && !confirm(
    "距第一次送出已超過主機的去重時限（10 分鐘）。若第一次其實已送達，重新送出會執行兩次。\n建議先按「確認送達」查一次。仍要重新送出？")) return;
  p.phase = "sending"; d.notice = "重新送出中…（同一識別碼，不會重複執行）"; showDraft(id);
  await postInput(id, d, p);
}

/// 送出結果不明時的自動確認:2s/8s/20s 三次查收據,中間使用者仍可「結束追蹤」。
async function autoVerifyDelivery(id, d, p) {
  p.phase = "verifying";
  for (const wait of [2000, 8000, 20000]) {
    d.notice = "連線不穩，正在確認送達…(可按「結束追蹤」放棄等待)"; showDraft(id);
    await new Promise(r => setTimeout(r, wait));
    if (d.pending !== p) return;          // SSE 收據先到、或使用者已結束追蹤
    try {
      const snap = await apiJSON("/app/v2/sessions/" + encodeURIComponent(id) + "/cards?limit=100",
        { signal: AbortSignal.timeout(15000), cache: "no-store" });
      if (d.pending !== p) return;
      if (confirmEcho(id, snap.cards || [])) return;   // 找到收據 → 解鎖,結案
    } catch (_) { if (d.pending !== p) return; }
  }
  p.phase = "unknown";
  d.notice = "送達狀態不明。可「重新送出」（同一識別碼，不會重複執行）、「確認送達」或「結束追蹤」。";
  showDraft(id);
}

// 「停止沒反應」的沉默失敗現形(t3code #1 病:silent failure):按了中斷後若 6 秒
// 仍在忙 → 把按鈕升級成「強制停止」,讓使用者看得到「剛剛那下沒生效」,再按一次
// 會再送一次中斷(目前沒有獨立 force 端點,重送是 best-effort,但至少不再靜默)。
let forceStopTimer = null, interruptBaseText = "";
function armForceStop() {
  const btn = $("interrupt"); if (!btn) return;
  if (!interruptBaseText) interruptBaseText = btn.textContent || "中斷";
  clearTimeout(forceStopTimer);
  forceStopTimer = setTimeout(() => {
    if (!state.busy) return;                 // 已經停了 → 不升級
    btn.classList.add("force");
    btn.textContent = "強制停止";
    toast("停止沒反應?再按一次強制停止", true);
  }, 6000);
}
function resetForceStop() {
  clearTimeout(forceStopTimer); forceStopTimer = null;
  const btn = $("interrupt");
  if (btn && interruptBaseText) { btn.classList.remove("force"); btn.textContent = interruptBaseText; }
}

async function interrupt() {
  if (!state.current || !canUse("interrupt")) return;
  try {
    const r = await api("/app/v2/sessions/" + encodeURIComponent(state.current) + "/interrupt", { method: "POST" });
    if (r.status === 409) { toast("目前沒有進行中的回合"); resetForceStop(); return; }
    if (!r.ok) throw new Error("HTTP " + r.status);
    toast($("interrupt").classList.contains("force") ? "已再送出強制中斷" : "已送出中斷");
    armForceStop();                          // 盯 6 秒,沒停下來就現形
  } catch (err) { toast("中斷失敗:" + err.message, true); }
}

// ───────────────────────── UI 小工具 ─────────────────────────
function setConn(ok, text) {
  $("conn").className = "conn " + (ok ? "ok" : "bad");
  $("conn-text").textContent = text;
}
// 顯示用的截斷:按 **code point**,而且被截到了就留省略號。
// 為什麼不直接 `.slice(0, n)` —— 那是按 UTF-16 code unit 切,emoji 與
// surrogate pair 會被切成半個字(畫面出現 ``);而沒有省略號的話,使用者
// 看不出來是「被截斷」還是「本來就這麼短」。`tail` 給檔名之類不該帶省略號的
// 場合用。
function clipText(value, max, tail = "…") {
  const cps = Array.from(String(value == null ? "" : value));
  return cps.length > max ? cps.slice(0, Math.max(0, max - tail.length)).join("") + tail
    : cps.join("");
}
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function toast(msg, error = false) {
  const t = $("toast");
  // Keep failures until dismissed; a later success must not erase them.
  if ([...t.children].some(n => n.dataset.message === msg)) return;
  const row = document.createElement("div");
  row.className = "toast-item" + (error ? " toast-error" : "");
  row.dataset.message = msg;
  const text = document.createElement("span"); text.textContent = msg;
  const close = document.createElement("button");
  close.type = "button"; close.className = "icon-btn"; close.textContent = "×";
  close.setAttribute("aria-label", "關閉通知"); close.title = "關閉通知";
  const dismiss = () => {
    const hadFocus = row.contains(document.activeElement);
    row.remove(); t.classList.toggle("hidden", !t.children.length);
    if (hadFocus) {
      const next = t.querySelector("button");
      if (next) next.focus(); else if (state.current) focusComposer(); else $("home-q").focus({preventScroll:true});
    }
  };
  close.addEventListener("click", dismiss);
  row.append(text, close); t.append(row); t.classList.remove("hidden");
  if (!error) setTimeout(dismiss, 3000);
}
function autosize() {
  const ta = $("input"); ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 160) + "px";
}

// ───────────────────────── 綁定 + 啟動 ─────────────────────────
function wire() {
  window.PocketSessionOps?.init();
  window.PocketReports?.init({api, copy: copyText});
  $("session-reports").addEventListener("click", () => window.PocketReports?.open(state.current));
  // Safari's software keyboard shrinks the visual, not the layout viewport.
  const fitViewport = () => {
    if (mobileConsole() && window.visualViewport?.scale === 1)
      $("app").style.setProperty("--app-height", window.visualViewport.height + "px");
    else $("app").style.removeProperty("--app-height");
  };
  window.visualViewport?.addEventListener("resize", fitViewport);
  window.addEventListener("resize", fitViewport); fitViewport();
  $("new-reply").addEventListener("click", () => {
    const el = $("cards");
    el.scrollTop = el.scrollHeight;
    cardScroll.top = el.scrollTop;
    cardScroll.follow = true;
    $("new-reply").hidden = true;
    el.focus({preventScroll:true});
  });
  $("cards").addEventListener("scroll", e => trackCardScroll(e.currentTarget), { passive: true });
  // 訊息區的互動全走事件代理:卡片每次重畫都換節點,逐顆綁太浪費。
  $("cards").addEventListener("click", (e) => {
    const report = e.target.closest("[data-report-ref]");
    if (report) { void window.PocketReports?.open(state.current, report.dataset.reportRef); return; }
    const srcBtn = e.target.closest(".md-diagram-src");
    if (srcBtn) {          // 圖表的「原始碼」:折疊的是原本那個 .md-code 區塊
      const box = srcBtn.closest(".md-diagram")?.nextElementSibling;
      if (box?.classList.contains("md-code")) box.classList.toggle("md-code-folded");
      return;
    }
    const copy = e.target.closest(".md-copy");
    if (copy) {
      const code = copy.closest(".md-code")?.querySelector("code");
      if (code) void copyText(code.textContent, "已複製程式碼");
      return;
    }
    const act = e.target.closest(".msg-act");
    if (act) {
      const id = act.closest(".msg-actions")?.dataset.card;
      if (id) handleMessageAction(act.dataset.act, id);
      return;
    }
    // 卡片流裡的放行鍵(transcript.js approvalCardHtml)。identity 全部從卡片
    // 的 data- 屬性讀 —— 刻意不回頭查 state.sessions,那條路斷掉正是這顆鍵
    // 存在的理由。
    const apBtn = e.target.closest(".apc-actions .ap-btn[data-approve-key]");
    if (apBtn) {
      const box = apBtn.closest(".apc-actions");
      const qi = box?.dataset.qindex;
      void decideFromCard(box?.dataset.approval, qi === "" || qi === undefined ? null : Number(qi),
                          apBtn.dataset.approveKey, apBtn);
      return;
    }
    const img = e.target.closest("img.att-img");
    if (img && img.src) { window.open(img.src, "_blank", "noopener"); return; }
    const chip = e.target.closest(".att-chip[data-dl]");
    if (chip) void downloadAttachment(chip.dataset.dl, chip.dataset.name);
  });
  $("earlier-cards").addEventListener("click", loadOlderCards);
  $("remember-work").addEventListener("change", e => {
    if (e.target.checked) rememberWork(state.current);
    else if (personalDevice()) forgetWork();
    syncControls();
  });
  $("back-home").addEventListener("click", showHome);
  $("all-work").addEventListener("click", openPalette);
  $("home-refresh").addEventListener("click", () => loadSessions(true));
  $("home-q").addEventListener("input", renderHome);
  $("handoff").addEventListener("click", e => {
    const row = e.target.closest(".work-row");
    if (row) openSession(row.dataset.id);
  });
  $("logout").addEventListener("click", () => leaveConsole(true));
  $("retry-logout").addEventListener("click", () => leaveConsole());
  window.addEventListener("storage", e => {
    if (e.key === LOGOUT_EVENT && state.token) void leaveConsole();
    if (e.key === RESUME_KEY || e.key === TOKEN_KEY) syncControls();
  });
  window.addEventListener("pagehide", e => { if (e.persisted) $("app").classList.add("hidden"); });
  window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
  $("refresh").addEventListener("click", () => loadSessions(true));
  $("sess-q").addEventListener("input", (e) => { state.listQuery = e.target.value.trim(); renderSessions(); });
  $("sess-filters").addEventListener("click", (e) => {
    const chip = e.target.closest(".sf-chip");
    if (!chip) return;
    state.listFilter = chip.dataset.filter || "all";
    $("sess-filters").querySelectorAll(".sf-chip").forEach((c) =>
      c.classList.toggle("active", c === chip));
    renderSessions();
  });
  $("sess-groups")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".sf-chip");
    if (chip) setGroupMode(chip.dataset.group === "folder" ? "folder" : "provider");
  });
  setGroupMode(groupMode());        // 還原上次的分組方式(chip 的 active 也要對)
  $("folder-pick-close")?.addEventListener("click", () => $("folder-pick").close());
  $("sc-close").addEventListener("click", hideShortcuts);
  $("shortcuts").addEventListener("click", (e) => { if (e.target.id === "shortcuts") hideShortcuts(); });
  $("awaiting").addEventListener("click", jumpToAwaiting);
  $("theme-btn").addEventListener("click", cycleTheme);
  $("newsess-open").addEventListener("click", () => $("newsess").classList.remove("hidden"));
  $("newsess-cancel").addEventListener("click", () => $("newsess").classList.add("hidden"));
  $("newsess-go").addEventListener("click", createSession);
  $("pal-q").addEventListener("input", (e) => renderPalette(e.target.value));
  $("palette").addEventListener("click", (e) => { if (e.target.id === "palette") closePalette(); });
  wireKeys();
  $("attach").addEventListener("click", () => $("file-pick").click());
  $("file-pick").addEventListener("change", (e) => { addFiles(e.target.files); e.target.value = ""; });
  const dz = $("stream");
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dropping"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("dropping"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault(); dz.classList.remove("dropping");
    if (state.current) addFiles(e.dataTransfer.files);
  });
  $("input").addEventListener("paste", (e) => {
    const f = Array.from(e.clipboardData.files || []);
    if (f.length) { e.preventDefault(); addFiles(f); }   // 直接貼截圖
  });
  $("interrupt").addEventListener("click", interrupt);
  $("composer").addEventListener("submit", (e) => { e.preventDefault(); if (!composing) sendInput($("input").value); });
  $("quote-clear").addEventListener("click", () => {
    const d = draftFor(state.current); d.quote = ""; showDraft(state.current);
  });
  $("input").addEventListener("input", () => {
    if (state.current) {
      const d = draftFor(state.current);
      d.text = $("input").value;
      if (!d.pending) { d.notice = ""; $("delivery").classList.add("hidden"); }
    }
    autosize();
    if (tplOpen) tplRender();        // 打字即時過濾;移出那一行就自己收起來
  });
  $("check-delivery").addEventListener("click", checkDelivery);
  $("retry-delivery").addEventListener("click", retryDelivery);
  $("queued-flush").addEventListener("click", flushQueue);
  $("queued-clear").addEventListener("click", () => {
    const n = cancelQueued(state.current);
    if (n) toast("已取消 " + n + " 則(都沒有送出去)");
    renderQueue();
  });
  $("forget-delivery").addEventListener("click", () => {
    const id = state.current, d = draftFor(id);
    if (["unknown", "verifying"].includes(d.pending?.phase) && confirm("指令可能已在執行。結束追蹤並清空這則草稿？不會重送或停止工作。"))
      finishInput(id, d, "");
  });
  $("input").addEventListener("keydown", (e) => {
    // 模板選單開著時先吃掉導航鍵 —— 不先攔的話 Enter 會直接把 "/" 送出去。
    if (tplOpen && !imeKey(e)) {
      if (e.key === "Escape") { e.preventDefault(); tplClose(); return; }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (tplRows.length) {
          tplIndex = (tplIndex + (e.key === "ArrowDown" ? 1 : tplRows.length - 1)) % tplRows.length;
          tplRender();
        }
        return;
      }
      if (e.key === "Enter" && !e.shiftKey && tplRows[tplIndex]) {
        e.preventDefault(); tplApply(tplRows[tplIndex]); return;
      }
    }
    // Tab 在佔位符之間跳。找不到下一個就讓 Tab 照常移動焦點 —— 把 Tab 永遠
    // 吃掉等於讓鍵盤使用者被困在輸入框裡。
    if (!tplOpen && e.key === "Tab" && !e.shiftKey && tplNextPlaceholder()) {
      e.preventDefault(); return;
    }
    if (!imeKey(e) && !e.shiftKey && !e.altKey && e.key === "Enter") {
      e.preventDefault(); if (!e.repeat) sendInput($("input").value); return;
    }
    // "/" 只有在**行首**才叫選單 —— 不然每個路徑、每個日期都會彈一次。
    if (!imeKey(e) && e.key === "/" && !tplOpen) {
      const el = $("input");
      const before = el.value.slice(0, el.selectionStart);
      if (!before || before.endsWith("\n")) {
        tplIndex = 0;
        setTimeout(tplRender, 0);    // 等這個 "/" 真的進到 value 裡再算
      }
    }
  });
  $("input").addEventListener("blur", () => setTimeout(tplClose, 120));
  $("tpl-manage-close")?.addEventListener("click", () => $("tpl-manage").close());
}



// ── P2-3 Prompt 快捷庫(工單 #30,2026-12-22)────────────────────────────
//
// 輸入框打 `/` 叫出模板選單。`{{變數}}` 是佔位符,插入後游標落在**第一個**上
// 並選取它 —— 直接打字就蓋掉,Tab 跳下一個。
//
// 兩個刻意的限制:
//   ‧ 只有「`/` 是這一行的第一個字」才叫選單。不然每個路徑(`/Users/you/…`)、
//     每個日期(`12/22`)都會彈一次。
//   ‧ 佔位符的語意**完全在前端**。bridge 原樣存著不解讀 —— 它不該懂也不該
//     改寫使用者的模板內容。
const PLACEHOLDER_RE = /\{\{[^{}\n]{1,40}\}\}/;
let tplOpen = false, tplIndex = 0, tplRows = [];

function tplClose() {
  if (!tplOpen) return;
  tplOpen = false; tplRows = [];
  $("tpl-menu").classList.add("hidden");
  $("tpl-menu").replaceChildren();
}
// 游標所在那一行在 `/` 之後打的字 —— 拿來即時過濾。
function tplQuery() {
  const el = $("input");
  const upto = el.value.slice(0, el.selectionStart);
  const m = /(?:^|\n)\/([^\n]*)$/.exec(upto);
  return m ? m[1] : null;
}
function tplRender() {
  const q = tplQuery();
  if (q === null) { tplClose(); return; }
  const needle = foldSearchText(q);
  tplRows = prefs.templates.filter(t =>
    !needle || foldSearchText(t.title).includes(needle) ||
    foldSearchText(t.body).includes(needle));
  tplIndex = Math.min(tplIndex, Math.max(0, tplRows.length - 1));
  const menu = $("tpl-menu");
  menu.replaceChildren();
  if (!prefs.templates.length) {
    const p = document.createElement("p");
    p.className = "tpl-empty";
    p.textContent = prefsReady ? "還沒有模板。" : "模板讀取中…";
    menu.append(p);
  } else if (!tplRows.length) {
    const p = document.createElement("p");
    p.className = "tpl-empty";
    p.textContent = "沒有符合「" + q + "」的模板。";
    menu.append(p);
  }
  tplRows.forEach((t, i) => {
    const b = document.createElement("button");
    b.type = "button"; b.role = "option";
    b.className = "tpl-row" + (i === tplIndex ? " sel" : "");
    b.setAttribute("aria-selected", i === tplIndex ? "true" : "false");
    const title = document.createElement("strong");
    title.textContent = t.title;
    const prev = document.createElement("small");
    prev.textContent = clipText(t.body.replace(/\s+/g, " "), 90);
    b.append(title, prev);
    b.addEventListener("mousedown", (e) => {   // mousedown:click 之前焦點就會跑掉
      e.preventDefault(); tplApply(t);
    });
    menu.append(b);
  });
  const manage = document.createElement("button");
  manage.type = "button"; manage.className = "tpl-manage-link";
  manage.textContent = prefs.templates.length ? "管理模板…" : "＋ 新增第一個模板";
  manage.addEventListener("mousedown", (e) => { e.preventDefault(); tplClose(); openTplManage(); });
  menu.append(manage);
  menu.classList.remove("hidden");
  tplOpen = true;
}
function tplApply(t) {
  const el = $("input");
  // 把觸發這次選單的那段(`/` 到游標)換成模板本體 —— 不是整個輸入框:
  // 使用者可能已經打了前文,`/` 只是在句中另起一行叫出來的。
  const before = el.value.slice(0, el.selectionStart);
  const at = Math.max(before.lastIndexOf("\n/"), before.startsWith("/") ? 0 : -1);
  const head = at <= 0 ? "" : before.slice(0, at + 1);
  const tail = el.value.slice(el.selectionStart);
  el.value = head + t.body + tail;
  tplClose();
  // 游標落在第一個 {{變數}} 上並**選取**它 —— 直接打字就蓋掉。
  const m = PLACEHOLDER_RE.exec(t.body);
  const base = head.length;
  if (m) el.setSelectionRange(base + m.index, base + m.index + m[0].length);
  else el.setSelectionRange(base + t.body.length, base + t.body.length);
  el.focus();
  autosize();
  if (state.current) draftFor(state.current).text = el.value;
}
// Tab 跳下一個佔位符(從游標之後找;找不到就讓 Tab 照常跳焦點)。
function tplNextPlaceholder() {
  const el = $("input");
  const from = el.selectionEnd;
  const m = PLACEHOLDER_RE.exec(el.value.slice(from));
  if (!m) return false;
  el.setSelectionRange(from + m.index, from + m.index + m[0].length);
  return true;
}

function openTplManage() {
  const dlg = $("tpl-manage"), body = $("tpl-manage-body");
  if (!dlg) return;
  const draw = () => {
    body.replaceChildren();
    if (!prefsReady) {
      const p = document.createElement("p");
      p.className = "usage-empty";
      p.textContent = "這台電腦目前是借用（遠端）授權，模板存不到主機。";
      body.append(p);
    }
    const list = document.createElement("div");
    list.className = "folder-list";
    for (const t of prefs.templates) {
      const row = document.createElement("div");
      row.className = "tpl-manage-row";
      const text = document.createElement("span");
      text.className = "archived-text";
      const name = document.createElement("strong");
      name.textContent = t.title;
      const prev = document.createElement("small");
      prev.textContent = clipText(t.body.replace(/\s+/g, " "), 120);
      text.append(name, prev);
      const del = document.createElement("button");
      del.type = "button"; del.className = "icon-btn";
      del.textContent = "×"; del.title = "刪除這個模板";
      del.setAttribute("aria-label", "刪除模板 " + t.title);
      del.addEventListener("click", async () => {
        prefs.templates = prefs.templates.filter(x => x.id !== t.id);
        await savePrefs({templates: prefs.templates});
        draw();
      });
      row.append(text, del);
      list.append(row);
    }
    if (!prefs.templates.length) {
      const p = document.createElement("p");
      p.className = "usage-empty";
      p.textContent = "還沒有模板。在輸入框打 / 就能叫出它們。";
      list.append(p);
    }
    body.append(list);

    const form = document.createElement("form");
    form.className = "tpl-form";
    const title = document.createElement("input");
    title.placeholder = "模板名稱"; title.required = true;
    title.maxLength = 60;
    const text = document.createElement("textarea");
    text.placeholder = "內容。用 {{變數}} 當佔位符，插入後游標會落在第一個上面。";
    text.rows = 4; text.required = true;
    text.maxLength = prefs.limits.template_body || 4000;
    const add = document.createElement("button");
    add.type = "submit"; add.className = "btn btn-primary"; add.textContent = "新增模板";
    form.append(title, text, add);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const max = prefs.limits.templates || 100;
      if (prefs.templates.length >= max) { toast("模板已達上限 " + max + " 個", true); return; }
      // id 與資料夾同理:名稱可以改、可以重複,id 不行。
      prefs.templates.push({id: "t" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
                            title: title.value.trim(), body: text.value});
      await savePrefs({templates: prefs.templates});
      draw();
    });
    body.append(form);
  };
  draw();
  if (!dlg.open) dlg.showModal();
}

// ── P2-4 對話匯出 Markdown(工單 #30)──────────────────────────────────
//
// 純前端:材料就是 `state.cards`(已經在手上的那份),不打任何新端點。
// ⚠️ 誠實面:匯出的是**已載入的範圍**,不是整條歷史 —— 卡片庫有上限、而且
// 使用者可能還沒往上翻。所以檔案開頭就寫明匯出了幾則、以及「更早的訊息要先
// 往上翻再匯出」。不寫的話,使用者會以為手上這份是完整備份。
function exportMarkdown(s) {
  const cards = orderedCards();
  if (!cards.length) { toast("這條對話還沒有可匯出的訊息", true); return; }
  const stamp = new Date();
  const pad = n => String(n).padStart(2, "0");
  const lines = [
    "# " + (s?.title || state.current),
    "",
    "- 會話 ID：`" + state.current + "`",
    "- 主機：" + (state.host || "（未知）"),
    "- 匯出時間：" + stamp.getFullYear() + "-" + pad(stamp.getMonth() + 1) + "-" +
      pad(stamp.getDate()) + " " + pad(stamp.getHours()) + ":" + pad(stamp.getMinutes()),
    "- 範圍：已載入的 " + cards.length + " 則訊息" +
      (olderCursor ? "（**更早的訊息還沒載入** —— 想要完整歷史，請先在對話頂端" +
        "按「顯示更早的訊息」把它們讀進來，再匯出一次）" : "（已到對話開頭）"),
    "",
    "---",
    "",
  ];
  for (const c of cards) {
    const who = c.role === "user" ? "我" : (s?.title || "Agent");
    const when = c.ts ? new Date(activityTime(c.ts)).toLocaleString() : "";
    lines.push("## " + who + (when ? "　·　" + when : ""));
    lines.push("");
    const text = cardText(c);
    lines.push(text && text.trim() ? text : "_（這則沒有可匯出的文字內容，例如純附件或視覺卡）_");
    lines.push("");
  }
  // 檔名不帶省略號(`…` 在某些檔案系統上是雜訊),但仍按 code point 切。
  const safe = clipText(String(s?.title || state.current)
    .replace(/[^\w\u4e00-\u9fff-]+/g, "-").replace(/^-+|-+$/g, ""), 60, "") || "session";
  const name = safe + "-" + stamp.getFullYear() + pad(stamp.getMonth() + 1) +
    pad(stamp.getDate()) + ".md";
  const blob = new Blob([lines.join("\n")], {type: "text/markdown;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  // 不立刻 revoke:部分瀏覽器會在下載真的開始前就把 URL 收掉,檔案變成 0 byte。
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  toast("已匯出 " + cards.length + " 則訊息");
}

// ───────────────────────── P1:深連結(可加書籤)─────────────────────────
// #session=<id> —— 把常用的工作釘成書籤,開筆電直接進去;重新整理也不會掉回首頁。
function hashSession() {
  const m = /(?:^|&)session=([^&]+)/.exec(location.hash.slice(1));
  try { return m ? decodeURIComponent(m[1]) : null; } catch (_) { return null; }
}
function writeHash(id) {
  const next = id ? "#session=" + encodeURIComponent(id) : "";
  if (location.hash !== next) history.replaceState(null, "", location.pathname + location.search + next);
}

// ───────────────────────── P1:鍵盤操作(筆電的本體優勢)──────────────────
// ⌘K 快速切 session / j·k 上下移動 / a·d 核准·否決 / ⌘↵ 送出(既有)
// 刻意不攔在輸入框裡打字的狀況 —— 只有焦點不在 input/textarea 時才作用。
function typingNow() {
  const t = document.activeElement;
  return t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
}
function moveSelection(delta) {
  const el = $("session-list");
  // 完整順序含增量視窗外的列 —— 只讀 DOM 會讓 j/k 撞到視窗邊緣就停。
  const ids = el._orderedIds || Array.from(el.querySelectorAll(".sess"), n => n.dataset.id);
  if (!ids.length) return;
  const i = ids.indexOf(state.current);
  const next = ids[Math.max(0, Math.min(ids.length - 1, (i < 0 ? 0 : i + delta)))];
  if (next && next !== state.current) {
    // 目標在視窗外 → 先把所屬群組的窗開到那裡,聚焦才有節點可聚。
    if (el._provGroups && !Array.from(el.querySelectorAll(".sess")).some(n => n.dataset.id === next)) {
      for (const g of el._provGroups.values()) {
        const at = g._orderedIds ? g._orderedIds.indexOf(next) : -1;
        if (at >= 0) { if (at >= g._limit) g._limit = at + LIST_RENDER_CHUNK; break; }
      }
      renderSessions();
    }
    openSession(next, false, false);
    const row = Array.from(el.querySelectorAll(".sess")).find(n => n.dataset.id === next);
    row?.focus({preventScroll:true}); row?.scrollIntoView({block:"nearest"});
  }
}
// 鍵盤 `a`(核准)/ `d`(否決)要按到哪一顆。
//
// ⚠️ **查不到就回 null,不猜。** 舊版找不到 `.ap-yes`/`.ap-no` 就退回
// `btns[btns.length - 1]`,而資料驅動的按鈕以前根本沒掛這兩個 class ——
// 於是 `d` 按的是選單最後一項,那可能是「本次全允許」之類的破壞性選項:
// 想否決的人反而一次放行到底。語意只認 bridge 標在 option 上的 `style`
// (APPROVAL_HUB_SPEC §1),沒標語意的選單(question / 複選)就沒有快捷鍵。
function firstApprovalButton(wantYes) {
  if ($("approval").classList.contains("hidden") ||
      !actionable(window.PocketSessionOps?.approvalSession() || currentSession())) return null;
  const sel = wantYes ? "button.ap-yes" : "button.ap-no";
  return $("ap-actions").querySelector(sel + ":not(:disabled)") || null;
}
// ── IME 三重判準(中文/日文選字按 Enter 不准送出)────────────────────────
// 1. `event.isComposing` —— 多數引擎在組字期間的標準訊號。
// 2. `keyCode === 229` —— 舊引擎(含部分 Safari/Android IME)不給 isComposing
//    時唯一的線索。
// 3. `recentlyComposing()` —— **Safari 的「選字確認」keydown 比 compositionend
//    晚到**,只看前兩條會在 compositionend 之後收到一顆乾淨的 Enter,把半成品
//    直接送出去(機主打中文最常踩的那一下)。compositionend 後再守 10ms。
//
// 三條缺一不可:只有 (1)+(2) 的版本在 Safari/iPad 上會誤送;只有 (3) 的版本
// 在組字途中按 Enter(engine 不發 compositionend)會放行。
const IME_TAIL_MS = 10;
let composing = false;
let composingUntil = 0;
const nowMs = () => Date.now();
const recentlyComposing = () => composing || nowMs() < composingUntil;
const imeKey = e => e?.isComposing === true || e?.keyCode === 229 || recentlyComposing();
function imeCompositionStart() { composing = true; composingUntil = 0; }
function imeCompositionEnd() { composing = false; composingUntil = nowMs() + IME_TAIL_MS; }
function imeReset() { composing = false; composingUntil = 0; }
// terminal.js / memory.js 的輸入框共用同一顆守衛(app.js 先載,見 index.html)。
if (typeof window !== "undefined")
  window.PocketIME = { imeKey, recentlyComposing, TAIL_MS: IME_TAIL_MS };
function wireKeys() {
  document.addEventListener("compositionstart", imeCompositionStart);
  document.addEventListener("compositionend", imeCompositionEnd);
  window.addEventListener("blur", imeReset);
  document.addEventListener("keydown", (e) => {
    if (imeKey(e)) return;
    if ($("session-ops")?.open || $("report-reader")?.open) return; // Native dialogs own focus and Escape.
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault(); openPalette(); return;
    }
    if (e.key === "Escape") {
      if (!$("shortcuts").classList.contains("hidden")) { hideShortcuts(); return; }
      closePalette(); return;
    }
    if (!$("palette").classList.contains("hidden")) {
      const rows = Array.from($("pal-list").querySelectorAll(".work-row"));
      const i = rows.indexOf(document.activeElement);
      if (rows.length && ["ArrowDown", "ArrowUp"].includes(e.key)) {
        e.preventDefault();
        rows[Math.max(0, Math.min(rows.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)))].focus();
      } else if (!imeKey(e) && e.key === "Enter" && document.activeElement === $("pal-q") && rows.length) {
        e.preventDefault(); rows[0].click();
      } else if (e.key === "Tab") {
        const stops = [$("pal-q"), ...rows], at = stops.indexOf(document.activeElement);
        e.preventDefault(); stops[(at + (e.shiftKey ? -1 : 1) + stops.length) % stops.length].focus();
      }
      return;
    }
    if (typingNow()) return;
    if (e.key === "?") { e.preventDefault(); toggleShortcuts(); return; }
    if (e.key === "j") { e.preventDefault(); moveSelection(1); }
    else if (e.key === "k") { e.preventDefault(); moveSelection(-1); }
    else if (e.key === "a" || e.key === "d") {
      const b = firstApprovalButton(e.key === "a");
      if (b && !b.disabled) { e.preventDefault(); b.click(); }
    }
  });
}

// ⌘K 快速切換面板
let paletteFocus = null;
function hideShortcuts() { $("shortcuts").classList.add("hidden"); }
function toggleShortcuts() { $("shortcuts").classList.toggle("hidden"); }

function openPalette() {
  const p = $("palette");
  if (p.classList.contains("hidden")) paletteFocus = document.activeElement;
  p.classList.remove("hidden");
  const q = $("pal-q"); q.value = ""; contentSearchReset(); renderPalette(""); q.focus();
}
function closePalette(restore = true) {
  if ($("palette").classList.contains("hidden")) return;
  $("palette").classList.add("hidden");
  if (restore && paletteFocus?.isConnected) paletteFocus.focus({preventScroll:true});
  paletteFocus = null;
}
function renderPalette(q) {
  const needle = q.trim().toLowerCase();
  const hits = state.sessions.filter(s => workMatches(s, needle));
  $("pal-list").innerHTML = (needle ? '<h3 class="pal-section">會話</h3>' : '') + (hits.length
    ? hits.map(workRow).join("")
    : '<div class="empty">沒有符合的 session</div>');
  // 內容搜尋是**附加**的一區,不取代上面的會話命中 —— 兩種記憶方式
  //(記得名字 / 記得說過的話)都要能找到東西。
  contentSearchQuery(needle, () => renderContentHits("pal-content", () => closePalette(false)));
  renderContentHits("pal-content", () => closePalette(false));
  $("pal-list").querySelectorAll(".work-row").forEach((n) =>
    n.addEventListener("click", () => { closePalette(false); openSession(n.dataset.id); }));
}

// ─────────── P1-1:對話「內容」搜尋(工單 #30,2026-12-22)───────────
//
// ⌘K 面板與首頁搜尋框原本只比 `workMatches`(標題/ID/專案路徑)—— 但使用者
// 記得的往往是「我那天叫它改哪個檔」,不是會話叫什麼名字。內容搜尋走後端
// `GET /app/v2/search`:transcript 動輒幾十 MB,而且前端手上本來就沒有卡片庫
// 上限以外的那段歷史,**只能在 server 端搜**。
//
// 兩個刻意的設計:
//   ‧ 防抖 + 單飛(每次新查詢作廢上一發)—— 每打一個字就打一次後端,會讓
//     8 秒預算的掃描互相排隊,打字越快結果越慢。
//   ‧ 後端回的 `gaps` / `truncated` 一定畫出來 —— 結果不完整卻畫得像完整,
//     使用者會把「沒搜到」當成「沒有這件事」。
const CONTENT_SEARCH_DEBOUNCE = 320, CONTENT_SEARCH_MIN = 2;
const contentSearch = { q: "", status: "idle", hits: [], gaps: [], truncated: false,
                        terms: [], seq: 0, timer: null, abort: null };

function contentSearchReset() {
  clearTimeout(contentSearch.timer);
  contentSearch.abort?.abort();
  Object.assign(contentSearch, { q: "", status: "idle", hits: [], gaps: [],
                                 truncated: false, terms: [], timer: null, abort: null });
}

// 查詢字串 → 後端查一輪。`render` 是查完要重畫哪個面(面板/首頁各自傳自己的)。
function contentSearchQuery(q, render) {
  const needle = String(q || "").trim();
  clearTimeout(contentSearch.timer);
  if (needle.length < CONTENT_SEARCH_MIN) {
    contentSearch.abort?.abort();
    Object.assign(contentSearch, { q: needle, status: "idle", hits: [], gaps: [],
                                   truncated: false, terms: [], abort: null });
    return;
  }
  if (needle === contentSearch.q && contentSearch.status !== "error") return;
  contentSearch.q = needle;
  contentSearch.status = "loading";
  contentSearch.timer = setTimeout(async () => {
    const seq = ++contentSearch.seq;
    contentSearch.abort?.abort();
    const abort = contentSearch.abort = new AbortController();
    try {
      const body = await apiJSON("/app/v2/search?limit=20&q=" + encodeURIComponent(needle),
        { cache: "no-store", signal: AbortSignal.any([abort.signal, AbortSignal.timeout(20000)]) });
      if (seq !== contentSearch.seq) return;          // 被後來的查詢取代
      contentSearch.hits = Array.isArray(body.hits) ? body.hits : [];
      contentSearch.terms = Array.isArray(body.terms) ? body.terms : [];
      contentSearch.gaps = Array.isArray(body.gaps) ? body.gaps : [];
      contentSearch.truncated = !!body.truncated;
      contentSearch.status = "ready";
    } catch (err) {
      if (seq !== contentSearch.seq || abort.signal.aborted) return;
      contentSearch.status = "error";
      contentSearch.hits = []; contentSearch.gaps = []; contentSearch.truncated = false;
      // 400 = 字太短(後端自己的門檻),不是故障,不必嚇人。
      if (err.status !== 400) reportConsoleError("contentSearch", err);
    }
    if (seq === contentSearch.seq) render();
  }, CONTENT_SEARCH_DEBOUNCE);
}

// 片段高亮。摺疊後的索引**不能**拿回原文切(NFKD 會改變長度),所以這裡只做
// 原文的大小寫不敏感比對 —— 與後端 `_search_snippet` 的錨定方式一致;對不上
// 就不畫 mark,寧可少一層高亮也不要切壞字。
function highlightSnippet(text, terms) {
  const raw = String(text == null ? "" : text);
  const safe = (terms || []).filter(Boolean).map(t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!safe.length) return esc(raw);
  let re;
  try { re = new RegExp("(" + safe.join("|") + ")", "gi"); }
  catch (_) { return esc(raw); }
  return raw.split(re).map((part, i) =>
    i % 2 ? '<mark>' + esc(part) + '</mark>' : esc(part)).join("");
}

const CONTENT_SOURCE_NOTE = {
  cards: "", transcript: "更早的歷史",
};
function contentHitRow(hit, index) {
  const s = state.sessions.find(x => x.id === hit.session_id);
  const when = activityTime(hit.ts);
  const note = CONTENT_SOURCE_NOTE[hit.source] || "";
  return '<button type="button" class="content-hit" data-hit="' + index + '">' +
    '<span class="work-text"><strong>' + esc(s?.title || hit.session_id) +
    (note ? ' <span class="pill pill-note">' + esc(note) + '</span>' : '') + '</strong>' +
    '<small class="content-snip">' + highlightSnippet(hit.snippet, contentSearch.terms) + '</small>' +
    '</span><span class="content-meta">' + esc(hit.role === "user" ? "我" : "回覆") +
    (when ? '<small>' + esc(activityFormat.format(when)) + '</small>' : '') + '</span></button>';
}

// 內容命中區塊 → 指定容器。回傳有沒有畫出東西(呼叫端決定要不要顯示容器)。
function renderContentHits(containerId, onPick) {
  const el = $(containerId);
  if (!el) return false;
  if (contentSearch.status === "idle") { el.innerHTML = ""; return false; }
  const head = '<h3 class="pal-section">對話內容</h3>';
  if (contentSearch.status === "loading") {
    el.innerHTML = head + '<p class="work-empty working" role="status">搜尋對話內容…</p>';
    return true;
  }
  if (contentSearch.status === "error") {
    el.innerHTML = head + '<p class="work-empty">對話內容搜尋失敗（會話名稱的結果仍在上面）。</p>';
    return true;
  }
  const notes = [];
  if (contentSearch.truncated) notes.push("命中太多，只顯示最新的一批");
  for (const g of contentSearch.gaps) notes.push(g);
  el.innerHTML = head + (contentSearch.hits.length
      ? contentSearch.hits.map(contentHitRow).join("")
      : '<p class="work-empty">對話內容裡沒有符合的訊息。</p>') +
    (notes.length ? '<p class="content-gaps">⚠️ ' + esc(notes.join("；")) + '</p>' : '');
  el.querySelectorAll(".content-hit").forEach((n) => n.addEventListener("click", () => {
    const hit = contentSearch.hits[Number(n.dataset.hit)];
    if (hit) { onPick?.(); openContentHit(hit); }
  }));
  return true;
}

// 命中 → 開那條會話並捲到那則訊息。
let pendingCardJump = null;
function openContentHit(hit) {
  pendingCardJump = hit.card_id ? { id: hit.card_id, session: hit.session_id } : null;
  openSession(hit.session_id);
  if (!hit.card_id) {
    // transcript 命中沒有卡片 —— 不要假裝捲得到。講清楚它在哪裡。
    toast("這則訊息在更早的歷史裡，請用卡片上方的「顯示更早的訊息」往上翻");
  }
}

// 快照載完後消化跳轉。找不到就誠實說找不到,不要靜靜地停在底部。
function consumeCardJump() {
  const jump = pendingCardJump;
  if (!jump) return;
  pendingCardJump = null;
  if (jump.session !== state.current) return;
  if (!scrollToCard(jump.id)) toast("那則訊息不在已載入的範圍內，請往上翻");
}

function scrollToCard(cardId) {
  const el = $("cards");
  const findNode = () => Array.from(el.children).find(
    (n) => Array.isArray(n._cards) && n._cards.some((c) => c.id === cardId));
  let node = findNode();
  if (!node) {
    const ordered = orderedCards();
    if (!ordered.some((c) => c.id === cardId)) return false;
    const turn = groupTurns(ordered).find((t) => t.cards.some((c) => c.id === cardId));
    if (!turn) return false;
    // 視窗錨移到那個回合。先把 follow 關掉並對齊 cardScroll.top,否則
    // `renderCards` 開頭的 trackCardScroll 會因為「人在底部」把起點又推回尾端,
    // 把剛剛移進來的舊卡再踢出 DOM。
    cardScroll.follow = false;
    cardScroll.top = el.scrollTop;
    cardRenderFirstId = turn.cards[0].id;
    renderCards();
    node = findNode();
  }
  if (!node) return false;
  cardScroll.follow = false;
  node.scrollIntoView({ block: "center" });
  node.classList.add("card-hit");
  setTimeout(() => node.classList.remove("card-hit"), 2400);
  return true;
}

// ───────────────────────── P1:開新工作 ─────────────────────────
async function createSession() {
  if (borrowed()) return;
  const kind = $("new-kind").value;
  const name = $("new-name").value.trim();
  const wd = $("new-dir").value.trim();
  if (kind === "cc" && !name) { toast("CC 需要 session 名稱", true); return; }
  try {
    if (kind === "cc") {
      const r = await api("/ccsessions", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, workdir: wd }),
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
    } else {
      const r = await api("/codexsessions", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: name || "新工作", cwd: wd || undefined }),
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
    }
    toast("已開新工作");
    $("newsess").classList.add("hidden");
    $("new-name").value = ""; $("new-dir").value = "";
    setTimeout(loadSessions, 600);     // 給 bridge 一點時間把它登記進列表
  } catch (err) { toast("開新工作失敗:" + err.message, true); }
}


// ───────────────────────── P1:附件 ─────────────────────────
// input 的 attachments 直接收 {kind,filename,mime,data(dataURI)} —— 所以
// **不需要碰 multipart 上傳端點**,瀏覽器讀成 data URI 就能送。
// 代價是整包塞進 JSON body,所以設上限;大檔請用檔案瀏覽面的路徑引用。
const ATT_MAX_BYTES = 8 * 1024 * 1024;

function attKind(mime) {
  if (!mime) return "file";
  if (mime.startsWith("image/")) return "image";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  return "file";
}

function addFiles(files) {
  const id = state.current;
  if (!id || signingOut || !canUse("input") || !canUse("attachments")) return;
  const d = draftFor(id);
  if (d.pending) return;
  Array.from(files || []).forEach((f) => {
    if (f.size > ATT_MAX_BYTES) { toast(f.name + " 超過 8MB,改用檔案路徑引用", true); return; }
    const fr = new FileReader();
    d.reading++;
    fr.onload = () => {
      d.atts.push({ kind: attKind(f.type), filename: f.name,
                        mime: f.type || "application/octet-stream", data: fr.result });
    };
    fr.onerror = () => { d.notice = "讀取 " + f.name + " 失敗"; };
    fr.onloadend = () => { d.reading--; showDraft(id); };
    fr.readAsDataURL(f);
  });
  showDraft(id);
}

function renderAtts() {
  const box = $("atts");
  const d = draftFor(state.current);
  box.classList.toggle("hidden", !d.atts.length);
  box.innerHTML = d.atts.map((a, i) =>
    '<span class="att">' + esc(a.filename) +
    '<button class="att-x" ' + (d.pending ? "disabled " : "") + 'data-i="' + i + '" title="移除">×</button></span>').join("");
  box.querySelectorAll(".att-x").forEach((b) =>
    b.addEventListener("click", () => { if (!d.pending) d.atts.splice(Number(b.dataset.i), 1); renderAtts(); }));
}


// ───────────────────────── P2:用量／成本 ─────────────────────────
// 遠端工作最容易失去「燒了多少」的感覺。
//
// ⚠️ 2026-12-22(工單 #30 P1-3)查證:這塊以前**永遠不顯示**。它讀
// `/app/v1/usage` 的 `d.cost_usd` / `d.tokens` / `d.today.*`,但那支回的是
// `{codex:{…}, claude:{…}}` —— 沒有一個欄位對得上,於是 parts 恆空、恆 hidden。
// 「看起來只是沒資料」與「接錯欄位」在畫面上長得一模一樣,所以這段註解留著。
// 現在改讀 `/app/v2/usage/breakdown`,順便讓這片可以點開看拆分。
const usagePanel = {status:"idle", data:null, error:"", seq:0};
function usageTokens(n) {
  const t = Number(n) || 0;
  if (t >= 1e6) return (t / 1e6).toFixed(1) + "M";
  if (t >= 1e3) return (t / 1e3).toFixed(1) + "k";
  return String(t);
}
async function loadUsage() {
  const seq = ++usagePanel.seq;
  try {
    const d = await apiJSON("/app/v2/usage/breakdown", {cache:"no-store"});
    if (seq !== usagePanel.seq) return;
    usagePanel.data = d; usagePanel.status = "ready"; usagePanel.error = "";
    const today = d.today || {};
    const parts = [];
    if (today.tokens) parts.push(usageTokens(today.tokens) + " tok");
    if (typeof today.cost_usd === "number") parts.push("~$" + today.cost_usd.toFixed(2));
    const el = $("usage");
    // 今天還沒跑但歷史上有量 → 仍然顯示這片(點得進去看趨勢),只是寫「今日 0」。
    el.textContent = parts.length ? parts.join(" · ")
      : (d.total?.tokens ? "今日 0 tok" : "");
    el.classList.toggle("hidden", !el.textContent);
  } catch (err) {
    if (seq !== usagePanel.seq) return;
    usagePanel.status = "error"; usagePanel.error = err.message;
    $("usage").classList.add("hidden");
  }
  if ($("usage-panel")?.open) renderUsagePanel();
}

// ── 用量拆分面板(P1-3)─────────────────────────────────────────
// 趨勢圖刻意用純 CSS 長條(div 的 height %),**不引圖表庫**:7 根柱子不值得
// 一個 100 KB 的相依,而且 console 可能離線跑(同 P1-4 把 highlight.js 收進
// repo 的理由)。
function openUsagePanel() {
  const dlg = $("usage-panel");
  if (!dlg) return;
  renderUsagePanel();
  if (!dlg.open) dlg.showModal();
  if (usagePanel.status !== "ready") void loadUsage();
}
function usageBars(trend) {
  const peak = Math.max(1, ...trend.map(d => d.tokens || 0));
  return '<div class="usage-bars" role="img" aria-label="近 ' + trend.length +
    ' 日 token 用量趨勢">' + trend.map((d) => {
      // 有量但極小的那天至少留 2% 高度 —— 畫成 0 高會與「那天沒跑」看起來一樣。
      const pct = d.tokens ? Math.max(2, Math.round(d.tokens / peak * 100)) : 0;
      const label = d.date.slice(5) + "：" + usageTokens(d.tokens) + " tok" +
        (typeof d.cost_usd === "number" ? "（~$" + d.cost_usd.toFixed(2) + "）" : "");
      return '<div class="usage-bar' + (d.tokens ? '' : ' usage-bar-empty') +
        '" title="' + esc(label) + '"><span style="height:' + pct + '%"></span>' +
        '<small>' + esc(d.date.slice(8)) + '</small></div>';
    }).join("") + '</div>';
}
function usageTable(rows, nameKey, label) {
  if (!rows.length) return '<p class="usage-empty">沒有' + esc(label) + '的用量紀錄。</p>';
  const peak = Math.max(1, ...rows.map(r => r.tokens || 0));
  return '<table class="usage-table"><tbody>' + rows.map((r) =>
    '<tr><th scope="row">' + esc(r[nameKey] || "—") +
      (r.archived ? ' <span class="pill pill-note">已封存</span>' : '') + '</th>' +
    '<td class="usage-meter"><span style="width:' +
      Math.max(1, Math.round((r.tokens || 0) / peak * 100)) + '%"></span></td>' +
    '<td class="usage-num">' + esc(usageTokens(r.tokens)) + '</td>' +
    '<td class="usage-num">' + (typeof r.cost_usd === "number"
      ? "~$" + r.cost_usd.toFixed(2) : "—") + '</td></tr>').join("") +
    '</tbody></table>';
}
function renderUsagePanel() {
  const el = $("usage-body");
  if (!el) return;
  if (usagePanel.status === "error") {
    el.innerHTML = '<p class="usage-empty">用量讀取失敗：' + esc(usagePanel.error) + '</p>';
    return;
  }
  const d = usagePanel.data;
  if (!d) { el.innerHTML = '<p class="usage-empty working" role="status">讀取用量…</p>'; return; }
  el.innerHTML =
    '<section><h3>近 ' + (d.trend_days || 7) + ' 日</h3>' + usageBars(d.trend || []) + '</section>' +
    '<section><h3>依 session</h3>' + usageTable(d.by_session || [], "session_id", " session") + '</section>' +
    '<section><h3>依模型</h3>' + usageTable(d.by_model || [], "model", "模型") + '</section>' +
    // 誠實面放在最底下但**一定在**:花費是估算、而且只涵蓋 cc2。
    '<p class="usage-gaps">ⓘ ' + esc((d.gaps || []).join("；")) + '</p>';
}

// ───────────────────────── P2:通知 ─────────────────────────
// 有事等你,但你切到別的分頁了 —— 標題閃爍 + 一聲短音(零權限,不碰 Web Push)。
let titleTimer = null, baseTitle = document.title, lastAwaiting = 0;
function notifyAwaiting(n) {
  if (n === lastAwaiting) return;
  const rose = n > lastAwaiting;
  lastAwaiting = n;
  if (!rose) { stopBlink(); return; }
  soundNeedsInput();                         // 需要你:促請音(即使在看也響一聲,like 手機)
  maybeNotify("有 " + n + " 件需要你", "Pocket 有對話等你處理");
  if (!document.hidden) return;              // 人就在看 → 不閃標題
  clearInterval(titleTimer);
  let on = false;
  titleTimer = setInterval(() => {
    on = !on;
    document.title = on ? "🔴 " + n + " 件待審核" : baseTitle;
  }, 1100);
}
function stopBlink() { clearInterval(titleTimer); titleTimer = null; document.title = baseTitle; }
document.addEventListener("visibilitychange", () => { if (!document.hidden) stopBlink(); });
// 單音(WebAudio 合成,不帶資產檔,CSP 安全)。
function playTone(freq, start = 0, dur = 0.3, peak = 0.08) {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!playTone._ac) playTone._ac = new AC();
    const ac = playTone._ac, t0 = ac.currentTime + start;
    const o = ac.createOscillator(), g = ac.createGain();
    o.type = "sine"; o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(peak, t0 + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g).connect(ac.destination); o.start(t0); o.stop(t0 + dur + 0.02);
  } catch (e) { /* 瀏覽器不給音訊就算了,標題/通知仍在 */ }
}
// 兩種語意音效(對齊手機):需要你 = 單高音促請;完成 = 柔和上行兩音。
function soundNeedsInput() { playTone(880, 0, 0.32); }
function soundDone() { playTone(660, 0, 0.16, 0.06); playTone(990, 0.14, 0.26, 0.06); }
function beep() { soundNeedsInput(); }   // 相容舊呼叫

// 系統通知(對齊手機推播的桌面版)。權限在使用者手勢時才要(ensureNotifyPermission),
// 只在分頁隱藏時發 —— 人就在看就別吵。拿不到權限就退回音效＋標題閃。
function ensureNotifyPermission() {
  try {
    if (borrowed() || !("Notification" in window)) return;   // 借用裝置不打擾
    if (Notification.permission === "default") Notification.requestPermission().catch(() => {});
  } catch (_) {}
}
function maybeNotify(title, body) {
  try {
    if (!document.hidden || borrowed()) return;              // 在看 or 借用機 → 不發
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    const n = new Notification(title, { body: body || "", tag: "pocket-console", renotify: true });
    n.onclick = () => { try { window.focus(); n.close(); } catch (_) {} };
  } catch (_) {}
}

// ═════════ 已配對裝置／憑證(工單 #30 P3-1)═════════
// 為什麼要有這一頁:裝置 token 一發出去就沒有任何一個桌面介面看得到它存在。
// 在別人電腦上開過一次 console-remote,那顆憑證就一直躺在主機的
// ~/.pocket/device-tokens.json 裡直到過期 —— 機主想撤也沒地方撤。
//
// 紅線(交辦單 P3-1):**撤銷只能撤別人;撤自己要二次確認,而且要明寫會登出**。
// 伺服器端也擋(409 REVOKE_SELF_NEEDS_CONFIRM),所以這裡不是唯一一道閘;
// 但使用者看得到的那一道必須把後果講白 —— 「確定嗎?」不算把後果講白。
const devicesPanel = {status: "idle", rows: [], error: "", seq: 0, confirmSelf: ""};

// 相對時間。最後一次使用寫「3 天前」比寫一個完整時戳好判讀,但完整時戳仍
// 掛在 title 上 —— 要做撤銷這種不可逆決定的人,有時就是要看精確到分鐘。
function deviceAgo(ts) {
  const t = Number(ts) || 0;
  if (!t) return "—";
  const secs = Math.max(0, Date.now() / 1000 - t);
  if (secs < 90) return "剛剛";
  if (secs < 3600) return Math.round(secs / 60) + " 分鐘前";
  if (secs < 86400) return Math.round(secs / 3600) + " 小時前";
  if (secs < 86400 * 30) return Math.round(secs / 86400) + " 天前";
  return new Date(t * 1000).toLocaleDateString();
}
function deviceWhen(ts) {
  const t = Number(ts) || 0;
  return t ? new Date(t * 1000).toLocaleString() : "";
}

// UA 原字串又長又沒人讀得完,但它常常是「這列到底是誰」的唯一線索(名字
// 全都叫 Console 的時候)。所以:猜一個短標籤給人看,原字串留在 title。
function deviceUaLabel(ua) {
  const s = String(ua || "");
  if (!s) return "";
  const os = /iPhone|iPad|iOS/i.test(s) ? "iOS"
    : /Android/i.test(s) ? "Android"
    : /Mac OS X|Macintosh/i.test(s) ? "Mac"
    : /Windows/i.test(s) ? "Windows"
    : /Linux/i.test(s) ? "Linux" : "";
  // Chrome 的 UA 也含 Safari 字樣,Edge 也含 Chrome —— 由窄到寬比對。
  const app = /Edg\//.test(s) ? "Edge"
    : /OPR\//.test(s) ? "Opera"
    : /Firefox\//.test(s) ? "Firefox"
    : /Chrome\//.test(s) ? "Chrome"
    : /Safari\//.test(s) ? "Safari" : "";
  const parts = [os, app].filter(Boolean);
  return parts.length ? parts.join(" · ") : clipText(s, 32);
}

async function loadDevices() {
  const seq = ++devicesPanel.seq;
  devicesPanel.status = devicesPanel.rows.length ? devicesPanel.status : "loading";
  renderDevicesPanel();
  try {
    const d = await apiJSON("/pair/devices", {cache: "no-store"});
    if (seq !== devicesPanel.seq) return;
    const rows = Array.isArray(d.devices) ? d.devices.slice() : [];
    // 最近用過的排前面;沒 last_seen 的退回 created,兩個都沒有的沉到底。
    rows.sort((a, b) => (Number(b.last_seen) || Number(b.created) || 0) -
                        (Number(a.last_seen) || Number(a.created) || 0));
    devicesPanel.rows = rows;
    devicesPanel.status = "ready"; devicesPanel.error = "";
  } catch (err) {
    if (seq !== devicesPanel.seq) return;
    devicesPanel.status = "error"; devicesPanel.error = err.message;
  }
  renderDevicesPanel();
}

function openDevicesPanel() {
  const dlg = $("devices-panel");
  if (!dlg) return;
  devicesPanel.confirmSelf = "";          // 每次重開都收掉上次的確認狀態
  renderDevicesPanel();
  if (!dlg.open) dlg.showModal();
  void loadDevices();
}

function deviceRowHtml(row) {
  const id = String(row.id || "");
  const mine = !!row.is_current;
  const confirming = mine && devicesPanel.confirmSelf === id;
  const tags = [];
  if (mine) tags.push('<span class="dev-tag dev-tag-me">這台電腦</span>');
  if (row.is_remote_console) tags.push('<span class="dev-tag">遠端控制台</span>');
  else if (row.scope) tags.push('<span class="dev-tag">' + esc(clipText(row.scope, 24)) + '</span>');
  if (row.account_bound) tags.push('<span class="dev-tag">綁定帳號</span>');
  const ua = deviceUaLabel(row.user_agent);
  const meta = [];
  if (row.platform) meta.push(esc(clipText(row.platform, 20)));
  if (ua) meta.push('<span title="' + esc(row.user_agent) + '">' + esc(ua) + "</span>");
  meta.push('配對於 <span title="' + esc(deviceWhen(row.created)) + '">' +
            esc(deviceAgo(row.created)) + "</span>");
  meta.push('最後使用 <span title="' + esc(deviceWhen(row.last_seen)) + '">' +
            esc(deviceAgo(row.last_seen)) + "</span>");
  if (row.expires) meta.push('到期 <span title="' + esc(deviceWhen(row.expires)) + '">' +
                             esc(deviceWhen(row.expires)) + "</span>");
  // 撤銷自己:**不是**一個「確定嗎?」小框,而是把後果整句寫在那一列上。
  // 「會登出」「要重掃 QR」「不可復原」三件事缺一不可 —— 少講一件,使用者
  // 就是在沒有資訊的情況下做不可逆的決定。
  const actions = confirming
    ? '<div class="dev-confirm" role="alert">' +
      '<p>這是你現在用的憑證。撤銷之後<strong>這台電腦會立刻登出</strong>，' +
      '而且無法復原 —— 要重新掃一次配對 QR 才能再進來。</p>' +
      '<div class="dev-confirm-acts">' +
      '<button type="button" class="btn btn-danger" data-dev-confirm="' + esc(id) + '">確定撤銷並登出</button>' +
      '<button type="button" class="btn-ghost" data-dev-cancel="1">取消</button></div></div>'
    : '<button type="button" class="btn-ghost dev-revoke" data-dev-revoke="' + esc(id) + '"' +
      (mine ? ' data-dev-self="1" title="撤銷這顆憑證會把這台電腦登出"' : ' title="撤銷這顆憑證"') +
      ">" + (mine ? "撤銷並登出…" : "撤銷") + "</button>";
  return '<div class="dev-row' + (mine ? " dev-row-me" : "") + '">' +
    '<div class="dev-main"><div class="dev-name">' +
    esc(clipText(row.name || "device", 40)) + tags.join("") + "</div>" +
    '<div class="dev-meta">' + meta.join("<span class=\"dev-dot\">·</span>") + "</div>" +
    '<div class="dev-id">憑證 ' + esc(clipText(id, 24)) + "</div></div>" +
    '<div class="dev-act">' + actions + "</div></div>";
}

function renderDevicesPanel() {
  const el = $("devices-body");
  if (!el) return;
  if (devicesPanel.status === "error") {
    el.innerHTML = '<p class="usage-empty">裝置清單讀取失敗：' + esc(devicesPanel.error) + "</p>";
    return;
  }
  if (devicesPanel.status !== "ready") { el.innerHTML = '<p class="usage-empty">讀取中…</p>'; return; }
  if (!devicesPanel.rows.length) {
    el.innerHTML = '<p class="usage-empty">目前沒有任何已配對的裝置憑證。' +
      '（用主 BRIDGE_TOKEN 進來的話，自己這一列本來就不在表裡。）</p>';
    return;
  }
  el.innerHTML = '<p class="dev-note">撤銷會把那顆憑證從主機上刪掉，' +
    '不可復原；對方要重新掃配對 QR 才能再連進來。</p>' +
    devicesPanel.rows.map(deviceRowHtml).join("") + voiceConsentRowHtml();
}

// 語音輸入的同意狀態。放在這個面板是因為它就是這個 console 的隱私/安全面 ——
// 「我同意過什麼、要去哪裡收回」應該和「哪些裝置連得進來」在同一頁。
// 瀏覽器根本沒有語音辨識時整列不出現(不存在的授權不需要被管理)。
function voiceConsentRowHtml() {
  if (!speechCtor()) return "";
  const on = voiceConsented();
  return '<div class="dev-row dev-voice"><div class="dev-main">' +
    '<div class="dev-name">語音輸入' +
    (on ? '<span class="dev-tag dev-tag-me">已同意外送</span>'
        : '<span class="dev-tag">未同意</span>') + "</div>" +
    '<div class="dev-meta">' + (on
      ? "按麥克風時，瀏覽器會把音訊送到它自己的辨識服務（Chrome 是 Google 的伺服器）轉文字。"
      : "第一次按麥克風時會先問你一次；在那之前不會開啟麥克風。") +
    "</div></div><div class=\"dev-act\">" +
    (on ? '<button type="button" class="btn-ghost" data-voice-revoke="1" ' +
          'title="之後按麥克風會重新問一次">取消同意</button>' : "") +
    "</div></div>";
}

// 撤銷。自己那一列由 UI 擋一次(confirmSelf),伺服器再擋一次 —— 即使
// 前端被繞過,沒帶 confirm_self 也撤不掉自己。
async function revokeDevice(id, confirmSelf = false) {
  try {
    const body = confirmSelf ? {id, confirm_self: true} : {id};
    const r = await api("/pair/revoke", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    if (r.status === 409) {               // 伺服器要求二次確認 → 攤開那一列
      devicesPanel.confirmSelf = id; renderDevicesPanel(); return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    if (!d.revoked) { toast("那顆憑證已經不在了（可能剛被別處撤掉）"); void loadDevices(); return; }
    if (confirmSelf) {
      // 自己的 token 已經不存在了 → **不要**再走 /console/logout(那支會用
      // 這顆死掉的 token 認證、吃 401,然後畫面卡在「尚未確認登出」)。
      // 直接清本地並回登入頁;同瀏覽器的其他分頁靠 LOGOUT_EVENT 一起鎖。
      try {
        localStorage.setItem(LOGOUT_EVENT, String(Date.now()));
        localStorage.removeItem(TOKEN_KEY);
        sessionStorage.removeItem(TOKEN_KEY);
        sessionStorage.removeItem(LOGOUT_EVENT);
      } catch (_) {}
      state.token = null;
      location.replace("/console?signin=1");
      return;
    }
    toast("已撤銷");
    devicesPanel.confirmSelf = "";
    void loadDevices();
  } catch (err) {
    toast("撤銷失敗：" + err.message, true);
  }
}

function wireDevicesPanel() {
  const open = $("devices-open");
  if (!open) return;
  open.classList.remove("hidden");
  open.addEventListener("click", openDevicesPanel);
  $("devices-close")?.addEventListener("click", () => $("devices-panel").close());
  $("devices-refresh")?.addEventListener("click", () => {
    devicesPanel.confirmSelf = ""; void loadDevices();
  });
  $("devices-body")?.addEventListener("click", (e) => {
    if (e.target.closest("[data-voice-revoke]")) {
      setVoiceConsent(false);
      toast("已取消語音輸入的同意");
      return;
    }
    const cancel = e.target.closest("[data-dev-cancel]");
    if (cancel) { devicesPanel.confirmSelf = ""; renderDevicesPanel(); return; }
    const go = e.target.closest("[data-dev-confirm]");   // 不叫 confirm:別遮蔽全域 confirm()
    if (go) { void revokeDevice(go.dataset.devConfirm, true); return; }
    const btn = e.target.closest("[data-dev-revoke]");
    if (!btn) return;
    if (btn.dataset.devSelf) {            // 自己 → 先攤開後果,不送出
      devicesPanel.confirmSelf = btn.dataset.devRevoke; renderDevicesPanel();
      $("devices-body").querySelector("[data-dev-confirm]")?.focus();
      return;
    }
    void revokeDevice(btn.dataset.devRevoke, false);
  });
}

// ═════════ 圖表與數學式(工單 #30 P3-3)═════════
// mermaid(```mermaid 區塊)與 KaTeX($…$ / $$…$$ / \(…\) / \[…\])兩支都
// **收進 repo**(來源、SHA、改了什麼見 mermaid-LICENSE.txt / katex-LICENSE.txt),
// 不掛 CDN —— 同 highlight.js 的理由:CSP 的 script-src 鎖 'self',而且 console
// 可能離線開。
//
// 兩支都**惰性載入**,而且退路一律是「原樣的純文字」:
//   ‧ mermaid 2.5 MB、KaTeX 275 KB + 字型 —— 不該在每次開頁時付。畫面上
//     真的出現 ```mermaid 區塊 / 數學界定符才去拉。
//   ‧ 載不到、畫不出來、公式有語法錯 → 什麼都不做,md.js 吐的 esc 過的
//     純文字就留在那裡。圖表是加分項,不是顯示前提。
//
// 安全:mermaid 走 securityLevel:"strict"(圖裡的標籤文字會被它自己消毒、
// HTML 標籤不給用);KaTeX 走預設的 trust:false(\href、\url 一律不信)。
// 這兩段原始碼都是 agent 吐的文字,不是我們寫的。

// ── mermaid ───────────────────────────────────────────────────────────
let mermaidLoad = null;
let mermaidTheme = "";             // 已 initialize 過的主題;換主題要重設
function loadMermaid() {
  if (window.mermaid) return Promise.resolve(window.mermaid);
  if (mermaidLoad) return mermaidLoad;
  mermaidLoad = new Promise((resolve) => {
    const tag = document.createElement("script");
    tag.src = "/console/static/mermaid.min.js";
    tag.async = true;
    tag.addEventListener("load", () => resolve(window.mermaid || null));
    // 載不到 → 回 null 不是 reject(同 loadHighlighter:呼叫端不該為了
    // 「圖畫不出來」寫一條錯誤處理路徑,它本來就該什麼都不做)。
    tag.addEventListener("error", () => resolve(null));
    document.head.appendChild(tag);
  });
  return mermaidLoad;
}

function mermaidInit(mermaid) {
  // console 的三個主題 → mermaid 的兩套內建主題。刻意**不**自製 themeVariables:
  // mermaid 的主題變數有數十個,手調一套只會在下次升級時悄悄走樣;兩套內建
  // 主題至少「深色主題不會配出白底圖」。
  const theme = (document.documentElement.dataset.theme === "dark") ? "dark" : "neutral";
  if (mermaidTheme === theme) return;
  mermaid.initialize({startOnLoad: false, securityLevel: "strict", theme,
                      fontFamily: "inherit"});
  mermaidTheme = theme;
}

let mermaidSeq = 0;
async function renderDiagrams(root) {
  const pending = (root || document).querySelectorAll(
    'pre.md-pre > code.language-mermaid:not([data-mmd])');
  if (!pending.length) return;
  const mermaid = await loadMermaid();
  if (!mermaid) return;
  mermaidInit(mermaid);
  for (const el of pending) {
    if (el.dataset.mmd) continue;          // await 期間可能已被別輪處理掉
    el.dataset.mmd = "1";
    const box = el.closest(".md-code");
    if (!box) continue;
    const src = el.textContent;
    const id = "mmd-" + (++mermaidSeq);
    let svg = "";
    try {
      ({svg} = await mermaid.render(id, src));
    } catch (err) {
      // 語法錯是**常態**(agent 會寫錯圖),不是這支程式的錯 → 不報錯、不吵
      // 使用者,原本的程式碼區塊就留在那裡給人讀。
      // mermaid 失敗時常把暫存節點留在 body,自己收掉。
      document.getElementById(id)?.remove();
      document.getElementById("d" + id)?.remove();
      continue;
    }
    if (!svg) continue;
    const fig = document.createElement("div");
    fig.className = "md-diagram";
    fig.innerHTML = svg;                   // securityLevel:"strict" 已消毒
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "md-diagram-src";
    toggle.textContent = "原始碼";
    toggle.title = "顯示／隱藏這張圖的 mermaid 原始碼";
    fig.appendChild(toggle);
    box.classList.add("md-code-folded");   // 收起原始碼,但**不是**丟掉
    box.parentNode.insertBefore(fig, box);
  }
}

// 換主題:已經畫出來的圖要跟著換(深色主題配白底圖很難看,而且那是「看起來
// 像壞掉」的那種難看)。把圖拆掉、記號清掉,再讓 renderDiagrams 重畫一次。
function remermaidForTheme() {
  if (!window.mermaid) return;             // 還沒載過 = 畫面上沒有圖,不用管
  const cards = document.getElementById("cards");
  if (!cards) return;
  for (const fig of cards.querySelectorAll(".md-diagram")) fig.remove();
  for (const box of cards.querySelectorAll(".md-code-folded")) box.classList.remove("md-code-folded");
  for (const code of cards.querySelectorAll("code.language-mermaid[data-mmd]")) delete code.dataset.mmd;
  void renderDiagrams(cards);
}

// ── KaTeX ─────────────────────────────────────────────────────────────
let katexLoad = null;
function loadKatex() {
  if (window.katex) return Promise.resolve(window.katex);
  if (katexLoad) return katexLoad;
  katexLoad = new Promise((resolve) => {
    // CSS 與字型:katex.min.css 已改寫成「字型拍平在同一層」(原因見
    // katex-LICENSE.txt —— 遠端範圍的白名單 regex 不含斜線,子目錄取不到)。
    if (!document.getElementById("katex-css")) {
      const css = document.createElement("link");
      css.id = "katex-css"; css.rel = "stylesheet";
      css.href = "/console/static/katex.min.css";
      document.head.appendChild(css);
    }
    const tag = document.createElement("script");
    tag.src = "/console/static/katex.min.js";
    tag.async = true;
    tag.addEventListener("load", () => resolve(window.katex || null));
    tag.addEventListener("error", () => resolve(null));
    document.head.appendChild(tag);
  });
  return katexLoad;
}

// 界定符四組,由長到短(`$$` 一定要比 `$` 先比)。
//   1/2 → 行內的 $$…$$ 與 \[…\](顯示模式)
//   3   → \(…\)(行內模式)
//   4   → $…$:前後都不准是空白,避免把「$5 美元」「價差 $3」這種金額
//         當成公式(接縫兩側要緊貼非空白字元才算)。
const MATH_RE = /\$\$([^$]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$([^\s$][^$\n]*?[^\s$]|[^\s$])\$/g;
// 便宜的預篩:整個回合裡連一個界定符都沒有,就不該為了「沒有數學式」去付
// 275 KB 的下載。
const MATH_HINT = /\$\$|\\\(|\\\[|\$[^\s$]/;
// 這些標籤底下的文字不碰:程式碼區塊裡的 `$PATH` 不是公式,連結文字與
// 搜尋命中的 <mark> 動了會把既有行為弄壞。
const MATH_SKIP = new Set(["CODE", "PRE", "SCRIPT", "STYLE", "TEXTAREA", "A",
                           "BUTTON", "KBD", "MARK"]);
// 純數字/逗點/句點的「公式」一律不算 —— 那是金額(`$1,200$` 這種寫法在真的
// 數學式裡幾乎不存在,在帳單裡天天出現)。
const MATH_NUMERIC = /^[\d\s,.]+$/;

function mathNode(katex, tex, display) {
  const span = document.createElement("span");
  span.className = display ? "md-math md-math-block" : "md-math";
  // throwOnError:true + 自己接住 —— KaTeX 的 false 模式會把壞公式畫成紅字,
  // 但交辦單要的退路是「原樣的純文字」,所以寧可整段不動。
  katex.render(tex, span, {displayMode: display, throwOnError: true,
                           strict: "ignore"});
  return span;
}

// 整段就是一條顯示公式的情況($$ 自己一行、式子在中間)。md.js 把段落裡的
// 換行渲染成 <br>,所以這種式子在 DOM 裡是被 <br> 切開的好幾個文字節點 ——
// 單純走文字節點永遠接不回來,要在段落層級先處理掉。
function mathWholeBlock(p) {
  let text = "";
  for (const n of p.childNodes) {
    if (n.nodeType === 3) text += n.nodeValue;
    else if (n.nodeName === "BR") text += "\n";
    else return null;                      // 段落裡有別的元素 → 不是純公式
  }
  const m = /^\s*\$\$([\s\S]+)\$\$\s*$/.exec(text) || /^\s*\\\[([\s\S]+)\\\]\s*$/.exec(text);
  return m ? m[1].trim() : null;
}

function mathTextNodes(turn) {
  const out = [];
  const walk = document.createTreeWalker(turn, NodeFilter.SHOW_TEXT, {
    acceptNode(n) {
      for (let el = n.parentElement; el && el !== turn.parentElement; el = el.parentElement)
        if (MATH_SKIP.has(el.tagName)) return NodeFilter.FILTER_REJECT;
      // lastIndex 是有狀態的 —— 用一次性 regex 測,別共用 MATH_RE。
      return new RegExp(MATH_RE.source).test(n.nodeValue)
        ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
    },
  });
  for (let n = walk.nextNode(); n; n = walk.nextNode()) out.push(n);
  return out;
}

function mathReplaceTextNode(katex, node) {
  const text = node.nodeValue;
  const re = new RegExp(MATH_RE.source, "g");
  const frag = document.createDocumentFragment();
  let last = 0, hit = false, m;
  while ((m = re.exec(text))) {
    const tex = (m[1] ?? m[2] ?? m[3] ?? m[4] ?? "").trim();
    const display = m[1] != null || m[2] != null;
    if (!tex || (!display && MATH_NUMERIC.test(tex))) continue;   // 金額,不是公式
    let span;
    try { span = mathNode(katex, tex, display); } catch (_) { continue; }  // 語法錯 → 原文留著
    if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
    frag.appendChild(span);
    last = m.index + m[0].length;
    hit = true;
  }
  if (!hit) return;
  if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
  node.parentNode.replaceChild(frag, node);
}

async function renderMath(root) {
  const turns = Array.from((root || document).querySelectorAll(".turn:not([data-math])"));
  if (!turns.length) return;
  const candidates = turns.filter(t => MATH_HINT.test(t.textContent || ""));
  // 掃過的都標記(含完全沒有數學式的)—— 否則每次 renderCards 都要把整個
  // 卡片流的 textContent 再掃一遍。內容重建時 renderCards 會把記號清掉。
  for (const t of turns) t.dataset.math = "1";
  if (!candidates.length) return;
  const katex = await loadKatex();
  if (!katex) return;                      // 載不到 → 原文留著
  for (const turn of candidates) {
    try {
      for (const p of turn.querySelectorAll("p")) {
        const tex = mathWholeBlock(p);
        if (!tex) continue;
        let span;
        try { span = mathNode(katex, tex, true); } catch (_) { continue; }
        p.replaceChildren(span);
      }
      for (const node of mathTextNodes(turn)) mathReplaceTextNode(katex, node);
    } catch (err) {
      reportConsoleError("renderMath", err);   // 渲染炸了不准吃掉原文
    }
  }
}

// ═════════ 語音輸入(工單 #30 P3-2)═════════
// 用瀏覽器內建的 SpeechRecognition(Chrome/Safari 的 webkit 前綴版),**不架
// 自己的 STT**(交辦單指定)。
//
// 三個刻意的設計:
//  1. **不支援就整顆藏起來**。按了沒反應的按鈕比沒有這顆按鈕更糟 —— Firefox
//     到現在都沒有這支 API,畫面上留一顆死鈕只會讓人以為「主機壞了」。
//  2. **辨識中的暫定文字不進輸入框**,只在語音列上預覽。暫定結果會一直被
//     改寫,直接灌進 textarea 會把使用者自己打的草稿攪爛(而草稿是會存回
//     主機的)。只有 isFinal 的段落才落進輸入框。
//  3. **語音要上網這件事寫在畫面上**。Chrome 的實作是把音訊送到 Google 的
//     伺服器辨識 —— Console 是私人控制台,使用者有權在按下去之前就知道這件
//     事,而不是事後在隱私權政策裡讀到。
const VOICE_LANG_KEY = "pocket-console-voice-lang";
// 事前同意(2026-12-23 追補)。原本只把「語音會送到廠商伺服器」寫在按鈕的
// title 上 —— 那是**事後**才讀得到的位置:滑鼠停在鈕上才會出現,而按鈕的人
// 通常直接按下去。Console 是一台機器的鑰匙,這種外送在第一次發生之前要明白
// 問一次,而且要可以撤回(撤回入口在「已配對的裝置與憑證」面板,
// 那裡本來就是這個 console 的隱私/安全面)。
const VOICE_CONSENT_KEY = "pocket-console-voice-consent";
// 借來的瀏覽器(console-remote)**不記住**這個同意,只存在這個分頁的記憶體裡。
// 兩個理由:
//   1. 撤回入口在「已配對的裝置與憑證」面板,而那個面板在遠端範圍下根本
//      不存在(取不到 /pair/devices)—— 記住一個**撤不掉**的同意,等於同意框
//      裡「隨時可以撤回」那句話是假的。
//   2. 別人的電腦正是最不該留下「可以把音訊送到 Google」這種記憶的地方。
//      代價只是每次重開分頁要再按一次同意,而借用本來就是短暫的。
let voiceConsentSession = false;
const VOICE_LANGS = [
  {code: "zh-TW", label: "中文", short: "中"},
  {code: "en-US", label: "English", short: "EN"},
];
// 自動重啟上限:Chrome 的 continuous 模式常在幾秒靜音後自己 end,不接回去
// 的話一句話講到一半就斷。但「無上限重啟」在權限被收回時會變成無窮迴圈,
// 所以給一個夠用又有限的天花板。
const VOICE_MAX_RESTARTS = 40;
const voice = {rec: null, active: false, stopping: false, restarts: 0, lang: "zh-TW"};
// 「語音會送到瀏覽器廠商的伺服器」這件事要在**按下去之前**就看得到,所以它是
// 閒置態的 title,而不是按下去之後才跳的提示。renderVoiceBar 每次都會重設
// title,所以這句必須在它手上 —— 放在 wireVoice 裡會被下一次 render 洗掉。
const MIC_TITLE_IDLE = "語音輸入（辨識由瀏覽器處理，Chrome 會把語音送到 Google 的伺服器）";

function speechCtor() {
  try { return window.SpeechRecognition || window.webkitSpeechRecognition || null; }
  catch (_) { return null; }
}

function voiceConsented() {
  if (borrowed()) return voiceConsentSession;
  try { return localStorage.getItem(VOICE_CONSENT_KEY) === "1"; } catch (_) { return false; }
}
function setVoiceConsent(on) {
  voiceConsentSession = !!on;
  try {
    // 借用範圍只動記憶體那一份 —— 連「寫了又刪」都不要,免得在別人的瀏覽器
    // 裡留下痕跡。
    if (borrowed()) { /* 刻意不碰 localStorage */ }
    else if (on) localStorage.setItem(VOICE_CONSENT_KEY, "1");
    else localStorage.removeItem(VOICE_CONSENT_KEY);
  } catch (_) {}
  renderVoiceBar();
  if (!on && voice.active) voiceStop();   // 撤回同意就當場停止聆聽
  if ($("devices-panel")?.open) renderDevicesPanel();
}

// 麥克風鈕真正呼叫的入口:沒同意過就先問,不要先開麥克風。
function voiceRequest() {
  if (voice.active) { voiceStop(); return; }
  if (voiceConsented()) { voiceStart(); return; }
  const dlg = $("voice-consent");
  if (!dlg) return;                        // 對話框不在 → 寧可不啟動
  // 借用範圍沒有那個面板,所以也不要承諾去那裡撤回(見 voiceConsentSession)。
  const note = $("voice-consent-revoke-note");
  if (note) {
    note.textContent = borrowed()
      ? "這台是借用授權，所以同意只對這個分頁有效 —— 關掉分頁就失效，下次會再問一次。"
      : "隨時可以在「已配對的裝置與憑證」面板裡取消同意。";
  }
  if (!dlg.open) dlg.showModal();
  $("voice-consent-ok")?.focus();
}

function voiceLangInfo(code) {
  return VOICE_LANGS.find(l => l.code === code) || VOICE_LANGS[0];
}
function loadVoiceLang() {
  try {
    const saved = localStorage.getItem(VOICE_LANG_KEY);
    if (saved && VOICE_LANGS.some(l => l.code === saved)) voice.lang = saved;
  } catch (_) {}
  return voice.lang;
}
function setVoiceLang(code) {
  voice.lang = voiceLangInfo(code).code;
  try { localStorage.setItem(VOICE_LANG_KEY, voice.lang); } catch (_) {}
  renderVoiceBar();
  if (voice.active) { voiceStop(); setTimeout(voiceStart, 120); }  // 換語言要重開辨識器
}

// 把辨識出來的一段話接進輸入框的游標處。
// 中文詞間不放空白、英文要放 —— 判準是「接縫兩側是不是 ASCII 字母數字」,
// 不是「使用者選了哪個語言」(中文句子裡夾英文單字是常態)。
function voiceInsert(text) {
  const el = $("input");
  if (!el || !text) return;
  const at = el.selectionStart ?? el.value.length;
  const head = el.value.slice(0, at), tail = el.value.slice(at);
  const prev = head.slice(-1);
  const needSpace = !!prev && !/\s/.test(prev) &&
    (/[A-Za-z0-9]/.test(prev) && /^[A-Za-z0-9]/.test(text));
  const piece = (needSpace ? " " : "") + text;
  el.value = head + piece + tail;
  const caret = head.length + piece.length;
  el.setSelectionRange(caret, caret);
  autosize();
  if (state.current) draftFor(state.current).text = el.value;
}

function renderVoiceBar() {
  const bar = $("voice-bar");
  if (!bar) return;
  const info = voiceLangInfo(voice.lang);
  const btn = $("voice-lang");
  if (btn) {
    btn.textContent = info.short;
    btn.title = "辨識語言：" + info.label + "（點一下切換）";
    btn.setAttribute("aria-label", "辨識語言：" + info.label + "，點一下切換");
  }
  bar.classList.toggle("hidden", !voice.active);
  const mic = $("mic");
  if (mic) {
    mic.setAttribute("aria-pressed", voice.active ? "true" : "false");
    mic.classList.toggle("mic-on", voice.active);
    mic.title = voice.active ? "停止語音輸入" : MIC_TITLE_IDLE;
  }
}

function voiceStop() {
  voice.stopping = true;
  voice.active = false;
  try { voice.rec?.stop(); } catch (_) {}
  voice.rec = null;
  const interim = $("voice-interim");
  if (interim) interim.textContent = "";
  renderVoiceBar();
}

function voiceStart() {
  const Ctor = speechCtor();
  if (!Ctor) return;                      // 到不了這裡(鈕本來就藏著),保個底
  if (voice.active) { voiceStop(); return; }
  let rec;
  try { rec = new Ctor(); } catch (err) {
    reportConsoleError("voiceStart", err);
    toast("這個瀏覽器叫不起語音辨識", true);
    return;
  }
  rec.lang = voice.lang;
  rec.continuous = true;
  rec.interimResults = true;
  rec.maxAlternatives = 1;
  voice.rec = rec; voice.active = true; voice.stopping = false; voice.restarts = 0;
  $("voice-state").textContent = "聆聽中…";
  renderVoiceBar();

  rec.onresult = (e) => {
    let interim = "";
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const r = e.results[i];
      const text = (r[0]?.transcript || "").trim();
      if (!text) continue;
      if (r.isFinal) voiceInsert(text);   // 只有定稿才進輸入框(見檔頭第 2 點)
      else interim += text;
    }
    const el = $("voice-interim");
    if (el) el.textContent = interim ? clipText(interim, 80) : "";
  };

  rec.onerror = (e) => {
    const code = e?.error || "";
    if (code === "no-speech" || code === "aborted") return;   // 不是錯,別吵
    voice.active = false;                 // 擋掉 onend 的自動重啟
    if (code === "not-allowed" || code === "service-not-allowed")
      toast("瀏覽器沒給麥克風權限 —— 要在網址列的權限選單裡允許這個網站用麥克風", true);
    else if (code === "network")
      toast("語音辨識連不上（瀏覽器的辨識服務需要網路，離線時用不了）", true);
    else if (code === "audio-capture")
      toast("找不到麥克風", true);
    else toast("語音辨識出錯：" + code, true);
    voiceStop();
  };

  rec.onend = () => {
    // 使用者沒按停、也沒出錯 → 接回去(Chrome 的 continuous 常自己 end)。
    if (voice.active && !voice.stopping && voice.restarts < VOICE_MAX_RESTARTS) {
      voice.restarts++;
      try { rec.start(); return; } catch (_) { /* 落到下面收尾 */ }
    }
    voiceStop();
  };

  try { rec.start(); } catch (err) {
    reportConsoleError("voiceStart.start", err);
    voiceStop();
    toast("語音輸入啟動失敗", true);
  }
}

// 只有真的有這支 API 才把鈕放出來(見檔頭第 1 點)。
function wireVoice() {
  const mic = $("mic");
  if (!mic) return;
  if (!speechCtor()) return;              // 不支援 → 鈕維持 hidden,什麼都不綁
  loadVoiceLang();
  mic.classList.remove("hidden");
  mic.addEventListener("click", voiceRequest);
  $("voice-consent-ok")?.addEventListener("click", () => {
    $("voice-consent").close();
    setVoiceConsent(true);
    voiceStart();
  });
  $("voice-consent-cancel")?.addEventListener("click", () => $("voice-consent").close());
  $("voice-stop")?.addEventListener("click", voiceStop);
  $("voice-lang")?.addEventListener("click", () => {
    const i = VOICE_LANGS.findIndex(l => l.code === voice.lang);
    setVoiceLang(VOICE_LANGS[(i + 1) % VOICE_LANGS.length].code);
  });
  renderVoiceBar();
}

async function main() {
  wire();
  wireVoice();                 // 語音輸入(P3-2):不支援就整顆藏著
  if (!(await bootstrap())) return;
  await identifyPersonalLogin();
  if (sessionStorage.getItem(LOGOUT_EVENT)) { await leaveConsole(); return; }
  await loadSessions();
  void window.PocketSessionOps?.loadCapabilities();
  void window.PocketSessionOps?.loadHub();
  if (signingOut) return;
  if (document.body.dataset.consoleAccess !== "remote") {
    void loadPrefs();          // 伺服器端偏好(釘選/資料夾/模板)
    loadUsage(); setInterval(() => { if (!signingOut) loadUsage(); }, 120000);
    $("usage").addEventListener("click", openUsagePanel);
    $("usage-close")?.addEventListener("click", () => $("usage-panel").close());
    $("usage-refresh")?.addEventListener("click", () => {
      usagePanel.status = "loading"; usagePanel.data = null; renderUsagePanel(); void loadUsage();
    });

    wireDevicesPanel();        // 已配對裝置／憑證(P3-1)
  }
  if ("serviceWorker" in navigator) {
    // scope 要 /console —— sw.js 由 bridge 從 /console/sw.js 服務並帶
    // Service-Worker-Allowed 標頭(放在 static/ 下的話管不到本頁)。
    navigator.serviceWorker.register("/console/sw.js", { scope: "/console" })
      .catch(() => { /* 裝不起來不影響使用,不要吵使用者 */ });
  }
  // 全域 SSE:任何 session 狀態變動都刷新列表(無 410 問題,見規格)
  if (document.body.dataset.consoleAccess === "remote") {
    // 2026-11-21(W1-⑤):從常駐 10s 輪詢改訂閱 roster 差分 SSE(已進遠端白名單,
    // bridge 端已把 last_turn_summary 消毒掉 —— 遠端不會收到真實訊息內容,
    // 只有「有變化了」這個信號)。收到 sessions.changed 就照舊整包重抓
    // /app/v2/sessions(本來就有完整的遠端授權投影,不改資料形狀依賴)。
    // 斷線時 sseStream 自己指數退避重連;visibilitychange 保留當補漏安全網
    // (分頁被瀏覽器凍結太久,回來時連線可能早就斷了卻還沒偵測到)。
    state.stopList = sseStream("/app/v2/sessions/roster/events", state.token, {
      onEvent: ({data}) => { if (data?.type === "sessions.changed") scheduleListRefresh(); },
      onError: () => setConn(false, "清單即時連線斷線,重連中…"),
      onOpen: () => {},
      onDenied: code => { if (code === 401) void leaveConsole(); else setConn(false, "無權讀取清單更新"); },
    });
    // 修 ①：切回這個分頁時帶 resetOrder —— 人離開過，回來要看到**現在**的次序，
    // 不是離開前凍結的那份。這是重排最安全的時機（手不在清單上）。
    document.addEventListener("visibilitychange", () => { if (!document.hidden && !signingOut) loadSessions(true); });
    return;
  }
  let listCursor = 0;
  state.stopList = sseStream(() => "/app/v2/events?follow=true&since_seq=" + listCursor, state.token, {
    onEvent: ({data}) => {
      if (!Number.isSafeInteger(data?.seq) || data.seq <= listCursor) return;
      listCursor = data.seq;
      handleListEvent(data);
    },
    onError: () => setConn(false, "事件流斷線,重連中…"),
    // 重連成功必須**主動對帳**(工單 #75):斷線窗口裡的 approval.resolved
    // 理論上由 since_seq 補發,但 bridge 整個重啟(或垂死瞬間)那幾秒的
    // 廣播可能根本沒落地 —— 機主 12-27 實錘:重啟腰斬的提問卡在畫面上
    // 殘留成「按了沒反應」的殭屍。重連即重拉 sessions(meta.approval 一併
    // 回來),殭屍卡在 renderApproval 時自然收掉。首連跳過:main() 已載過。
    onOpen: () => { if (opsLaneOpened) { clearTimeout(listTimer); loadSessions(); } opsLaneOpened = true; },
    onDenied: code => { if (code === 401) void leaveConsole(); else setConn(false, "無權讀取事件"); },
  });
}
let listTimer = null;
let opsLaneOpened = false;   // 工單 #75:首連不重拉,重連才對帳
function scheduleListRefresh() { clearTimeout(listTimer); listTimer = setTimeout(loadSessions, 800); }

// 全域事件分派。舊版**連 `data.type` 都沒讀**,每一種型別都塌縮成同一個
// 800ms debounce 重抓 —— `approval.resolved`(bridge.py:3093)就是為了
// 「所有端收到即收卡,不留懸空」才加的 persisted 事件,被當成刷新鈴等於
// 把它的意義丟掉:別的端答掉之後,這裡還掛著一顆按下去吃 409 的按鈕。
//
// Message/read deltas update in place; approvals still reconcile immediately.
function handleListEvent(ev) {
  window.PocketSessionOps?.onEvent(ev);
  if (ev?.type === "approval.resolved") {
    noteApprovalResolved(ev.data?.approval_id);
    renderApproval(); renderAwaiting(); renderHome(); renderSessions();
    clearTimeout(listTimer); listTimer = null;
    loadSessions();          // 立即對帳,不等 debounce
    return;
  }
  if (!applyListEvent(ev)) scheduleListRefresh();
}

main();
