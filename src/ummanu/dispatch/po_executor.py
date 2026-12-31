"""Who executes PO cards, the built-in PO service or an external client, decided once by `po_channel`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ummanu.board.production_rights import CARD_INPUT, OWNER_ANSWER_INPUT
from ummanu.dispatch.state import PoSubmission
from ummanu.po.client import PoServiceError
from ummanu.po.store import SessionClosed, SessionNotFound

EXTERNAL = "external"
#: The tick outcome of a card left for the external client.
PO_WAITING_CLIENT = "po-card-waiting-client"


class SuccessorWithheld(PoServiceError):
    """The addressed PO session is not open, and external execution opens none in its place."""


class ExternalPoChannel:
    """The PO service's channel while an external client executes the cards the service never took."""

    def __init__(self, service: Any) -> None:
        self.service = service

    def submit(
        self, *, session_id: str, text: str, request_id: str, source: str, card: dict[str, Any]
    ) -> dict[str, Any]:
        """Submit one input; a result for a closed or missing session is withheld, not succeeded."""
        try:
            return self.service.submit(
                session_id=session_id, text=text, request_id=request_id, source=source, card=card
            )
        except (SessionClosed, SessionNotFound) as exc:
            if card["input"] in (CARD_INPUT, OWNER_ANSWER_INPUT):
                raise
            raise SuccessorWithheld(f"{exc}; po.executor is external, so no successor is opened") from exc

    def __getattr__(self, name: str) -> Any:
        return getattr(self.service, name)


def po_channel(instance: Mapping[str, Any] | None, service: Any) -> Any:
    """The channel the schema-validated `po.executor` selects; absent means `service` itself."""
    section = (instance or {}).get("po", {})
    return ExternalPoChannel(service) if section.get("executor") == EXTERNAL else service


def awaits_client(channel: Any, submission: PoSubmission) -> bool:
    """Whether the card is the external client's: the PO service never took an input of it."""
    if not isinstance(channel, ExternalPoChannel) or submission.submitted:
        return False
    # A rebuilt record does not know. The queue is read first because an input leaves it for a turn.
    request_id = submission.submit_request_id
    return channel.queued(request_id) is None and channel.request(request_id) is None


def wrap_service(channel: Any, wrap: Callable[[Any], Any]) -> Any:
    """`channel` with its service side wrapped, keeping who executes PO cards."""
    if isinstance(channel, ExternalPoChannel):
        return ExternalPoChannel(wrap(channel.service))
    return wrap(channel)


__all__ = [
    "EXTERNAL",
    "PO_WAITING_CLIENT",
    "ExternalPoChannel",
    "SuccessorWithheld",
    "awaits_client",
    "po_channel",
    "wrap_service",
]
