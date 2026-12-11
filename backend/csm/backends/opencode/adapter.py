"""OpenCode's native TUI, with an explicitly allocated conversation identity."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import socket
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from csm.backends.base import AdapterArgvResult, Capability, InfoBlock
from csm.backends.generic_pty.adapter import GenericPtyAdapter
from csm.backends.opencode.events import OpenCodeEvents
from csm.backends.opencode.identity import ROUTE_GRACE_MS, observer_env


class OpenCodeAdapter(GenericPtyAdapter):
    capabilities = GenericPtyAdapter.capabilities | {Capability.RESUME_SESSION, Capability.EVENTS}

    def _event_store(self):
        if not hasattr(self, "_events"):
            self._events = OpenCodeEvents()
        return self._events

    def scan_events(self):
        return self._event_store().scan()

    def scan_managed_events(self, owners):
        from datetime import UTC, datetime

        from csm.backends.opencode.state import OpenCodeState
        from csm.core.events import Event, EventType

        batch = self.scan_events()
        if not hasattr(self, "_state_reader"):
            self._state_reader = OpenCodeState(self._event_store().path)
        states = self._state_reader.scan(owners)
        original = {owner["id"]: owner["native"] for owner in owners}
        current = {state["id"]: state for state in states}
        by_native = {}
        for state in states:
            by_native.setdefault(state["native"], []).append(state)
        # Drop delayed events from a conversation this process has left.
        obsolete = {owner["native"] for owner in owners
                    if owner["id"] in current and current[owner["id"]]["native"] != owner["native"]} - by_native.keys()
        events = []
        for event in batch:
            matches = by_native.get(event.session_id, [])
            if event.session_id in obsolete or len(matches) > 1:
                continue
            if matches:
                selected_at = matches[0].get("selected_at")
                if selected_at and event.ts.timestamp() * 1000 < selected_at - ROUTE_GRACE_MS:
                    continue  # Reopening history must not notify past replies.
                event.payload["_opencode_owner"] = matches[0]
            events.append(event)
        for state in states:
            if len(by_native[state["native"]]) > 1 and original[state["id"]] != state["native"]:
                continue  # Concurrent selection cannot claim an ambiguous owner.
            events.append(Event(
                type=EventType.SESSION_TOOL_PROGRESS, ts=datetime.now(UTC),
                session_id=state["native"], project_path=state["cwd"],
                payload={"agent": "opencode", "native_store": True, "opencode_state": state},
            ))
        return events

    def snapshot(self):
        return self._event_store().snapshot()

    def restore(self, snap):
        self._event_store().restore(snap)

    def flags_schema(self):
        return [InfoBlock(kind="info", text="OpenCode runs in its native terminal. "
                          "Resume continues the same OpenCode conversation.")]

    def frame_pty_input_sequence(self, text: str) -> list[bytes]:
        """Prose as a bracketed paste + a separate submit CR.

        The TUI enables bracketed paste mode (observed `\\x1b[?2004h` on its
        PTY), so a paste keeps embedded newlines as composer line breaks
        instead of submitting at the first one. A raw burst would work for
        single-line text (verified), but the composer is a multi-line target —
        mobile's textarea sends Shift+Enter newlines — and only the paste
        framing is correct for those. The CR rides its own write so the submit
        is never glued to the payload.
        """
        paste = b"\x1b[200~" + text.encode("utf-8", errors="replace") + b"\x1b[201~"
        return [paste, b"\r"]

    def build_argv(self, base_argv, cwd, *, session_id=None, initial_prompt=None,
                   extra_args=None, resume_from=None, spawn_env=None, managed_session_id=None):
        binary = self._resolved_binary() or self.spec.bins[0]
        if base_argv and base_argv[0] not in (*self.spec.bins, binary):
            return AdapterArgvResult(argv=list(base_argv))
        argv = list(base_argv) if base_argv else [binary]
        argv[0] = binary
        if extra_args:
            argv.extend(extra_args)
        # A user-selected native session must also become the CSM identity.
        explicit = None
        for index, arg in enumerate(argv[1:], 1):
            if arg in {"-s", "--session"}:
                if index + 1 == len(argv):
                    raise ValueError("--session requires an OpenCode native session ID")
                explicit = argv[index + 1]
            elif arg.startswith("--session="):
                explicit = arg.split("=", 1)[1]
        if any(arg in {"-c", "--continue", "--fork"} for arg in argv[1:]):
            raise ValueError("Use an explicit --session ID; --continue/--fork cannot safely bind a CSM session")
        if resume_from and explicit and explicit != resume_from:
            raise ValueError("OpenCode resume ID conflicts with --session")
        native_id = resume_from or explicit or session_id
        if native_id and not re.fullmatch(r"ses_[A-Za-z0-9]+", native_id):
            raise ValueError("Invalid OpenCode native session ID")
        native_id = self._prepare_session(cwd, spawn_env, native_id)
        if not explicit:
            argv.extend(["--session", native_id])
        env = observer_env(self._event_store().path, managed_session_id, spawn_env) if managed_session_id else {}
        return AdapterArgvResult(argv=argv, session_id=native_id, env=env)

    def _prepare_session(self, cwd: str, spawn_env: dict[str, str] | None = None,
                         native_id: str | None = None) -> str:
        """Create via the supported local API, never guess by cwd or latest ID.

        The short-lived helper makes no model request. A private random password
        ensures a port race cannot bind us to an unrelated server. The TUI then
        opens the returned persistent identity in its own process.
        """
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = secrets.token_urlsafe(32)
        env = {**(spawn_env if spawn_env is not None else os.environ), "OPENCODE_SERVER_PASSWORD": password,
               "OPENCODE_SERVER_USERNAME": "opencode"}
        process = subprocess.Popen(
            [self._resolved_binary() or self.spec.bins[0], "serve", "--hostname",
             "127.0.0.1", "--port", str(port)], cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        opener = build_opener(ProxyHandler({}))
        headers = {"Authorization": "Basic " + base64.b64encode(
            f"opencode:{password}".encode()).decode(), "Content-Type": "application/json",
                   "Accept": "application/json"}
        root = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 10
            api_version = None
            while True:
                if process.poll() is not None:
                    raise RuntimeError("OpenCode session helper exited before becoming ready")
                # 2.x serves the SPA (HTTP 200 HTML) at removed 1.x paths.
                # Negotiate using a read-only request, before creating anything.
                for version, health_path in ((2, "/api/info"), (1, "/global/health")):
                    try:
                        with opener.open(Request(root + health_path, headers=headers), timeout=1) as response:
                            if "application/json" not in response.headers.get("Content-Type", ""):
                                continue
                            info = json.load(response)
                        if not isinstance(info, dict):
                            continue
                        ready = (info.get("healthy") is True if version == 1 else
                                 info.get("pid") == process.pid and
                                 str(info.get("version", "")).startswith("2."))
                        if ready:
                            api_version = version
                            break
                    except (URLError, TimeoutError, ValueError):
                        continue
                if api_version is not None:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("OpenCode session helper did not expose a supported 1.x/2.x API")
                time.sleep(0.1)
            # Do not retry POST: a lost reply must not create another conversation.
            path = ("/api/session" if api_version == 2 else "/session")
            path += f"/{native_id}" if native_id else ""
            body = {"location": {"directory": cwd}} if api_version == 2 else {}
            query = "" if api_version == 2 else "?" + urlencode({"directory": cwd})
            request = Request(root + path + query,
                              data=None if native_id else json.dumps(body).encode(), headers=headers,
                              method="GET" if native_id else "POST")
            try:
                with opener.open(request, timeout=5) as response:
                    if "application/json" not in response.headers.get("Content-Type", ""):
                        raise RuntimeError("OpenCode session API returned a non-JSON response; CLI API is incompatible")
                    result = json.load(response)
            except HTTPError as exc:
                if native_id and exc.code == 404:
                    raise FileNotFoundError(f"OpenCode native history not found: {native_id}") from exc
                raise ValueError(f"OpenCode session API returned HTTP {exc.code}") from exc
            if api_version == 2 and isinstance(result, dict):
                result = result.get("data")
            if not isinstance(result, dict):
                raise RuntimeError("OpenCode session API returned an invalid session response")
            returned_id = result.get("id")
            if not isinstance(returned_id, str) or not re.fullmatch(r"ses_[A-Za-z0-9]+", returned_id):
                raise RuntimeError("OpenCode returned an invalid native session ID")
            if native_id and returned_id != native_id:
                raise RuntimeError("OpenCode returned a different conversation on resume")
            directory = (result.get("location") or {}).get("directory") if api_version == 2 else result.get("directory")
            if not isinstance(directory, str) or os.path.realpath(directory) != os.path.realpath(cwd):
                raise ValueError("OpenCode session belongs to another working directory")
            return returned_id
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
