"""The live root's writer lock and the private instance repository as a commit target.

Contract: docs/RECOVERY.md, sections "Layout" and "Writers". Only the legacy tick commits here
(`state/board`, `state/runs`, and in legacy mode `checkpoint.LEGACY_LIVE_PATHS`); it owns its
pathspecs and never runs `git add -A`. The memory, knowledge and secret writers make no Git call and
take only `state_repo_lock`. The export allowlist (`infra.export_allowlist`), not `.gitignore`,
decides what leaves the host.
"""

from __future__ import annotations

import os
import pwd
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu import _proc
from ummanu._fsutil import file_lock

STATE_LOCK_NAME = "ummanu-state-writer.lock"

FALLBACK_IDENTITY = ("ummanu checkpoint", "ummanu-checkpoint@localhost")

# Disjoint pathspecs, one per committing writer.
BOARD_RUNS_PATHSPEC = ("state/board", "state/runs")
MEMORY_PATHSPEC = ("state/memory",)

# Repository-local controls of the private instance checkout: they must never reach a user's global
# configuration or a project. They lower Git's peak packing memory but do not limit process RSS. The
# last two switch off the implicit `gc --auto` of every commit; `ummanu instance-maintenance` packs the
# repository on its own timer instead.
PACKING_CONTROLS = (
    ("pack.threads", "1"),
    ("pack.windowMemory", "128m"),
    ("pack.deltaCacheSize", "64m"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)

# Git honours these ahead of `-C`, so an inherited `GIT_DIR` would silently redirect an instance write
# into the caller's repository. Every Git child this product starts drops them first.
GIT_SELECTION_VARIABLES = (
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_WORK_TREE",
    "GIT_OBJECT_DIRECTORY",
)

MEMORY_FACTS_RELATIVE = Path("state") / "memory" / "facts"
KNOWLEDGE_RELATIVE = Path("state") / "knowledge"
SECRETS_RELATIVE = Path("secrets")


class StateRepoError(RuntimeError):
    """A git command against the instance repo did not run or did not succeed."""


@dataclass(frozen=True)
class GitChildIdentity:
    """The identity that will execute an instance-repository Git child."""

    uid: int
    gid: int
    name: str | None = None


def git_child_identity(instance_dir: Path) -> GitChildIdentity:
    """The identity that will run Git here: the checkout owner under root, else the current one.

    :func:`run_git` uses the same decision, so a credential handoff never guesses from a caller's uid.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    if os.getuid() == 0:
        try:
            owner = instance_dir.stat()
            if owner.st_uid != 0:
                account = pwd.getpwuid(owner.st_uid)
                return GitChildIdentity(owner.st_uid, owner.st_gid, account.pw_name)
        except (KeyError, OSError) as exc:
            raise StateRepoError(f"could not select instance runtime user: {exc}") from None
    return GitChildIdentity(os.geteuid(), os.getegid())


def memory_facts_dir(instance_dir: Path) -> Path:
    return Path(instance_dir).expanduser().resolve() / MEMORY_FACTS_RELATIVE


def knowledge_dir(instance_dir: Path) -> Path:
    return Path(instance_dir).expanduser().resolve() / KNOWLEDGE_RELATIVE


def secrets_dir(instance_dir: Path) -> Path:
    return Path(instance_dir).expanduser().resolve() / SECRETS_RELATIVE


@contextmanager
def state_repo_lock(instance_dir: Path) -> Iterator[None]:
    """Hold the live root for one writer at a time.

    The lock lives in the git dir when there is one, so it never shows up as an untracked file.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    lock_path = _lock_path(instance_dir)
    with file_lock(lock_path):
        _make_repo_user_owned(lock_path, instance_dir)
        yield


def _lock_path(instance_dir: Path) -> Path:
    git_dir = instance_dir / ".git"
    if git_dir.is_dir():
        return git_dir / STATE_LOCK_NAME
    # Not a main checkout: keep the lock beside the tree.
    return instance_dir / f".{STATE_LOCK_NAME}"


def commit_identity(instance_dir: Path) -> list[str]:
    """Fall back to a writer identity only when the repo declares none."""
    for key in ("user.name", "user.email"):
        try:
            configured = git(instance_dir, ["config", "--get", key], label="inspect commit identity")
        except StateRepoError:
            configured = ""
        if not configured.strip():
            name, email = FALLBACK_IDENTITY
            return ["-c", f"user.name={name}", "-c", f"user.email={email}"]
    return []


def git_command(instance_dir: Path, args: list[str]) -> list[str]:
    """The only Git invocation shape allowed for an instance repository.

    Git reads repository configuration before it runs any subcommand, so a root caller must cross to the
    checkout's owner before every operation, read-only probes included.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    return [
        "git",
        "-c",
        f"safe.directory={instance_dir}",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
        str(instance_dir),
        *args,
    ]


def git_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment every Git child of this product starts with, a clone included.

    No credential prompt and no interactive SSH, so an operation cannot hang on an unwatched terminal; no
    `GIT_DIR` or sibling, which Git would read ahead of the path the caller asked for.
    """
    env = dict(os.environ if base is None else base)
    for name in GIT_SELECTION_VARIABLES:
        env.pop(name, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def run_git(
    instance_dir: Path,
    args: list[str],
    *,
    label: str,
    timeout: float = 120,
    extra_env: dict[str, str] | None = None,
    input: str | None = None,
    child: GitChildIdentity | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one instance-repository Git command through its privilege boundary.

    Unlike :func:`git` it returns non-zero results, for callers that tell a false predicate from a failure.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    env = git_env()
    if extra_env:
        env.update(extra_env)
    command = _crossed_git_command(instance_dir, args, env, extra_env=extra_env, child=child, label=label)
    try:
        # Its own process group: a timeout must take Git's remote helper (`git-remote-https`) down
        # with Git, because the production tick's unit does not kill what it leaves behind.
        return _proc.run_isolated(command, input=input, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateRepoError(f"{label} failed: {exc}") from None


def run_git_bytes(
    instance_dir: Path,
    args: list[str],
    *,
    label: str,
    timeout: float = 120,
    input: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """:func:`run_git` for a local read whose output is object bytes, never for a remote operation.

    The text runner decodes and normalises line ends, which would change the bytes a digest covers.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    env = git_env()
    command = _crossed_git_command(instance_dir, args, env, extra_env=None, child=None, label=label)
    try:
        return subprocess.run(
            command,
            input=input,
            capture_output=True,
            timeout=timeout,
            env=env,
            start_new_session=True,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateRepoError(f"{label} failed: {exc}") from None


def _crossed_git_command(
    instance_dir: Path,
    args: list[str],
    env: dict[str, str],
    *,
    extra_env: dict[str, str] | None,
    child: GitChildIdentity | None,
    label: str,
) -> list[str]:
    """The Git command line for `instance_dir`, crossed to its owner when this process is root."""
    command = git_command(instance_dir, args)
    # Git reads repository configuration (fsmonitor included) before a command, so a root Git process
    # would execute what the runtime user controls. Crossing once before Git starts replaces
    # suppressing every executable Git feature.
    # `getuid` tests the real privilege: a caller that only overrides its effective identity must not
    # make an unprivileged process attempt `runuser`.
    if os.getuid() == 0:
        try:
            child = child or git_child_identity(instance_dir)
            if child.uid != 0:
                # PAM decides what survives `runuser`, so the whole policy is restated as arguments:
                # neither a credential prompt nor an inherited repository selection can come back.
                command = [
                    "runuser",
                    "--user",
                    child.name or pwd.getpwuid(child.uid).pw_name,
                    "--",
                    "env",
                    *[argument for name in GIT_SELECTION_VARIABLES for argument in ("--unset", name)],
                    f"GIT_TERMINAL_PROMPT={env['GIT_TERMINAL_PROMPT']}",
                    f"GIT_SSH_COMMAND={env['GIT_SSH_COMMAND']}",
                    # `extra_env` is the seam for non-secret per-command context, such as the managed
                    # credential helper's instance location.
                    *[f"{name}={value}" for name, value in sorted((extra_env or {}).items())],
                    *command,
                ]
        except (KeyError, OSError) as exc:
            raise StateRepoError(f"{label} failed: could not select instance runtime user: {exc}") from None
    return command


def run_as_git_child(
    instance_dir: Path,
    argv: list[str],
    *,
    label: str,
    timeout: float = 120,
    extra_env: dict[str, str] | None = None,
    child: GitChildIdentity | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a non-Git command under the identity selected for instance Git.

    A credential readiness probe must not inspect a runtime-user-owned key as root and then speak for the
    eventual Git child. Same crossing and environment as :func:`run_git`, without repository Git config.
    """
    instance_dir = Path(instance_dir).expanduser().resolve()
    resolved = child or git_child_identity(instance_dir)
    env = git_env()
    if extra_env:
        env.update(extra_env)
    command = list(argv)
    if os.getuid() == 0 and resolved.uid != 0:
        command = [
            "runuser",
            "--user",
            resolved.name or pwd.getpwuid(resolved.uid).pw_name,
            "--",
            "env",
            *[argument for name in GIT_SELECTION_VARIABLES for argument in ("--unset", name)],
            f"GIT_TERMINAL_PROMPT={env['GIT_TERMINAL_PROMPT']}",
            f"GIT_SSH_COMMAND={env['GIT_SSH_COMMAND']}",
            *[f"{name}={value}" for name, value in sorted((extra_env or {}).items())],
            *command,
        ]
    try:
        return _proc.run_isolated(command, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateRepoError(f"{label} failed: {exc}") from None


def git_failure_detail(
    result: subprocess.CompletedProcess[Any], *, fallback: str = "git error", stdout: bool = True
) -> str:
    """The last line Git printed on stderr (else stdout), which every Git failure message quotes."""
    output = result.stderr or (result.stdout if stdout else None) or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    detail = output.strip().splitlines()
    return detail[-1] if detail else fallback


def run_git_checked(
    instance_dir: Path,
    args: list[str],
    *,
    label: str,
    error: type[Exception] = StateRepoError,
    timeout: float = 120,
    input: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """:func:`run_git` for a command that must succeed, failing as the caller's own `error` class.

    A non-zero exit raises ``error("<label> failed: <Git's last line>")``; a runner failure keeps its text.
    """
    try:
        result = run_git(instance_dir, args, label=label, timeout=timeout, extra_env=extra_env, input=input)
    except StateRepoError as exc:
        if error is StateRepoError:
            raise
        raise error(str(exc)) from None
    if result.returncode != 0:
        raise error(f"{label} failed: {git_failure_detail(result)}")
    return result


def git(
    instance_dir: Path,
    args: list[str],
    *,
    label: str,
    timeout: float = 120,
    error: type[Exception] = StateRepoError,
    input: str | None = None,
) -> str:
    """Run a required instance-repository Git command and return its stdout."""
    return run_git_checked(instance_dir, args, label=label, error=error, timeout=timeout, input=input).stdout


def read_blobs(
    instance_dir: Path,
    oids: list[str],
    *,
    git_args: list[str],
    error: type[Exception] = StateRepoError,
    label: str = "snapshot blobs",
) -> dict[str, bytes]:
    """The bytes of each blob, read in one `cat-file --batch`.

    `git_args` precede `cat-file` (``--git-dir <repo>`` for a bare repository). Truncated output is refused
    as ``error``, never an index error or a short blob.
    """
    try:
        result = run_git_bytes(
            instance_dir,
            [*git_args, "cat-file", "--batch"],
            label=label,
            input="".join(f"{oid}\n" for oid in oids).encode(),
        )
    except StateRepoError as exc:
        if error is StateRepoError:
            raise
        raise error(str(exc)) from None
    if result.returncode != 0:
        raise error(f"{label} failed: {git_failure_detail(result, stdout=False)}")
    payload, offset = result.stdout, 0
    blobs: dict[str, bytes] = {}
    for oid in oids:
        end = payload.find(b"\n", offset)
        header = payload[offset:end].decode("ascii", "replace").split() if end >= 0 else []
        if len(header) != 3 or header[1] != "blob" or not header[2].isdigit():
            raise error(f"{label} failed: {oid} is not a blob")
        size = int(header[2])
        if end + 1 + size > len(payload):
            raise error(f"{label} failed: {oid} is truncated")
        blobs[oid] = payload[end + 1 : end + 1 + size]
        offset = end + 1 + size + 1
    return blobs


def _make_repo_user_owned(path: Path, instance_dir: Path) -> None:
    """Hand root-created lifecycle files back before the runtime user invokes Git."""
    if os.getuid() != 0:
        return
    try:
        repo_owner = instance_dir.stat()
        if repo_owner.st_uid != 0:
            os.chown(path, repo_owner.st_uid, repo_owner.st_gid)
    except OSError as exc:
        raise StateRepoError(f"prepare instance lifecycle file failed: {exc}") from None


def require_repo(instance_dir: Path) -> Path:
    instance_dir = Path(instance_dir).expanduser().resolve()
    if not (instance_dir / ".git").exists():
        raise StateRepoError(f"instance repo is not a git repository: {instance_dir}")
    return instance_dir


def packing_controls(instance_dir: Path) -> dict[str, str | None]:
    """Read the instance checkout's packing controls, explicitly `--local`.

    Global and registered-project configuration stay out of lifecycle and doctor paths.
    """
    instance = require_repo(instance_dir)
    values: dict[str, str | None] = {}
    for key, _ in PACKING_CONTROLS:
        result = run_git(instance, ["config", "--local", "--get-all", key], label=f"inspect {key}")
        if result.returncode not in {0, 1}:
            raise StateRepoError(f"inspect {key} failed: {git_failure_detail(result)}")
        values[key] = result.stdout.strip() if result.returncode == 0 else None
    return values


def configure_packing_controls(instance_dir: Path, *, dry_run: bool = False) -> tuple[str, ...]:
    """Idempotently set the supported local instance packing controls and return the drifted keys."""
    instance = require_repo(instance_dir)
    current = packing_controls(instance)
    drifted = tuple(key for key, expected in PACKING_CONTROLS if current.get(key) != expected)
    if not drifted or dry_run:
        return drifted
    with state_repo_lock(instance):
        # Re-read under the writer lock, so concurrent lifecycle runs converge instead of undoing
        # each other.
        current = packing_controls(instance)
        drifted = tuple(key for key, expected in PACKING_CONTROLS if current.get(key) != expected)
        for key, expected in PACKING_CONTROLS:
            if key in drifted:
                git(instance, ["config", "--local", "--replace-all", key, expected], label=f"set {key}")
    return drifted


def head(instance_dir: Path) -> str | None:
    try:
        return git(instance_dir, ["rev-parse", "--verify", "HEAD"], label="inspect head").strip()
    except StateRepoError:
        return None


def status(instance_dir: Path, pathspec: tuple[str, ...]) -> str:
    return git(
        instance_dir,
        ["status", "--porcelain", "--untracked-files=all", "--", *pathspec],
        label="inspect state status",
    ).strip()


def commit(instance_dir: Path, pathspec: tuple[str, ...], message: str) -> str | None:
    """Stage and commit one writer's pathspec. Returns the new HEAD, or None when nothing changed.

    The caller decides whether None is normal (an unchanged tick) or a fault.
    """
    git(instance_dir, ["add", "--", *pathspec], label="stage state")
    if not status(instance_dir, pathspec):
        return None
    git(
        instance_dir,
        [*commit_identity(instance_dir), "commit", "--quiet", "--message", message, "--", *pathspec],
        label="commit state",
    )
    return head(instance_dir)
