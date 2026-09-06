"""In-app notification sink — fan-out push to attached WebSocket clients."""
from __future__ import annotations

from typing import Any

from csm.adapters.ws_fanout import WsFanout


class InAppSink(WsFanout):
    """WebSocket fan-out for in-app notification push.

    Holds an in-memory set of attached `WebSocket` objects. The
    `/api/notifications/ws` endpoint calls `attach(ws)` on accept and
    `detach(ws)` on disconnect.

    `send(notification_dict)` broadcasts the RAW FLAT notification object —
    not an enveloped `{type, item}` message. Clients discriminate on the
    notification's own fields. Session-row pushes deliberately live on a
    separate socket (`/api/sessions/events`) rather than being folded in here
    behind a new envelope: this wire format already has consumers.
    """

    def __init__(self) -> None:
        super().__init__(label="inapp sink")

    async def send(self, notification: dict[str, Any]) -> int:
        return await super().send(notification)
