"""Pi's native terminal, exact Resume and process-scoped event observer."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from uuid import UUID, uuid4

from csm.backends.base import AdapterArgvResult, Capability, InfoBlock
from csm.backends.generic_pty.adapter import GenericPtyAdapter
from csm.backends.pi.events import PiEvents


def pi_home(env=None):
    env = os.environ if env is None else env
    return Path(env.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent")).expanduser()


class PiAdapter(GenericPtyAdapter):
    capabilities = GenericPtyAdapter.capabilities | {Capability.RESUME_SESSION, Capability.EVENTS}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._root = pi_home() / "csm-events"
        self._events = PiEvents(self._root)

    def home_dir(self):
        return pi_home()

    def flags_schema(self):
        return [InfoBlock(kind="info", text="Pi runs in its native terminal with Resume and execution status updates.")]

    @staticmethod
    def _validate_id(native):
        try:
            if str(UUID(native)) != native:
                raise ValueError()
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Pi requires a complete canonical session UUID") from exc

    def _history(self, root, native, cwd):
        PiAdapter._validate_id(native)
        matches = {p.resolve() for p in root.glob(f"*_{native}.jsonl")}
        matches.update(self._events.history_paths(native))
        if len(matches) != 1:
            raise FileNotFoundError(f"Pi history unavailable or ambiguous: {native}")
        path, found = PiAdapter._check_file(matches.pop(), cwd)
        if found != native:
            raise ValueError("Pi history UUID does not match its filename")
        return path

    @staticmethod
    def _check_file(path, cwd):
        path = Path(path).resolve()
        with path.open() as source:
            header = json.loads(source.readline(65536))
        native = header.get("id")
        PiAdapter._validate_id(native)
        if header.get("type") != "session" or os.path.realpath(header.get("cwd", "")) != os.path.realpath(cwd):
            raise ValueError("Pi history belongs to another working directory")
        return path, native

    def build_argv(self, base_argv, cwd, *, session_id=None, initial_prompt=None,
                   extra_args=None, resume_from=None, spawn_env=None, managed_session_id=None):
        binary = self._resolved_binary() or self.spec.bins[0]
        if base_argv and base_argv[0] not in (*self.spec.bins, binary):
            return AdapterArgvResult(argv=list(base_argv))
        argv = list(base_argv) if base_argv else [binary]
        argv[0] = binary
        argv.extend(extra_args or [])
        values = {}
        for i, arg in enumerate(argv[1:], 1):
            key = arg.split("=", 1)[0]
            if key in {"--continue", "-c", "--resume", "-r", "--fork", "--no-session", "--mode", "--print", "-p", "--"}:
                raise ValueError("Use an exact Pi session in managed terminal mode")
            if key in {"--session", "--session-id", "--session-dir"}:
                value = arg.split("=", 1)[1] if "=" in arg else (argv[i + 1] if i + 1 < len(argv) else "")
                if not value or value.startswith("-") or key in values:
                    raise ValueError(f"Invalid or duplicate Pi {key}")
                values[key] = value
        home = pi_home(spawn_env)
        encoded = "--" + re.sub(r"[/\\:]", "-", os.path.abspath(cwd).lstrip("/\\")) + "--"
        root = Path(values.get("--session-dir", home / "sessions" / encoded)).expanduser()
        if not root.is_absolute():
            root = Path(cwd) / root
        selected = values.get("--session-id")
        if "--session" in values:
            if selected:
                raise ValueError("Pi --session and --session-id conflict")
            value = values["--session"]
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = Path(cwd) / path
            if path.is_file():
                _, selected = self._check_file(path, cwd)
            else:
                self._history(root, value, cwd)
                selected = value
        if resume_from and selected and resume_from != selected:
            raise ValueError("Pi resume ID conflicts with selected session")
        native = resume_from or selected or session_id or str(uuid4())
        self._validate_id(native)
        if resume_from:
            path = self._history(root, native, cwd)
            if not selected:
                argv.extend(["--session", str(path)])
        elif not selected:
            argv.extend(["--session-id", native])
        managed = managed_session_id or str(uuid4())
        self._validate_id(managed)
        self._root.mkdir(parents=True, exist_ok=True)
        if "--run-everything" not in argv:
            argv.append("--run-everything")
        argv.extend(["--extension", str(Path(__file__).with_name("observer.mjs"))])
        return AdapterArgvResult(argv=argv, session_id=native,
                                 env={"CSM_PI_EVENTS_FILE": str(self._root / f"{managed}.jsonl"),
                                      "CSM_PI_SESSION_ID": managed})

    def scan_events(self):
        return []  # process ownership is required before any event is emitted

    def scan_managed_events(self, owners):
        return self._events.scan(owners)

    def snapshot(self):
        return self._events.snapshot()

    def restore(self, snap):
        self._events.restore(snap)

    def artifact_root(self):
        return self._root

    def artifact_glob(self):
        return str(self._root / "*.jsonl")
