"""The probe reopens the non-essential-traffic gate, and must reopen it NARROWLY.

`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` is an umbrella. The probe blanks it
because `/usage` will not fetch plan limits otherwise — but blanking it also
re-enables the autoupdater inside a process that lives ~30s and dies by
`terminate(force=True)`. The release is a ~310 MiB native binary, so every
probe started a download it could never finish: 2.29 GiB in one day, 72% of
all egress, zero installs (measured 2026-09-07).
"""
from __future__ import annotations

import json
import os

from csm.modules.token.usage_polling import (
    NONESSENTIAL_SIBLING_FLAGS,
    TRAFFIC_FLAG,
    _with_traffic_override,
)


def test_autoupdater_is_off_in_the_spawn_env(tmp_path):
    _, env = _with_traffic_override('claude --dangerously-skip-permissions', str(tmp_path))
    assert env['DISABLE_AUTOUPDATER'] == '1'


def test_the_umbrella_flag_is_stripped_from_the_spawn_env(tmp_path, monkeypatch):
    monkeypatch.setenv(TRAFFIC_FLAG, '1')
    _, env = _with_traffic_override('claude', str(tmp_path))
    assert TRAFFIC_FLAG not in env


def test_the_settings_file_reopens_only_the_usage_fetch(tmp_path):
    cmd, _ = _with_traffic_override('claude', str(tmp_path))
    override = json.loads((tmp_path / '_probe_settings.json').read_text())['env']
    # Empty string, not "0": the CLI treats any non-empty value as truthy.
    assert override[TRAFFIC_FLAG] == ''
    for flag in NONESSENTIAL_SIBLING_FLAGS:
        assert override[flag] == '1', f'{flag} came back on with the umbrella'
    assert cmd.endswith(f'--settings {tmp_path / "_probe_settings.json"}')


def test_the_rest_of_the_environment_survives(tmp_path, monkeypatch):
    """Deep-merge intent: the user's proxy / auth / PATH must reach the probe."""
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.internal:8080')
    _, env = _with_traffic_override('claude', str(tmp_path))
    assert env['HTTPS_PROXY'] == 'http://proxy.internal:8080'
    assert env['PATH'] == os.environ['PATH']


def test_a_substituted_binary_gets_no_settings_flag(tmp_path):
    """Tests swap in `bash -i` for the real CLI; `--settings` would break it.

    The env hardening still applies — it is the copy we fully control, and the
    updater reads env before it reads any settings file.
    """
    cmd, env = _with_traffic_override('bash -i', str(tmp_path))
    assert cmd == 'bash -i'
    assert not (tmp_path / '_probe_settings.json').exists()
    assert env['DISABLE_AUTOUPDATER'] == '1'


def test_an_unwritable_probe_dir_degrades_instead_of_raising(tmp_path):
    """Losing the settings file costs the quota numbers, not the probe."""
    cmd, env = _with_traffic_override('claude', str(tmp_path / 'does-not-exist'))
    assert cmd == 'claude'
    assert env['DISABLE_AUTOUPDATER'] == '1'
