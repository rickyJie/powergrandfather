# Pi Agent

Pi Agent uses its native terminal in CSM. Select **Pi Agent** when creating a
session. Detection checks `pi` on PATH and the existing user binary directories,
including `~/.local/bin`. Verified against the locally installed Pi 1.3.0.

CSM assigns an exact Pi session UUID using `--session-id`. Resume loads the
matching JSONL file with `--session`, checks the header's UUID and working
directory, and reports missing history before launching a process. Pi may not
persist an empty session until the first interaction, so an empty session can
have no history available to resume.

New and resumed managed sessions include `--run-everything` by default.
Each managed process loads `csm/backends/pi/observer.mjs` through `--extension`.
It records session selection, agent start/end and tool execution events under
`~/.pi/agent/csm-events/`. `PI_CODING_AGENT_DIR` controls Pi's agent directory.
The extension is passed to this process; global Pi settings are unchanged.

State and identity updates require the CSM session ID, PID and Linux process
start ticks to match. In-terminal `/new`, `/resume` and fork operations can
update the same CSM row's native identity. Completed agent loops produce one
completion event; intermediate tool calls do not. Backend restart restores the
latest execution state without replaying old completion notifications. Status
updates use the configured EventStream polling interval (default five seconds).

The adapter declares native terminal, Resume and event capabilities. Model and
provider selection continue to use Pi's configuration and command arguments.

Focused checks:

```sh
conda run -n csm python -m pytest tests/unit/backends/test_pi_adapter.py tests/unit/backends/test_pi_events.py
```

The native CLI smoke check uses a temporary agent directory, `--offline`, and
no prompt. It verifies the startup receipt and `/new` identity change without
making a model request.
