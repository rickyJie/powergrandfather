"""Linux process lifetime checks for native CLI observers."""
from __future__ import annotations

import os
from pathlib import Path


def process_ticks(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def process_start(pid: int) -> float | None:
    try:
        ticks = process_ticks(pid)
        if ticks is None:
            return None
        boot = next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return int(boot) + int(ticks) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, StopIteration):
        return None
