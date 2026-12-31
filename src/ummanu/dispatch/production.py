"""Production dispatcher loop for the shared Ready queue."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ummanu._fsutil import try_file_lock, write_json
from ummanu.board.extension_bag import EXTENSION_BAG
from ummanu.board.models import CardState, Event, EventKind
from ummanu.board.terminal_taxonomy import (
    TerminalTaxonomyValidationError,
    budget_event_type,
    read_terminal_taxonomy,
)
from ummanu.board.tick_snapshot import current_snapshot, select_cards, tick_snapshot
from ummanu.checkpoint import checkpoint_snapshot
from ummanu.codex_provider_events import shared_source_readings
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.claim import claim_ready_task
from ummanu.dispatch.cleanup import REPLAY_ALLOWANCE as CLEANUP_REPLAY_ALLOWANCE, ownership_lock
from ummanu.dispatch.e2e_after_merge import after_merge_snapshot, reconcile_after_merge
from ummanu.dispatch.github_issue_claims import reconcile_github_issue_claims
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.launch import (
    FAILURE_CLASS_INFRASTRUCTURE,
    REVIEW_ROLE,
    WORKER_ROLE,
    bring_up_failure_class,
    forget_role_head,
    launch_intent,
    stop_launch_intent,
)
from ummanu.dispatch.observer import reconcile_observers
from ummanu.dispatch.observer_fence import fenced_task, observer_fence, preview_observer_fence
from ummanu.dispatch.observer_stop import retry_pending_observer_stops
from ummanu.dispatch.observer_view import observer_snapshot
from ummanu.dispatch.origin_returns import reconcile_origin_returns
from ummanu.dispatch.owner_inbox import publish_owner_events
from ummanu.dispatch.pause_ops import (
    auto_resume_expired_freeze,
    retry_pending_head_stops,
    settle_interrupted_freeze,
)
from ummanu.dispatch.po_cards import completion_state
from ummanu.dispatch.po_executor import wrap_service
from ummanu.dispatch.po_questions import notice_waiting_questions
from ummanu.dispatch.post_merge import RESULT_WATCHES_KEY, WATCHES_KEY, reconcile_post_merge_watches
from ummanu.dispatch.provider_failure import is_provider_unavailable_return
from ummanu.dispatch.ready_skips import notice_long_ready_skips, skip_until
from ummanu.dispatch.runtime_preflight import record_incident
from ummanu.dispatch.sprint_stall import notice_stalled_sprints
from ummanu.dispatch.state import (
    DispatcherRecord,
    attempt_request_id as _attempt_request_id,
    close_divergence,
    divergence_is_open,
    is_claim_skip,
    new_attempt_id,
    now_rfc3339,
    record_divergence,
    request_token,
)
from ummanu.dispatch.tick_telemetry import (
    TICK_CARDS_KEPT,
    TICK_TELEMETRY_RECENT_KEPT,
    card_staging,
    cleanup_summary,
    stage_breakdown,
    tick_count,
    tick_counter_values,
    tick_counting,
    tick_stage,
)
from ummanu.dispatch.types import STOPPED_BY_RECONCILIATION, HostError
from ummanu.dispatch.wait_cards import pending_wait_blockers
from ummanu.infra.checkpoint_run import load_checkpoint_state
from ummanu.infra.host_space_policy import workspaces_admission_refusal
from ummanu.kernel.capacity_policy import code_slot_wait
from ummanu.kernel.errors import TaskError
from ummanu.runtime.head.handoff import (
    active_budget,
    handoff_budget,
    handoff_card,
    handoff_stage_mark,
    handoff_stages_since,
)
from ummanu.sprints import SprintWriter, budget_thresholds
from ummanu.tasks import ACTIVE_STATES, WAIT_OUTCOME_KEY

# Tick telemetry records terminal health for pipeline and steward readers.
TICK_TELEMETRY_UNHEALTHY_KEPT = 50
TICK_TELEMETRY_ERRORS_KEPT = 5
TICK_TELEMETRY_DEGRADATIONS_KEPT = 5
# Frozen ticks are deliberately healthy, not outages.
HEALTHY_TICK_STATUSES = frozenset({"ok", "skipped"})
# Unfinished actions and observer fences degrade telemetry; ordinary blocked cards do not.
DEGRADED_ACTION_STATUSES = frozenset({"degraded", "failed", "critical"})


#: The clock of the tick being served. `tick_clock` sets it once and `record_tick_telemetry`, which builds
#: every terminal record, reads it back wherever down the call tree the tick ended.
_TICK_STARTED: contextvars.ContextVar[float | None] = contextvars.ContextVar("tick_started", default=None)
_TICK_PHASES: contextvars.ContextVar[dict[str, float] | None] = contextvars.ContextVar(
    "tick_phases", default=None
)
_TICK_PHASE_STACK: contextvars.ContextVar[list[list[float]] | None] = contextvars.ContextVar(
    "tick_phase_stack", default=None
)
_TICK_CARDS: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "tick_cards", default=None
)
#: What the advance pass's head handoffs were allowed and really spent, for the tick entry.
_TICK_HANDOFF: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "tick_handoff", default=None
)
#: What the cleanup phase's automatic replay was allowed, spent, attempted, skipped and wrote.
_TICK_CLEANUP: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "tick_cleanup", default=None
)


@contextlib.contextmanager
def tick_clock() -> Iterator[None]:
    """Run the wall clock of one tick, for the duration every terminal record carries."""
    token = _TICK_STARTED.set(time.perf_counter())
    phases_token = _TICK_PHASES.set({})
    stack_token = _TICK_PHASE_STACK.set([])
    cards_token = _TICK_CARDS.set([])
    handoff_token = _TICK_HANDOFF.set({})
    cleanup_token = _TICK_CLEANUP.set({})
    try:
        with tick_counting():
            yield
    finally:
        _TICK_CLEANUP.reset(cleanup_token)
        _TICK_HANDOFF.reset(handoff_token)
        _TICK_CARDS.reset(cards_token)
        _TICK_PHASE_STACK.reset(stack_token)
        _TICK_PHASES.reset(phases_token)
        _TICK_STARTED.reset(token)


@contextlib.contextmanager
def tick_phase(name: str) -> Iterator[None]:
    """Accumulate a phase's exclusive elapsed milliseconds, also when an exception interrupts it.

    Nested spans (a board snapshot inside a launch) are subtracted from their parent, so each millisecond
    belongs to one phase. Outside a tick this does nothing.
    """
    phases = _TICK_PHASES.get()
    stack = _TICK_PHASE_STACK.get()
    if phases is None or stack is None:
        yield
        return
    frame = [time.perf_counter(), 0.0]
    stack.append(frame)
    try:
        yield
    finally:
        elapsed = (time.perf_counter() - frame[0]) * 1000.0
        stack.pop()
        phases[name] = phases.get(name, 0.0) + max(0.0, elapsed - frame[1])
        if stack:
            stack[-1][1] += elapsed


@contextlib.contextmanager
def tick_card(ref: str, records: int) -> Iterator[None]:
    """Attribute one card's inclusive advance time and the writes it made, inside its phase.

    `records` is how many dispatcher records the advance was handed, not how often it flushed them. The
    entry breaks down `advance_active` and adds nothing to the phase sum; `stages` splits the same `ms`
    (`tick_stage`), with the unattributed rest as `unclassified`.
    """
    cards = _TICK_CARDS.get()
    before = tick_counter_values()
    if cards is None or before is None:
        yield
        return
    started = time.perf_counter()
    mark = handoff_stage_mark()
    budget = active_budget()
    spent = budget.spent if budget is not None else 0.0
    stages: dict[str, float] = {}
    try:
        with card_staging() as stages:
            yield
    finally:
        ms = round((time.perf_counter() - started) * 1000.0, 3)
        after = tick_counter_values() or before
        handoffs = handoff_stages_since(mark)
        handoff_ms = round((budget.spent - spent) * 1000.0, 3) if budget is not None else 0.0
        cards.append(
            {
                "ref": ref,
                "ms": ms,
                "records": records,
                **{name: after[name] - before[name] for name in after},
                # What this card's head handoffs cost, waits and supervisor requests alike. They are spent
                # inside the stages below, never subtracted from them.
                **({"handoff_ms": handoff_ms} if handoffs or handoff_ms else {}),
                **({"handoffs": handoffs} if handoffs else {}),
                "stages": stage_breakdown(stages, ms),
            }
        )


def note_tick_handoff(budget: Any) -> None:
    """Keep what the pass's head handoffs were allowed and really spent, for this tick's entry."""
    held = _TICK_HANDOFF.get()
    if held is None:
        return
    held.update(
        {
            "allowance_ms": round(budget.seconds * 1000.0, 3),
            "spent_ms": round(budget.spent * 1000.0, 3),
            "cards": budget.cards,
            "stages_dropped": budget.dropped,
        }
    )


def note_tick_cleanup(report: Any) -> None:
    """Keep the cleanup replay's allowance, spent time, counts and journal writes for this tick's entry."""
    held = _TICK_CLEANUP.get()
    if held is None or not isinstance(report, dict):
        return
    held.update(cleanup_summary(report))


def tick_duration_ms() -> float | None:
    """How long the tick being served has run, in milliseconds.

    None outside a tick: a zero would read as a tick that cost nothing.
    """
    started = _TICK_STARTED.get()
    return None if started is None else round((time.perf_counter() - started) * 1000.0, 3)


def degraded_actions(outcomes: Any) -> list[dict[str, Any]]:
    """Action outcomes of a tick that report a failed operation, in the order they happened."""
    return [
        outcome
        for outcome in (outcomes or [])
        if isinstance(outcome, dict) and str(outcome.get("status") or "") in DEGRADED_ACTION_STATUSES
    ]


def _counter(value: Any) -> int:
    """A monotonic counter read back from state, defaulting to 0 for anything unusable."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def record_tick_telemetry(payload: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Fold one terminal tick outcome into `payload["tick_telemetry"]` and return it.

    The result must be the one the tick is about to return, folded in right before the save, so record and
    outcome cannot disagree. A tick that reaches no save records nothing: a write would escape the lock or
    cross an ownership fence, and both leave their own evidence.
    """
    telemetry = payload.get("tick_telemetry")
    telemetry = dict(telemetry) if isinstance(telemetry, dict) else {}
    # Generation distinguishes telemetry histories after state replacement.
    if not str(telemetry.get("generation") or ""):
        telemetry["generation"] = uuid.uuid4().hex
    seq = _counter(telemetry.get("tick_seq")) + 1
    status = str(result.get("status") or "")
    errors = [error for error in (result.get("errors") or []) if isinstance(error, dict)]
    # Health includes action outcomes, not only top-level status.
    degradations = degraded_actions(result.get("actions"))
    duration = tick_duration_ms()
    phases = {name: round(elapsed, 3) for name, elapsed in (_TICK_PHASES.get() or {}).items()}
    if duration is not None:
        # Independent rounding can overshoot a very short tick by a few microseconds.
        excess = round(sum(phases.values()) - duration, 3)
        if excess > 0 and phases:
            largest = max(phases, key=lambda name: phases[name])
            phases[largest] = round(max(0.0, phases[largest] - excess), 3)
        phases["other"] = round(max(0.0, duration - sum(phases.values())), 3)
    counters = tick_counter_values()
    if counters is not None:
        # Count the save that carries this entry too: callers save right after folding it in, and an entry
        # whose save failed is never read.
        counters["production_state_saves"] += 1
    cards = sorted(_TICK_CARDS.get() or [], key=lambda card: -card["ms"])[:TICK_CARDS_KEPT]
    entry = {
        "seq": seq,
        "at": now_rfc3339(),
        "status": status,
        "step": str(result.get("step") or ""),
        "healthy": status in HEALTHY_TICK_STATUSES and not degradations,
        # Taken right before the save, so it covers the tick up to the moment it became durable.
        "duration_ms": duration,
        "phases": phases,
        "counters": counters,
        "cards": cards,
        **({"handoff": dict(handoff)} if (handoff := _TICK_HANDOFF.get()) else {}),
        **({"cleanup": dict(cleanup)} if (cleanup := _TICK_CLEANUP.get()) else {}),
        "reason": str(result.get("reason") or ""),
        "actions": len(result.get("actions") or []),
        "error_count": len(errors),
        "degraded_count": len(degradations),
        "degradations": [
            {
                "ref": str(outcome.get("ref") or outcome.get("pilot_ref") or outcome.get("sprint") or ""),
                "step": str(outcome.get("step") or ""),
                "status": str(outcome.get("status") or ""),
                "action": str(outcome.get("action") or ""),
                "reason": str(outcome.get("reason") or ""),
            }
            for outcome in degradations[:TICK_TELEMETRY_DEGRADATIONS_KEPT]
        ],
        "errors": [
            {
                "ref": str(error.get("ref") or ""),
                "code": str(error.get("code") or ""),
                "message": str(error.get("message") or ""),
            }
            for error in errors[:TICK_TELEMETRY_ERRORS_KEPT]
        ],
    }
    telemetry["tick_seq"] = seq
    telemetry["last"] = entry
    recent = telemetry.get("recent")
    recent = recent[-(TICK_TELEMETRY_RECENT_KEPT - 1) :] if isinstance(recent, list) else []
    telemetry["recent"] = [
        *recent,
        # Counters and per-card details stay on `last` and the unhealthy entries: the ring is bounded.
        {key: entry[key] for key in ("seq", "at", "status", "healthy", "duration_ms", "phases")},
    ]
    unhealthy = [item for item in (telemetry.get("unhealthy") or []) if isinstance(item, dict)]
    if entry["healthy"]:
        telemetry["last_healthy_at"] = entry["at"]
    else:
        unhealthy.append(entry)
        telemetry["unhealthy_total"] = _counter(telemetry.get("unhealthy_total")) + 1
    telemetry["unhealthy"] = unhealthy[-TICK_TELEMETRY_UNHEALTHY_KEPT:]
    telemetry.setdefault("unhealthy_total", _counter(telemetry.get("unhealthy_total")))
    record_incident(telemetry, entry)
    payload["tick_telemetry"] = telemetry
    return telemetry


def _record_failed_tick(runtime: Any, exc: BaseException) -> None:
    """Record a tick that died on an exception as a terminal unhealthy tick.

    Otherwise the last healthy tick would stand for the whole freshness window while nothing moves. The
    state is re-read, because the failed tick's payload is half applied. Best effort: the tick's own
    exception is the one that must reach the caller.
    """
    try:
        payload = runtime.production_state.load()
        record_tick_telemetry(
            payload,
            {
                "status": "failed",
                "step": "production-tick",
                "reason": f"tick raised {type(exc).__name__}",
                "errors": [
                    {
                        "ref": "",
                        # The backend's own code tells an operator a board outage from a product bug.
                        "code": str(getattr(exc, "code", "") or "") or "unexpected_error",
                        "message": type(exc).__name__,
                    }
                ],
            },
        )
        runtime.production_state.save(payload)
    except Exception:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        return


class ProductionState:
    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / "dispatcher"
        self.path = self.root / "production-state.json"
        self.tick_lock = self.root / "production-tick.lock"
        self.run_lock = self.root / "production-run.lock"

    def load(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            payload = {"version": 1, "phase": "new"}
        except (OSError, ValueError, UnicodeError):
            payload = {"version": 1, "phase": "unavailable"}
        if not isinstance(payload, dict):
            payload = {"version": 1, "phase": "unavailable"}
        payload.setdefault("version", 1)
        payload.setdefault("mode", "production")
        payload.setdefault("phase", "new")
        return payload

    def save(self, payload: dict[str, Any]) -> None:
        with ownership_lock(self.root.parent):
            write_json(self.path, payload)
        tick_count("production_state_saves")

    def records(self, payload: dict[str, Any]) -> dict[str, DispatcherRecord]:
        raw = payload.get("records") or {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(ref): DispatcherRecord.from_json(record)
            for ref, record in raw.items()
            if isinstance(record, dict)
        }

    def put_records(self, payload: dict[str, Any], records: dict[str, DispatcherRecord]) -> None:
        payload["records"] = {ref: record.to_json() for ref, record in sorted(records.items())}


def production_observe(runtime: Any) -> dict[str, Any]:
    payload = runtime.production_state.load()
    checkpoint_state = load_checkpoint_state(runtime.data_dir)
    return {
        "status": "ok",
        "step": "production-observe",
        "phase": payload.get("phase", "new"),
        "owner": payload.get("owner", ""),
        "pause": runtime.pause.summary(),
        "records": list((payload.get("records") or {}).keys()),
        "post_merge_watches": sorted(
            {
                *(payload.get(WATCHES_KEY) or {}),
                *(key.partition("@")[0] for key in payload.get(RESULT_WATCHES_KEY) or {}),
            }
        ),
        "e2e_after_merge": after_merge_snapshot(payload),
        "observers": observer_snapshot(payload),
        "resource_health": runtime.head_health.snapshot(),
        "divergences": list(payload.get("controlled_divergences") or []),
        "open_divergences": [
            divergence
            for divergence in (payload.get("controlled_divergences") or [])
            if isinstance(divergence, dict) and divergence_is_open(divergence)
        ],
        "checkpoint": checkpoint_snapshot(
            runtime.catalog.instance_dir,
            write_state=checkpoint_state.get("checkpoint"),
            push_state=checkpoint_state.get("checkpoint_push"),
            data_dir=runtime.data_dir,
        ),
    }


def production_tick(runtime: Any) -> dict[str, Any]:
    with tick_clock(), try_file_lock(runtime.production_state.tick_lock) as acquired:
        if not acquired:
            return {
                "status": "blocked",
                "step": "production-tick",
                "reason": "production dispatcher singleton lock is held",
            }
        pause = runtime.pause.summary()
        auto_resume: dict[str, Any] | None = None
        if pause.get("mode") == "freeze":
            auto_resume = auto_resume_expired_freeze(runtime, source="tick")
            if auto_resume is not None and auto_resume.get("resumed"):
                pause = runtime.pause.summary()
        if pause.get("mode") == "freeze":
            return _frozen_tick(runtime, pause, auto_resume)
        payload = runtime.production_state.load()
        guard = _production_mutation_guard(runtime, payload)
        if guard is not None:
            return guard

        # After this guard every exit, including raises, records durable tick health.
        try:
            return _production_tick_body(runtime, payload, pause, auto_resume)
        except Exception as exc:
            _record_failed_tick(runtime, exc)
            raise


def _committing_records(runtime: Any, payload: dict[str, Any], records: dict[str, DispatcherRecord]):
    """Lend the host a flush of this tick's records, for the span the tick holds them.

    A head lifecycle transition must be durable before the host call it describes, and the host has the
    record in hand but not the file it lives in.
    """
    return runtime.host.committing(lambda: runtime.save_records(payload, records))


def _production_tick_body(
    runtime: Any,
    payload: dict[str, Any],
    pause: dict[str, Any],
    auto_resume: dict[str, Any] | None,
) -> dict[str, Any]:
    """The tick proper, from the first board read to the durable record of how it ended."""
    records = runtime.production_state.records(payload)
    with _committing_records(runtime, payload, records):
        return _production_tick_work(runtime, payload, records, pause, auto_resume)


def _production_tick_work(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    pause: dict[str, Any],
    auto_resume: dict[str, Any] | None,
) -> dict[str, Any]:
    """Own and discard the board view even when a phase raises or returns early."""
    with tick_snapshot(runtime.reader), shared_source_readings():
        return _production_tick_with_snapshot(runtime, payload, records, pause, auto_resume)


def _production_tick_with_snapshot(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    pause: dict[str, Any],
    auto_resume: dict[str, Any] | None,
) -> dict[str, Any]:
    """Everything the tick does with the records it has loaded."""
    payload.update(
        {
            "version": 1,
            "mode": "production",
            "phase": "production",
            "owner": runtime.owner,
        }
    )
    payload.setdefault("owner_acquired_at", now_rfc3339())
    payload["last_tick_started_at"] = now_rfc3339()

    # First publish the usage obligations staged in the audit. A finished phase whose account was never
    # appended may belong to a card already Blocked or Done, which nothing below reaches, and the fence,
    # the cycle, reconciliation and claims all read the journal it belongs in.
    usage_outcomes = attempt_accounting.publish_pending_attempt_usage(runtime)
    # Journal-only and reporting its own degradation: it cannot delay the fence or any lifecycle work.
    outcome_outcomes = attempt_accounting.publish_pending_attempt_outcomes(runtime)
    cleanup_outcomes = []
    if isinstance(runtime.host, CommandHostRuntime) and runtime.host.mode == "real":
        with tick_phase("cleanup"):
            # A few intents per tick, within one elapsed allowance under the phase bound. Each replay
            # replaces only its own intent file, and `replay_cursor` carries the rest to later ticks.
            cleanup_outcomes = [
                {
                    "step": "owned-cleanup",
                    "ref": item["task"]["ref"],
                    "status": item["status"],
                    "reason": item["reason"],
                }
                for item in runtime.cleanup.replay(limit=5, allowance=CLEANUP_REPLAY_ALLOWANCE)
            ]
        note_tick_cleanup(getattr(runtime.cleanup, "last_replay", None))

    observer_errors: list[dict[str, str]] = []
    try:
        with tick_phase("snapshot"):
            snapshot = current_snapshot(runtime.reader)
            assert snapshot is not None
            snapshot.load()
    except Exception as exc:  # noqa: BLE001 - an unreadable snapshot authorizes no work
        return _fence_failed_tick(runtime, payload, exc, usage_outcomes + outcome_outcomes)
    # Fence unhealthy sprint observers before advancing any reserved cards.
    try:
        with tick_phase("fence"):
            fence = observer_fence(runtime, payload, pause_mode=str(pause.get("mode") or ""))
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        # An unfinished fence authorizes no downstream work.
        return _fence_failed_tick(runtime, payload, exc, usage_outcomes + outcome_outcomes)
    fence_outcomes = list(fence.get("outcomes") or [])

    cycle = _production_tasks(runtime, set(ACTIVE_STATES))
    active_tasks = [task for task in cycle if not fenced_task(fence, task)]
    active_refs = {str(task.get("ref") or "") for task in active_tasks}
    # Preserve fenced records from orphan reconciliation.
    fenced_refs = set(fence.get("refs") or ()) | {
        str(task.get("ref") or "") for task in cycle if fenced_task(fence, task)
    }
    with tick_phase("reconcile_production"):
        reconcile_outcomes = _reconcile_production(
            runtime, records, payload, active_refs, fenced_refs=fenced_refs, fence=fence
        )
        # Unlike `last_tick_started_at`/`last_tick_finished_at`, proves that reconciliation itself ran.
        payload["last_reconciled_at"] = now_rfc3339()
    # Every head handoff of this pass shares one allowance, each card a fair share of what is left. One
    # that needs more stays pending at its stage and the next tick continues it (`runtime.head.handoff`).
    with (
        tick_phase("advance_active"),
        handoff_budget(cards=sum(1 for task in active_tasks if not is_steward_report(task))) as handoff,
    ):
        outcomes, errors, blocked_scopes = _advance_active(runtime, records, payload, active_tasks)
    note_tick_handoff(handoff)
    with _recorded_step(errors):
        outcomes += _workspace_conflicts(runtime, records)
    outcomes = (
        cleanup_outcomes + usage_outcomes + outcome_outcomes + fence_outcomes + reconcile_outcomes + outcomes
    )
    # After the releases of this tick, before the observers: a merge whose base has no CI resolves
    # `absent` in the tick that merged it, and a result written here is delivered below.
    with tick_phase("after-merge"):
        with _recorded_step(errors):
            outcomes += reconcile_post_merge_watches(runtime, payload, records)
        # Right after the watches that queue them: each project's after-merge e2e run.
        with _recorded_step(errors):
            outcomes += reconcile_after_merge(runtime, payload, records)
    with _recorded_step(errors):
        outcomes += _reconcile_sprint_budget(runtime)
    # Reconcile after budget accounting so hard stops prevent replacement launches.
    with tick_phase("launches"):
        with _recorded_step(observer_errors):
            outcomes += reconcile_observers(runtime, payload, pause_mode=str(pause.get("mode") or ""))
        errors = observer_errors + errors
        claims_allowed = pause.get("mode") != "drain"
        if claims_allowed:
            try:
                ready_outcome = _production_claim_ready(
                    runtime, records, payload, fence=fence, blocked_scopes=blocked_scopes
                )
            except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
                errors.append(_unexpected_error("", exc))
            else:
                if ready_outcome is not None:
                    outcomes.append(ready_outcome)
                with _recorded_step(errors):
                    outcomes += notice_long_ready_skips(runtime, payload, ready_outcome)
    # After the observers are reconciled, so the stall names the liveness this tick left them in.
    with _recorded_step(errors):
        outcomes += notice_stalled_sprints(runtime, payload, pause_mode=str(pause.get("mode") or ""))
    with _recorded_step(errors):
        outcomes += reconcile_github_issue_claims(runtime, payload)
    # After every move this tick made (a claim can Block a decision/operation card): each undelivered
    # return of the outbox goes to the PO session that cut its card.
    with _recorded_step(errors):
        outcomes += reconcile_origin_returns(runtime)
    with _recorded_step(errors):
        outcomes += notice_waiting_questions(runtime, payload, records, outcomes)
    # After every step that records owner events, so an event this tick wrote leaves this tick.
    outcomes += publish_owner_events(runtime, payload)

    runtime.production_state.put_records(payload, records)
    payload["last_tick_finished_at"] = now_rfc3339()
    # Only the tick's own unfinished actions degrade its terminal health.
    result = {
        "status": "ok" if not errors and not degraded_actions(outcomes) else "degraded",
        "step": "production-tick",
        "owner": runtime.owner,
        "actions": outcomes,
        "errors": errors,
    }
    if pause.get("paused"):
        result["pause"] = pause
    if auto_resume is not None:
        result["auto_resume"] = auto_resume
    # Persist telemetry from the result returned to the caller.
    record_tick_telemetry(payload, result)
    runtime.production_state.save(payload)
    return result


def _frozen_tick(runtime: Any, pause: dict[str, Any], auto_resume: dict[str, Any] | None) -> dict[str, Any]:
    """A frozen tick moves no card; owner events still go out and the checkpoint keeps its cadence."""
    result: dict[str, Any] = {
        "status": "skipped",
        "step": "production-tick",
        "reason": "pipeline is frozen by pause",
        "pause": pause,
    }
    if auto_resume is not None:
        result["auto_resume"] = auto_resume
    payload = runtime.production_state.load()
    guard = _production_mutation_guard(runtime, payload)
    if guard is not None:
        # The freeze is reported with the state guard's durability refusal.
        result["durability"] = {
            "status": "skipped",
            "reason": str(guard.get("reason") or "production state is not writable"),
        }
        return result
    try:
        return _frozen_tick_body(runtime, payload, result)
    except Exception as exc:
        # Past the guard a raise still leaves a durable record, or broken frozen-tick work would read as a
        # healthy pipeline.
        _record_failed_tick(runtime, exc)
        raise


def _frozen_tick_body(runtime: Any, payload: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    # Reconciliation does not run while frozen, so stops the host refused are retried only here.
    try:
        observer_stops = retry_pending_observer_stops(runtime, payload)
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        observer_stops = []
        # A freeze is healthy, a retry that raised inside it is not, and telemetry keys health off the
        # status.
        result["observer_stop_error"] = _unexpected_error("", exc)
        result["errors"] = [result["observer_stop_error"]]
        result["status"] = "degraded"
    if observer_stops:
        result["observer_stops"] = observer_stops
        # The retried stops are this tick's action outcomes: one refused again degrades the tick, and its
        # reason reaches the durable record.
        result["actions"] = observer_stops
        if degraded_actions(observer_stops):
            result["status"] = "degraded"
    try:
        card_stops = retry_pending_head_stops(runtime, payload)
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        card_stops = []
        result["errors"] = [*result.get("errors", []), _unexpected_error("", exc)]
        result["status"] = "degraded"
    if card_stops:
        result["actions"] = [*result.get("actions", []), *card_stops]
        if degraded_actions(card_stops):
            result["status"] = "degraded"
    # A client completes cards during a freeze too, and an answered question must not keep the bell lit.
    settled = notice_waiting_questions(runtime, payload, runtime.production_state.records(payload), [])
    if settled:
        result["actions"] = [*result.get("actions", []), *settled]
        if degraded_actions(settled):
            result["status"] = "degraded"
    # Sending an owner event moves no card, and a freeze may outlast anything the owner should hear of.
    published = publish_owner_events(runtime, payload)
    if published:
        result["actions"] = [*result.get("actions", []), *published]
        if degraded_actions(published):
            result["status"] = "degraded"
    payload["last_frozen_tick_at"] = now_rfc3339()
    # A freeze is a deliberate stop, so the tick is recorded as healthy, and always saved: otherwise a long
    # freeze would age out the last healthy tick and read as a dead pipeline.
    record_tick_telemetry(payload, result)
    runtime.production_state.save(payload)
    return result


class ProbeAbort(BaseException):
    """A dry tick reached the point where the real tick would have written.

    Not an `Exception`: a tick step that contains its own failures must not contain the abort and go on.
    """

    def __init__(self, operation: str, detail: dict[str, Any]) -> None:
        super().__init__(operation)
        self.operation = operation
        self.detail = detail


class _ProbeReads:
    """Passes the attributes and the named reads of `inner`; every other method aborts before it runs.

    A new method is therefore refused until its class lists it.
    """

    READS: frozenset[str] = frozenset()

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._inner, name)
        if name in self.READS or not callable(value):
            return value

        def effect(*args: Any, **kwargs: Any) -> Any:
            raise ProbeAbort(name, {"ref": kwargs["reference"]} if "reference" in kwargs else {})

        return effect


class _ProbeHeadHealth(_ProbeReads):
    """Stands in for the head health cache: a verdict seen in a head's turn is not recorded.

    `check` still caches the verdict of a resource it probes and sends the owner's notice with it: a cached
    verdict without the notice would keep the next tick from sending it.
    """

    READS = frozenset({"check", "red_resources", "snapshot"})


class _ProbeWriter(_ProbeReads):
    """Stands in for the board writer. Every write aborts the task's probe."""

    READS = frozenset({"_card_superseded", "open_sprints_reserving"})

    def move(self, **kwargs: Any) -> None:
        raise ProbeAbort("move", {"ref": kwargs.get("reference", ""), "to": kwargs.get("target", "")})

    def claim(self, *args: Any, **kwargs: Any) -> None:
        raise ProbeAbort("claim", {"ref": kwargs.get("reference", "") or (args[0] if args else "")})

    def comment(self, *args: Any, **kwargs: Any) -> None:
        raise ProbeAbort("comment", {"ref": kwargs.get("reference", "") or (args[0] if args else "")})

    def routing(self, *args: Any, **kwargs: Any) -> None:
        raise ProbeAbort("routing", {"ref": kwargs.get("reference", "") or (args[0] if args else "")})

    def record_wait_state(self, *args: Any, **kwargs: Any) -> None:
        raise ProbeAbort("wait-state", {"ref": kwargs.get("reference", "") or (args[0] if args else "")})

    def record_po_return(self, *args: Any, **kwargs: Any) -> None:
        raise ProbeAbort("po-return", {"ref": kwargs.get("reference", "") or (args[0] if args else "")})


class _ProbeHost(_ProbeReads):
    """Stands in for the command host.

    `gate_check` is refused though it mostly reads: it runs the project's setup and test commands, far too
    expensive for a health probe a timer may call every minute.
    """

    READS = frozenset(
        {
            "_prompt_document_path",
            "base_commit",
            "committing",
            # An ingress writes only through the callbacks the probe's own runtime gives it, and those abort.
            "configure_codex_provider_ingress",
            "confirm_worker_retained",
            "head_children",
            "head_commit",
            "head_handoffs",
            "head_loss_reason",
            "head_run_end",
            "landed_merge_commit",
            "local_run_snapshot_for_round",
            "observer_activity_epoch",
            "observer_pid_file",
            "observer_prompt_unsent",
            "observer_provider_failure",
            "observer_provider_progress",
            "observer_status",
            "observer_workspace",
            "poll_codex_provider_ingress",
            "production_runtime_provenance",
            "project_git_access",
            "provider_failure",
            "provider_progress",
            "published_shas",
            "reconcile_reviewed_base_move",
            "release_landed",
            "restore_workspace",
            "retained_local_run_snapshot_successor",
            "retained_workspace_state",
            "review_addressable",
            "review_status",
            "role_lifecycle_run",
            "round_workspace",
            "safe_recover_worker_continuation",
            "supervisor_journal",
            "worker_addressable",
            "worker_admission",
            "worker_comments",
            "worker_handoff_floor",
            "worker_handoff_started",
            "worker_handoffs",
            "worker_retained_alive",
            "worker_retained_vanished",
            "worker_status",
            "worker_takes_comments",
        }
    )

    def run_capture(self, args: list[str], label: str, **kwargs: Any) -> Any:
        """Only a `gh api` GET passes: the state of a run or a pull request that a card waits for."""
        writes = ("-X", "-f", "-F", "--method", "--field", "--raw-field", "--input")
        if args[:2] != ["gh", "api"] or any(arg.startswith(writes) for arg in args[2:]):
            raise ProbeAbort("run_capture", {})
        return self._inner.run_capture(args, label, **kwargs)


class _ProbePo:
    """Stands in for the PO channel. Reading the PO store passes; a resolve, a create or a submit aborts."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def sprint_session(self, **kwargs: Any) -> Any:
        raise ProbeAbort("po-sprint-session", {"sprint": kwargs.get("sprint_ref", "")})

    def create_session(self, **kwargs: Any) -> Any:
        raise ProbeAbort("po-create-session", {"request": kwargs.get("request_id", "")})

    def submit(self, **kwargs: Any) -> Any:
        raise ProbeAbort("po-submit", {"session": kwargs.get("session_id", "")})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ProbeState:
    """Reads through to the real state; a save is an abort, never a write."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def save(self, payload: dict[str, Any]) -> None:
        raise ProbeAbort("save-state", {})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ProbeCleanup:
    """The durable owner is an effect even after its active record disappeared."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in {
            "cleanup",
            "cleanup_observer",
            "remember",
            "remember_record",
            "replay",
            "replay_one",
            "replay_targets",
            "settle_one",
        }:

            def effect(*args: Any, **kwargs: Any) -> Any:
                raise ProbeAbort("owned-cleanup", {})

            return effect
        return getattr(self._inner, name)


def _probe_runtime(runtime: Any) -> Any:
    """The real runtime with only its writers swapped out.

    A shallow copy, not a wrapper: the tick's methods are bound to the runtime, so inside a wrapper
    `self.writer` would still reach the live board.
    """
    probe = copy.copy(runtime)
    probe.writer = _ProbeWriter(runtime.writer)
    probe.host = _ProbeHost(runtime.host)
    probe.head_health = _ProbeHeadHealth(runtime.head_health)
    probe.production_state = _ProbeState(runtime.production_state)
    probe.po = wrap_service(runtime.po, _ProbePo)
    if hasattr(runtime, "cleanup"):
        probe.cleanup = _ProbeCleanup(runtime.cleanup)
    return probe


def production_probe(runtime: Any) -> dict[str, Any]:
    """Run the tick's per-card decisions with every write replaced by an abort.

    The health gate: it takes the real tick's singleton lock and mutation guard and runs the same
    `_tick_task` and claim decisions, except that the first write per task raises instead of landing. A card
    the observer fence would hold is reported as skipped. Reconciliation is not evaluated.
    """
    with try_file_lock(runtime.production_state.tick_lock) as acquired:
        if not acquired:
            return {
                "status": "blocked",
                "step": "production-probe",
                "reason": "production dispatcher singleton lock is held",
            }
        pause = runtime.pause.summary()
        if pause.get("mode") == "freeze":
            # A frozen pipeline is stopped on purpose, not a dispatcher that cannot move cards.
            return {
                "status": "ok",
                "step": "production-probe",
                "owner": runtime.owner,
                "reason": "pipeline is frozen by pause",
                "pause": pause,
                "would": [],
                "errors": [],
            }
        payload = runtime.production_state.load()
        guard = _production_mutation_guard(runtime, payload)
        if guard is not None:
            guard["step"] = "production-probe"
            return guard

        probe = _probe_runtime(runtime)
        records = runtime.production_state.records(payload)
        would: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        fence: dict[str, Any] | None = None
        try:
            fence = preview_observer_fence(probe, dict(payload), pause_mode=str(pause.get("mode") or ""))
        except Exception as exc:  # noqa: BLE001 - a probe reports a raise as its answer
            would.append(_probe_error("", exc))
        else:
            would.extend(
                {"ref": "", "operation": "error", "code": outcome["action"], "message": outcome["reason"]}
                for outcome in fence["outcomes"]
            )

        active = _production_tasks(runtime, set(ACTIVE_STATES))
        for task in active:
            # As in the tick, a fence that could not be evaluated authorizes no work on any card.
            if fence is None or is_steward_report(task):
                continue
            if fenced_task(fence, task):
                would.append(
                    {
                        "ref": str(task.get("ref") or ""),
                        "operation": "none",
                        "status": "skipped",
                        "step": "observer-fence",
                    }
                )
                continue
            would.append(_probe_one(probe, task, dict(records), dict(payload)))

        ready = [
            task for task in _production_tasks(runtime, {CardState.READY}) if not is_steward_report(task)
        ]
        # Capacity, predecessors and per-project concurrency are decided only on the claim path, so it is
        # always probed and reported as its own entry: an aborted probe cannot know whether an active task
        # would have closed a scope to claims. Under a drain the tick does not reach this path.
        if fence is not None and pause.get("mode") != "drain":
            would.append(_probe_ready(probe, dict(records), dict(payload), fence))
        for entry in would:
            if entry.get("code"):
                errors.append(
                    {"ref": entry["ref"], "code": entry["code"], "message": entry.get("message", "")}
                )

        return {
            "status": "ok" if not errors else "degraded",
            "step": "production-probe",
            "owner": runtime.owner,
            "active": [str(task.get("ref") or "") for task in active],
            "ready": [str(task.get("ref") or "") for task in ready],
            "pause": pause,
            "would": would,
            "errors": errors,
        }


def _probe_error(ref: str, exc: Exception) -> dict[str, Any]:
    """A raise as a probe row: a `TaskError` by its own code and text, any other by its class name."""
    if isinstance(exc, TaskError):
        return {"ref": ref, "operation": "error", "code": exc.code, "message": exc.message}
    return {
        "ref": ref,
        "operation": "error",
        "code": "unexpected_error",
        "message": exc.__class__.__name__,
    }


def _probe_one(
    probe: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> dict[str, Any]:
    ref = str(task.get("ref") or "")
    try:
        outcome = _production_tick_active(probe, task, records, payload)
    except ProbeAbort as abort:
        return {"ref": ref, "operation": abort.operation, "detail": abort.detail}
    except Exception as exc:  # noqa: BLE001 - a probe reports a raise as its answer
        return _probe_error(ref, exc)
    return {
        "ref": ref,
        "operation": "none",
        "status": outcome.get("status", ""),
        "step": outcome.get("step", ""),
    }


def _probe_ready(
    probe: Any,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    fence: dict[str, Any],
) -> dict[str, Any]:
    try:
        outcome = _production_claim_ready(probe, records, payload, fence=fence)
    except ProbeAbort as abort:
        return {"ref": abort.detail.get("ref", ""), "operation": abort.operation, "detail": abort.detail}
    except Exception as exc:  # noqa: BLE001 - a probe reports a raise as its answer
        return _probe_error("", exc)
    if outcome is None:
        return {"ref": "", "operation": "none", "step": "production-claim", "status": "idle"}
    return {
        "ref": str(outcome.get("ref") or ""),
        "operation": "none",
        "step": "production-claim",
        "status": outcome.get("status", ""),
    }


def production_run(
    runtime: Any,
    *,
    interval_seconds: float,
    max_interval_seconds: float,
    max_ticks: int | None = None,
) -> dict[str, Any]:
    interval_seconds = max(1.0, interval_seconds)
    max_interval_seconds = max(interval_seconds, max_interval_seconds)
    with try_file_lock(runtime.production_state.run_lock) as acquired:
        if not acquired:
            return {
                "status": "blocked",
                "step": "production-run",
                "reason": "production dispatcher run loop is already active",
            }
        ticks = 0
        failures = 0
        last: dict[str, Any] = {"status": "ok", "step": "production-run", "action": "start"}
        while max_ticks is None or ticks < max_ticks:
            try:
                last = runtime.production_tick()
                failures = 0 if last.get("status") == "ok" else failures + 1
            except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
                failures += 1
                last = {
                    "status": "degraded",
                    "step": "production-run",
                    "error": _unexpected_error("", exc),
                }
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            delay = min(max_interval_seconds, interval_seconds * (2 ** min(failures, 5)))
            time.sleep(delay)
        return {"status": "ok", "step": "production-run", "ticks": ticks, "last": last}


def production_adopt_attempt_id(reference: str) -> str:
    return "production-adopt-" + request_token(reference)


def is_steward_report(task: dict[str, Any]) -> bool:
    return task.get("extensions", {}).get(EXTENSION_BAG, {}).get("steward_report") == "1"


def _advance_active(
    runtime: Any,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    active_tasks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, set[str]]]:
    """Advance every active card, and report which scopes a blocked card closed for claims.

    The scopes are the blocked card's sprint and project: it says nothing about another sprint's work in
    another project, so claims are not suppressed installation-wide.
    """
    outcomes: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    blocked_scopes: dict[str, set[str]] = {"sprints": set(), "projects": set()}
    for task in active_tasks:
        if is_steward_report(task):
            continue
        try:
            with tick_card(str(task.get("ref") or ""), len(records)), handoff_card():
                outcome = _production_tick_active(runtime, task, records, payload)
        except TaskError as exc:
            errors.append({"ref": str(task.get("ref") or ""), "code": exc.code, "message": exc.message})
            continue
        except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
            errors.append(_unexpected_error(str(task.get("ref") or ""), exc))
            continue
        # The terminal destination closes scopes regardless of the action's health status.
        # Recovery paths also report Blocked directly in status, without a destination.
        if outcome.get("to") == CardState.BLOCKED or outcome.get("status") == "blocked":
            sprint_ref = str(task.get("sprint") or "")
            project = str(task.get("project") or "")
            if sprint_ref:
                blocked_scopes["sprints"].add(sprint_ref)
            if project:
                blocked_scopes["projects"].add(project)
        outcomes.append(outcome)
    return outcomes, errors, blocked_scopes


def _fence_failed_tick(
    runtime: Any,
    payload: dict[str, Any],
    exc: Exception,
    usage_outcomes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """End the tick without touching a card, and leave a durable record of why.

    The state is still saved: before it raised, the fence may have opened or cleared fences that the next
    tick reads. Usage obligations already published are reported, or they would read as still owed.
    """
    result = {
        "status": "critical",
        "step": "production-tick",
        "owner": runtime.owner,
        "action": "observer-fence-unavailable",
        "reason": (
            "the observer fence could not be evaluated, so no card was advanced, reconciled or "
            f"claimed this tick: {type(exc).__name__}: {exc}"
        ),
        "actions": list(usage_outcomes or []),
        "errors": [_unexpected_error("", exc)],
    }
    payload["last_tick_finished_at"] = now_rfc3339()
    record_tick_telemetry(payload, result)
    try:
        runtime.production_state.save(payload)
    except Exception:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        # Reporting the refusal matters more than recording it: the cards are already untouched.
        result["state_save"] = "failed"
    return result


def _reconcile_production(
    runtime: Any,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    active_refs: set[str],
    fenced_refs: set[str] | None = None,
    fence: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Reconcile records and controlled divergences against the current board.

    `_advance_active` sees only cards in `ACTIVE_STATES`, so a record whose card left them from outside the
    dispatcher is settled only here. A record owns every head launched for its card: those heads are
    settled before the record is removed.
    """
    outcomes: list[dict[str, Any]] = []
    state_cache: dict[str, str | None] = {}
    # Reconciliation stops heads and removes records, which would mutate the work a fence holds still.
    fenced_refs = fenced_refs or set()
    fence = fence or {}
    task_cache: dict[str, dict[str, Any] | None] = {}

    def card(ref: str) -> dict[str, Any] | None:
        if ref not in task_cache:
            task_cache[ref] = _current_card(runtime, ref)
        return task_cache[ref]

    def card_state(ref: str) -> str | None:
        if ref not in state_cache:
            task = card(ref)
            state_cache[ref] = None if task is None else str(task.get("state") or "unknown")
        return state_cache[ref]

    def fenced(ref: str) -> bool:
        """Whether this record's card belongs to a fenced sprint, decided a second way.

        Beside the fence's own inventory this asks the card itself, by sprint link and project, so a card
        missing from that inventory is still not settled.
        """
        if ref in fenced_refs:
            return True
        task = card(ref)
        return task is not None and fenced_task(fence, task)

    from ummanu.dispatch.stage_migration import reconcile_validation

    for candidate in _production_tasks(runtime, {CardState.VALIDATE}):
        ref = str(candidate["ref"])
        if ref not in active_refs or candidate.get("type") != "code":
            continue
        task = card(ref)
        if task is not None and not fenced(ref) and task["state"] == CardState.VALIDATE:
            record = records.get(ref)
            if record is not None and task.get("claim", {}).get("worker") not in (None, record.worker):
                continue
            try:
                reconcile_validation(
                    runtime,
                    task,
                    records,
                    payload,
                    record.attempt_id if record is not None else production_adopt_attempt_id(ref),
                )
            except (TaskError, HostError) as exc:
                outcomes.append(
                    {
                        "status": "degraded",
                        "step": "production-reconcile",
                        "ref": ref,
                        "action": "validation-migration-refused",
                        "reason": str(exc),
                    }
                )

    for ref in sorted(ref for ref in records if ref not in active_refs):
        if fenced(ref):
            continue
        # `active_refs` is only a reason to look: the board can move the card back after that snapshot, so
        # the state read from the board in this pass decides whether the record is orphaned.
        state = card_state(ref)
        if state is None or state in ACTIVE_STATES:
            continue
        record = records[ref]
        if record.activation_recovery is not None:
            # The tick can die between the committed terminal move and the final state save. Finish the
            # exact board requests before orphan removal.
            task = card(ref)
            assert task is not None
            outcomes.append(runtime._tick_task(task, records, payload, record.attempt_id))
            continue
        if (
            state == CardState.BLOCKED
            and record.gate_state == "green"
            and record.state == "review_starting"
            and record.review_infra_failures > 0
        ):
            # The infrastructure ceiling hands this exact candidate to an operator. Stopping its held worker
            # or dropping its receipt would make relaunching only the reviewer impossible.
            continue
        intent_action = str(launch_intent(record).get("action") or "")
        if (
            state != CardState.READY
            and isinstance(runtime.host, CommandHostRuntime)
            and runtime.host.mode == "real"
        ):
            closed = card(ref)
            if closed is None:
                continue
            try:
                cleanup = runtime.cleanup.cleanup(closed, record, "inactive")
            except Exception as exc:  # noqa: BLE001 - one record's failure is recorded, never ends the tick
                outcomes.append(
                    {
                        "status": "degraded",
                        "step": "owned-cleanup",
                        "ref": ref,
                        "action": "cleanup-failed",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            outcomes.append(
                {
                    "step": "owned-cleanup",
                    "ref": ref,
                    "status": cleanup["status"],
                    "reason": cleanup["reason"],
                    "progress": cleanup["progress"],
                }
            )
            if not cleanup["progress"].get("heads_stopped"):
                continue
            forget_role_head(record, WORKER_ROLE)
            forget_role_head(record, REVIEW_ROLE)
            record.workspace_settled = True
            stopped = None
        else:
            stopped = _stop_record_heads(runtime, record, ref, state)
        if stopped is not None:
            outcomes.append(stopped)
            continue
        # Keep the settled record: its workspace is the checkout the next claim must reuse, and every head
        # and unresolved intent it owned is confirmed gone.
        if state == CardState.READY:
            continue
        records.pop(ref)
        closed = card(ref)
        outcomes.append(
            {
                "status": "ok",
                "step": "production-reconcile",
                "ref": ref,
                "action": "record-removed",
                "reason": "card left the active dispatcher cycle",
                "record_state": record.state,
                "card_state": state,
                **({"stopped_launch": intent_action} if intent_action else {}),
                # A decision/operation card closes here once the PO completed it (or anyone moved it).
                **(
                    {"po_completion": completion_state(closed)}
                    if record.po_submission and closed is not None
                    else {}
                ),
            }
        )

    divergences = payload.get("controlled_divergences")
    open_refs = (
        {
            str(divergence.get("pilot_ref") or "")
            for divergence in divergences
            if isinstance(divergence, dict) and divergence_is_open(divergence)
        }
        if isinstance(divergences, list)
        else set()
    )
    for ref in sorted(open_refs - active_refs):
        if fenced(ref):
            continue
        state = card_state(ref)
        if state is None or state in ACTIVE_STATES:
            continue
        closed_ids = _close_divergences_for_ref(payload, ref, state)
        if closed_ids:
            outcomes.append(
                {
                    "status": "ok",
                    "step": "production-reconcile",
                    "ref": ref,
                    "action": "divergences-closed",
                    "reason": "card left the active dispatcher cycle",
                    "card_state": state,
                    "divergence_ids": closed_ids,
                }
            )
    return outcomes


def _workspace_conflicts(runtime: Any, records: dict[str, DispatcherRecord]) -> list[dict[str, Any]]:
    """One degraded outcome per live card whose checkout is not the one its attempt recorded."""
    if not isinstance(runtime.host, CommandHostRuntime) or runtime.host.mode != "real":
        return []
    outcomes: list[dict[str, Any]] = []
    for ref, record in sorted(records.items()):
        try:
            action, reason = "workspace-identity-conflict", runtime.cleanup.identity_conflict(ref, record)
        except HostError as exc:
            action, reason = "workspace-identity-unread", str(exc)
        if reason:
            outcomes.append(
                {
                    "status": "degraded",
                    "step": "owned-cleanup",
                    "ref": ref,
                    "action": action,
                    "reason": reason,
                }
            )
    return outcomes


def _stop_record_heads(
    runtime: Any,
    record: DispatcherRecord,
    ref: str,
    card_state: str,
) -> dict[str, Any] | None:
    """Stop every head owned by one record, or preserve the record and report the refusal."""
    intent = launch_intent(record)
    if intent:
        failure = stop_launch_intent(runtime, record, intent, str(intent.get("role") or ""))
        if failure is not None:
            return {
                "status": "degraded",
                "step": "production-reconcile",
                "ref": ref,
                "action": "launch-intent-stop-unconfirmed",
                "reason": f"the head of an unresolved launch could not be stopped: {failure}",
                "record_state": record.state,
                "card_state": card_state,
            }
        # `stop_launch_intent` settled the role by its saved identity or used the workspace fallback itself:
        # never widen the former into a workspace-wide stop.
        record.workspace_settled = True
    if not record.needs_settling():
        return None
    try:
        # Stop by role identity: a create-time handle can alias another head, so the host resolves a saved
        # leaf to its current handle. The workspace-wide stop is only for legacy records that never got a
        # role identity, where nothing else settles an unnamed possible head.
        if record.owns_head(REVIEW_ROLE):
            runtime.host.stop_head(record, REVIEW_ROLE, STOPPED_BY_RECONCILIATION)
        if record.owns_head(WORKER_ROLE):
            runtime.host.stop_head(record, WORKER_ROLE, STOPPED_BY_RECONCILIATION)
        if not record.owns_head() and record.workspace and not record.workspace_settled:
            runtime.host.stop_workspace(record)
    except HostError as exc:
        return {
            "status": "degraded",
            "step": "production-reconcile",
            "ref": ref,
            "action": "head-stop-unconfirmed",
            "reason": f"the card left the active cycle, but its heads could not be stopped: {exc}",
            "record_state": record.state,
            "card_state": card_state,
        }
    forget_role_head(record, WORKER_ROLE)
    forget_role_head(record, REVIEW_ROLE)
    if record.workspace:
        record.workspace_settled = True
    return None


def _close_divergences_for_ref(payload: dict[str, Any], ref: str, card_state: str) -> list[str]:
    divergences = payload.get("controlled_divergences")
    if not isinstance(divergences, list):
        return []
    closed_ids: list[str] = []
    for divergence in divergences:
        if not isinstance(divergence, dict) or divergence.get("pilot_ref") != ref:
            continue
        if not divergence_is_open(divergence):
            continue
        close_divergence(divergence, f"card left the active dispatcher cycle (state={card_state})")
        closed_ids.append(str(divergence.get("id") or ""))
    return closed_ids


def _current_card(runtime: Any, ref: str) -> dict[str, Any] | None:
    """The card as the board has it right now, or None when it could not be asked.

    None means "skip this ref this tick", never "gone": a transient backend error must not look like the
    card left the cycle. A card the board says is gone comes back as a `not_found` state.
    """
    try:
        return runtime.reader.show(ref)
    except TaskError as exc:
        return {"ref": ref, "state": "not_found"} if exc.code == "not_found" else None
    except Exception:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        return None


def _production_mutation_guard(runtime: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The refusal of a tick that may not write the production state, or None.

    Another owner holds the pipeline, or the state is in a phase this dispatcher does not write. A missing
    state reads as phase `new` and passes, which is how the first tick takes ownership.
    """
    owner = str(payload.get("owner") or "")
    if owner and owner != runtime.owner:
        return {
            "status": "blocked",
            "step": "production-guard",
            "reason": "production ownership fence is held by another owner",
            "owner": owner,
        }
    phase = str(payload.get("phase") or "new")
    if phase not in {"new", "production"}:
        return {
            "status": "blocked",
            "step": "production-guard",
            "reason": "production state is not writable",
            "phase": phase,
        }
    return None


def _production_tasks(runtime: Any, states: set[str]) -> list[dict[str, Any]]:
    return sorted(select_cards(runtime.reader, states=states), key=_task_sort_key)


def _production_tick_active(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> dict[str, Any]:
    ref = task["ref"]
    with tick_stage("board_read"):
        task = runtime.reader.show(ref)
    record = records.get(ref)
    if record is not None and record.activation_recovery is not None:
        return runtime._tick_task(task, records, payload, record.attempt_id)
    mismatch = _production_active_mismatch(runtime, task, record, records, payload)
    if mismatch is not None:
        return mismatch
    attempt_id = (
        record.attempt_id if record is not None and record.attempt_id else production_adopt_attempt_id(ref)
    )
    restored = settle_interrupted_freeze(runtime, ref, records, payload)
    if restored is not None:
        return restored
    outcome = runtime._tick_task(task, records, payload, attempt_id)
    return outcome


def _production_active_mismatch(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord | None,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    if record is None:
        return None
    actual_worker = task.get("claim", {}).get("worker")
    if actual_worker in (None, record.worker):
        return None
    stopped = _stop_record_heads(runtime, record, task["ref"], str(task.get("state") or ""))
    if stopped is not None:
        stopped["step"] = "production-recovery"
        stopped["reason"] = (
            "active task claim no longer matches production record, and its heads could not be "
            f"stopped: {stopped['reason']}"
        )
        return stopped
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason="production recovery blocked: active task claim no longer matches production record",
        request_id=_attempt_request_id(record.attempt_id, "active-mismatch-blocked", task["ref"]),
        terminal_state="blocked",
        disposition="blocked",
        # A claim/record disagreement is not an uncharged head bring-up infrastructure failure.
        blocked_reason="other",
    )
    divergence = record_divergence(
        payload,
        record.attempt_id,
        task["ref"],
        "production-recovery",
        "active_claim_mismatch",
        expected={"worker": record.worker, "state": task.get("state")},
        actual={"worker": actual_worker, "state": task.get("state")},
        details=["worker"],
    )
    records.pop(task["ref"], None)
    return {
        "status": "blocked",
        "step": "production-recovery",
        "ref": task["ref"],
        "reason": "active task claim no longer matches production record",
        "divergence_id": divergence["id"],
    }


def _production_claim_ready(
    runtime: Any,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    fence: dict[str, Any] | None = None,
    blocked_scopes: dict[str, set[str]] | None = None,
) -> dict[str, Any] | None:
    fence = fence or {"sprints": set(), "projects": set(), "refs": set()}
    blocked_sprints = set((blocked_scopes or {}).get("sprints") or ())
    blocked_projects = set((blocked_scopes or {}).get("projects") or ())
    active_code: dict[str, list[str]] = {}
    for active in _production_tasks(runtime, set(ACTIVE_STATES)):
        if active.get("type") == "code" and active.get("project") and not is_steward_report(active):
            active_code.setdefault(str(active["project"]), []).append(str(active["ref"]))
    skipped: list[dict[str, Any]] = []
    sprint_cache: dict[str, dict[str, Any]] = {}
    sprint_errors: dict[str, str] = {}
    blockers: dict[str, Any] = {}
    for task in _production_tasks(runtime, {CardState.READY}):
        record = records.get(task["ref"])
        if record is not None and record.activation_recovery is not None:
            skipped.append({"ref": task["ref"], "reason": "production activation recovery remains owed"})
            continue
        if is_steward_report(task):
            skipped.append({"ref": task["ref"], "reason": "steward report is not claimable"})
            continue
        # A card held by a wait card stays in Ready until the wait delivers its outcome to it.
        if waits := pending_wait_blockers(runtime, task, blockers):
            skipped.append({"ref": task["ref"], "reason": "blocked by pending wait " + ", ".join(waits)})
            continue
        if fenced_task(fence, task):
            skipped.append(
                {
                    "ref": task["ref"],
                    "reason": "the sprint holding this project has no working declared observer",
                }
            )
            continue
        sprint_ref = str(task.get("sprint") or "")
        project = str(task.get("project") or "")
        # A card blocked in this cycle closes its own sprint and project to new claims, nothing beyond.
        if sprint_ref and sprint_ref in blocked_sprints:
            skipped.append(
                {
                    "ref": task["ref"],
                    "reason": "this sprint has a card blocked in this cycle",
                }
            )
            continue
        if project and project in blocked_projects:
            skipped.append(
                {
                    "ref": task["ref"],
                    "reason": "this project has a card blocked in this cycle",
                }
            )
            continue
        if sprint_ref:
            sprint = sprint_cache.get(sprint_ref)
            if sprint is None and sprint_ref not in sprint_errors:
                try:
                    sprint = runtime.sprints.show(sprint_ref, include_cards=False)
                except TaskError as exc:
                    sprint_errors[sprint_ref] = exc.message
                else:
                    sprint_cache[sprint_ref] = sprint
            if sprint_ref in sprint_errors:
                skipped.append(
                    {
                        "ref": task["ref"],
                        "reason": "linked sprint cannot be read: " + sprint_errors[sprint_ref],
                    }
                )
                continue
            assert sprint is not None
            if sprint.get("status") != "open":
                skipped.append({"ref": task["ref"], "reason": "linked sprint is stopped or closed"})
                continue
        if task.get("type") == "code" and (refusal := workspaces_admission_refusal(runtime.data_dir)):
            skipped.append({"ref": task["ref"], "reason": refusal})
            continue
        if task.get("type") == "code" and project:
            code_cap = runtime.catalog.code_concurrency(project)
            holders = active_code.get(project, [])
            if len(holders) >= code_cap:
                skipped.append({"ref": task["ref"], "reason": code_slot_wait(project, code_cap, holders)})
                continue
        attempt_id = new_attempt_id()
        try:
            outcome = claim_ready_task(runtime, task, records, payload, attempt_id, fresh_attempt=True)
        except TaskError as exc:
            if exc.code in {"capacity_reached", "claim_conflict", "live_work", "predecessor_open"}:
                skipped.append({"ref": task["ref"], "reason": exc.message})
                continue
            raise
        # Any registered claim skip moves the pass on to the next Ready card. One missing from
        # `CLAIM_SKIP_ACTIONS` falls through to the return below and ends the pass.
        if is_claim_skip(outcome):
            reason = str(outcome.get("reason") or "head resource is not ready")
            skip: dict[str, Any] = {"ref": task["ref"], "reason": reason}
            if until := skip_until(outcome):
                skip["until"] = until
            skipped.append(skip)
            continue
        if skipped:
            outcome["skipped_ready"] = skipped
        return outcome
    if skipped:
        return {
            "status": "skipped",
            "step": "production-claim",
            "reason": "no claimable Ready task",
            "skipped_ready": skipped,
        }
    return None


def _task_sort_key(task: dict[str, Any]) -> tuple[int, str, str]:
    return (int(task.get("position") or 0), str(task.get("ref") or ""), str(task.get("id") or ""))


@contextlib.contextmanager
def _recorded_step(errors: list[dict[str, str]]) -> Iterator[None]:
    """One tick step whose failure is recorded in `errors` and never ends the tick."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - the step's failure is recorded for the tick's result
        errors.append(_unexpected_error("", exc))


def _unexpected_error(reference: str, exc: Exception) -> dict[str, str]:
    return {
        "ref": reference,
        "code": "unexpected_error",
        "message": exc.__class__.__name__,
    }


#: The most uncharged budget candidates one tick resolves; a backlog drains a page a tick.
BUDGET_CANDIDATE_PAGE = 200


def _reconcile_sprint_budget(runtime: Any) -> list[dict[str, Any]]:
    """Charge each durable card event once, using its audit identity as the budget request id.

    Reads one page of the uncharged candidates (`ummanu.board.budget_candidates`). A candidate leaves that
    set by a charge or by a terminal marker under the same charge id: unlinked card, no budget type or an
    invalid taxonomy. A failed card lookup keeps it for a later tick; there is no cursor to pass it by.
    """
    instance = getattr(runtime.catalog, "instance", {})
    thresholds = budget_thresholds(instance if isinstance(instance, dict) else None)
    writer = SprintWriter(
        runtime.reader.client,
        data_dir=Path(getattr(runtime, "data_dir", None) or Path(runtime.audit.board_dir).parent),
        thresholds=thresholds,
    )
    outcomes: list[dict[str, Any]] = []
    sprint_cache: dict[str, str | None] = {}
    for event in runtime.audit.uncharged_budget_candidates(limit=BUDGET_CANDIDATE_PAGE):
        reference = str(event.get("ref") or "")
        identity = str(event.get("event_id") or event.get("request_id") or "")
        if not reference or reference.startswith("sprint:") or not identity:
            continue
        request_id = "sprint-budget-" + identity
        try:
            event_type = _budget_event_type(event)
        except TerminalTaxonomyValidationError as exc:
            # A corrupt record must not keep later events from their budget charge. It cannot change, so it
            # is reported once and marked.
            outcomes.append(
                {
                    "status": "degraded",
                    "step": "sprint-budget",
                    "action": "terminal-taxonomy-invalid",
                    "ref": reference,
                    "reason": str(exc),
                }
            )
            _record_unclassified_budget_event(runtime, event, request_id, identity, str(exc))
            continue
        if event_type is None:
            # The candidate predicate is wider than the classifier, and this answer is as final as the
            # record it was read from.
            _record_unclassified_budget_event(runtime, event, request_id, identity, "no budget event type")
            continue
        sprint = _event_sprint(runtime, event, sprint_cache)
        if sprint is None:
            # A failed lookup stays eligible for the next tick: only a successful one that proves the card
            # unlinked gets a terminal marker.
            continue
        if not sprint:
            _record_unlinked_budget_event(runtime, event, request_id, identity, event_type)
            continue
        result = writer.record_budget(
            role="dispatcher",
            actor=runtime.owner,
            reference=sprint,
            event_type=event_type,
            request_id=request_id,
            source_event_id=identity,
        )
        outcomes.append(
            {
                "status": "ok",
                "step": "sprint-budget",
                "sprint": sprint,
                "ref": reference,
                "event_type": event_type,
                "hard_stopped": result["sprint"]["status"] == "stopped",
            }
        )
    return outcomes


def _event_sprint(runtime: Any, event: dict[str, Any], cache: dict[str, str | None]) -> str | None:
    reference = str(event.get("ref") or "")
    if reference in cache:
        return cache[reference]
    payload = event.get("payload")
    if event.get("kind") == "created" and isinstance(payload, dict):
        sprint = str(payload.get("sprint") or "")
    else:
        try:
            sprint = str(runtime.reader.show(reference).get("sprint") or "")
        except TaskError:
            sprint = None
    cache[reference] = sprint
    return sprint


def _record_unlinked_budget_event(
    runtime: Any,
    event: dict[str, Any],
    request_id: str,
    source_event_id: str,
    event_type: str,
) -> None:
    """Durably remember that a budget-shaped card event has no sprint to charge.

    Written under the request id a charge would use. A card's sprint link is assigned at creation and
    cannot appear later, so this is terminal.
    """
    runtime.audit.append(
        request_id,
        {
            "event_id": "evt_budget_unlinked_" + source_event_id,
            "schema_version": 1,
            "occurred_at": now_rfc3339(),
            "actor": {"role": "dispatcher", "id": runtime.owner},
            "kind": "budget_unlinked",
            "outcome": "success",
            "task_id": str(event.get("task_id") or ""),
            "ref": str(event.get("ref") or ""),
            "backend": dict(event.get("backend") or {}),
            "request_id": request_id,
            "payload": {"source_event_id": source_event_id, "event_type": event_type},
        },
    )


def _record_unclassified_budget_event(
    runtime: Any,
    event: dict[str, Any],
    request_id: str,
    source_event_id: str,
    reason: str,
) -> None:
    """Durably remember that a budget candidate is no budget event, under its charge id.

    `_budget_event_type` reads only the committed record, so its answer cannot change: the marker keeps the
    candidate from being classified again every tick.
    """
    runtime.audit.append(
        request_id,
        {
            "event_id": "evt_budget_unclassified_" + source_event_id,
            "schema_version": 1,
            "occurred_at": now_rfc3339(),
            "actor": {"role": "dispatcher", "id": runtime.owner},
            "kind": "budget_unclassified",
            "outcome": "success",
            "task_id": str(event.get("task_id") or ""),
            "ref": str(event.get("ref") or ""),
            "backend": dict(event.get("backend") or {}),
            "request_id": request_id,
            "payload": {"source_event_id": source_event_id, "reason": reason},
        },
    )


def _budget_event_type(event: dict[str, Any]) -> str | None:
    payload = event.get("data") if event.get("record_type") == Event.RECORD_TYPE else event.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    marker = str(payload.get("marker") or "")
    if event.get("kind") in {"verdict", EventKind.CARD_VERDICTED.value} and marker == "review:red":
        return "red_review"
    if event.get("record_type") == Event.RECORD_TYPE:
        transition = event.get("transition") if isinstance(event.get("transition"), dict) else {}
        target = str(transition.get("target") or "")
        source = str(transition.get("source") or "")
    elif event.get("kind") == "moved":
        target = str(payload.get("to") or "")
        source = str(payload.get("from") or "")
    else:
        target = source = ""
    if target and payload.get(WAIT_OUTCOME_KEY):
        # A wait card's outcome, or a dependent it Blocked, is not a pipeline restart.
        return None
    if target:
        request_id = str(event.get("request_id") or "")
        if target == CardState.BLOCKED:
            if payload.get("terminal_taxonomy") is None:
                # Committed without a taxonomy: keep its durable action-token accounting rather than
                # inventing a classification from prose or current state.
                return (
                    "infrastructure_blocked"
                    if bring_up_failure_class(request_id) == FAILURE_CLASS_INFRASTRUCTURE
                    else "blocked"
                )
            # A committed taxonomy owns its disposition: an assessment reslice can target Blocked without
            # being a blocked disposition.
            return budget_event_type(read_terminal_taxonomy(payload, disposition=None))
        if target == CardState.READY and source in ACTIVE_STATES:
            # A worker whose provider failed with no launchable head waits in Ready for that provider: not a
            # restart, so nothing is charged.
            return None if is_provider_unavailable_return(request_id) else "preempt"
        if target == CardState.IN_PROGRESS and "gate-red" in request_id:
            return "red_ci"
    if event.get("kind") == "created":
        budget_event = str(payload.get("budget_event") or "")
        if budget_event in {"recreated_task", "hotfix"}:
            return budget_event
    return None
