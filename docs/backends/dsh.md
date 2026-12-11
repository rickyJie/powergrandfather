# DeepSeek Harness (`dsh`)

DeepSeek Harness is DeepSeek's official open-source agent harness. It is
catalogued with **two runtime profiles**, and each client picks the one it can
actually render:

| Client | Profile | What it gets |
|---|---|---|
| Desktop web | `terminal-v1` (`--profile tui`) | the dsh-TUI full-screen terminal |
| Mobile | `acp-v1` (`--profile acp`) | structured chat bubbles |

This split needs no client-side branching: `useCreateSessionForm` filters the
profile list to `control === 'pty'` and `NewSessionModal` filters it to
`control === 'acp'`, so a row declaring both serves both. Verified against
`@deepseek-ai/dsh` 0.2.2-rc.1 and `@deepseek-harness-tui/dsh-tui` 0.19.0 on
2026-11-11.

## The terminal profile needs a plugin

The core package ships `acp`, `web`, `headless`, `sdk` and `sdk-minimal` and
**no terminal UI**. A bare `dsh` prints `error: --profile <name> is required`
and exits. The full-screen terminal comes from a community plugin mounted as
its own profile:

```sh
dsh plugin --profile tui add @deepseek-harness-tui/dsh-tui
```

Without it, `--profile tui` fails with "profile tui does not exist". The
catalogue's `install.sh` field records this command. The TUI is marked
*public beta*, so the version is worth pinning.

Its first launch runs a four-step wizard. That is per-machine UI state, stored
at `~/.dsh-tui/onboarding.json` — **not** a cordis setting, so editing
`settings.json` does not skip it:

```json
{"completed": true, "version": 1}
```

`dsh web` is a separate browser UI on `127.0.0.1:3080`; it is not a CSM session
and CSM does not wrap it.

## Node >= 24.9 is a hard requirement, and violating it fails silently

`package.json` declares `engines.node >= 24.9.0`. The failure mode is worth
stating precisely, because it produces no error at all: the entrypoint ends
with `if (import.meta.main) await runCli()`, and `import.meta.main` only exists
from **Node 24.2**. On an older interpreter it evaluates to `undefined`, the
CLI body never runs, and the process **exits 0 having printed nothing** —
not even `--version`.

Measured on this machine:

| interpreter | `dsh --version` |
|---|---|
| node 22.16.0 | exit 0, empty stdout |
| node 24.22.2 | `0.2.2-rc.1` |

This matters beyond the shell. npm's shim is `#!/usr/bin/env node`, so which
interpreter runs is decided by the PATH of **whoever spawned the process**.
CSM's backend inherits the PATH of the shell that started it; if that resolves
node < 24, a session spawned from CSM dies instantly and the row looks like it
started. The launcher at `~/.local/bin/dsh` is therefore a shell wrapper that
resolves a node >= 24 itself (PATH first, then `~/.nvm/versions/node/v24.*`)
instead of trusting the caller's PATH.

## Protocol surface

Handshake negotiated through CSM's own `csm.runtime.acp_session.AcpSession`,
verified end to end:

```
session_id  : <uuid>
protocol    : 1
loadSession : False
authMethods : []          # no authenticate call required
```

`session/new` returns `model` and `reasoning_effort` config options, both
selectable via `session/set_config_option` (`deepseek-official` /
`deepseek-v4-flash` by default).

The `session/update` kinds the agent actually emits:

```
agent_message_chunk, agent_thought_chunk,
tool_call, tool_call_update,
config_option_update, usage_update
```

## Why the ACP capability list is short

The ACP profile declares `structured_messages`, `live_deltas`, `tools`,
`interactions.permission`, `cancel_turn` and `resume`. Two omissions are
deliberate:

- **`plans`** — there is no `plan` update in this build. Declaring it would
  leave the UI waiting on a projection that never arrives.
- **`history`** — `session/resume` restores the agent's state **without
  replaying turns**, so no `session/update` notifications arrive to project.
  An ACP session reopened this way genuinely has nothing to backfill; this is
  a property of the method, not a client gap. Contrast `session/load`, which
  replays.

Permission prompts (`session/request_permission`) are supported and routed
through `AcpInteractionBroker`; a pending one puts the session in
`waiting_auth`.

## Resume

Both profiles resume, by different mechanisms.

**ACP** uses `sessionCapabilities.resume`. CSM previously required
`loadSession` and refused dsh outright; `session_reopen_method()` now accepts
either, preferring `load` because a replaying agent fills in the transcript for
free. Verified across processes: a fresh `dsh --profile acp` reopened the
conversation and still knew the codeword it had been told before the restart.

**Terminal** uses `--resume <id>`. The hard part is getting the id in the first
place: **`--session-id` is accepted and ignored**. Launching with an explicit
id still produced a different one, so the row is bound after spawn instead —
the same shape codex uses, in `backend/csm/backends/dsh/adapter.py`:
`prepare_post_spawn_bind` snapshots `~/.dsh/storages/session_projcache/sessions/`
before the fork, and `post_spawn_bind` polls it for a file that (a) did not
exist before, and (b) declares this spawn's cwd in `record.identity.cwd`.

Two rules there are load-bearing rather than cautious:

- **"Did not exist" is not the same as "changed".** While the new process is
  still starting, the only file moving in that shared directory is a neighbour
  still writing. Accepting "changed" binds the row to someone else's history.
- **No baseline means no bind.** Without a pre-spawn snapshot nothing can be
  proven new, so discovery declines instead of guessing.

The one escape hatch is `expect_external_id`: a `--resume` legitimately rewrites
a pre-existing file, and that single id is accepted. Measured end to end — a
session bound 4s after spawn, and its resume spawned
`dsh --profile tui --resume <same id>`.

## Credentials

`dsh` needs a DeepSeek API key. Without one the handshake still succeeds — the
failure only shows up per turn:

```
llm-deepseek: no API key for provider route "deepseek-official";
store DEEPSEEK_API_KEY through the credentials service
```

**Prefer the credential file over an environment variable.** dsh resolves keys
in a fixed order, and the stored file wins over the launch environment, the
project `.env` and `$DSH_HOME/.env`:

```yaml
# ~/.dsh/.credentials.yaml  — must be chmod 600
version: 1

refs:
  DEEPSEEK_API_KEY: sk-...
```

The store refuses to load a file any other user can read, so the mode is
load-bearing rather than cosmetic. Editing the file directly is supported and
reloads automatically.

Why the file rather than `export DEEPSEEK_API_KEY`: the environment layer is
**the launcher's snapshot taken at launch**, so a variable exported after
startup is not seen. CSM spawns `dsh` as a child of a long-running backend
whose environment predates any such export; the file is read per request and
needs no restart. Writing the key through `dsh web`'s Models page stores it in
this same file, so the two methods are equivalent.

CSM itself never reads or forwards this key.

## Focused checks

```sh
conda run -n csm python -m pytest tests/unit/backends/test_catalogue.py \
  tests/integration/test_session_clis_api.py
```

A protocol-level smoke check with no model call:

```sh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{
  "protocolVersion":1,"clientCapabilities":{"fs":{"readTextFile":false,
  "writeTextFile":false},"terminal":false},
  "clientInfo":{"name":"CSM","version":"1.0"}}}' \
  | DSH_HOME=$(mktemp -d) dsh --profile acp
```

A healthy agent answers `protocolVersion: 1` and `agentInfo.name:
deepseek-harness-acp`. An empty response under a node < 24 is the
`import.meta.main` trap described above, not a broken install.

## Verified end to end

Against `@deepseek-ai/dsh` 0.2.2-rc.1 on 2026-11-11, driving a real
`SessionManager.create_session(agent="dsh", runtime_profile=<acp-v1>)` in a
throwaway database:

```
status      running -> idle
external id <uuid> bound on the row
binding     acp-v1 / acp
features    cancel_turn, interactions.permission, live_deltas,
            structured_messages, tools        # resume stripped, as designed
items       ('message', 'user',      'Read data.txt and reply ...')
            ('tool',    'assistant', '')
            ('message', 'assistant', 'answer-is-7')
```

A cold ACP handshake takes ~1.4 s, well inside the 120 s open timeout. The
`session/new` result also advertises `model` and `reasoning_effort` config
options, settable through `session/set_config_option`.
