"""Read the session route reported by a managed OpenCode terminal."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from csm.utils.process_identity import process_ticks

log = logging.getLogger(__name__)
_INLINE_CONFIG = "OPENCODE_CLI_CONFIG_CONTENT"
# Let the terminal's 200 ms route observer catch up before consuming a new
# SQLite event, including events written in the same frame as a switch.
ROUTE_GRACE_MS = 500
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENTS = re.compile(rf"{_JSON_STRING}|//[^\r\n]*|/\*[\s\S]*?\*/")
_TRAILING_COMMA = re.compile(rf"{_JSON_STRING}|,(?=\s*[}}\]])")


def _config(text: str) -> dict:
    text = _COMMENTS.sub(lambda m: m[0] if m[0].startswith('"') else " ", text)
    text = _TRAILING_COMMA.sub(lambda m: m[0] if m[0].startswith('"') else "", text)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("OpenCode CLI config must be an object")
    return data


def identity_path(database: Path, managed_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9-]+", managed_id):
        raise ValueError("Invalid PGF session ID")
    return database.parent / "csm-identities" / f"{managed_id}.json"


def observer_env(database: Path, managed_id: str, spawn_env: dict | None) -> dict[str, str]:
    env = os.environ if spawn_env is None else spawn_env
    config_path = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode/cli.json"
    try:
        inline = _config(env.get(_INLINE_CONFIG) or "{}")
        if "plugins" in inline:
            plugins = inline["plugins"]
        else:
            try:
                plugins = _config(config_path.read_text()).get("plugins", [])
            except FileNotFoundError:
                plugins = []
            # The inline config can be passed from a different working directory.
            if isinstance(plugins, list):
                resolved = []
                for spec in plugins:
                    package = spec.get("package") if isinstance(spec, dict) else spec
                    if isinstance(package, str) and package.startswith(("./", "../")):
                        package = str((config_path.parent / package).resolve())
                        spec = {**spec, "package": package} if isinstance(spec, dict) else package
                    resolved.append(spec)
                plugins = resolved
        if not isinstance(plugins, list):
            raise ValueError("OpenCode CLI plugins must be an array")
        observer = str(Path(__file__).with_name("observer"))
        inline["plugins"] = [*plugins, observer] if observer not in plugins else plugins
        target = identity_path(database, managed_id)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return {_INLINE_CONFIG: json.dumps(inline), "CSM_OPENCODE_IDENTITY_FILE": str(target),
                "CSM_OPENCODE_SESSION_ID": managed_id}
    except (OSError, ValueError):
        log.warning("OpenCode identity observer could not be configured for %s", managed_id)
        return {}


def read_identity(database: Path, owner: dict) -> tuple[str, int] | None:
    try:
        with identity_path(database, owner["id"]).open("rb") as source:
            record = json.loads(source.read(4096))
        if not isinstance(record, dict) or record.get("managed") != owner["id"] or record.get("pid") != owner["pid"]:
            return None
        ticks = process_ticks(owner["pid"])
        native, selected_at = record.get("native"), record.get("selected_at")
        if (ticks is None or record.get("start_ticks") != ticks
                or not isinstance(native, str) or not re.fullmatch(r"ses_[A-Za-z0-9]+", native)
                or type(selected_at) is not int or selected_at < (owner["started"] - 2) * 1000):
            return None
        return native, selected_at
    except (OSError, ValueError):
        return None
