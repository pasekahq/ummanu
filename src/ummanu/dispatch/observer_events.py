"""The event batch an observer owes: reading it from the audit and stating it in a wake."""

from __future__ import annotations

from typing import Any

from ummanu.dispatch.observer_audit import (
    _OBSERVER_SLICE_ATTEMPTS,
    _cursor_refs,
    _event_age_seconds,
    _event_id,
    _event_index,
    _linked_refs,
)
from ummanu.dispatch.observer_delivery import (
    _acknowledge_delivery_from_resume,
    _reset_delivery_to_idle,
)
from ummanu.dispatch.observer_prompt import (
    _observer_comments,
    render_observer_prompt,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
)
from ummanu.dispatch.post_merge import (
    render_fact,
    wake_facts,
)
from ummanu.dispatch.stale_round import (
    render_stale_fact,
    wake_facts as stale_wake_facts,
)
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.tasks import is_significant_observer_event


def _observer_event_state(runtime: Any, ref: str, record: ObserverRecord) -> dict[str, Any]:
    """Read semantic sprint work and acknowledge only the active delivery batch.

    A resume acknowledges only when its audit payload carries the active delivery's immutable
    marker, so an older turn cannot credit work it never received.
    """
    try:
        # Observer reconciliation needs cards and the event stream, but not the independently
        # rendered resume-freshness field. The event boundary comes before the entity snapshot:
        # every committed comment event follows its board mutation, so the subsequent snapshot
        # contains everything in this batch. A comment committed after the audit read belongs to
        # the next batch.
        #
        # The read is narrowed to this sprint and its cards (secretary-1658), and nothing under
        # the tick reads the whole stream: the cards are listed once to name the slice before it
        # is read, and a card linked between that listing and the snapshot widens the slice and
        # the read is taken again. Links still moving after that leave this tick's state
        # unestablished, and the next tick reads again. A cursor the slice does not hold is looked
        # up by its own id and its ref joins the slice.
        refs = _linked_refs(runtime.sprints.show(ref, include_resume_freshness=False))
        for _attempt in range(_OBSERVER_SLICE_ATTEMPTS):
            events = runtime.audit.events(references=refs | {ref})
            sprint = runtime.sprints.show(ref, include_resume_freshness=False)
            linked = _linked_refs(sprint)
            if linked <= refs:
                break
            refs |= linked
        else:
            return {
                "known": False,
                "pending": False,
                "reason": "linked cards changed while the audit was read",
            }
        delivery = record.delivery
        wanted = {delivery.acknowledged_through}
        if delivery.stage != DeliveryStage.IDLE:
            wanted.add(delivery.through_event)
        missing = {event_id for event_id in wanted if event_id} - {_event_id(event) for event in events}
        if missing:
            events = runtime.audit.events(references=refs | {ref} | _cursor_refs(runtime.audit, missing))
        refs = linked
    except (TaskError, HostError, OSError, ValueError, TypeError):
        return {"known": False, "pending": False, "reason": "linked card audit is unavailable"}
    try:
        _observer_comments(sprint)
    except TaskError as exc:
        return {"known": False, "pending": False, "reason": exc.message}
    resumes: list[dict[str, Any]] = []
    for event in events:
        if str(event.get("ref") or "") == ref and str(event.get("kind") or "") == "resume_recorded":
            resumes.append(event)
    _acknowledge_delivery_from_resume(record.delivery, resumes)
    # Cursors written before semantic wakes were narrowed may name claim/report/routing telemetry.
    # Resolve that id in the complete stream first, then filter only later events; filtering first
    # makes the cursor disappear and replays the whole sprint forever.
    cursor = record.delivery.acknowledged_through
    cursor_at = _event_index(events, cursor)
    if cursor and cursor_at < 0:
        return {"known": False, "pending": False, "reason": "acknowledged observer cursor is unavailable"}
    active_legacy_at = -1
    if record.delivery.stage != DeliveryStage.IDLE and record.delivery.through_event:
        active_at = _event_index(events, record.delivery.through_event)
        if active_at < 0:
            return {"known": False, "pending": False, "reason": "active observer cursor is unavailable"}
        if not is_significant_observer_event(events[active_at], linked_refs=refs, sprint_ref=ref):
            active_legacy_at = active_at
    following = events[cursor_at + 1 :] if cursor_at >= 0 else events
    significant = [
        event for event in following if is_significant_observer_event(event, linked_refs=refs, sprint_ref=ref)
    ]
    if active_legacy_at >= 0:
        # Retire the obsolete batch without skipping semantic work which arrived after the prior
        # acknowledged cursor. Only an empty semantic range permits advancing across the noise.
        preserved_cursor = cursor if significant else record.delivery.through_event
        _reset_delivery_to_idle(
            record.delivery,
            acknowledged_through=preserved_cursor,
            acknowledged_delivery_id=record.delivery.delivery_id,
            acknowledged_resume_id="",
        )
    if not significant:
        return {"known": True, "pending": False, "reason": "no significant linked-card event"}
    latest = significant[-1]
    latest_id = _event_id(latest)
    if not latest_id:
        return {"known": False, "pending": False, "reason": "latest card event has no durable id"}
    return {
        "known": True,
        "pending": True,
        "event_id": latest_id,
        "change": "sprint-entity" if str(latest.get("ref") or "") == ref else "linked-card",
        "sprint": sprint,
        # The post-merge CI results in this batch, stated in the wake itself (secretary-1736).
        "post_merge": wake_facts(significant),
        "stale_round": stale_wake_facts(significant),
        "pending_from": _event_id(significant[0]),
        "occurred_at": str(latest.get("occurred_at") or ""),
        "age_seconds": _event_age_seconds(str(latest.get("occurred_at") or "")),
        "latest_resume_id": _event_id(resumes[-1]) if resumes else "",
        "reason": "latest significant linked-card event is not acknowledged",
    }


def render_observer_wake_context(
    sprint: dict[str, Any],
    *,
    change: str,
    delivery: ObserverDelivery | None = None,
    post_merge: list[dict[str, Any]] | None = None,
    stale_round: list[dict[str, Any]] | None = None,
) -> str:
    """Wake text with the same live owner-decision context a replacement launch receives.

    A post-merge CI result in the batch is stated first, as the fact it is: `green`, `red`,
    `absent` or `timeout`, with the run and, for a red one, the failed checks and classification.
    A stale worker round is stated the same way, with its card and round facts.
    """
    changed = "The sprint entity changed." if change == "sprint-entity" else "A linked card changed."
    stale = [render_stale_fact(fact) for fact in stale_round or []]
    if stale:
        changed = (
            "A worker round went stale. Record one `Stale round decision:` comment on its card "
            "(continue, partial or reslice) with a reason:\n\n" + "\n\n".join(stale) + "\n\n" + changed
        )
    results = [fact for fact in post_merge or [] if isinstance(fact, dict)]
    facts = [render_fact(fact) for fact in results]
    facts += [
        f"{fact.get('card')} stays in Post-merge CI until you close this result: `ummanu task dispose-post-merge "
        f"--ref {fact.get('card')} --role observer --result-event {fact.get('event_id')} --action "
        "ignore-flake|issue|hotfix [--follow-up <issue or hotfix ref>] --reason <why> --request-id <id>`."
        for fact in results
        if fact.get("result") != "green" and fact.get("event_id")
    ]
    if facts:
        changed = (
            "A release's post-merge CI on the integration base has answered. Decide the next step "
            "on this result, not on the card's Done:\n\n" + "\n\n".join(facts) + "\n\n" + changed
        )
    lead = (
        changed + " Read its worker report, reviewer verdict and any valid executed dispatcher-owned "
        "exact-SHA gate receipt first. Suppress a routine broad rerun only when that receipt "
        "exists; none/noop/missing evidence proves no broad suite, so run or request appropriate "
        "validation when the decision needs it. Keep a worker-local broad receipt with the worker. "
        "It does not suppress that rerun. The delivery marker is only the immutable audit batch "
        "boundary; the live sprint context below may be newer. Apply all owner decisions before "
        "taking the next semantic step, then record resume."
    )
    return lead + "\n\n" + render_observer_prompt(sprint, delivery=delivery)
