"""Cut and take back a plain `git worktree`, for every workspace this product owns without Orca.

Callers differ in how a git call runs and what a refusal is called, so each passes its own runner:
`git(argv, cwd)` runs `git <argv>` in `cwd`, never through a shell, and returns the completed process
without raising on a nonzero exit.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

#: Runs `git <argv>` with `cwd` as its working directory and returns what git answered.
GitRunner = Callable[[list[str], Path], "subprocess.CompletedProcess[str]"]


def parse_list(listing: str) -> list[dict[str, str]]:
    """One `{attribute: value}` per worktree of a `git worktree list --porcelain [-z]` listing.

    A bare label such as `detached` maps to an empty value.
    """
    rows: list[dict[str, str]] = []
    row: dict[str, str] = {}
    for line in listing.split("\0") if "\0" in listing else listing.splitlines():
        if not line:
            if row:
                rows.append(row)
                row = {}
        else:
            key, _, value = line.partition(" ")
            row[key] = value
    if row:
        rows.append(row)
    return rows


def add(
    git: GitRunner, repo: Path, target: Path, start: str, *, branch: str = ""
) -> subprocess.CompletedProcess[str]:
    """Cut a worktree of `repo` at `start` into `target`: on a new `branch`, or detached without one.

    Uses `-b`, never `-B`: a branch another checkout owns is refused, not moved.
    """
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    placement = ["-b", branch] if branch else ["--detach"]
    return git(["worktree", "add", *placement, str(target), start], Path(repo))


def attach(git: GitRunner, repo: Path, target: Path, branch: str) -> subprocess.CompletedProcess[str]:
    """Check an existing `branch` out into `target`; git refuses one another worktree holds."""
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    return git(["worktree", "add", str(target), branch], Path(repo))


def remove(
    git: GitRunner, repo: Path, target: Path, *, admitted_missing: Callable[[], None] | None = None
) -> bool:
    """Remove an exact registered, clean linked worktree and prove both effects.

    Callers own admission and identity proof. Removal is never forced, a refused directory never
    deleted and no other registration pruned. A worktree whose directory is already gone is finished
    only when `admitted_missing` confirms the owner's durable admission.
    """
    target = Path(target)
    if target.absolute() != target.resolve() or target.resolve() == Path(repo).resolve():
        return False

    def listed() -> bool | None:
        result = git(["worktree", "list", "--porcelain", "-z"], Path(repo))
        if result.returncode:
            return None
        return any(row.get("worktree") == str(target.absolute()) for row in parse_list(result.stdout or ""))

    registered = listed()
    if registered is None:
        return False
    if not target.exists() and not target.is_symlink() and admitted_missing is not None:
        admitted_missing()  # Revalidated here, under the owner's lock.
        if not registered:
            return False
        result = git(["worktree", "remove", str(target)], Path(repo))
        return (
            result.returncode == 0 and not target.exists() and not target.is_symlink() and listed() is False
        )
    if not registered:
        return not target.exists() and not target.is_symlink()
    if not target.is_dir() or target.is_symlink():
        return False
    if not (target / ".git").is_file() or (target / ".git").is_symlink():
        return False
    common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], Path(repo))
    actual = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], target)
    top = git(["rev-parse", "--show-toplevel"], target)
    if (
        common.returncode
        or actual.returncode
        or top.returncode
        or not (common.stdout or "").strip()
        or common.stdout.strip() != actual.stdout.strip()
        or top.stdout.strip() != str(target.absolute())
    ):
        return False
    # Ordinary removal would drop ignored files. They are author work until the caller has removed the
    # generated files it owns.
    dirt = git(["status", "--porcelain=v1", "--ignored", "--untracked-files=all"], target)
    if dirt.returncode or (dirt.stdout or "").strip():
        return False
    result = git(["worktree", "remove", str(target)], Path(repo))
    return result.returncode == 0 and not target.exists() and listed() is False


def head_of(git: GitRunner, workspace: Path) -> str:
    """The commit `workspace` is at, or "" when git will not say."""
    result = git(["rev-parse", "HEAD"], Path(workspace))
    return (result.stdout or "").strip() if result.returncode == 0 else ""
