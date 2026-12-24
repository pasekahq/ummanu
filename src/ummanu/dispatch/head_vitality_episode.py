"""Pure reducer of run-bound vitality snapshots into a persisted episode.

The episode preserves verdict, source evidence, cursors and quiet-time history
across ticks. The caller supplies time, retention and answer-owed context;
reduction neither performs I/O nor authorizes destructive action."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from ummanu.dispatch.head_vitality import (
    COMMAND_LIMIT,
    CURSOR_LIMIT,
    PROGRESS_SOURCES,
    REASON_LIMIT,
    HeadVitalityError,
    ProcessState,
    ProgressState,
    SnapshotSource,
    SourceAvailability,
    TurnState,
    VitalitySnapshot,
)
from ummanu.dispatch.watchdog import IDLE_STALL_DEFAULT

# Serialisation version of ``VitalityEpisode``. A field whose absence has one honest reading is
# optional on load without a bump, so a live dispatcher's records stay readable; any other change
# bumps it.
EPISODE_VERSION = 1

# ``basis`` holds fixed provenance tokens, bounded so one noisy batch cannot bloat a durable record.
BASIS_TOKEN_LIMIT = 80
BASIS_ENTRY_LIMIT = 10

# How long a dark progress source may freeze an episode's stall clock before the episode ages
# anyway.
DARK_CEILING_DEFAULT = 2.0 * float(IDLE_STALL_DEFAULT)

# How long advancement seen only in the head's child processes may hold off a stall.
CHILD_ACTIVITY_CEILING_DEFAULT = 45.0 * 60.0

# How long a head may sit at its prompt after its journal turn ended, still owing the dispatcher an
# answer, before it is suspected and then confirmed stalled. Both run from the idle turn's start.
IDLE_TURN_SUSPECT_DEFAULT = float(IDLE_STALL_DEFAULT)
IDLE_TURN_CONFIRM_DEFAULT = 2.0 * float(IDLE_STALL_DEFAULT)

# Head adapters for which a closed journal turn means "at its prompt". The supervisor closes a turn
# after two seconds without pty output, which alone proves nothing about a silent foreground
# command; the Claude Code and Codex TUIs redraw a working indicator while a tool runs. Any other
# adapter is outside the idle-turn rule and keeps the child hold and the open-turn ladder.
IDLE_TURN_ADAPTERS = frozenset({"claude", "codex"})


class VitalityVerdict(StrEnum):
    """What the reducer concludes about one run, as of one reduction."""

    HEALTHY_ACTIVE = "healthy_active"
    HEALTHY_QUIET = "healthy_quiet"
    SUSPENDED = "suspended"
    RETAINED = "retained"
    SUSPECTED_STALL = "suspected_stall"
    CONFIRMED_STALL = "confirmed_stall"
    DEAD = "dead"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class VitalityThresholds:
    """Quiet durations for suspected/confirmed stall, dark-source aging and child activity.

    Dark sources cannot postpone suspicion indefinitely; child-only movement
    cannot keep a silent head healthy without a bound. Destructive permission
    belongs to the separate guard."""

    suspect_after: float
    confirm_after: float
    dark_ceiling: float = float(DARK_CEILING_DEFAULT)
    child_activity_ceiling: float = float(CHILD_ACTIVITY_CEILING_DEFAULT)
    idle_turn_suspect_after: float = float(IDLE_TURN_SUSPECT_DEFAULT)
    idle_turn_confirm_after: float = float(IDLE_TURN_CONFIRM_DEFAULT)

    def __post_init__(self) -> None:
        for name in (
            "suspect_after",
            "confirm_after",
            "dark_ceiling",
            "child_activity_ceiling",
            "idle_turn_suspect_after",
            "idle_turn_confirm_after",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise HeadVitalityError(f"vitality threshold {name} is a number")
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise HeadVitalityError(f"vitality threshold {name} is positive and finite")
        object.__setattr__(self, "suspect_after", float(self.suspect_after))
        object.__setattr__(self, "confirm_after", float(self.confirm_after))
        object.__setattr__(self, "dark_ceiling", float(self.dark_ceiling))
        object.__setattr__(self, "child_activity_ceiling", float(self.child_activity_ceiling))
        object.__setattr__(self, "idle_turn_suspect_after", float(self.idle_turn_suspect_after))
        object.__setattr__(self, "idle_turn_confirm_after", float(self.idle_turn_confirm_after))
        if self.idle_turn_confirm_after < self.idle_turn_suspect_after:
            raise HeadVitalityError("the idle-turn confirmation does not come before its suspicion")


DEFAULT_VITALITY_THRESHOLDS = VitalityThresholds(
    suspect_after=float(IDLE_STALL_DEFAULT),
    confirm_after=2.0 * float(IDLE_STALL_DEFAULT),
    dark_ceiling=float(DARK_CEILING_DEFAULT),
    child_activity_ceiling=float(CHILD_ACTIVITY_CEILING_DEFAULT),
    idle_turn_suspect_after=float(IDLE_TURN_SUSPECT_DEFAULT),
    idle_turn_confirm_after=float(IDLE_TURN_CONFIRM_DEFAULT),
)


def _finite_timestamp(value: Any, name: str) -> float:
    """Validate one epoch-seconds field shared by construction and deserialisation."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HeadVitalityError(f"vitality episode {name} is a number")
    try:
        stamp = float(value)
    except OverflowError:
        # An integer beyond the float range is as unusable as inf.
        raise HeadVitalityError(f"vitality episode {name} is finite and not negative") from None
    if not math.isfinite(stamp) or stamp < 0:
        raise HeadVitalityError(f"vitality episode {name} is finite and not negative")
    return stamp


@dataclass(frozen=True)
class VitalityEpisode:
    """One run's vitality conclusion, durable enough to survive the dispatcher."""

    run_id: str
    verdict: VitalityVerdict = VitalityVerdict.UNVERIFIABLE
    # The quiet reference until any progress is seen.
    started_at: float = 0.0
    suspected_since: float = 0.0
    confirmed_since: float = 0.0
    # The last advancement of a non-advisory source; 0.0 when none was ever observed.
    last_progress_at: float = 0.0
    last_progress_source: str = ""
    # When a dispatcher nudge restarted the quiet clock, or 0.0. Kept apart from
    # ``last_progress_at`` so a nudge never reads as the head's progress; the quiet reference is the
    # later of the two.
    quiet_since: float = 0.0
    # Opaque per-source cursors; the caller feeds them back as the previous cursor of the next
    # snapshot.
    evidence_cursors: dict[str, str] = field(default_factory=dict)
    # Sources not answering, with the instant each was first seen dark; an answer removes the
    # source.
    unavailable_since: dict[str, float] = field(default_factory=dict)
    basis: tuple[str, ...] = ()
    reason: str = ""
    # Policy-owned recovery state survives reductions; rungs are keyed by suspension span,
    # while deterministic launch refusals remain consecutive across spans.
    recovery_rung: int = 0
    recovery_span_started_at: float = 0.0
    deterministic_refusals: int = 0
    # Count of distinct advancement boundaries, which tells quiet since old work from quiet since
    # fresh work without wall-clock arithmetic.
    activity_epoch: int = 0
    updated_at: float = 0.0
    # When a suspended reading froze the stall clocks, or 0.0. On resume the reference timestamps
    # shift forward by the frozen span, so suspended time feeds no threshold.
    stall_frozen_since: float = 0.0
    # The last advisory Turn reading ("active"/"idle"/"") and when it went active to idle. Advisory
    # evidence never raises a verdict: ``turn_ended_at`` only narrows a conclusion the caller's
    # ``answer_owed_since`` already established. A head never seen active never stamps it.
    last_turn: str = ""
    turn_ended_at: float = 0.0
    # ``child_progress_at`` feeds the quiet reference but stays apart from ``last_progress_at``: it
    # is not the head's own work. ``child_activity_since`` is the head's own quiet reference when
    # the current child-only streak began; the child ceiling runs from it and the head's own
    # advancement clears it.
    child_progress_at: float = 0.0
    child_activity_since: float = 0.0
    # The described descendant of the last child reading, so a respawn can tell the successor about
    # the interrupted command. Cleared by a reading with no live descendant; kept while the source
    # is silent.
    last_child_key: str = ""
    last_child_command: str = ""
    last_child_output: str = ""
    last_child_at: float = 0.0
    # The instant the idle turn is charged from, set only when the idle-turn rule decided this
    # reduction. ``recovery_outlook`` derives the next deadline from it.
    idle_turn_since: float = 0.0

    def __post_init__(self) -> None:
        if not str(self.run_id or "").strip():
            raise HeadVitalityError("a vitality episode is bound to a HeadRun.run_id")
        if not isinstance(self.verdict, VitalityVerdict):
            raise HeadVitalityError("a vitality episode carries a VitalityVerdict")
        for name in (
            "started_at",
            "suspected_since",
            "confirmed_since",
            "last_progress_at",
            "quiet_since",
            "updated_at",
            "stall_frozen_since",
            "turn_ended_at",
            "child_progress_at",
            "child_activity_since",
            "last_child_at",
            "idle_turn_since",
        ):
            object.__setattr__(self, name, _finite_timestamp(getattr(self, name), name))
        object.__setattr__(self, "last_child_key", str(self.last_child_key or "")[:80])
        object.__setattr__(self, "last_child_command", str(self.last_child_command or "")[:COMMAND_LIMIT])
        object.__setattr__(self, "last_child_output", str(self.last_child_output or "")[:COMMAND_LIMIT])
        if isinstance(self.recovery_rung, bool) or not isinstance(self.recovery_rung, int):
            raise HeadVitalityError("a vitality episode recovery rung is an int")
        if self.recovery_rung < 0:
            raise HeadVitalityError("a vitality episode recovery rung is not negative")
        object.__setattr__(
            self,
            "recovery_span_started_at",
            _finite_timestamp(
                getattr(self, "recovery_span_started_at", 0.0),
                "recovery_span_started_at",
            ),
        )
        refusals = getattr(self, "deterministic_refusals", 0)
        if isinstance(refusals, bool) or not isinstance(refusals, int) or refusals < 0:
            raise HeadVitalityError("a vitality episode deterministic refusal count is a non-negative int")
        if self.activity_epoch < 0:
            raise HeadVitalityError("a vitality episode activity epoch is not negative")
        object.__setattr__(
            self,
            "evidence_cursors",
            {str(name)[:80]: str(cursor)[:CURSOR_LIMIT] for name, cursor in self.evidence_cursors.items()},
        )
        object.__setattr__(
            self,
            "unavailable_since",
            {
                str(name)[:80]: _finite_timestamp(since, "unavailable_since")
                for name, since in self.unavailable_since.items()
            },
        )
        object.__setattr__(
            self, "basis", tuple(str(token)[:BASIS_TOKEN_LIMIT] for token in self.basis)[:BASIS_ENTRY_LIMIT]
        )
        object.__setattr__(self, "reason", str(self.reason or "")[:REASON_LIMIT])
        turn = str(self.last_turn or "")
        if turn not in ("", "active", "idle"):
            raise HeadVitalityError("a vitality episode last turn is active, idle or unrecorded")
        object.__setattr__(self, "last_turn", turn)

    def to_json(self) -> dict[str, Any]:
        """The durable form stored on the dispatcher record beside its run."""
        return {
            "version": EPISODE_VERSION,
            "run_id": self.run_id,
            "verdict": self.verdict.value,
            "started_at": self.started_at,
            "suspected_since": self.suspected_since,
            "confirmed_since": self.confirmed_since,
            "last_progress_at": self.last_progress_at,
            "last_progress_source": self.last_progress_source,
            "quiet_since": self.quiet_since,
            "evidence_cursors": dict(self.evidence_cursors),
            "unavailable_since": dict(self.unavailable_since),
            "basis": list(self.basis),
            "reason": self.reason,
            "recovery_rung": self.recovery_rung,
            "recovery_span_started_at": self.recovery_span_started_at,
            "deterministic_refusals": self.deterministic_refusals,
            "activity_epoch": self.activity_epoch,
            "updated_at": self.updated_at,
            "stall_frozen_since": self.stall_frozen_since,
            "last_turn": self.last_turn,
            "turn_ended_at": self.turn_ended_at,
            "child_progress_at": self.child_progress_at,
            "child_activity_since": self.child_activity_since,
            "last_child_key": self.last_child_key,
            "last_child_command": self.last_child_command,
            "last_child_output": self.last_child_output,
            "last_child_at": self.last_child_at,
            "idle_turn_since": self.idle_turn_since,
        }

    @classmethod
    def from_json(cls, payload: Any) -> VitalityEpisode:
        """Read one episode back, refusing damaged evidence instead of normalising it."""
        if not isinstance(payload, dict):
            raise HeadVitalityError("a vitality episode is read from an object")
        if type(payload.get("version")) is not int or payload.get("version") != EPISODE_VERSION:
            raise HeadVitalityError("vitality episode has an unsupported version")
        try:
            verdict = VitalityVerdict(str(payload.get("verdict") or ""))
        except ValueError:
            raise HeadVitalityError("vitality episode names a verdict outside its vocabulary") from None
        cursors = payload.get("evidence_cursors")
        unavailable = payload.get("unavailable_since")
        if not isinstance(cursors, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in cursors.items()
        ):
            raise HeadVitalityError("vitality episode evidence cursors are malformed")
        if not isinstance(unavailable, dict) or not all(isinstance(key, str) for key in unavailable):
            raise HeadVitalityError("vitality episode unavailable sources are malformed")
        basis = payload.get("basis")
        if not isinstance(basis, list) or not all(isinstance(token, str) for token in basis):
            raise HeadVitalityError("vitality episode basis is malformed")
        rung = payload.get("recovery_rung")
        epoch = payload.get("activity_epoch")
        if isinstance(rung, bool) or not isinstance(rung, int) or rung < 0:
            raise HeadVitalityError("vitality episode recovery rung is a non-negative int")
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            raise HeadVitalityError("vitality episode activity epoch is a non-negative int")
        # Missing recovery fields mean no rung or deterministic refusal has been recorded.
        span = payload.get("recovery_span_started_at", 0.0)
        refusals = payload.get("deterministic_refusals", 0)
        if isinstance(refusals, bool) or not isinstance(refusals, int) or refusals < 0:
            raise HeadVitalityError("vitality episode deterministic refusal count is a non-negative int")
        return cls(
            run_id=str(payload.get("run_id") or ""),
            verdict=verdict,
            started_at=_finite_timestamp(payload.get("started_at"), "started_at"),
            suspected_since=_finite_timestamp(payload.get("suspected_since"), "suspected_since"),
            confirmed_since=_finite_timestamp(payload.get("confirmed_since"), "confirmed_since"),
            last_progress_at=_finite_timestamp(payload.get("last_progress_at"), "last_progress_at"),
            last_progress_source=str(payload.get("last_progress_source") or "")[:80],
            # Absent: no nudge restarted the quiet clock.
            quiet_since=_finite_timestamp(payload.get("quiet_since", 0.0), "quiet_since"),
            evidence_cursors=dict(cursors),
            unavailable_since=dict(unavailable),
            basis=tuple(basis),
            reason=str(payload.get("reason") or ""),
            recovery_rung=rung,
            recovery_span_started_at=_finite_timestamp(span, "recovery_span_started_at"),
            deterministic_refusals=refusals,
            activity_epoch=epoch,
            updated_at=_finite_timestamp(payload.get("updated_at"), "updated_at"),
            stall_frozen_since=_finite_timestamp(payload.get("stall_frozen_since"), "stall_frozen_since"),
            # Absent: no advisory turn was recorded.
            last_turn=str(payload.get("last_turn") or ""),
            turn_ended_at=_finite_timestamp(payload.get("turn_ended_at", 0.0), "turn_ended_at"),
            # Absent: no child was ever read.
            child_progress_at=_finite_timestamp(payload.get("child_progress_at", 0.0), "child_progress_at"),
            child_activity_since=_finite_timestamp(
                payload.get("child_activity_since", 0.0), "child_activity_since"
            ),
            last_child_key=str(payload.get("last_child_key") or ""),
            last_child_command=str(payload.get("last_child_command") or ""),
            last_child_output=str(payload.get("last_child_output") or ""),
            last_child_at=_finite_timestamp(payload.get("last_child_at", 0.0), "last_child_at"),
            # Absent: the idle-turn rule never decided.
            idle_turn_since=_finite_timestamp(payload.get("idle_turn_since", 0.0), "idle_turn_since"),
        )


def previous_snapshot_cursors(episode: VitalityEpisode | None, run_id: str) -> dict[str, str]:
    """Converter baselines from this nonempty run alone; a successor starts fresh."""
    bound = episode if run_id and episode is not None and episode.run_id == run_id else None
    cursors = (bound.evidence_cursors or {}) if bound is not None else {}
    return {
        "previous_cursor": cursors.get(SnapshotSource.PROVIDER_CURSOR.value, ""),
        "previous_child_cursor": cursors.get(SnapshotSource.EXECUTION_CHILD.value, ""),
        "previous_child_key": bound.last_child_key if bound is not None else "",
        "previous_journal_cursor": cursors.get(SnapshotSource.SUPERVISOR_JOURNAL.value, ""),
    }


def reduce_vitality(
    previous: VitalityEpisode | None,
    snapshots: Sequence[VitalitySnapshot],
    now: float,
    thresholds: VitalityThresholds = DEFAULT_VITALITY_THRESHOLDS,
    *,
    retained: bool = False,
    answer_owed_since: float = 0.0,
    adapter: str = "",
) -> VitalityEpisode:
    """Purely fold one tick of source snapshots into one run's episode.

    Duplicate source observations collapse to the latest reading. `retained`
    distinguishes dispatcher-held SIGSTOP; `answer_owed_since` begins a new
    obligation and bounds idle-turn stall evidence. No I/O or implicit clock."""
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise HeadVitalityError("reduce_vitality needs a finite now")
    now = float(now)
    if not isinstance(thresholds, VitalityThresholds):
        raise HeadVitalityError("reduce_vitality needs VitalityThresholds")
    if not all(isinstance(snapshot, VitalitySnapshot) for snapshot in snapshots):
        raise HeadVitalityError("reduce_vitality reduces VitalitySnapshot values")
    if previous is not None and not isinstance(previous, VitalityEpisode):
        raise HeadVitalityError("reduce_vitality continues a VitalityEpisode")
    if not isinstance(retained, bool):
        raise HeadVitalityError("reduce_vitality needs a boolean retained")
    if (
        isinstance(answer_owed_since, bool)
        or not isinstance(answer_owed_since, (int, float))
        or not math.isfinite(float(answer_owed_since))
        or float(answer_owed_since) < 0
    ):
        raise HeadVitalityError("reduce_vitality needs a finite answer_owed_since")
    answer_owed_since = float(answer_owed_since)
    if not isinstance(adapter, str):
        raise HeadVitalityError("reduce_vitality needs the adapter as a string")

    if not snapshots:
        # An episode must not age on a tick that observed nothing.
        if previous is None:
            raise HeadVitalityError("a first episode needs at least one snapshot")
        return previous

    target_run_id, foreign = _resolve_run_id(previous, snapshots)
    owned = _latest_per_source([snapshot for snapshot in snapshots if snapshot.run_id == target_run_id])
    # Sort sources so durable provenance is independent of batch order.
    basis = [f"dropped-foreign-run:{name}" for name in sorted(foreign)]
    if previous is not None and previous.run_id != target_run_id:
        basis.append(f"identity-changed-from:{previous.run_id}")

    episode = (
        previous
        if previous is not None and previous.run_id == target_run_id
        else VitalityEpisode(
            run_id=target_run_id,
            started_at=now,
            updated_at=now,
        )
    )
    episode = _unfreeze_if_resumed(episode, owned, now)

    # The child source speaks only for the head's children and is fused separately, so its quiet or
    # absence never changes which arm the head's own channels select.
    strong = [
        snapshot
        for snapshot in owned.values()
        if snapshot.availability is SourceAvailability.AVAILABLE
        and not snapshot.advisory
        and snapshot.source is not SnapshotSource.EXECUTION_CHILD
    ]
    progress_evidence = [
        snapshot for snapshot in strong if snapshot.progress in (ProgressState.ADVANCING, ProgressState.QUIET)
    ]
    # Walk sorted sources: the basis tokens written here must not depend on batch order.
    for source_value in sorted(snapshot.source.value for snapshot in owned.values()):
        snapshot = owned[SnapshotSource(source_value)]
        if snapshot.availability is SourceAvailability.UNAVAILABLE:
            if snapshot.source.value not in episode.unavailable_since:
                episode = replace(
                    episode,
                    unavailable_since={
                        **episode.unavailable_since,
                        snapshot.source.value: now,
                    },
                )
                basis.append(f"unavailable@{snapshot.source.value}")
        else:
            if snapshot.source.value in episode.unavailable_since:
                episode = replace(
                    episode,
                    unavailable_since={
                        name: stamp
                        for name, stamp in episode.unavailable_since.items()
                        if name != snapshot.source.value
                    },
                )
            if snapshot.cursor:
                episode = replace(
                    episode,
                    evidence_cursors={**episode.evidence_cursors, snapshot.source.value: snapshot.cursor},
                )

    # A progress source this episode has heard from is also dark when it produced no snapshot at
    # all, for example a live pid with no matching pane. Otherwise its stored cursor would read as
    # "witnessed and not dark", skipping the freeze window and giving the guard a channel that is
    # not answering.
    answered = {snapshot.source.value for snapshot in owned.values()}
    witnessed_progress = (set(episode.evidence_cursors) | {episode.last_progress_source}) & PROGRESS_SOURCES
    for source_value in sorted(witnessed_progress - answered):
        if source_value not in episode.unavailable_since:
            episode = replace(
                episode,
                unavailable_since={**episode.unavailable_since, source_value: now},
            )
            basis.append(f"absent@{source_value}")

    # Recorded, never convicting: only ``answer_owed_since`` below reads the stamp, and only to
    # narrow.
    advisory_turn = next(
        (
            snapshot
            for snapshot in owned.values()
            if snapshot.advisory
            and snapshot.availability is SourceAvailability.AVAILABLE
            and snapshot.turn is not TurnState.UNKNOWN
        ),
        None,
    )
    if advisory_turn is not None:
        if advisory_turn.turn is TurnState.ACTIVE:
            episode = replace(episode, last_turn="active", turn_ended_at=0.0)
        else:
            episode = replace(
                episode,
                last_turn="idle",
                turn_ended_at=(episode.turn_ended_at if episode.last_turn == "idle" else now)
                if episode.last_turn
                else episode.turn_ended_at,
            )

    # Child advancement holds the head healthy only inside ``child_activity_ceiling``, measured from
    # the head's own quiet reference, so a hung but spinning child is still caught.
    child = owned.get(SnapshotSource.EXECUTION_CHILD)
    child_hold = False
    child_since = 0.0
    if child is not None and child.availability is SourceAvailability.AVAILABLE:
        episode = replace(
            episode,
            last_child_key=child.child_key,
            last_child_command=child.command if child.child_key else "",
            last_child_output=child.output_path if child.child_key else "",
            last_child_at=child.observed_at if child.child_key else 0.0,
        )
        if child.progress is ProgressState.ADVANCING:
            child_since = episode.child_activity_since or _head_quiet_reference(episode)
            held = max(0.0, child.observed_at - child_since)
            if held < thresholds.child_activity_ceiling:
                child_hold = True
            else:
                basis.append(f"child-ceiling:{int(held)}s@{child.source.value}")

    # Cleared first, so the stamp always describes the reduction that wrote it.
    episode = replace(episode, idle_turn_since=0.0)
    idle_turn = _idle_turn_stall(
        episode,
        owned.get(SnapshotSource.SUPERVISOR_JOURNAL) if adapter in IDLE_TURN_ADAPTERS else None,
        now,
        thresholds,
        answer_owed_since=answer_owed_since,
        child_advancing=child is not None
        and child.availability is SourceAvailability.AVAILABLE
        and child.progress is ProgressState.ADVANCING,
    )

    verdict = VitalityVerdict.UNVERIFIABLE
    if any(snapshot.process is ProcessState.DEAD for snapshot in strong):
        # Death outranks everything.
        verdict = VitalityVerdict.DEAD
        basis.append(
            "dead@"
            + ",".join(
                sorted(snapshot.source.value for snapshot in strong if snapshot.process is ProcessState.DEAD)
            )
        )
    elif any(snapshot.process is ProcessState.SUSPENDED for snapshot in strong):
        # The kernel shows only that the process is parked; the caller knows whether the dispatcher
        # holds it. A declared retention must not read as a head to revive.
        verdict = VitalityVerdict.RETAINED if retained else VitalityVerdict.SUSPENDED
        by_heartbeat = any(
            snapshot.source is SnapshotSource.PID_HEARTBEAT
            for snapshot in strong
            if snapshot.process is ProcessState.SUSPENDED
        )
        token = verdict.value + ("@pid_heartbeat" if by_heartbeat else "")
        basis.append(token)
        episode = _freeze_stall_clocks(episode, now, retained=retained)
    elif any(snapshot.progress is ProgressState.ADVANCING for snapshot in progress_evidence):
        verdict = VitalityVerdict.HEALTHY_ACTIVE
        advancing = max(
            (snapshot for snapshot in progress_evidence if snapshot.progress is ProgressState.ADVANCING),
            key=lambda snapshot: (snapshot.observed_at, snapshot.source.value),
        )
        basis.append(f"advancing@{advancing.source.value}")
        progressed = float(advancing.observed_at)
        moved_ahead = progressed > episode.last_progress_at
        episode = replace(
            episode,
            suspected_since=0.0,
            confirmed_since=0.0,
            last_progress_at=max(episode.last_progress_at, progressed),
            last_progress_source=advancing.source.value,
            activity_epoch=episode.activity_epoch + (1 if moved_ahead else 0),
            stall_frozen_since=0.0,
            # The head's own advancement ends any child-only streak.
            child_activity_since=0.0,
            reason="",
        )
    elif idle_turn is not None:
        # Ranked above the child hold on purpose: the head's turn is over and its answer is still
        # owed.
        verdict, episode, tokens = idle_turn
        basis.extend(tokens)
    elif child_hold:
        # Leaves ``last_progress_at`` and the activity epoch alone: those are the head's own work.
        assert child is not None
        verdict = VitalityVerdict.HEALTHY_ACTIVE
        basis.append(f"advancing@{child.source.value}")
        held = max(0.0, child.observed_at - child_since)
        episode = replace(
            episode,
            suspected_since=0.0,
            confirmed_since=0.0,
            child_progress_at=max(episode.child_progress_at, child.observed_at),
            child_activity_since=child_since,
            stall_frozen_since=0.0,
            reason=(
                f"the head is quiet while its child process works ({int(held)}s of the "
                f"{int(thresholds.child_activity_ceiling)}s child activity ceiling)"
            ),
        )
    elif progress_evidence:
        # Quiet is measured from the last real progress or the episode's start, never from the tick.
        quietest = max(progress_evidence, key=lambda snapshot: snapshot.observed_at)
        reference = _quiet_reference(episode)
        quiet_seconds = max(0.0, now - reference)
        basis.append(f"quiet:{int(quiet_seconds)}s@{quietest.source.value}")
        episode = replace(episode, stall_frozen_since=0.0)
        if episode.verdict is VitalityVerdict.CONFIRMED_STALL and not episode.confirmed_since:
            episode = replace(
                episode, confirmed_since=reference + thresholds.suspect_after + thresholds.confirm_after
            )
        if quiet_seconds >= thresholds.suspect_after + thresholds.confirm_after:
            verdict = VitalityVerdict.CONFIRMED_STALL
            episode = replace(
                episode,
                confirmed_since=(
                    episode.confirmed_since or reference + thresholds.suspect_after + thresholds.confirm_after
                ),
                suspected_since=(episode.suspected_since or reference + thresholds.suspect_after),
                reason=f"strong quiet for {int(quiet_seconds)}s with no advancement",
            )
            basis.append("confirmed-stall")
        elif quiet_seconds >= thresholds.suspect_after:
            verdict = VitalityVerdict.SUSPECTED_STALL
            episode = replace(
                episode,
                suspected_since=(episode.suspected_since or reference + thresholds.suspect_after),
                reason=f"strong quiet for {int(quiet_seconds)}s with no advancement",
            )
            basis.append("suspected-stall")
        else:
            verdict = VitalityVerdict.HEALTHY_QUIET
    elif strong:
        # A known progress source that stopped answering freezes stall time only for
        # ``dark_ceiling``; past it the episode ages exactly as a pid-only run does. Darkness itself
        # is never read as no-progress.
        reference = _quiet_reference(episode)
        quiet_seconds = max(0.0, now - reference)
        basis.append(
            "alive-no-progress-source@" + ",".join(sorted(snapshot.source.value for snapshot in strong))
        )
        episode = replace(episode, stall_frozen_since=0.0)
        dark_progress = {
            name: since for name, since in episode.unavailable_since.items() if name in PROGRESS_SOURCES
        }
        dark_since = min(dark_progress.values()) if dark_progress else 0.0
        dark_seconds = max(0.0, now - dark_since) if dark_progress else 0.0
        dark_names = ",".join(sorted(dark_progress))
        # Tells the operator which channel is missing and for how long.
        if dark_progress:
            basis.append(f"dark:{int(dark_seconds)}s@{dark_names}")
        within_ceiling = bool(dark_progress) and dark_seconds < thresholds.dark_ceiling
        if episode.verdict is VitalityVerdict.CONFIRMED_STALL:
            # Checked first: a dark source must not launder a confirmation back to health.
            verdict = VitalityVerdict.CONFIRMED_STALL
            episode = replace(
                episode,
                confirmed_since=(
                    episode.confirmed_since or reference + thresholds.suspect_after + thresholds.confirm_after
                ),
                reason=(
                    f"{dark_names} not answering for {int(dark_seconds)}s; confirmation stands"
                    if dark_progress
                    else "progress source known but not answering; confirmation stands"
                ),
            )
            basis.append("preserved-confirmation:provider-dark-pid-alive")
        elif within_ceiling and episode.verdict is VitalityVerdict.SUSPECTED_STALL:
            # Inside the freeze window a dark source neither rewinds nor advances a phase.
            verdict = VitalityVerdict.SUSPECTED_STALL
            episode = replace(
                episode,
                suspected_since=(episode.suspected_since or reference + thresholds.suspect_after),
                reason=(
                    f"{dark_names} not answering for {int(dark_seconds)}s; suspicion stands"
                    if dark_progress
                    else "progress source known but not answering; suspicion stands"
                ),
            )
            basis.append("preserved-suspicion:provider-dark-pid-alive")
        elif within_ceiling:
            verdict = VitalityVerdict.HEALTHY_QUIET
            episode = replace(
                episode,
                reason=(
                    # A dark channel's own diagnostic wins over the generic note: an authoritative
                    # launch refusal feeds the policy's deterministic allowlist.
                    next(
                        (
                            snapshot.reason
                            for name in sorted(owned)
                            if (snapshot := owned[name]).availability is SourceAvailability.UNAVAILABLE
                            and snapshot.reason
                        ),
                        (
                            f"{dark_names} known to this episode but not answering for "
                            f"{int(dark_seconds)}s; frozen for another "
                            f"{int(thresholds.dark_ceiling - dark_seconds)}s"
                        ),
                    )
                ),
            )
        else:
            # Either no progress source ever answered or the known one is dark past the ceiling.
            # Both age on the pid alone: existence is not liveness.
            aged = (
                f"{dark_names} has been dark for {int(dark_seconds)}s "
                f"(past the {int(thresholds.dark_ceiling)}s ceiling) and the head has shown no "
                f"progress for {int(quiet_seconds)}s"
                if dark_progress
                else f"running with no progress evidence for {int(quiet_seconds)}s"
            )
            if quiet_seconds >= thresholds.suspect_after + thresholds.confirm_after:
                verdict = VitalityVerdict.CONFIRMED_STALL
                episode = replace(
                    episode,
                    confirmed_since=(
                        episode.confirmed_since
                        or reference + thresholds.suspect_after + thresholds.confirm_after
                    ),
                    suspected_since=(episode.suspected_since or reference + thresholds.suspect_after),
                    reason=aged,
                )
                basis.append("confirmed-stall")
            elif quiet_seconds >= thresholds.suspect_after:
                verdict = VitalityVerdict.SUSPECTED_STALL
                episode = replace(
                    episode,
                    suspected_since=(episode.suspected_since or reference + thresholds.suspect_after),
                    reason=aged,
                )
                basis.append("suspected-stall")
            else:
                verdict = VitalityVerdict.HEALTHY_QUIET
    else:
        # With every strong source dark nothing new is concluded, and an earned confirmation stands
        # until real evidence moves it.
        if episode.verdict is VitalityVerdict.CONFIRMED_STALL:
            verdict = VitalityVerdict.CONFIRMED_STALL
            # An episode can reach confirmation without its onset stamped, and a phase without an
            # onset cannot be audited.
            quiet_reference = _quiet_reference(episode)
            episode = replace(
                episode,
                confirmed_since=(
                    episode.confirmed_since
                    or quiet_reference + thresholds.suspect_after + thresholds.confirm_after
                ),
            )
            basis.append("preserved-confirmation:strong-sources-unavailable")
        else:
            verdict = VitalityVerdict.UNVERIFIABLE
            basis.append("no-strong-source-answered")
    if (
        verdict is VitalityVerdict.HEALTHY_QUIET
        and answer_owed_since > 0.0
        and episode.last_progress_at < answer_owed_since
        and episode.turn_ended_at >= answer_owed_since
    ):
        # The dispatcher rejected this head's report, the head then ended a turn, and no source has
        # shown progress since: nothing is left running to wait for, so the quiet thresholds do not
        # apply. This only raises HealthyQuiet, and the advisory reading behind ``turn_ended_at``
        # never establishes health.
        verdict = VitalityVerdict.SUSPECTED_STALL
        owed_seconds = int(max(0.0, now - answer_owed_since))
        episode = replace(
            episode,
            suspected_since=(episode.suspected_since or episode.turn_ended_at),
            reason=(
                f"the dispatcher's rejected report has gone unanswered for {owed_seconds}s and "
                "the head's turn ended with no new work"
            ),
        )
        basis.append("answer-owed:turn-ended")

    for snapshot in owned.values():
        if snapshot.advisory and snapshot.availability is SourceAvailability.AVAILABLE:
            # Recorded for the operator; carries no weight in the verdict.
            basis.append(f"advisory:{snapshot.turn.value}@{snapshot.source.value}")

    return replace(
        episode,
        verdict=verdict,
        # Preserve a dark source diagnostic unless a stronger conclusion supplies one.
        reason=episode.reason
        if episode.reason
        else next(
            (
                snapshot.reason
                for name in sorted(owned)
                if (snapshot := owned[name]).availability is SourceAvailability.UNAVAILABLE
                and snapshot.reason
            ),
            "",
        ),
        basis=tuple(basis[:BASIS_ENTRY_LIMIT]),
        updated_at=now,
    )


def _idle_turn_stall(
    episode: VitalityEpisode,
    journal: VitalitySnapshot | None,
    now: float,
    thresholds: VitalityThresholds,
    *,
    answer_owed_since: float,
    child_advancing: bool,
) -> tuple[VitalityVerdict, VitalityEpisode, list[str]] | None:
    """Judge an idle journal turn while the caller declares an answer outstanding, else ``None``.

    Quiet runs from the latest of idle start, owed-answer time and nudge. Child activity cannot
    excuse an idle turn, and a stall already on file stands unless a newer question or nudge resets
    it.
    """
    if (
        journal is None
        or journal.availability is not SourceAvailability.AVAILABLE
        or journal.turn is not TurnState.IDLE
        or not journal.turn_since
        or answer_owed_since <= 0.0
    ):
        return None
    reference = max(journal.turn_since, answer_owed_since, episode.quiet_since)
    idle_seconds = max(0.0, now - reference)
    ladder = (VitalityVerdict.HEALTHY_QUIET, VitalityVerdict.SUSPECTED_STALL, VitalityVerdict.CONFIRMED_STALL)
    level = (
        2
        if idle_seconds >= thresholds.idle_turn_confirm_after
        else 1
        if idle_seconds >= thresholds.idle_turn_suspect_after
        else 0
    )
    suspect_at = reference + thresholds.idle_turn_suspect_after
    confirm_at = reference + thresholds.idle_turn_confirm_after
    tokens = [f"idle-turn:{int(idle_seconds)}s@{SnapshotSource.SUPERVISOR_JOURNAL.value}"]
    reason = (
        f"the head's turn ended and it has sat at its prompt for {int(idle_seconds)}s "
        "without answering the dispatcher"
    )
    held = ladder.index(episode.verdict) if episode.verdict in ladder else 0
    onset = episode.suspected_since or episode.confirmed_since or episode.updated_at
    if held > level and max(answer_owed_since, episode.quiet_since) <= onset:
        level = held
        tokens.append("stall-stands")
        reason = f"{episode.verdict.value} stands and the head's turn has ended: {reason}"
    if child_advancing:
        tokens.append("child-not-holding-idle-turn")
    verdict = ladder[level]
    if verdict is VitalityVerdict.CONFIRMED_STALL:
        tokens.append("confirmed-stall")
        stamps = {
            "suspected_since": episode.suspected_since or suspect_at,
            "confirmed_since": episode.confirmed_since or confirm_at,
        }
    elif verdict is VitalityVerdict.SUSPECTED_STALL:
        tokens.append("suspected-stall")
        stamps = {"suspected_since": episode.suspected_since or suspect_at, "confirmed_since": 0.0}
    else:
        stamps = {"suspected_since": 0.0, "confirmed_since": 0.0}
    episode = replace(
        episode,
        **stamps,
        idle_turn_since=reference,
        stall_frozen_since=0.0,
        reason=reason,
    )
    return verdict, episode, tokens


def recovery_outlook(
    episode: Any,
    now: float,
    thresholds: VitalityThresholds = DEFAULT_VITALITY_THRESHOLDS,
) -> dict[str, Any]:
    """Summarize the episode's observed sources, quiet duration and next action."""
    if not isinstance(episode, VitalityEpisode) or not isinstance(thresholds, VitalityThresholds):
        return {"quiet_seconds": 0.0, "dark_sources": [], "next_deadline": None, "note": ""}
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        return {"quiet_seconds": 0.0, "dark_sources": [], "next_deadline": None, "note": ""}
    now = float(now)
    reference = _quiet_reference(episode)
    quiet_seconds = max(0.0, now - reference)
    dark = [
        {
            "source": name,
            "dark_since": since,
            "dark_seconds": max(0.0, now - since),
            "freeze_expires_at": since + thresholds.dark_ceiling,
        }
        for name, since in sorted(episode.unavailable_since.items())
        if name in PROGRESS_SOURCES
    ]
    frozen_until = max((entry["freeze_expires_at"] for entry in dark), default=0.0)
    note = ""
    at: float | None = None
    becomes = ""
    if episode.idle_turn_since and episode.verdict in (
        VitalityVerdict.HEALTHY_QUIET,
        VitalityVerdict.SUSPECTED_STALL,
    ):
        # Idle-turn deadlines run from the idle turn's start and no dark source freezes them.
        if episode.verdict is VitalityVerdict.HEALTHY_QUIET:
            becomes = VitalityVerdict.SUSPECTED_STALL.value
            at = episode.idle_turn_since + thresholds.idle_turn_suspect_after
        else:
            becomes = VitalityVerdict.CONFIRMED_STALL.value
            at = episode.idle_turn_since + thresholds.idle_turn_confirm_after
    elif episode.verdict is VitalityVerdict.HEALTHY_QUIET:
        becomes = VitalityVerdict.SUSPECTED_STALL.value
        at = max(reference + thresholds.suspect_after, frozen_until)
    elif episode.verdict is VitalityVerdict.SUSPECTED_STALL:
        becomes = VitalityVerdict.CONFIRMED_STALL.value
        at = max(reference + thresholds.suspect_after + thresholds.confirm_after, frozen_until)
    elif episode.verdict is VitalityVerdict.CONFIRMED_STALL:
        note = "the stall is confirmed; the recovery path owns this head, not another threshold"
    elif episode.verdict in (VitalityVerdict.SUSPENDED, VitalityVerdict.RETAINED):
        note = "the stall clocks are frozen while the process is parked on a stop signal"
    return {
        "quiet_seconds": quiet_seconds,
        "dark_sources": dark,
        "next_deadline": (
            None if at is None else {"verdict": becomes, "at": at, "in_seconds": max(0.0, at - now)}
        ),
        "note": note,
    }


def _resolve_run_id(
    previous: VitalityEpisode | None, snapshots: Sequence[VitalitySnapshot]
) -> tuple[str, list[str]]:
    """Pick the run this reduction speaks about, and name the foreign runs it drops."""
    run_ids = sorted({snapshot.run_id for snapshot in snapshots})
    chosen = previous.run_id if previous is not None and previous.run_id in run_ids else run_ids[0]
    return chosen, [name for name in run_ids if name != chosen]


def _latest_per_source(snapshots: Sequence[VitalitySnapshot]) -> dict[SnapshotSource, VitalitySnapshot]:
    """Collapse one batch to each source's latest reading, ties resolved by first appearance."""
    latest: dict[SnapshotSource, VitalitySnapshot] = {}
    for snapshot in snapshots:
        known = latest.get(snapshot.source)
        if known is None or snapshot.observed_at > known.observed_at:
            latest[snapshot.source] = snapshot
    return latest


def _freeze_stall_clocks(episode: VitalityEpisode, now: float, *, retained: bool = False) -> VitalityEpisode:
    """Park the quiet clock for a suspended reading: suspension is not stall evidence.

    Retention freezes identically; only the recorded reason differs.
    """
    episode = replace(
        episode,
        suspected_since=0.0,
        confirmed_since=0.0,
        stall_frozen_since=episode.stall_frozen_since or now,
        reason=(
            "process held on a stop signal by a confirmed retention"
            if retained
            else "process suspended on a stop signal"
        ),
    )
    return episode


def _quiet_reference(episode: VitalityEpisode) -> float:
    """The instant this episode's current quiet began: what every threshold is measured from."""
    return max(episode.last_progress_at, episode.quiet_since, episode.child_progress_at) or episode.started_at


def _head_quiet_reference(episode: VitalityEpisode) -> float:
    """The quiet reference of the head's own channels, ignoring child activity.

    The child ceiling is measured from here, so a child cannot extend the window that bounds it.
    """
    return max(episode.last_progress_at, episode.quiet_since) or episode.started_at


def _unfreeze_if_resumed(
    episode: VitalityEpisode, owned: Mapping[SnapshotSource, VitalitySnapshot], now: float
) -> VitalityEpisode:
    """Resume the quiet clock after suspension, shifting every quiet-derived stamp by the frozen
    span.
    """
    if not episode.stall_frozen_since:
        return episode
    still_suspended = any(
        snapshot.availability is SourceAvailability.AVAILABLE
        and not snapshot.advisory
        and snapshot.process is ProcessState.SUSPENDED
        for snapshot in owned.values()
    )
    if still_suspended:
        return episode
    delta = max(0.0, now - episode.stall_frozen_since)

    def shift(stamp: float) -> float:
        return min(now, stamp + delta) if stamp else stamp

    return replace(
        episode,
        started_at=shift(episode.started_at),
        last_progress_at=shift(episode.last_progress_at),
        quiet_since=shift(episode.quiet_since),
        child_progress_at=shift(episode.child_progress_at),
        child_activity_since=shift(episode.child_activity_since),
        suspected_since=shift(episode.suspected_since),
        confirmed_since=shift(episode.confirmed_since),
        stall_frozen_since=0.0,
    )


def interrupted_command_note(episode: Any, run_id: str) -> str:
    """The factual line a respawned successor gets about its predecessor's running command."""
    if not isinstance(episode, VitalityEpisode) or not run_id or episode.run_id != str(run_id):
        return ""
    command = episode.last_child_command.strip()
    if not command:
        return ""
    output = episode.last_child_output.strip()
    return (
        "The previous head was stopped while running: "
        + command
        + (f" (its output was redirected to {output})" if output else "")
    )
