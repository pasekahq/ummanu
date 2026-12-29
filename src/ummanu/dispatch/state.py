"""State helpers for the production dispatcher."""

from __future__ import annotations

import copy
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Self

from ummanu.board.models import CardState
from ummanu.dispatch.types import DispatcherError
from ummanu.dispatch.worker_lifecycle import (
    StaleRound,
    WorkerContinuation,
    WorkerContinuationLiveness,
    WorkerReportNudge,
)
from ummanu.routing_journal import RoutingHeadSnapshot
from ummanu.runtime.head import HeadRun
from ummanu.runtime.tui_delivery import DeliveryEvidence

# `VitalityEpisode` is imported at call time (`_vitality_episode_from_json`): its module reaches back
# into this one through `watchdog`, so an eager import would close a cycle.

if TYPE_CHECKING:
    from ummanu.dispatch.gate_receipt import GateReceipt
    from ummanu.dispatch.head_vitality_episode import VitalityEpisode

# Claim skips: the pass records one for a Ready card and goes on to the next.
CLAIM_SKIP_HEAD_UNAVAILABLE = "head-unavailable"
CLAIM_SKIP_RESOURCE_NOT_READY = "resource-not-ready"
CLAIM_SKIP_FAILOVER_COLLAPSE = "failover-collapses-roles"
# The project's remote did not answer the bounded Git access preflight. That proves nothing about the
# credential, so the card stays Ready instead of being blocked.
CLAIM_SKIP_GIT_ACCESS_UNREACHABLE = "project-git-access-unreachable"
# A code card of no sprint whose project's sprint reservations could not be verified. Nothing is
# written: the Blocked move would meet the same unverifiable index at the write guard.
CLAIM_SKIP_SPRINT_RESERVATION_UNVERIFIABLE = "sprint-reservation-unverifiable"
# A previous head of the card could not be confirmed stopped, so no new head may share its checkout.
CLAIM_SKIP_OLD_HEAD_STOP_UNCONFIRMED = "old-head-stop-unconfirmed"
CLAIM_SKIP_ACTIONS = frozenset(
    {
        CLAIM_SKIP_HEAD_UNAVAILABLE,
        CLAIM_SKIP_RESOURCE_NOT_READY,
        CLAIM_SKIP_FAILOVER_COLLAPSE,
        CLAIM_SKIP_GIT_ACCESS_UNREACHABLE,
        CLAIM_SKIP_SPRINT_RESERVATION_UNVERIFIABLE,
        CLAIM_SKIP_OLD_HEAD_STOP_UNCONFIRMED,
    }
)


class OutcomeTerminalPath(str, Enum):
    """Whether a terminal effect follows the round's accepted worker report.

    Independent of the report handoff, which may be unavailable exactly when the terminal effect must
    say that its forward lineage is incomplete.
    """

    NO_ACCEPTED_REPORT = "no_accepted_report"
    FOLLOWS_ACCEPTED_REPORT = "follows_accepted_report"


# `rejected_failure_reason` of a checkout a red review rejected. A mechanical gate's rejection is
# `substantive` too, so only the reason tells them apart.
REVIEW_REJECTION_REASON = "red-review"


def outcome_terminal_path(value: Any, *, state: str) -> OutcomeTerminalPath:
    """Read the durable path, conservatively classifying records without one."""
    if value in {path.value for path in OutcomeTerminalPath}:
        return OutcomeTerminalPath(str(value))
    if value not in (None, ""):
        raise DispatcherError("invalid_outcome_terminal_path", f"unknown outcome terminal path {value!r}")
    # A record without the field may already have accepted a report. Its dispatcher-owned state decides,
    # never a source-handoff or marker lookup.
    if state in {"validate", "ci", "review", "review_starting", "reviewing", "assessment"}:
        return OutcomeTerminalPath.FOLLOWS_ACCEPTED_REPORT
    return OutcomeTerminalPath.NO_ACCEPTED_REPORT


def is_claim_skip(outcome: dict[str, Any]) -> bool:
    """Whether a claim outcome is "not this card, next card" rather than the pass's answer."""
    return str(outcome.get("action") or "") in CLAIM_SKIP_ACTIONS


@dataclass(frozen=True)
class GatePrAuthorship:
    """The exact pull-request text identity the gate is allowed to refresh."""

    number: int
    digest: str
    sent: str = ""

    @classmethod
    def from_json(cls, payload: Any) -> GatePrAuthorship | None:
        if isinstance(payload, cls):
            return payload
        if not isinstance(payload, dict):
            return None
        try:
            number = int(payload.get("number") or 0)
        except (TypeError, ValueError):
            return None
        digest = str(payload.get("digest") or "")
        if number <= 0 or not digest:
            return None
        return cls(number=number, digest=digest, sent=str(payload.get("sent") or ""))

    def to_json(self) -> dict[str, Any]:
        return {"number": self.number, "digest": self.digest, "sent": self.sent}


@dataclass(frozen=True)
class GatePublishedRef:
    """The remote branch/object pair last published by the gate itself."""

    branch: str
    sha: str

    @classmethod
    def from_json(cls, payload: Any) -> GatePublishedRef | None:
        if isinstance(payload, cls):
            return payload
        if not isinstance(payload, dict):
            return None
        branch = str(payload.get("branch") or "")
        if not branch:
            return None
        return cls(branch=branch, sha=str(payload.get("sha") or ""))

    def to_json(self) -> dict[str, Any]:
        return {"branch": self.branch, "sha": self.sha}


class _PersistedMapping(dict[str, Any]):
    """A raw shallow mapping kept as persisted; subclasses own their typed-view policy."""

    __slots__ = ()

    def __init__(self, value: Any = None) -> None:
        typed = value if isinstance(value, self._value_type()) else None
        if typed is not None:
            payload = self._typed_json(typed)
        elif isinstance(value, dict):
            payload = dict(value)
        else:
            payload = {}
        # Fill the mapping before parsing: parser normalization must never rewrite durable keys.
        dict.__init__(self, payload)
        self._cache_view(typed, payload)

    @staticmethod
    def _value_type() -> type[Any]:
        raise NotImplementedError

    @staticmethod
    def _typed_json(typed: Any) -> dict[str, Any]:
        return typed.to_json()

    def _cache_view(self, typed: Any, payload: dict[str, Any]) -> None:
        # Live views parse on property access, including empty mappings.
        pass

    @classmethod
    def from_value(cls, value: Any) -> Self:
        if isinstance(value, cls):
            return value
        return cls(value)

    def to_json(self) -> dict[str, Any]:
        return dict(self)


class PersistedGateReceipt(_PersistedMapping):
    """One durable exact-SHA gate receipt with an exact compatibility projection."""

    __slots__ = ("_receipt",)

    @staticmethod
    def _value_type() -> type[GateReceipt]:
        # Lazy to avoid state -> gate_receipt -> helpers -> state at import time.
        from ummanu.dispatch.gate_receipt import GateReceipt

        return GateReceipt

    @staticmethod
    def _typed_json(typed: Any) -> dict[str, Any]:
        return typed.as_dict()

    def _cache_view(self, typed: GateReceipt | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            typed = self._value_type().accept(payload, current_sha=str(payload.get("validated_sha") or ""))
        self._receipt = typed

    @property
    def receipt(self) -> GateReceipt | None:
        return self._receipt


class PersistedGatePrAuthorship(_PersistedMapping):
    """Durable PR authorship with a canonical typed view and unchanged JSON."""

    __slots__ = ("_authorship",)

    @staticmethod
    def _value_type() -> type[GatePrAuthorship]:
        return GatePrAuthorship

    def _cache_view(self, typed: GatePrAuthorship | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            typed = GatePrAuthorship.from_json(payload)
        self._authorship = typed

    @property
    def authorship(self) -> GatePrAuthorship | None:
        return self._authorship


class PersistedGatePublishedRef(_PersistedMapping):
    """Durable publication lease with a canonical typed view and unchanged JSON."""

    __slots__ = ("_published_ref",)

    @staticmethod
    def _value_type() -> type[GatePublishedRef]:
        return GatePublishedRef

    def _cache_view(self, typed: GatePublishedRef | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            typed = GatePublishedRef.from_json(payload)
        self._published_ref = typed

    @property
    def published_ref(self) -> GatePublishedRef | None:
        return self._published_ref


class PersistedDeliveryEvidence(_PersistedMapping):
    """Durable prompt-delivery evidence with a typed view and exact historical mapping."""

    __slots__ = ("_evidence",)

    @staticmethod
    def _value_type() -> type[DeliveryEvidence]:
        return DeliveryEvidence

    def _cache_view(self, typed: DeliveryEvidence | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            typed = DeliveryEvidence.from_json(payload)
        self._evidence = typed

    @property
    def evidence(self) -> DeliveryEvidence | None:
        return self._evidence


@dataclass(frozen=True)
class LaunchDelivery:
    """Typed view of the retry/delivery receipt nested inside one launch intent."""

    state: str = ""
    receipt: str = ""
    attempts: int = 0
    next_at: float = 0.0
    evidence: DeliveryEvidence | None = None

    @classmethod
    def from_json(cls, payload: Any) -> LaunchDelivery | None:
        if isinstance(payload, cls):
            return payload
        if not isinstance(payload, dict) or not payload:
            return None
        try:
            attempts = int(payload.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        try:
            next_at = float(payload.get("next_at") or 0.0)
        except (TypeError, ValueError):
            next_at = 0.0
        evidence_payload = payload.get("evidence")
        evidence = (
            DeliveryEvidence.from_json(evidence_payload) if isinstance(evidence_payload, dict) else None
        )
        return cls(
            state=str(payload.get("state") or ""),
            receipt=str(payload.get("receipt") or ""),
            attempts=attempts,
            next_at=next_at,
            evidence=evidence,
        )

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.state:
            payload["state"] = self.state
        if self.receipt:
            payload["receipt"] = self.receipt
        if self.attempts:
            payload["attempts"] = self.attempts
        if self.next_at:
            payload["next_at"] = self.next_at
        if self.evidence is not None:
            payload["evidence"] = self.evidence.to_json()
        return payload


@dataclass(frozen=True)
class LaunchIntent:
    """Canonical in-memory value for one crash-recoverable worker/reviewer launch."""

    role: str
    action: str = ""
    head: str = ""
    workspace: str = ""
    pid_file: str = ""
    run_id: str = ""
    task: str = ""
    attempt_id: str = ""
    round_number: int = 0
    opens_round: bool = False
    respawns: int = 0
    at: float = 0.0
    handle: str = ""
    leaf: str = ""
    routing_run: RoutingHeadSnapshot | None = None
    head_run: HeadRun | None = None
    delivery: LaunchDelivery | None = None
    launched: bool = False
    aborted: bool = False

    @classmethod
    def from_json(cls, payload: Any) -> LaunchIntent | None:
        if isinstance(payload, cls):
            return payload
        if not isinstance(payload, dict):
            return None
        role = str(payload.get("role") or "")
        if not role:
            return None
        try:
            round_number = int(payload.get("round") or 0)
        except (TypeError, ValueError):
            round_number = 0
        try:
            respawns = int(payload.get("respawns") or 0)
        except (TypeError, ValueError):
            respawns = 0
        try:
            launched_at = float(payload.get("at") or 0.0)
        except (TypeError, ValueError):
            launched_at = 0.0

        routing_run: RoutingHeadSnapshot | None = None
        raw_run = payload.get("run")
        if isinstance(raw_run, dict) and raw_run:
            try:
                routing_run = RoutingHeadSnapshot.from_json(raw_run)
            except (KeyError, TypeError, ValueError):
                routing_run = None

        head_run: HeadRun | None = None
        raw_head_run = payload.get("head_run")
        if isinstance(raw_head_run, dict) and raw_head_run:
            try:
                head_run = HeadRun.from_json(raw_head_run)
            except (KeyError, RuntimeError, TypeError, ValueError):
                head_run = None

        return cls(
            role=role,
            action=str(payload.get("action") or ""),
            head=str(payload.get("head") or ""),
            workspace=str(payload.get("workspace") or ""),
            pid_file=str(payload.get("pid_file") or ""),
            run_id=str(payload.get("run_id") or ""),
            task=str(payload.get("task") or ""),
            attempt_id=str(payload.get("attempt_id") or ""),
            round_number=round_number,
            opens_round=bool(payload.get("opens_round", False)),
            respawns=respawns,
            at=launched_at,
            handle=str(payload.get("handle") or ""),
            leaf=str(payload.get("leaf") or ""),
            routing_run=routing_run,
            head_run=head_run,
            delivery=LaunchDelivery.from_json(payload.get("delivery")),
            launched=bool(payload.get("launched", False)),
            aborted=bool(payload.get("aborted", False)),
        )

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role,
            "action": self.action,
            "head": self.head,
            "workspace": self.workspace,
            "pid_file": self.pid_file,
            "run_id": self.run_id,
            "task": self.task,
            "attempt_id": self.attempt_id,
            "round": self.round_number,
            "opens_round": self.opens_round,
            "respawns": self.respawns,
            "at": self.at,
        }
        if self.handle:
            payload["handle"] = self.handle
        if self.leaf:
            payload["leaf"] = self.leaf
        if self.routing_run is not None:
            payload["run"] = self.routing_run.to_json()
        if self.head_run is not None:
            payload["head_run"] = self.head_run.to_json()
        if self.delivery is not None:
            payload["delivery"] = self.delivery.to_json()
        if self.launched:
            payload["launched"] = True
        if self.aborted:
            payload["aborted"] = True
        return payload


class PersistedLaunchIntent(_PersistedMapping):
    """Durable launch intent with a typed view and exact historical JSON projection."""

    @staticmethod
    def _value_type() -> type[LaunchIntent]:
        return LaunchIntent

    @property
    def intent(self) -> LaunchIntent | None:
        # Launch recovery still writes this mapping in place: parse on access so the view cannot go stale.
        return LaunchIntent.from_json(self)


@dataclass(frozen=True)
class HeadlessRecoveryEpisode:
    """One durable episode where an active card has no worker identity to recover from."""

    since: float = 0.0
    comment_baseline: int = 0
    record_state: str = ""
    handle_known: bool = False
    heartbeat: str = ""
    workspace: str = ""
    branch: str = ""
    expected_branch: str = ""
    dirty: bool | None = None
    candidate_sha: str = ""
    report_generation: int = 0
    recovery_error: str = ""

    @classmethod
    def from_json(cls, payload: Any) -> HeadlessRecoveryEpisode | None:
        if isinstance(payload, cls):
            return payload
        if not isinstance(payload, dict) or not payload:
            return None
        try:
            since = float(payload.get("since") or 0.0)
        except (TypeError, ValueError):
            since = 0.0
        try:
            comment_baseline = int(payload.get("comment_baseline") or 0)
        except (TypeError, ValueError):
            comment_baseline = 0
        try:
            report_generation = int(payload.get("report_generation") or 0)
        except (TypeError, ValueError):
            report_generation = 0
        dirty_value = payload.get("dirty")
        dirty = dirty_value if isinstance(dirty_value, bool) else None
        return cls(
            since=since,
            comment_baseline=comment_baseline,
            record_state=str(payload.get("record_state") or ""),
            handle_known=bool(payload.get("handle_known", False)),
            heartbeat=str(payload.get("heartbeat") or ""),
            workspace=str(payload.get("workspace") or ""),
            branch=str(payload.get("branch") or ""),
            expected_branch=str(payload.get("expected_branch") or ""),
            dirty=dirty,
            candidate_sha=str(payload.get("candidate_sha") or ""),
            report_generation=report_generation,
            recovery_error=str(payload.get("recovery_error") or ""),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "since": self.since,
            "comment_baseline": self.comment_baseline,
            "record_state": self.record_state,
            "handle_known": self.handle_known,
            "heartbeat": self.heartbeat,
            "workspace": self.workspace,
            "branch": self.branch,
            "expected_branch": self.expected_branch,
            "dirty": self.dirty,
            "candidate_sha": self.candidate_sha,
            "report_generation": self.report_generation,
            "recovery_error": self.recovery_error,
        }


class PersistedHeadlessRecoveryEpisode(_PersistedMapping):
    """Durable headless recovery state with a canonical typed view."""

    @staticmethod
    def _value_type() -> type[HeadlessRecoveryEpisode]:
        return HeadlessRecoveryEpisode

    @property
    def episode(self) -> HeadlessRecoveryEpisode | None:
        # Recovery annotates the episode in place with its final refusal: parse on access.
        return HeadlessRecoveryEpisode.from_json(self)


class PersistedHeadRun(_PersistedMapping):
    """One durable lifecycle HeadRun with an exact compatibility projection.

    The mapping keeps the released JSON for the callers that read it. `run` is the typed value, or None
    for a payload without the complete HeadRun schema: missing identity fields are never invented.
    """

    __slots__ = ("_run",)

    @staticmethod
    def _value_type() -> type[HeadRun]:
        return HeadRun

    def _cache_view(self, typed: HeadRun | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            try:
                typed = HeadRun.from_json(payload)
            except (KeyError, RuntimeError, TypeError, ValueError):
                typed = None
        self._run = typed

    @property
    def run(self) -> HeadRun | None:
        """The canonical lifecycle value when this record has the complete modern schema."""
        return self._run


class PersistedRoutingHeadSnapshot(_PersistedMapping):
    """One durable routing snapshot with an exact compatibility projection.

    Empty means no snapshot. A partial mapping stays readable: `from_json` normalizes only the typed view,
    and `to_json` returns the exact keys that were loaded.
    """

    __slots__ = ("_snapshot",)

    @staticmethod
    def _value_type() -> type[RoutingHeadSnapshot]:
        return RoutingHeadSnapshot

    def _cache_view(self, typed: RoutingHeadSnapshot | None, payload: dict[str, Any]) -> None:
        if typed is None and payload:
            try:
                typed = RoutingHeadSnapshot.from_json(payload)
            except (KeyError, TypeError, ValueError):
                typed = None
        self._snapshot = typed

    @property
    def snapshot(self) -> RoutingHeadSnapshot | None:
        """The canonical routing value when this record carries a snapshot."""
        return self._snapshot


@dataclass
class PoSubmission:
    """A `decision`/`operation` card handed to its sprint's PO session; `kind` is empty on any other card.

    The request ids are derived at claim from the card ref and the claim attempt and never change: an
    unanswered resolve or submit is repeated under its id, because a fresh one can open a second PO
    session. The input text is frozen when first composed, since a submit id is bound to its exact text.
    """

    kind: str = ""
    sprint_ref: str = ""
    session_request_id: str = ""
    submit_request_id: str = ""
    complete_request_id: str = ""
    # The id the input offers the PO for `task handover`; empty on a record written without it.
    handover_request_id: str = ""
    # The resolve's answer: the session, and whether the service opened it (`created`) or the sprint
    # already recorded it (`recorded`).
    session_id: str = ""
    session_outcome: str = ""
    text: str = ""
    # The card facts submitted beside the text and frozen with it: the service binds the submit id to
    # both. Empty on a record written without them.
    card: dict[str, Any] = field(default_factory=dict)
    # The submit's answer: accepted, and the turn it became once the service has claimed it.
    submitted: bool = False
    seq: int | None = None
    # Consecutive resolve/submit calls the service did not answer, and what the last one said.
    unanswered: int = 0
    last_error: str = ""
    # The latest follow-up input carrying the owner's answer to a card the PO handed over: the owner
    # comment's event id, the request id derived from the card ref and that event id, the frozen text,
    # and whether the service accepted it.
    owner_event_id: str = ""
    owner_request_id: str = ""
    owner_text: str = ""
    owner_submitted: bool = False

    def __bool__(self) -> bool:
        return bool(self.kind)

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "sprint_ref": self.sprint_ref,
            "session_request_id": self.session_request_id,
            "submit_request_id": self.submit_request_id,
            "complete_request_id": self.complete_request_id,
            "handover_request_id": self.handover_request_id,
            "session_id": self.session_id,
            "session_outcome": self.session_outcome,
            "text": self.text,
            "card": dict(self.card),
            "submitted": self.submitted,
            "seq": self.seq,
            "unanswered": self.unanswered,
            "last_error": self.last_error,
            "owner_event_id": self.owner_event_id,
            "owner_request_id": self.owner_request_id,
            "owner_text": self.owner_text,
            "owner_submitted": self.owner_submitted,
        }

    @classmethod
    def from_json(cls, payload: Any) -> PoSubmission:
        if not isinstance(payload, dict):
            return cls()
        seq = payload.get("seq")
        return cls(
            kind=str(payload.get("kind") or ""),
            sprint_ref=str(payload.get("sprint_ref") or ""),
            session_request_id=str(payload.get("session_request_id") or ""),
            submit_request_id=str(payload.get("submit_request_id") or ""),
            complete_request_id=str(payload.get("complete_request_id") or ""),
            handover_request_id=str(payload.get("handover_request_id") or ""),
            session_id=str(payload.get("session_id") or ""),
            session_outcome=str(payload.get("session_outcome") or ""),
            text=str(payload.get("text") or ""),
            card=dict(payload["card"]) if isinstance(payload.get("card"), dict) else {},
            submitted=bool(payload.get("submitted", False)),
            seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
            unanswered=int(payload.get("unanswered") or 0),
            last_error=str(payload.get("last_error") or ""),
            owner_event_id=str(payload.get("owner_event_id") or ""),
            owner_request_id=str(payload.get("owner_request_id") or ""),
            owner_text=str(payload.get("owner_text") or ""),
            owner_submitted=bool(payload.get("owner_submitted", False)),
        )


@dataclass(frozen=True)
class ActivationRecovery:
    """The refused release's exact facts and board requests, owed until terminal settlement."""

    facts: dict[str, Any]
    operation: dict[str, Any]
    comment_request_id: str
    block_request_id: str
    step: str

    def to_json(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "facts": self.facts,
                "operation": self.operation,
                "comment_request_id": self.comment_request_id,
                "block_request_id": self.block_request_id,
                "step": self.step,
            }
        )

    @classmethod
    def from_json(cls, payload: Any) -> ActivationRecovery | None:
        if payload is None:
            return None
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("facts"), dict)
            or not isinstance(payload.get("operation"), dict)
            or not payload["operation"].get("request_id")
            or any(
                not isinstance(payload.get(key), str) or not payload[key]
                for key in ("comment_request_id", "block_request_id", "step")
            )
        ):
            raise DispatcherError(
                "invalid_activation_recovery", "invalid persisted release activation recovery"
            )
        return cls(**copy.deepcopy(payload))


@dataclass
class DispatcherRecord:
    worker: str
    workspace: str
    handle: str
    head: str
    review_head: str
    attempt_id: str
    comment_baseline: int
    review_baseline: int
    state: str
    claimed_at: float
    activation_recovery: ActivationRecovery | None = None
    # The head each role preferred at claim, set only when the claim fell back from it down the canon's
    # chain. A claim-time fact: `role_defaults` may be repointed while the attempt runs.
    preferred_head: str = ""
    preferred_review_head: str = ""
    # Durable report round: advances only when a new round opens, never on respawn.
    report_generation: int = 0
    # One validated policy per role round, persisted before packet rendering and launch.
    worker_local_run_snapshot: dict[str, Any] = field(default_factory=dict)
    review_local_run_snapshot: dict[str, Any] = field(default_factory=dict)
    # Frozen when a worker report is accepted, before any source handoff is consulted, so losing the
    # handoff cannot redefine the path of a later terminal effect.
    outcome_terminal_path: OutcomeTerminalPath = OutcomeTerminalPath.NO_ACCEPTED_REPORT
    # The observer decision that opened round `report_generation`, empty when none did. Frozen in the
    # same write as the generation: a decision recorded while the round runs must not replace its
    # instruction. Assigned whenever a red transition opens a round, so no stale decision is inherited.
    report_decision: str = ""
    # That decision's canonical source, frozen with the generation; empty in released records.
    report_decision_id: str = ""
    # The revision-bound protocol prerequisites that opened this round, written only after the observer
    # declaration was resolved through the ownership registry.
    report_protocol_prerequisites: tuple[str, ...] = ()
    # Mechanical validation gate: "" or "green" for the current code state. Every fresh entry to validate
    # resets it, except an observer-directed report-only research continuation whose accepted receipt still
    # names its unchanged candidate. `gate_pending_since` is when a CI rollup first went non-terminal and
    # drives the pending watchdog.
    gate_state: str = ""
    gate_pending_since: float = 0.0
    # SHA-bound receipt of the last green gate: evidence, not a cache key. Release re-runs the gate
    # immediately before merge.
    gate_attestation: PersistedGateReceipt = field(default_factory=PersistedGateReceipt)
    # Comment effects, frozen apart from the latest receipt and keyed by full receipt semantics and
    # delivery context. The original bytes are saved before the write.
    gate_attestation_effects: dict[str, Any] = field(default_factory=dict)
    gate_attestation_failure: dict[str, Any] = field(default_factory=dict)
    # Consecutive times the gate backend did not answer, and the last failure. It decides nothing about
    # the card and is retried; only the exhausted count blocks. Any answer resets both.
    gate_transport_failures: int = 0
    gate_transport_error: str = ""
    # When GitHub began rate limiting the gate: the wait is bounded by time and leaves the count above
    # alone. Reset with it.
    gate_rate_limited_since: float = 0.0
    # A rerun request has the same transport ceiling but its own count, so rereading the red result does
    # not erase an unanswered rerun POST.
    gate_rerun_transport_failures: int = 0
    gate_rerun_transport_error: str = ""
    # Recovery of a classified CI-service red, bounded separately from transport retries and anchored to
    # the SHA and the exact Actions run that was rerun: a rework starts clean, while an unchanged checkout
    # cannot spin on the old terminal check-run.
    gate_infrastructure_reruns_sha: str = ""
    gate_infrastructure_reruns: int = 0
    gate_infrastructure_rerun_run_id: str = ""
    gate_infrastructure_rerun_reason: str = ""
    # Gate-authored PR identity lives outside the editable PR text; without it a refresh is forbidden.
    gate_pr_authorship: PersistedGatePrAuthorship = field(default_factory=PersistedGatePrAuthorship)
    # The card branch and object id the gate last published: the lease that fences its next rewrite of
    # that ref. A remote sitting anywhere else is a foreign push the gate refuses to clobber.
    gate_published_ref: PersistedGatePublishedRef = field(default_factory=PersistedGatePublishedRef)
    # The pull request base repair under way: its `number` and the `base` it had. Empty is none.
    gate_retarget: dict[str, Any] = field(default_factory=dict)
    # The merge this release asked the remote for: its exact `sha`, the count of `attempts` and, once
    # GitHub accepted the merge command, `accepted_at`. Written before the request, so a later tick can
    # ask whether that merge landed.
    release_merge_intent: dict[str, Any] = field(default_factory=dict)
    # The last checkout a mechanical gate or red review rejected in this attempt, classified from the
    # structured result before any card comment. A same-SHA report may retry the gate after an
    # infrastructure red; any other returns to rework once before escalating.
    rejected_sha: str = ""
    rejected_failure_class: str = "substantive"
    rejected_failure_reason: str = ""
    # The suite evidence artifacts a red gate comment was rendered from: run_id, suite, artifact.
    rejected_gate_evidence: list[dict[str, str]] = field(default_factory=list)
    rejected_done_reports: int = 0
    # When a done report was bounced back to a worker head that has not answered yet. A declared input of
    # the vitality reducer: with an ended turn and no progress since, it is an explicit stall signal.
    # Cleared when a report is accepted or a replacement head that never saw the rejection takes over.
    worker_answer_owed_since: float = 0.0
    # Transient, never serialized: which command the predecessor was stopped in. `_respawn_wait` sets it
    # for its one bring-up and clears it, so no later rework, review or restart can render a stale one.
    respawn_interrupted_command: str = field(default="", compare=False)
    # Reviewer leaf is stable across handle aliases; its commit fences verdicts to its checkout.
    review_handle: str = ""
    review_leaf: str = ""
    review_commit: str = ""
    # The accepted predecessor checkout and full verdict body survive rework, so the next independent
    # reviewer can inspect the delta.
    previous_reviewed_sha: str = ""
    previous_blockers: str = ""
    previous_review_id: str = ""
    # An open targeted review round: `reviewed_sha` of the green verdict it re-judges and its
    # card `label`. Set from the round's opening until a verdict of that round is consumed.
    targeted_review: dict[str, str] = field(default_factory=dict)
    # The worker pane's stable leafId, so a handle alias cannot turn a live worker into a
    # missing-terminal respawn.
    worker_leaf: str = ""
    # Heartbeats preserve head identity across lost pane handles; clear only on confirmed stop.
    worker_pid_file: str = ""
    review_pid_file: str = ""
    # Whether reconciliation has already stopped the workspace a Ready record keeps for reuse, so later
    # ticks do not stop it again. Separate from the head identities.
    workspace_settled: bool = False
    # When the current wait for the role's report or verdict started, and how often it respawned its head.
    # Both reset whenever the card enters a fresh wait of that kind.
    worker_waiting_since: float = 0.0
    worker_respawns: int = 0
    worker_started_at: float = 0.0
    # The kernel boot the worker head was launched in; empty on a record that never stored one.
    worker_launch_boot: str = ""
    # Most recent output of the tracked head pane only: an unrelated shell in the same worktree must not
    # keep a broken head alive.
    worker_progress_at: float = 0.0
    # Released fields of the record: the dispatcher only ever resets the idle clock and count.
    worker_idle_since: float = 0.0
    worker_idle_confirmations: int = 0
    # The one report prompt this round may spend on a stalled worker before it is stopped or replaced.
    # Durable and keyed on the report generation, so the bound outlives a restart.
    worker_report_nudge: WorkerReportNudge = field(default_factory=WorkerReportNudge)
    # The waited worker round's start and its one stale-round record (`dispatch.stale_round`).
    worker_stale_round: StaleRound = field(default_factory=StaleRound)
    # Audit event ids (`worker_comments.comment_key`) of the PO, owner and observer comments this card's
    # live worker was pointed at mid-round. Written before the pointer is sent, so no tick repeat or
    # restart sends one twice. A new round's TASK.md carries every comment anyway.
    worker_comment_deliveries: tuple[str, ...] = ()
    # Keys whose pointer a mid-turn head refused: TASK.md already holds them, so only this keeps them
    # owed until a later tick.
    worker_comments_owed: tuple[str, ...] = ()
    # Durable worker ownership while validation has the checkout, as one typed state.
    worker_continuation: WorkerContinuation = field(default_factory=WorkerContinuation)
    # Provider progress of a retained red continuation. Kept beside the continuation, not inside its
    # delivery stage, so the terminal outcome stays auditable after a replacement head takes over.
    worker_continuation_liveness: WorkerContinuationLiveness = field(
        default_factory=WorkerContinuationLiveness
    )
    # What the wait policy and its destructive guard decide from; None means no episode was recorded.
    worker_vitality_episode: VitalityEpisode | None = None
    review_vitality_episode: VitalityEpisode | None = None
    review_waiting_since: float = 0.0
    review_respawns: int = 0
    review_started_at: float = 0.0
    # The kernel boot the review head was launched in; empty on a record that never stored one.
    review_launch_boot: str = ""
    review_progress_at: float = 0.0
    review_idle_since: float = 0.0
    review_idle_confirmations: int = 0
    # The review head run that has spent its one verdict reminder; another quiet turn respawns it.
    review_verdict_prompted_run: str = ""
    # When a pipeline freeze stopped this card's worker / reviewer head, else 0.0. Only this tells a head
    # stopped on purpose from one that died. Cleared on resume, relaunched or not.
    paused_worker_at: float = 0.0
    paused_reviewer_at: float = 0.0
    # The card's worker round, continuing the routing journal's count; every rework opens the next.
    # `worker_run`/`review_run` below are the launch snapshots of the heads serving it, so a verdict
    # reports what they started with and not a since-edited `heads.toml`. The journal is canon.
    attempt_round: int = 0
    # The state of each role's head itself: an identity that outlives pane handle aliasing, the lifecycle it
    # reached and who initiated its stop. Durable, because a restarted dispatcher may end a head another
    # process spawned.
    worker_head_run: PersistedHeadRun = field(default_factory=PersistedHeadRun)
    review_head_run: PersistedHeadRun = field(default_factory=PersistedHeadRun)
    worker_run: PersistedRoutingHeadSnapshot = field(default_factory=PersistedRoutingHeadSnapshot)
    review_run: PersistedRoutingHeadSnapshot = field(default_factory=PersistedRoutingHeadSnapshot)
    # Confirmed stops without delivery across replacement heads. A green reviewer uses the
    # review infrastructure budget instead, so its candidate stays available to the operator.
    undeliverable_launches: int = 0
    # Consecutive ticks whose reviewer launch came up but could not be finished and kept its intent. This
    # never blocks the card, since the head may still be running; past the stuck ceiling one operator
    # escalation is emitted. Reset when a reviewer takes the checkout.
    review_launch_aborts: int = 0
    # Consecutive ticks whose reviewer bring-up failed outright over a green candidate, and the last
    # error. That is no verdict on the code, so the gate receipt, candidate SHA, report round and held
    # worker stay, and the next tick launches again. Only the ceiling blocks the card. Reset when a
    # reviewer takes the checkout.
    review_infra_failures: int = 0
    review_infra_error: str = ""
    # Why the card waits in Validate with no reviewer: its reviewer's provider failed and no head of the
    # fallback chain could launch. `start_review` walks the chain again every tick, charging no
    # infrastructure retry, and clears this when it finds a head.
    review_provider_hold: str = ""
    # Reviewer prompt deliveries this card lost, and the last delivery's bounded evidence (payload size
    # and hash, never prompt text). A reviewer that later takes the checkout does not reset them, so a
    # card whose first reviewer never received its prompt still reads that way.
    review_delivery_failures: int = 0
    review_delivery_evidence: PersistedDeliveryEvidence = field(default_factory=PersistedDeliveryEvidence)
    # The same for worker launch, rework and continuation delivery. Kept across recovery, so an attempted
    # body/submit pair is never mistaken for an absent prompt when a head may be replaced.
    worker_delivery_failures: int = 0
    worker_delivery_evidence: PersistedDeliveryEvidence = field(default_factory=PersistedDeliveryEvidence)
    # Launch intent is persisted before host creation and cleared after its answer.
    launch_intent: PersistedLaunchIntent = field(default_factory=PersistedLaunchIntent)
    # An active card with no worker identity and no launch debt. Written before the recovery decides, so an
    # unfinished decision leaves the degradation on the record. Cleared by the replacement launch.
    worker_headless: PersistedHeadlessRecoveryEpisode = field(
        default_factory=PersistedHeadlessRecoveryEpisode
    )
    # A decision/operation card's hand-over to its sprint's PO session; empty for a headed card.
    po_submission: PoSubmission = field(default_factory=PoSubmission)
    # Per card kind, a confirmed head stop whose `head_changed` record waits for its successor's
    # launch or the round's terminal effect (`dispatch.head_changes`); empty otherwise.
    head_changes_owed: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __setattr__(self, name: str, value: Any) -> None:
        # Every producer, including those that assign plain JSON dictionaries, is normalized here.
        if name in {"worker_head_run", "review_head_run"}:
            value = PersistedHeadRun.from_value(value)
        elif name in {"worker_run", "review_run"}:
            value = PersistedRoutingHeadSnapshot.from_value(value)
        elif name == "gate_attestation":
            value = PersistedGateReceipt.from_value(value)
        elif name == "gate_pr_authorship":
            value = PersistedGatePrAuthorship.from_value(value)
        elif name == "gate_published_ref":
            value = PersistedGatePublishedRef.from_value(value)
        elif name in {"worker_delivery_evidence", "review_delivery_evidence"}:
            value = PersistedDeliveryEvidence.from_value(value)
        elif name == "launch_intent":
            value = PersistedLaunchIntent.from_value(value)
        elif name == "worker_headless":
            value = PersistedHeadlessRecoveryEpisode.from_value(value)
        super().__setattr__(name, value)

    def owns_head(self, role: str | None = None) -> bool:
        """Whether this record still carries an identity that must be settled before replacement."""
        worker = bool(self.handle or self.worker_leaf or self.worker_pid_file)
        review = bool(self.review_handle or self.review_leaf or self.review_pid_file)
        if role == "worker":
            return worker
        if role == "review":
            return review
        return worker or review

    def role_head_run(self, kind: str) -> PersistedHeadRun:
        """The run of the reviewer for `review`, of the worker for every other kind."""
        return self.review_head_run if kind == "review" else self.worker_head_run

    def role_head_leaf(self, kind: str) -> str:
        """The stable pane identity of the same head `role_head_run` names."""
        return self.review_leaf if kind == "review" else self.worker_leaf

    def role_head_pid_file(self, kind: str) -> str:
        """The heartbeat path of the same head `role_head_run` names."""
        return self.review_pid_file if kind == "review" else self.worker_pid_file

    def needs_settling(self) -> bool:
        """Whether reconciliation still owes this record a confirmed stop."""
        return self.owns_head() or bool(self.workspace and not self.workspace_settled)

    def to_json(self) -> dict[str, Any]:
        return {
            "claimed_at": self.claimed_at,
            "activation_recovery": self.activation_recovery.to_json() if self.activation_recovery else None,
            "comment_baseline": self.comment_baseline,
            "gate_pending_since": self.gate_pending_since,
            "gate_state": self.gate_state,
            "gate_attestation": self.gate_attestation.to_json(),
            "gate_attestation_effects": copy.deepcopy(self.gate_attestation_effects),
            "gate_attestation_failure": dict(self.gate_attestation_failure),
            "gate_transport_failures": self.gate_transport_failures,
            "gate_transport_error": self.gate_transport_error,
            "gate_rate_limited_since": self.gate_rate_limited_since,
            "gate_rerun_transport_failures": self.gate_rerun_transport_failures,
            "gate_rerun_transport_error": self.gate_rerun_transport_error,
            "gate_infrastructure_reruns_sha": self.gate_infrastructure_reruns_sha,
            "gate_infrastructure_reruns": self.gate_infrastructure_reruns,
            "gate_infrastructure_rerun_run_id": self.gate_infrastructure_rerun_run_id,
            "gate_infrastructure_rerun_reason": self.gate_infrastructure_rerun_reason,
            "gate_pr_authorship": self.gate_pr_authorship.to_json(),
            "gate_published_ref": self.gate_published_ref.to_json(),
            # Omitted when empty, like the conditional keys below, so other records keep their released shape.
            **({"gate_retarget": dict(self.gate_retarget)} if self.gate_retarget else {}),
            **(
                {"release_merge_intent": dict(self.release_merge_intent)} if self.release_merge_intent else {}
            ),
            "handle": self.handle,
            "head": self.head,
            "preferred_head": self.preferred_head,
            "preferred_review_head": self.preferred_review_head,
            "attempt_id": self.attempt_id,
            "attempt_round": self.attempt_round,
            "paused_reviewer_at": self.paused_reviewer_at,
            "paused_worker_at": self.paused_worker_at,
            "report_generation": self.report_generation,
            "worker_local_run_snapshot": dict(self.worker_local_run_snapshot),
            "review_local_run_snapshot": dict(self.review_local_run_snapshot),
            "report_decision": self.report_decision,
            "report_decision_id": self.report_decision_id,
            "report_protocol_prerequisites": list(self.report_protocol_prerequisites),
            "outcome_terminal_path": self.outcome_terminal_path.value,
            "review_baseline": self.review_baseline,
            "review_commit": self.review_commit,
            "previous_reviewed_sha": self.previous_reviewed_sha,
            "previous_blockers": self.previous_blockers,
            "previous_review_id": self.previous_review_id,
            **({"targeted_review": dict(self.targeted_review)} if self.targeted_review else {}),
            "review_handle": self.review_handle,
            "review_head": self.review_head,
            "review_leaf": self.review_leaf,
            "review_idle_since": self.review_idle_since,
            "review_idle_confirmations": self.review_idle_confirmations,
            "review_progress_at": self.review_progress_at,
            "review_respawns": self.review_respawns,
            "review_started_at": self.review_started_at,
            **({"review_launch_boot": self.review_launch_boot} if self.review_launch_boot else {}),
            "review_waiting_since": self.review_waiting_since,
            "review_verdict_prompted_run": self.review_verdict_prompted_run,
            "rejected_done_reports": self.rejected_done_reports,
            "worker_answer_owed_since": self.worker_answer_owed_since,
            "rejected_failure_class": self.rejected_failure_class,
            "rejected_failure_reason": self.rejected_failure_reason,
            "rejected_gate_evidence": [dict(entry) for entry in self.rejected_gate_evidence],
            "rejected_sha": self.rejected_sha,
            "state": self.state,
            "worker": self.worker,
            "worker_leaf": self.worker_leaf,
            "worker_pid_file": self.worker_pid_file,
            "review_pid_file": self.review_pid_file,
            "worker_idle_since": self.worker_idle_since,
            "worker_idle_confirmations": self.worker_idle_confirmations,
            "worker_report_nudge": self.worker_report_nudge.to_json(),
            "worker_comment_deliveries": list(self.worker_comment_deliveries),
            "worker_comments_owed": list(self.worker_comments_owed),
            "worker_progress_at": self.worker_progress_at,
            "worker_continuation": self.worker_continuation.to_json(),
            "worker_continuation_liveness": self.worker_continuation_liveness.to_json(),
            "worker_vitality_episode": (
                self.worker_vitality_episode.to_json() if self.worker_vitality_episode is not None else None
            ),
            "review_vitality_episode": (
                self.review_vitality_episode.to_json() if self.review_vitality_episode is not None else None
            ),
            "worker_respawns": self.worker_respawns,
            "worker_started_at": self.worker_started_at,
            "worker_launch_boot": self.worker_launch_boot,
            "worker_head_run": self.worker_head_run.to_json(),
            "review_head_run": self.review_head_run.to_json(),
            "worker_run": self.worker_run.to_json(),
            "review_run": self.review_run.to_json(),
            **(
                {"undeliverable_launches": self.undeliverable_launches} if self.undeliverable_launches else {}
            ),
            "review_launch_aborts": self.review_launch_aborts,
            "review_infra_failures": self.review_infra_failures,
            "review_infra_error": self.review_infra_error,
            **({"review_provider_hold": self.review_provider_hold} if self.review_provider_hold else {}),
            "review_delivery_failures": self.review_delivery_failures,
            "review_delivery_evidence": self.review_delivery_evidence.to_json(),
            "worker_delivery_failures": self.worker_delivery_failures,
            "worker_delivery_evidence": self.worker_delivery_evidence.to_json(),
            "worker_headless": self.worker_headless.to_json(),
            "launch_intent": self.launch_intent.to_json(),
            "worker_waiting_since": self.worker_waiting_since,
            "workspace": self.workspace,
            "workspace_settled": self.workspace_settled,
            **({"po_submission": self.po_submission.to_json()} if self.po_submission else {}),
            **(
                {"worker_stale_round": self.worker_stale_round.to_json()}
                if self.worker_stale_round.generation
                else {}
            ),
            **(
                {"head_changes_owed": copy.deepcopy(self.head_changes_owed)} if self.head_changes_owed else {}
            ),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> DispatcherRecord:
        # Refuse obsolete flat continuation fields; interpreting them as absent is unsafe.
        legacy = [
            field_name
            for field_name in (
                "worker_retained_at",
                "worker_resume_delivery",
                "worker_resume_phase",
                "worker_resume_sent_at",
            )
            if field_name in payload
        ]
        if legacy:
            raise DispatcherError(
                "unsupported_legacy_record",
                "unsupported legacy dispatcher record: flat continuation fields "
                f"{', '.join(legacy)}; this release stores the retention under "
                "'worker_continuation'. Let the recorded worker finish or clear the record "
                "before upgrading.",
            )
        state = str(payload.get("state") or "claimed")
        return cls(
            worker=str(payload.get("worker") or ""),
            workspace=str(payload.get("workspace") or ""),
            handle=str(payload.get("handle") or ""),
            head=str(payload.get("head") or ""),
            review_head=str(payload.get("review_head") or ""),
            preferred_head=str(payload.get("preferred_head") or ""),
            preferred_review_head=str(payload.get("preferred_review_head") or ""),
            attempt_id=str(payload.get("attempt_id") or ""),
            attempt_round=int(payload.get("attempt_round") or 0),
            worker_head_run=PersistedHeadRun.from_value(payload.get("worker_head_run")),
            review_head_run=PersistedHeadRun.from_value(payload.get("review_head_run")),
            worker_run=PersistedRoutingHeadSnapshot.from_value(payload.get("worker_run")),
            review_run=PersistedRoutingHeadSnapshot.from_value(payload.get("review_run")),
            launch_intent=PersistedLaunchIntent.from_value(payload.get("launch_intent")),
            comment_baseline=int(payload.get("comment_baseline") or 0),
            review_baseline=int(payload.get("review_baseline") or 0),
            # A record without the generation keyed its round on `review_baseline`, the number its worker
            # was handed. Taking it over keeps new generations above every id already issued.
            report_generation=int(payload.get("report_generation") or payload.get("review_baseline") or 0),
            worker_local_run_snapshot=(
                dict(payload["worker_local_run_snapshot"])
                if isinstance(payload.get("worker_local_run_snapshot"), dict)
                else {}
            ),
            review_local_run_snapshot=(
                dict(payload["review_local_run_snapshot"])
                if isinstance(payload.get("review_local_run_snapshot"), dict)
                else {}
            ),
            report_decision=str(payload.get("report_decision") or ""),
            report_decision_id=str(payload.get("report_decision_id") or ""),
            report_protocol_prerequisites=tuple(
                item
                for item in payload.get("report_protocol_prerequisites", ())
                if isinstance(item, str) and item
            ),
            outcome_terminal_path=outcome_terminal_path(payload.get("outcome_terminal_path"), state=state),
            state=state,
            claimed_at=float(payload.get("claimed_at") or time.time()),
            activation_recovery=ActivationRecovery.from_json(payload.get("activation_recovery")),
            gate_state=str(payload.get("gate_state") or ""),
            gate_pending_since=float(payload.get("gate_pending_since") or 0.0),
            gate_attestation=PersistedGateReceipt.from_value(payload.get("gate_attestation")),
            gate_attestation_effects=copy.deepcopy(payload.get("gate_attestation_effects") or {}),
            gate_attestation_failure=dict(payload.get("gate_attestation_failure") or {}),
            gate_transport_failures=int(payload.get("gate_transport_failures") or 0),
            gate_transport_error=str(payload.get("gate_transport_error") or ""),
            gate_rate_limited_since=float(payload.get("gate_rate_limited_since") or 0.0),
            gate_rerun_transport_failures=int(payload.get("gate_rerun_transport_failures") or 0),
            gate_rerun_transport_error=str(payload.get("gate_rerun_transport_error") or ""),
            gate_infrastructure_reruns_sha=str(payload.get("gate_infrastructure_reruns_sha") or ""),
            gate_infrastructure_reruns=int(payload.get("gate_infrastructure_reruns") or 0),
            gate_infrastructure_rerun_run_id=str(payload.get("gate_infrastructure_rerun_run_id") or ""),
            gate_infrastructure_rerun_reason=str(payload.get("gate_infrastructure_rerun_reason") or ""),
            gate_pr_authorship=PersistedGatePrAuthorship.from_value(payload.get("gate_pr_authorship")),
            gate_published_ref=PersistedGatePublishedRef.from_value(payload.get("gate_published_ref")),
            gate_retarget=dict(payload.get("gate_retarget") or {}),
            release_merge_intent=dict(payload.get("release_merge_intent") or {}),
            rejected_sha=str(payload.get("rejected_sha") or ""),
            rejected_failure_class=str(payload.get("rejected_failure_class") or "substantive"),
            rejected_failure_reason=str(payload.get("rejected_failure_reason") or ""),
            rejected_gate_evidence=[
                {str(key): str(value) for key, value in entry.items()}
                for entry in payload.get("rejected_gate_evidence") or []
            ],
            rejected_done_reports=int(payload.get("rejected_done_reports") or 0),
            worker_answer_owed_since=float(payload.get("worker_answer_owed_since") or 0.0),
            review_handle=str(payload.get("review_handle") or ""),
            review_leaf=str(payload.get("review_leaf") or ""),
            review_commit=str(payload.get("review_commit") or ""),
            previous_reviewed_sha=str(payload.get("previous_reviewed_sha") or ""),
            previous_blockers=str(payload.get("previous_blockers") or ""),
            previous_review_id=str(payload.get("previous_review_id") or ""),
            targeted_review={
                str(key): str(value) for key, value in (payload.get("targeted_review") or {}).items()
            },
            worker_leaf=str(payload.get("worker_leaf") or ""),
            worker_pid_file=str(payload.get("worker_pid_file") or ""),
            review_pid_file=str(payload.get("review_pid_file") or ""),
            undeliverable_launches=int(payload.get("undeliverable_launches") or 0),
            review_launch_aborts=int(payload.get("review_launch_aborts") or 0),
            review_infra_failures=int(payload.get("review_infra_failures") or 0),
            review_infra_error=str(payload.get("review_infra_error") or ""),
            review_provider_hold=str(payload.get("review_provider_hold") or ""),
            review_delivery_failures=int(payload.get("review_delivery_failures") or 0),
            review_delivery_evidence=PersistedDeliveryEvidence.from_value(
                payload.get("review_delivery_evidence")
            ),
            worker_delivery_failures=int(payload.get("worker_delivery_failures") or 0),
            worker_delivery_evidence=PersistedDeliveryEvidence.from_value(
                payload.get("worker_delivery_evidence")
            ),
            worker_headless=PersistedHeadlessRecoveryEpisode.from_value(payload.get("worker_headless")),
            worker_waiting_since=float(payload.get("worker_waiting_since") or 0.0),
            worker_respawns=int(payload.get("worker_respawns") or 0),
            worker_started_at=float(payload.get("worker_started_at") or 0.0),
            worker_launch_boot=str(payload.get("worker_launch_boot") or ""),
            worker_progress_at=float(payload.get("worker_progress_at") or 0.0),
            worker_idle_since=float(payload.get("worker_idle_since") or 0.0),
            worker_idle_confirmations=int(payload.get("worker_idle_confirmations") or 0),
            # Absent means this round has not spent its prompt.
            worker_report_nudge=WorkerReportNudge.from_json(payload.get("worker_report_nudge")),
            worker_stale_round=StaleRound.from_json(payload.get("worker_stale_round")),
            worker_comment_deliveries=tuple(
                item
                for item in payload.get("worker_comment_deliveries") or ()
                if isinstance(item, str) and item
            ),
            worker_comments_owed=tuple(
                item for item in payload.get("worker_comments_owed") or () if isinstance(item, str) and item
            ),
            worker_continuation=WorkerContinuation.from_json(payload.get("worker_continuation")),
            worker_continuation_liveness=WorkerContinuationLiveness.from_json(
                payload.get("worker_continuation_liveness")
            ),
            # Absent means no episode was recorded. A damaged payload raises: dropping it silently would
            # make the record look unobserved.
            worker_vitality_episode=(
                _vitality_episode_from_json(payload["worker_vitality_episode"])
                if payload.get("worker_vitality_episode") is not None
                else None
            ),
            review_vitality_episode=(
                _vitality_episode_from_json(payload["review_vitality_episode"])
                if payload.get("review_vitality_episode") is not None
                else None
            ),
            review_waiting_since=float(payload.get("review_waiting_since") or 0.0),
            review_respawns=int(payload.get("review_respawns") or 0),
            review_started_at=float(payload.get("review_started_at") or 0.0),
            review_launch_boot=str(payload.get("review_launch_boot") or ""),
            review_progress_at=float(payload.get("review_progress_at") or 0.0),
            review_idle_since=float(payload.get("review_idle_since") or 0.0),
            review_idle_confirmations=int(payload.get("review_idle_confirmations") or 0),
            review_verdict_prompted_run=str(payload.get("review_verdict_prompted_run") or ""),
            paused_worker_at=float(payload.get("paused_worker_at") or 0.0),
            paused_reviewer_at=float(payload.get("paused_reviewer_at") or 0.0),
            workspace_settled=bool(payload.get("workspace_settled", False)),
            po_submission=PoSubmission.from_json(payload.get("po_submission")),
            head_changes_owed=(
                copy.deepcopy(payload["head_changes_owed"])
                if isinstance(payload.get("head_changes_owed"), dict)
                else {}
            ),
        )


def _vitality_episode_from_json(payload: Any) -> VitalityEpisode:
    """Load one persisted vitality episode; the late import avoids the cycle noted above."""
    from ummanu.dispatch.head_vitality_episode import VitalityEpisode

    return VitalityEpisode.from_json(payload)


def now_rfc3339() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_attempt_id() -> str:
    return f"attempt-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:12]}"


def record_attempt(
    payload: dict[str, Any],
    attempt_id: str,
    reference: str,
    actor: str,
    owner: str,
) -> None:
    attempts = payload.setdefault("attempts", [])
    if not isinstance(attempts, list):
        attempts = []
        payload["attempts"] = attempts
    if any(isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id for attempt in attempts):
        return
    attempts.append(
        {
            "attempt_id": attempt_id,
            "pilot_ref": reference,
            "owner": owner,
            "started_at": now_rfc3339(),
            "started_by": actor,
        }
    )


def attempt_request_id(attempt_id: str, action: str, reference: str, suffix: str = "") -> str:
    parts = ["dispatcher", request_token(attempt_id or "attempt-missing"), action, reference]
    if suffix:
        parts.append(suffix)
    return "-".join(request_token(part) for part in parts)


def latest_claim_attempt(events: list[dict[str, Any]], ref: str) -> str | None:
    """Recover the last dispatcher claim from a card's audit in claim order."""
    prefix, suffix = "dispatcher-", f"-claim-{request_token(ref)}"
    for event in reversed(events):
        request_id = str(event.get("request_id") or "")
        if (
            request_id.startswith(prefix)
            and request_id.endswith(suffix)
            and len(request_id) > len(prefix + suffix)
        ):
            return request_id[len(prefix) : -len(suffix)]
    return None


def request_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value)).strip("-")
    return token or "empty"


def claim_mismatch(
    task: dict[str, Any],
    worker: str,
    resolved_head: str,
    resolved_review_head: str,
) -> list[str]:
    mismatches = []
    if task.get("state") != CardState.IN_PROGRESS:
        mismatches.append("state")
    if task.get("claim", {}).get("worker") != worker:
        mismatches.append("worker")
    routing = task.get("routing", {})
    if routing.get("resolved_worker_head") != resolved_head:
        mismatches.append("resolved_head")
    if routing.get("resolved_review_head") != resolved_review_head:
        mismatches.append("resolved_review_head")
    return mismatches


def claim_actual(task: dict[str, Any]) -> dict[str, Any]:
    routing = task.get("routing", {})
    return {
        "state": task.get("state"),
        "worker": task.get("claim", {}).get("worker"),
        "resolved_head": routing.get("resolved_worker_head"),
        "resolved_review_head": routing.get("resolved_review_head"),
    }


def record_divergence(
    payload: dict[str, Any],
    attempt_id: str,
    reference: str,
    step: str,
    reason: str,
    *,
    expected: dict[str, Any],
    actual: dict[str, Any],
    details: list[str],
) -> dict[str, Any]:
    divergences = payload.setdefault("controlled_divergences", [])
    if not isinstance(divergences, list):
        divergences = []
        payload["controlled_divergences"] = divergences
    divergence = {
        "id": f"div_{uuid.uuid4().hex[:16]}",
        "at": now_rfc3339(),
        "attempt_id": attempt_id,
        "pilot_ref": reference,
        "step": step,
        "reason": reason,
        "expected": expected,
        "actual": actual,
        "details": details,
        # The production tick closes it once the card leaves the active dispatcher cycle
        # (`_close_divergences_for_ref`). A stored divergence with no status counts as open.
        "status": "open",
    }
    divergences.append(divergence)
    return divergence


def divergence_is_open(divergence: dict[str, Any]) -> bool:
    return divergence.get("status") != "closed"


def close_divergence(divergence: dict[str, Any], reason: str) -> None:
    divergence["status"] = "closed"
    divergence["closed_at"] = now_rfc3339()
    divergence["closed_reason"] = reason
