"""DeepSeek Harness (`dsh`) — PTY identity binding for a CLI that assigns its own id.

The ACP profile needs nothing here: `dsh --profile acp` returns its
`sessionId` from `session/new`, so the existing ACP runtime binds the row.
This module exists for the **terminal** profile, where the id is decided by
the CLI and cannot be pre-assigned.

## `--session-id` is accepted and ignored

Unlike claude, `dsh` will not adopt an id handed to it. Verified against
`@deepseek-harness-tui/dsh-tui` 0.19.0: launching with
`--session-id 11111111-2222-3333-4444-555555555555` still produced
`storages/session_projcache/sessions/e863369f-….json`. So `PRE_SPAWN_SESSION_ID`
is deliberately absent from the capability set, and discovery happens after
spawn instead — the same shape codex uses.

## What gets bound

`$DSH_HOME/storages/session_projcache/sessions/<uuid>.json`, one file per
conversation, each carrying `record.identity.cwd`. Two facts about it matter:

1. **A session file can appear well after the process starts** — the TUI writes
   it when the user sends the first prompt, not at launch. Binding therefore
   polls with a deadline instead of sampling once.
2. **Files are shared with the ACP profile.** Both profiles write into the same
   directory, so "a new file appeared" is necessary but not sufficient.
   Ownership is settled by the caller (`SessionManager._bind_is_ours`), which
   is the only place that can see who already holds an id — and this adapter
   additionally refuses any file that existed before the spawn.

The pre-spawn baseline is what makes point 2 checkable at all: without it,
"changed" cannot distinguish the session we just started from a neighbour
still writing, which is exactly the mistake codex's filesystem fallback used
to make.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from csm.backends.base import (
    AdapterArgvResult,
    Capability,
    PostSpawnBindResult,
)
from csm.backends.catalogue import CliSpec, build_spawn_argv
from csm.backends.generic_pty.adapter import GenericPtyAdapter

log = logging.getLogger(__name__)

_SESSION_SUBDIR = Path("storages") / "session_projcache" / "sessions"


@dataclass
class _BindBaseline:
    """What the session directory looked like when the process was spawned."""

    existing: frozenset[str] = frozenset()
    # Set only on a resume: that id's file legitimately predates this spawn.
    expect_external_id: str | None = None
    taken_at: float = 0.0


class DshAdapter(GenericPtyAdapter):
    """Generic PTY behaviour plus discovery of the CLI-assigned session id."""

    capabilities = frozenset({
        Capability.INTERACTIVE_STREAM,
        Capability.POST_SPAWN_BIND,
        Capability.RESUME_SESSION,
    })

    # The TUI opens on a welcome screen and can sit there indefinitely; a
    # prompt-less session legitimately never produces a file, so the deadline
    # is a bound on waiting, not a promise that one will show up.
    _BIND_TIMEOUT_SEC = 45.0
    _POLL_INTERVAL_SEC = 1.0

    def __init__(self, spec: CliSpec, *, binary: str | None = None) -> None:
        super().__init__(spec, binary=binary)
        self._bind_baselines: dict[str, _BindBaseline] = {}

    # ---- where the artifacts live ------------------------------------------
    def artifact_root(self) -> Path:
        """`$DSH_HOME`, which dsh resolves from the environment then `~/.dsh`.

        `DSH_HOME` is honoured because the plugin-managed profile and the
        credential store both move with it; a session spawned against an
        overridden home writes its session file there, not under `~/.dsh`.
        """
        configured = os.environ.get("DSH_HOME", "").strip()
        if configured:
            return Path(os.path.expanduser(configured))
        return Path.home() / ".dsh"

    def default_home_name(self) -> str:
        return ".dsh"

    def sessions_dir(self) -> Path:
        return self.artifact_root() / _SESSION_SUBDIR

    def artifact_glob(self) -> str:
        # Not consulted while TRANSCRIPT is absent, but it must not name
        # another adapter's corpus.
        return str(self.sessions_dir() / "*.json")

    # ---- spawn hooks -------------------------------------------------------
    def build_argv(
        self,
        base_argv: list[str],
        cwd: str,
        *,
        session_id: str | None = None,
        initial_prompt: str | None = None,
        extra_args: list[str] | None = None,
        resume_from: str | None = None,
    ) -> AdapterArgvResult:
        """Catalogue argv, plus `--resume <id>` when reopening a conversation.

        The terminal profile has a native resume flag (verified against
        dsh-TUI 0.19.0: `--resume` is in `cli/args.mjs` and a reopened session
        shows the earlier turns), so this is the one PTY profile that can
        restore rather than start over.

        `session_id` is deliberately unused: dsh ignores `--session-id`, so
        baking one in would produce a row claiming an id the CLI never adopted.
        That is why PRE_SPAWN_SESSION_ID is not in the capability set either.
        """
        # A caller-supplied argv (tests use ["bash", "-i"]) is strict
        # pass-through — the same rule GenericPtyAdapter applies.
        binary = self._resolved_binary()
        if base_argv and base_argv[0] not in self.spec.bins and base_argv[0] != binary:
            return AdapterArgvResult(argv=list(base_argv))

        argv = list(base_argv) if base_argv else build_spawn_argv(
            self.spec, binary or self.spec.bins[0]
        )
        if resume_from:
            argv.extend(["--resume", resume_from])
        if extra_args:
            argv.extend(extra_args)
        return AdapterArgvResult(argv=argv)

    def pre_spawn_session_id(self, cwd: str) -> str | None:
        """dsh ignores `--session-id`; discovery happens after spawn."""
        return None

    def prepare_post_spawn_bind(
        self, session_row_id: str, expect_external_id: str | None = None,
    ) -> None:
        """Snapshot the session directory BEFORE the process is forked.

        The signature matches the manager's generic hook exactly — it passes
        `(sid,)` or `(sid, expect_external_id)` and NO cwd, so the workspace
        this spawn belongs to is recorded at bind time instead.

        `expect_external_id` is recorded as the id this spawn is RESUMING, when
        the caller knows one: on a `--resume` the CLI legitimately rewrites an
        EXISTING session file, so that name must be allowed through the
        "did not exist before" rule.
        """
        self._bind_baselines[session_row_id] = _BindBaseline(
            existing=self._session_files(),
            expect_external_id=expect_external_id or None,
            taken_at=time.monotonic(),
        )

    def cancel_post_spawn_bind(self, session_row_id: str) -> None:
        self._bind_baselines.pop(session_row_id, None)

    def post_spawn_bind(
        self, session_row_id: str, cwd: str,
    ) -> PostSpawnBindResult | None:
        """Poll for the session file this spawn created.

        Returns None on timeout — the row keeps a NULL `external_session_id`,
        which is honest: no conversation has been persisted yet. A later bind
        attempt (or the user resuming by another route) can still fill it in.
        """
        baseline = self._bind_baselines.pop(session_row_id, None)
        if baseline is None:
            # No pre-spawn snapshot means nothing can be proven NEW, and
            # "changed" is not a substitute: the only file moving in a directory
            # nobody has written to yet is a neighbour still running. Refusing
            # is honest; guessing binds this row to someone else's history.
            log.info(
                "post_spawn_bind sid=%s: no pre-spawn baseline, not binding",
                session_row_id,
            )
            return None
        cwd_abs = str(Path(cwd).expanduser().absolute())
        pre_existing = baseline.existing
        expect = baseline.expect_external_id
        deadline = time.monotonic() + self._BIND_TIMEOUT_SEC

        # A resume legitimately rewrites a file that existed before the spawn,
        # so that id is answered immediately rather than waiting out the poll.
        if expect and (self.sessions_dir() / f"{expect}.json").is_file():
            path = self.sessions_dir() / f"{expect}.json"
            log.info("post_spawn_bind sid=%s: resumed dsh session %s", session_row_id, expect)
            return PostSpawnBindResult(external_session_id=expect, artifact_path=str(path))

        while time.monotonic() < deadline:
            candidate = self._newest_new_session_file(pre_existing, cwd_abs)
            if candidate is not None:
                external_id, path = candidate
                log.info(
                    "post_spawn_bind sid=%s: bound dsh session %s (%s)",
                    session_row_id, external_id, path,
                )
                return PostSpawnBindResult(
                    external_session_id=external_id, artifact_path=str(path),
                )
            time.sleep(self._POLL_INTERVAL_SEC)
        log.info(
            "post_spawn_bind sid=%s: no dsh session file within %.0fs (cwd=%s)",
            session_row_id, self._BIND_TIMEOUT_SEC, cwd_abs,
        )
        return None

    # ---- discovery helpers -------------------------------------------------
    def _session_files(self) -> frozenset[str]:
        try:
            return frozenset(p.name for p in self.sessions_dir().glob("*.json"))
        except OSError:
            return frozenset()

    def _newest_new_session_file(
        self, pre_existing: frozenset[str], cwd: str,
    ) -> tuple[str, Path] | None:
        """The newest file that is both NEW and carries this cwd.

        "New" (absent from the pre-spawn baseline) is the load-bearing half:
        a pre-existing file that merely grew belongs to a conversation that
        was already running, and binding it would hand this row someone else's
        history. The cwd check then rejects a genuinely new file created by a
        concurrent dsh process in a different workspace.
        """
        try:
            entries = list(self.sessions_dir().glob("*.json"))
        except OSError:
            return None
        fresh: list[tuple[float, Path]] = []
        for path in entries:
            if path.name in pre_existing:
                continue
            try:
                fresh.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for _mtime, path in sorted(fresh, reverse=True):
            if self._session_cwd(path) == cwd:
                return path.stem, path
        return None

    @staticmethod
    def _session_cwd(path: Path) -> str | None:
        """`record.identity.cwd` out of a dsh session file, or None.

        Read leniently: a file caught mid-write is normal (the CLI rewrites it
        on every turn), and a parse failure must not abort discovery — the
        next poll sees a complete file.
        """
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        record = raw.get("record")
        if not isinstance(record, dict):
            return None
        identity = record.get("identity")
        if not isinstance(identity, dict):
            return None
        cwd = identity.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            return None
        try:
            return str(Path(cwd).expanduser().absolute())
        except (OSError, RuntimeError):
            return None

    # ---- UI schema ---------------------------------------------------------
    def flags_schema(self) -> list[Any]:
        from csm.backends.base import InfoBlock

        lines = [
            "DeepSeek Harness runs as a full-screen terminal app (dsh-TUI). "
            "CSM shows you its own PTY; the conversation lives in dsh's "
            "session store, so Resume reopens it with --resume.",
            "Terminal mode needs the dsh-TUI plugin: "
            "dsh plugin --profile tui add @deepseek-harness-tui/dsh-tui",
        ]
        if self.spec.caveat:
            lines.append(self.spec.caveat.strip())
        if self.spec.homepage:
            lines.append(self.spec.homepage)
        return [InfoBlock(kind="info", text="\n\n".join(lines))]


__all__ = ["DshAdapter"]
