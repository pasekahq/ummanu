"""Observer head primitives shared by the observer flows.

Tunables, lifecycle event kinds, head liveness, record state and stopping one head.
"""

from __future__ import annotations

import time
from typing import Any

from ummanu.dispatch.heartbeat import sprint_task
from ummanu.dispatch.observer_state import ObserverRecord, QuietStopJudgement, put_observers
from ummanu.dispatch.types import HostError
from ummanu.dispatch.watchdog import (
    head_run_process_status,
    heartbeat_is_dead,
    heartbeat_is_live_match,
    heartbeat_is_mismatch,
    initial_output_stall_seconds,
    pid_file_path,
)
from ummanu.infra.env import positive_int
from ummanu.runtime.local_pty_head import RunEnd

OBSERVER_ROLE = "observer"
OBSERVER_PID_KIND = "observer"

# Pane readiness is the positive signal for the next durable event delivery.
OBSERVER_ACK_DEADLINE_DEFAULT_SECONDS = 30 * 60
# Compatibility ceiling for records without an attested provider-progress source.
OBSERVER_TURN_CEILING_DEFAULT_SECONDS = 3 * 60 * 60
# Unadmitted provider sources use a separate ceiling from no-source compatibility records.
OBSERVER_UNPROVEN_TURN_CEILING_DEFAULT_SECONDS = 15 * 60
OBSERVER_WAKE_RETRY_INITIAL_SECONDS = 30
OBSERVER_WAKE_RETRY_MAX_SECONDS = 5 * 60
# Bounded refused deliveries prevent an unreachable head from retrying forever.
OBSERVER_WAKE_MAX_ATTEMPTS_DEFAULT = 3
# Heads one unacknowledged batch may replace before the sprint waits fenced on the owner.
OBSERVER_MAX_REPLACEMENTS = 2

EVENT_LAUNCHED = "observer_launched"
EVENT_RELAUNCHED = "observer_relaunched"
EVENT_STOPPED = "observer_stopped"
EVENT_DEFERRED = "observer_launch_deferred"
EVENT_PROVIDER_FANOUT_BLOCKED = "observer_codex_provider_fanout_blocked"


def observer_pid_file(reference: str) -> str:
    return pid_file_path(OBSERVER_PID_KIND, reference)


class ObserverLaunchAborted(HostError):
    """A bring-up that failed after the head's terminal had already been created.

    An empty `handle` means nothing of that head is left running. A non-empty one means the host
    could not close the terminal it opened, so the head is assumed alive: the caller keeps the
    handle in the record and retries the stop.
    """

    def __init__(
        self,
        message: str,
        *,
        handle: str = "",
        leaf: str = "",
        workspace: str = "",
        pid_file: str = "",
        run: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.handle = handle
        self.leaf = leaf
        self.workspace = workspace
        self.pid_file = pid_file
        self.run = dict(run or {})
        self.evidence = dict(evidence or {})


def observer_head_status(record: ObserverRecord) -> dict[str, Any]:
    """Read this observer's launch identity once, retaining its liveness classification.

    A missing or unreadable identity is not positive evidence of death; only a
    confirmed-dead process permits a replacement.
    """
    return head_run_process_status(
        record.pid_file or observer_pid_file(record.sprint),
        run=record.head_run,
        role="observer",
        task=sprint_task(record.sprint),
        leaf=record.leaf,
    )


def observer_alive(
    record: ObserverRecord,
    *,
    end: RunEnd | None = None,
    now: float | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Observer liveness with its evidence.

    A proven run end (`observer_head_end`) is death; an unreadable pid file alone is
    inconclusive; a new head is alive during its grace period. Reuse a supplied status.
    """
    now = time.time() if now is None else now
    status = observer_head_status(record) if status is None else status
    if heartbeat_is_mismatch(status):
        return {
            "alive": False,
            "reason": "heartbeat-identity-mismatch",
            "pid_known": True,
            "identity_mismatch": True,
        }
    if end is not None:
        return {"alive": False, "reason": end.describe(), "pid_known": True}
    if status.get("known"):
        return {"alive": heartbeat_is_live_match(status), "reason": "pid", "pid_known": True}
    grace = initial_output_stall_seconds()
    if record.launched_at and now - record.launched_at <= grace:
        return {"alive": True, "reason": "pid-not-written-yet", "pid_known": False}
    return {"alive": False, "reason": "pid-file-is-unreadable", "pid_known": False}


def observer_head_end(runtime: Any, record: ObserverRecord, status: dict[str, Any]) -> RunEnd | None:
    """This observer run's proven end, or None, from its journal and launch boot."""
    return runtime.host.head_run_end(
        record.head_run,
        heartbeat_state=str(status.get("state") or ""),
        launched_boot=record.launched_boot,
    )


def observer_head_is_dead(status: dict[str, Any], end: RunEnd | None) -> bool:
    """Whether the observer's recorded process is positively dead.

    A readable identity naming a pid gone or unreaped on this boot, or a proven run end.
    Anything else is inconclusive.
    """
    return heartbeat_is_dead(status) or end is not None


def observer_ack_deadline_seconds() -> int:
    """How long one delivery may stay unacknowledged before it is sent again."""
    return positive_int("UMMANU_OBSERVER_ACK_DEADLINE_SECONDS", OBSERVER_ACK_DEADLINE_DEFAULT_SECONDS)


def observer_turn_ceiling_seconds() -> int:
    """How long one head may hold a batch while never being seen ready for input."""
    return positive_int("UMMANU_OBSERVER_TURN_CEILING_SECONDS", OBSERVER_TURN_CEILING_DEFAULT_SECONDS)


def observer_unproven_turn_ceiling_seconds() -> int:
    """How long a head whose provider source was never admitted may hold a batch."""
    return positive_int(
        "UMMANU_OBSERVER_UNPROVEN_TURN_CEILING_SECONDS",
        OBSERVER_UNPROVEN_TURN_CEILING_DEFAULT_SECONDS,
    )


def observer_wake_max_attempts() -> int:
    """How many refused wake deliveries of one batch are retried before the head is replaced."""
    return positive_int("UMMANU_OBSERVER_WAKE_MAX_ATTEMPTS", OBSERVER_WAKE_MAX_ATTEMPTS_DEFAULT)


def _set_observer_state(record: ObserverRecord, state: str, *, reason: str = "") -> None:
    """Keep work state and reason without turning repeated ticks into new transitions."""
    if record.state == state and record.state_reason == reason:
        return
    changed_state = record.state != state
    record.state = state
    record.state_reason = reason
    if changed_state:
        record.last_action = state
        record.last_action_at = time.time()


def _head_may_be_running(record: ObserverRecord) -> bool:
    """Whether a terminal of this record's head may still be up.

    A launch intent counts: it is written before the host is called, so a record that carries one
    may well have a head behind it, and the workspace is where that head is, handle or no handle.
    """
    return bool(record.handle) or (record.head_possible and bool(record.workspace))


def _needs_teardown(record: ObserverRecord) -> bool:
    """Whether the stop still has something of this record to give back to Orca.

    A head that may be up is one such thing, a workspace the bring-up may have registered is the
    other, and they do not arrive or leave together.
    """
    return _head_may_be_running(record) or (record.workspace_live and bool(record.workspace))


def _observer_launch_backoff(attempts: int) -> int:
    """The persisted delay one bring-up attempt of an observer head buys. One series, one place."""
    return min(
        OBSERVER_WAKE_RETRY_INITIAL_SECONDS * (2 ** (max(attempts, 1) - 1)),
        OBSERVER_WAKE_RETRY_MAX_SECONDS,
    )


def stop_observer_head(
    runtime: Any, record: ObserverRecord, *, judgement: QuietStopJudgement | None = None
) -> bool:
    """Stop an observer; return false when the host cannot confirm removal.

    Ordinary rotation supplies a judgement with activity epoch and pid liveness:
    the runtime checks the same head is still quiet under its lock. Emergency,
    operator, freeze and policy stops are unconditional. Preserve the record for
    any refused stop, including a live or indeterminate head.
    """
    if not _needs_teardown(record):
        return True
    if observer_alive(record).get("identity_mismatch"):
        # The recorded PID is a live foreign process.  Keep the record and let an operator resolve
        # the owned pane rather than signalling or replacing over it.
        return False
    try:
        if judgement is None:
            runtime.host.stop_observer(record)
        elif not runtime.host.stop_observer_if_quiescent(
            record, judgement.activity_epoch, judgement.head_process_alive
        ):
            return False
    except HostError:
        return False
    record.handle = ""
    record.leaf = ""
    record.head_possible = False
    record.workspace_live = False
    record.abandoned_handle = False
    return True


def _persist_quietly(runtime: Any, payload: dict[str, Any], observers: dict[str, ObserverRecord]) -> bool:
    """Flush the observer records mid-tick. False means only the tick's own save carries them now.

    Never raised at the caller: the head this record describes is already up or already gone, and
    the launch intent that precedes every bring-up keeps that decision recoverable.
    """
    put_observers(payload, observers)
    try:
        runtime.production_state.save(payload)
    except Exception:  # noqa: BLE001 - observer bookkeeping never fails the tick
        return False
    return True


def _first_path(delivery: dict[str, Any]) -> str:
    paths = delivery.get("paths") or []
    return str(paths[0]) if paths else ""
