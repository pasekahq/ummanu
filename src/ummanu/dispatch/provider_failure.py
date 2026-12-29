"""A head whose turn ended on a provider error is a provider verdict, not a stall.

Every wait tick asks this before the stall path. Detection is read-only and bound to the exact run: its
Codex rollout or Claude transcript, else its PTY screen. Handling records the head's resource red, stops
the head and relaunches the role on the next launchable head of its chain, charging no round, respawn, red
review or sprint budget. With no launchable head the card is Blocked for the operator.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ummanu.board.head_changes import CAUSE_PROVIDER_FAILOVER
from ummanu.board.models import CardState
from ummanu.dispatch.card_roles import card_kind, head_role
from ummanu.dispatch.head_changes import owe_head_change, role_run
from ummanu.dispatch.helpers import safe_one_line
from ummanu.dispatch.launch import (
    STAGE_RESPAWN,
    WORKER_ROLE,
    clear_launch_intent as _clear_launch_intent,
    launch_intent_unwritable as _launch_intent_unwritable,
)
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.types import STOPPED_BY_PROVIDER_FAILURE, HostError
from ummanu.dispatch.watchdog import reset_idle as _reset_idle
from ummanu.head_health import HeadChoice, failure_status, failure_until, until_text
from ummanu.runtime.head import HeadRun, HeadRunError
from ummanu.runtime.provider_errors import (
    CODEX_TURN_EVENTS,
    KIND_AUTH,
    ProviderError,
    claude_turn_failure,
    codex_turn_failure,
    screen_turn_failure,
)

#: The action token that marks a recorded Ready move as a wait for a provider. The sprint budget reads it off
#: the request id and charges nothing for it (`production._budget_event_type`).
PROVIDER_UNAVAILABLE_READY_ACTION = "provider-unavailable-ready"
#: The resource status named when a detected failure's evidence carries none.
PROVIDER_FAILURE_STATUS = "unavailable"


def is_provider_unavailable_return(request_id: str) -> bool:
    """Whether a Ready move was a wait for a provider, read back off its request id."""
    return f"-{PROVIDER_UNAVAILABLE_READY_ACTION}-" in f"{request_id}-"


# ----------------------------------------------------------------------------------------------
# Detection: read-only, bound to the exact HeadRun.
# ----------------------------------------------------------------------------------------------


def _none(reason: str = "") -> dict[str, Any]:
    return {"state": "none", **({"reason": reason} if reason else {})}


def _unavailable(reason: str) -> dict[str, Any]:
    return {"state": "unavailable", "reason": reason}


def _failed(run: HeadRun, error: ProviderError) -> dict[str, Any]:
    return {
        "state": "failed",
        "run_id": run.run_id,
        "head": run.spec.profile_id,
        "adapter": run.spec.adapter,
        "resource": run.spec.resource or "",
        "error": error.to_json(),
    }


def provider_failure_for_run(run: HeadRun, *, local_pty_root: Path | None = None) -> dict[str, Any]:
    """Whether this exact run's last completed turn ended on a provider error. Read-only.

    `failed` carries the classified, secret-free error; `none` is a source that answered and shows no such
    failure; `unavailable` could not answer, which is no evidence either way.
    """
    # `tui` imports the dispatcher's lifecycle modules, which import this one.
    from ummanu.dispatch.tui import _claude_bound_source, _codex_bound_source

    adapter = run.spec.adapter
    if adapter == "codex":
        bound = _codex_bound_source(run)
        if isinstance(bound, dict):
            # A head with no bound rollout still shows its refusal on its screen, in the same words.
            return _screen_failure(
                run, local_pty_root, str(bound.get("reason") or "Codex provider source is unavailable")
            )
        _source, _path, _stat, lines = bound
        if not any('"task_complete"' in line.raw for line in lines):
            return _none("no turn has completed yet")
        failure = codex_turn_failure(
            line.event for line in lines if any(name in line.raw for name in CODEX_TURN_EVENTS)
        )
        return _failed(run, failure) if failure is not None else _none()
    if adapter == "claude":
        transcript = _claude_bound_source(run)
        if isinstance(transcript, dict):
            return _screen_failure(run, local_pty_root, str(transcript.get("reason") or ""))
        _source, path, _stat = transcript
        try:
            data = path.read_bytes()
        except OSError:
            return _screen_failure(run, local_pty_root, "Claude session transcript cannot be read")
        # The error record is rare: a transcript without one is answered without being parsed.
        if b'"isApiErrorMessage":true' not in data and b'"isApiErrorMessage": true' not in data:
            return _none()
        failure = claude_turn_failure(_json_lines(data))
        return _failed(run, failure) if failure is not None else _none()
    return _unavailable(f"adapter {adapter!r} has no provider-failure source")


def _json_lines(data: bytes) -> list[Any]:
    records: list[Any] = []
    for line in data.splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


#: How long the screen read may wait on the head's supervisor before it counts as no answer.
_SCREEN_READ_TIMEOUT_SECONDS = 2.0


def _screen_failure(run: HeadRun, local_pty_root: Path | None, why: str) -> dict[str, Any]:
    """The PTY fallback for a head with no readable transcript or rollout.

    Once the supervisor journal says a turn is over, any refusal on the screen counts. A head whose journal
    names no turn counts only on a login refusal, once quiet for the supervisor's window. A head still at
    work answers nothing.
    """
    from ummanu.runtime.local_pty_head import head_run_screen_lines, head_run_turn_reading

    if local_pty_root is None:
        return _unavailable(why or "no session transcript and no PTY to read")
    reading = head_run_turn_reading(local_pty_root, run.run_id)
    after_turn = str(reading.get("state") or "") == "observed"
    if after_turn and reading.get("turn") != "idle":
        return _none("the head is not idle after a turn")
    no_turn = _unavailable(why or str(reading.get("reason") or "supervisor journal is unavailable"))
    screen = head_run_screen_lines(local_pty_root, run.run_id, timeout=_SCREEN_READ_TIMEOUT_SECONDS)
    if str(screen.get("state") or "") != "observed":
        if not after_turn:
            return no_turn
        return _unavailable(str(screen.get("reason") or "the head's screen could not be read"))
    failure = screen_turn_failure(
        screen.get("lines") or [],
        cols=int(screen.get("cols") or 0),
        # The screen carries no time of its own: the journal's end of the turn dates its refusal. Without a turn
        # the moment is unknown, and a reading of the same screen must not look like a new refusal.
        at=_number(reading.get("turn_since")) if after_turn else 0.0,
    )
    if after_turn:
        return _failed(run, failure) if failure is not None else _none()
    if failure is not None and failure.kind == KIND_AUTH and screen.get("settled") is True:
        return _failed(run, failure)
    return no_turn


def provider_failure_for_persisted_run(run: Any, *, local_pty_root: Path | None = None) -> dict[str, Any]:
    """The same reading for a record's persisted HeadRun payload; a reader fault is `unavailable`."""
    try:
        head_run = HeadRun.from_json(run)
    except (HeadRunError, AttributeError, KeyError, TypeError, ValueError):
        return _unavailable("persisted HeadRun is unavailable")
    try:
        return provider_failure_for_run(head_run, local_pty_root=local_pty_root)
    except Exception as exc:  # noqa: BLE001 - detection is advisory; a reader fault is no answer
        return _unavailable(f"provider-failure reader failed ({type(exc).__name__})")


# ----------------------------------------------------------------------------------------------
# Handling: the wait tick's provider verdict.
# ----------------------------------------------------------------------------------------------


def provider_failure_outcome(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
) -> dict[str, Any] | None:
    """This tick's provider-failure outcome for the watched head, or None for the ordinary wait path.

    None whenever the host has no reader, the reader could not answer, or it answered about another run.
    """
    probe = getattr(runtime.host, "provider_failure", None)
    if not callable(probe):
        return None
    run_payload = record.role_head_run(kind)
    run_id = str(run_payload.get("run_id") or "")
    if not run_id:
        return None
    try:
        reading = probe(task, record, kind)
    except Exception:  # noqa: BLE001 - an unreadable source is no verdict; the wait path decides
        return None
    if not isinstance(reading, dict) or reading.get("state") != "failed":
        return None
    if str(reading.get("run_id") or run_id) != run_id:
        return None
    return _fall_back(runtime, task, record, records, payload, attempt_id, kind=kind, reading=reading)


def _head_resource(runtime: Any, head: str) -> str:
    try:
        return str(runtime.catalog.head_profile(head).get("resource") or "")
    except (AttributeError, HostError, KeyError, TypeError, ValueError):
        return ""


def resolve_role_chain(runtime: Any, task: dict[str, Any], *, kind: str) -> HeadChoice:
    """The role's head, walked from the card's override or the role default over its chain."""
    from ummanu.dispatch.claim import resolve_head

    preferred = runtime.catalog.review_head(task) if kind == "review" else runtime.catalog.worker_head(task)
    return resolve_head(runtime, preferred)


def _fall_back(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    reading: dict[str, Any],
) -> dict[str, Any]:
    ref = task["ref"]
    review = kind == "review"
    step = "review" if review else "advance"
    role = head_role(card_kind(kind))
    head = record.review_head if review else record.head
    raw_error = reading.get("error")
    error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
    summary = safe_one_line(error.get("summary") or error.get("kind") or "provider error", limit=200)
    resource = str(reading.get("resource") or "") or _head_resource(runtime, head)
    failed_run = str(reading.get("run_id") or "")
    base = {"step": step, "pilot_ref": ref, "attempt_id": attempt_id}
    evidence: dict[str, Any] = {
        "head": head,
        "resource": resource,
        "error": summary,
        "error_kind": str(error.get("kind") or ""),
        "error_status": error.get("status"),
        "error_source": str(error.get("source") or ""),
        "failed_run_id": failed_run,
    }
    now = time.time()
    status = failure_status(str(error.get("kind") or ""))
    until = failure_until(
        str(error.get("kind") or ""), _number(error.get("reset_at")), now, at=_number(error.get("at"))
    )
    evidence["resource_status"] = status
    evidence["resource_until"] = until

    # 1. The resource is recorded red until the reset the provider named (else a bounded backoff), over any
    # cached probe verdict. Without that write the walk below would hand the role back to the provider that
    # just refused it, so a refused write ends the tick and the next one retries from the same evidence.
    if resource:
        try:
            runtime.head_health.record(
                resource,
                status,
                f"provider error in a turn of {role} head {head}: {summary}",
                now=now,
                until=until,
            )
        except Exception as exc:  # noqa: BLE001 - the cache writer has no narrower contract
            return {
                **base,
                "status": "degraded",
                "action": f"{kind}-provider-failure-unrecorded",
                **evidence,
                "reason": f"resource health could not be written ({type(exc).__name__}); retried next tick",
            }

    # 2. The head is stopped before anything replaces it.
    stopped = role_run(record, kind)
    if review:
        unconfirmed = runtime._end_review_pane_confirmed(
            record,
            records,
            payload,
            ref,
            step=step,
            attempt_id=attempt_id,
            initiator=STOPPED_BY_PROVIDER_FAILURE,
        )
    else:
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed

    # 3. The same role, on the next launchable head of the card's chain.
    choice = resolve_role_chain(runtime, task, kind=kind)
    if choice.resolved and choice.head == head:
        # Possible only when the head's resource could not be named or recorded, so no verdict keeps the
        # walk off the provider that refused it.
        choice = HeadChoice(choice.preferred, "", choice.readiness, choice.rejected)
    owe_head_change(
        record,
        ref,
        kind=kind,
        cause=CAUSE_PROVIDER_FAILOVER,
        reason=f"provider error from {resource or 'its provider'}: {summary}",
        before=stopped,
        requested=choice.preferred,
        attempt_id=attempt_id,
    )
    if not choice.resolved:
        return _empty_chain(
            runtime, task, record, records, payload, attempt_id, kind=kind, evidence=evidence, choice=choice
        )
    if review:
        return _relaunch_reviewer(runtime, task, record, records, payload, attempt_id, choice, evidence)
    return _relaunch_worker(runtime, task, record, records, payload, attempt_id, choice, evidence)


def _comment(
    runtime: Any, ref: str, record: DispatcherRecord, attempt_id: str, action: str, run_id: str, body: str
) -> None:
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=body,
        request_id=_attempt_request_id(record.attempt_id or attempt_id, action, ref, run_id),
    )


def _number(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _failure_sentence(role: str, evidence: dict[str, Any]) -> str:
    status = evidence.get("resource_status") or PROVIDER_FAILURE_STATUS
    until = until_text(_number(evidence.get("resource_until")))
    return (
        f"Provider failure ({role}): head {evidence['head']} ended a turn on a provider error "
        f"from {evidence['resource'] or '(unnamed resource)'}: {evidence['error']}. The resource is "
        f"recorded `{status}`" + (f" until {until}" if until else "") + " and the head was stopped."
    )


def _adapter(runtime: Any, head: str) -> str:
    try:
        return str(runtime.catalog.head_profile(head).get("adapter") or "")
    except (AttributeError, HostError, KeyError, TypeError, ValueError):
        return ""


def same_family_review_note(runtime: Any, record: DispatcherRecord, reviewer: str) -> str:
    """The card's note that a fallback put the reviewer in the worker's own family, or "".

    That is allowed: it is the price of the other family being down, so the card says it.
    """
    family = _adapter(runtime, reviewer)
    if not family or family != _adapter(runtime, record.head):
        return ""
    return (
        f" This review is same-family ({family} reviewing {family}, worker head {record.head}) because "
        "of the provider fallback; that is allowed and recorded here, not a defect."
    )


def _relaunch_reviewer(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    choice: HeadChoice,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    from ummanu.dispatch.review import start_review

    ref = task["ref"]
    record.review_head = choice.head
    record.preferred_review_head = choice.preferred if choice.substituted else ""
    record.review_provider_hold = ""
    record.state = "review_starting"
    outcome = start_review(
        runtime, task, records, record, attempt_id, action="review-provider-fallback", payload=payload
    )
    if outcome.get("status") != "ok":
        runtime.save_records(payload, records)
        return outcome
    now = time.time()
    record.review_waiting_since = now
    _reset_idle(record, "review")
    records[ref] = record
    runtime.save_records(payload, records)
    _comment(
        runtime,
        ref,
        record,
        attempt_id,
        "review-provider-fallback",
        evidence["failed_run_id"],
        _failure_sentence("reviewer", evidence)
        + f" The review of the same candidate was relaunched on {choice.head} ({choice.reason}). No "
        "round, respawn or budget was charged." + same_family_review_note(runtime, record, choice.head),
    )
    return {
        **outcome,
        "action": "review-provider-fallback",
        **evidence,
        "switched_to": choice.head,
        "reason": f"{evidence['head']} failed on its provider ({evidence['error']}); relaunched on {choice.head}",
    }


def _relaunch_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    choice: HeadChoice,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    from ummanu.dispatch.worker_launch import (
        base_sync_fields,
        bring_up_worker_head,
        write_worker_relaunch_intent,
    )

    ref = task["ref"]
    step = "advance"
    record.head = choice.head
    record.preferred_head = choice.preferred if choice.substituted else ""
    failure = write_worker_relaunch_intent(
        runtime, payload, records, ref, record, action="worker-provider-fallback", task=task
    )
    if failure is not None:
        return _launch_intent_unwritable(
            step=step, ref=ref, attempt_id=record.attempt_id or attempt_id, role=WORKER_ROLE, reason=failure
        )
    launched, failed = bring_up_worker_head(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        step=step,
        stage=STAGE_RESPAWN,
        blocked_reason="worker provider fallback failed",
        blocked_action="worker-provider-fallback-blocked",
        blocked_request_suffix=evidence["failed_run_id"],
    )
    if launched is None:
        assert failed is not None
        return failed
    now = time.time()
    record.state = "claimed"
    # The replacement head never saw a bounced report, so it owes no answer for one.
    record.worker_answer_owed_since = 0.0
    runtime.record_worker_routing(task, record, launched.run)
    _clear_launch_intent(record)
    record.worker_started_at = record.worker_progress_at = now
    record.worker_waiting_since = now
    _reset_idle(record, "worker")
    records[ref] = record
    runtime.save_records(payload, records)
    _comment(
        runtime,
        ref,
        record,
        attempt_id,
        "worker-provider-fallback",
        evidence["failed_run_id"],
        _failure_sentence("worker", evidence)
        + f" The worker was relaunched on {choice.head} ({choice.reason}) with the same TASK.md: the "
        f"report round stays generation {record.report_generation}. No round, respawn or budget was "
        "charged.",
    )
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "worker-provider-fallback",
        **evidence,
        "switched_to": choice.head,
        "reason": f"{evidence['head']} failed on its provider ({evidence['error']}); relaunched on {choice.head}",
        **base_sync_fields(launched),
    }


def both_down_reason(choice: HeadChoice, evidence: dict[str, Any]) -> str:
    """The Blocked reason when no head of the chain can run: every resource down, with its reset."""
    seen: dict[str, str] = {}
    failed = evidence.get("resource") or ""
    if failed:
        until = until_text(_number(evidence.get("resource_until")))
        seen[failed] = (
            f"{failed} {evidence.get('resource_status') or PROVIDER_FAILURE_STATUS}"
            + (f" until {until}" if until else "")
            + f" ({evidence['head']}: {evidence['error']})"
        )
    for head, readiness in choice.rejected:
        resource = readiness.resource or f"(head {head})"
        if resource in seen:
            continue
        until = until_text(readiness.until)
        seen[resource] = (
            f"{resource} {readiness.status}"
            + (f" until {until}" if until else "")
            + f" ({head}: {readiness.reason})"
        )
    return "every provider of the fallback chain is down: " + "; ".join(seen.values())


def _empty_chain(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    evidence: dict[str, Any],
    choice: HeadChoice,
) -> dict[str, Any]:
    """Block the card for the operator, once, when no head of the role's chain can be launched.

    Not a stall verdict and not a respawn. The gate receipt and workspace stay for whoever moves the card
    back once a provider resets.
    """
    from ummanu.dispatch import attempt_accounting

    ref = task["ref"]
    step = "review" if kind == "review" else "advance"
    role = head_role(card_kind(kind))
    reason = both_down_reason(choice, evidence)
    if kind == "review":
        # Review runs over a retained worker: settle that role before dropping the record.
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
    request_id = _attempt_request_id(
        record.attempt_id or attempt_id, f"{kind}-provider-blocked", ref, evidence["failed_run_id"]
    )
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=f"{reason}. The {role} head was refused by its provider, not stalled; blocked for the operator",
        request_id=request_id,
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="operator",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{kind}-provider-blocked",
        **evidence,
        "switched_to": "",
        "to": CardState.BLOCKED.value,
        "reason": reason,
    }


def review_hold_choice(runtime: Any, task: dict[str, Any], record: DispatcherRecord) -> HeadChoice | None:
    """The head a held reviewer may launch on, or None while no head of its chain can run.

    Walked again on every attempt, so a recovered resource is found without anyone moving the card.
    """
    choice = resolve_role_chain(runtime, task, kind="review")
    return choice if choice.resolved else None
