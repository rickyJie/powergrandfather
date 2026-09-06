"""Agent-CLI catalogue — the session module's list of spawnable CLIs.

Reads `csm/data/agent_clis.yaml` and turns it into specs the registry can
instantiate. Two kinds live in there and they are genuinely different things:

  external — replaces the agent. Pure PTY: no transcript, so no message
             stream, no resume, no usage. Becomes a `GenericPtyAdapter` in
             the registry with an EMPTY capability set, which is what keeps
             it out of the `scan_events()` fan-out.
  launcher — wraps a core agent (claude / codex), keeping every capability.
             NOT an adapter: an adapter would have to restate the wrapped
             agent's whole artifact story. It is an `argv -> argv` decorator
             applied after the real adapter has built its managed argv.

Detection is `which(bin)` against this list rather than a scan of PATH.
Scanning PATH finds thousands of binaries and tells you nothing about how to
launch one, what to label it, or what it cannot do — that metadata only comes
from a list. `discover_unlisted()` covers the other direction (something is
installed that the list has never heard of) and is deliberately narrow.
"""
from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_clis.yaml"


@dataclass(frozen=True)
class CliSpec:
    """One catalogue row, normalised."""

    id: str
    label: str
    kind: str  # "external" | "launcher"
    bins: tuple[str, ...]
    argv: tuple[str, ...]
    vendor: str | None = None
    homepage: str | None = None
    install: dict[str, str] = field(default_factory=dict)
    detect_paths: tuple[str, ...] = ()
    caveat: str | None = None
    confidence: str = "medium"
    wraps: frozenset[str] = frozenset()

    @property
    def is_launcher(self) -> bool:
        return self.kind == "launcher"


@dataclass(frozen=True)
class DetectedCli:
    """A spec plus what the local machine says about it."""

    spec: CliSpec
    path: str | None  # resolved absolute path, or None when not installed
    evidence: tuple[str, ...] = ()  # config-dir traces found even without a binary

    @property
    def installed(self) -> bool:
        return self.path is not None


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in value)


def _parse_row(row: dict[str, Any]) -> CliSpec | None:
    try:
        cid = str(row["id"]).strip()
        kind = str(row.get("kind", "external")).strip()
        bins = _as_tuple(row.get("bin")) or (cid,)
        if not cid or kind not in {"external", "launcher"}:
            raise ValueError(f"bad id/kind: {cid!r}/{kind!r}")
        return CliSpec(
            id=cid,
            label=str(row.get("label") or cid),
            kind=kind,
            bins=bins,
            argv=_as_tuple(row.get("argv")) or ("{bin}",),
            vendor=row.get("vendor"),
            homepage=row.get("homepage"),
            install=dict(row.get("install") or {}),
            detect_paths=_as_tuple((row.get("detect") or {}).get("paths")),
            caveat=row.get("caveat"),
            confidence=str(row.get("confidence") or "medium"),
            wraps=frozenset(_as_tuple(row.get("wraps"))),
        )
    except Exception:
        # One malformed row must not take the whole catalogue down — the file
        # is hand-edited by design, and a typo in a row nobody has installed
        # should not stop the New Session dialog from opening.
        log.warning("skipping malformed agent_clis.yaml row: %r", row, exc_info=True)
        return None


@lru_cache(maxsize=4)
def load_catalogue(path: str | None = None) -> tuple[CliSpec, ...]:
    """Parse the YAML. Cached — the file does not change while we run.

    A missing or unreadable file yields an empty catalogue rather than an
    exception: the core agents live in the registry and must keep working
    even if this optional extra is broken.
    """
    target = Path(path) if path else CATALOGUE_PATH
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        log.info("no agent CLI catalogue at %s", target)
        return ()
    except Exception:
        log.warning("agent CLI catalogue at %s is unreadable", target, exc_info=True)
        return ()

    seen: set[str] = set()
    out: list[CliSpec] = []
    for row in raw.get("clis") or []:
        if not isinstance(row, dict):
            continue
        spec = _parse_row(row)
        if spec is None or spec.id in seen:
            continue
        seen.add(spec.id)
        out.append(spec)
    return tuple(out)


def resolve_binary(spec: CliSpec) -> str | None:
    """Absolute path of the first candidate binary that exists, else None.

    Resolved to an ABSOLUTE path on purpose. uvicorn's PATH depends on which
    shell started it, so a name that resolves during detection can fail at
    spawn time under nohup/systemd; pinning the path found at detection turns
    that class of failure into "not installed" instead of a PTY that dies
    immediately with no explanation.
    """
    for candidate in spec.bins:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _evidence_for(spec: CliSpec) -> tuple[str, ...]:
    hits: list[str] = []
    for raw in spec.detect_paths:
        p = Path(os.path.expanduser(raw))
        try:
            if p.exists():
                hits.append(str(p))
        except OSError:
            continue
    return tuple(hits)


def detect(spec: CliSpec) -> DetectedCli:
    return DetectedCli(spec=spec, path=resolve_binary(spec), evidence=_evidence_for(spec))


def detect_all(specs: tuple[CliSpec, ...] | None = None) -> list[DetectedCli]:
    return [detect(s) for s in (specs if specs is not None else load_catalogue())]


def build_spawn_argv(spec: CliSpec, binary: str, *, agent_argv: list[str] | None = None) -> list[str]:
    """Expand a spec's argv template.

    `{bin}` is the resolved binary. `{agent_argv}` (launchers only) splices in
    the wrapped adapter's already-built managed argv — that is the whole point
    of modelling launchers as decorators: the wrapped adapter still injects its
    own sandbox / permission / reasoning flags, and the launcher only prefixes.
    """
    out: list[str] = []
    for token in spec.argv:
        if token == "{agent_argv}":
            out.extend(agent_argv or [])
        elif token == "{bin}":
            out.append(binary)
        else:
            out.append(token.replace("{bin}", binary))
    return out


# ---------------------------------------------------------------------------
# Narrow discovery — the other direction
# ---------------------------------------------------------------------------
#
# The catalogue cannot know about a CLI released after it was written, and a
# stale list fails SILENTLY (you cannot see what is missing). This scans the
# few directories agent CLIs actually install into — not all of PATH — and
# reports names the catalogue has never heard of. Results are candidates for
# the user to confirm, never auto-enabled: the heuristic has no way to tell an
# agent CLI from any other binary that happens to live there.

_DISCOVERY_DIRS = (
    "~/.local/bin",
    "~/bin",
)
_DISCOVERY_GLOBS = (
    "~/.nvm/versions/node/*/bin",
    "~/.npm-global/bin",
)
# Things that live in those directories and are definitely not agent CLIs.
_DISCOVERY_DENY = frozenset({
    "node", "npm", "npx", "yarn", "pnpm", "corepack", "pip", "pip3",
    "python", "python3", "uv", "uvx", "ruff", "black", "mypy", "pytest",
})


def _discovery_dirs() -> list[Path]:
    from glob import glob

    out = [Path(os.path.expanduser(raw)) for raw in _DISCOVERY_DIRS]
    for pattern in _DISCOVERY_GLOBS:
        out.extend(Path(p) for p in glob(os.path.expanduser(pattern)))
    return [p for p in out if p.is_dir()]


def discover_unlisted(known_bins: set[str] | None = None) -> list[str]:
    """Executable names in agent-CLI install dirs that the catalogue lacks.

    Deliberately returns bare names, not specs: all this can honestly claim is
    "something executable with this name exists here". Turning one into a
    usable entry needs a label and an argv template, which only a human has.
    """
    if known_bins is None:
        known_bins = {b for spec in load_catalogue() for b in spec.bins}
    found: set[str] = set()
    for d in _discovery_dirs():
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in known_bins or name in _DISCOVERY_DENY or name.startswith("."):
                continue
            try:
                if entry.is_file() and os.access(entry, os.X_OK):
                    found.add(name)
            except OSError:
                continue
    return sorted(found)


__all__ = [
    "CATALOGUE_PATH",
    "CliSpec",
    "DetectedCli",
    "build_spawn_argv",
    "detect",
    "detect_all",
    "discover_unlisted",
    "load_catalogue",
    "resolve_binary",
]
