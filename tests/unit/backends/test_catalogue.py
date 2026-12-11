"""Agent-CLI catalogue: parsing, detection, argv templating.

The catalogue is hand-edited YAML describing a landscape that turns over
monthly, so the tests that matter are about surviving it being WRONG — a
malformed row, a binary that does not exist, a missing file — without taking
the session module down with it.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from csm.backends.catalogue import (
    CliSpec,
    build_spawn_argv,
    detect,
    discover_unlisted,
    load_catalogue,
    resolve_binary,
)


def _write(tmp_path: Path, body: str) -> str:
    p = tmp_path / "clis.yaml"
    p.write_text(body, encoding="utf-8")
    return str(p)


def test_parses_a_minimal_row(tmp_path):
    path = _write(tmp_path, """
version: 1
clis:
  - id: aider
    label: Aider
    kind: external
    bin: [aider]
""")
    specs = load_catalogue(path)
    assert [s.id for s in specs] == ["aider"]
    spec = specs[0]
    assert spec.bins == ("aider",)
    # argv defaults to just the binary rather than erroring — the common case
    # for a terminal-only CLI is "run it with no arguments".
    assert spec.argv == ("{bin}",)


def test_parses_versioned_runtime_profiles(tmp_path):
    path = _write(tmp_path, """
clis:
  - id: next-agent
    bin: [next-agent]
    profiles:
      - id: acp-v1
        label: Structured
        control: acp
        events: acp
        command: ["{bin}", acp]
        recommended: true
        features: [structured_messages, interactions.permission]
      - id: terminal-v1
        label: Terminal
        control: pty
        events: none
        command: ["{bin}"]
        features: [raw_terminal]
""")
    profiles = load_catalogue(path)[0].profiles
    assert [profile.id for profile in profiles] == ["acp-v1", "terminal-v1"]
    assert profiles[0].recommended is True
    assert profiles[0].control.value == "acp"
    assert {feature.value for feature in profiles[0].features} == {
        "structured_messages",
        "interactions.permission",
    }


def test_bad_profile_does_not_remove_compatible_cli(tmp_path):
    path = _write(tmp_path, """
clis:
  - id: durable-agent
    bin: [durable-agent]
    profiles:
      - id: broken
        control: acp
        events: none
        command: []
        features: [structured_messages]
""")
    specs = load_catalogue(path)
    assert [spec.id for spec in specs] == ["durable-agent"]
    assert specs[0].profiles == ()


def test_a_malformed_row_does_not_take_the_file_down(tmp_path):
    """One bad row must not cost you the New Session dialog.

    This file is edited by hand by design, and a typo in an entry nobody has
    installed is not a reason to lose the entries they do.
    """
    path = _write(tmp_path, """
clis:
  - id: good
    bin: [good]
  - kind: nonsense-kind
    id: bad
  - not-a-mapping
  - id: alsogood
    bin: [alsogood]
""")
    assert [s.id for s in load_catalogue(path)] == ["good", "alsogood"]


def test_missing_file_yields_an_empty_catalogue_not_an_exception(tmp_path):
    """Core agents live in the registry and must survive this being absent."""
    assert load_catalogue(str(tmp_path / "nope.yaml")) == ()


def test_duplicate_ids_keep_the_first(tmp_path):
    path = _write(tmp_path, """
clis:
  - id: dup
    label: First
    bin: [a]
  - id: dup
    label: Second
    bin: [b]
""")
    specs = load_catalogue(path)
    assert len(specs) == 1
    assert specs[0].label == "First"


def test_resolve_binary_tries_every_candidate():
    """First hit wins; a CLI that renamed its binary keeps working."""
    spec = CliSpec(
        id="x", label="X", kind="external",
        bins=("definitely-not-a-real-binary-xyz", "sh"), argv=("{bin}",),
    )
    resolved = resolve_binary(spec)
    assert resolved is not None
    assert resolved.endswith("/sh")


def test_resolve_binary_returns_none_when_nothing_matches():
    spec = CliSpec(
        id="x", label="X", kind="external",
        bins=("definitely-not-a-real-binary-xyz",), argv=("{bin}",),
    )
    assert resolve_binary(spec) is None
    assert detect(spec).installed is False


def test_resolve_binary_finds_self_installed_cli_outside_path(tmp_path, monkeypatch):
    """Self-installers commonly use ``~/.<cli>/bin`` without editing PATH.

    OpenCode installs exactly this way.  Detection must not depend on the
    environment inherited by uvicorn, which is often narrower than a login
    shell's PATH.
    """
    binary = tmp_path / ".opencode" / "bin" / "opencode"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(empty_path))
    spec = CliSpec(
        id="opencode", label="OpenCode", kind="external",
        bins=("opencode",), argv=("{bin}",),
    )

    assert resolve_binary(spec) == str(binary)


def test_detect_reports_config_dir_evidence(tmp_path, monkeypatch):
    """A config dir hints "installed, just not on OUR PATH".

    uvicorn's PATH depends on which shell started it, so absence of a binary is
    weaker evidence than it looks.
    """
    marker = tmp_path / ".somecli"
    marker.mkdir()
    spec = CliSpec(
        id="x", label="X", kind="external",
        bins=("definitely-not-a-real-binary-xyz",), argv=("{bin}",),
        detect_paths=(str(marker),),
    )
    found = detect(spec)
    assert found.installed is False
    assert found.evidence == (str(marker),)


# ---------------------------------------------------------------------------
# argv templating
# ---------------------------------------------------------------------------


def test_external_template_expands_bin():
    spec = CliSpec(id="x", label="X", kind="external", bins=("x",), argv=("{bin}", "--go"))
    assert build_spawn_argv(spec, "/usr/bin/x") == ["/usr/bin/x", "--go"]


def test_launcher_template_splices_the_whole_agent_argv():
    """`{agent_argv}` is spliced, not stringified.

    This is the crux of modelling launchers as decorators: the wrapped adapter
    has ALREADY injected its managed flags, and the launcher only prefixes
    them. Flattening or quoting here would be the same bug as typing
    `stepcode codex` into the Command box by hand.
    """
    spec = CliSpec(
        id="stepcode", label="StepCode", kind="launcher",
        bins=("stepcode",), argv=("{bin}", "{agent_argv}"),
    )
    agent_argv = ["codex", "-C", "/repo", "-s", "workspace-write"]
    assert build_spawn_argv(spec, "/opt/stepcode", agent_argv=agent_argv) == [
        "/opt/stepcode", "codex", "-C", "/repo", "-s", "workspace-write",
    ]


def test_launcher_template_with_no_agent_argv_is_just_the_prefix():
    spec = CliSpec(
        id="l", label="L", kind="launcher", bins=("l",), argv=("{bin}", "{agent_argv}"),
    )
    assert build_spawn_argv(spec, "/l") == ["/l"]


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def test_discover_skips_names_the_catalogue_already_has():
    """Discovery answers "what is here that the list does not know", so a
    binary the list already names is not news."""
    known = {b for spec in load_catalogue() for b in spec.bins}
    assert set(discover_unlisted(known)).isdisjoint(known)


def test_discover_never_reports_toolchain_binaries():
    """node/npm/pip live in exactly the dirs this scans and are not agents."""
    assert set(discover_unlisted(set())).isdisjoint({"node", "npm", "npx", "pip"})


def test_shipped_catalogue_is_wellformed():
    """The file we actually ship parses, and every row is usable.

    Catches the realistic editing mistakes: an entry with no binary candidate,
    a launcher that declares nothing to wrap, an argv template that forgot the
    binary placeholder.
    """
    specs = load_catalogue()
    assert specs, "shipped catalogue should not be empty"
    for spec in specs:
        assert spec.bins, f"{spec.id} has no binary candidates"
        assert spec.kind in {"external", "launcher"}
        assert any("{bin}" in tok for tok in spec.argv), f"{spec.id} argv never runs a binary"
        if spec.is_launcher:
            assert spec.wraps, f"launcher {spec.id} must say what it wraps"
            assert "{agent_argv}" in spec.argv, (
                f"launcher {spec.id} must splice the wrapped agent's argv, "
                "otherwise it drops every managed flag"
            )


@pytest.mark.parametrize("field", ["id", "label", "kind"])
def test_shipped_catalogue_rows_are_identifiable(field):
    for spec in load_catalogue():
        assert getattr(spec, field)
