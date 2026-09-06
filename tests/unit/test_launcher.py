"""Launchers — `argv -> argv` decorators over a core agent's spawn.

The one thing worth guarding hardest is ORDER. Decoration must happen after
the wrapped adapter has built its managed argv. Prefix first and the adapter
sees a foreign argv[0], falls back to strict pass-through, and silently drops
`-s workspace-write`, `--dangerously-bypass-approvals-and-sandbox` and the
reasoning-effort override. Nothing errors; the session just quietly runs with
different settings than every other one.
"""
from __future__ import annotations

import pytest
from csm.backends.catalogue import load_catalogue
from csm.modules.session_manager.launcher import (
    LauncherError,
    apply_launcher,
    available_launchers,
    find_launcher,
)


def _installed_launcher_id() -> str | None:
    found = available_launchers()
    return found[0][0].id if found else None


def test_find_launcher_only_matches_launcher_rows():
    """An external CLI must never be usable as a wrapper."""
    externals = [s for s in load_catalogue() if not s.is_launcher]
    assert externals, "catalogue should carry external entries"
    assert find_launcher(externals[0].id) is None


def test_unknown_launcher_raises():
    with pytest.raises(LauncherError, match="unknown launcher"):
        apply_launcher("no-such-launcher", "codex", ["codex"])


def test_wrong_agent_raises_rather_than_spawning_unwrapped():
    """Asking for a gateway and quietly getting the default one bills the
    wrong account, and stays invisible until the invoice."""
    spec = next((s for s in load_catalogue() if s.is_launcher and s.wraps), None)
    if spec is None:
        pytest.skip("no launcher with a wraps list in the catalogue")
    with pytest.raises(LauncherError, match="does not wrap"):
        apply_launcher(spec.id, "definitely-not-wrapped", ["x"])


def test_uninstalled_launcher_raises_with_the_binary_name():
    spec = next(
        (s for s in load_catalogue()
         if s.is_launcher and not any(x[0].id == s.id for x in available_launchers())),
        None,
    )
    if spec is None:
        pytest.skip("every catalogued launcher is installed here")
    agent = next(iter(spec.wraps)) if spec.wraps else "codex"
    with pytest.raises(LauncherError, match="not installed"):
        apply_launcher(spec.id, agent, ["codex"])


def test_prefix_wraps_the_managed_argv_without_disturbing_it():
    """The managed flags survive verbatim, in order, after the agent binary."""
    lid = _installed_launcher_id()
    if lid is None:
        pytest.skip("no launcher installed on this machine")
    spec = find_launcher(lid)
    agent = next(iter(spec.wraps)) if spec.wraps else "codex"
    managed = [
        agent, "-C", "/repo", "-s", "workspace-write",
        "--dangerously-bypass-approvals-and-sandbox",
        "-c", 'model_reasoning_effort="xhigh"',
    ]
    out = apply_launcher(lid, agent, managed)

    assert out[1:] == managed, "managed argv must be spliced untouched"
    assert out[0] != agent, "the launcher binary must come first"
    assert out[0].endswith(spec.bins[0])
    # Absolute path, not a bare name: uvicorn's PATH depends on the shell that
    # started it, so pinning what we resolved is what keeps the spawn honest.
    assert out[0].startswith("/")


def test_available_launchers_filters_by_agent():
    for spec, _binary in available_launchers():
        if spec.wraps:
            assert all(
                spec.id in [s.id for s, _ in available_launchers(w)] for w in spec.wraps
            )
            assert spec.id not in [
                s.id for s, _ in available_launchers("some-agent-it-does-not-wrap")
            ]
