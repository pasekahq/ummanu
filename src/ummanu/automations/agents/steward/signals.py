"""Deterministic anomaly signals read by the steward's precheck gate and the `/steward` skill.

Five kinds: a new Blocked card, tick incidents of the production dispatcher, a card in an active column
past STALE_HOURS, a resource health flip, and a card workspace on disk with no active card. Any one is
enough for precheck to spawn the head.

Signals dedupe by kind against state/steward/watermark.json, so an unchanged condition does not spawn
the head again. `scan` never writes the watermark; `advance` folds the scanned state in as a second
phase, so a crash between the two scans again instead of dropping a signal.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, TypedDict

from ummanu.board.legacy_codec import TASK_STATE_BY_COLUMN
from ummanu.board.models import CardState
from ummanu.runtime.paths import env_value
from ummanu.runtime.state import AgentState

from ...runtime import production_telemetry

STATE = AgentState("steward")

# "Issues" (untriaged backlog) and "Done" are excluded: a long dwell is their expected shape.
# "Assessment" is included because it waits on the observer and no watchdog times it out; this signal
# is the only thing that notices an observer that never decides.
STALE_COLUMNS = ("Ready", "In progress", "Validate", "CI", "Review", "Assessment", "Blocked")
STALE_HOURS = float(env_value("UMMANU_STEWARD_STALE_HOURS", "24"))


def _workspaces_root() -> Path:
    """Card workspaces owned by the production dispatcher, under the installation data dir.

    Resolved per scan so a rendered agent unit follows the data dir `production_telemetry` resolves.
    """
    return production_telemetry.data_dir() / "workspaces"


class StewardSignalCard(TypedDict):
    """The active-board fields steward anomaly detection reads."""

    reference: str
    state: str
    column: str
    project: str
    date_moved: int | None
    steward_report: str


class StewardSignalReader(Protocol):
    def active_cards(
        self, *, states: set[str] | None = None, project: str | None = None
    ) -> list[StewardSignalCard]: ...

    def blocked_by_steward(self, references: set[str]) -> set[str]: ...


def resolve_reader(reader: StewardSignalReader | None = None) -> StewardSignalReader:
    """Return the composed board reader; a missing one is a wiring error.

    `ummanu.automations.composition` supplies the canonical adapter. The steward has no fallback reader
    that could bypass audit and sprint guards.
    """
    if reader is None:
        raise RuntimeError("steward board reader must be supplied by the composition root")
    return reader


# Tick incidents and resource flips are read through the production dispatcher's own data plane, never
# through AgentState("pipeline"): that resolves STATE_ROOT per process, and in the steward unit's own
# worktree it names files the dispatcher never writes, whose silence looks like "nothing new".


def _empty_watermark() -> dict:
    return {
        # None, not 0: no baseline has been taken yet.
        "pipeline_incident_total": None,
        "pipeline_recovery_total": None,
        # The telemetry history the counters were read from; "" while the dispatcher stamps none.
        "pipeline_telemetry_generation": "",
        "notified_blocked": [],
        "notified_stale": {},
        "notified_orphans": [],
        "resource_status": {},
    }


def load_watermark() -> dict:
    mark = _empty_watermark()
    mark.update(STATE.load_watermark())
    return mark


def _pipeline_tick_signals(mark: dict) -> tuple[list[dict], dict]:
    """(incident and recovery hits since the watermark, the counters to fold into it).

    The unit is the incident, not the tick: `incident_total` yields the incident with the tick that
    opened it, `recovery_total` the closed one with its cause. Both counters are monotonic within one
    telemetry `generation`, so ticks in between cannot consume an unseen event.

    A first scan takes the counters as a baseline and reports nothing. A changed generation or a
    backwards counter is a reset: it is reported and the new history counts as unseen. A missing
    generation means "cannot tell", not "changed".

    Unreadable telemetry must not look like a healthy pipeline: it yields a warn hit, is logged in the
    steward's runs.jsonl, and leaves the counters where they were.
    """
    telemetry = production_telemetry.read()
    if not telemetry.available:
        STATE.log_run(telemetry.unavailable, level="warn", path=str(telemetry.path))
        return (
            [{"event": telemetry.unavailable, "level": "warn", "path": str(telemetry.path)}],
            {
                "pipeline_incident_total": mark["pipeline_incident_total"],
                "pipeline_recovery_total": mark["pipeline_recovery_total"],
                "pipeline_telemetry_generation": mark["pipeline_telemetry_generation"],
            },
        )
    generation = telemetry.generation
    pending = {
        "pipeline_incident_total": telemetry.incident_total,
        "pipeline_recovery_total": telemetry.recovery_total,
        "pipeline_telemetry_generation": generation,
    }
    seen_incidents = mark["pipeline_incident_total"]
    if seen_incidents is None:
        return [], pending
    seen_recoveries = mark["pipeline_recovery_total"] or 0
    seen_generation = str(mark["pipeline_telemetry_generation"] or "")
    replaced = bool(generation and seen_generation and generation != seen_generation)
    hits: list[dict] = []
    if replaced or telemetry.incident_total < seen_incidents or telemetry.recovery_total < seen_recoveries:
        # The state file was replaced (a restore, a rebuilt installation, a hand edit).
        STATE.log_run(
            "pipeline-telemetry-reset",
            level="warn",
            path=str(telemetry.path),
            cursor=seen_incidents,
            incident_total=telemetry.incident_total,
            recovery_total=telemetry.recovery_total,
            generation=generation,
            seen_generation=seen_generation,
        )
        hits.append(
            {
                "event": "pipeline-telemetry-reset",
                "level": "warn",
                "path": str(telemetry.path),
                "cursor": seen_incidents,
                "incident_total": telemetry.incident_total,
                "recovery_total": telemetry.recovery_total,
                "generation": generation,
                "seen_generation": seen_generation,
            }
        )
        seen_incidents = 0
        seen_recoveries = 0
    new_incidents = telemetry.incident_total - seen_incidents
    new_recoveries = telemetry.recovery_total - seen_recoveries
    if new_incidents > 0:
        # The open incident, or the closed one the recovery record carries. The failure is reported
        # before its recovery, so a recovery never arrives without what broke.
        incident = telemetry.incident or telemetry.recovery
        if incident:
            hits.append(_incident_hit(incident, new_incidents, telemetry.unhealthy))
    if new_recoveries > 0 and telemetry.recovery:
        hits.append(_recovery_hit(telemetry.recovery, new_recoveries))
    return hits, pending


def _retained_unhealthy_summary(unhealthy: tuple[dict, ...]) -> dict:
    """Group the readable diagnostics of the unhealthy ring by class, skipping malformed items.

    Counts only retained items: the per-tick `*_count` fields can prove that more existed, but not
    their class or ref.
    """
    degradation_counts: defaultdict[tuple[str, str], int] = defaultdict(int)
    degradation_refs: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    error_counts: defaultdict[str, int] = defaultdict(int)
    error_refs: defaultdict[str, set[str]] = defaultdict(set)
    for tick in unhealthy:
        if not isinstance(tick, dict):
            continue
        items = tick.get("degradations")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                step = item.get("step")
                action = item.get("action")
                if not isinstance(step, str) or not step or not isinstance(action, str) or not action:
                    continue
                group = (step, action)
                degradation_counts[group] += 1
                ref = item.get("ref")
                if isinstance(ref, str) and ref:
                    degradation_refs[group].add(ref)
        items = tick.get("errors")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                code = item.get("code")
                if not isinstance(code, str) or not code:
                    continue
                error_counts[code] += 1
                ref = item.get("ref")
                if isinstance(ref, str) and ref:
                    error_refs[code].add(ref)

    return {
        "degradations": [
            {
                "step": step,
                "action": action,
                "count": degradation_counts[(step, action)],
                "refs": sorted(degradation_refs[(step, action)]),
            }
            for step, action in sorted(degradation_counts)
        ],
        "errors": [
            {"code": code, "count": error_counts[code], "refs": sorted(error_refs[code])}
            for code in sorted(error_counts)
        ],
    }


def _incident_hit(incident: dict, incidents: int, unhealthy: tuple[dict, ...]) -> dict:
    opened = incident.get("opened")
    return {
        # The opening tick, spread whole: an operator tells a board outage from a product bug by it.
        **(opened if isinstance(opened, dict) else {}),
        "event": "pipeline-tick-unhealthy",
        "level": "warn",
        "ts": incident.get("opened_at", ""),
        "incident": incident.get("id", ""),
        "opened_seq": incident.get("opened_seq"),
        "unhealthy_ticks": incident.get("unhealthy_ticks"),
        "cause": production_telemetry.describe_incident(incident),
        # Above one, only the newest incident since the last scan is described here.
        "incidents": incidents,
        # The whole retained ring, so a newer incident's cause cannot hide other failures.
        "retained_window": _retained_unhealthy_summary(unhealthy),
    }


def _recovery_hit(recovery: dict, recoveries: int) -> dict:
    return {
        "event": "pipeline-tick-recovered",
        "level": "info",
        "ts": recovery.get("recovered_at", ""),
        "incident": recovery.get("id", ""),
        "opened_at": recovery.get("opened_at", ""),
        "opened_seq": recovery.get("opened_seq"),
        "unhealthy_ticks": recovery.get("unhealthy_ticks"),
        "recovered_seq": recovery.get("recovered_seq"),
        "recovered_at": recovery.get("recovered_at", ""),
        "recovered_status": recovery.get("recovered_status", ""),
        # The cause is repeated so one record says both what broke and that it is over.
        "cause": production_telemetry.describe_incident(recovery),
        "recoveries": recoveries,
    }


def ensure_pipeline_baseline(batch: dict) -> None:
    """Persist the pipeline counter baseline a scan just took, while none is stored.

    `advance` runs only after a head was dispatched, and a quiet scan dispatches none. Without this
    write the next unhealthy tick would meet an unset counter and be suppressed as a first scan.

    Only the pipeline fields are written; the other kinds stay on the scan/advance contract. A
    contended lock skips the write.
    """
    baseline = batch["pending"]["pipeline_incident_total"]
    if baseline is None:
        return  # unreadable telemetry: nothing was measured
    try:
        with STATE.lock():
            stored = STATE.load_watermark()
            if stored.get("pipeline_incident_total") is not None:
                return
            stored["pipeline_incident_total"] = baseline
            # One dedup state from one read: half of it would replay the recovery of an incident that
            # was never reported.
            stored["pipeline_recovery_total"] = batch["pending"].get("pipeline_recovery_total", 0)
            # The counters mean nothing without the history they were taken from.
            stored["pipeline_telemetry_generation"] = batch["pending"].get(
                "pipeline_telemetry_generation", ""
            )
            STATE.save_watermark(stored)
    except SystemExit:
        return


def _blocked_signals(mark: dict, reader: StewardSignalReader | None = None) -> tuple[list[str], list[str]]:
    """(new Blocked refs since the watermark, every ref currently Blocked)."""
    # A steward report card may end in Blocked on purpose and is not an anomaly. A report left in
    # In progress by a dead head still shows up as stale.
    blocked = [
        c["reference"]
        for c in resolve_reader(reader).active_cards(states={CardState.BLOCKED.value})
        if c["steward_report"] != "1"
    ]
    seen = set(mark["notified_blocked"])
    new = [r for r in blocked if r not in seen]
    return new, blocked


def _stale_signals(mark: dict, reader: StewardSignalReader | None = None) -> tuple[list[dict], dict]:
    """(new stale hits, {ref: date_moved} of every card reported stale at its current date_moved).

    A card fires once per dwell; moving re-arms it. The map must never hold a card that is not yet
    stale: its date_moved would match every later scan and silence the card for good.
    """
    now = time.time()
    threshold = STALE_HOURS * 3600
    notified = mark["notified_stale"]
    hits = []
    next_notified = {}
    cards = resolve_reader(reader).active_cards(
        states={TASK_STATE_BY_COLUMN[column] for column in STALE_COLUMNS}
    )
    # Output order is part of the report: columns as listed, cards in the reader's board order.
    for column in STALE_COLUMNS:
        for card in cards:
            if card["column"] != column:
                continue
            moved = card["date_moved"]
            if not moved:
                continue
            ref = card["reference"]
            if now - moved < threshold:
                continue  # not stale yet, so not recorded
            if notified.get(ref) == moved:
                next_notified[ref] = moved  # already reported for this dwell
                continue
            hits.append({"reference": ref, "column": column, "since": moved})
            next_notified[ref] = moved
    return hits, next_notified


def _resource_signals(mark: dict) -> tuple[dict, dict]:
    """(resources whose status differs from the watermark, current status of every resource).

    A recovery counts like a fresh red; a resource with no prior entry is a baseline, not a flip. Each
    flip carries the dispatcher's record of the change in `last_transition`.

    Reads the cache the production dispatcher writes instead of probing: probes cost tokens, and this
    one would describe a state the dispatcher never saw. An unreadable cache keeps the previous
    baseline, so the next real read can still show the flip.
    """
    health = production_telemetry.read_resource_health()
    if health is None:
        return {}, dict(mark["resource_status"])
    prev = mark["resource_status"]
    current = {r: entry["status"] for r, entry in health.items()}
    changed = {r: health[r] for r, s in current.items() if r in prev and prev[r] != s}
    return changed, current


def _transition_text(flip: dict) -> str:
    """One markdown line for a resource flip: the new status and, when recorded, its reasons."""
    move = flip["last_transition"]
    if not move:
        return f"-> {flip['status']}"
    at = datetime.fromtimestamp(float(move["at"]), tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"{move['from']} -> {move['to']} at {at}: {move['reason']}" + (
        f" (was: {move['from_reason']})" if move["from_reason"] else ""
    )


def _active_card_prefixes(project: str, reader: StewardSignalReader | None = None) -> set[str]:
    """Workspace-name prefixes, worker and `review-`, of every active card of `project`.

    Blocked cards are included: they keep their workspaces for human inspection.
    """
    prefixes: set[str] = set()
    for card in resolve_reader(reader).active_cards(project=project):
        reference = str(card["reference"])
        prefixes.add(f"{reference}-")
        prefixes.add(f"review-{reference}-")
    return prefixes


def _orphan_signals(mark: dict, reader: StewardSignalReader | None = None) -> tuple[list[str], list[str]]:
    """(new orphan workspace paths, every orphan path found this scan).

    Every directory under `<data_dir>/workspaces/<project>/` is dispatcher-owned and must belong to an
    active card. `workspaces/observers` holds sprint observers and is excluded.
    """
    root = _workspaces_root()
    if not root.is_dir():
        return [], []
    orphans = []
    for project_dir in sorted(root.iterdir()):
        if not project_dir.is_dir() or project_dir.name == "observers":
            continue
        prefixes = _active_card_prefixes(project_dir.name, reader)
        for ws in sorted(project_dir.iterdir()):
            if ws.is_dir() and not any(ws.name.startswith(prefix) for prefix in prefixes):
                orphans.append(str(ws))
    notified = set(mark["notified_orphans"])
    new = [o for o in orphans if o not in notified]
    return new, orphans


def scan(reader: StewardSignalReader | None = None) -> dict:
    """Signals since the watermark, plus the raw state `advance` folds into it.

    Never writes the watermark.
    """
    resolved_reader = resolve_reader(reader)
    mark = load_watermark()
    tick_hits, tick_pending = _pipeline_tick_signals(mark)
    new_blocked, all_blocked = _blocked_signals(mark, resolved_reader)
    stale_hits, stale_current = _stale_signals(mark, resolved_reader)
    changed_resources, resource_current = _resource_signals(mark)
    new_orphans, all_orphans = _orphan_signals(mark, resolved_reader)
    return {
        "signals": {
            "pipeline_ticks": tick_hits,
            "new_blocked": new_blocked,
            "stale": stale_hits,
            "resource_flip": changed_resources,
            "new_orphan_workspaces": new_orphans,
        },
        "pending": {
            **tick_pending,
            "notified_blocked": all_blocked,
            "notified_stale": stale_current,
            "notified_orphans": all_orphans,
            "resource_status": resource_current,
        },
    }


def has_signal(batch: dict) -> bool:
    s = batch["signals"]
    return bool(
        s["pipeline_ticks"]
        or s["new_blocked"]
        or s["stale"]
        or s["resource_flip"]
        or s["new_orphan_workspaces"]
    )


def render_markdown(batch: dict) -> str:
    s = batch["signals"]
    if not has_signal(batch):
        return "steward: no signals since the previous watermark.\n"
    lines = ["# steward: anomaly signals", ""]
    if s["new_blocked"]:
        lines.append(f"## New Blocked ({len(s['new_blocked'])})")
        lines += [f"- {ref}" for ref in s["new_blocked"]]
        lines.append("")
    if s["pipeline_ticks"]:
        lines.append(f"## Tick incidents of the production dispatcher ({len(s['pipeline_ticks'])})")
        lines += [
            f"- {rec.get('ts', '?')} [{rec.get('event', '?')}] {json.dumps(rec, ensure_ascii=False)}"
            for rec in s["pipeline_ticks"]
        ]
        lines.append("")
    if s["stale"]:
        lines.append(f"## Stuck in a column longer than {STALE_HOURS:g}h ({len(s['stale'])})")
        for hit in s["stale"]:
            since = datetime.fromtimestamp(hit["since"], tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(f"- {hit['reference']} in {hit['column']!r} since {since}")
        lines.append("")
    if s["resource_flip"]:
        lines.append(f"## Resource health flip ({len(s['resource_flip'])})")
        lines += [f"- {r}: {_transition_text(flip)}" for r, flip in s["resource_flip"].items()]
        lines.append("")
    if s["new_orphan_workspaces"]:
        lines.append(f"## Workspace with no card in flight ({len(s['new_orphan_workspaces'])})")
        lines += [f"- {p}" for p in s["new_orphan_workspaces"]]
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"
