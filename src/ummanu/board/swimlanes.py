"""The swimlane a Product or Issue row belongs in: the one named after its product."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ummanu.board.legacy_codec import positive_int as _positive_int
from ummanu.kernel.errors import TaskError

if TYPE_CHECKING:
    from ummanu.board.sql_cards import SqlCardClient


def ensure_swimlane(client: SqlCardClient, board_id: int, name: str) -> int:
    """The id of the board's active swimlane called ``name``, created when the board has none.

    The board answers false, not the existing id, for a name it already has, so a refused create is read
    back once: another writer may have added the lane between the two calls.
    """
    wanted = name.strip()
    if not wanted:
        raise TaskError("validation", "a swimlane needs a name", 2)
    identifier = _named_swimlane(client, board_id, wanted)
    if identifier is not None:
        return identifier
    created = _positive_int(client.call("addSwimlane", project_id=board_id, name=wanted))
    if created is not None:
        return created
    identifier = _named_swimlane(client, board_id, wanted)
    if identifier is None:
        raise TaskError("backend_error", f"board store refused the {wanted!r} swimlane", 1)
    return identifier


def _named_swimlane(client: SqlCardClient, board_id: int, name: str) -> int | None:
    lanes = client.call("getActiveSwimlanes", project_id=board_id) or []
    if not isinstance(lanes, list):
        raise TaskError("backend_error", "board store returned invalid swimlanes", 1)
    for lane in lanes:
        if not isinstance(lane, dict) or str(lane.get("name") or "") != name:
            continue
        identifier = _positive_int(lane.get("id"))
        if identifier is not None:
            return identifier
    return None


def product_lane_name(product: str) -> str:
    """The name of the lane a Product or Issue row belongs in: its product id."""
    identifier = str(product).removeprefix("product:").strip()
    if not identifier:
        raise TaskError("validation", "a Product/Issue row needs its product to choose a lane", 2)
    return identifier


def product_swimlane_id(client: SqlCardClient, board_id: int, product: str) -> int:
    """The lane a Product or Issue row belongs in: the one named after its product.

    The board's lanes take no part in the choice, so every writer, retry and restore of one record
    chooses the same lane.
    """
    return ensure_swimlane(client, board_id, product_lane_name(product))
