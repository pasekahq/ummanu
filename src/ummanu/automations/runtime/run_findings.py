"""Findings read from a standing agent's own `runs.jsonl`, for doctor and `automations health`.

Busy-without-advance: a supervised head answers its role's ticks with busy skips past the threshold
while nothing advances. Lock-refused: ticks in a row lose the run lock, so its holder is stuck.
No-work (`no_work`, also red in health): the ticks answer, but the role does nothing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

#: Standing agents whose ticks raise a supervised head.
STANDING_AGENTS = ("curator", "steward", "retro")
#: Hours a dispatch stream may stay busy-skipped before doctor names it, per (agent, dispatch event).
#: A daily run (retro, the steward's deep sweep) missed once is already a finding.
BUSY_WITHOUT_ADVANCE_HOURS = {
    ("curator", "dispatch"): 6,
    ("steward", "dispatch"): 6,
    ("steward", "deep-sweep"): 0,
    ("retro", "dispatch"): 0,
}
#: The progress record that answers each dispatch event; `memory_write` with result ok also counts.
_PROGRESS = {"dispatch": "advance", "deep-sweep": "deep-sweep-advance"}
#: Consecutive `lock-refused` records that make a red finding.
LOCK_REFUSED_STREAK = 3
#: Heads started in a row for one dispatch stream, with no advance, that make a finding.
STARTS_WITHOUT_ADVANCE = 3
BUSY_SKIP = "supervised-busy-skip"
_BUSY = frozenset({BUSY_SKIP, "busy-skip"})
# A fresh head restarts the clock: its predecessor's stall no longer blocks ticks.
_STARTED = frozenset({"supervised-started", "created", "ephemeral-restart", "watchdog-restart"})


def read_runs(runs: Path) -> list[dict]:
    """The decodable records of `runs.jsonl`, in order; a torn or foreign line is skipped alone."""
    try:
        lines = runs.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def busy_without_advance(
    agent: str, records: list[dict], *, now: datetime | None = None
) -> list[dict[str, object]]:
    """One finding per dispatch stream of `agent` busy-skipped past its threshold with no progress."""
    findings: list[dict[str, object]] = []
    for (owner, stream), hours in BUSY_WITHOUT_ADVANCE_HOURS.items():
        if owner != agent:
            continue
        since: datetime | None = None
        skips = 0
        for record in records:
            kind, action = record.get("event"), record.get("action")
            progress = kind == _PROGRESS[stream] or (kind == "memory_write" and record.get("result") == "ok")
            if progress or (kind == stream and action in _STARTED):
                since, skips = None, 0
            elif kind == stream and action in _BUSY:
                skips += 1
                since = since or _time(record.get("ts"))
        if since is None:
            continue
        busy = (now or datetime.now(UTC)) - since
        if busy < timedelta(hours=hours):
            continue
        findings.append(
            {
                "code": "automation_busy_without_advance",
                "agent": agent,
                "dispatch": stream,
                "busy_since": since.isoformat(),
                "busy_skips": skips,
                "threshold_hours": hours,
                "message": (
                    f"{stream}: supervised head busy since {since.isoformat()} "
                    f"({int(busy.total_seconds() // 3600)}h, {skips} busy skip(s)) without "
                    f"{_PROGRESS[stream]}; threshold {hours}h"
                ),
            }
        )
    return findings


def trailing_busy_skips(records: list[dict]) -> int:
    """How many of the latest head dispatches in a row were busy skips."""
    count = 0
    for record in reversed(records):
        action = record.get("action")
        if action in _BUSY:
            count += 1
        elif action in _STARTED or action == "supervised-start-failed":
            break
    return count


def lock_refused(agent: str, records: list[dict]) -> dict[str, object] | None:
    """The finding when the latest LOCK_REFUSED_STREAK or more records of `agent` are all lock refusals."""
    streak: list[dict] = []
    for record in reversed(records):
        if record.get("event") != "lock-refused":
            break
        streak.append(record)
    if len(streak) < LOCK_REFUSED_STREAK:
        return None
    first = streak[-1]
    holder = streak[0].get("holder_pid")
    return {
        "code": "automation_lock_refused",
        "agent": agent,
        "holder_pid": holder,
        "refused_since": first.get("ts"),
        "refusals": len(streak),
        "message": (
            f"{len(streak)} ticks in a row refused the run lock since {first.get('ts')}; holder pid {holder}"
        ),
    }


def no_work(agent: str, records: list[dict]) -> list[dict[str, object]]:
    """The findings of a role whose ticks answer while it does no work.

    Its last precheck refused the pending record, the last dispatch of a stream raised no head, or heads
    keep starting and none advances. An advance settles its stream; a precheck that finds nothing new
    settles `dispatch`, whose work it looked for.
    """
    findings: list[dict[str, object]] = []

    def found(code: str, message: str) -> None:
        findings.append({"code": code, "agent": agent, "message": message})

    last = next((r for r in reversed(records) if r.get("event") in {"precheck", "advance"}), {})
    if last.get("result") == "pending-refused":
        found(
            "automation_pending_refused",
            f"the pending record is refused since the precheck of {last.get('ts')}, so no head starts: "
            f"{last.get('error') or 'no reason recorded'}",
        )
    for owner, stream in BUSY_WITHOUT_ADVANCE_HOURS:
        if owner != agent:
            continue
        failure: dict | None = None
        starts: list[object] = []
        for record in records:
            kind, action = record.get("event"), record.get("action")
            idle = stream == "dispatch" and kind == "precheck" and record.get("result") == "no-change"
            if kind == _PROGRESS[stream] or idle:
                failure, starts = None, []
            elif kind != stream:
                continue
            elif action in _STARTED:
                failure = None
                starts.append(record.get("ts"))
            elif action in _BUSY or action == "paused":
                failure = None
            elif record.get("result") == "error":
                failure = record
        if failure is not None:
            found(
                "automation_start_failed",
                f"{stream}: the last tick raised no head at {failure.get('ts')}: "
                f"{failure.get('error') or failure.get('action') or 'no reason recorded'}",
            )
        if len(starts) >= STARTS_WITHOUT_ADVANCE:
            found(
                "automation_starts_without_advance",
                f"{stream}: {len(starts)} heads started since {starts[0]} without {_PROGRESS[stream]}",
            )
    return findings
