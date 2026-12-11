"""Metadata-only identity receipts, independent of open transcript handles."""
import json
import os
import subprocess
import sys
import tomllib

from csm.backends.codex import identity
from csm.backends.codex.adapter import CodexAdapter


def _hook(tmp_path, native='thread-a', **meta):
    rollout = tmp_path / f'{native}.jsonl'
    rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': native, **meta}}) + '\n')
    result = subprocess.run(
        [sys.executable, identity.__file__, str(tmp_path / 'receipts')],
        input=json.dumps({'session_id': native, 'transcript_path': str(rollout),
                          'hook_event_name': 'SessionStart', 'prompt': 'MUST NOT STORE'}),
        text=True, capture_output=True, check=True,
    )
    assert result.stdout.strip() == '{}'
    return rollout


def test_receipt_survives_closed_rollout_and_rejects_pid_reuse(tmp_path, monkeypatch):
    rollout = _hook(tmp_path)
    record = identity.read_identity(tmp_path / 'receipts', os.getpid())
    assert record['thread_id'] == 'thread-a'
    assert record['rollout_path'] == str(rollout)
    assert 'MUST NOT STORE' not in (tmp_path / 'receipts/thread-a.json').read_text()
    monkeypatch.setattr(identity, 'process_stamp', lambda pid: 'different-start-time')
    assert identity.read_identity(tmp_path / 'receipts', os.getpid()) is None


def test_new_thread_wins_and_child_or_partial_receipts_do_not_hide_it(tmp_path):
    _hook(tmp_path, 'old')
    _hook(tmp_path, 'new')
    _hook(tmp_path, 'child', source={'subagent': {'parent_thread_id': 'new'}})
    (tmp_path / 'receipts/partial.json').write_text('{')
    assert identity.read_identity(tmp_path / 'receipts', os.getpid())['thread_id'] == 'new'


def test_receipt_can_precede_session_meta(tmp_path):
    rollout = tmp_path / 'later.jsonl'
    subprocess.run([sys.executable, identity.__file__, str(tmp_path / 'receipts')],
                   input=json.dumps({'session_id': 'later', 'transcript_path': str(rollout),
                                     'hook_event_name': 'SessionStart'}), text=True, capture_output=True, check=True)
    assert identity.read_identity(tmp_path / 'receipts', os.getpid()) is None
    rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'later'}}) + '\n')
    assert identity.read_identity(tmp_path / 'receipts', os.getpid())['thread_id'] == 'later'


def test_managed_spawn_uses_only_scoped_hook_trust(tmp_path, monkeypatch):
    monkeypatch.setenv('CSM_CODEX_HOME', str(tmp_path))
    result = CodexAdapter().build_argv(['codex'], '/tmp', managed_session_id='csm-row', resume_from='old')
    assert '--dangerously-bypass-hook-trust' not in result.argv
    assert (tmp_path / 'csm-identities/csm-row').is_dir()
    overrides = [result.argv[i + 1] for i, arg in enumerate(result.argv[:-1]) if arg == '-c']
    states = next(value for value in overrides if value.startswith('hooks.state='))
    parsed = tomllib.loads(states)['hooks']['state']
    assert len(parsed) == 2
    assert all(key.startswith('/<session-flags>/config.toml:') for key in parsed)
    assert not (tmp_path / 'config.toml').exists()
    assert CodexAdapter().build_argv(['bash', '-i'], '/tmp', managed_session_id='test').argv == ['bash', '-i']
