"""Construction boundary for the production dispatcher runtime.

CLI and web entry points build :mod:`ummanu.dispatch.runtime` here, where backend selection, data-dir
resolution and host construction live.
"""

from __future__ import annotations

from pathlib import Path

from ummanu.board.backend import CARD, SPRINT, board_client
from ummanu.checkpoint import tick_checkpoint_pusher, tick_checkpoint_writer
from ummanu.config import DataDirError, instance_data_dir
from ummanu.dispatch.git_workspace import orca_workspaces_root, workspace_roots_overlap
from ummanu.dispatch.host import CommandHostRuntime, InstanceCatalog
from ummanu.dispatch.runtime import DispatcherRuntime
from ummanu.dispatch.types import DispatcherError
from ummanu.runtime.paths import instance_file
from ummanu.sprints import SprintReader
from ummanu.tasks import TaskReader, TaskWriter, task_audit_for


def default_data_dir(instance_path: Path) -> Path:
    try:
        return instance_data_dir(instance_file(instance_path))
    except DataDirError as exc:
        raise DispatcherError("invalid_instance", f"invalid instance: {exc}", 2) from None


def validate_workspace_roots(data_dir: Path) -> None:
    """Refuse to run a real host whose Orca and git workspaces roots overlap in either direction."""
    overlap = workspace_roots_overlap(orca_workspaces_root(), data_dir)
    if overlap is not None:
        raise DispatcherError("workspace_roots_overlap", overlap, 2)


def runtime_from_args(
    instance: str, data_dir: str | None, *, host_mode: str, owner: str
) -> DispatcherRuntime:
    instance_path = Path(instance)
    data = Path(data_dir).expanduser() if data_dir else default_data_dir(instance_path)
    if host_mode == "real":
        validate_workspace_roots(data)
    # The switch builds the client, so no backend is named here; DispatcherRuntime also reads sprints
    # through it.
    client = board_client(instance_path, serves=(CARD, SPRINT))
    catalog = InstanceCatalog(instance_path)
    # The audit reads the tables the writer commits to, and the command host shares it, so TASK.md
    # feedback selection and report or verdict waits cannot disagree about what happened.
    audit = task_audit_for(client, data)
    # A live root that is a Git work tree gets the checkpoint commit and push; any other gets the
    # snapshot exporter, whose snapshot branch the pusher publishes (docs/RECOVERY.md, "Writers").
    checkpoint = tick_checkpoint_writer(data, catalog.instance_dir)
    writer = TaskWriter(client, data_dir=data)
    return DispatcherRuntime(
        TaskReader(client),
        writer,
        audit,
        data,
        catalog,
        CommandHostRuntime(
            catalog,
            data,
            mode=host_mode,
            audit=audit,
            sprint_reader=SprintReader(client),
            issue_reader=writer.board_host,
        ),
        owner=owner,
        checkpoint=checkpoint,
        checkpoint_push=tick_checkpoint_pusher(checkpoint),
    )
