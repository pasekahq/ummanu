"""The targeted review round: a base-only move after a green verdict is reviewed again, with no worker round."""

from __future__ import annotations

from typing import Any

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
    """Open a review round of the base move since the green verdict on `record.review_commit`.

    From Validate or from a park in Assessment. Every effect is keyed on the reviewed SHA, so a tick
    that died part way runs it again to the same end.
    """
    ref = task["ref"]
    if record.owns_head("review"):
        unconfirmed = runtime._end_review_pane_confirmed(
            record, records, payload, ref, step=step, attempt_id=attempt_id,
            initiator=STOPPED_BY_REVIEW_VERDICT,
        )
        if unconfirmed is not None:
            return unconfirmed
    if not record.targeted_review:
        record.targeted_review = {"reviewed_sha": record.review_commit, "label": label}
    reviewed = record.targeted_review["reviewed_sha"]
    label = record.targeted_review["label"]
    body = (
        f"{label}. Base history was merged into the branch after the green review of "
        f"`{reviewed[:12]}`, with no commit of its own. The verdict is not reused and the card is not "
        "reworked: a targeted review round judges how the base's diff interacts with the card's "
        "diff, with no worker round."
    )
    runtime.writer.comment(
        role="dispatcher", actor=runtime.owner, reference=ref, body=body,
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
    if current["state"] == "assessment":
        runtime.writer.move(
            role="dispatcher", actor=runtime.owner, reference=ref, target="review", reason=body,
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
