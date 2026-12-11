from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from csm.adapters.jsonl_tail import JsonlTailer
from csm.backends.base import AdapterArgvResult, Capability, InfoBlock
from csm.backends.cursor_agent.events import derive_events
from csm.backends.generic_pty.adapter import GenericPtyAdapter
from csm.modules.sync.atomic_write import atomic_write_with_hash_guard


def cursor_home(env=None):
    env = os.environ if env is None else env
    if env.get("CURSOR_CONFIG_DIR"):
        return Path(env["CURSOR_CONFIG_DIR"]).expanduser()
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]) / "cursor"
    return Path.home() / ".cursor"


class CursorAgentAdapter(GenericPtyAdapter):
    capabilities = GenericPtyAdapter.capabilities | {Capability.RESUME_SESSION, Capability.EVENTS}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._root = cursor_home() / "csm-events"
        self._tailer = JsonlTailer(self._root)
        # Existing spool history must not become new notifications on attach.
        self._tailer.restore({str(p): {"offset": p.stat().st_size, "mtime": p.stat().st_mtime}
                              for p in self._root.glob("*.jsonl")})

    def artifact_root(self):
        return self._root

    def artifact_glob(self):
        return str(self._root / "*.jsonl")

    def flags_schema(self):
        return [InfoBlock(kind="info", text="Cursor Agent runs in its native terminal with Resume, reply notifications and turn/tool state.")]

    def build_argv(self, base_argv, cwd, *, session_id=None, initial_prompt=None,
                   extra_args=None, resume_from=None, spawn_env=None):
        binary = self._resolved_binary() or self.spec.bins[0]
        if base_argv and base_argv[0] not in (*self.spec.bins, binary):
            return AdapterArgvResult(argv=list(base_argv))
        argv = list(base_argv) if base_argv else [binary]
        argv[0] = binary
        argv.extend(extra_args or [])
        explicit = None
        for i, arg in enumerate(argv[1:], 1):
            if arg == "--resume":
                if i + 1 == len(argv) or argv[i + 1].startswith("-"):
                    raise ValueError("Cursor --resume requires an explicit chat ID")
                explicit = argv[i + 1]
            elif arg.startswith("--resume="):
                explicit = arg.split("=", 1)[1]
        if any(a in {"--continue", "resume", "ls", "--workspace", "-w", "--worktree", "-p", "--print"}
               or a.startswith(("--workspace=", "--worktree=")) for a in argv[1:]):
            raise ValueError("Use an explicit Cursor chat ID and the CSM working directory in terminal mode")
        if resume_from and explicit and resume_from != explicit:
            raise ValueError("Cursor resume ID conflicts with --resume")
        native = resume_from or explicit or session_id
        if native:
            self._validate_id(native)
        env = dict(os.environ if spawn_env is None else spawn_env)
        home = cursor_home(env)
        fresh = native is None
        if native is None:
            process = subprocess.Popen([binary, "create-chat"], cwd=cwd, env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                try:
                    output, _ = process.communicate(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    output = exc.stdout or b""
                    if isinstance(output, bytes):
                        output = output.decode()
                native = output.strip()
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=3)
            self._validate_id(native)
        project = hashlib.md5(os.path.abspath(cwd).encode(), usedforsecurity=False).hexdigest()
        if not fresh and not (home / "chats" / project / native / "store.db").is_file():
            raise FileNotFoundError(f"Cursor native chat not found in this working directory: {native}")
        plugin = self._ensure_hooks(home)
        self._root.mkdir(parents=True, exist_ok=True)
        if not explicit:
            argv.extend(["--resume", native])
        argv.extend(["--plugin-dir", str(plugin)])
        return AdapterArgvResult(argv=argv, session_id=native,
                                 env={"CSM_CURSOR_EVENTS_FILE": str(self._root / f"{native}.jsonl")})

    @staticmethod
    def _validate_id(native):
        try:
            if str(UUID(native)) != native:
                raise ValueError()
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid Cursor native chat ID") from exc

    @staticmethod
    def _ensure_hooks(home):
        # A process-scoped plugin preserves the user's project/global hooks.
        # CLI user-hook lookup is fixed at ~/.cursor, independently of
        # CURSOR_CONFIG_DIR; --plugin-dir also works in isolated deployments.
        plugin = home / "csm-observer"
        path = plugin / "hooks/hooks.json"
        config = {"version": 1, "hooks": {}}
        hooks = config["hooks"]
        command = shlex.join([sys.executable, "-P", str(Path(__file__).with_name("hook.py"))])
        for name in ("sessionStart", "beforeSubmitPrompt", "preToolUse", "postToolUse",
                     "postToolUseFailure", "afterAgentResponse", "stop"):
            entries = hooks.setdefault(name, [])
            item = {"command": f"{command} {name}", "timeout": 3}
            if item not in entries:
                entries.append(item)
        content = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
        if not path.exists() or path.read_bytes() != content:
            atomic_write_with_hash_guard(path, content)
        manifest = plugin / ".cursor-plugin/plugin.json"
        content = b'{"name":"csm-observer","version":"1.0.0","hooks":"./hooks/hooks.json"}\n'
        if not manifest.exists() or manifest.read_bytes() != content:
            atomic_write_with_hash_guard(manifest, content)
        return plugin

    def scan_events(self):
        return [event for record in self._tailer.scan_once() for event in derive_events(record.obj)]

    def snapshot(self):
        return self._tailer.snapshot()

    def restore(self, snap):
        self._tailer.restore(snap)
