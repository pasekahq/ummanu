"""The Codex provider ingress of one observer HeadRun: binding it and polling it."""

from __future__ import annotations

import time
from typing import Any

from ummanu.codex_provider_events import CodexProviderSourceError
from ummanu.dispatch.head_run_merge import merge_launch_head_run
from ummanu.dispatch.observer_audit import (
    observer_request_id,
    reconcile_outcome,
    record_event,
)
from ummanu.dispatch.observer_head import (
    EVENT_PROVIDER_FANOUT_BLOCKED,
    _persist_quietly,
    stop_observer_head,
)
from ummanu.dispatch.observer_state import ObserverRecord
from ummanu.dispatch.observer_wake import _precontract_unbound_observer_source
from ummanu.dispatch.types import HostError
from ummanu.runtime import head as head_ops
from ummanu.runtime.codex_preflight import CodexFanoutRecordingError


def _bind_codex_provider_ingress(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
) -> None:
    """Bind the observer's persisted HeadRun to the only provider-event ingress."""
    stored = record.head_run if isinstance(record.head_run, dict) else {}
    if not stored.get("run_id"):
        return
    try:
        run = head_ops.HeadRun.from_json(stored)
    except (head_ops.HeadRunError, head_ops.TaskRefError):
        return
    if run.spec.adapter != "codex" or not isinstance(run.fanout_policy.get("provider_source"), dict):
        return

    def persist(updated: head_ops.HeadRun) -> None:
        if not updated.same_run(run):
            raise HostError("observer provider event writer was handed another HeadRun")
        updated_json = updated.to_json()
        existing = record.head_run if isinstance(record.head_run, dict) else {}
        if existing.get("run_id"):
            updated_json = merge_launch_head_run(existing, updated_json)
        record.head_run = updated_json
        record.workspace = updated.workspace or record.workspace
        record.handle = updated.handle or record.handle
        record.leaf = updated.leaf or record.leaf
        record.pid_file = updated.pid_file or record.pid_file
        observers[ref] = record
        if not _persist_quietly(runtime, payload, observers):
            raise OSError("observer provider event state could not be durably saved")

    def stop(updated: head_ops.HeadRun, reason: str) -> None:
        # ``stop_observer_head`` asks the host to identity-fence the run before it signals or
        # removes the worktree.  A foreign heartbeat is kept on the record and never signalled.
        stop_observer_head(runtime, record)

    def block(evidence: dict[str, Any]) -> None:
        record.state = "blocked"
        record.state_reason = ""
        record.deferred_reason = (
            "Codex provider fan-out policy blocked observer: "
            f"{evidence.get('state') or 'unknown'}; {evidence.get('reason') or 'provider event observed'}"
        )
        record.last_action = "codex-provider-fanout-blocked"
        record.last_action_at = time.time()
        observers[ref] = record
        _persist_quietly(runtime, payload, observers)
        record_event(
            runtime,
            EVENT_PROVIDER_FANOUT_BLOCKED,
            ref,
            observer_request_id("codex-provider-event-blocked", ref, record.generation, record.launches),
            {"policy_evidence": dict(evidence), "head": record.head},
        )

    runtime.host.configure_codex_provider_ingress(run, persist=persist, stop=stop, block=block)


def _poll_codex_provider_ingress(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
) -> dict[str, Any] | None:
    if _precontract_unbound_observer_source(record):
        # This record predates the descriptor/baseline contract.  In particular, do not install
        # an ingress which would scan the workspace and bind a journal retroactively; the pending
        # event path replaces this exact old HeadRun under its normal identity fence.
        return None
    _bind_codex_provider_ingress(runtime, payload, observers, ref, record)
    if not isinstance(record.head_run, dict) or not record.head_run.get("run_id"):
        # A record from before runtime HeadRuns cannot be identified as Codex from this field.
        # It is not promoted to an allowed policy state, but it remains on its established
        # non-provider lifecycle path rather than being misclassified as a Codex source failure.
        return None
    try:
        run = head_ops.HeadRun.from_json(record.head_run)
    except (head_ops.HeadRunError, head_ops.TaskRefError):
        # Older launch intents had a run id before the full HeadRun was returned by the host.
        # They cannot be identified as an attested Codex source, so leave their existing launch
        # recovery path intact.  Current Codex preflight records a complete source-bearing run.
        return None
    if run.spec.adapter != "codex" or not isinstance(run.fanout_policy.get("provider_source"), dict):
        return None
    try:
        runtime.host.poll_codex_provider_ingress(run)
    except (CodexProviderSourceError, CodexFanoutRecordingError) as exc:
        return reconcile_outcome(
            "blocked",
            ref,
            "codex-provider-fanout-blocked",
            policy_evidence={"kind": "codex_provider_fanout", "state": "unknown"},
            reason=str(exc),
        )
    return None
