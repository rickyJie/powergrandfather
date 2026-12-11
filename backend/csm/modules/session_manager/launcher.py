"""Launchers — `argv -> argv` decorators over a core agent's spawn.

A launcher runs the SAME agent binary through a wrapper that changes auth,
endpoint or model (`stepcode codex` -> the real codex CLI pointed at the
StepCode gateway). It is deliberately NOT an adapter:

  - It keeps every capability of the agent it wraps. Modelling it as an
    adapter would mean restating that agent's whole artifact story — where
    transcripts land, how resume binds, how usage is counted — and the second
    copy would drift.
  - It composes. `stepcode` wraps claude and codex from one catalogue row.

Decoration happens AFTER the wrapped adapter has built its managed argv, so
the agent still injects its own sandbox / permission / reasoning flags. That
ordering is the entire reason this is worth doing: prefixing by hand in the
Command box makes `build_codex_argv` see a non-`codex` argv[0] and fall back
to strict pass-through, silently dropping `-s workspace-write`,
`--dangerously-bypass-approvals-and-sandbox` and the reasoning-effort config.
"""
from __future__ import annotations

from csm.backends.catalogue import CliSpec, build_spawn_argv, load_catalogue, resolve_binary


class LauncherError(ValueError):
    """Launcher cannot be used — message is safe to show the user."""


def find_launcher(launcher_id: str) -> CliSpec | None:
    for spec in load_catalogue():
        if spec.id == launcher_id and spec.is_launcher:
            return spec
    return None


def available_launchers(agent: str | None = None) -> list[tuple[CliSpec, str]]:
    """Installed launchers, optionally filtered to those wrapping `agent`."""
    out: list[tuple[CliSpec, str]] = []
    for spec in load_catalogue():
        if not spec.is_launcher:
            continue
        if agent is not None and spec.wraps and agent not in spec.wraps:
            continue
        binary = resolve_binary(spec)
        if binary:
            out.append((spec, binary))
    return out


def apply_launcher(launcher_id: str, agent: str, argv: list[str]) -> list[str]:
    """Wrap `argv` with `launcher_id`'s prefix.

    Raises LauncherError (-> 400 at the API layer) rather than silently
    spawning the unwrapped agent: asking for a gateway and quietly getting the
    default one bills the wrong account and is invisible until the invoice.
    """
    spec = find_launcher(launcher_id)
    if spec is None:
        raise LauncherError(f"unknown launcher {launcher_id!r}")
    if spec.wraps and agent not in spec.wraps:
        raise LauncherError(
            f"launcher {launcher_id!r} does not wrap agent {agent!r} "
            f"(wraps: {', '.join(sorted(spec.wraps))})"
        )
    binary = resolve_binary(spec)
    if binary is None:
        raise LauncherError(
            f"launcher {launcher_id!r} is not installed "
            f"({spec.bins[0]!r} not found on PATH or in user install dirs)"
        )
    return build_spawn_argv(spec, binary, agent_argv=list(argv))


__all__ = [
    "LauncherError",
    "apply_launcher",
    "available_launchers",
    "find_launcher",
]
