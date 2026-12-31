"""Ring the bell for a decision or operation card that starts to wait for the external client.

Each wait episode (:func:`current_episode`) is one `po_question_waiting` event keyed by the card and the
episode's event id. The notice is marked read once the episode is over.
"""

from __future__ import annotations

from typing import Any

from ummanu.board import owner_events
from ummanu.board.owner_handover import OWNER_ANSWER, attention_record, waiting_owner
from ummanu.board.production_rights import NO_PRODUCTION, OPERATION_KIND, touches_production
from ummanu.dispatch.card_episode import current_episode, po_card_ended
from ummanu.dispatch.helpers import safe_one_line
from ummanu.dispatch.po_executor import PO_WAITING_CLIENT
from ummanu.dispatch.state import DispatcherRecord
from ummanu.kernel.errors import TaskError

#: The production-state key holding the dedup key of each card's open question: `{card ref: key}`.
QUESTIONS_KEY = "po_questions"
STEP = "po-question"


def notice_waiting_questions(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    outcomes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Record the question of every card `outcomes` leaves to the client and settle the questions that ended.

    A card that cannot be read or a store that does not answer is a degraded outcome; the next tick
    repeats that card.
    """
    waiting = {outcome["pilot_ref"] for outcome in outcomes if outcome.get("action") == PO_WAITING_CLIENT}
    if not waiting and not payload.get(QUESTIONS_KEY):
        return []
    held: dict[str, str] = payload.setdefault(QUESTIONS_KEY, {})
    noticed: list[dict[str, Any]] = []
    for ref in sorted(waiting | set(held)):
        try:
            action = _judge(runtime, payload, records, held, ref, waits=ref in waiting)
        except Exception as exc:  # noqa: BLE001 - one card's failure never hides another's question
            noticed.append(
                {"status": "degraded", "step": STEP, "ref": ref, "reason": f"{type(exc).__name__}: {exc}"}
            )
            continue
        if action:
            noticed.append({"status": "ok", "step": STEP, "ref": ref, "action": action})
    return noticed


def _judge(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    held: dict[str, str],
    ref: str,
    *,
    waits: bool,
) -> str:
    task = _card(runtime, ref)
    key = _open_question(runtime, task, records.get(ref)) if task is not None else ""
    client = runtime.reader.client
    settled = 0
    if ref in held and held[ref] != key:
        settled = owner_events.settle_kind(ref, owner_events.PO_QUESTION_WAITING, to=client)
        del held[ref]
    if waits and task is not None and key:
        if ref not in held:
            # Saved before the insert, so a tick that dies after it still leaves the notice to settle.
            held[ref] = key
            runtime.save_records(payload, records)
        text = _question_text(task)
        if owner_events.record_checked(owner_events.PO_QUESTION_WAITING, ref, text, key, to=client):
            return "recorded"
    return "settled" if settled else ""


def _card(runtime: Any, ref: str) -> dict[str, Any] | None:
    """The card on the board, or None for one the board no longer has."""
    try:
        return runtime.reader.show(ref)
    except TaskError as exc:
        if exc.code != "not_found":
            raise
        return None


def _open_question(runtime: Any, task: dict[str, Any], record: DispatcherRecord | None) -> str:
    """The dedup key of the episode the card waits in, or empty when nobody waits for the client."""
    taken = record is not None and record.po_submission.submitted
    if taken or waiting_owner(task) is not None or po_card_ended(runtime, task):
        return ""
    episode = current_episode(runtime, task)
    return f"{owner_events.PO_QUESTION_WAITING}:{task['ref']}:{episode['event_id']}" if episode else ""


def _question_text(task: dict[str, Any]) -> str:
    kind = str(task["type"])
    production = touches_production(task) or "not named" if kind == OPERATION_KIND else NO_PRODUCTION
    answered = attention_record(task, OWNER_ANSWER) is not None
    lines = [
        f"{kind} card {task['ref']} waits for the external client: {safe_one_line(task['title'], limit=300)}",
        *([f"Sprint: {task['sprint']}."] if task.get("sprint") else []),
        f"Touches production: {production}.",
        f"Follows a recorded owner answer: {'yes' if answered else 'no'}.",
    ]
    return "\n".join(lines)


__all__ = ["QUESTIONS_KEY", "STEP", "notice_waiting_questions"]
