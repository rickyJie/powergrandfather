# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project at a glance

PowerGrandFather / CSM (Claude Session Manager) is a **single-user local web console** for managing tmux-style parallel Claude Code sessions, automation tasks, token usage, and listening ports. The deployment shape is one FastAPI process + one Vue 3 SPA + one SQLite file. No Redis, no Postgres, no message broker — see `docs/decisions/0002-single-process-monolith.md`.

The backend package lives at `backend/csm/` (note: `pyproject.toml` sets `where=["backend"]`, so imports are `csm.*` even though the source root is `backend/`). Frontend is `frontend/`. Built SPA goes to `frontend/dist/` and is served by uvicorn in prod mode.

## Commands

All backend commands assume the `csm` conda env (Python 3.11) is active.

```bash
conda activate csm
# 内部 devpi 缺 pytest-asyncio / mypy 之类的公共 dev 包,走清华源兜底
pip install -e ".[dev]" -i https://pypi.tuna.tsinghua.edu.cn/simple

# DB migrations (SQLite at csm.db in project root by default)
alembic upgrade head
alembic revision -m "..."      # then edit alembic/versions/<rev>.py

# Frontend
cd frontend && npm install && npm run build && cd ..

# Run — production (single uvicorn serving API + frontend/dist)
./scripts/start.sh             # 127.0.0.1:8000, writes csm.pid + csm.log
./scripts/start.sh HOST PORT   # custom bind (default 127.0.0.1:8000 — loopback only)
./scripts/stop.sh              # SIGINT → SIGTERM → SIGKILL with 10s grace

# Run — dev (uvicorn --reload on :8000 + vite on :5173, vite proxies /api)
./scripts/dev.sh

# Tests
pytest                                                       # full suite
pytest tests/unit                                            # unit only
pytest tests/integration                                     # integration
pytest tests/unit/test_event_stream.py                       # single file
pytest tests/unit/test_event_stream.py::test_specific_name   # single test
pytest -k "token and not rollup"                             # keyword filter

# The mobile suites are NOT in `testpaths`, so a bare `pytest` skips them
# entirely. Run them explicitly when touching anything they cover — the
# session WS / message POST contract in particular.
pytest mobile/tests/backend                                  # mobile backend
cd mobile/frontend && npx vitest run && cd ../..             # mobile frontend

# Lint
ruff check .
ruff format .
```

When running anything that would `spawn claude` (automation launches, M1 session creation tests), set `CSM_CLAUDE_ARGV='bash -i'` to substitute bash for the real `claude` CLI — otherwise you'll burn real Claude tokens on every test.

## Architecture

### Single FastAPI process, lifespan-managed

`backend/csm/main.py` is the entry point. The `lifespan()` context manager constructs all subsystems in a specific order and tears them down in reverse:

```
EventStream → SessionManager (reap orphans) → TokenAggregator → AlertEvaluator
→ BudgetEvaluator → SessionWatcher → NotificationBus → AgentStore/ConvManager
→ AutomationRunner → WorkflowLoader → WorkflowOrchestrator
→ AutomationScheduler (started last, wired to orchestrator) → SupervisorAgent
→ RollupWorker
```

**Post-P0-P4 consolidation (2026-07-06)**: M4 TaskDefinition was retired.
Automation now has only two concepts: **workflow** (YAML template) and
**mission** (concrete execution). Stage-level execution records live in
the `stage_execution` table (Python class still `Run` for compat; alias
`StageExecution` also exported).

Everything attaches to `app.state.*` so API routes can reach it via `request.app.state`. **Do not introduce module-level singletons** for new subsystems; follow the lifespan pattern.

### EventStream is the spine

`backend/csm/core/event_stream.py` tails `~/.claude/projects/**/*.jsonl` every 5s and derives ~11 typed events (session.started, usage.recorded, message.assistant_done, etc.). It is an **in-memory pub/sub bus** — events are not persisted by EventStream itself. Consumers (`NotificationBus`, `TokenAggregator`, `AutomationRunner`, `SupervisorAgent`) subscribe and persist what they care about.

When adding a new event type, edit `core/events.py` (enum + payload) and `core/event_stream.py` (derivation logic), then update subscribers.

### Module dependency graph

```
M2 EventStream      (foundation, no deps)
  ├─ M3 NotificationBus    (subscribes; routes to InAppSink + optional LarkSink)
  ├─ M5 Token (aggregator/alert/budget/rollup)
  ├─ AutomationRunner      (subscribes to terminal events → finalizes stage runs)
  ├─ M8 WorkflowOrchestrator (missions state machine)
  └─ Supervisor agent      (subscribes for post-mission review)

M1 SessionManager   (forks PTY children; independent of M2-M6)
  └─ WorkflowOrchestrator uses M1 to spawn AUTO sessions per claude stage
  └─ AutomationScheduler (cron) uses orchestrator to launch missions on tick

Workflow authoring (P1, 2026-07-06):
  POST /api/workflows/generate → csm.modules.workflow.authoring.generator
  spawns `claude -p` in the user's target repo, splices in
  `docs/workflow_authoring_guide.md` +
  requirement, then runs R9-R19 review on the emitted YAML.

```

### Module map (where to change what)

| Concern | Location |
|---|---|
| HTTP routes | `backend/csm/api/*.py` (one file per module) |
| ORM models | `backend/csm/models/*.py` |
| Business logic | `backend/csm/modules/{session_manager,automation,workflow,token,agent,supervisor}/` |
| Workflow authoring | `backend/csm/modules/workflow/authoring/` (generator + server-side prompt) |
| External-world adapters | `backend/csm/adapters/` (claude_subprocess, jsonl_tail, inapp_sink, lark_sink) |
| Frontend views | `frontend/src/views/*.vue` (one per module) — Sessions / Tokens / Budgets / AutomationRuns / AgentDeck / AgentChat |
| API clients | `frontend/src/api/*.ts` (mirrors backend routers) |
| Workflow YAMLs | `tasks/*.workflow.yaml` — POST `/api/workflows/reload` after edits (or `+ New workflow` in UI) |
| Authoring guide | `docs/workflow_authoring_guide.md` |
| Agent CLI catalogue | `backend/csm/data/agent_clis.yaml` (data, not code — edit without a release) + `backends/catalogue.py` loader + `backends/generic_pty/` |
| Global config | `backend/csm/config.py` (Pydantic settings, `CSM_*` env prefix) |
| Migrations | `alembic/versions/` |

### Session abstraction

`Session.type` is the discriminator for what a row represents: `interactive` (user-driven PTY), `auto` (spawned by AutomationRunner), `chat_agent` (Agent Deck conversations). All three are the same `Session` rows with the same lifecycle hooks — don't add parallel tables for new session kinds. (`onboarding_agent` / `supervisor_agent` were reserved in v1 but never constructed and were retired 2026-07-25; both are deferred to v2 per `docs/known_issues.md`.)

`Session.claude_session_id` (the JSONL uuid) ↔ `Session.id` (CSM row id) reconciliation is **only partial in v1**: SessionManager fork-side metadata and JSONL-side detection are not fully wired. Don't assume every row has a `claude_session_id`.

## Non-obvious gotchas

These will burn you if you don't know them:

- **Loopback bind is the default (changed 2026-08-19).** `settings.host` defaults to `127.0.0.1` and `scripts/start.sh` / `scripts/dev.sh` bind `127.0.0.1:8000`, so the console is reachable only from the host itself — open it over an SSH tunnel (VSCode port-forward or `ssh -L`), which keeps it off the LAN entirely. Pass a HOST arg (`./scripts/start.sh 0.0.0.0`) or set `CSM_HOST=0.0.0.0` to expose it on the LAN. Note the API also enforces `_require_loopback_and_host` (non-loopback clients get 403), so LAN exposure needs BOTH a `0.0.0.0` bind and loopback-reachable clients. `/api/sessions` still accepts `argv` overrides — if you do bind `0.0.0.0`, any user on the LAN can spawn arbitrary processes, so don't run that on an untrusted network. `POST /api/sessions` refuses any argv whose argv[0] isn't the selected adapter's own binary (read off `adapter.default_argv()`, so an adapter whose id differs from its binary — `cursor-agent` — works); set `CSM_ALLOW_ARBITRARY_ARGV=1` for test / dev spawn.
- **Every uvicorn invocation must pass `--timeout-keep-alive 75` (2026-09-01).** All three start scripts set it; uvicorn's default is **5s**, which was exactly `WorktimeWidget.vue`'s poll period, so every poll raced the server's idle close. This is invisible on localhost — the FIN lands instantly and the browser silently retries on a fresh connection — and only bites **through the SSH tunnel**, where the forwarder delays the FIN so the browser writes the next request into a socket it still believes is open. The write succeeds locally, the remote channel is already gone, and nothing ever comes back. Measured over 8 days of paired client/server `perf.log` records: **3737 of 3969 client-side failures never reached the server at all** (no server record, no first byte), and **100% of them coincided with other requests being served fine through the same tunnel within ±10s** — including three 30-minute-plus episodes. The tunnel never drops; it loses whichever requests pick a poisoned pooled connection. The control is `/api/hooks/*`, the one path that never reuses a connection and never traverses the tunnel: **0 failures in 6721**. Do not diagnose this class of report as "SSH is flaky" without running that attribution first (`CSM_PERF_LOG=1`, then correlate by `X-Request-Id` — a client failure with no matching server line never left the browser). 75s must exceed every client interval (worktime poll 5s, WS ping 25s, worktime heartbeat 30s); it is also nginx's `keepalive_timeout` default. Client-side retries (mobile's axios retries idempotent GETs twice) hide this, they don't fix it — that is why desktop logged 3555 failures and mobile only 376.
- **Two tiers of agent, and only the first tier is "an agent" (2026-08-31).** `claude` / `codex` are the product: transcript ingestion, resume, chat, usage, sync. The **session module only** can additionally spawn any CLI listed in `backend/csm/data/agent_clis.yaml` (aider, opencode, cursor-agent, …), each becoming a `GenericPtyAdapter` in the same `AdapterRegistry` with an **empty capability set**. Four things follow, and none of them are optional: (1) tier is decided by `Capability.TRANSCRIPT`, never by name — `agent in ("claude","codex")` is the bug this replaced, and it is why `_agent_supports()` exists; (2) EventStream only fans `scan_events()` out to TRANSCRIPT-bearing adapters, because **two adapters over one artifact corpus double-ingest silently** (duplicated messages, double-counted usage) rather than raising; (3) `Session.agent` may now hold a catalogue id, so it is no longer guaranteed to name a full adapter; (4) only **installed** catalogue entries are registered — Settings reads the YAML directly so uninstalled ones stay visible as "what's out there", which detection alone can never tell you. Catalogue `confidence: low` rows are guesses that may never resolve; that failure is benign by design.
- **A launcher is a decorator, not an adapter (`Session.launcher`).** `stepcode` runs the *same* claude/codex binary through a gateway (different auth/model), and its managed `CODEX_HOME` symlinks `sessions/` back to `~/.codex/sessions`, so transcripts land where CSM already tails and **every capability is retained**. It is applied as `argv -> argv` *after* `adapter.build_argv()`. Prefixing by hand instead (typing `stepcode codex` into the Command box) makes `build_codex_argv` see a non-`codex` argv[0], fall back to strict pass-through, and **silently drop** `-s workspace-write`, `--dangerously-bypass-approvals-and-sandbox` and the reasoning-effort override. Resume re-applies the stored launcher — dropping it would move spend to another account with no notice.
- **The terminal replay buffer is frame-aware, not byte-aware (2026-08-31).** `RingBuffer` compacts before it evicts, because a full-screen TUI can fill it with nothing. Real codex session: 4875 synchronized-update frames (`ESC[?2026h`…`ESC[?2026l`) in 1 MiB, **70.6% carrying no printable character** — it repaints its composer band on every spinner tick, which evicted the whole conversation in ~25 minutes and made the terminal replay as a blank screen with a status line. Claude never hits this (zero such frames; its output is append-only). Three constraints if you touch `terminal_replay.py`: (1) a frame is droppable only if it is textless **and** uses nothing outside the position-local whitelist — a textless frame can still scroll; (2) the **last** frame is always kept, it is what establishes the state; (3) `safe_cut_index` must take the NEAREST `ESC`, never skip ahead to align on a frame — doing that discarded everything up to the far frame and emptied a 64 KiB buffer outright (14297 chars → 0). Compaction is incremental (each byte scanned once); scanning the whole buffer per overflow measured ~800x slower on the PTY read path.
- **A pending picker reaches mobile via the hook, not the transcript (`Session.pending_choice`, 2026-08-31).** Mobile chat renders from the JSONL, and Claude *normally* writes an `AskUserQuestion` tool_use the instant the picker appears — verified by probe. But a session stalled its transcript writes for **40 minutes**: the whole assistant turn, plain text included, only landed once the question was answered from the desktop, so the phone had a session it knew was `waiting_auth` and no options to show. The `PreToolUse` hook carries the full `questions`/`options` blob and fires when the picker appears, so `pending_choice` is filled from there and shipped in the chat WS `history` + `session_status` frames plus a `pending_choice` push (1.5s poll — the client heartbeat is 25s, far too slow to sit in front of an unanswerable question). `_CHOICE_TOOLS` is deliberately narrow (`AskUserQuestion`, `ExitPlanMode`): a non-choice tool would render a panel nobody can answer. There is **no `PostToolUse` handler**, so clearing hangs off the next `PreToolUse` / `Stop` / `UserPromptSubmit` / `SessionEnd`; the client additionally drops the server copy once the transcript shows that `tool_id` answered, because the clearing hook can trail the `tool_use_result` by seconds. When the hook omits a tool id the client **synthesises a stable one** — an id that changes mid-answer resets the multi-question state machine back to question 1.
- **A NEW_MESSAGE body is written by a producer that cannot know it yet (2026-09-03).** Every assistant turn emits `MESSAGE_ASSISTANT_DONE` **twice**: the `Stop` hook the instant claude finishes, and the JSONL tail one `event_stream_poll_interval_sec` later (measured 3–5 s apart, hook always first). The hook payload carries no `assistant_text` — `api/hooks.py` forwards a fixed whitelist — so the body fell back to `Session.last_assistant_msg`, which at that instant still holds the **previous** turn: 14 of 35 notifications measured on 2026-09-03 shipped the wrong reply, and always on turns that ran tools. Three things make it non-obvious. (1) **One turn emits more than one `end_turn` record.** Claude writes a thinking-only assistant message with `stop_reason=end_turn` and no `type=text` block ~15 s ahead of the real reply (6 of 18 events on a real transcript). That wordless one satisfied the cross-source pairing, flipped the state to `"both"`, and returned from `_absorb_duplicate_assistant_done` with nothing to write — after which the record that *did* carry the words arrived as a same-source repeat inside the 2 s window and was dropped. A textless report now leaves the pair open, and a suppressed repeat may still repair the body: **counting and content are separate decisions**. (2) **The hook may supply no body at all** — a bare "1 new message" is honest, the previous turn's reply is not, and both UIs already render a null body as just the title. (3) **A consumer that snapshots the body once never sees the repair.** The Android tray polls every 20 s and used to key on the notification **id**, freezing whatever it caught in those 3–5 s; it now keys on the **session**, re-posts on change with `setOnlyAlertOnce` so a correction doesn't buzz, and prunes a row only when the fetch came back under `UNREAD_FETCH_LIMIT` (a full page means "there may be more"). Lark is one-shot with no edit, so its card is held until the row has words — the repair sends it, and the create path doesn't.
- **Session state on the phone has exactly one source at each layer, and all three were added because a second source broke something (2026-09-02).** (1) **Which session is open is the ROUTE.** `mobile/.../stores/ui.ts` keeps only a localStorage *memory*, resolved once by a router `beforeEach` at `/`; it is not a reactive ref and nothing may re-derive "the open session" from it. It used to be `route.params.sid || ui.activeSid` while `boot()` wrote the route back into `activeSid` — the two chased each other, so **one tap ran `boot()` three times**, the first against the session being left, costing 3 meta GETs, 3 socket teardowns and 2 redundant 400-event history frames per switch. (2) **A session row lives in `sessionsStore.byId`, keyed, and every reader derives from it** — the chat header included. A local `session` ref was last-write-wins across in-flight `/api/sessions/{sid}` calls, so the *late* response for the session you just left overwrote the one you just opened: that is what "内容切过来了但标题没变" was. Keyed writes make it structurally impossible instead of epoch-guarded, so `loadSession` can apply a stale response safely — it is never wrong, only about a different row. Only the loading *flag* is epoch-guarded. (3) **Row changes arrive by push, on one app-level socket** (`/api/sessions/events`, owned by `App.vue`). Do NOT hang it off `SessionDrawer`: the drawer sits inside a `van-popup` whose `useLazyRender` keeps it mounted and whose `destroyOnClose` is false, so its `onMounted` fires **once per app launch** — which is why the list, statuses and tool labels were frozen from the first time you opened the drawer. Pushes are **partial rows, merged** (`upsertOne`); they deliberately omit `jsonl_present`, whose `false` default would overwrite a correct `true` from the detail GET and hide Resume.
- **`SessionWatcher` diffs rows; it does not subscribe to EventStream, and that is not laziness (2026-09-02).** `Session.status` / `current_tool` are assigned from ~27 places across `api/hooks.py`, `core/event_stream.py`, `modules/session_manager/manager.py` and `api/sessions.py`. Emitting at each write site is a rule every future write must remember, and the two fields users notice most — `current_tool` and `waiting_auth` — are written by the **HTTP hook path, which never goes through EventStream**, so subscribing would silently miss exactly them. Observing the *result* cannot miss a write. The 1 s tick is one indexed SELECT against local SQLite that never crosses the tunnel, and a tick with no diff sends nothing. Two non-obvious invariants: the query is `live OR already-tracked` (a session that **ends** leaves the live set, and dropping it there is precisely how the client would never learn it ended), and a row is untracked right after its terminal state is pushed (otherwise the query grows forever). `WsFanout` is the shared fan-out; `InAppSink` is its notification-shaped subclass, and `_SEND_TIMEOUT_SEC` lives in `ws_fanout` — patch it there.
- **A read receipt that isn't confirmed leaves a tombstone, or the badge comes back.** `markSessionRead` is local-first, but its POST used to be fire-and-forget with every error swallowed and no retry, while the 60 s poll replaces `items` wholesale from a server that still says unread — so one request lost on the tunnel and the red dot reappeared on a chat you had just read. `notifications.locallyRead` records the notification **ids** that were unread at receipt time (ids, not a per-session flag and not a timestamp: a message arriving *after* the receipt must still badge, and a phone/server clock skew must not decide it), suppresses them, and retries on each poll tick. `SessionDrawer.unread()` additionally holds the server-side `unread_count` at 0 while a receipt is pending — it is a bare integer with no ids to match on. The receipt is also sent on the **tap**, before `await loadSession()`; gating it behind that GET was the "slow" half of the same complaint.
- **Enum wire format is lowercase strings.** All API enum fields serialize as `Enum.value` (lowercase). The full table is in `README.md` under "API wire format reference".
- **Token alerts retired the v1 hardcoded model (2026-07-10).** `AlertRule` / `/api/tokens/alert-rules/*` / `AlertEvaluator` are all gone. Replaced by `AgentAlertRule` — user writes NL, agent generates a Python check script (subprocess-sandboxed at each tick), optional `escalate: true` calls `claude -p` again on fire for a root-cause + recommendations body. Endpoints: `/api/tokens/agent-alerts` + `/api/tokens/agent-alerts/generate` for the two-step authoring flow.
- **P2 retired M4 TaskDefinition (2026-07-06).** `/api/tasks/*` endpoints, `+ New task` button, `TaskList.vue`, `task_loader.py`, `review/service.py` are all gone. Automation is workflow-only now. `ScheduleEntry.task_def_id` and `Run.task_def_id` columns have been dropped; `run` table renamed to `stage_execution`. Any code path assuming M4 will fail loudly (`NotImplementedError` or missing endpoint).
- **DELETE `/api/sessions/{sid}` blocks up to 15s** (SIGINT 5s → SIGTERM 5s → SIGKILL 5s). HTTP clients need `timeout >= 20s`.
- **EventStream does not persist.** If a feature needs replay across restarts, the consumer must own the persistence.
- **SQLite is the only datastore.** Don't introduce Redis / Postgres / external queues — see ADR-0002.
- **Backend imports use `csm.*` even though the source lives in `backend/`.** This is configured in `pyproject.toml [tool.setuptools.packages.find]`. Run uvicorn as `uvicorn csm.main:app` (with `pip install -e .` having put `backend/` on sys.path), not as `uvicorn backend.csm.main:app` unless you're in a debugging context where editable install isn't active.
- **Production mode requires `frontend/dist/`.** `main.py` only mounts the SPA fallback if `frontend/dist/index.html` exists. If only the API works in prod, rebuild the frontend.
- **datetimes have no timezone info in API responses.** Treat naked `2026-06-24T...` strings as UTC.
- **No quota-percentage metric.** Token UI shows absolute counts only; see ADR-0001 for why. Don't add a `quota_pct` field without revisiting that decision.
- **Sync v2 is feature-complete but opt-in per module.** UI consolidated (2026-08-04) into `Settings > Sync` (`/settings?section=sync`); the standalone `/sync` route + sidebar `Y` icon were retired — `/sync` now redirects to the Settings section. Backend surface unchanged: `/api/sync/{agent-tick,pending-decisions,fanout-ledger,policy}` + the four unified tabs (Resources / Pending / Config / Activity) render both v1 rule-driven and v2 agent-driven state side-by-side. Per-module `sync_mode` toggle (lock ↔ agent) now lives in the Config tab — no more curl needed. See `docs/known_issues.md` § "Sync v2 agent-driven" for remaining caveats.
- **Adapter mutating methods MUST be idempotent.** Sync v2's fanout_ledger crash-recovery replays completed fanouts, so a second call with identical args must be observably equivalent to one. See `docs/backends/adapter_idempotency_contract.md` — this is enforced by `tests/unit/test_adapter_idempotency.py`.
- **A skill is a directory, not a file (bundle sync, 2026-08-30).** `Skill.body_md` is only `SKILL.md`; every sibling (`query.py`, `references/*.md`, `scripts/*.py`) lives in the `skill_file` table and is materialised by `adapter.write_skill_bundle()`. Three traps: (1) **permission bits must be re-applied on every write** — `atomic_write_with_hash_guard` makes its temp file 0600, so without the explicit `os.chmod` a helper script arrives non-executable, which breaks the skill just as thoroughly as omitting it; (2) **pruning is scoped to `Skill.last_synced_files[agent]`**, never "everything not in the new bundle", so hand-placed files survive; (3) **symlinked skill dirs are refused, not followed** — in a real `~/.claude/skills` most entries are symlinks into a skill-book git repo, and `os.replace`/`rmtree` would silently edit that working tree, so the adapter raises `ExternalSkillSource` → `DriftReason.EXTERNAL_SOURCE` → `SKIPPED`. Exclusions are hard-coded junk (`__pycache__`, `.git`, `*.pyc`, …) plus an optional per-skill `.csmsyncignore` (gitignore syntax); caps are 1 MiB/file and 200 files/skill, and blowing either is **reported**, never silently truncated. `write_simple_skill` is deprecated — it writes SKILL.md and nothing else. Rows created before this feature carry no bundle: repair them with `POST /api/sync/skills/reingest?agent=claude` (or "Repair bundles" in `Settings > Sync`).
- **Worktime widget shows `Today` (UTC-bucketed) + `All` (all-time) side by side.** `WorktimeService.live_totals` returns both `today_*_sec` (clamped to `[UTC 00:00 today, now]`) and `all_*_sec` (full-history sum, no day filter). Users in non-UTC TZs will see `Today` reset at UTC midnight — this is deliberate for a single-user local console. `All` never resets. Live open-agent seconds count from the interval's actual `start_ts`, so the trailing `● MM:SS` doesn't jump at midnight even though `Today` totals do. REAP-closed rows contribute to both totals (they're a best-effort estimate when a DONE event was lost).
- **Worktime is wall-clock accumulation, not union.** `open_agent_sec` and `today_agent_sec` both SUM across all open intervals — 3 concurrent agent sessions each running 1 min means `Agent +3m` and the `● MM:SS` ticker advances at 3s per real second. Semantics is "throughput / investment," not "wall time." Don't switch to union-collapse without discussing — the current shape was explicitly chosen (design choice 3=a).

## Reference docs

| File | When to read |
|---|---|
| `README.md` | Feature surface + API enum wire format table |
| `docs/architecture.md` | Module DAG, data flows, lifespan order |
| `docs/USAGE.md` | Verified curl recipes per module |
| `docs/known_issues.md` | v2 deferrals + caveats |
| `docs/decisions/` | ADRs — read before challenging an architectural choice |
