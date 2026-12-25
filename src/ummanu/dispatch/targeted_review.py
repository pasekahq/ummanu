"""The targeted review round: a base-only move after a green verdict is reviewed again, with no worker round."""

from __future__ import annotations

from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch.gate_receipt import is_exact_sha
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.types import STOPPED_BY_REVIEW_VERDICT
from ummanu.dispatch.watchdog import reset_wait as _reset_wait


def open_targeted_review(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    label: str,
    step: str,
) -> dict[str, Any]:
    """Open a review round, at Validate or from a park, of the base move since `review_commit`.

    That pin moves to the round, and its reviewer pins the HEAD it judges at launch. Every effect is
    keyed on the reviewed SHA, so a replayed tick ends the same.
    """
    ref = task["ref"]
    # Read before the reviewer is ended: ending it forgets the commit it judged.
    pinned = record.review_commit
    if record.owns_head("review"):
        unconfirmed = runtime._end_review_pane_confirmed(
            record,
            records,
            payload,
            ref,
            step=step,
            attempt_id=attempt_id,
            initiator=STOPPED_BY_REVIEW_VERDICT,
        )
        if unconfirmed is not None:
            return unconfirmed
    if not record.targeted_review:
        record.targeted_review = {"reviewed_sha": pinned, "label": label}
        record.review_commit = ""
    reviewed = record.targeted_review["reviewed_sha"]
    label = record.targeted_review["label"]
    body = (
        f"{label}. Base history was merged into the branch after the green review of "
        f"`{reviewed[:12]}`, with no commit of its own. The verdict is not reused and the card is not "
        "reworked: a targeted review round judges how the base's diff interacts with the card's "
        "diff, with no worker round."
    )
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=body,
        request_id=_attempt_request_id(record.attempt_id or attempt_id, "targeted-review", ref, reviewed),
    )
    current = runtime.reader.show(ref)
    if record.worker_continuation.parked:
        record.worker_continuation.unpark()
    # Past this round's comment, so the green marker it re-judges is not read as its verdict.
    record.review_baseline = len(current.get("comments") or [])
    record.state = "ci"
    _reset_wait(record, "review")
    records[ref] = record
    runtime.save_records(payload, records)
    if current["state"] == CardState.ASSESSMENT:
        # The board posts a move's reason as a comment of its own; the round's comment is the one above.
        runtime.writer.move(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            target=CardState.REVIEW,
            reason="Back to Review for the targeted review round above; no decision is performed.",
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id, "targeted-review-move", ref, reviewed
            ),
        )
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "targeted-review-opened",
        "outcome": label,
    }


def close_unreviewable_round(record: DispatcherRecord) -> None:
    """Close an open targeted round whose reviewed SHA is not exact.

    No targeted packet can be built on such a pin, so the reviewer judges the current HEAD in full.
    """
    if record.targeted_review and not is_exact_sha(record.targeted_review["reviewed_sha"]):
        record.targeted_review = {}
