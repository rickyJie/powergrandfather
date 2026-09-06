"""Generic WebSocket fan-out — an in-memory set of attached clients.

Extracted from `InAppSink`, which was already exactly this and nothing more.
There are now two fan-outs (notifications and session rows) and there is no
reason for the second one to re-implement the dead-client handling the first
one had already got right.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

log = logging.getLogger(__name__)

# Per-client send timeout. A wedged TCP client (network drop mid-send,
# receiver deadlocked) would otherwise stall the whole fan-out loop
# behind `await ws.send_text(...)`. 2s is generous for a healthy
# LAN client but short enough that a dead one is dropped promptly.
_SEND_TIMEOUT_SEC = 2.0


class WsFanout:
    """Holds attached `WebSocket` objects and writes one payload to all of them.

    `send()` serialises once and writes to every client. Failing clients —
    either raising or exceeding `_SEND_TIMEOUT_SEC` — are dropped from the set
    so the next fan-out doesn't retry them.
    """

    def __init__(self, label: str = "ws fanout") -> None:
        self._clients: set[Any] = set()
        self._label = label

    async def attach(self, ws: Any) -> None:
        await ws.accept()
        self._clients.add(ws)

    def detach(self, ws: Any) -> None:
        self._clients.discard(ws)

    async def send(self, payload: dict[str, Any]) -> int:
        """Send `payload` to every attached client; return the reach count."""
        if not self._clients:
            return 0
        text = json.dumps(payload, default=str)
        dead: list[Any] = []
        sent = 0
        for ws in list(self._clients):
            try:
                await asyncio.wait_for(ws.send_text(text), timeout=_SEND_TIMEOUT_SEC)
                sent += 1
            except TimeoutError:
                log.warning(
                    "%s: dropping ws client after %ss send timeout",
                    self._label,
                    _SEND_TIMEOUT_SEC,
                )
                dead.append(ws)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)
        return sent

    @property
    def client_count(self) -> int:
        return len(self._clients)
