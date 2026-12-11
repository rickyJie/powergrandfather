"""Process-scoped Codex identity receipts; also runs as a standalone hook.

Only metadata is retained. No HTTP request, prompt text, or permission response.
Hook trust is scoped to our session-flags entries, never a global bypass.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path


def process_stamp(pid: int) -> str:
    # Field 22, after the parenthesized comm (which may contain spaces).
    return (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]


def identity_args(target: Path) -> list[str]:
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), str(target)])
    handler = {'type': 'command', 'command': command, 'timeout': 5, 'async': False}
    args = []
    states = []
    # Keep these synchronous: the receipt must precede the next live turn.
    for event, label in [('SessionStart', 'session_start'), ('UserPromptSubmit', 'user_prompt_submit')]:
        definition = '[{hooks=[{type="command",command=' + json.dumps(command) + ',timeout=5,async=false}]}]'
        normalized = {'event_name': label, 'hooks': [handler]}
        digest = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        key = f'/<session-flags>/config.toml:{label}:0:0'
        args.extend(['-c', f'hooks.{event}={definition}'])
        states.append(f'{json.dumps(key)}={{trusted_hash="sha256:{digest}"}}')
    args.extend(['-c', 'hooks.state={' + ','.join(states) + '}'])
    return args


def record_identity(target: Path, body: dict) -> None:
    native = body.get('session_id')
    transcript = body.get('transcript_path')
    if not isinstance(native, str) or not re.fullmatch(r'[a-zA-Z0-9-]{1,80}', native) or not isinstance(transcript, str):
        return
    if body.get('hook_event_name') not in {'SessionStart', 'UserPromptSubmit'}:
        return
    # Store each thread separately: SessionStart may precede session_meta,
    # and inherited subagent hooks must not overwrite the parent's receipt.
    target = target / f'{native}.json'
    ancestors = {}
    pid = os.getppid()
    for _ in range(32):
        if pid <= 1:
            break
        try:
            ancestors[str(pid)] = process_stamp(pid)
            status = (Path('/proc') / str(pid) / 'status').read_text()
            pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith('PPid:')))
        except (OSError, ValueError, StopIteration):
            break
    receipt = {'thread_id': native, 'rollout_path': transcript, 'ancestors': ancestors,
               'observed_at': time.time()}
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix='.identity-')
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(receipt, output)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_identity(target: Path, pid: int | None) -> dict | None:
    if not pid:
        return None
    try:
        stamp = process_stamp(pid)
        paths = sorted(target.glob('*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths[:128]:
            try:
                with path.open() as source:
                    receipt = json.loads(source.read(8192))
                if receipt.get('ancestors', {}).get(str(pid)) != stamp:
                    continue
                with open(receipt['rollout_path']) as source:
                    record = json.loads(source.readline(65536))
                meta = record.get('payload', {})
                origin = meta.get('source')
                if meta.get('thread_source') == 'subagent' or origin == 'subagent' or isinstance(origin, dict) and 'subagent' in origin:
                    continue
                if record.get('type') == 'session_meta' and meta.get('id', meta.get('session_id')) == receipt.get('thread_id'):
                    return receipt
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                continue  # A pending first flush or malformed receipt is not an identity.
        return None
    except (OSError, ValueError, TypeError, AttributeError, IndexError):
        return None


if __name__ == '__main__':
    try:
        record_identity(Path(sys.argv[1]), json.load(sys.stdin))
    except Exception:
        pass  # An observer must not prevent the CLI from accepting a prompt.
    print('{}')
