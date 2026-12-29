from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ummanu import _proc
from ummanu._fsutil import fsync_directory, sha256_file
from ummanu.backup_policy import (
    ARCHIVE_ROOT,
    BACKUP_KINDS,
    POSTGRES_BACKUP_VERSION,
    BackupKind,
    build_components_manifest,
    policy_for,
    should_skip_data_entry,
)
from ummanu.backup_retention import (
    apply_retention as _apply_retention,
    remove_path_quietly as _remove_path_quietly,
)
from ummanu.backup_verify import is_forbidden_archive_entry, verify_backup
from ummanu.board.backend import BOARD_STORE_KIND
from ummanu.config import ConfigError, DataDirError, instance_data_dir, load_config
from ummanu.data import (
    DataExport,
    export_all,
    init_layout,
)
from ummanu.infra.export_allowlist import is_exported
from ummanu.po.queue import QUEUE_DIR_NAME, REFUSED, REFUSED_DIR_NAME, PoQueue, write_durably
from ummanu.runtime.paths import instance_file as config_file

if TYPE_CHECKING:
    from ummanu.board.postgres_recovery import BoardSnapshot

PIPELINE_PAUSE_REASON = "ummanu backup create"
PIPELINE_PAUSE_ACTOR = "ummanu-backup"
STAGING_PREFIX = ".ummanu-backup-"
DUMP_STAGING_PREFIX = ".ummanu-postgres-dump-"
STAGING_SUFFIX = ".tmp"
PRODUCT_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class BackupResult:
    archive: Path
    manifest: dict[str, Any]
    exports: dict[str, DataExport]


def create_backups(
    instance_path: Path,
    *,
    data_dir: Path | None = None,
    copy_transcripts: bool = False,
    allow_claimed_worker: bool = False,
    caller_workspace: Path | None = None,
    pipeline_command: list[str] | None = None,
    backup_kinds: tuple[BackupKind, ...] = ("full",),
) -> list[BackupResult]:
    kinds = tuple(dict.fromkeys(backup_kinds))
    invalid = [kind for kind in kinds if kind not in BACKUP_KINDS]
    if invalid:
        raise RuntimeError(f"unsupported backup kind: {invalid[0]}")
    if not kinds:
        raise RuntimeError("at least one backup kind is required")

    exclude_workspace: Path | None = None
    if not allow_claimed_worker:
        _reject_claimed_worker_context()
    elif caller_workspace is None:
        raise RuntimeError(
            "backup create with allow_claimed_worker needs caller_workspace so the "
            "pipeline freeze can exclude the calling worker"
        )
    else:
        exclude_workspace = caller_workspace.expanduser().resolve()
    instance_file = config_file(instance_path.expanduser())
    pause_data_dir = _load_data_dir(instance_file).expanduser().resolve()
    data_dir = data_dir.expanduser().resolve() if data_dir else pause_data_dir
    from ummanu.board.postgres_recovery import (
        BoardSnapshot,
        PostgresRecoveryError,
        create_dump,
        inspect_source,
    )

    try:
        postgres_config, postgres_metadata = inspect_source(instance_file.parent)
    except PostgresRecoveryError as exc:
        raise RuntimeError(str(exc)) from None

    backups_dir = data_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    created_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    stamp = created_at.replace("+00:00", "Z").replace("-", "").replace(":", "")
    final_archives: list[Path] = []
    results: list[BackupResult] = []

    paused_by_us = False
    completed = False
    temp_paths: list[Path] = []
    # The lock sits beside the pause flag, so its holder owns any freeze `backup create` took.
    lock_dir = pause_data_dir / "backups"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with _backup_create_lock(lock_dir):
        _remove_abandoned_staging(backups_dir)
        final_archives = [
            _unique_archive_path(backups_dir / f"ummanu-backup-{kind}-{stamp}.tar") for kind in kinds
        ]
        try:
            pre_pause = _pipeline_status(instance_file=instance_file, command=pipeline_command)
            if _pause_owned_by_backup(pre_pause):
                # Its owner died before the resume. Resuming restores the heads that freeze stopped and
                # gives this run a freeze with its own start time and excluded workspace.
                _pipeline_action("resume", instance_file=instance_file, command=pipeline_command)
            elif pre_pause.get("paused"):
                raise RuntimeError("pipeline is already paused; backup create must own the freeze")
            pause_status = _pipeline_action(
                "pause",
                instance_file=instance_file,
                command=pipeline_command,
                exclude_workspace=exclude_workspace,
            )
            paused_by_us = pause_status is None or _pause_owned_by_backup(pause_status)
            if not paused_by_us:
                raise RuntimeError("pipeline pause was not owned by backup create")

            init_layout(data_dir)
            postgres_dump_path: Path | None = None
            cut_staging = Path(
                tempfile.mkdtemp(prefix=STAGING_PREFIX, suffix=STAGING_SUFFIX, dir=backups_dir)
            )
            temp_paths.append(cut_staging)
            with BoardSnapshot(cut_staging, postgres_config if "full" in kinds else None) as snapshot:
                exports = export_all(
                    data_dir,
                    instance_file.parent,
                    copy_transcripts=copy_transcripts,
                    snapshot=snapshot,
                )
                if "full" in kinds:
                    # Staging lives beside the archives: the system temp directory may be another filesystem
                    # (EXDEV on the final rename) or, for the dump, invisible to the Docker daemon.
                    dump_staging = Path(
                        tempfile.mkdtemp(prefix=DUMP_STAGING_PREFIX, suffix=STAGING_SUFFIX, dir=backups_dir)
                    )
                    dump_staging.chmod(0o700)
                    temp_paths.append(dump_staging)
                    postgres_dump_path = dump_staging / "postgres.dump"
                    try:
                        postgres_metadata = create_dump(
                            postgres_config, postgres_dump_path, postgres_metadata, snapshot
                        )
                    except PostgresRecoveryError as exc:
                        raise RuntimeError(str(exc)) from None

            staged: list[Path] = []
            for kind, final_archive in zip(kinds, final_archives, strict=True):
                staging = Path(
                    tempfile.mkdtemp(prefix=STAGING_PREFIX, suffix=STAGING_SUFFIX, dir=backups_dir)
                )
                temp_paths.append(staging)
                payload = staging / ARCHIVE_ROOT
                payload.mkdir()

                _copy_instance_config(instance_file.parent, payload / "instance", data_dir=data_dir)
                _copy_data_snapshot(
                    data_dir, payload / "ummanu-data", backup_kind=kind, live_queue=snapshot.queue is None
                )
                try:
                    _put_board_snapshot(snapshot, payload / "ummanu-data")
                except OSError as exc:
                    raise RuntimeError(f"could not put the board export into the archive: {exc}") from None
                manifest = _build_versions_manifest(
                    created_at=created_at,
                    backup_kind=kind,
                    instance_file=instance_file,
                    data_dir=data_dir,
                    contents=payload / "ummanu-data",
                    exports=exports,
                    postgres_dump=postgres_metadata if kind == "full" else None,
                )
                if kind == "full" and postgres_dump_path is not None:
                    engine_dump = payload / "engine" / "postgres.dump"
                    engine_dump.parent.mkdir(parents=True)
                    shutil.copyfile(postgres_dump_path, engine_dump)
                    engine_dump.chmod(0o600)
                manifest["checksums"] = _payload_checksums(payload)
                _write_json(payload / "versions.json", manifest)

                plain_archive = staging / f"{kind}.tar"
                _write_tar(plain_archive, payload)
                verified = verify_backup(plain_archive, scratch=staging)
                if verified.findings:
                    raise RuntimeError(
                        f"the new {kind} archive failed verification, older archives are kept: "
                        + "; ".join(verified.findings)
                    )
                staged.append(plain_archive)
                results.append(BackupResult(final_archive, manifest, exports))
            for plain_archive, final_archive in zip(staged, final_archives, strict=True):
                os.replace(plain_archive, final_archive)
            fsync_directory(backups_dir)
            completed = True
            _apply_retention(backups_dir, keep=set(final_archives), now=datetime.now(UTC))
        finally:
            try:
                if paused_by_us:
                    _pipeline_action(
                        "resume",
                        instance_file=instance_file,
                        command=pipeline_command,
                    )
            finally:
                for path in temp_paths:
                    _remove_path_quietly(path)
            if not completed:
                for final_archive in final_archives:
                    _remove_path_quietly(final_archive)

    missing = [path for path in final_archives if not path.is_file()]
    if missing:
        raise RuntimeError("archive was not created")
    return results


def _reject_claimed_worker_context() -> None:
    if os.environ.get("BOARD_ROLE") == "worker" or _claimed_workspace_from_cwd() is not None:
        raise RuntimeError("backup create must not run from a claimed worker; use an operator context")


def _claimed_workspace_from_cwd(cwd: Path | None = None) -> Path | None:
    current = (cwd or Path.cwd()).expanduser().resolve()
    for candidate in (current, *current.parents):
        if candidate.parent.parent.name != "workspaces":
            continue
        if (candidate / "TASK.md").is_file():
            return candidate
    return None


def _remove_abandoned_staging(backups_dir: Path) -> None:
    """Remove the board copies a killed `backup create` left. The caller holds the create lock."""
    for prefix in (STAGING_PREFIX, DUMP_STAGING_PREFIX):
        for path in backups_dir.glob(f"{prefix}*{STAGING_SUFFIX}"):
            _remove_path_quietly(path)


@contextmanager
def _backup_create_lock(backups_dir: Path) -> Iterator[None]:
    lock_path = backups_dir / ".create.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise RuntimeError(f"could not open backup create lock: {exc}") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another backup create is already running") from None
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _build_versions_manifest(
    *,
    created_at: str,
    backup_kind: BackupKind,
    instance_file: Path,
    data_dir: Path,
    contents: Path,
    exports: dict[str, DataExport],
    postgres_dump: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy = policy_for(backup_kind)
    if policy is None:
        raise RuntimeError(f"unsupported backup kind: {backup_kind}")
    return {
        "version": POSTGRES_BACKUP_VERSION,
        "backup_kind": backup_kind,
        "board_backend": BOARD_STORE_KIND,
        "restore_capability": policy.restore_capability,
        "created_at": created_at,
        "tool": "ummanu",
        "python": sys.version.split()[0],
        "git_commit": _git_commit(PRODUCT_REPO_ROOT),
        "instance": {
            "path": str(instance_file),
            "identity": _instance_identity(instance_file),
        },
        "data_dir": str(data_dir),
        "components": build_components_manifest(
            policy=policy,
            data_dir=data_dir,
            contents=contents,
            exports=exports,
            postgres_dump=postgres_dump,
        ),
    }


def _pipeline_action(
    action: str,
    *,
    instance_file: Path,
    command: list[str] | None,
    exclude_workspace: Path | None = None,
) -> dict[str, Any] | None:
    """Freeze or resume the pipeline through `ummanu pause` and `ummanu resume`."""
    cmd = command or [sys.executable, "-P", "-m", "ummanu"]
    if action == "pause":
        args = [
            "pause",
            "freeze",
            "--instance",
            str(instance_file),
            "--reason",
            PIPELINE_PAUSE_REASON,
            "--actor",
            PIPELINE_PAUSE_ACTOR,
        ]
        if exclude_workspace is not None:
            args.extend(["--exclude-workspace", str(exclude_workspace)])
    elif action == "resume":
        args = ["resume", "--instance", str(instance_file), "--actor", PIPELINE_PAUSE_ACTOR]
    else:
        raise RuntimeError(f"unknown pipeline action: {action}")
    try:
        result = _proc.run([*cmd, *args], check=True, env=os.environ.copy())
        return json.loads(result.stdout) if result.stdout.strip() else None
    except FileNotFoundError:
        raise RuntimeError(f"pipeline command not found: {cmd[0]}") from None
    except subprocess.CalledProcessError as exc:
        if exclude_workspace is not None and _rejects_exclude_workspace(exc.stderr):
            raise RuntimeError(
                "pause command does not understand --exclude-workspace and would relaunch the "
                "calling worker on resume, so refusing to pause instead of dropping the flag"
            ) from None
        reason = (exc.stderr or exc.stdout or "pipeline command failed").strip().splitlines()
        raise RuntimeError(reason[-1] if reason else "pipeline command failed") from None
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"pipeline command returned invalid JSON: {exc}") from None


def _rejects_exclude_workspace(stderr: str | None) -> bool:
    text = (stderr or "").lower()
    return "unrecognized arguments" in text and "--exclude-workspace" in text


def _pipeline_status(
    *,
    instance_file: Path,
    command: list[str] | None,
) -> dict[str, Any]:
    cmd = command or [sys.executable, "-P", "-m", "ummanu"]
    try:
        result = _proc.run(
            [*cmd, "pause-status", "--instance", str(instance_file)], check=True, env=os.environ.copy()
        )
    except FileNotFoundError:
        raise RuntimeError(f"pipeline command not found: {cmd[0]}") from None
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or exc.stdout or "pipeline command failed").strip().splitlines()
        raise RuntimeError(reason[-1] if reason else "pipeline command failed") from None
    try:
        document = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"pipeline command returned invalid JSON: {exc}") from None
    return _pause_summary(document if isinstance(document, dict) else {})


def _pause_summary(document: dict[str, Any]) -> dict[str, Any]:
    """The pause facts a backup decides on, out of the `ummanu pause-status` document.

    An unreadable flag is reported as paused: a backup must own the freeze it takes, and the production
    tick reads an unreadable flag as a freeze too.
    """
    state = document.get("state")
    state = state if isinstance(state, dict) else {}
    paused = state.get("paused")
    if not isinstance(paused, bool):
        return {
            "paused": True,
            "mode": None,
            "actor": None,
            "reason": "the pause state could not be established",
        }
    return {
        "paused": paused,
        "mode": state.get("mode"),
        "actor": state.get("actor"),
        "reason": state.get("pause_reason"),
    }


def _pause_owned_by_backup(status: dict[str, Any]) -> bool:
    return (
        status.get("paused") is True
        and status.get("actor") == PIPELINE_PAUSE_ACTOR
        and status.get("reason") == PIPELINE_PAUSE_REASON
        and (status.get("mode") == "freeze" or status.get("internal_mode") == "hard")
    )


def _skip_instance_config_entry(relative: Path) -> bool:
    """Leave out host-local files; under `secrets/` only what the snapshot exports may leave the host."""
    return (
        (relative.parts[0] == "secrets" and not is_exported(relative))
        or relative.name == "runtime.env"
        or is_forbidden_archive_entry(f"{ARCHIVE_ROOT}/instance/{relative.as_posix()}")
    )


def _copy_instance_config(source: Path, destination: Path, *, data_dir: Path) -> None:
    """Copy the live root; a data directory inside it is archived as `ummanu-data/`, not twice."""
    source = source.resolve()

    def skip(relative: Path) -> bool:
        return _skip_instance_config_entry(relative) or (source / relative).is_relative_to(data_dir)

    _copy_tree_filtered(source, destination, skip=skip)


def _copy_data_snapshot(
    data_dir: Path, destination: Path, *, backup_kind: BackupKind, live_queue: bool
) -> None:
    """Copy the data directory; without `live_queue` the PO queue, whose files the PO service removes."""
    policy = policy_for(backup_kind)
    if policy is None:
        raise RuntimeError(f"unsupported backup kind: {backup_kind}")

    def skip(relative: Path) -> bool:
        if not live_queue and relative.parts[:1] == (QUEUE_DIR_NAME,):
            return True
        return should_skip_data_entry(relative, policy=policy)

    _copy_tree_filtered(data_dir, destination, skip=skip)


def _put_board_snapshot(snapshot: BoardSnapshot, destination: Path) -> None:
    """Replace the copied live export with the snapshot's, and write the PO queue of the same cut."""
    from ummanu.board.po_attachments_checkpoint import ATTACHMENTS_CHECKPOINT_FILE
    from ummanu.board.po_notes_checkpoint import NOTES_CHECKPOINT_FILE
    from ummanu.board.po_queue_checkpoint import QUEUE_CHECKPOINT_FILE

    if not snapshot.board.is_dir():
        return
    # An export writes no file for these when there is nothing to capture.
    for name in (ATTACHMENTS_CHECKPOINT_FILE, NOTES_CHECKPOINT_FILE, QUEUE_CHECKPOINT_FILE):
        (destination / "board" / name).unlink(missing_ok=True)
    shutil.copytree(snapshot.board, destination / "board", dirs_exist_ok=True)
    if snapshot.queue is not None and snapshot.queue.present:
        queue = PoQueue(destination)
        queue.ensure()
        for item in snapshot.queue.inputs:
            section = queue.directory / REFUSED_DIR_NAME if item.section == REFUSED else queue.directory
            write_durably(section / item.name, json.dumps(item.document, ensure_ascii=False))


def _filtered_entries(source: Path, *, skip: Callable[[Path], bool]) -> Iterator[tuple[Path, Path]]:
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if skip(relative):
            continue
        if path.is_symlink():
            continue
        yield path, relative


def _copy_tree_filtered(source: Path, destination: Path, *, skip: Callable[[Path], bool]) -> None:
    for path, relative in _filtered_entries(source, skip=skip):
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target, follow_symlinks=False)


def _json_text(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _write_tar(destination: Path, source: Path) -> None:
    """Write and flush the archive, readable by its owner only, whatever the umask."""
    try:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            with tarfile.open(fileobj=handle, mode="w") as archive:
                archive.add(source, arcname=ARCHIVE_ROOT, recursive=True)
            handle.flush()
            os.fsync(handle.fileno())
    except (tarfile.TarError, OSError) as exc:
        raise RuntimeError(f"could not write backup tar: {exc}") from None


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json_text(payload), encoding="utf-8")


def _payload_checksums(payload: Path) -> dict[str, str]:
    """Checksums of every regular payload file except the manifest."""
    checksums: dict[str, str] = {}
    manifest = payload / "versions.json"
    for path in sorted(payload.rglob("*")):
        if not path.is_file() or path.is_symlink() or path == manifest:
            continue
        checksums[path.relative_to(payload).as_posix()] = sha256_file(path)
    return checksums


def _load_data_dir(instance_file: Path) -> Path:
    try:
        return instance_data_dir(instance_file)
    except DataDirError as exc:
        raise RuntimeError(str(exc)) from None


def _instance_identity(instance_file: Path) -> dict[str, str]:
    try:
        instance = load_config(instance_file)
    except ConfigError as exc:
        raise RuntimeError(str(exc)) from None
    offsite = instance.get("offsite") if isinstance(instance, dict) else None
    name = instance.get("name") if isinstance(instance, dict) else None
    remote = offsite.get("instance_remote") if isinstance(offsite, dict) else None
    if not isinstance(name, str) or not isinstance(remote, str):
        raise RuntimeError("instance.yaml has no usable identity")  # noqa: TRY004 - backup refusals share RuntimeError
    return {"name": name, "instance_remote": remote}


def _git_commit(repo_root: Path) -> str | None:
    try:
        result = _proc.run(["git", "rev-parse", "HEAD"], check=True, cwd=repo_root)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _unique_archive_path(path: Path) -> Path:
    suffix = 1
    while True:
        candidate = path if suffix == 1 else _suffixed_path(path, suffix)
        if not candidate.exists():
            return candidate
        suffix += 1


def _suffixed_path(path: Path, suffix: int) -> Path:
    name = path.name
    if name.endswith(".tar"):
        return path.with_name(f"{name.removesuffix('.tar')}-{suffix}.tar")
    return path.with_name(f"{path.stem}-{suffix}{path.suffix}")
