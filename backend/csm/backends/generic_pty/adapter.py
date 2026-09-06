"""GenericPtyAdapter — one class, N catalogue rows.

A session-only agent CLI: CSM can spawn it in a PTY and show you the terminal,
and that is all. It declares NO capabilities, which is load-bearing rather
than lazy:

  - `Capability.TRANSCRIPT` absent keeps it out of EventStream's
    `scan_events()` fan-out entirely, so it never competes for another
    adapter's artifact corpus. Two adapters over one corpus double-ingest —
    duplicated messages, double-counted usage — and that failure is silent.
  - `RESUME_SESSION` absent makes `POST /api/sessions/{id}/resume` answer 422
    with a real reason instead of spawning something that cannot restore.
  - Chat refuses it up front, so the client falls back to the terminal view
    rather than holding a socket that will never emit.

Everything else — `/api/backends` serialization, the flag panel, the agent
selector, the badge — it gets for free by being a registry member like any
other. That was the promise in `base.py` ("adding an adapter is a matter of
declaring its schema; no frontend changes required"); this is the first
adapter that actually collects on it.

Sync methods raise or return empty: a CLI we know nothing about beyond its
name has no memory/MCP/skill surface we could honestly claim to speak.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from csm.backends.base import (
    AdapterArgvResult,
    AdapterStatus,
    Capability,
    FlagDescriptor,
    InfoBlock,
    MarkerSyntax,
)
from csm.backends.catalogue import CliSpec, build_spawn_argv, resolve_binary
from csm.core.events import Event

# Palette for adapters that bring no brand colour of their own. Indexed by a
# stable hash of the id so a given CLI keeps the same colour across restarts.
_PALETTE = (
    "#7c3aed", "#0891b2", "#c026d3", "#059669",
    "#e11d48", "#4f46e5", "#ea580c", "#0d9488",
)


class GenericPtyAdapter:
    """CLIAdapter for a catalogue entry with no transcript of its own."""

    capabilities = frozenset({Capability.INTERACTIVE_STREAM})

    def __init__(self, spec: CliSpec, *, binary: str | None = None) -> None:
        self.spec = spec
        self.name = spec.id
        self.display_name = spec.label
        self.icon = (spec.label or spec.id)[:1].upper()
        self.color = _PALETTE[sum(spec.id.encode()) % len(_PALETTE)]
        # Resolved once at construction. See catalogue.resolve_binary for why
        # the absolute path is pinned rather than re-resolved at spawn.
        self._binary = binary if binary is not None else resolve_binary(spec)

    # ---- UI schema ----
    def default_argv(self) -> str:
        return " ".join(
            build_spawn_argv(self.spec, self._binary or self.spec.bins[0])
        )

    def flags_schema(self) -> list[FlagDescriptor]:
        lines = [
            f"{self.display_name} runs as a plain terminal session. CSM spawns "
            "it and shows you the PTY; it has no transcript for CSM to read, "
            "so this session will have no message stream, no resume and no "
            "token usage."
        ]
        if self.spec.caveat:
            lines.append(self.spec.caveat.strip())
        if self.spec.homepage:
            lines.append(self.spec.homepage)
        return [InfoBlock(kind="info", text="\n\n".join(lines))]

    # ---- environment ----
    def home_dir(self) -> Path:
        return Path.home() / f".{self.name}"

    def default_home_name(self) -> str:
        return f".{self.name}"

    def auth_file(self) -> Path | None:
        return None

    def probe(self) -> AdapterStatus:
        if not self._binary:
            hint = self.spec.install or {}
            how = "; ".join(f"{k}: {v}" for k, v in hint.items())
            return AdapterStatus(
                name=self.name,
                installed=False,
                authenticated=False,
                error=f"{self.spec.bins[0]!r} not found on PATH"
                + (f" — install with {how}" if how else ""),
                capabilities=self.capabilities,
            )
        # No auth probe: every one of these CLIs authenticates differently and
        # a wrong guess would render a usable tool as broken. Report installed
        # and let the spawn be the test.
        return AdapterStatus(
            name=self.name,
            installed=True,
            authenticated=True,
            version=None,
            error=None,
            capabilities=self.capabilities,
        )

    # ---- spawn ----
    def pre_spawn_session_id(self, cwd: str) -> str | None:
        return None

    def post_spawn_bind(self, session_row_id: str, cwd: str) -> str | None:
        return None

    def frame_pty_input(self, text: str) -> bytes:
        return (text + "\r\n").encode("utf-8", errors="replace")

    def frame_pty_input_sequence(self, text: str) -> list[bytes]:
        return [self.frame_pty_input(text)]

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
        """Expand the catalogue template; pass a caller-supplied argv through.

        `initial_prompt` is deliberately NOT appended. For claude/codex the
        trailing positional is a documented "first user turn"; for an unknown
        CLI it could be a file path, a subcommand, or nothing at all, and
        guessing wrong both breaks the spawn and leaks the prompt into
        /proc/<pid>/cmdline. SessionManager's PTY-write fallback delivers it.
        """
        if base_argv and base_argv[0] not in self.spec.bins and base_argv[0] != self._binary:
            # Explicit override (tests use ["bash", "-i"]) — strict pass-through.
            return AdapterArgvResult(argv=list(base_argv))
        argv = build_spawn_argv(self.spec, self._binary or self.spec.bins[0])
        if extra_args:
            argv = argv + list(extra_args)
        return AdapterArgvResult(argv=argv)

    # ---- event streaming: nothing to tail ----
    def artifact_root(self) -> Path:
        return self.home_dir()

    def artifact_glob(self) -> str:
        # Never consulted — callers filter on Capability.TRANSCRIPT first —
        # but must not be a pattern that could match another adapter's corpus.
        return str(self.home_dir() / "__csm_no_artifacts__" / "*")

    def scan_events(self) -> list[Event]:
        return []

    def snapshot(self) -> dict[str, Any]:
        return {}

    def restore(self, snap: dict[str, Any]) -> None:
        pass

    def take_newly_seen(self) -> set[str]:
        return set()

    def tail_states(self) -> list[dict[str, Any]]:
        return []

    def install_hooks(self, project_root: Path, callback_url: str) -> None:
        pass

    # ---- config sync: no surface we can honestly claim ----
    def memory_paths(self, scope: str) -> list[Path]:
        return []

    def read_memory(self, path: Path) -> str:
        return ""

    def read_memory_full(self, scope: str) -> str | None:
        return None

    def write_memory_marker_block(self, path: Path, marker_id: str, body: str) -> None:
        raise NotImplementedError(f"{self.name} has no sync support.")

    async def mcp_add(
        self,
        name: str,
        *,
        transport: str,
        command: str | None = None,
        args: list[str] | None = None,
        url: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        raise NotImplementedError(f"{self.name} has no sync support.")

    async def mcp_remove(self, name: str) -> Any:
        raise NotImplementedError(f"{self.name} has no sync support.")

    async def mcp_list(self) -> list[dict[str, Any]]:
        return []

    async def list_mcp_servers_full(self) -> list[dict[str, Any]]:
        return []

    def lookup_external_title(self, external_id: str) -> str | None:
        return None

    def skills_dir(self) -> Path | None:
        return None

    def list_skills(self) -> list[dict[str, Any]]:
        return []

    def list_skills_full(self) -> list[dict[str, Any]]:
        return []

    def read_skill_bundle(self, name: str) -> dict[str, Any] | None:
        return None

    def write_simple_skill(self, spec: dict[str, Any]) -> None:
        raise NotImplementedError(f"{self.name} has no sync support.")

    def write_skill_bundle(self, spec: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} has no sync support.")

    def remove_skill(self, name: str) -> None:
        raise NotImplementedError(f"{self.name} has no sync support.")

    def marker_syntax(self) -> MarkerSyntax:
        return MarkerSyntax.html_comment()

    async def probe_sync_capabilities(self) -> frozenset[Capability]:
        return frozenset()


__all__ = ["GenericPtyAdapter"]
