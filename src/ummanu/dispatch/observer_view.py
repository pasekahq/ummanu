"""Observer state as an operator reads it from the production payload."""

from __future__ import annotations

import time
from typing import Any

from ummanu.dispatch.observer_head import observer_alive
from ummanu.dispatch.observer_state import (
    ObserverRecord,
    load_observers,
)


def observer_snapshot(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Observer state as an operator reads it, without opening a transcript."""
    rows = []
    now = time.time()
    for ref, record in sorted(load_observers(payload).items()):
        liveness = observer_alive(record, now=now)
        idle_reason = _idle_reason_at(record, now)
        rows.append(
            {
                "sprint": ref,
                "head": record.head,
                # The fallback profile actually running; empty when the declared `head` itself runs.
                "fallback_head": record.fallback_head,
                "state": record.state,
                "state_reason": idle_reason or record.state_reason,
                "workspace": record.workspace,
                "handle": record.handle,
                "leaf": record.leaf,
                "launches": record.launches,
                "alive": liveness["alive"],
                "pid_known": liveness["pid_known"],
                "heartbeat_state": liveness["reason"],
                # False on a head adopted from a launch intent whose pane was never recorded: it is stopped by
                # workspace, not by handle.
                "handle_known": bool(record.handle),
                "abandoned_handle": record.abandoned_handle,
                # False on a head launched without its sprint binding: it is alive and every write of its role
                # is refused, which no other field shows.
                "bound": record.bound,
                "last_action": record.last_action,
                "last_action_at": record.last_action_at,
                "deferred_reason": record.deferred_reason,
                "stopped_reason": record.stopped_reason,
                "paused": record.paused_at > 0,
                "idle_since": record.idle_since if idle_reason else 0.0,
                "idle_reason": idle_reason,
                "delivery": record.delivery.to_json(),
                "wake_liveness": record.wake_liveness.to_json(),
                "launch_attempts": record.launch_attempts,
                "launch_next_at": record.launch_next_at,
            }
        )
    return rows


def _idle_reason_at(record: ObserverRecord, now: float) -> str:
    """The idle explanation of a head idle right now, its quiet age read at `now`; empty otherwise."""
    if record.state != "idle-grace":
        return ""
    if not record.idle_since:
        return record.idle_reason
    return f"{record.idle_reason}; its terminal has been quiet for {int(now - record.idle_since)}s"
