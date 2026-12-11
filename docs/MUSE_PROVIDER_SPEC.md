# MUSE PROVIDER — MSP 協定 dossier 與門面設計(2026-12-11)

> 來源:官方文件八頁 + SDK 文件站(docs 1.4,schema fingerprint sha256:1ba3f8…)
> 多代理偵查 + 合成。**狀態:未經真機驗證** —— §3 的 E0-E11 實驗跑完、
> §4 懸問定案之前,涉及 wire 形狀的程式碼一律以 schema dump(E2)與實測為準,
> 本文件僅為實作藍圖。驗證後把答案回填到 §4 並去掉本段警語。

# MUSE (MSP) PROVIDER — PROTOCOL ARCHITECTURE REPORT
Code grounding verified against the worktree copy at /Users/xcash/BuildLocal/hsb-muse (acp_rail.py, grok_sdk.py, gemini_provider.py:761 AntigravityClient, bridge.py:32057 _gm_normalize_options, bridge.py:27915-28015 _oc_approval_record/_oc_approval_upsert/_oc_approval_mark, bridge.py:27835 _OC_APPROVAL_LIST_METHODS reseed pattern, bridge.py:31165-31195 reseed-on-connect).

════════════════════════════════════════════
## 1. MSP DOSSIER (merged authoritative reference)

### 1.1 Transport & envelope
- NDJSON JSON-RPC 2.0 over stdio; client spawns `muse serve`; connection lifetime = process lifetime. v1 host accepts EXACTLY ONE client connection (stdio makes this structural). Frame cap 10 MiB.
- Exactly four frame shapes: request {id, method, params?}, notification {method, params?}, success {id, result:object}, error {id, error:{code,message,data?}}. `params` omitted entirely when empty, never null. `result` always a JSON object, never a scalar. Receivers MUST ignore unknown top-level members.
- Server→client notifications carry top-level `emittedAtMs` beside method (NOT inside params) — emission time, not authoritative event time. acp_rail already ignores unknown top-level members, so this is free.
- IDs: client request ids = client-chosen string|int, unique among in-flight per connection. Server-initiated request ids (approval/userInput prompts) = positive int from a per-process monotonic counter, in their OWN id space; responses match on direction+id. Null id only on parse-error frames. Implication for the rail: a frame with {id, method} is a server request; {id, result|error} is a response to us — the rail's existing branch logic is already correct for MSP despite the two id spaces being numerically overlapping.
- Domain ids (sessionId, turnId, itemId, approvalId) are server-minted unless a method says otherwise; echo byte-exactly; treat as opaque.
- `commandId`: client-minted UUID, required on EVERY state-changing method; missing → invalidParams. The idempotency page says UUIDv7; the wire page does not mandate v7 but examples match. Decision: mint v7 (trivial, ~10 lines: 48-bit unix-ms + version/variant bits + random) — it costs nothing and the fresh-turn turnId derives from it, so time-ordered ids also help debugging.
- `trace` (W3C) optional on requests; we don't send it.

### 1.2 Handshake
- initialize (request) → result contains at least `schema.fingerprint` and capabilities; then client sends `initialized` notification (the only client→server notification; no emittedAtMs). Until then, other calls get invalidRequest/notInitialized; initialize twice → alreadyInitialized.
- Fingerprint check: compare initialize's schema.fingerprint against the fingerprint of the schema the implementation was built against (`muse schema generate-json-schema`); mismatch = log loudly + continue best-effort (do not hard-fail; open-set discipline).
- Capability grants and notification OPT-OUTS happen only at handshake (exact field shape UNKNOWN — read it from the generated JSON schema, probe E2). capabilityRequired (-32010) mid-session ⇒ must reconnect (drop proc, respawn, re-handshake).
- Gate: when the experimental SDK tier is off, `muse serve` exits with code 5 (same for `muse acp`, which prints "not available in this build" to stderr). Detect: proc dies during initialize with returncode 5 → translate to a dedicated "MSP gate closed" message, not a generic timeout.

### 1.3 Session lifecycle
- One `muse serve` process holds ZERO OR MORE loaded sessions; every method addresses by sessionId ⇒ docs support multiplexing all bridge conversations over ONE resident process/connection. VERDICT: single resident process, many sessions. Residual unknown is only concurrent-turn behavior across sessions (live experiment #2, probe E6) — addressing is settled by the docs.
- session/start {commandId required; workspaceRoot (absolute; folded into first metadata record); optional sessionId, approvalMode, permissionProfile, modelId, previousSessionId, clear, config, …} → SessionStartResult (fields unfetched; schema dump will give them). sessionId is UUIDv7 and doubles as wire id + stream id + on-disk directory name. session/start auto-subscribes the calling connection to the session's view events (confirmed; so do session/resume and session/fork).
- session/resume {commandId, sessionId required; cursor (null OK), excludeItems (default false), history preference, …}. With excludeItems:true → only metadata + live resume state; history paged via view/page. Cursor given → suffix-only, subscription starts strictly after cursor, mode "none". Without cursor → rung ladder (anchored snapshot → inline → snapshot → pending cut → elided variants → none); the `mode` field reports what was SERVED; unknown mode ⇒ page it yourself. Resume result carries pending-request pointers AND the server re-issues each pending approval/userInput request on the new connection (field name unknown — schema dump).
- Resume failure vocabulary: notFound(-32011, data.reason=missingAnchor) = cursor never existed → reopen once WITHOUT cursor, save new one; boundaryPruned(-32042) carries latest boundary cursor → re-anchor there; viewTruncated(-32040) → fail typed with earliest cursor, never skip events. Stale-but-real cursor silently falls back to snapshot semantics.
- Writer lease: on-disk, OS-released on host death. Second host contending → sessionInUse(-32021). No documented takeover/force. Host death mid-turn → a synthesized `failed` terminal on next resume/read (that terminal has NO `error` member, only free-text `reason` — check error presence before reading error.kind).
- Closing stdin = orderly drain (this is our graceful-shutdown lever); kill writes nothing, next load backstops.
- session/list: read-only, never touches leases; cursor-paged; filter/limit(≤200)/updatedAfter/workspaceRoot. We don't need it for v1 (bridge keeps its own registry), but it's a cheap diagnostics call.

### 1.4 Turn state machine
- turn/start {commandId, sessionId, input:TurnInputPart[] non-empty; optional displayText (transcript-only, never model-visible), ifBusy (default "queue"; also steer, replace), reasoningEffort, workspaceRoots} → ACK = ADMISSION ONLY (commandAcceptedResult: echoed commandId, commandAckStatus e.g. "accepted", disposition enum, and the turn id). The ack never means finished.
- turnId derivation: fresh turn ⇒ turnId == commandId (ack, turn/started, item events all share it). QUEUED submit mints its turnId AT ADMISSION (may differ!) — so the ack's turn-id field is authoritative; commandId is only the a-priori guess. Steered submit's ack names the running turn that absorbed the input; steer NEVER emits turn/started.
- Events: turn/started (fresh = immediately; queued = at launch boundary) → item/started → item/delta* → item/updated (revision-bumped non-terminal) → item/completed (terminal authoritative object) → turn/completed {state: completed | cancelled | failed — OPEN SET, treat unknown as failed-ish terminal}. failed carries TurnError{kind,message,retryable} (absent for host-death synth). Mid-turn failures arrive as the terminal EVENT, not as a JSON-RPC error.
- turn/unqueued: terminal for a reclaimed queued turn — NO turn/completed follows. Any waiter that folds only turn/completed hangs. Our turn-waiter must fold BOTH.
- A queued/replace follow-up whose launch fails at the terminal boundary ends with a failed turn/completed and NO preceding turn/started — never gate the waiter on seeing turn/started.
- Stop lanes: turn/interrupt (priority lane, retract intent, user gesture) and turn/cancel (plain programmatic) — both fold the SAME `cancelled` terminal; acceptance of the stop command only means it was admitted; the turn is over only when its cancelled terminal folds. Neither kills background tasks; neither consumes an already-queued successor. Always pass explicit turnId (target-less forms re-resolve at a restarted host and can hit the wrong turn; stop commands have NO durable dedupe).
- turn/steer {commandId, expectedTurnId, input} — exact-target, refused if that turn is no longer active (no error code documented; malformed UUID → invalidParams). v1 bridge: not used.

### 1.5 Event flow / view model / do we need view/subscribe?
- session/start / resume / fork AUTO-SUBSCRIBE the calling connection to that session's view events. Since the bridge is the starter/resumer of every session it cares about, view/subscribe should NOT be needed for deltas. HOWEVER the docs never explicitly say item/* flows without an explicit subscription on a plain connection ⇒ this is LIVE EXPERIMENT #1 (probe E5): run a turn right after session/start and observe whether item/delta arrives with no view/subscribe call.
- item fold rules: item/started opens (carries kind — toolCall confirmed; text/reasoning kinds unconfirmed, schema dump will enumerate ItemKind); item/updated replaces only when incoming `revision` is higher; item/completed is authoritative; ACCEPT updated/completed for an itemId never seen starting. item/delta {itemId, sessionId, delta:string, field (dotted path, default "text"), viewCursor (strictly monotonic)} — UTF-8-safe appends; deltas never bump revision; concatenation in cursor order == field on item/completed unless saturated (then final object has truncated:true and deltas stop). Deltas are ephemeral: opt-out-able per connection, NOT replayed by paged reads.
- Backpressure: ingress/processing queues bounded → reject with overloaded(-32001), they do not buffer. Command plane admission queue → backpressured(-32031) (data carries queue capacity; field name unknown). Outbound per-connection notification queue bounded; overflow COLLAPSES the backlog into one `view/gap` per subscription. Nothing is dropped without a gap; the durable log is untouched; cursor reads recover everything.
- PROTECTED set (never gapped, small reserved queue): responses; approval/request, userInput/request (+ experimental admission/request); approval/resolved, userInput/settled (+ admission/resolved); view/gap; deprecation notice. ⚠️ turn/completed is NOT in the documented protected set ⇒ a slow consumer could in principle get its turn terminal swallowed into a view/gap. CONSEQUENCE (load-bearing for the facade): on view/gap the client MUST catch up by cursor via view/page before trusting liveness — our turn-waiter must treat view/gap as "go page (gap_cursor, head] now and look for the terminal", plus keep a hard per-turn timeout as backstop. (Also: drain stdout continuously on a dedicated reader and never block it on UI/disk — acp_rail's _read_loop already satisfies this as long as handlers stay non-blocking.)
- view/page: returns view events for cursor catch-up (params/result unfetched — schema dump). view/subscribe {sessionId, after?}: re-attach path; with `after` replays (after, head] then live; without, "from now".

### 1.6 Approvals (durable — mandated model A2, openclaw-style)
Wire names (all confirmed):
- `approval/request` — SERVER-INITIATED JSON-RPC REQUEST to the subscribed connection. Payload: subject, correlation ids, server-minted choice menu (choiceId; client NEVER constructs choices). The reply is ONLY a presentation receipt — it changes no state, and there is no dismiss-without-deciding. Docs say "Answer the approval/request request, not the view event" — i.e. reply a receipt to the request frame (so the server knows it was presented) but decide via the command. Receipt result shape unknown; `{}` is the natural candidate (success result is "always a JSON object, possibly empty") — verify in probe E7.
- `approval/requested` — the view-stream NOTIFICATION with the same payload (unprotected; can be gapped; recoverable via view/page).
- `approval/decide` — idempotent COMMAND: {commandId, sessionId, approvalId, requirementId, choiceId}. Errors: approvalAlreadyResolved(-32051) ⇒ treat as already-settled, reconcile record; approvalChoiceInvalid(-32052) ⇒ our menu is stale/wrong, refetch; approvalRequirementStale(-32053) ⇒ requirement changed, refetch via listPending and re-card; approvalResolving(-32059) ⇒ transient, short retry; approvalBrokerUnavailable(-32058)/approvalReviewerUnavailable(-32054) ⇒ retryable-ish, back off.
- `approval/resolved` — view event broadcast to EVERY connection (including the decider) after the terminal record is durable. This is the authoritative close signal (protected).
- `approval/listPending` — exists in the methods index (params/result shape unknown; scope global vs per-session unknown — probe E7c). Also seen: approval/reviewing, approval/updated notifications.
- Approvals NEVER expire in v1, park the turn, survive restarts; on session/resume the server re-issues pending requests on the new connection. Durable identity = approvalId (request ids are connection-scoped).

### 1.7 userInput
- `userInput/requested` notification (unprotected) and a server-initiated request (the type comment mentions userInput/request; absent from methods list — consistent with server→client direction; confirm in probe E7). Params: userInputId, itemId (the waiting toolCall view item), toolCallId, toolName, turnId, sessionId, questions[1..3], autoResolutionMs per question, viewCursor, sourceRange?. Unanswered prompt settles as timedOut after autoResolutionMs × #questions (deadline recorded durably) — i.e. THE SERVER CLEANS UP BY ITSELF.
- Answer via userInput/answer / cancel / clarify / interrupt (params unfetched); confirm via userInput/settled (protected) with the same userInputId.
- v1 fail-safe (facade §2.8): receipt the request frame, surface a visible system card ("Muse 在等你回答…" + question text), do NOT auto-answer; let autoResolution settle it. Full userInput UI is phase 2.

### 1.8 Error table with retry policy
Code | Name | Policy
-32700 parseError | our bug; no retry; id null
-32600 invalidRequest (incl. notInitialized/alreadyInitialized) | no retry; if notInitialized → re-handshake (drop proc)
-32601 methodNotFound | feature-detect result; no retry; kind=experimentalRequired ⇒ gate message
-32602 invalidParams | no retry; kind=experimentalRequired ⇒ gate message
-32603 internal | fatal for that request; no auto-retry
-32001 overloaded | THE broadly retryable error: exponential backoff + jitter, SAME commandId
-32002 inputTooLarge | shrink input (data.limitBytes is runtime truth); never retry as-is
-32010 capabilityRequired | reconnect (grants only at handshake); data.capability
-32011 notFound | reason=missingAnchor ⇒ reopen without cursor
-32013 interrupted / -32014 cancelled | request-level; authoritative outcome is the session-view terminal; not an error on our stop paths
-32015 startupPending | short retry with backoff
-32020 sessionNotFound | registry stale ⇒ session/start a new one, re-key acp_sid, bridge history untouched (grok reopen pattern)
-32021 sessionInUse | NOT retryable; "session is open in another Muse client (e.g. the TUI) — close it there"; no takeover exists
-32024 sessionNotLoaded | session/resume then retry the call once
-32029 workspaceNotTrusted | surface trust guidance; no retry
-32030 commandRejected | terminal; data.reason snake_case (command_id_conflict = our bug; "abandoned"-style after restart = settle as failed); unknown reasons are terminal
-32031 backpressured | docs conflict on formal retryability; OPERATIONAL POLICY: treat like overloaded (back off + jitter, same commandId), branch on data.kind
-32039 daemonDraining | drop proc, respawn, replay same commandId
-32040 viewTruncated / -32042 boundaryPruned | re-anchor per §1.3
-32041 outputUnavailable | no retry; show placeholder
-32050..-32059 approval family | per §1.6
-32055..-32057 userInput family | settled/invalid ⇒ reconcile, no retry
Rail codes: NO_BINARY (install guidance), NOT_LOGGED_IN (login guidance), TIMEOUT / PROCESS_LOST (retryable: reconnect + replay same commandId — this is exactly what commandId exists for), BAD_RESPONSE (no retry). Exit 5 at spawn ⇒ GATE_OFF.

### 1.9 Idempotency rules (client obligations)
- Mint ONE commandId per logical command; on TIMEOUT/PROCESS_LOST/daemonDraining, reconnect and REPLAY THE SAME commandId — exactly-once effect, value-identical ack, durable across restarts (intake record precedes ack). Reuse with a different payload = command_id_conflict (client bug).
- Intake-without-settlement after restart usually settles as abandoned; replay returns the durable rejection. Never invent a terminal state client-side; observe settlement via commandId replay or the resume snapshot.
- Exceptions: interrupt/cancel/stop have NO durable dedupe (host-lifetime only) and target-less forms re-resolve at a restarted host ⇒ always pass turnId, never replay stops across restarts.
- Ephemeral profile: no resume, no cross-host replay. We use the durable default; never pass an ephemeral profile.

════════════════════════════════════════════
## 2. FACADE DESIGN — muse_sdk.py

### 2.1 Verdict: SUBCLASS acp_rail.AcpProcessClient, with two ADDITIVE default-preserving hooks added to acp_rail
A standalone MspProcessClient would be the fourth copy of the pump — the drift problem acp_rail was created to kill (its own docstring). The pump's mechanics (lazy spawn under lock, stderr-to-file, pending-future settle, PROCESS_LOST fan-out, poison-pill isolation on notification handlers, always-answer server requests) are exactly what MSP needs. The two tensions dissolve on inspection:
- The "cancelled" fail-safe in _answer_server_request applies ONLY when method == "session/request_permission"; every other method falls to `result = {}` — which for MSP's approval/request IS the correct presentation receipt (pending E7 confirmation of receipt shape). No pump change needed: the muse on_request hook returns the receipt after inserting the durable record; even if the hook dies, the default `{}` is a safe receipt (state untouched, approval remains pending + reseedable via listPending). This is strictly safer than ACP, where an unanswered request hangs the turn.
- "Request→response-with-stopReason" is not baked into the pump; it's just grok's use of call(). call("turn/start") returns the ADMISSION ack; turn completion is a separate local future keyed by turnId (§2.5). The pump doesn't care.

Two things the pump genuinely cannot do today, fixed with additive hooks in acp_rail.py (default no-op / default unchanged ⇒ zero behavior change for grok/opencode; gemini untouched per standing rule):
1. `_on_notification(self, method: str, frame: dict) -> None` — called (poison-pill isolated, same as _on_update_frame) in _read_loop's final else-branch where non-session/update notifications are currently dropped. Default: pass.
2. `_stream_limit(self) -> int` — default 2**16 (asyncio's current default); passed as `limit=` to create_subprocess_exec in _ensure_proc. ⚠️ LOAD-BEARING: asyncio's readline limit is 64 KiB; MSP frames go to 10 MiB (one big item/completed), and an overlong line raises in _read_loop ⇒ silent proc drop mid-turn. Muse returns 12*2**20. Without this, the provider dies exactly in the "silent failure" class the repo's closed-cases memory warns about.
(If extending acp_rail is vetoed, plan B is a copied MspProcessClient with its own read loop — functional but recreates three-way drift; not recommended.)

### 2.2 Module layout (mirrors grok_sdk.py section-for-section)
```
muse_sdk.py
  MuseError(acp_rail.AcpError)
  _CONFIG_FILE ~/.pocket/muse.json   _STATE_DIR ~/.pocket/muse
  _SESSIONS_FILE ~/.pocket/muse/sessions.json   _DEFAULT_CWD ~/.pocket/muse/workspace
  _CALL_TIMEOUT=30 _TURN_TIMEOUT=600 _SPAWN_TIMEOUT=45 (MUSE_* envs)
  uuid7() helper (commandId mint)
  muse_bin()  # POCKET_MUSE_BIN env → shutil.which("muse") → ~/.local/bin/muse, ~/.muse/bin/muse
  load_config()/save_config()  auth_state()  LOGIN_GUIDANCE ("muse login" / device-auth variant — wording finalized after probe E1)
  session registry: _load_sessions/_save_sessions/list_sessions/get_session/remember_session/touch_session/rename_session/set_archived/forget_session  — byte-for-byte grok shape ({id, acp_sid, title, cwd, created, last, archived}); acp_sid field stores the MUSE sessionId (bridge key ↔ muse sessionId decoupled: if the muse-side session evaporates, mint a new sessionId under the same key; bridge history untouched — gemini/grok precedent)
  transcript_path/append/page/read — grok shapes, id prefix "mu-"
  class MuseClient(acp_rail.AcpProcessClient)
  class MuseExecClient            # degraded engine, AntigravityClient shape
  def make_client(log=None):      # POCKET_MUSE_BACKEND: "serve"(default) | "exec" — same-facade swap, zero bridge.py changes
  session_v2_id / session_v2_row  # provider "muse"
```

### 2.3 MuseClient class shape
```
class MuseClient(acp_rail.AcpProcessClient):
    _log_prefix="muse"; _debug_env="MUSE_DEBUG"; _error_cls=MuseError
    # rail hooks
    _bin_path → muse_bin()
    _spawn_argv → [binp, "serve"]        (+ model flag iff probe E2 shows one; else config model goes into session/start modelId)
    _spawn_cwd → _DEFAULT_CWD;  _stderr_log_path → ~/.pocket/muse/cli-stderr.log (MUSE_STDERR_LOG)
    _stream_limit → 12*2**20
    _initialize_params → MSP InitializeParams (exact shape from schema dump, probe E2; include notification opt-outs here if we ever want them — protected frames can't be opted out)
    _connected_fields → {fingerprint:…, fingerprint_match:bool, version:…}
    _on_proc_reset → clear: _loaded:set[str], _turn_waiters:dict[str,Future], _recent_terminals:deque, _items:dict[(sid,itemId)→{kind,revision}], _active_turn:dict[key→turnId], _ready:bool
    _on_notification(method, frame) → MSP dispatcher (§2.6)
    # state
    self._ready = False   # initialized-notification sent for this proc
```
- `async _ensure_ready()`: `await self._ensure_proc()`; if not self._ready: fingerprint check from server_info; `await self.notify("initialized")`; self._ready=True; then `_reseed_approvals()` (fire task, §2.7). Exit-5 detection: if _ensure_proc raises and proc.returncode==5 → raise MuseError(GATE_MSG, code="GATE_OFF").
- `msp(method, params, timeout)` = `await _ensure_ready(); return await self._call_locked(method, params, timeout)` — the raw MSP lane. The facade `call()` stays STRICT like Antigravity's: only "session/prompt" is accepted; everything else raises UNSUPPORTED. bridge.py only ever uses the facade surface (configured/ensure_session/call/cancel/acp_to_key/_drop_proc/on_update/on_request), so both engines swap cleanly.
- Retry-with-same-commandId helper: `async _cmd(method, params, *, command_id=None, timeout=None)` — mints uuid7 if absent, on TIMEOUT/PROCESS_LOST/daemonDraining does ONE reconnect+replay with the SAME commandId; on overloaded/backpressured does bounded backoff (e.g. 0.5s base, ×2, jitter, 3 tries) with the SAME commandId.

### 2.4 ensure_session(key) → sessionId
```
_require_login(); await _ensure_ready()
row = get_session(key)
if row is None:
    res = await _cmd("session/start", {workspaceRoot: cwd})       # commandId minted
    sid = res["sessionId"-ish field]   # exact name from schema dump
    _loaded.add(sid); return remember_session(key, sid, cwd=cwd)["acp_sid"]
sid = row["acp_sid"]
if sid in _loaded: return sid
try:
    await _cmd("session/resume", {sessionId: sid, excludeItems: True})
    _loaded.add(sid); return sid           # resume auto-subscribes + re-issues pending requests
except MuseError as e:
    if e.code == "-32021": raise MuseError("這條 Muse session 正被另一個客戶端(TUI)佔用…", code="SESSION_IN_USE")
    if e.code in ("-32020","-32024","-32011"):   # evaporated → new sessionId under same key
        log muse_session_reopen; res = await _cmd("session/start", {workspaceRoot: cwd})
        _loaded.add(new sid); remember_session(key, new_sid); return new_sid
    raise
```
- excludeItems:true because the bridge keeps its own transcript (grok/gemini pattern); history paging stays on bridge transcripts for the unified history route. (Optional later: ride view/page for native history, grok updates_tail analogue.)
- Do NOT pass client-minted sessionId to session/start v1 (param exists but semantics unconfirmed — open question Q12).

### 2.5 call("session/prompt") emulation — the turn waiter
```
async _prompt(params): sid = params["sessionId"]; key = acp_to_key(sid)
  cmd = uuid7()
  fut = loop.create_future(); self._turn_waiters[cmd] = fut   # key by provisional turnId == commandId, BEFORE sending
  ack = await self._cmd("turn/start", {sessionId: sid, commandId: cmd, input: _to_input_parts(params["prompt"])})
  tid = ack turn-id field or cmd
  if tid != cmd:                      # queued submit minted its own id at admission
      self._turn_waiters[tid] = self._turn_waiters.pop(cmd)
      replay any buffered terminal from _recent_terminals matching tid
  self._active_turn[key] = tid
  try: term = await asyncio.wait_for(fut, timeout=_TURN_TIMEOUT)
  finally: _turn_waiters.pop(tid,None); _active_turn.pop(key,None)
  state = term["state"]
  if state == "completed": return {"stopReason": "end_turn"}
  if state == "cancelled": return {"stopReason": "cancelled"}
  if state == "unqueued":  return {"stopReason": "cancelled"}       # turn/unqueued folds here too
  # failed / unknown-open-set:
  err = term.get("error"); raise MuseError(err.message or term.reason or "muse turn failed",
        code=f"TURN_{err.kind}" if err else "TURN_FAILED", retryable=bool(err and err.retryable))
```
CORRELATION RULE (the load-bearing sentence): a turn is matched by turnId; for a fresh turn turnId == our commandId, so the waiter is registered under commandId BEFORE the request is written (closing the ack-vs-terminal race for fast turns); the admission ack's turn-id field is authoritative and triggers a re-key, with a small `_recent_terminals` ring buffer (last ~16 turn/completed+turn/unqueued params per proc) to replay a terminal that landed between send and re-key. The waiter folds turn/completed AND turn/unqueued. turn/started is NEVER required (steer has none; boundary-failed queued turns have none).
Hang-proofing: (a) _drop_proc already fails all pending call futures, and _on_proc_reset fails all _turn_waiters with PROCESS_LOST (do this in the reset hook — waiters are subclass state); (b) view/gap ⇒ immediately view/page (gap cursor, head] and feed recovered turn terminals through the same dispatcher, because turn/completed is NOT documented protected; (c) _TURN_TIMEOUT backstop (default 600s; approvals park turns legitimately, so when a pending approval record exists for this turn, the waiter timeout is suspended/extended — approvals never expire by design; concretely: on timeout, if a pending muse approval references this turn, re-arm the wait).

### 2.6 _on_notification dispatch → on_update normalization
Maintain _items[(sid,itemId)] = {kind, revision} from item/started (accept updated/completed for unseen ids by creating the entry). Emit to self.on_update(key_or_sid, update) in a muse-normalized vocabulary (bridge's MuseDigest in carddigest consumes it; do NOT fake ACP sessionUpdate frames — one honest dialect per §6 contract):
- item/delta, kind=assistant-text, field "text" → {"type":"turn_delta","text":delta}
- item/delta, reasoning-kind → {"type":"turn_thought","text":delta}
- item/started|updated|completed, kind=toolCall → {"type":"turn_status","tool":name,"state":started|updated|completed,"detail":…, "truncated":bool}
- turn/started → {"type":"turn_status","state":"turn_started"}
- turn/completed|turn/unqueued → settle waiter (§2.5) AND forward {"type":"turn_terminal","state":…} (digest closes the streaming card)
- approval/resolved → §2.7 close path; userInput/requested → §2.8; session/statusChanged, session/tokenUsage etc. → optional turn_status metadata; UNKNOWN methods → silently ignored (open-set rule, same reasoning as the rail's deliberate drop — but log once per method name at debug).
- view/gap → trigger catch-up task (view/page from gap cursor), mark affected turn cards "degraded" until spliced.
All handler bodies append-only/synchronous or spawn tasks; never block the read loop (backpressure client MUST).

### 2.7 Approvals (openclaw durable model, mandated A2)
- Server request arrives → rail routes to on_request (bridge-side `_mu_on_request`): method=="approval/request" → build canonical record {id: "mu-"+approvalId (durable identity = approvalId, NOT the connection-scoped request id), title/detail from subject, source/session_id "muse:<key>", provider "muse", kind "permission", options: _mu_normalize_choices(server-minted choices), created_at now, expires_at NONE-equivalent (approvals never expire — insert with a sentinel the expiry sweeper skips for provider='muse'; do NOT let _approvals_expire kill them)} → `_oc_approval_upsert`-style insert (existing ids not rewritten/resurrected) → approval card via digest handle_approval + _approval_push → RETURN `{}` (receipt). The reply parks nothing; the turn stays parked server-side until approval/decide.
- `_mu_normalize_choices(choices)` — new pure function next to _gm_normalize_options (bridge.py:32057), same OUTPUT contract {key,label,style}: key=choiceId; label=server label (never empty — fall back to a semantic word, the blank-button lesson); style: approve/allow-semantic → primary, deny/reject → deny, else secondary. Client NEVER constructs choices; if no approve-capable choice exists we still render all choices (unlike ACP there is no "reply cancelled" lane — the only way out is decide).
- Decision route (unified resolver, muse branch): approval/decide via _cmd {sessionId, approvalId, requirementId, choiceId} → on ack mark DB `_oc_approval_mark`-style (+ _approval_resolved_broadcast); -32051 → reconcile as already-settled (mark with unknown result, let approval/resolved fix it); -32053/-32052 → refetch listPending, update record options/requirementId, re-card, tell user to pick again; -32059 → retry short.
- approval/resolved notification (broadcast, protected) → authoritative close: mark DB if still pending, resolve card (covers decisions made from the Muse TUI or another surface).
- RESEED (openclaw pattern, bridge.py:31165-31195 analogue): after every handshake (_ensure_ready) and as part of ensure_session's resume path, call approval/listPending → upsert each pending (never resurrect decided ids). Belt-and-braces: session/resume also re-issues pending requests as fresh approval/request frames — the upsert's id-dedupe makes the two paths collide safely.
- Required record fields: keep approvalId, requirementId, sessionId, turnId inside the record (e.g. detail JSON or a methods-map like _OC_APPROVAL_METHODS) — decide needs all of them later, across bridge restarts ⇒ persist them IN the DB record, not in-memory only.

### 2.8 userInput fail-safe (v1)
on_request sees userInput/request (or notification-only userInput/requested): return `{}` receipt; emit a visible system card with toolName + questions + "will auto-settle in ~N s" (autoResolutionMs×len(questions)); do NOT call userInput/answer. userInput/settled → close the card. Full answering UI = phase 2 (needs UserInputQuestion schema, Q13).

### 2.9 cancel(key)
```
row = get_session(key); sid = row.acp_sid
tid = self._active_turn.get(key)
if not self.alive() or not sid: return          # notify() philosophy: never cold-start to cancel nothing
await self._call_locked("turn/cancel", {commandId: uuid7(), sessionId: sid, turnId: tid} if tid else …, timeout=10)
```
Always pass explicit turnId when known (target-less stop at a restarted host can hit the wrong turn). Ack = admitted only; the parked _prompt future completes when the `cancelled` terminal folds — cancel() itself does NOT resolve the turn. If no active turn is tracked, prefer no-op over a target-less sweep. interrupt-vs-cancel: bridge's interrupt button maps to turn/cancel for v1 (turn/interrupt's retract semantics are a UX decision for later).

### 2.10 _MU_FAILURE_RULES skeleton (bridge.py muse section; same mechanism as the other five tables)
```
_MU_FAILURE_RULES = (
  ("NO_BINARY",      "Muse CLI 不在(安裝指引:<installer URL,probe E0 定稿>)", False),
  ("GATE_OFF",       "這個帳號/版本沒開 MSP(muse serve exit 5)— 要加入 experimental SDK tier 或改用 exec 引擎", False),
  ("NOT_LOGGED_IN",  LOGIN_GUIDANCE, False),
  ("SESSION_IN_USE", "session 被另一個 Muse 客戶端(TUI)佔用,先在那邊關掉", False),
  ("-32001",         "Muse 忙碌中(overloaded),稍後重試", True),
  ("-32031",         "Muse 指令佇列滿(backpressured),稍後重試", True),
  ("-32002",         "訊息太大(超過 server 限制),請縮短後重送", False),
  ("-32010",         "缺能力授權,重連中再試一次", True),     # 翻譯層觸發 drop_proc
  ("-32015",         "Muse 還在啟動,稍等重試", True),
  ("-32029",         "工作目錄未受信任(workspaceNotTrusted)", False),
  ("-32030",         "指令被拒(commandRejected:<reason>)", False),
  ("-32039",         "Muse daemon 正在收攤,重連重試", True),
  ("TURN_*",         "<TurnError.kind/message 透傳;retryable 跟 error.retryable>", dyn),
  ("TIMEOUT",        "Muse 回合逾時", True),
  ("PROCESS_LOST",   "Muse 行程斷線,已自動重連", True),
)
```

### 2.11 Degraded exec-fallback engine — MuseExecClient (POCKET_MUSE_BACKEND=exec)
Shape = AntigravityClient (gemini_provider.py:761) verbatim pattern: same facade, per-turn spawn, _inflight/_cancelled bookkeeping keyed by bridge key, pending-sid placeholder "muse-pending:<key>" until the real session uuid surfaces, strict call() (only session/prompt).
- argv: `muse exec --json [--session-id <sid>] <prompt-text>`; stdin unused or prompt-file for long prompts; parse JSONL events (SHAPE UNKNOWN — probe E9 is a prerequisite to writing _read_turn; do NOT assume MSP notification names apply).
- Approval policy decision required at engine level: default approval mode in headless exec would park forever with no wire to decide on ⇒ run with `--disable-approval` (NOT --yolo) and say so in the session card, OR let it park and document the hang. Recommended: --disable-approval + a one-line capability banner.
- CAN'T do (document in capabilities row): mid-turn approvals (no approval wire at all), userInput, steer/queue, interrupt beyond SIGTERM/kill (exit 130/143 → stopReason "cancelled"), no commandId idempotency (a timed-out turn may have half-applied), no durable turn terminals (exit 0 = completed, exit 1 = failed-or-cancelled ambiguity, exit 2 = usage bug, exit 5 = gate off).
- session resume via --session-id <uuid>; registry reuse identical; transcripts identical ⇒ switching engines preserves bridge history (gemini↔agy precedent).
- v2 capabilities: serve engine ["input","interrupt","replay","follow","approve"]; exec engine drops "approve" (and interrupt = kill-only).

════════════════════════════════════════════
## 3. LIVE-CLI EXPERIMENT SCRIPT (ordered; run the moment the binary lands)

E0. Inventory (settles: install path, subcommand surface, exact install guidance wording)
```
which muse; muse --version; muse --help 2>&1 | head -60
muse serve --help; muse exec --help; muse acp --help; muse schema --help; muse login --help; muse usage --help
```
E1. Auth state (settles: LOGIN_GUIDANCE text, auth_state() file probe, whether serve works logged-out)
```
ls -la ~/.muse ~/.config/muse 2>/dev/null; muse usage; echo exit=$?
```
Evidence: which file appears/disappears around `muse login`; `muse usage` output/exit when logged out.

E2. Schema dump — HIGHEST VALUE PROBE, resolves most "not stated" shapes offline
```
mkdir -p "$TMPDIR/muse-schema" && muse schema generate-json-schema --out "$TMPDIR/muse-schema" && ls "$TMPDIR/muse-schema"
grep -rl fingerprint "$TMPDIR/muse-schema" | head; jq -r '..|.fingerprint? // empty' "$TMPDIR/muse-schema"/*.json 2>/dev/null | sort -u
for t in InitializeParams InitializeResult SessionStartResult SessionResumeResult TurnStartResult TurnSteerResult TurnInputPart TurnState IfBusy HistoryMode ItemKind Item ApprovalRequest ApprovalChoice UserInputQuestion ViewPage PendingRequestPointer CommandAck; do grep -rl "$t" "$TMPDIR/muse-schema" | head -1; done
```
Evidence settles: initialize params/result incl. opt-out field; every result shape; enums; approval choice fields; backpressured data field name; full error list (vs the ~54/58 sidebar discrepancy); whether a muse acp JSONL/exec schema exists. Diff fingerprint against the one initialize returns in E4.

E3. Gate check (settles: exit-5 handling before any protocol work)
```
printf '' | muse serve; echo exit=$?     # 5 = tier off → facade GATE_OFF message is live
```
E4. Handshake + first turn by hand (FIFO driver — static printf pipe can't adapt to the minted sessionId)
```
cd "$(mktemp -d)"; mkfifo in; muse serve <in >out.ndjson 2>serve.err & exec 3>in
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' >&3   # if invalidParams, read error data + schema InitializeParams and retry with required fields
printf '%s\n' '{"jsonrpc":"2.0","method":"initialized"}' >&3
CMD=$(python3 -c 'import uuid;print(uuid.uuid4())')
printf '{"jsonrpc":"2.0","id":2,"method":"session/start","params":{"commandId":"%s","workspaceRoot":"%s"}}\n' "$CMD" "$PWD" >&3
sleep 1; jq -c 'select(.id==2)' out.ndjson     # → SessionStartResult; extract SID
CMD2=$(python3 -c 'import uuid;print(uuid.uuid4())')
printf '{"jsonrpc":"2.0","id":3,"method":"turn/start","params":{"commandId":"%s","sessionId":"%s","input":[{"type":"text","text":"Reply with exactly: pong"}]}}\n' "$CMD2" "$SID" >&3
tail -f out.ndjson | jq -c '{m:.method,id:.id,e:.emittedAtMs!=null}'
```
Evidence settles: notInitialized enforcement order; initialize result (fingerprint vs E2); SessionStartResult field names; TurnInputPart accepted shape (if invalidParams, schema tells the truth); ack disposition + turn-id field; event sequence turn/started→item/*→turn/completed; emittedAtMs placement; whether turnId==commandId for fresh turn.
E5. ⚡ EXPERIMENT #1 — deltas without view/subscribe: in E4, note whether item/delta arrived with NO view/subscribe call ever sent. If yes → auto-subscribe confirmed, facade needs no view/subscribe on the happy path. Then open a second session and view/unsubscribe it, run a turn, see what still arrives (settles broadcast-vs-subscription).
E6. ⚡ EXPERIMENT #2 — multi-session on one connection: session/start a second session on the SAME fifo; run turns in both, overlapping. Evidence: both admitted (two acks), interleaved notifications carry correct sessionId, no sessionStreamMismatch/overloaded ⇒ single-resident-process verdict holds. Then from a SECOND terminal, `muse serve` + session/resume of session A ⇒ expect sessionInUse -32021 (writer lease), confirming the TUI-contention message.
E7. Approvals end-to-end:
 a. Turn that forces a tool approval: input "Run the shell command: ls" with default approvalMode. Capture the server-initiated frame: is it id+method "approval/request" (request) AND/OR "approval/requested" (notification)? Record the choices array verbatim (choiceId/label/semantic fields) → finalize _mu_normalize_choices.
 b. Reply receipt `{"jsonrpc":"2.0","id":<srv id>,"result":{}}` → verify no error frame and approval stays pending (receipt-changes-nothing claim). Also try NOT replying for 60s → does anything break? (answer-required question).
 c. `approval/listPending`: send with {} then with {sessionId} → params scope + result shape.
 d. approval/decide with the approve choiceId (+ requirementId from payload) → expect ack, approval/resolved broadcast, turn continues to turn/completed.
 e. DURABILITY: trigger a fresh approval, kill -9 the serve pid, restart serve + handshake + session/resume SID → verify the pending approval is re-issued as a new approval/request AND appears in listPending (settles reseed path + that approvalId is stable while request id changed).
E8. muse acp probe (settles: whether an interim engine can ride the existing grok-shaped ACP rail)
```
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false}},"clientInfo":{"name":"studio-bridge","version":"1.0"}}}' | muse acp
```
Then interactive: session/new {cwd,mcpServers:[]} → session/prompt → watch for session/update agent_message_chunk and session/request_permission. Evidence: standard ACP vocabulary works ⇒ a third backend "acp" (GrokClient subclass, ~80 lines) becomes the cheapest path to first light. Check `--no-session-log` implications (no resume) and exit 2 refusals (--yolo etc.).
E9. exec JSONL shape (prerequisite for MuseExecClient._read_turn)
```
muse exec --json "Reply with exactly: pong" | tee exec1.jsonl | jq -c '{t:.type? // keys}'
muse exec --json --session-id <uuid-from-above-or-fresh> "And now: pong2" | tee exec2.jsonl
echo exit=$?; muse export --session <uuid> --out run.json && jq keys run.json
```
Evidence: event vocabulary, where sessionId surfaces, delta-vs-final-text, approval behavior headless (does default mode hang? test with and without --disable-approval), exit codes 0/1/2.
E10. Frame-size reality check: turn that cats a ~300 KB file; `awk '{print length}' out.ndjson | sort -n | tail -3` → confirms >64 KiB lines exist ⇒ validates the _stream_limit hook necessity; also observe truncated:true saturation on deltas.
E11. Opt-out + gap: if E2 revealed the handshake opt-out field, re-handshake opting out item/delta → verify deltas stop but item/completed still arrives; (hard) induce view/gap by not reading stdout for a while mid-turn, then confirm view/gap arrives and view/page recovers the hole incl. the turn terminal.

════════════════════════════════════════════
## 4. OPEN QUESTIONS (undecidable from docs, ranked)
1. initialize params/result exact shape + the notification opt-out mechanism — blocks the handshake line of code. (E2/E4)
2. Do item/*, turn/* flow on the starting connection without view/subscribe (auto-subscribe sufficiency)? — blocks the event path. LIVE EXPERIMENT #1. (E5)
3. Multi-session concurrency over the single v1 connection (addressing is documented; concurrent-turn behavior is not) — decides 1 process total vs 1 per conversation. LIVE EXPERIMENT #2. (E6)
4. approval/request receipt: required-vs-optional reply, and its result shape — the docs self-contradict ("answer the request" vs "reply changes no state"). (E7b)
5. TurnStartResult field names: turn-id + disposition enum — the waiter re-key rule depends on it. (E2/E4)
6. Is turn/completed really gap-able (absent from the protected set)? Decides whether view/page catch-up is correctness-critical or belt-and-braces. (E11)
7. TurnInputPart shape (text part type name; attachments story). (E2/E4)
8. approval/listPending params scope (global vs per-session) + result shape. (E7c)
9. exec --json JSONL event schema — prerequisite for the fallback engine; do NOT assume MSP names. (E9)
10. Auth model for serve: login command/file location, behavior when logged out (authRequired appears in no error list read so far), subscription-vs-API-key source. (E1)
11. backpressured: formal retryability + data field name (pages conflict; policy chosen: treat like overloaded). (E2)
12. session/start optional client-supplied sessionId semantics — could simplify the registry; unconfirmed, not used in v1.
13. UserInputQuestion + userInput/answer params — phase-2 userInput UI. (E2)
14. Whether cancelling a turn parked on an approval also resolves/voids that approval, or leaves it pending forever (affects approval-center hygiene). (E7 variant)
15. Error-code list completeness (summary said 58, assembled list ~54) — reconcile against the schema dump. (E2)

Implementation-order recommendation: E0-E4 first session; land acp_rail additive hooks (_on_notification, _stream_limit — both default-preserving, grok/opencode untouched, gemini untouched) on a feat/* branch per CLAUDE.md red lines (no merge to main, no service restart); then MuseClient against E4-E7 findings; MuseExecClient after E9; consider the E8 "acp" third backend only if MSP gate (exit 5) blocks the account.
