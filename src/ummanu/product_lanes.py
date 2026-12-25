"""Bring existing Product and Issue rows into the lane of their product.

:func:`ummanu.board.swimlanes.product_swimlane_id` places every write, but older rows and rows restored
from a checkpoint can sit in another lane. This reads the board, reports what is out of place and moves
only that, so a second run is a no-op. Lane names and lanes come from ``product_lane_name`` and
``product_swimlane_id``, the writers' own rule.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ummanu.board.legacy_codec import nonnegative_int as _nonnegative_int, positive_int as _positive_int
from ummanu.board.swimlanes import product_lane_name, product_swimlane_id
from ummanu.board.task_protocol.rows import all_project_cards
from ummanu.kernel.errors import TaskError
from ummanu.product_issues import (
    ISSUE_TYPE,
    META_ISSUE_PRODUCT,
    META_PRODUCT_ID,
    META_RECORD_TYPE,
    PRODUCT_TYPE,
)

if TYPE_CHECKING:
    from ummanu.board.sql_cards import SqlCardClient


def _active_lanes(client: SqlCardClient, board_id: int) -> dict[int, str]:
    lanes = client.call("getActiveSwimlanes", project_id=board_id) or []
    if not isinstance(lanes, list):
        raise TaskError("backend_error", "board store returned invalid swimlanes", 1)
    result: dict[int, str] = {}
    for lane in lanes:
        identifier = _positive_int(lane.get("id")) if isinstance(lane, dict) else None
        if identifier is not None:
            result[identifier] = str(lane.get("name") or "")
    return result


def _record_product(kind: str, metadata: dict[str, str]) -> str:
    """What the record itself says it belongs to, with no guess made for it.

    A Product answers with its own id, an Issue with `issue_product`. Title, current lane and project
    binding are not consulted, so a record that says nothing stays unresolved.
    """
    raw = metadata.get(META_PRODUCT_ID if kind == PRODUCT_TYPE else META_ISSUE_PRODUCT, "")
    return str(raw).removeprefix("product:").strip()


def _plan(store: Any, board_id: int) -> dict[str, Any]:
    lanes = _active_lanes(store.client, board_id)
    cards = all_project_cards(store.client, board_id)
    records: list[tuple[dict[str, Any], str, str, bool]] = []
    registered: set[str] = set()
    for card in cards:
        metadata = store._metadata(card)
        kind = metadata.get(META_RECORD_TYPE)
        if kind not in {PRODUCT_TYPE, ISSUE_TYPE}:
            continue
        product = _record_product(kind, metadata)
        closed = int(card.get("is_active", 1) or 0) == 0
        if kind == PRODUCT_TYPE and product:
            registered.add(product)
        records.append((card, kind, product, closed))

    # Moving rows in their current board order keeps records that travel together in order.
    records.sort(
        key=lambda item: (
            _nonnegative_int(item[0].get("swimlane_id")),
            _nonnegative_int(item[0].get("position")),
            _nonnegative_int(item[0].get("id")),
        )
    )

    # Rows per (column, lane), over every card and not only typed records, because a move is placed among
    # all siblings there.
    occupancy: dict[tuple[int, int], int] = {}
    for card in cards:
        key = (_nonnegative_int(card.get("column_id")), _nonnegative_int(card.get("swimlane_id")))
        occupancy[key] = occupancy.get(key, 0) + 1

    moves: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    summary: dict[str, dict[str, Any]] = {}
    closed_count = 0
    in_place = 0
    for card, kind, product, closed in records:
        reference = str(card.get("reference") or "")
        if closed:
            # Counted first: a closed row with an unresolvable product is counted here and also listed as
            # unresolved below.
            closed_count += 1
        if not product or product not in registered:
            unresolved.append(
                {
                    "ref": reference,
                    "record_type": kind,
                    "product": product,
                    "reason": "product is not stated on the record"
                    if not product
                    else "product is not a registered Product",
                }
            )
            continue
        lane_name = product_lane_name(product)
        entry = summary.setdefault(
            product,
            {"product": product, "lane": lane_name, "move": 0, "in_place": 0, "closed": 0},
        )
        if closed:
            entry["closed"] += 1
            continue
        current_id = _nonnegative_int(card.get("swimlane_id"))
        if lanes.get(current_id) == lane_name:
            in_place += 1
            entry["in_place"] += 1
            continue
        moves.append(
            {
                "ref": reference,
                "record_type": kind,
                "product": product,
                "task_id": _nonnegative_int(card.get("id")),
                "column_id": _nonnegative_int(card.get("column_id")),
                "from": {"swimlane_id": current_id, "swimlane": lanes.get(current_id, "")},
                "to": {"swimlane": lane_name, "swimlane_id": _lane_id(lanes, lane_name)},
            }
        )
        entry["move"] += 1
    missing = sorted({str(move["to"]["swimlane"]) for move in moves if move["to"]["swimlane_id"] is None})
    return {
        "moves": moves,
        "unresolved": unresolved,
        "occupancy": occupancy,
        "summary": [summary[key] for key in sorted(summary)],
        "totals": {
            "records": len(records),
            "move": len(moves),
            "in_place": in_place,
            "closed": closed_count,
            "unresolved": len(unresolved),
        },
        "lanes_to_create": missing,
    }


def _lane_id(lanes: dict[int, str], name: str) -> int | None:
    for identifier, lane_name in lanes.items():
        if lane_name == name:
            return identifier
    return None


def reconcile_product_lanes(store: Any, *, apply: bool = False) -> dict[str, Any]:
    """Report, and with ``apply`` perform, the moves that put every row in its product lane.

    Only the lane changes: a move is one ``moveTaskPosition`` within the same column. Closed rows are counted
    and left alone; a row whose product is unstated or unregistered is listed, never guessed at.
    """
    board_id, _ = store._board()
    plan = _plan(store, board_id)
    occupancy = plan.pop("occupancy")
    result = {
        "mode": "apply" if apply else "plan",
        "moves": plan["moves"],
        "unresolved": plan["unresolved"],
        "summary": plan["summary"],
        "totals": plan["totals"],
        "lanes_to_create": plan["lanes_to_create"],
        "moved": 0,
    }
    if not apply:
        return result
    resolved: dict[str, int] = {}
    for move in plan["moves"]:
        product = str(move["product"])
        if product not in resolved:
            resolved[product] = product_swimlane_id(store.client, board_id, product)
        swimlane_id = resolved[product]
        column_id = int(move["column_id"])
        # Append after what the destination lane holds, in plan order: rows travelling together keep their
        # order and rows already in place keep their positions.
        position = occupancy.get((column_id, swimlane_id), 0) + 1
        if not store.client.call(
            "moveTaskPosition",
            project_id=board_id,
            task_id=int(move["task_id"]),
            column_id=column_id,
            position=position,
            swimlane_id=swimlane_id,
        ):
            raise TaskError("backend_error", "board store rejected the Product/Issue lane move", 1)
        occupancy[(column_id, swimlane_id)] = position
        source = (column_id, int(move["from"]["swimlane_id"]))
        occupancy[source] = max(0, occupancy.get(source, 0) - 1)
        move["to"]["swimlane_id"] = swimlane_id
        result["moved"] += 1
    return result
