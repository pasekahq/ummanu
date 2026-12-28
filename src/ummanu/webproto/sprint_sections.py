"""Every section of the sprint documents, each decided by rules over the sources it names.

Nothing here reads a source: `ummanu.webproto.sprint_reads` reads each once and hands them over.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ummanu.board.models import CardState
from ummanu.board.sprint_read import public_current_task, public_current_tasks
from ummanu.dispatch.observer_state import ObserverDelivery
from ummanu.dispatch.ready_skips import ready_skip_reasons
from ummanu.sprint_observer import EXECUTOR_FIELDS, EXECUTOR_PINNED, NONE_SPELLING, stored_executors
from ummanu.sprints import SPRINT_CLOSED, SPRINT_TERMINAL_STATUSES
from ummanu.webproto import sources
from ummanu.webproto.section import Rule, Section, SectionSet, SourceSet, rule
from ummanu.webproto.sprint_card_state import (
    _STANDING_BLANK,
    CHECKS_GREEN,
    CHECKS_NOT_APPLICABLE,
    CHECKS_NOT_GREEN,
    CHECKS_UNKNOWN,
    TRANSITION_ABSENT,
    TRANSITION_NOT_APPLICABLE,
    TRANSITION_RECORDED,
    _elapsed,
    _gate,
    _last_transition,
    _merge_ci_result,
    _not_green_reason,
)
from ummanu.webproto.sprint_observers import (
    COMMENT_ABSENT,
    COMMENT_SAVED,
    COMMENT_UNKNOWN,
    DELIVERY_NOT_DELIVERABLE,
    DELIVERY_UNKNOWN,
    OBSERVER_UNAVAILABLE,
    OBSERVER_UNKNOWN,
    _comment_event,
    _declared_observer,
    _delivery_batch,
    _delivery_state,
    _event_position,
    _launch_state,
    _observer_record,
    running_head,
)
from ummanu.webproto.sprint_sources import (
    SOURCE_CARDS,
    SOURCE_CATALOGUE,
    SOURCE_HEADS,
    SOURCE_JOURNAL,
    SOURCE_LIVENESS,
    SOURCE_REGISTRY,
    SOURCE_RESERVATIONS,
    SOURCE_SPRINTS,
    _card_of,
    _current_of,
    _Production,
    _Sprint,
    _subject,
)
from ummanu.webproto.sprint_waits import (
    WAITING_BLOCKED,
    WAITING_ENDED,
    WAITING_UNKNOWN,
    WAITING_WAITING,
    WAITING_WORKING,
    _board_wait,
    _po_card_wait,
    _unsettled_reason,
)

#: Whether the journal holds the close; `absent` and `unknown` (unreadable) stay distinct.
CLOSE_RECORDED = "recorded"
CLOSE_ABSENT = "absent"
CLOSE_UNKNOWN = "unknown"

CLOSE_STATES = (CLOSE_RECORDED, CLOSE_ABSENT, CLOSE_UNKNOWN)


class SprintSections(SectionSet):
    """Every section of every sprint document, and the only place a source is attributed to one.

    `SectionSet` wraps each public method so a section must return a decided `Section`. Rules are
    declarative and receive only the sources they name; nothing here reads a file.
    """

    # -- the watched sprint and the listing ------------------------------------------------

    def sprint(self, read: SourceSet) -> Section:
        """The sprint's own record, as a watching page reads it."""
        return read.decide(
            rule(
                SOURCE_SPRINTS,
                lambda sprint: None if sprint[0] is None else {"value": _sprint_value(sprint[0])},
            ),
            blank={"value": None},
            narrates=(),
        )

    def listing(self, read: SourceSet, items: Callable[[], list[dict[str, Any]]]) -> Section:
        """Every sprint, or `null` items (never `[]`) when the board did not answer."""
        return read.decide(
            rule(SOURCE_SPRINTS, lambda _sprints: {"items": items()}),
            blank={"items": None},
            narrates=(),
        )

    # -- what one sprint is doing ------------------------------------------------------------

    def current_task(self, read: SourceSet) -> Section:
        """The current card; a closed sprint has none, a stopped sprint's card has `live` false."""

        def from_row(sprint: _Sprint) -> dict[str, Any] | None:
            if sprint[0] is None:
                return None
            reference, status, current = _subject(sprint)
            terminal = status in SPRINT_TERMINAL_STATUSES
            if status == "closed":
                return {
                    "ref": None,
                    "live": False,
                    "reason": f"{reference} is closed; it has no current card",
                }
            if current is None:
                return {
                    "ref": None,
                    "live": False,
                    "reason": (
                        f"{reference} ended with no current card"
                        if terminal
                        else f"{reference} has no current card: nobody has cut one for it"
                    ),
                }
            reason = (
                f"{reference} is {status}: {current} is the card it was on when it ended, "
                "not work in progress"
                if terminal
                else f"{reference} is open and its observer has {current} as the current card"
            )
            return {"ref": current, "live": not terminal, "reason": reason}

        return read.decide(
            rule(SOURCE_SPRINTS, from_row),
            blank={"ref": None, "live": False, "reason": None},
        )

    def current_card_state(self, read: SourceSet, current: Section, *, now: float) -> Section:
        """Where the current card stands (Pipeline listing) and since when (journal).

        Its own section so an unreadable journal cannot blank `current_task`. The moment is the
        card's last state transition (:func:`ummanu.tasks.recorded_card_transition`), never
        `updated_at`. A card that is not `current_task.live` answers `not_applicable`.
        """
        card = current.fields.get("ref")
        live = bool(current.fields.get("live"))

        def from_row(sprint: _Sprint) -> dict[str, Any] | None:
            reference, status, _current = _subject(sprint)
            if sprint[1] is None:
                return None
            if card is None:
                return {
                    **_STANDING_BLANK,
                    "transition": TRANSITION_NOT_APPLICABLE,
                    "reason": f"{reference} has no current card, so no card of it is standing anywhere",
                }
            if not live:
                return {
                    **_STANDING_BLANK,
                    "card": card,
                    "transition": TRANSITION_NOT_APPLICABLE,
                    "reason": (
                        f"{reference} is {status}: {card} is the card it ended on, so nothing about "
                        "where it stands is still running"
                    ),
                }
            return None

        def from_journal(
            sprint: _Sprint, linked: dict[str, list[dict[str, Any]]], events: list[dict[str, Any]]
        ) -> dict[str, Any] | None:
            if sprint[1] is None or card is None or not live:
                return None
            _reference, entry = _card_of(sprint, linked)
            state = str((entry or {}).get("state") or "") or None
            title = str((entry or {}).get("title") or "") or None
            event = _last_transition(events, card)
            if event is None:
                return {
                    "card": card,
                    "title": title,
                    "state": state,
                    "since": None,
                    "age_seconds": None,
                    "transition": TRANSITION_ABSENT,
                    "reason": (
                        f"the committed audit records no state transition of {card}, so nothing "
                        f"here says when it entered {state or 'the column it stands in'}"
                    ),
                }
            moment = str(event.get("occurred_at") or "") or None
            return {
                "card": card,
                "title": title,
                "state": state,
                "since": moment,
                "age_seconds": _elapsed(moment, now),
                "transition": TRANSITION_RECORDED,
                "reason": (
                    f"{card} stands in {state or 'a column the Pipeline listing does not name'} "
                    f"and the committed audit dates its last transition to {moment or 'no moment'}"
                ),
            }

        return read.decide(
            rule(SOURCE_SPRINTS, from_row),
            Rule(SOURCE_JOURNAL, (SOURCE_SPRINTS, SOURCE_CARDS, SOURCE_JOURNAL), from_journal),
            blank=dict(_STANDING_BLANK),
            # `card` names the subject (the row's own field), not a claim about where it stands.
            narrates=("reason", "card"),
            unresolved=lambda reading: {
                **_STANDING_BLANK,
                "card": card,
                "reason": reading.source.reason,
            },
        )

    def head_profiles(self, read: SourceSet) -> Section:
        """The head profile each role runs on, joined against the installed registry.

        Observer: the head the dispatcher's record runs (`launched`), else the row's declared
        profile (`declared` / `none`). Worker and reviewer: the pinned profile (`pinned`), or
        `unpinned` with no profile, since the dispatcher then picks per card.
        """

        def roles(sprint: _Sprint, registry: dict[str, Any], launched: str) -> dict[str, Any] | None:
            row = sprint[0]
            if row is None:
                return None
            profiles = {str(item.get("id")): item for item in registry.get("items") or []}
            declared = _declared_observer(row)
            value = declared["value"] or {}
            if launched:
                observer = _head_profile(profiles, launched, "launched")
            elif declared["profile"]:
                observer = _head_profile(profiles, declared["profile"], "declared")
            else:
                observer = _head_profile(
                    profiles, None, "none" if value.get("kind") == "none" else "undeclared"
                )
            executors = row.get("executors") if isinstance(row.get("executors"), dict) else {}
            executors = executors or stored_executors({})
            found = {"observer": observer}
            for role in EXECUTOR_FIELDS:
                state = executors.get(role) if isinstance(executors.get(role), dict) else {}
                if state.get("state") == EXECUTOR_PINNED:
                    found[role] = _head_profile(profiles, str(state.get("profile") or "") or None, "pinned")
                else:
                    found[role] = _head_profile(profiles, None, str(state.get("state") or "unpinned"))
            return found

        def with_record(
            sprint: _Sprint, registry: dict[str, Any], production: _Production
        ) -> dict[str, Any] | None:
            reference, _status, _current = _subject(sprint)
            record = production.observers.get(reference) or {}
            return roles(sprint, registry, running_head(record))

        return read.decide(
            Rule(SOURCE_HEADS, (SOURCE_SPRINTS, SOURCE_HEADS, SOURCE_LIVENESS), with_record),
            Rule(
                SOURCE_HEADS,
                (SOURCE_SPRINTS, SOURCE_HEADS),
                lambda sprint, registry: roles(sprint, registry, ""),
            ),
            blank={"observer": None, "worker": None, "reviewer": None},
        )

    def decision(self, read: SourceSet, freshness: Section) -> Section:
        """The last observer decision on the sprint row, with the `freshness` section beside it."""
        return read.decide(
            rule(
                SOURCE_SPRINTS,
                lambda sprint: (
                    None if sprint[1] is None else {"entry": sprint[1].get("resume"), "freshness": freshness}
                ),
            ),
            blank={"entry": None, "freshness": freshness},
            narrates=(),
        )

    def freshness(self, read: SourceSet) -> Section:
        """How fresh the last observer decision is.

        A closed or stopped sprint is judged on its frozen row alone. An open sprint needs the
        Pipeline listing and the journal; without either this section alone is unavailable.
        """

        def frozen(sprint: _Sprint) -> dict[str, Any] | None:
            view = sprint[1]
            if view is None or str(view.get("status") or "") not in SPRINT_TERMINAL_STATUSES:
                return None
            return {"value": view.get("resume_freshness")}

        def judged(sprint: _Sprint, _linked: Any, _events: Any) -> dict[str, Any] | None:
            view = sprint[1]
            return None if view is None else {"value": view.get("resume_freshness")}

        return read.decide(
            rule(SOURCE_SPRINTS, frozen),
            Rule(SOURCE_JOURNAL, (SOURCE_SPRINTS, SOURCE_CARDS, SOURCE_JOURNAL), judged),
            blank={"value": None},
            narrates=(),
        )

    def cards(self, read: SourceSet) -> Section:
        """The sprint's cards by board state; `states` is `null`, never `{}`, when the listing failed."""
        return read.decide(
            Rule(
                SOURCE_CARDS,
                (SOURCE_SPRINTS, SOURCE_CARDS),
                lambda sprint, _linked: (
                    None if sprint[1] is None else {"states": sprint[1].get("cards") or {}}
                ),
            ),
            blank={"states": None},
            narrates=(),
        )

    def degraded_cards(self, read: SourceSet) -> Section:
        """This sprint's cards standing in an active column with no worker anything can name."""
        return read.decide(
            Rule(
                SOURCE_LIVENESS,
                (SOURCE_SPRINTS, SOURCE_LIVENESS),
                lambda sprint, _production: (
                    None if sprint[1] is None else {"items": sprint[1].get("degraded_cards")}
                ),
            ),
            blank={"items": None},
            narrates=(),
        )

    def ready_skips(self, read: SourceSet) -> Section:
        """This sprint's Ready cards the dispatcher skips, each with its latest skip reason and since when."""
        return read.decide(
            Rule(
                SOURCE_LIVENESS,
                (SOURCE_SPRINTS, SOURCE_CARDS, SOURCE_LIVENESS),
                lambda sprint, _linked, production: (
                    None
                    if sprint[1] is None
                    else {
                        "items": {
                            ref: skip
                            for ref, skip in ready_skip_reasons(production.payload).items()
                            if ref in (sprint[1].get("cards") or {}).get(CardState.READY, ())
                        }
                    }
                ),
            ),
            blank={"items": None},
            narrates=(),
        )

    def checks(self, read: SourceSet) -> Section:
        """The current card's mandatory checks, as the dispatcher's production record has them.

        `gate_state` is `green` only for the card's current code state; nothing is re-run. An ended
        sprint or a missing current card is `not_applicable` under `sprints`, unaffected by an
        unreadable dispatcher state.
        """

        def from_row(sprint: _Sprint) -> dict[str, Any] | None:
            reference, status, current = _subject(sprint)
            if sprint[1] is None:
                return None
            if status in SPRINT_TERMINAL_STATUSES:
                return {
                    "card": current,
                    "gate": None,
                    "state": CHECKS_NOT_APPLICABLE,
                    "reason": f"{reference} is {status}: no card of it is running checks",
                }
            if current is None:
                return {
                    "card": None,
                    "gate": None,
                    "state": CHECKS_NOT_APPLICABLE,
                    "reason": f"{reference} has no current card, so no card's checks are due",
                }
            return None

        def from_dispatcher(sprint: _Sprint, production: _Production) -> dict[str, Any] | None:
            _reference, _status, current = _subject(sprint)
            if sprint[1] is None or current is None:
                return None
            record = production.record(current)
            if record is None:
                return {
                    "card": current,
                    "gate": None,
                    "state": CHECKS_UNKNOWN,
                    "reason": (
                        f"the dispatcher holds no record for {current}, so nothing here says "
                        "whether its mandatory checks have passed"
                    ),
                }
            gate = _gate(record)
            if gate["state"] == "green":
                return {
                    "card": current,
                    "gate": gate,
                    "state": CHECKS_GREEN,
                    "reason": (
                        f"the mechanical gate is green for {gate['attested_sha'] or 'the recorded candidate'}"
                    ),
                }
            return {
                "card": current,
                "gate": gate,
                "state": CHECKS_NOT_GREEN,
                "reason": _not_green_reason(gate, current),
            }

        return read.decide(
            rule(SOURCE_SPRINTS, from_row),
            Rule(SOURCE_LIVENESS, (SOURCE_SPRINTS, SOURCE_LIVENESS), from_dispatcher),
            blank={"card": None, "gate": None, "state": CHECKS_UNKNOWN, "reason": None},
            # `card` names the subject (the row's own field), not a claim about its checks.
            narrates=("reason", "card"),
            unresolved=lambda reading: {
                "card": _current_of(read),
                "gate": None,
                "state": CHECKS_UNKNOWN,
                "reason": reading.source.reason,
            },
        )

    def waiting(self, read: SourceSet) -> Section:
        """Where this sprint stands, decided from already-read sources in this order:

        * the row alone: `ended` (closed), `blocked` (stopped), `waiting` (no current card);
        * the Pipeline listing: `blocked` for a current card in Blocked, before the dispatcher;
        * a `decision`/`operation` card In progress runs no head: `waiting` on the PO, or on the owner
          once handed over;
        * the dispatcher: `working`, degraded `blocked`, or no record. A column alone is not evidence a
          head runs (`docs/OPERATIONS.md`);
        * a merged card whose post-merge CI the dispatcher still watches: `waiting` on that CI;
        * the journal: `waiting` on a manual disposition once the card's current release merge has a
          committed non-green post-merge CI result;
        * otherwise the board's `waiting` for Ready, Issues or Done.

        `card` is the sprint's current card, or null.
        """

        def from_row(sprint: _Sprint) -> dict[str, Any] | None:
            reference, status, current = _subject(sprint)
            if sprint[1] is None:
                return None
            if status == "closed":
                return {
                    "state": WAITING_ENDED,
                    "reason": f"{reference} is closed: nothing is waiting on it",
                    "card": current,
                }
            if status == "stopped":
                stopped = sprint[1].get("stop_reason") or "no reason recorded"
                return {
                    "state": WAITING_BLOCKED,
                    "reason": f"{reference} was stopped: {stopped}",
                    "card": current,
                }
            if current is None:
                return {
                    "state": WAITING_WAITING,
                    "reason": f"{reference} has no current card: nobody has cut one for it",
                    "card": None,
                }
            return None

        def board_holds_it(sprint: _Sprint, linked: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
            """A card the board holds in Blocked is blocked, and no record makes it less so."""
            current, card = _card_of(sprint, linked)
            settled = _board_wait(current, card)
            return None if settled is None or settled[0] != WAITING_BLOCKED else _said(settled, current)

        def with_the_po(sprint: _Sprint, linked: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
            """An open decision/operation card: the PO has it, or the owner does."""
            current, card = _card_of(sprint, linked)
            settled = _po_card_wait(current, card)
            return None if settled is None else _said(settled, current)

        def dispatcher_holds_it(sprint: _Sprint, production: _Production) -> dict[str, Any] | None:
            _reference, _status, current = _subject(sprint)
            if sprint[1] is None or current is None:
                return None
            degraded = (sprint[1].get("degraded_cards") or {}).get(current)
            if degraded is not None:
                return {
                    "state": WAITING_BLOCKED,
                    "reason": (
                        f"{current} stands in an active column with no worker the dispatcher can "
                        f"name ({degraded.get('state') or 'no record state'})"
                    ),
                    "card": current,
                }
            record = production.record(current)
            if record is None:
                return None
            return {
                "state": WAITING_WORKING,
                "reason": f"the dispatcher record for {current} is {record.get('state') or 'unnamed'!s}",
                "card": current,
            }

        def post_merge_ci(sprint: _Sprint, production: _Production) -> dict[str, Any] | None:
            _reference, _status, current = _subject(sprint)
            if sprint[1] is None or current is None:
                return None
            watch = production.post_merge_watch(current)
            if watch is None:
                return None
            sha = str(watch.get("merge_sha") or "")[:12] or "its merge"
            base = str(watch.get("base") or "") or "the base"
            started = watch.get("started_at")
            since = f" since {sources.isoformat(float(started))}" if isinstance(started, int | float) else ""
            reason = f"{current} is merged: the dispatcher is watching the CI of {sha} on {base}{since}"
            last_state = watch.get("last_state")
            if isinstance(last_state, str) and last_state:
                reason += f" ({last_state})"
            return {
                "state": WAITING_WAITING,
                "reason": reason,
                "card": current,
            }

        def merge_ci_answered(
            sprint: _Sprint, linked: dict[str, list[dict[str, Any]]], events: list[dict[str, Any]]
        ) -> dict[str, Any] | None:
            current, card = _card_of(sprint, linked)
            if current is None or card is None or str(card.get("state") or "") != CardState.POST_MERGE_CI:
                return None
            fact = _merge_ci_result(events, current)
            if fact is None or fact["result"] == "green":
                return None
            sha = str(fact.get("merge_sha") or "")[:12] or "its merge"
            base = str(fact.get("base") or "") or "the base"
            return {
                "state": WAITING_WAITING,
                "reason": (
                    f"{current} stands in Post-merge CI: the merge CI of {sha} on {base} answered "
                    f"{fact['result']}; waiting for a manual disposition (task dispose-post-merge)"
                ),
                "card": current,
            }

        def board_settled(sprint: _Sprint, linked: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
            current, card = _card_of(sprint, linked)
            settled = _board_wait(current, card)
            return None if settled is None else _said(settled, current)

        def nothing_claimed(sprint: _Sprint, _production: _Production) -> dict[str, Any] | None:
            _reference, _status, current = _subject(sprint)
            if sprint[1] is None or current is None:
                return None
            return {
                "state": WAITING_WAITING,
                "reason": (
                    f"the dispatcher holds no record for {current}: nothing of it has been claimed yet"
                ),
                "card": current,
            }

        return read.decide(
            rule(SOURCE_SPRINTS, from_row),
            Rule(SOURCE_CARDS, (SOURCE_SPRINTS, SOURCE_CARDS), board_holds_it),
            Rule(SOURCE_CARDS, (SOURCE_SPRINTS, SOURCE_CARDS), with_the_po),
            Rule(SOURCE_LIVENESS, (SOURCE_SPRINTS, SOURCE_LIVENESS), dispatcher_holds_it),
            Rule(SOURCE_LIVENESS, (SOURCE_SPRINTS, SOURCE_LIVENESS), post_merge_ci),
            Rule(SOURCE_JOURNAL, (SOURCE_SPRINTS, SOURCE_CARDS, SOURCE_JOURNAL), merge_ci_answered),
            Rule(SOURCE_CARDS, (SOURCE_SPRINTS, SOURCE_CARDS), board_settled),
            Rule(SOURCE_LIVENESS, (SOURCE_SPRINTS, SOURCE_LIVENESS), nothing_claimed),
            blank={"state": WAITING_UNKNOWN, "reason": None, "card": None},
            narrates=("reason", "card"),
            unresolved=lambda reading: {
                "state": WAITING_UNKNOWN,
                "reason": _unsettled_reason(read, reading.source.reason),
                "card": _current_of(read),
            },
        )

    # -- the observer ------------------------------------------------------------------------

    def declaration(self, read: SourceSet) -> Section:
        """What the sprint row declares; `unknown` (never `absent`) when the board was unreadable."""
        return read.decide(
            rule(
                SOURCE_SPRINTS,
                lambda sprint: None if sprint[0] is None else _declared_observer(sprint[0]),
            ),
            blank={"state": OBSERVER_UNKNOWN, "value": None, "profile": None},
            narrates=(),
        )

    def launch(self, read: SourceSet) -> Section:
        """Whether an observer is up, from the production state read against the sprint row.

        Without the row the dispatcher's silence means nothing, so the section is unavailable rather
        than `not_started`.
        """

        def from_dispatcher(sprint: _Sprint, production: _Production) -> dict[str, Any] | None:
            row, _view = sprint
            if row is None:
                return None
            reference, status, _current = _subject(sprint)
            observer = production.observers.get(reference)
            state, reason = _launch_state(_declared_observer(row), observer, status)
            return {
                "state": state,
                "reason": reason,
                "record": (
                    None
                    if observer is None
                    else {**_observer_record(observer), "run_id": production.observer_run_id(reference)}
                ),
            }

        return read.decide(
            Rule(SOURCE_LIVENESS, (SOURCE_SPRINTS, SOURCE_LIVENESS), from_dispatcher),
            blank={"state": OBSERVER_UNAVAILABLE, "reason": None, "record": None},
            unresolved=lambda reading: {
                "state": OBSERVER_UNAVAILABLE,
                "reason": reading.source.reason or "the source that would say could not be read",
                "record": None,
            },
        )

    # -- one comment, and what happened to it ------------------------------------------------

    def comment(self, read: SourceSet, reference: str, comment_id: str) -> Section:
        """Whether the journal holds this comment on this sprint; `unknown`, never `absent`, if unreadable."""

        def from_journal(events: list[dict[str, Any]]) -> dict[str, Any] | None:
            event = _comment_event(events, reference, comment_id)
            if event is None:
                return {
                    "id": comment_id,
                    "state": COMMENT_ABSENT,
                    "occurred_at": None,
                    "role": None,
                    "reason": (f"the committed audit holds no comment {comment_id} on {reference}"),
                }
            actor = event.get("actor") if isinstance(event.get("actor"), dict) else {}
            return {
                "id": comment_id,
                "state": COMMENT_SAVED,
                "occurred_at": str(event.get("occurred_at") or "") or None,
                "role": str(actor.get("role") or "") or None,
                "reason": f"the committed audit holds this comment on {reference}",
            }

        return read.decide(
            rule(SOURCE_JOURNAL, from_journal),
            blank={
                "id": None,
                "state": COMMENT_UNKNOWN,
                "occurred_at": None,
                "role": None,
                "reason": None,
            },
            # `id` is which comment the answer would have been about, not a claim about it.
            narrates=("reason", "id"),
            unresolved=lambda reading: {
                "id": comment_id,
                "state": COMMENT_UNKNOWN,
                "occurred_at": None,
                "role": None,
                "reason": reading.source.reason,
            },
        )

    def delivery(self, read: SourceSet, reference: str, comment_id: str) -> Section:
        """Where the dispatcher's delivery machinery has got this comment to; read-only.

        A comment absent from the journal is settled without the cursors; an ended sprint is
        `not_deliverable`; otherwise the comment's journal position is placed against the
        production-state cursors. Not a semantic acknowledgement (:data:`ACCEPTANCE_NOTICE`).
        """

        def not_in_the_journal(events: list[dict[str, Any]]) -> dict[str, Any] | None:
            if _comment_event(events, reference, comment_id) is not None:
                return None
            return {
                "state": DELIVERY_UNKNOWN,
                "reason": (
                    f"the committed audit holds no comment {comment_id} on {reference}, so there is "
                    "nothing here to place against the observer's delivery cursors"
                ),
                "batch": None,
            }

        def sprint_has_ended(sprint: _Sprint, events: list[dict[str, Any]]) -> dict[str, Any] | None:
            _ref, status, _current = _subject(sprint)
            if sprint[0] is None or status not in SPRINT_TERMINAL_STATUSES:
                return None
            return {
                "state": DELIVERY_NOT_DELIVERABLE,
                "reason": (
                    f"{reference} is {status}, so no delivery batch will carry this comment: the "
                    "production tick stops the observer of a sprint that is no longer open and drops "
                    "its record. The comment is saved on the committed audit, which is what a PO "
                    "adding the outcome after the fact is doing"
                ),
                "batch": None,
            }

        def from_dispatcher(events: list[dict[str, Any]], production: _Production) -> dict[str, Any] | None:
            row = production.observers.get(reference)
            carried = (row or {}).get("delivery")
            delivery = ObserverDelivery.from_json(carried) if isinstance(carried, dict) else None
            state, reason = _delivery_state(
                events, _event_position(events, comment_id), delivery, reference=reference
            )
            return {
                "state": state,
                "reason": reason,
                "batch": None if delivery is None else _delivery_batch(delivery),
            }

        return read.decide(
            Rule(SOURCE_JOURNAL, (SOURCE_JOURNAL,), not_in_the_journal),
            # Before the dispatcher: an ended sprint's record is dropped, so the cursors would wrongly
            # answer `unknown`.
            Rule(SOURCE_SPRINTS, (SOURCE_SPRINTS, SOURCE_JOURNAL), sprint_has_ended),
            Rule(SOURCE_LIVENESS, (SOURCE_JOURNAL, SOURCE_LIVENESS), from_dispatcher),
            blank={"state": DELIVERY_UNKNOWN, "reason": None, "batch": None},
        )

    # -- one close, and what it decided ------------------------------------------------------

    def close(self, read: SourceSet, reference: str, event_id: str) -> Section:
        """What the journal records this close decided, copied from its event and never re-decided.

        An unreadable journal leaves `unknown`, never `absent`. Closed is not done: the document
        carries :data:`ummanu.sprint_close.CLOSE_NOT_DONE` beside this section.
        """

        def from_journal(events: list[dict[str, Any]]) -> dict[str, Any] | None:
            event = _close_event(events, reference, event_id)
            if event is None:
                return {
                    **_CLOSE_BLANK,
                    "id": event_id,
                    "state": CLOSE_ABSENT,
                    "reason": f"the committed audit holds no close {event_id} of {reference}",
                }
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            decisions = payload.get("decisions") if isinstance(payload.get("decisions"), dict) else {}
            actor = event.get("actor") if isinstance(event.get("actor"), dict) else {}
            return {
                "id": event_id,
                "state": CLOSE_RECORDED,
                "occurred_at": str(event.get("occurred_at") or "") or None,
                "closed_by": str(actor.get("id") or "") or None,
                "closing_reason": str(payload.get("reason") or "") or None,
                "issue_decisions": list(decisions.get("issues") or []),
                "closed_issues": list(payload.get("closed_issues") or []),
                "card_dispositions": list(decisions.get("cards") or []),
                "archived_tasks": list(payload.get("archived_tasks") or []),
                "disposed_tasks": list(payload.get("disposed_tasks") or []),
                "dod_issues": list(payload.get("dod_issues") or []),
                "closeout": _closeout_of(payload.get("closeout")),
                "reason": f"the committed audit holds this close of {reference}",
            }

        return read.decide(
            rule(SOURCE_JOURNAL, from_journal),
            blank=dict(_CLOSE_BLANK),
            # `id` names the close asked about, not a claim about it.
            narrates=("reason", "id"),
            unresolved=lambda reading: {
                **_CLOSE_BLANK,
                "id": event_id,
                "reason": reading.source.reason,
            },
        )

    def reservations(self, read: SourceSet, reference: str) -> Section:
        """Which of the sprint's declared reservations the reserved-project index still holds for it.

        Needs both the row and the index; an unreadable index is never folded into "released".
        """

        def from_index(sprint: _Sprint, index: dict[str, list[str]]) -> dict[str, Any] | None:
            row = sprint[0]
            if row is None:
                return None
            declared = [str(project) for project in row.get("reservations") or []]
            held = [project for project in declared if reference in (index.get(project) or [])]
            released = [project for project in declared if project not in held]
            return {
                "declared": declared,
                "released": released,
                "held": held,
                "reason": (
                    f"the reserved-project index still holds {', '.join(held)} for {reference}"
                    if held
                    else f"the reserved-project index holds no project for {reference}"
                ),
            }

        return read.decide(
            Rule(SOURCE_RESERVATIONS, (SOURCE_SPRINTS, SOURCE_RESERVATIONS), from_index),
            blank={"declared": None, "released": None, "held": None, "reason": None},
        )

    # -- the catalogue -----------------------------------------------------------------------

    def products(self, read: SourceSet) -> Section:
        """The products a sprint may be opened on, off the board that owns them."""
        return read.decide(
            rule(SOURCE_CATALOGUE, lambda catalogue: {"items": catalogue[0]}),
            blank={"items": None},
            narrates=(),
        )

    def issues(self, read: SourceSet) -> Section:
        """The issues a create will admit -- the open ones, each carrying the product that owns it."""
        return read.decide(
            rule(SOURCE_CATALOGUE, lambda catalogue: {"items": catalogue[1]}),
            blank={"items": None},
            narrates=(),
        )

    def projects(self, read: SourceSet) -> Section:
        """The registered projects, with the open sprint holding each one where one does."""
        return read.decide(
            rule(SOURCE_REGISTRY, lambda registry: {"items": registry}),
            blank={"items": None},
            narrates=(),
        )

    def heads(self, read: SourceSet) -> Section:
        """The head profiles this installation runs off, as a sprint may name them."""
        return read.decide(
            rule(SOURCE_HEADS, lambda registry: registry),
            blank={
                "items": None,
                # `none` (no observer) is not a profile id but is offered so clients need not know the
                # word. Product vocabulary, so present whether or not the registry answered.
                "observer": {"none": NONE_SPELLING, "default": None},
                "role_defaults": {},
                "executor_roles": list(EXECUTOR_FIELDS),
            },
            narrates=(),
        )


#: Stateless; one instance serves every call and enumeration.
SECTIONS = SprintSections()


def _said(settled: tuple[str, str], card: str | None) -> dict[str, Any]:
    return {"state": settled[0], "reason": settled[1], "card": card}


#: The close section that claims nothing; shared by every no-claim branch so none claims more.
_CLOSE_BLANK: dict[str, Any] = {
    "id": None,
    "state": CLOSE_UNKNOWN,
    "occurred_at": None,
    "closed_by": None,
    "closing_reason": None,
    "issue_decisions": None,
    "closed_issues": None,
    "card_dispositions": None,
    "archived_tasks": None,
    "disposed_tasks": None,
    "dod_issues": None,
    "closeout": None,
    "reason": None,
}


def _close_event(events: list[dict[str, Any]], reference: str, event_id: str) -> dict[str, Any] | None:
    """The committed close event of this sprint under this identifier, or nothing.

    Event id, ref and kind must all match, so one sprint is never answered with another's write.
    """
    if not event_id:
        return None
    for event in events:
        if (
            str(event.get("event_id") or "") == event_id
            and str(event.get("ref") or "") == reference
            and str(event.get("kind") or "") == SPRINT_CLOSED
        ):
            return event
    return None


def _closeout_of(plan: Any) -> dict[str, Any] | None:
    """The closeout a close recorded, as the answer carries it, or `None` when it wrote none."""
    if not isinstance(plan, dict) or not plan.get("document"):
        return None
    return {
        "document": str(plan.get("document") or ""),
        "commit": str(plan.get("commit") or "") or None,
        "written": bool(plan.get("written")),
    }


def _head_profile(profiles: dict[str, dict[str, Any]], profile: str | None, via: str) -> dict[str, Any]:
    """One role's profile joined against the registry; an unregistered profile keeps its id with
    `registered` false.
    """
    entry = profiles.get(profile) if profile else None
    return {
        "profile": profile,
        "via": via,
        "registered": entry is not None,
        "label": entry.get("label") if entry else None,
        "adapter": entry.get("adapter") if entry else None,
        "model": entry.get("model") if entry else None,
        "effort": entry.get("effort") if entry else None,
    }


def _sprint_value(sprint: dict[str, Any] | None) -> dict[str, Any] | None:
    """One sprint as a watching page reads it: what it was opened with, and where it is now."""
    if sprint is None:
        return None
    executors = sprint.get("executors")
    status = str(sprint.get("status") or "")
    return {
        "ref": str(sprint.get("ref") or ""),
        "goal": str(sprint.get("goal") or ""),
        "definition_of_done": str(sprint.get("definition_of_done") or ""),
        # Items, weights and progress, decided by the reader; a client draws them, never recounts.
        "dod": sprint["dod"],
        "status": status,
        "product": sprint.get("product"),
        "issues": sprint.get("issues"),
        "reservations": sprint.get("reservations"),
        "repositories": sprint.get("repositories") or [],
        "current_task": public_current_task(status, sprint.get("current_task")),
        "current_tasks": public_current_tasks(status, list(sprint.get("current_tasks") or [])),
        # Always both roles, each with a state; "nobody pinned" is a value, not a missing key.
        "executors": executors if isinstance(executors, dict) else stored_executors({}),
        # Null and empty for a sprint opened before these were recorded.
        "po_session": sprint.get("po_session"),
        "allowed_productions": list(sprint.get("allowed_productions") or []),
        "owner_decisions": list(sprint.get("owner_decisions") or []),
        "local_run_exceptions": sprint.get("local_run_exceptions", []),
        # The e2e run budget: `e2e: <used> of <budget>` and the cards that spent the runs.
        "e2e": sprint.get("e2e"),
        "resume": sprint.get("resume"),
        "budget": sprint.get("budget"),
        "audit": sprint.get("audit"),
    }
