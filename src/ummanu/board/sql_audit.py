"""The card audit contract, kept in `requests` and `board_events` (`docs/BOARD_STORE.md` §7.3).

`requests.request_id` is the whole installation's one namespace. A retry with the same id gets the same
answer; an id reused for a different operation or payload is refused by comparison with
`requests.intent`, which holds the record frozen at the claim. A generic stage may replace a generic
staged record, never a protocol one (`requests.protocol`, §3.9). `board_events` mirrors only records
whose `kind` is an `EventKind`; a generic record lives in its `requests` row alone.

A card effect and its claim are statements of one transaction (§7.1), so `reconcile` has nothing to
repair. A claim that `stage` or `claim` commits outside a transaction can outlive its writer, and a
staged row blocks every checkpoint: `settle_stale_staged` commits it when its effect is proven present
and otherwise refuses it in place, never applying the effect.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from typing import Any

from ummanu.board import budget_candidates, origin_outbox
from ummanu.board.audit_contract import is_protocol_event, require_claim
from ummanu.board.models import EntityKind, Event, EventKind
from ummanu.board.sql_rows import json_document, now as _now, rfc3339

#: Every `kind` a `board_events` row may carry (§3.12).
_TYPED_KINDS = frozenset(kind.value for kind in EventKind)

#: The order `events()` answers in, and the key columns of its indexes.
_CLAIM_ORDER = "settled_at, created_at, request_id"
_CLAIM_ORDER_DESC = "settled_at DESC, created_at DESC, request_id DESC"


#: How long a row may stay staged before `settle_stale_staged` settles it: far past the seconds a live
#: writer needs, short enough that the next checkpoint still publishes inside the 30-minute RPO.
STALE_STAGED_GRACE_SECONDS = 15 * 60

#: The key a refused stale row carries its refusal under, inside its own `intent`.
REFUSAL_KEY = "stale_refusal"

#: Records whose effect is the record itself, written with no board write in between: typed occurrences
#: by `EventKind`, generic records by `kind`. A generic record with `backend.revision == "not_written"`
#: is one too.
_RECORD_ONLY_TYPED = frozenset({EventKind.ATTEMPT_USAGE.value, EventKind.ATTEMPT_OUTCOME.value})
_RECORD_ONLY_GENERIC = frozenset(
    {"sprint_guard_denied", "sprint_guard_override", "outcome_round_context", "routing", "head_changed"}
)

#: The effect tables whose rows carry the `request_id` that wrote them, in the same statement as the
#: effect itself.
_CLAIMING_EFFECT_TABLES = (
    "sprint_budget_events",
    "sprint_comments",
    "sprint_decisions",
    "task_comments",
    "issue_comments",
    "product_comments",
)


def _kinds_answering(kind: str) -> set[str]:
    """Every stored `kind` a `kind=` narrowing matches: itself, and each whose action it is."""
    from ummanu.board.task_protocol.rows import _MARKER_EVENT_ACTIONS

    return {kind} | {stored for stored, action in _MARKER_EVENT_ACTIONS.items() if action == kind}


def _advisory_key(text: str) -> int:
    digest = hashlib.sha256(text.encode("utf-8")).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def _stamp(value: Any) -> str:
    if isinstance(value, datetime):
        return rfc3339(value)
    return str(value or "")


class SqlTaskAudit:
    """The audit owner of the PostgreSQL card backend. Its refusals are `TaskError`, all its callers catch."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._marker_lock_depth = threading.local()

    # --- primitives ------------------------------------------------------------------

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        return self.client._query(sql, params)

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return self.client._execute(sql, params)

    def _commit(self) -> None:
        self.client._commit_unless_nested()

    @staticmethod
    def _document(value: Any) -> dict[str, Any]:
        return json_document(value)

    def _record(self, request_id: str, status: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT intent FROM requests WHERE request_id = %s AND status = %s",
            (request_id, status),
        )
        return self._document(rows[0][0]) if rows else None

    def _owner_row(self, request_id: str) -> tuple[str, dict[str, Any]] | None:
        """The status and record of the one row that owns `request_id`, read in one statement."""
        rows = self._query("SELECT status, intent FROM requests WHERE request_id = %s", (request_id,))
        return (rows[0][0], self._document(rows[0][1])) if rows else None

    # --- the audit owner surface -------------------------------------------------------

    def committed_event(self, request_id: str) -> dict[str, Any] | None:
        return self._record(request_id, "committed")

    def pending_event(self, request_id: str) -> dict[str, Any] | None:
        return self._record(request_id, "staged")

    def event(self, request_id: str) -> dict[str, Any] | None:
        owner = self._owner_row(request_id)
        return owner[1] if owner is not None and owner[0] in {"committed", "staged"} else None

    def events(
        self,
        reference: str = "",
        *,
        kind: str = "",
        references: Iterable[str] | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Committed records in claim order, narrowed in SQL.

        `reference` and `references` match the record's `ref`, `kind` its kind or released action
        spelling (`_event_action`), and `since` keeps what settled at or after that moment. Each filter
        has its index, so a read costs its slice of the history.

        An empty `references` answers no rows but still sends a constant-cost statement, so it fails
        exactly where a read would have.
        """
        clauses, params = self._committed_filter(reference, kind=kind, references=references, since=since)
        if clauses is None:
            self._query("SELECT 1 FROM requests WHERE false")
            return []
        rows = self._query(
            f"SELECT intent FROM requests WHERE {' AND '.join(clauses)} ORDER BY {_CLAIM_ORDER}",
            tuple(params),
        )
        return [self._document(intent) for (intent,) in rows]

    @staticmethod
    def _committed_filter(
        reference: str,
        *,
        kind: str,
        references: Iterable[str] | None,
        since: datetime | None,
    ) -> tuple[list[str] | None, list[Any]]:
        clauses = ["status = 'committed'"]
        params: list[Any] = []
        if reference:
            clauses.append("ref = %s")
            params.append(reference)
        if references is not None:
            wanted = sorted({str(item) for item in references if item})
            if not wanted:
                return None, []
            clauses.append("ref = ANY(%s)")
            params.append(wanted)
        if kind:
            clauses.append("intent->>'kind' = ANY(%s)")
            params.append(sorted(_kinds_answering(kind)))
        if since is not None:
            clauses.append("settled_at >= %s")
            params.append(since)
        return clauses, params

    def events_page(self, *, end: int | None, limit: int) -> tuple[int, list[dict[str, Any]]]:
        """How many records are committed, and the ordinals `[end - limit, end)` of `events()`.

        One statement, so count and page share a snapshot: a commit in between would shift the ordinals
        and make a traversal skip or repeat a row. Read newest first, so only the page and those above
        it are fetched. `end` past the count answers no rows; the caller refuses it.
        """
        stop = "COALESCE(%s::bigint, total.n)"
        rows = self._query(
            "WITH total AS (SELECT count(*) AS n FROM requests WHERE status = 'committed') "
            "SELECT total.n, page.intent FROM total LEFT JOIN LATERAL ("
            "SELECT intent, settled_at, created_at, request_id FROM requests "
            f"WHERE status = 'committed' AND {stop} <= total.n "
            f"ORDER BY {_CLAIM_ORDER_DESC} "
            f"LIMIT GREATEST(LEAST(%s::bigint, {stop}), 0) OFFSET GREATEST(total.n - {stop}, 0)"
            ") AS page ON true "
            "ORDER BY page.settled_at, page.created_at, page.request_id",
            (end, limit, end, end),
        )
        total = int(rows[0][0])
        return total, [self._document(intent) for _total, intent in rows if intent is not None]

    def uncharged_budget_candidates(self, *, limit: int) -> list[dict[str, Any]]:
        """The oldest `limit` committed budget candidates with no committed charge, in claim order.

        `budget_candidates` defines the predicate, which must match the partial index
        `requests_budget_candidates`, and the charge id. No position is kept, so a record that commits
        late or stays unresolved is answered until it is charged.
        """
        predicate = budget_candidates.CANDIDATE_PREDICATE.replace("%", "%%")
        identity = budget_candidates.IDENTITY
        rows = self._query(
            f"SELECT intent FROM requests WHERE status = 'committed' AND {predicate} "
            f"AND {identity} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM requests AS charge "
            f"WHERE charge.request_id = %s || {identity.replace('intent', 'requests.intent')} "
            "AND charge.status = 'committed') "
            f"ORDER BY {_CLAIM_ORDER} LIMIT %s",
            (budget_candidates.CHARGE_PREFIX, max(limit, 0)),
        )
        return [self._document(intent) for (intent,) in rows]

    def pending_events(self) -> list[dict[str, Any]]:
        return [
            self._document(intent)
            for (intent,) in self._query(
                "SELECT intent FROM requests WHERE status = 'staged' ORDER BY created_at, request_id"
            )
        ]

    def status(self) -> dict[str, int | bool]:
        pending = int(self._query("SELECT count(*) FROM requests WHERE status = 'staged'")[0][0])
        return {"ok": pending == 0, "pending": pending}

    def event_id_owner(self, event_id: str) -> str | None:
        rows = self._query(
            "SELECT request_id FROM requests WHERE intent->>'event_id' = %s "
            "ORDER BY created_at, request_id LIMIT 1",
            (event_id,),
        )
        return rows[0][0] if rows else None

    @staticmethod
    def require_claim(
        existing: dict[str, Any],
        *,
        kind: str,
        reference: str | None,
        identity: dict[str, Any] | None,
    ) -> None:
        require_claim(existing, kind=kind, reference=reference, identity=identity)

    @staticmethod
    def _require_same_event(existing: dict[str, Any], event: dict[str, Any]) -> None:
        from ummanu.kernel.errors import TaskError

        if existing != event:
            raise TaskError("validation", "request id belongs to another operation or payload", 2)

    # --- ownership -------------------------------------------------------------------

    def _pending_owner(
        self, request_id: str, event: dict[str, Any] | None, *, operation: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
        """Which record owns `request_id`, over the statuses of one `requests` row."""
        owner = self._owner_row(request_id)
        if owner is None:
            return None, None, False
        status, record = owner
        if status == "committed":
            if event is not None:
                self._require_same_event(record, event)
            return record, None, False
        if status == "discarded":
            if operation == "discard":
                return None, None, False
            from ummanu.kernel.errors import TaskError

            refusal = record.get(REFUSAL_KEY)
            reason = (refusal.get("reason") if isinstance(refusal, dict) else "") or "no reason recorded"
            raise TaskError(
                "validation",
                f"request id was refused when its stale staged record was settled: {reason}",
                2,
            )
        pending = record
        if operation == "reconcile" and is_protocol_event(pending):
            self._require_same_event(pending, {})
        if event is not None and pending == event:
            return None, pending, False
        if (
            operation == "stage"
            and event is not None
            and not is_protocol_event(pending)
            and not is_protocol_event(event)
        ):
            return None, pending, True
        if operation == "discard" and event is None and not is_protocol_event(pending):
            return None, pending, False
        self._require_same_event(pending, event or {})
        raise AssertionError("unreachable")

    def _claim_row(self, request_id: str, event: dict[str, Any], *, status: str) -> None:
        """§7.1 step 1: claim the id in the one global namespace, then own it.

        `ref` is written on the replacement too: a create claims its id before it allocates the
        reference, so its first statement leaves `ref` NULL and the second one names it.
        """
        ref = str(event.get("ref") or "")
        subject = event.get("subject") if isinstance(event.get("subject"), dict) else {}
        entity_kind = str(subject.get("kind") or "card")
        self._execute(
            "INSERT INTO requests (request_id, operation, intent, status, protocol, entity_kind, "
            "ref, created_at, settled_at) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (request_id) DO UPDATE SET intent = EXCLUDED.intent, "
            # A staged record replaced by a different staged one starts its age anew, because
            # `settle_stale_staged` judges the current record. A commit keeps the claim time.
            "created_at = CASE WHEN requests.status = 'staged' AND EXCLUDED.status = 'staged' "
            "AND requests.intent IS DISTINCT FROM EXCLUDED.intent "
            "THEN EXCLUDED.created_at ELSE requests.created_at END, "
            "status = EXCLUDED.status, settled_at = EXCLUDED.settled_at, "
            "protocol = EXCLUDED.protocol, operation = EXCLUDED.operation, ref = EXCLUDED.ref",
            (
                request_id,
                str(event.get("kind") or ""),
                json.dumps(event, sort_keys=True),
                status,
                is_protocol_event(event),
                entity_kind,
                ref or None,
                _now(),
                None if status == "staged" else _now(),
            ),
        )

    def stage(self, request_id: str, event: dict[str, Any]) -> None:
        with self._locked():
            committed, pending, replace = self._pending_owner(request_id, event, operation="stage")
            if committed is not None:
                return
            if pending is not None and not replace:
                return
            self._claim_row(request_id, event, status="staged")
            self._commit()

    def claim(
        self,
        request_id: str,
        event: dict[str, Any],
        *,
        verify: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        with self._locked():
            committed, pending, _replace = self._pending_owner(request_id, event, operation="claim")
            if committed is not None:
                return committed
            if pending is not None:
                return pending
            if verify is not None:
                verify(event)
            self._claim_row(request_id, event, status="staged")
            self._commit()
            return None

    def append(self, request_id: str, event: dict[str, Any], *, restoring: bool = False) -> str:
        """Commit a record and its origin obligation in the same transaction.

        Restored history owes no new return; recovery imports the saved outbox separately.
        """
        with self._locked():
            committed, _pending, _replace = self._pending_owner(request_id, event, operation="append")
            if committed is None:
                self._claim_row(request_id, event, status="committed")
                if not restoring:
                    origin_outbox.enqueue(self, request_id, event)
                self._write_board_event(request_id, event)
                self._commit()
            return str(event["event_id"])

    def discard(self, request_id: str, event: dict[str, Any] | None = None) -> None:
        with self._locked():
            committed, pending, _replace = self._pending_owner(request_id, event, operation="discard")
            if committed is not None or pending is None:
                return
            self._execute("DELETE FROM requests WHERE request_id = %s AND status = 'staged'", (request_id,))
            self._commit()

    def reconcile(self) -> tuple[int, int]:
        """Nothing to repair: the effect and the record are one transaction (§7.1)."""
        return 0, 0

    # --- stale staged rows -----------------------------------------------------------

    def oldest_pending(self) -> dict[str, Any] | None:
        """The oldest staged row, for a gate to say what blocks it and since when."""
        rows = self._query(
            "SELECT request_id, operation, created_at FROM requests WHERE status = 'staged' "
            "ORDER BY created_at, request_id LIMIT 1"
        )
        if not rows:
            return None
        request_id, kind, created_at = rows[0]
        return {"request_id": request_id, "kind": kind, "staged_at": _stamp(created_at)}

    def settle_stale_staged(
        self, *, grace_seconds: float = STALE_STAGED_GRACE_SECONDS, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Commit or terminally refuse every row staged longer than `grace_seconds`; one outcome each.

        Each row is re-read and settled in its own transaction under the request-namespace lock, so a
        writer finishing it concurrently wins. No effect is applied: a row whose effect is not proven
        present (`_stale_verdict`) becomes `discarded` with its reason, which makes its request id
        terminal (`_pending_owner`). No id is allocated and no other `requests` row is written.
        """
        cutoff = (now or _now()).timestamp() - float(grace_seconds)
        candidates = [
            request_id
            for (request_id,) in self._query(
                "SELECT request_id FROM requests WHERE status = 'staged' "
                "AND created_at < to_timestamp(%s) ORDER BY created_at, request_id",
                (cutoff,),
            )
        ]
        outcomes: list[dict[str, Any]] = []
        for request_id in candidates:
            with self.client.transaction(), self._locked():
                rows = self._query(
                    "SELECT intent, created_at, ref FROM requests "
                    "WHERE request_id = %s AND status = 'staged' AND created_at < to_timestamp(%s) "
                    "FOR UPDATE",
                    (request_id, cutoff),
                )
                if not rows:
                    continue
                intent, created_at, ref = rows[0]
                record = self._document(intent)
                present, reason = self._stale_verdict(request_id, record)
                outcome = {
                    "request_id": request_id,
                    "kind": str(record.get("kind") or ""),
                    "ref": ref or "",
                    "staged_at": _stamp(created_at),
                    "outcome": "committed" if present else "refused",
                    "reason": reason,
                }
                if present:
                    # Only this staged row, never an upsert over an id.
                    self._execute(
                        "UPDATE requests SET status = 'committed', settled_at = %s "
                        "WHERE request_id = %s AND status = 'staged' AND created_at < to_timestamp(%s)",
                        (_now(), request_id, cutoff),
                    )
                    self._write_board_event(request_id, record)
                else:
                    self._refuse(request_id, cutoff, outcome)
            outcomes.append(outcome)
        return outcomes

    def _stale_verdict(self, request_id: str, record: dict[str, Any]) -> tuple[bool, str]:
        """Whether a stale staged record's effect is present, and the sentence that says why."""
        kind = str(record.get("kind") or "")
        backend = record.get("backend") if isinstance(record.get("backend"), dict) else {}
        if is_protocol_event(record):
            if kind in _RECORD_ONLY_TYPED:
                return True, f"{kind} is a record-only occurrence: the staged record is its whole effect"
        elif kind in _RECORD_ONLY_GENERIC or backend.get("revision") == "not_written":
            return True, f"{kind} is a record-only audit record: the staged record is its whole effect"
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        claimed = [
            table
            for table in _CLAIMING_EFFECT_TABLES
            if self._query(f"SELECT 1 FROM {table} WHERE request_id = %s LIMIT 1", (request_id,))
        ]
        compound = kind == "budget_recorded" and bool(payload.get("hard_limit_stop"))
        if claimed and not compound:
            return True, f"its effect is present: {', '.join(claimed)} holds a row claiming {request_id}"
        if kind == "budget_recorded" and not compound:
            return False, (
                "its effect is absent: a budget charge writes exactly one sprint_budget_events row "
                f"claiming its request, and none claims {request_id}"
            )
        if compound:
            return False, (
                "its effect cannot be verified: a hard-limit budget charge also stops the sprint, "
                "and the store holds no row proving that half; refused rather than guessed"
            )
        return False, (
            f"its effect cannot be verified: no row in the store claims {request_id} and a "
            f"{kind or 'record'} effect is not provable from its record; refused rather than guessed"
        )

    def _refuse(self, request_id: str, cutoff: float, outcome: dict[str, Any]) -> None:
        """Move the stale row itself to `discarded`, with the reason on that row.

        Guarded by `status = 'staged'` and the grace, so a second pass or a concurrent settler writes
        nothing.
        """
        settled = _now()
        refusal = {
            "reason": outcome["reason"],
            "staged_at": outcome["staged_at"],
            "settled_at": rfc3339(settled),
            "settled_by": "stale-audit-settlement",
        }
        self._execute(
            "UPDATE requests SET status = 'discarded', settled_at = %s, "
            "intent = intent || jsonb_build_object(%s::text, %s::jsonb) "
            "WHERE request_id = %s AND status = 'staged' AND created_at < to_timestamp(%s)",
            (settled, REFUSAL_KEY, json.dumps(refusal, sort_keys=True), request_id, cutoff),
        )

    def refusal(self, request_id: str) -> dict[str, Any] | None:
        """The refusal settlement recorded on the stale row `request_id`, if it refused it."""
        record = self._record(request_id, "discarded")
        if record is None or not isinstance(record.get(REFUSAL_KEY), dict):
            return None
        return {**record[REFUSAL_KEY], "request_id": request_id, "kind": str(record.get("kind") or "")}

    def refusals(self) -> list[dict[str, Any]]:
        """Every stale row settlement refused, oldest settlement first."""
        rows = self._query(
            "SELECT request_id FROM requests WHERE status = 'discarded' ORDER BY settled_at, request_id"
        )
        return [refusal for (request_id,) in rows if (refusal := self.refusal(request_id)) is not None]

    def _write_board_event(self, request_id: str, event: dict[str, Any]) -> None:
        """Mirror a typed occurrence into `board_events`; a generic record has no row there."""
        kind = str(event.get("kind") or "")
        if kind not in _TYPED_KINDS or not is_protocol_event(event):
            return
        try:
            typed = Event.from_record(event)
        except (TypeError, ValueError):
            return
        if self._query("SELECT 1 FROM board_events WHERE event_id = %s", (typed.event_id,)):
            return
        self._execute(
            "INSERT INTO board_events (event_id, request_id, kind, entity_kind, ref, actor_role, "
            "actor_id, head_run_ref, reason, source_state, target_state, related_refs, data, "
            "occurred_at, committed, committed_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, true, %s)",
            (
                typed.event_id,
                request_id,
                typed.kind.value,
                typed.entity_kind.value,
                typed.ref,
                typed.actor.role,
                typed.actor.id,
                typed.actor.head_run_ref,
                typed.reason,
                typed.source_state,
                typed.target_state,
                list(typed.related_refs.refs),
                json.dumps(typed.data, sort_keys=True),
                typed.occurred_at,
                _now(),
            ),
        )

    # --- locks -----------------------------------------------------------------------

    def hold_requests(self) -> None:
        """Take the lock of `_locked` for the rest of this thread's open transaction.

        No other board write then commits before it ends, so what it reads stays what it decides on.
        """
        self._execute("SELECT pg_advisory_xact_lock(%s)", (_advisory_key("ummanu.board.requests"),))

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One advisory lock over the request namespace.

        It keeps two separate claims from interleaving their read-then-write of one id; statements of
        one mutation transaction are already serialized by their row locks.
        """
        if self.client._depth:
            self.hold_requests()
            yield
            return
        key = _advisory_key("ummanu.board.requests")
        # A session-level lock belongs to one server session, so the lock, the claim and the unlock
        # stay on this thread's one pooled connection.
        with self.client._session():
            self._execute("SELECT pg_advisory_lock(%s)", (key,))
            try:
                yield
            finally:
                self._execute("SELECT pg_advisory_unlock(%s)", (key,))
                self._commit()

    @contextlib.contextmanager
    def marker_comment_lock(self, reference: str) -> Iterator[None]:
        """An advisory lock scoped to one card's marker identity, reentrant within a thread."""
        held = getattr(self._marker_lock_depth, "held", None)
        if held is None:
            held = self._marker_lock_depth.held = {}
        depth = held.get(reference, 0)
        if depth:
            held[reference] = depth + 1
            try:
                yield
            finally:
                held[reference] -= 1
            return
        key = _advisory_key(f"ummanu.board.marker:{reference}")
        in_transaction = bool(self.client._depth)
        # As in `_locked`: the session-level lock and its unlock share one pooled connection.
        with self.client._session():
            if in_transaction:
                self._execute("SELECT pg_advisory_xact_lock(%s)", (key,))
            else:
                self._execute("SELECT pg_advisory_lock(%s)", (key,))
                self._commit()
            held[reference] = 1
            try:
                yield
            finally:
                del held[reference]
                if not in_transaction:
                    self._execute("SELECT pg_advisory_unlock(%s)", (key,))
                    self._commit()

    # --- marker reservations ---------------------------------------------------------

    def pending_marker_owner(
        self, reference: str, content: str, *, request_id: str | None = None
    ) -> str | None:
        owners = self.pending_marker_owners([(reference, content, request_id or "")])
        return owners.get(request_id or "")

    def pending_marker_owners(self, candidates: Iterable[tuple[str, str, str]]) -> dict[str, str]:
        from ummanu.board.events import render_marker_comment

        wanted = {(reference, content): request_id for reference, content, request_id in candidates}
        owners: dict[str, str] = {}
        for record in self.pending_events():
            candidate = str(record.get("request_id") or "")
            identity: tuple[str, str] | None = None
            if is_protocol_event(record):
                # A staged Card event that renders no marker (a usage record, say) reserves none and
                # must not refuse the marker write that is asking.
                try:
                    event = Event.from_record(record)
                    if event.entity_kind is EntityKind.CARD:
                        identity = (event.ref, render_marker_comment(event))
                except (TypeError, ValueError):
                    continue
            else:
                payload = record.get("payload")
                if (
                    record.get("kind") == "restored_comment"
                    and isinstance(record.get("ref"), str)
                    and isinstance(payload, dict)
                    and isinstance(payload.get("restore_body"), str)
                ):
                    identity = (record["ref"], payload["restore_body"])
            request_id = wanted.get(identity) if identity is not None else None
            if request_id is not None and candidate != request_id:
                owners[request_id] = candidate
        return owners

    def _occurrence_projection_records(
        self, kinds: Iterable[str] | None = None, *, outcome_owed: bool = False
    ) -> list[tuple[dict[str, Any], bool]]:
        """The fail-closed usage projection's input: committed first, then staged.

        With `kinds`, one statement and so one snapshot of what a projection over them needs: records of
        those kinds, records sharing an `event_id` with one of them (the only cross-record conflict SQL
        does not already rule out), and with `outcome_owed` those owing an attempt outcome.
        """
        if kinds is None:
            return [(record, False) for record in self.events()] + [
                (record, True) for record in self.pending_events()
            ]
        wanted = sorted({str(kind) for kind in kinds})
        columns = "request_id, status, intent, settled_at, created_at"
        owed = (
            f" UNION ALL SELECT {columns} FROM requests WHERE status IN ('committed', 'staged') "
            "AND (intent->'data') ? 'attempt_outcome_owed'"
            if outcome_owed
            else ""
        )
        # Separate arms, each served by its own index (`requests_by_kind`, `requests_by_event_id`,
        # `requests_owing_outcome`): the planner answers a semi-join on `request_id` with a hash over
        # the whole table. A record found by two arms is kept once.
        rows = self._query(
            f"WITH own AS (SELECT {columns} FROM requests WHERE status IN ('committed', 'staged') "
            "AND intent->>'kind' = ANY(%s)) "
            "SELECT status, intent FROM ("
            f"SELECT DISTINCT ON (request_id) {columns} FROM ("
            f"SELECT {columns} FROM own"
            f" UNION ALL SELECT {columns} FROM requests WHERE status IN ('committed', 'staged') "
            "AND intent->>'event_id' = ANY(ARRAY(SELECT intent->>'event_id' FROM own))"
            + owed
            + ") AS found ORDER BY request_id) AS slice "
            f"ORDER BY status = 'staged', {_CLAIM_ORDER}",
            (wanted,),
        )
        return [(self._document(intent), status == "staged") for status, intent in rows]


__all__ = ["SqlTaskAudit"]
