"""The one liveness rule for a pending production head handoff, whichever caller owns it.

Whether the handoff delivered is the head's own status and journal; whether the head is alive is
asked only here, for the retained worker's continuation and the reviewer's launch alike:

- The only evidence is the exact-source provider cursor of the exact HeadRun the handoff is for. A
  heartbeat, an advisory event, an echo, a spinner, an accepted Enter or a receipt is not progress.
- A still cursor spends one no-progress attempt per step of the busy schedule, at most one per pass.
  The schedule is read off durable times, so a restart neither resets nor repeats it.
- No handoff stage, deferral or allowance suspends the rule. Each caller maps the verdict onto its
  own terminal machinery, always behind a confirmed stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ummanu.dispatch.helpers import scrub_host_output
from ummanu.dispatch.worker_lifecycle import (
    BUSY_RETRY_INITIAL_SECONDS,
    CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS,
    ContinuationLivenessState,
    WorkerContinuationLiveness,
)

#: The provider moved since the last look: the ladder starts again.
PENDING_PROGRESSED = "progressed"
#: Nothing is due: a baseline, or a stall the schedule has already counted.
PENDING_QUIET = "quiet"
#: One no-progress attempt was spent by this look.
PENDING_ATTEMPT = "attempt"
#: The source cannot be trusted for this HeadRun; the caller takes its terminal outcome for that.
PENDING_UNPROVABLE = "unprovable"

#: Keys of the episode and its pre-baseline schedule on a reviewer launch's delivery record.
LAUNCH_LIVENESS_KEY = "liveness"
LAUNCH_UNPROVEN_KEY = "unproven"


@dataclass(frozen=True)
class PendingLiveness:
    """What one look found: the verdict, and the provider observation it was made from."""

    verdict: str
    observation: str

    @property
    def progressed(self) -> bool:
        return self.verdict == PENDING_PROGRESSED


def no_progress_attempts_due(stalled_for: float) -> int:
    """How many no-progress attempts a stall this long has earned on the busy schedule."""
    due, threshold, step = 0, float(BUSY_RETRY_INITIAL_SECONDS), float(BUSY_RETRY_INITIAL_SECONDS)
    while stalled_for >= threshold and due < CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS:
        due += 1
        step *= 2
        threshold += step
    return due


@dataclass
class UnprovenSchedule:
    """The no-progress schedule of a head whose provider record does not exist yet.

    A head raised for this handoff has no record until it takes its prompt, and
    `WorkerContinuationLiveness.from_json` refuses an unbaselined episode that is not clean, so the
    looks before the baseline are counted here. Once baselined, the episode's own schedule takes
    over.
    """

    since: float = 0.0
    attempts: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"since": self.since, "attempts": self.attempts}

    @classmethod
    def from_json(cls, value: Any) -> UnprovenSchedule:
        if not isinstance(value, dict):
            return cls()
        try:
            since, attempts = float(value.get("since") or 0.0), int(value.get("attempts") or 0)
        except (TypeError, ValueError):
            return cls()
        return cls(since=max(0.0, since), attempts=max(0, attempts))


def no_progress_exhausted(
    liveness: WorkerContinuationLiveness, unproven: UnprovenSchedule | None = None
) -> bool:
    if unproven is not None and unproven.attempts >= CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS:
        return True
    return liveness.busy_attempts >= CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS


def observe_pending_handoff(
    liveness: WorkerContinuationLiveness,
    evidence: Any,
    *,
    now: float,
    head_run: Any,
    unproven: UnprovenSchedule | None = None,
) -> PendingLiveness:
    """Apply the rule to one exact-source answer; the caller persists what it passed in, if changed.

    With `unproven` an unavailable source counts as no progress on the same schedule; without it (a
    retained worker, baselined before it was woken) it is an immediate terminal outcome. A source
    that names another HeadRun is always unprovable.
    """
    if unproven is not None and not liveness.baseline_established and not _admissible(evidence):
        if isinstance(evidence, dict) and str(evidence.get("state") or "") == "identity_mismatch":
            liveness.observe_provider(evidence, now, head_run=head_run)
            return PendingLiveness(PENDING_UNPROVABLE, "unknown")
        if not unproven.since:
            unproven.since = now
        if unproven.attempts >= no_progress_attempts_due(now - unproven.since):
            return PendingLiveness(PENDING_QUIET, "unavailable")
        unproven.attempts += 1
        return PendingLiveness(PENDING_ATTEMPT, "unavailable")
    observation = liveness.observe_provider(evidence, now, head_run=head_run)
    if observation == "progressed":
        return PendingLiveness(PENDING_PROGRESSED, observation)
    admitted = liveness.admitted and observation in {"baseline", "stalled"}
    if not admitted:
        if unproven is not None and observation == "unavailable" and liveness.baseline_established:
            # A baselined episode whose source has gone counts as no progress.
            return _schedule(liveness, now, observation)
        return PendingLiveness(PENDING_UNPROVABLE, observation)
    if liveness.state != ContinuationLivenessState.STALLED:
        return PendingLiveness(PENDING_QUIET, observation)
    return _schedule(liveness, now, observation)


def _schedule(liveness: WorkerContinuationLiveness, now: float, observation: str) -> PendingLiveness:
    stalled_since = max(liveness.last_provider_progress_at, liveness.first_observed_at)
    if liveness.busy_attempts >= no_progress_attempts_due(now - stalled_since):
        return PendingLiveness(PENDING_QUIET, observation)
    if not liveness.first_busy_at:
        liveness.first_busy_at = now
    liveness.busy_attempts += 1
    return PendingLiveness(PENDING_ATTEMPT, observation)


def _admissible(evidence: Any) -> bool:
    return (
        isinstance(evidence, dict)
        and str(evidence.get("state") or "") == "observed"
        and str(evidence.get("admission") or "") == "accepted"
    )


def provider_evidence(runtime: Any, task: dict[str, Any], record: Any, kind: str) -> Any:
    """The exact-source provider answer for one role's persisted HeadRun; a refusal is evidence too."""
    try:
        return getattr(
            runtime.host,
            "provider_progress",
            lambda _task, _record, _kind: {
                "state": "unavailable",
                "reason": "host has no provider-progress probe",
            },
        )(task, record, kind)
    except Exception as exc:  # noqa: BLE001 - evidence must retain any host refusal.
        return {
            "state": "unavailable",
            "reason": f"provider-progress probe failed: {scrub_host_output(str(exc))}",
        }


def durable_view(record: Any) -> dict[str, Any]:
    """The record as written, less `last_provider_observed_at`, which every provider read refreshes.

    A pass whose read changed nothing else has nothing to write.
    """
    view = record.to_json()
    liveness = view.get("worker_continuation_liveness")
    if isinstance(liveness, dict):
        view["worker_continuation_liveness"] = _without_read_stamp(liveness)
    intent = view.get("launch_intent")
    delivery = intent.get("delivery") if isinstance(intent, dict) else None
    if isinstance(delivery, dict) and isinstance(delivery.get(LAUNCH_LIVENESS_KEY), dict):
        view["launch_intent"] = {
            **intent,
            "delivery": {**delivery, LAUNCH_LIVENESS_KEY: _without_read_stamp(delivery[LAUNCH_LIVENESS_KEY])},
        }
    return view


def _without_read_stamp(liveness: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in liveness.items() if key != "last_provider_observed_at"}
