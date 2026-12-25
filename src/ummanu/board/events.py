"""Typed board events stored through the audit owner of a card client."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

from ummanu.board.attempt_outcome import AttemptOutcomePayload
from ummanu.board.attempt_usage import AttemptUsagePayload
from ummanu.board.marker_payload import ReportStatus
from ummanu.board.models import MARKER_EVENT_KINDS, Event, EventKind

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class AttemptUsageOccurrence:
    """One validated usage occurrence; `pending` while its audit append is still owed."""

    request_id: str
    event: Event
    pending: bool
    _payload: AttemptUsagePayload | None = field(default=None, repr=False, compare=False)

    @property
    def payload(self) -> AttemptUsagePayload:
        """The payload the canon parsed, or one parsed here when the occurrence was built without it."""
        return self._payload or AttemptUsagePayload.from_data(self.event.data)


@dataclass(frozen=True, slots=True)
class AttemptOutcomeOccurrence:
    """One validated terminal outcome; `pending` while its audit append is still owed."""

    request_id: str
    event: Event
    pending: bool
    _payload: AttemptOutcomePayload | None = field(default=None, repr=False, compare=False)

    @property
    def payload(self) -> AttemptOutcomePayload:
        """The payload the canon parsed, or one parsed here when the occurrence was built without it."""
        return self._payload or AttemptOutcomePayload.from_data(self.event.data)


def event_id(identity: Mapping[str, Any]) -> str:
    """The id of the occurrence `identity` describes (request id, kind, subject, actor, payload).

    Recorded events keep these ids: changing the JSON spelling or the digest breaks idempotency.
    """
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return "board-event-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def render_marker_comment(event: Event) -> str:
    """Render a marker event as its Card comment; `Event` construction already validated the payload."""
    if event.kind not in MARKER_EVENT_KINDS:
        raise ValueError("event is not a Card marker occurrence")
    marker, body = event.data["marker"], event.data["body"]
    if event.kind is EventKind.CARD_REPORTED and event.data.get("status") == ReportStatus.BLOCKED:
        return f"[{marker}]\nclassification: {event.data['classification']}\n\n{body}"
    return f"[{marker}]\n{body}"


class BoardEventPending(RuntimeError):
    """The backend effect succeeded, but its durable protocol event did not."""


class BoardEventCanonUnowned(RuntimeError):
    """A typed-event canon was built without an audit owner to hold its events."""


class AnalyticsOutcomeConflict(ValueError):
    """One immutable attempt-outcome natural key was offered two payloads."""


class BoardEventCanon:
    """The typed-event facade over the audit owner of a card client's records.

    Only the caller knows which store its records live in (docs/BOARD_STORE.md §7.3), so construction
    refuses a missing owner. :meth:`events` skips generic audit records, which the owner itself reads.
    """

    def __init__(self, audit: Any) -> None:
        if audit is None:
            raise BoardEventCanonUnowned(
                "a typed board event canon needs the audit owner of its card client; it was given none"
            )
        self.audit = audit

    def stage(self, request_id: str, event: Event) -> Event:
        """Durably stage the exact event before a backend mutation begins.

        Lookup, event-id check and write happen in one hold of the audit owner's claim lock, so a second
        caller of the request id gets the event that already owns it or fails.
        """
        record = event.to_record(request_id)
        existing = self._claim(request_id, record)
        if existing is None:
            return event
        return self._typed(existing)

    def commit(self, request_id: str, event: Event) -> Event:
        """Append the staged event and clear its pending record."""
        record = event.to_record(request_id)
        self.stage(request_id, event)
        self.audit.append(request_id, record)
        return event

    def event(self, request_id: str) -> Event | None:
        record = self.audit.event(request_id)
        return None if record is None else self._typed(record)

    def committed(self, request_id: str) -> Event | None:
        record = self.audit.committed_event(request_id)
        return None if record is None else self._typed(record)

    def events(self, *, ref: str = "") -> Sequence[Event]:
        result: list[Event] = []
        for record in self.audit.events(reference=ref):
            if record.get("record_type") != Event.RECORD_TYPE:
                continue
            result.append(Event.from_record(record))
        return tuple(result)

    def attempt_usage_occurrences(self, *, ref: str = "") -> Sequence[AttemptUsageOccurrence]:
        """Committed and staged ``attempt.usage`` records as one view, read under one audit lock.

        A request id, an event id and a phase slot each name one occurrence, and a conflict raises. An
        exact committed and pending pair is one occurrence that is not pending.
        """
        records = self.audit._occurrence_projection_records((EventKind.ATTEMPT_USAGE.value,))
        by_request: dict[str, tuple[Event, AttemptUsagePayload, bool]] = {}
        request_claims: dict[str, tuple[dict[str, Any], bool]] = {}
        event_claims: dict[str, tuple[str, bool]] = {}
        phase_owners: dict[tuple[str, str, str, int, int, str], str] = {}
        order: list[str] = []
        for record, pending in records:
            usage_shaped = record.get("kind") == EventKind.ATTEMPT_USAGE.value
            request_id = record.get("request_id")
            if isinstance(request_id, str) and request_id:
                previous_claim = request_claims.get(request_id)
                if (
                    previous_claim is not None
                    and previous_claim[0] != record
                    and (previous_claim[1] or usage_shaped)
                ):
                    raise ValueError(
                        f"attempt usage request id {request_id!r} has conflicting event payloads"
                    )
                request_claims[request_id] = (
                    record,
                    usage_shaped or bool(previous_claim and previous_claim[1]),
                )
            event_id = record.get("event_id")
            if isinstance(event_id, str) and event_id and isinstance(request_id, str):
                previous_event_claim = event_claims.get(event_id)
                if (
                    previous_event_claim is not None
                    and previous_event_claim[0] != request_id
                    and (previous_event_claim[1] or usage_shaped)
                ):
                    raise ValueError(f"attempt usage event id {event_id!r} has conflicting request owners")
                event_claims[event_id] = (
                    request_id,
                    usage_shaped or bool(previous_event_claim and previous_event_claim[1]),
                )
            if not usage_shaped:
                continue
            event = self._typed(record)
            payload = AttemptUsagePayload.from_data(event.data)
            if ref and event.ref != ref:
                continue
            if not isinstance(request_id, str) or not request_id:
                raise ValueError("attempt usage occurrence has no request id")
            # The slot includes the attempt id: a gate or review stage resumed under a new attempt id
            # (`claim.continue_validation`) reviews the same round and generation again, no conflict.
            phase = (
                event.ref,
                payload.attempt_id,
                payload.role.value,
                payload.attempt,
                payload.report_generation,
                payload.phase.value,
            )
            owner = request_id
            previous_owner = phase_owners.get(phase)
            if previous_owner is not None and previous_owner != owner:
                raise ValueError(f"attempt usage phase {phase!r} has conflicting occurrence owners")
            phase_owners[phase] = owner
            existing = by_request.get(request_id)
            if existing is None:
                by_request[request_id] = (event, payload, pending)
                order.append(request_id)
                continue
            previous, previous_payload, was_pending = existing
            if previous != event or previous_payload != payload:
                raise ValueError(f"attempt usage request id {request_id!r} changed after validation")
            # One committed copy settles the occurrence even if an exact stale pending copy remains.
            by_request[request_id] = (event, payload, was_pending and pending)
        return tuple(
            AttemptUsageOccurrence(
                request_id,
                by_request[request_id][0],
                by_request[request_id][2],
                by_request[request_id][1],
            )
            for request_id in order
        )

    def attempt_outcome_occurrences(self, *, ref: str = "") -> Sequence[AttemptOutcomeOccurrence]:
        """The one staged or committed outcome of each `(card_ref, attempt_id, report_generation)`.

        A second owner of that key raises :class:`AnalyticsOutcomeConflict`, whatever its request id.
        """
        records = self.audit._occurrence_projection_records((EventKind.ATTEMPT_OUTCOME.value,))
        by_key: dict[tuple[str, str, int], tuple[str, Event, AttemptOutcomePayload, bool]] = {}
        order: list[tuple[str, str, int]] = []
        for record, pending in records:
            if record.get("kind") != EventKind.ATTEMPT_OUTCOME.value:
                continue
            event = self._typed(record)
            payload = AttemptOutcomePayload.from_data(event.data)
            if ref and event.ref != ref:
                continue
            request_id = record.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                raise AnalyticsOutcomeConflict("attempt outcome occurrence has no request id")
            key = payload.natural_key(event.ref)
            previous = by_key.get(key)
            if previous is None:
                by_key[key] = (request_id, event, payload, pending)
                order.append(key)
                continue
            previous_request, previous_event, previous_payload, previous_pending = previous
            if previous_request != request_id or previous_event != event or previous_payload != payload:
                raise AnalyticsOutcomeConflict(
                    f"attempt outcome natural key {key!r} has conflicting payloads"
                )
            by_key[key] = (
                request_id,
                previous_event,
                previous_payload,
                previous_pending and pending,
            )
        return tuple(
            AttemptOutcomeOccurrence(by_key[key][0], by_key[key][1], by_key[key][3], by_key[key][2])
            for key in order
        )

    def attempt_outcome_effects(self) -> Sequence[Event]:
        """Committed effects that owe an attempt outcome no committed outcome settles.

        Reads only the outcome and `attempt_outcome_owed` records, never live Card state or the whole
        audit.
        """
        records = self.audit._occurrence_projection_records(
            (EventKind.ATTEMPT_OUTCOME.value,), outcome_owed=True
        )
        committed_keys: set[tuple[str, str, int]] = set()
        for record, pending in records:
            if pending or record.get("kind") != EventKind.ATTEMPT_OUTCOME.value:
                continue
            event = self._typed(record)
            payload = AttemptOutcomePayload.from_data(event.data)
            committed_keys.add(payload.natural_key(event.ref))

        effects: list[Event] = []
        seen: set[str] = set()
        for record, pending in records:
            if pending:
                continue
            data = record.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("attempt_outcome_owed"), dict):
                continue
            event = self._typed(record)
            obligation = data["attempt_outcome_owed"]
            try:
                key = (
                    str(obligation["card_ref"]),
                    str(obligation["attempt_id"]),
                    int(obligation["report_generation"]),
                )
            except (KeyError, TypeError, ValueError):
                # A malformed obligation stays owed, so it surfaces instead of vanishing.
                key = None
            if key is not None and key in committed_keys:
                continue
            if event.event_id in seen:
                continue
            seen.add(event.event_id)
            effects.append(event)
        return tuple(effects)

    def _claim(self, request_id: str, record: dict[str, Any]) -> dict[str, Any] | None:
        from ummanu.kernel.errors import TaskError

        try:
            return self.audit.claim(request_id, record, verify=self._require_unclaimed_event_id)
        except TaskError as exc:
            if exc.code != "validation":
                raise
            # A TaskError would leak the task command's exit-code protocol into board callers.
            raise ValueError(exc.message) from None

    def _require_unclaimed_event_id(self, record: dict[str, Any]) -> None:
        """Refuse a second occurrence under one event id; runs inside the claim lock, so it cannot race."""
        event_id = record.get("event_id")
        owner = self.audit.event_id_owner(str(event_id))
        if owner is not None and owner != record.get("request_id"):
            raise ValueError(f"event id {event_id!r} already belongs to another request")

    @staticmethod
    def _typed(record: dict[str, Any]) -> Event:
        if record.get("record_type") != Event.RECORD_TYPE:
            raise ValueError("request id belongs to a released generic audit record")
        return Event.from_record(record)


class MutationEventTransaction:
    """Stage, effect, then commit one protocol mutation with fail-closed audit.

    ``effect`` issues the one backend effect and may raise only while nothing was applied: only then is
    the staged record discarded. A verification read belongs in ``confirm``, because a read that fails
    after a completed write does not prove the write did not happen. ``finish`` is the remaining
    idempotent backend work, run before the event commits. A failure after ``effect`` raises
    :class:`BoardEventPending` and leaves the pending record for recovery.
    """

    def __init__(self, canon: BoardEventCanon, *, request_id: str, event: Event) -> None:
        self.canon = canon
        self.request_id = request_id
        self.event = event

    def execute(
        self,
        effect: Callable[[], Any],
        *,
        confirm: Callable[[], T],
        finish: Callable[[T], None] | None = None,
    ) -> T:
        committed = self.canon.committed(self.request_id)
        if committed is not None:
            self._require_same_event(committed)
            # A no-op for the exact committed event that still passes the canon's locked ownership gate.
            self._commit_or_raise()
            # A committed event proves `finish` completed, so the backend is owed nothing.
            return confirm()

        pending = self.canon.event(self.request_id)
        if pending is not None:
            self._require_same_event(pending)
            # The effect may have run: never run it again, and never settle the record unconfirmed.
            result = self._confirm_or_raise(
                confirm,
                "pending backend effect is unconfirmed; protocol event repair is required",
            )
            self._finish_or_raise(finish, result)
            self._commit_or_raise()
            return result

        self.canon.stage(self.request_id, self.event)
        try:
            effect()
        except Exception:
            # The only correct discard: `effect` raised, so by its contract nothing was applied.
            self.canon.audit.discard(self.request_id, self.event.to_record(self.request_id))
            raise
        # The effect completed: from here the record survives every outcome.
        result = self._confirm_or_raise(
            confirm,
            "backend effect completed but is unconfirmed; protocol event repair is required",
        )
        self._finish_or_raise(finish, result)
        self._commit_or_raise()
        return result

    def _confirm_or_raise(self, confirm: Callable[[], T], message: str) -> T:
        try:
            return confirm()
        except Exception as exc:
            raise BoardEventPending(message) from exc

    def _finish_or_raise(self, finish: Callable[[T], None] | None, result: T) -> None:
        if finish is None:
            return
        try:
            finish(result)
        except Exception as exc:
            raise BoardEventPending(
                "backend write committed; board cleanup and its protocol event repair are required"
            ) from exc

    def _commit_or_raise(self) -> None:
        try:
            self.canon.commit(self.request_id, self.event)
        except OSError as exc:
            raise BoardEventPending(
                "backend write committed; board protocol event repair is required"
            ) from exc

    def _require_same_event(self, existing: Event) -> None:
        if existing != self.event:
            raise ValueError("request id belongs to another operation or payload")
