"""Merging two writers of one launch HeadRun: the provider ingress and the pane operation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ummanu.dispatch.types import HostError
from ummanu.runtime.head import operations as head_ops


def _merge_launch_head_runs(current: head_ops.HeadRun, later: head_ops.HeadRun) -> head_ops.HeadRun:
    """Merge verified pane/lifecycle evidence without ever discarding a bound source."""
    if (
        not current.same_run(later)
        or current.spec != later.spec
        or current.workspace != later.workspace
        or current.task_ref != later.task_ref
        or current.role != later.role
        or current.pid_file != later.pid_file
        or (
            current.scope_generation
            and later.scope_generation
            and current.scope_generation != later.scope_generation
        )
    ):
        raise HostError("launch HeadRun identity mismatch")
    policy = _newer_provider_policy(current.fanout_policy, later.fanout_policy)
    lifecycle_rank = {"spawned": 0, "working": 1, "finishing": 2, "exited": 3}
    if lifecycle_rank.get(later.lifecycle, -1) < lifecycle_rank.get(current.lifecycle, -1):
        lifecycle = current.lifecycle
        stopped_by = current.stopped_by
    else:
        lifecycle = later.lifecycle
        stopped_by = later.stopped_by
    # Empty newer fields never erase a retained crash-recovery address.
    return replace(
        later,
        handle=later.handle or current.handle,
        leaf=later.leaf or current.leaf,
        lifecycle=lifecycle,
        stopped_by=stopped_by,
        fanout_policy=policy,
        scope_generation=later.scope_generation or current.scope_generation,
    )


def merge_launch_head_run(current: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """Merge two source-bearing writers for one run, fencing foreign identity at the boundary."""
    try:
        return _merge_launch_head_runs(
            head_ops.HeadRun.from_json(current),
            head_ops.HeadRun.from_json(later),
        ).to_json()
    except HostError:
        raise
    except (TypeError, ValueError) as exc:
        raise HostError(f"launch HeadRun handoff is unreadable: {exc}") from None


def _newer_provider_policy(current: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """Choose a compatible provider source, preferring a bound cursor over stale launch state."""
    current_source = current.get("provider_source") if isinstance(current, dict) else None
    later_source = later.get("provider_source") if isinstance(later, dict) else None
    if not isinstance(current_source, dict):
        if isinstance(current, dict) and current.get("provider_source_required") is True:
            raise HostError("persisted provider source is incomplete")
        return dict(later)
    if not isinstance(later_source, dict):
        # A pane/lifecycle writer that knows nothing about a source has no authority to erase
        # either the preflight baseline or the source binding it was handed.
        return dict(current)
    current_state = str(current_source.get("state") or "")
    later_state = str(later_source.get("state") or "")
    if current_state == "unbound":
        preflight_keys = (
            "version",
            "kind",
            "run_id",
            "head_run_fingerprint",
            "workspace",
            "role",
            "task_ref",
            "root",
            "baseline",
        )
        if any(current_source.get(key) != later_source.get(key) for key in preflight_keys):
            raise HostError("preflight provider source conflicts for one launch HeadRun")
        if later_state in ("unbound", "bound"):
            return dict(later)
        return dict(current)
    if current_state != "bound":
        # This is a typed unavailable/identity-mismatch record.  It is intentionally not healed
        # by a later local result which happens to carry a well-formed source.
        raise HostError("persisted provider source is unavailable")
    if later_state != "bound":
        return dict(current)
    identity_keys = (
        "version",
        "kind",
        "run_id",
        "head_run_fingerprint",
        "workspace",
        "role",
        "task_ref",
        "root",
        "baseline",
        "path",
        "session_id",
        "parent_thread_id",
        "initial_range",
    )
    if any(current_source.get(key) != later_source.get(key) for key in identity_keys):
        raise HostError("bound provider sources conflict for one launch HeadRun")
    current_cursor = current_source.get("cursor") if isinstance(current_source.get("cursor"), dict) else {}
    later_cursor = later_source.get("cursor") if isinstance(later_source.get("cursor"), dict) else {}
    current_line = current_cursor.get("line")
    later_line = later_cursor.get("line")
    if not isinstance(current_line, int) or not isinstance(later_line, int):
        raise HostError("bound provider source cursor is malformed")
    if current_line == later_line:
        if current_cursor.get("digest") != later_cursor.get("digest"):
            raise HostError("bound provider source cursor conflicts for one launch HeadRun")
        return dict(later)
    return dict(later if later_line > current_line else current)
