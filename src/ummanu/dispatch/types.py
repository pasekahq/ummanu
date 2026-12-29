"""Shared dispatcher exceptions and selectors."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class DispatcherError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        self.code = code
        self.message = message
        self.exit_code = exit_code
        super().__init__(message)


class HostError(Exception):
    """A host operation the dispatcher asked for did not happen.

    Only the raiser identifies bring_up_cause; the shared classifier interprets known causes.
    """

    def __init__(self, *args: Any, bring_up_cause: str = "") -> None:
        super().__init__(*args)
        self.bring_up_cause = bring_up_cause


class HostCommandTimeout(HostError):
    """A host command ran past its bound and was killed with its process group."""

    def __init__(self, message: str, *, seconds: float) -> None:
        super().__init__(message)
        self.seconds = seconds


class OwnershipChanged(HostError):
    """An unlocked preparation lost admission; preserve the newer board owner."""


class WorkerBaseSyncRefused(HostError):
    """A lagging worker branch could not be brought to its integration base; it was left as it was.

    `base_sync` is the tick's account: lag, action, reason and the blocking paths.
    """

    def __init__(self, message: str, *, base_sync: dict[str, Any], bring_up_cause: str) -> None:
        super().__init__(message, bring_up_cause=bring_up_cause)
        self.base_sync = base_sync


#: `ummanu.dispatch.launch.CAUSE_WORKSPACE_CONTRACT`, spelled here because `launch` imports this
#: module: a legacy record is the card's own contract failing, never a host to retry.
_LEGACY_RECORD_BRING_UP_CAUSE = "workspace_contract"


class LegacyDispatcherRecord(HostError):
    """An Orca-era dispatcher record reached a launch, deliver or stop; refuse and keep the record."""

    def __init__(self, subject: str, reason: str, *, verb: str) -> None:
        super().__init__(
            f"legacy dispatcher record: refused to {verb} {subject}: {reason}; it was written while "
            "heads ran in Orca panes, which this dispatcher no longer drives",
            bring_up_cause=_LEGACY_RECORD_BRING_UP_CAUSE,
        )
        self.subject = subject
        self.reason = reason
        self.verb = verb


class GateTransportError(HostError):
    """The gate could not reach its backend: no verdict, so retry boundedly without moving the card."""


class ProjectGitAccessError(HostError):
    """A registered project's remote Git access was refused by name: determinate, not retriable transport."""

    def __init__(self, project: str, code: str, reason: str) -> None:
        super().__init__(f"project {project!r} Git access refused ({code}): {reason}")
        self.project = project
        self.code = code
        self.reason = reason


class HeadLaunchAborted(HostError):
    """A head bring-up that failed after its terminal was created.

    Carries the pane and heartbeat evidence for adoption or a confirmed stop.
    """

    def __init__(
        self,
        message: str,
        *,
        handle: str = "",
        leaf: str = "",
        workspace: str = "",
        pid_file: str = "",
        evidence: dict[str, Any] | None = None,
        head_run: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.handle = handle
        self.leaf = leaf
        self.workspace = workspace
        self.pid_file = pid_file
        # The run this bring-up started, if it got that far: the pane may be live, so the intent keeps
        # its identity and an adoption continues that run.
        self.head_run = dict(head_run or {})
        # What the delivery boundary saw when delivering the prompt failed. The caller persists it
        # before deciding anything about a head that may still be running.
        self.evidence = dict(evidence or {})


@dataclass(frozen=True)
class ReviewLaunch:
    """A reviewer bring-up's pane and the commit its checkout was pinned at once the worker was down."""

    handle: str
    leaf: str = ""
    commit: str = ""
    # The launcher's snapshot of the launch configuration, written to the routing journal as-is.
    run: dict[str, Any] = field(default_factory=dict)
    # The head's own run (`run` above is only its configuration): the identity a later stop addresses
    # and the lifecycle it moves. Durable once the caller writes it onto the record.
    head_run: dict[str, Any] = field(default_factory=dict)
    delivery_evidence: dict[str, Any] = field(default_factory=dict)
    # A successful standalone recovery after a recognised split refusal.
    fallback_reason: str = ""


@dataclass(frozen=True)
class MergeLanding:
    """What a release merge landed, as `complete_green` returns it; `sha` is the integration-base commit."""

    sha: str
    base: str
    path: str  # "github-pr" | "push"
    ci: str = "none"
    branch: str = ""


class ReleaseLandedError(HostError):
    """The merge landed, then a later step on the production host failed; the watch follows `landing`."""

    def __init__(self, message: str, landing: MergeLanding) -> None:
        super().__init__(message)
        self.landing = landing


class MergeNotLanded(HostError):
    """GitHub accepted the merge command, but the pull request is not merged, as in a merge queue."""


def review_pane_label(reference: str) -> str:
    """Stable human-readable label for the reviewer pane."""
    return f"{reference} reviewer"


# Who initiated a head's stop, as the head run records it. Defined here because every module that
# performs a stop names one and the runtime imports those modules.
STOPPED_BY_DISPATCHER = "dispatcher"
STOPPED_BY_REVIEW_FREEZE = "review-freeze"
STOPPED_BY_REPLACEMENT = "replacement"
STOPPED_BY_OPERATOR = "operator"
STOPPED_BY_RECONCILIATION = "reconciliation"
STOPPED_BY_LAUNCH_RECOVERY = "launch-recovery"
# The verdict ended the reviewer's round (red handback, green park, rework of a parked round): the
# reviewer finished, it was not killed.
STOPPED_BY_REVIEW_VERDICT = "review-verdict"
# The wait watchdog ended a silent head, by respawn or by escalation; it may still have been running.
STOPPED_BY_WATCHDOG = "watchdog"
# A head whose first turn ended on a provider error, so its role can move along its fallback chain.
STOPPED_BY_PROVIDER_FAILURE = "provider-failure"
