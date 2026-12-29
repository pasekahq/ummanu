"""Sprint reservation index and admission locks shared by protocol writers."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ummanu._fsutil import file_lock
from ummanu.board.roles import Role
from ummanu.board.sprint_admission import SprintAdmission, SprintReservationIndex
from ummanu.board.tick_snapshot import select_sprints
from ummanu.kernel.errors import TaskError
from ummanu.runtime.redact import in_head_sandbox

_GUARD_INDEX = "sprints/active-repositories.json"
# An index of another version is rebuilt. Version 2 keys guards by project, not repository path.
_GUARD_INDEX_VERSION = 2
_ADMISSION_LOCK = "sprints/admission.lock"
# Sandboxed roles whose refused index write is skipped. None of them creates or reopens a sprint, so
# the skip never leaves an open sprint out of the index.
_INDEX_SKIP_ROLES = frozenset({Role.WORKER, Role.REVIEWER, Role.OBSERVER})


def active_sprint_projects(data_dir: str | Path) -> dict[str, list[str]]:
    """Return the local index of projects reserved by open sprints."""
    index = _read_guard_index(Path(data_dir) / _GUARD_INDEX)
    return index.to_projects_document() if index is not None else {}


def _read_guard_index(path: Path) -> SprintReservationIndex | None:
    """Return the typed index, or None when it is absent, unreadable or of an older version."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return SprintReservationIndex.from_document(raw, version=_GUARD_INDEX_VERSION)


def sprint_guard_index_initialized(data_dir: str | Path) -> bool:
    return _read_guard_index(Path(data_dir) / _GUARD_INDEX) is not None


def require_active_sprint_projects(data_dir: str | Path) -> dict[str, list[str]]:
    """The reserved-project index, refusing a missing or unreadable one instead of answering empty."""
    index = _read_guard_index(Path(data_dir) / _GUARD_INDEX)
    if index is None:
        raise TaskError(
            "backend_error",
            f"the reserved-project index {_GUARD_INDEX} is missing, unreadable or of another version",
            1,
        )
    return index.to_projects_document()


def refresh_active_sprint_projects(data_dir: str | Path, reader: Any) -> None:
    """Seed the index from the live board without racing a sprint mutation."""
    with _sprint_guard_index_lock(data_dir):
        _replace_active_sprint_projects(data_dir, select_sprints(reader, statuses={"open"}, create=False))
    if not sprint_guard_index_initialized(data_dir):
        # A sandboxed head may not write the index (`_write_guard_index`); an absent one fails closed.
        raise TaskError("backend_error", f"the reserved-project index {_GUARD_INDEX} could not be seeded", 1)


def _replace_active_sprint_projects(data_dir: str | Path, sprints: list[dict[str, Any]]) -> None:
    admissions = [SprintAdmission.from_document(sprint) for sprint in sprints]
    _write_guard_index(data_dir, SprintReservationIndex.from_sprints(admissions))


def update_active_sprint_projects(data_dir: str | Path, sprint: SprintAdmission | dict[str, Any]) -> None:
    """Update one sprint's entries in the local reserved-project index."""
    with _sprint_guard_index_lock(data_dir):
        _index_sprint(data_dir, sprint)


def _index_sprint(data_dir: str | Path, sprint: SprintAdmission | dict[str, Any]) -> None:
    path = Path(data_dir) / _GUARD_INDEX
    index = _read_guard_index(path)
    if index is None and path.exists():
        # Rebuild stale index key spaces from the board.
        _remove_guard_index(path)
        return
    admission = sprint if isinstance(sprint, SprintAdmission) else SprintAdmission.from_document(sprint)
    index = (index or SprintReservationIndex()).without_sprint(admission.ref)
    if admission.is_open:
        index = index.with_sprint(admission)
    _write_guard_index(data_dir, index)


def publish_sprint_reservations(client: Any, data_dir: str | Path, reader: Any, reference: str) -> None:
    """Index one sprint's reservations as they are once the open transaction has committed.

    The row is read under the index lock, so the last of several writers records the final state. An
    index that cannot be brought up to date is removed, and the next guard rebuilds it from the board.
    """

    def publish() -> None:
        try:
            with _sprint_guard_index_lock(data_dir):
                _index_sprint(data_dir, reader.show(reference, include_cards=False))
        except Exception as failure:  # noqa: BLE001 - the write is committed, whatever stopped the index.
            path = Path(data_dir) / _GUARD_INDEX
            try:
                _remove_guard_index(path)
            except OSError as exc:
                raise TaskError(
                    "backend_error",
                    f"the write on {reference} is committed, but the reserved-project index {path} could "
                    f"be neither updated ({failure}) nor removed ({exc}); remove it by hand",
                    1,
                ) from None

    client.after_commit(publish)


def _remove_guard_index(path: Path) -> None:
    with _refused_in_head_sandbox():
        path.unlink(missing_ok=True)


@contextmanager
def _sprint_guard_index_lock(data_dir: str | Path):
    with file_lock((Path(data_dir) / _GUARD_INDEX).with_suffix(".lock")):
        yield


@contextmanager
def sprint_admission_lock(data_dir: str | Path):
    """Serialize every admission of an open sprint on this installation.

    The rules for opening a sprint read live state, so two writers that both checked before either wrote
    would each see no conflict and both open one.
    """
    with file_lock(Path(data_dir) / _ADMISSION_LOCK):
        yield


@contextmanager
def _refused_in_head_sandbox():
    """Skip an index write the head sandbox refuses, for `_INDEX_SKIP_ROLES` only.

    `sprints/` is read-only to a sandboxed head, so it cannot plant a link there for an unconfined writer
    to follow. The dispatcher keeps the index, and every guard verifies each named sprint on the board.
    """
    try:
        yield
    except PermissionError:
        if not in_head_sandbox() or os.environ.get("BOARD_ROLE") not in _INDEX_SKIP_ROLES:
            raise


def _write_guard_index(data_dir: str | Path, index: SprintReservationIndex) -> None:
    path = Path(data_dir) / _GUARD_INDEX
    with _refused_in_head_sandbox():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                index.to_document(version=_GUARD_INDEX_VERSION),
                sort_keys=True,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        temporary.replace(path)
