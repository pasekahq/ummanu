"""The one projection of headless work in progress, shared by every surface that reports it.

`ummanu status` and `ummanu sprint status` must agree about degraded cards. Keep imports light: a CLI
path that only wants the projection must not load the doctor stack.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from ummanu.dispatch.state import HeadlessRecoveryEpisode


def headless_worker(record: dict[str, Any]) -> dict[str, Any] | None:
    """The degradation of a card shown in progress that no head is doing, else None.

    Includes the retained checkout and candidate a recovery would bind.
    """
    episode = HeadlessRecoveryEpisode.from_json(record.get("worker_headless"))
    if episode is None:
        return None
    return {
        "state": episode.record_state or None,
        "handle_known": episode.handle_known,
        "heartbeat": episode.heartbeat or None,
        "since": _epoch(episode.since),
        "waiting_seconds": max(0, int(time.time() - episode.since)) if episode.since else None,
        "workspace": episode.workspace or None,
        "branch": episode.branch or None,
        "expected_branch": episode.expected_branch or None,
        "dirty": episode.dirty,
        "candidate_sha": episode.candidate_sha or None,
        "report_generation": episode.report_generation,
        "recovery_error": episode.recovery_error or None,
    }


def headless_cards(production: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Headless cards in a raw `production-state.json` object, keyed by reference."""
    records = production.get("records")
    if not isinstance(records, dict):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for reference, record in records.items():
        if not isinstance(reference, str) or not isinstance(record, dict):
            continue
        detail = headless_worker(record)
        if detail is not None:
            found[reference] = detail
    return found


def _epoch(value: float) -> str | None:
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None
