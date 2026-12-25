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
        # The run's identity is fenced before any signal; a foreign heartbeat stays on the record,
        # unsignalled.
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
        # Install no ingress here: it would scan the workspace and bind a journal retroactively. The pending
        # event path replaces this exact HeadRun under its normal identity fence.
        return None
    _bind_codex_provider_ingress(runtime, payload, observers, ref, record)
    if not isinstance(record.head_run, dict) or not record.head_run.get("run_id"):
        # Without a HeadRun the adapter is unknown, which is no Codex source failure: the record stays on the
        # non-provider lifecycle path.
        return None
    try:
        run = head_ops.HeadRun.from_json(record.head_run)
    except (head_ops.HeadRunError, head_ops.TaskRefError):
        # An intent may hold only a run id. It names no attested Codex source, so its launch recovery path
        # stays intact.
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
