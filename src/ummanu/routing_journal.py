"""Per-attempt routing telemetry: which head ran as worker and as reviewer on each attempt.

Contract: docs/protocols/attempts.md, "Routing telemetry per attempt". Card metadata cannot answer it,
because `resolved_review_head` is cleared on leaving Validate and the routing block on the way back to
Ready. The append-only task journal keeps one `routing` event per head bring-up and one per verdict.

A profile id is no historical key: profiles share models, may pin none and get re-pinned. Every event
therefore carries the launch configuration itself, snapshotted at bring-up and never re-read from
`heads.toml`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ummanu.runtime.head import CODEX_TUI_MODE, HeadRun as LifecycleHeadRun

ROUTING_KIND = "routing"
WORKER = "worker"
REVIEWER = "reviewer"
PHASES = ("worker", "review", "verdict")
# Where the head id itself came from.
HEAD_FROM_CARD = "card"
HEAD_FROM_ROLE_DEFAULT = "role_default"
HEAD_FROM_RECORD = "record"
# The claim walked the canon's fallback chain because the preferred head's resource was red or spent.
# A source of its own, so a reader never has to infer that another head did the work.
HEAD_FROM_FALLBACK = "fallback"
# Where `model` was read at bring-up. `cli_default`: no configuration pinned a model and the CLI picked
# one at startup. `model` may be empty only under `cli_default` or `unknown`.
MODEL_FROM_PROFILE = "profile"
MODEL_FROM_CLI_DEFAULT = "cli_default"
MODEL_UNKNOWN = "unknown"
RUNTIME_MODEL_SOURCES = (MODEL_FROM_CLI_DEFAULT, MODEL_UNKNOWN)


@dataclass(frozen=True)
class RoutingHeadSnapshot:
    """Immutable routing/telemetry snapshot of one head as it was launched, one per role per bring-up.

    Not the lifecycle ``HeadRun``, which owns run identity, pane and process state and stop semantics.
    `head_source` says where the id came from. `model` may be empty only under a `model_source` that allows
    it, so a profile that pins no model is never recorded as a silent blank.
    """

    role: str
    head: str
    head_source: str = HEAD_FROM_ROLE_DEFAULT
    adapter: str = ""
    model: str = ""
    model_source: str = MODEL_UNKNOWN
    effort: str = ""
    codex_mode: str = ""
    resource: str = ""
    account: str = ""
    # The provider's durable conversation identity, not the dispatcher's HeadRun id. None carries a
    # reason in `session_id_reason`; old records may have neither.
    session_id: str | None = None
    session_id_reason: str = ""
    # The lifecycle HeadRun identity of this pane bring-up. It tells two real launches apart before the
    # provider has created its own session journal.
    launch_id: str = ""
    # The document delivered to the role and its content address at bring-up.
    prompt_path: str = ""
    prompt_version: str = ""

    def __post_init__(self) -> None:
        if not self.model_source:
            raise ValueError("head run must say where its model came from")
        if not self.model and self.model_source not in RUNTIME_MODEL_SOURCES:
            raise ValueError(
                f"head run {self.head!r} has no model under source {self.model_source!r}; "
                f"an unpinned model must be recorded as one of {', '.join(RUNTIME_MODEL_SOURCES)}"
            )

    def to_json(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "head": self.head,
            "head_source": self.head_source,
            "adapter": self.adapter,
            "model": self.model,
            "model_source": self.model_source,
            "effort": self.effort,
            "codex_mode": self.codex_mode,
            "resource": self.resource,
            "account": self.account,
            "session_id": self.session_id,
            "session_id_reason": self.session_id_reason,
            "launch_id": self.launch_id,
            "prompt_path": self.prompt_path,
            "prompt_version": self.prompt_version,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> RoutingHeadSnapshot:
        model = str(payload.get("model") or "")
        source = str(payload.get("model_source") or "")
        if not source or (not model and source not in RUNTIME_MODEL_SOURCES):
            # An older or hand-edited record: reading must not fail, but it must not read as a known
            # model either.
            source = MODEL_UNKNOWN if not model else MODEL_FROM_PROFILE
        return cls(
            role=str(payload.get("role") or ""),
            head=str(payload.get("head") or ""),
            head_source=str(payload.get("head_source") or HEAD_FROM_ROLE_DEFAULT),
            adapter=str(payload.get("adapter") or ""),
            model=model,
            model_source=source,
            effort=str(payload.get("effort") or ""),
            codex_mode=str(payload.get("codex_mode") or ""),
            resource=str(payload.get("resource") or ""),
            account=str(payload.get("account") or ""),
            session_id=(str(payload["session_id"]) if payload.get("session_id") else None),
            session_id_reason=str(payload.get("session_id_reason") or ""),
            launch_id=str(payload.get("launch_id") or ""),
            prompt_path=str(payload.get("prompt_path") or ""),
            prompt_version=str(payload.get("prompt_version") or ""),
        )


# Compatibility alias for existing importers; not the lifecycle HeadRun.
HeadRun = RoutingHeadSnapshot


def routing_head_snapshot_from_profile(
    *,
    role: str,
    head: str,
    head_source: str,
    profile: dict[str, Any],
    resources: dict[str, Any],
    model: str | None = None,
    model_source: str = "",
) -> RoutingHeadSnapshot:
    """Snapshot the resolved routing profile that was launched."""
    adapter = str(profile.get("adapter") or "")
    resource = str(profile.get("resource") or "")
    account = ""
    entry = resources.get(resource) if isinstance(resources, dict) else None
    if isinstance(entry, dict):
        account = str(entry.get("account") or "")
    mode = ""
    effort = ""
    if adapter == "codex":
        mode = CODEX_TUI_MODE
        effort = str(profile.get("effort") or "default")
    elif adapter == "claude":
        effort = str(profile.get("effort") or "default")
    if model is None:
        model = str(profile.get("model") or "")
        model_source = model_source or (MODEL_FROM_PROFILE if model else MODEL_FROM_CLI_DEFAULT)
    return RoutingHeadSnapshot(
        role=role,
        head=head,
        head_source=head_source,
        adapter=adapter,
        model=str(model),
        model_source=model_source or (MODEL_FROM_PROFILE if model else MODEL_FROM_CLI_DEFAULT),
        effort=effort,
        codex_mode=mode,
        resource=resource,
        account=account,
    )


# Compatibility alias for the dispatcher/host surface; new code uses the snapshot name.
head_run_from_profile = routing_head_snapshot_from_profile


def routing_head_snapshot_from_launch(
    run: RoutingHeadSnapshot | dict[str, Any],
    *,
    lifecycle_run: LifecycleHeadRun | dict[str, Any] | None = None,
) -> RoutingHeadSnapshot:
    """Bind resolved routing facts to the lifecycle run that was actually launched.

    Mapping inputs are accepted for restart and adoption of older records; callers always receive the typed
    snapshot.
    """
    snapshot = run.to_json() if isinstance(run, RoutingHeadSnapshot) else dict(run)
    lifecycle = (
        lifecycle_run.to_json() if isinstance(lifecycle_run, LifecycleHeadRun) else dict(lifecycle_run or {})
    )
    return _enrich_routing_head_snapshot(snapshot, lifecycle)


def _enrich_routing_head_snapshot(snapshot: dict[str, Any], lifecycle: dict[str, Any]) -> RoutingHeadSnapshot:
    session_id, session_id_reason = _session_identity(lifecycle)
    # An identity the launcher already captured beats a later provider-source observation.
    if snapshot.get("session_id"):
        session_id = str(snapshot["session_id"])
        session_id_reason = str(snapshot.get("session_id_reason") or "")
    snapshot["session_id"] = session_id
    snapshot["session_id_reason"] = session_id_reason
    launch_id = str(lifecycle.get("run_id") or "")
    if launch_id and not snapshot.get("launch_id"):
        snapshot["launch_id"] = launch_id
    prompt_path, prompt_version = _prompt_identity(lifecycle)
    if prompt_path:
        # Captured before the head starts, not read from the mutable TASK.md: a retained worker keeps
        # the document it received even after a rework replaces the workspace projection.
        if not snapshot.get("prompt_path"):
            snapshot["prompt_path"] = prompt_path
        if not snapshot.get("prompt_version"):
            snapshot["prompt_version"] = prompt_version
    else:
        snapshot.setdefault("prompt_path", "")
        snapshot.setdefault("prompt_version", "")
    return RoutingHeadSnapshot.from_json(snapshot)


def _session_identity(lifecycle_run: dict[str, Any]) -> tuple[str | None, str]:
    if not lifecycle_run:
        return None, "launch lifecycle record is unavailable"
    spec = lifecycle_run.get("spec")
    adapter = str(spec.get("adapter") or "") if isinstance(spec, dict) else ""
    policy = lifecycle_run.get("fanout_policy")
    policy = policy if isinstance(policy, dict) else {}
    source_name = "provider_source" if adapter == "codex" else "provider_progress_source"
    source = policy.get(source_name)
    source = source if isinstance(source, dict) else {}
    session_id = str(source.get("session_id") or "")
    if session_id:
        return session_id, ""
    if adapter not in {"codex", "claude"}:
        return None, f"adapter {adapter or 'unknown'} has no session-id adapter"
    reason = str(source.get("reason") or "")
    if reason:
        return None, reason
    state = str(source.get("state") or "")
    return None, f"{adapter} session id was not available at launch ({state or 'no provider source'})"


def _prompt_identity(lifecycle_run: dict[str, Any]) -> tuple[str, str]:
    """Return the launch-time prompt fact held by one lifecycle run, or two blanks when it has none.

    A run without the attestation stays visibly incomplete, because hashing the document later could
    attest one that another head has rewritten.
    """
    policy = lifecycle_run.get("fanout_policy")
    identity = policy.get("prompt_identity") if isinstance(policy, dict) else None
    if not isinstance(identity, dict):
        return "", ""
    path = str(identity.get("path") or "")
    version = str(identity.get("version") or "")
    if not path or not version:
        raise ValueError("launch prompt identity is incomplete")
    return path, version


def run_key(run: RoutingHeadSnapshot | dict[str, Any] | None) -> str:
    """Short digest of one launch configuration.

    It tells "the same head came back" from "a different configuration serves this round", so the journal is
    idempotent on the former and appends an event for the latter.
    """
    payload = run.to_json() if isinstance(run, RoutingHeadSnapshot) else dict(run or {})
    # The lifecycle run id identifies the bring-up before the provider writes a session id, so two
    # fresh panes stay distinct. A session bound later is new evidence, not another launch, and keeps
    # the key. Records without a launch id fall back to the session id.
    if payload.get("launch_id"):
        payload.pop("session_id", None)
    for field in ("session_id_reason", "prompt_path", "prompt_version"):
        payload.pop(field, None)
    material = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def routing_payload(
    *,
    attempt: int,
    attempt_id: str,
    phase: str,
    heads: Iterable[RoutingHeadSnapshot | dict[str, Any]],
    outcome: str = "",
) -> dict[str, Any]:
    if phase not in PHASES:
        raise ValueError(f"unknown routing phase {phase!r} (known: {', '.join(PHASES)})")
    return {
        "attempt": int(attempt),
        "attempt_id": attempt_id,
        "phase": phase,
        "outcome": outcome,
        "heads": [head.to_json() if isinstance(head, RoutingHeadSnapshot) else dict(head) for head in heads],
    }


@dataclass
class AttemptRecord:
    """One worker round of a card, rebuilt from the journal."""

    attempt: int
    attempt_id: str = ""
    worker: RoutingHeadSnapshot | None = None
    reviewer: RoutingHeadSnapshot | None = None
    outcome: str = ""
    events: list[str] = field(default_factory=list)
    # Every bring-up of the round in journal order: a relaunched reviewer keeps both records, and
    # `reviewer` is the one the verdict came from.
    worker_runs: list[RoutingHeadSnapshot] = field(default_factory=list)
    reviewer_runs: list[RoutingHeadSnapshot] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "attempt_id": self.attempt_id,
            "worker": self.worker.to_json() if self.worker else None,
            "reviewer": self.reviewer.to_json() if self.reviewer else None,
            "worker_runs": [run.to_json() for run in self.worker_runs],
            "reviewer_runs": [run.to_json() for run in self.reviewer_runs],
            "outcome": self.outcome,
        }


def routing_events(events: Iterable[dict[str, Any]], reference: str = "") -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if isinstance(event, dict)
        and event.get("kind") == ROUTING_KIND
        and (not reference or event.get("ref") == reference)
        and isinstance(event.get("payload"), dict)
    ]


def attempts(events: Iterable[dict[str, Any]], reference: str = "") -> list[AttemptRecord]:
    """The card's attempt sequence in journal order: who worked it, who reviewed it, how it ended."""
    found: dict[int, AttemptRecord] = {}
    order: list[int] = []
    for event in routing_events(events, reference):
        payload = event["payload"]
        number = payload.get("attempt")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        record = found.get(number)
        if record is None:
            record = AttemptRecord(attempt=number)
            found[number] = record
            order.append(number)
        record.attempt_id = str(payload.get("attempt_id") or record.attempt_id)
        phase = str(payload.get("phase") or "")
        record.events.append(phase)
        for head in payload.get("heads") or []:
            if not isinstance(head, dict):
                continue
            run = RoutingHeadSnapshot.from_json(head)
            if run.role == WORKER:
                record.worker = run
                if phase == "worker":
                    record.worker_runs.append(run)
            elif run.role == REVIEWER:
                record.reviewer = run
                if phase == "review":
                    record.reviewer_runs.append(run)
        outcome = str(payload.get("outcome") or "")
        if outcome:
            record.outcome = outcome
    return [found[number] for number in sorted(order)]
