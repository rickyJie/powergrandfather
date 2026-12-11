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

Detection resolves each known binary on PATH and in common user installation
directories. Scanning arbitrary executables tells you nothing about how to
launch one, what to label it, or what it cannot do — that metadata still comes
from the catalogue. `discover_unlisted()` covers the other direction
(something is installed that the list has never heard of) and is deliberately
narrow.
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

from csm.runtime import ControlKind, EventKind, RuntimeProfile, SessionFeature

log = logging.getLogger(__name__)

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_clis.yaml"

# User-scoped installers frequently do not edit the environment inherited by
# a long-running backend.  These are deliberately narrower than a recursive
# home-directory scan: known global user bins plus the conventional
# ``~/.<cli>/bin`` / ``~/.local/share/<cli>/bin`` locations derived from the
# catalogue id and binary names.
_COMMON_USER_BIN_DIRS = (
    "~/.local/bin",
    "~/bin",
    "~/.cargo/bin",
    "~/.bun/bin",
    "~/.local/share/pnpm",
    "~/.npm-global/bin",
)
_COMMON_USER_BIN_GLOBS = (
    "~/.nvm/versions/node/*/bin",
)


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
    profiles: tuple[RuntimeProfile, ...] = ()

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


def _parse_profiles(cli_id: str, value: Any) -> tuple[RuntimeProfile, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        log.warning("ignoring non-list runtime profiles for %s", cli_id)
        return ()

    profiles: list[RuntimeProfile] = []
    seen: set[str] = set()
    has_recommended = False
    for row in value:
        try:
            if not isinstance(row, dict):
                raise ValueError("profile must be a mapping")
            profile = RuntimeProfile(
                schema_version=int(row.get("schema_version", 1)),
                id=str(row["id"]).strip(),
                label=str(row.get("label") or row["id"]).strip(),
                control=ControlKind(str(row["control"])),
                events=EventKind(str(row["events"])),
                command=_as_tuple(row.get("command")),
                features=frozenset(
                    SessionFeature(str(feature))
                    for feature in (row.get("features") or [])
                ),
                recommended=bool(row.get("recommended", False)),
            )
            if profile.id in seen:
                raise ValueError(f"duplicate profile id: {profile.id}")
            if profile.recommended and has_recommended:
                raise ValueError("only one profile may be recommended")
        except (KeyError, TypeError, ValueError):
            log.warning(
                "skipping malformed runtime profile for %s: %r",
                cli_id,
                row,
                exc_info=True,
            )
            continue
        seen.add(profile.id)
        has_recommended = has_recommended or profile.recommended
        profiles.append(profile)
    return tuple(profiles)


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
            profiles=_parse_profiles(cid, row.get("profiles")),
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
    shell started it, so this also checks conventional user install locations
    such as ``~/.<cli>/bin``. Pinning the path found at detection prevents a
    later spawn from depending on a different process environment.
    """
    for candidate in spec.bins:
        found = shutil.which(candidate)
        if found:
            return os.path.abspath(found)
        # A candidate containing a path is already fully specified; joining
        # it onto user bin directories would manufacture invalid locations.
        if Path(candidate).name != candidate:
            continue
        for directory in _binary_search_dirs(spec):
            path = directory / candidate
            try:
                if path.is_file() and os.access(path, os.X_OK):
                    return os.path.abspath(path)
            except OSError:
                continue
    return None


def _expand_dirs(
    directories: tuple[str, ...],
    globs: tuple[str, ...] = (),
) -> list[Path]:
    from glob import glob

    raw_paths = [os.path.expanduser(raw) for raw in directories]
    for pattern in globs:
        raw_paths.extend(glob(os.path.expanduser(pattern)))
    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_paths:
        path = Path(raw)
        key = str(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _binary_search_dirs(spec: CliSpec) -> list[Path]:
    scoped_names = {spec.id}
    scoped_names.update(
        candidate for candidate in spec.bins
        if Path(candidate).name == candidate
    )
    scoped = tuple(
        path
        for name in sorted(scoped_names)
        for path in (f"~/.{name}/bin", f"~/.local/share/{name}/bin")
    )
    return _expand_dirs(
        _COMMON_USER_BIN_DIRS + scoped,
        _COMMON_USER_BIN_GLOBS,
    )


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

_DISCOVERY_DIRS = _COMMON_USER_BIN_DIRS
_DISCOVERY_GLOBS = _COMMON_USER_BIN_GLOBS + (
    # Discovery only reports candidates for user confirmation, so it can scan
    # self-installer directories more broadly than automatic resolution.
    "~/.*/bin",
)
# Things that live in those directories and are definitely not agent CLIs.
_DISCOVERY_DENY = frozenset({
    "node", "npm", "npx", "yarn", "pnpm", "corepack", "pip", "pip3",
    "python", "python3", "uv", "uvx", "ruff", "black", "mypy", "pytest",
})


def _discovery_dirs() -> list[Path]:
    return [
        path for path in _expand_dirs(_DISCOVERY_DIRS, _DISCOVERY_GLOBS)
        if path.is_dir()
    ]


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
