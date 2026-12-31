"""What an external PO client reads: the open questions, a card, the sprints, and the products with their issues.

Every answer comes from the board when it is asked for. A failed read raises `TaskError` or `ReadError`,
never an empty answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ummanu.board.backend import CARD, PRODUCT_ISSUE, SPRINT, board_client
from ummanu.board.completion_evidence import is_po_executed
from ummanu.board.models import CardState
from ummanu.board.owner_handover import (
    HANDED_TO_OWNER,
    OWNER,
    OWNER_ANSWER,
    attention_record,
    po_episode,
    waiting_owner,
)
from ummanu.board.sprint_read import public_current_tasks, with_live_current_tasks
from ummanu.board.sql_rows import parse_rfc3339, rfc3339
from ummanu.board.task_protocol.rows import _blocker_refs
from ummanu.kernel.errors import TaskError
from ummanu.product_issues import ProductIssueStore
from ummanu.sprints import SprintReader
from ummanu.tasks import TaskReader, task_audit_for
from ummanu.webproto.layer import InstallationLayer
from ummanu.webproto.pause_reads import NOT_A_CARD

#: The most comment text one answer carries, in characters.
COMMENT_TEXT_LIMIT = 30_000
CLIENT = "client"
ANY_STATUS = "all"


class PoReadLayer(InstallationLayer):
    """One installation's board as its product owner reads it. Construction does no I/O."""

    def _client(self) -> Any:
        """The board client, kept once built; a failed build is tried again by the next read."""
        if self._board_client is None:
            self._board_client = board_client(self._instance_dir(), serves=(CARD, PRODUCT_ISSUE, SPRINT))
        return self._board_client

    def open_questions(self) -> dict[str, Any]:
        """The In progress decision and operation cards, the longest current wait first."""
        client = self._client()
        cards = [
            card
            for card in TaskReader(client).list(states={CardState.IN_PROGRESS.value})
            if is_po_executed(card)
        ]
        events: dict[str, list[dict[str, Any]]] = {card["ref"]: [] for card in cards}
        for event in task_audit_for(client).events(references=list(events)):
            events[event["ref"]].append(event)
        questions = [_question(card, events[card["ref"]]) for card in cards]
        # A wait with no recorded start has no place in the order, so it goes last.
        questions.sort(key=lambda row: (row["waiting_since"] is None, row["waiting_since"] or "", row["ref"]))
        return {"questions": questions}

    def _card(self, ref: str) -> dict[str, Any]:
        card = TaskReader(self._client()).show(ref)
        if card["record_type"] in NOT_A_CARD:
            raise TaskError("not_found", "task was not found", 2)
        return card

    def handover_event(self, card: Mapping[str, Any], mark: Mapping[str, str]) -> str | None:
        """The event id of the handover that set the card's `mark`, or None when the audit holds none."""
        answered = attention_record(card, OWNER_ANSWER)
        if answered is not None:
            return answered["handover_event"]
        for event in reversed(task_audit_for(self._client()).events(card["ref"], kind=HANDED_TO_OWNER)):
            if event["payload"]["waiting_owner"] == mark["since"]:
                return event["event_id"]
        return None

    def read_card(self, ref: str) -> dict[str, Any]:
        card = self._card(ref)
        mark, answer = _owner_turn(card)
        return {
            "ref": card["ref"],
            "title": card["title"],
            "kind": card["type"],
            "state": card["state"],
            "archived": card["closed"],
            "project": card["project"],
            "sprint": card["sprint"],
            "dod_item": card["dod_item"],
            "touches_production": card.get("touches_production"),
            "blocked_by": _blocker_refs(card),
            "body": card["description"],
            "handover": None if mark is None else {**mark, "event_id": self.handover_event(card, mark)},
            "owner_answer": answer,
            "comments": recent_comments(card["comments"]),
        }

    def read_sprint(self, ref: str) -> dict[str, Any]:
        thresholds = self.report().instance.get("sprint_budget")
        reader = SprintReader(self._client(), thresholds=thresholds)
        sprint = reader.show(ref, include_cards=False, include_comments=True, include_resume_freshness=False)
        cards = reader.linked_cards(sprints={ref}).get(ref, [])
        with_live_current_tasks(sprint, cards)
        dod = sprint["dod"]
        return {
            "ref": sprint["ref"],
            "goal": sprint["goal"],
            "status": sprint["status"],
            "definition_of_done": {
                "text": None if dod["structured"] else sprint["definition_of_done"],
                "items": [
                    {key: item[key] for key in ("id", "text", "state", "evidence")} for item in dod["items"]
                ],
            },
            "progress": _progress(dod),
            "budget": sprint["budget"],
            "allowed_productions": sprint["allowed_productions"],
            "owner_decisions": sprint["owner_decisions"],
            "current_cards": public_current_tasks(sprint["status"], sprint["current_tasks"]),
            "resume": sprint["resume"],
            "cards": [
                {
                    "ref": card["ref"],
                    "title": card["title"],
                    "kind": card["type"],
                    "state": card["state"],
                    "archived": card["closed"],
                    "dod_item": card["dod_item"],
                }
                for card in cards
            ],
            "comments": recent_comments(sprint["comments"]),
        }

    def list_sprints(self, status: str, limit: int) -> dict[str, Any]:
        """The sprints of `status` (or `all`), newest first; `left_out` counts those past `limit`."""
        statuses = None if status == ANY_STATUS else {status}
        rows = SprintReader(self._client()).list(statuses=statuses, create=False)
        rows.sort(key=_opened_at, reverse=True)
        return {
            "sprints": [
                {
                    "ref": row["ref"],
                    "goal": row["goal"],
                    "status": row["status"],
                    "opened_at": _opened_at(row) or None,
                    "progress": _progress(row["dod"]),
                }
                for row in rows[:limit]
            ],
            "left_out": max(len(rows) - limit, 0),
        }

    def _products(self, data_dir: Path) -> ProductIssueStore:
        return ProductIssueStore(self._client(), data_dir=data_dir, instance=self._instance_dir())

    def list_products(self, limit: int) -> dict[str, Any]:
        """The active products, each with its first `limit` open issues, the most urgent first."""
        products, issues = self._products(self.data_dir()).catalogue()
        by_product: dict[str, list[dict[str, Any]]] = {product["id"]: [] for product in products}
        for issue in issues:
            by_product[issue["product"]].append(
                {key: issue[key] for key in ("ref", "title", "kind", "priority")}
            )
        return {
            "products": [
                {
                    "ref": product["ref"],
                    "title": product["title"],
                    "projects": product["projects"],
                    "issues": by_product[product["id"]][:limit],
                    "issues_left_out": max(len(by_product[product["id"]]) - limit, 0),
                }
                for product in products
                if not product["closed"]
            ]
        }


def recent_comments(comments: list[dict[str, Any]]) -> dict[str, Any]:
    """The newest comments that fit `COMMENT_TEXT_LIMIT`, newest first, and how many older ones do not.

    The newest comment is always there; one longer than the whole limit is cut and says so.
    """
    items: list[dict[str, Any]] = []
    room = COMMENT_TEXT_LIMIT
    for comment in reversed(comments):
        body = comment["body"]
        if items and len(body) > room:
            break
        items.append({**comment, "body": body[:room], "cut": len(body) > room})
        room -= len(items[-1]["body"])
    return {"items": items, "left_out": len(comments) - len(items)}


def _question(card: Mapping[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    handover, answer = _owner_turn(card)
    if answer is not None:
        since = answer["at"]
    elif handover is not None:
        since = handover["since"]
    else:
        claim = po_episode(events)
        since = claim["occurred_at"] if claim is not None else None
    began = parse_rfc3339(since)
    return {
        "ref": card["ref"],
        "kind": card["type"],
        "title": card["title"],
        "sprint": card["sprint"],
        "touches_production": card.get("touches_production"),
        "waiting_since": rfc3339(began) if began is not None else None,
        "waits_for": OWNER if handover is not None and answer is None else CLIENT,
        "owner_answer_recorded": answer is not None,
    }


def _owner_turn(card: Mapping[str, Any]) -> tuple[dict[str, str] | None, dict[str, str | None] | None]:
    """The card's latest handover and the owner's answer to it. The answer clears the mark and keeps a copy.

    `relayed_by` and `message_ref` are None when the record does not say that the answer was relayed.
    """
    stored = attention_record(card, OWNER_ANSWER)
    if stored is None:
        return waiting_owner(card), None
    return stored["mark"], {
        "text": stored["quotation"],
        "at": stored["at"],
        "relayed_by": stored.get("relayed_by"),
        "message_ref": stored.get("message_ref"),
    }


def _progress(dod: Mapping[str, Any]) -> dict[str, Any] | None:
    """Met and counted items and the weighted share met, or None for a free-text Definition of Done."""
    if not dod["structured"]:
        return None
    return {"met": dod["met"], "total": dod["total"], "share": dod["progress"]}


def _opened_at(sprint: Mapping[str, Any]) -> str:
    """When the sprint was created; a restored sprint keeps the date it came from."""
    audit = sprint["audit"]
    return str((audit["source"] or audit)["created_at"] or "")
