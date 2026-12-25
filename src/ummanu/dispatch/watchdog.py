"""Time ceilings, heartbeat fencing and bookkeeping for the dispatcher's two open-ended waits.

The wait tick itself is decided by the persisted vitality episode
(`wait_vitality._decide_wait_by_verdict`): a confirmed pid proves a running process, not work.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ummanu.dispatch.heartbeat import run_heartbeat_identity
from ummanu.dispatch.state import request_token
from ummanu.infra.env import positive_int

# The head's own shell (`head.command.with_pid_heartbeat`) writes the launch-identity record and its
# reader lives beside that writer; control-plane callers reach the one reader through this module.
from ummanu.runtime.head.identity import (
    HEARTBEAT_DEAD as HEARTBEAT_DEAD,
    HEARTBEAT_IDENTITY_MISMATCH as HEARTBEAT_IDENTITY_MISMATCH,
    HEARTBEAT_LIVE_MATCH as HEARTBEAT_LIVE_MATCH,
    HEARTBEAT_NOT_YET_WRITTEN as HEARTBEAT_NOT_YET_WRITTEN,
    HEARTBEAT_UNREADABLE as HEARTBEAT_UNREADABLE,
    HEARTBEAT_VERSION as HEARTBEAT_VERSION,
    head_process_status as head_process_status,
    heartbeat_is_dead as heartbeat_is_dead,
    heartbeat_is_live_match as heartbeat_is_live_match,
    heartbeat_is_mismatch as heartbeat_is_mismatch,
)

# Generous silence ceilings for a head that made progress and went quiet, and the outer bound on a
# wait nobody can observe.
REVIEW_VERDICT_STALL_DEFAULT = 90 * 60
WORKER_REPORT_STALL_DEFAULT = 6 * 60 * 60
# A live head prints something within a few ticks. Applies only when the activity timestamp has not
# advanced beyond the launch, and as the grace for a heartbeat not yet written.
INITIAL_OUTPUT_STALL_DEFAULT = 3 * 60
# How long a head ready for input with nothing delivered is left alone. A window rather than one
# reading, because a head between turns is briefly ready; short, because readiness already says it is
# not working.
IDLE_STALL_DEFAULT = 5 * 60

# Consecutive `review-launch-aborted` ticks before one operator escalation. The abort never blocks the
# card, since the reviewer pane is up and its worker is not confirmed gone, so the loop is otherwise
# silent.
REVIEW_LAUNCH_ABORT_STUCK_DEFAULT = 10

# Consecutive ticks that may fail to bring a reviewer up over a green candidate before the card is
# blocked. The review machinery failed, not the candidate, which would otherwise re-run from Ready.
REVIEW_INFRA_RETRY_ATTEMPTS_DEFAULT = 10


def stall_seconds(kind: str) -> int:
    """The ceiling for a wait, read per call; an unparseable env value falls back to the default."""
    if kind == "review":
        name, default = "UMMANU_REVIEW_VERDICT_STALL_SECONDS", REVIEW_VERDICT_STALL_DEFAULT
    else:
        name, default = "UMMANU_WORKER_REPORT_STALL_SECONDS", WORKER_REPORT_STALL_DEFAULT
    return positive_int(name, default)


def initial_output_stall_seconds() -> int:
    """The grace period for a pane whose activity has never passed its launch timestamp."""
    return positive_int("UMMANU_INITIAL_OUTPUT_STALL_SECONDS", INITIAL_OUTPUT_STALL_DEFAULT)


def idle_stall_seconds() -> int:
    """How long an idle head with nothing delivered is given."""
    return positive_int("UMMANU_HEAD_IDLE_STALL_SECONDS", IDLE_STALL_DEFAULT)


# How long a suspended head has to answer SIGCONT before the recovery policy escalates. Far below the
# silence ceilings so a stopped head reaches a human, yet many ticks long for a resuming one.
SUSPENSION_RESPONSE_WINDOW_DEFAULT = 5 * 60


def suspension_response_window_seconds() -> int:
    """The SIGCONT response window for the recovery policy's second rung."""
    return positive_int(
        "UMMANU_HEAD_SUSPENSION_RESPONSE_SECONDS",
        SUSPENSION_RESPONSE_WINDOW_DEFAULT,
    )


def review_launch_abort_stuck_ticks() -> int:
    """Consecutive aborted reviewer launches before the operator is escalated to."""
    return positive_int("UMMANU_REVIEW_LAUNCH_ABORT_STUCK", REVIEW_LAUNCH_ABORT_STUCK_DEFAULT)


def review_infra_retry_attempts() -> int:
    """Reviewer bring-up failures a green candidate absorbs before the card is blocked."""
    return positive_int("UMMANU_REVIEW_INFRA_RETRY_ATTEMPTS", REVIEW_INFRA_RETRY_ATTEMPTS_DEFAULT)


def reset_idle(record, kind: str) -> None:
    """Clear an idle episode when a replacement head takes over or a wait resets."""
    setattr(record, f"{kind}_idle_since", 0.0)
    setattr(record, f"{kind}_idle_confirmations", 0)


def pid_file_path(kind: str, reference: str) -> str:
    """Where a launched head's pid-heartbeat file lives.

    Outside the workspace, so it never dirties `git status` for the done-report check. A respawn
    reuses the path, which the dispatcher clears before every fresh launch.
    """
    root = os.environ.get("UMMANU_DISPATCHER_BODY_DIR", "/tmp").rstrip("/") or "/tmp"
    return f"{root}/ummanu-{kind}-pid-{request_token(reference)}.pid"


class HeadRunIdentityMismatch(RuntimeError):
    """A readable heartbeat names a live process other than the expected HeadRun."""


def _run_payload(run: Any) -> Mapping[str, Any]:
    """Accept a persisted HeadRun or the live operation value without importing head operations."""
    if isinstance(run, Mapping):
        return run
    to_json = getattr(run, "to_json", None)
    if callable(to_json):
        payload = to_json()
        if isinstance(payload, Mapping):
            return payload
    return {}


def head_run_process_status(
    pid_file: str,
    *,
    run: Any,
    role: str,
    task: str = "",
    leaf: str = "",
) -> dict[str, Any]:
    """Classify one pid file against the durable HeadRun expected to own it.

    Lifecycle and recovery consumers use this instead of pairing a PID probe with an unbound liveness
    boolean.
    """
    return head_process_status(
        pid_file,
        expected=run_heartbeat_identity(_run_payload(run), role=role, task=task, leaf=leaf),
    )


def guard_head_run_identity(
    pid_file: str,
    *,
    run: Any,
    role: str,
    task: str = "",
    leaf: str = "",
) -> dict[str, Any]:
    """Classify like `head_run_process_status`, raising for a readable foreign live process."""
    status = head_run_process_status(pid_file, run=run, role=role, task=task, leaf=leaf)
    if heartbeat_is_mismatch(status):
        raise HeadRunIdentityMismatch(pid_file)
    return status


def _heartbeat_handoff_path(pid_file: str) -> Path:
    """The leaf handoff beside the heartbeat, for a leaf known before the shell writes its record."""
    return Path(f"{pid_file}.leaf")


def clear_head_heartbeat(pid_file: str) -> None:
    """Forget both halves of a launch identity before a fresh launch reuses its path."""
    for path in (Path(pid_file), _heartbeat_handoff_path(pid_file)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _replace_json(path: Path, payload: Mapping[str, Any]) -> bool:
    """Atomically replace one small protocol record; False on a storage error."""
    temporary = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError:
        try:
            if temporary:
                Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def bind_head_heartbeat(pid_file: str, *, expected: Mapping[str, Any], leaf: str) -> bool:
    """Durably hand a pane leaf to the heartbeat writer and bind an existing record.

    The shell and the terminal-create reply are unordered: write the handoff first, for a writer that
    has no base record yet, then match and replace an existing record. The shell rechecks the handoff
    after its own replace.
    """
    handoff = {
        "version": HEARTBEAT_VERSION,
        "expected": {name: str(expected.get(name) or "") for name in ("run_id", "role", "task")},
        "leaf": str(leaf or ""),
    }
    if not _replace_json(_heartbeat_handoff_path(pid_file), handoff):
        return False
    status = head_process_status(pid_file, expected=expected)
    if not heartbeat_is_live_match(status):
        # The handoff suffices when the writer runs later; readers stay inconclusive until it publishes.
        return True
    record = dict(status["record"])
    record["leaf"] = str(leaf or "")
    return _replace_json(Path(pid_file), record)


def reset_wait(record, kind: str) -> None:
    """Clear a wait's watchdog bookkeeping so the next wait of that kind starts fresh."""
    setattr(record, f"{kind}_waiting_since", 0.0)
    setattr(record, f"{kind}_respawns", 0)
    setattr(record, f"{kind}_progress_at", 0.0)
    reset_idle(record, kind)


def wait_cycle_token(record) -> str:
    """Per-cycle discriminator for every request id the watchdog path can emit.

    TaskWriter answers a repeated id with success and no mutation, so an attempt-scoped id would
    report "blocked" while the card stays put. comment_baseline is re-read on adoption and every cycle
    leaves a comment, so the token is stable within a cycle and distinct across them.
    """
    return f"{record.comment_baseline}-{record.worker_respawns}-{record.review_respawns}"
