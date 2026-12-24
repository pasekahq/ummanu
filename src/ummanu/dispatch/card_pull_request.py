"""The pull requests a cancelled or superseded card leaves on GitHub: the gate's own are closed unmerged.

The number the gate recorded for a card proves ownership. The cleanup journal keeps it past the
dispatcher record, so a repeat of the cancel request finds the same pull requests.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ummanu.dispatch import github_ci
from ummanu.dispatch.cleanup_journal import CleanupJournal
from ummanu.dispatch.gate import validation_ci
from ummanu.dispatch.gate_pr import _open_pr_number, _pr_section
from ummanu.dispatch.helpers import _legacy_worker_branch, _tail
from ummanu.dispatch.state import GatePrAuthorship
from ummanu.dispatch.types import HostError

#: The bound of one GitHub command; the operator's cancel waits for at most two of them per pull request.
GITHUB_COMMAND_SECONDS = 20.0


def close_card_pull_requests(
    data_dir: Path,
    task: dict[str, Any],
    runtime: Callable[[], Any] | None,
    *,
    successor: str,
    reason: str,
) -> list[dict[str, Any]]:
    """Close every pull request the gate recorded for the archived card, and account for each one.

    Never raises: the card is already archived, so whatever stays open is named with its reason
    (`state` `not_closed`). The branch is kept.
    """
    branch = _legacy_worker_branch(task["ref"])
    numbers: list[int] = []
    try:
        records = _attempt_records(data_dir, task["ref"])
        if not records:
            return []
        numbers = _recorded_numbers(records)
        if runtime is None:
            raise HostError("no dispatcher runtime to reach GitHub with")
        host = runtime().host
        if not numbers and validation_ci(host, task) != "github":
            return []
        repo = Path(host.catalog.binding(task["project"])["repo"])
        if not numbers:
            unowned = _open_pr_number(host, str(repo), branch)
            why = "the dispatcher has no record of opening it"
            return [] if unowned is None else [_account(unowned, branch, "not_closed", why)]
    except Exception as exc:  # noqa: BLE001 - the cancel is committed; nothing here may fail it
        return [_account(number, branch, "not_closed", str(exc)) for number in numbers or [None]]
    comment = _closing_comment(task["ref"], branch, successor, reason)
    return [_close(host, repo, number, branch, comment) for number in numbers]


def _attempt_records(data_dir: Path, reference: str) -> list[dict[str, Any]]:
    """The retained dispatcher records of the card's attempts that had a workspace."""
    intents = CleanupJournal(data_dir).read()["intents"].values()
    return [
        intent["record"]
        for intent in intents
        if intent["task"].get("ref") == reference and intent["record"].get("workspace")
    ]


def _recorded_numbers(records: list[dict[str, Any]]) -> list[int]:
    owned = (GatePrAuthorship.from_json(record.get("gate_pr_authorship")) for record in records)
    return sorted({entry.number for entry in owned if entry is not None})


def _closing_comment(reference: str, branch: str, successor: str, reason: str) -> str:
    ended = f"superseded by `{successor}`" if successor else "cancelled"
    lead = (
        f"Card `{reference}` was {ended}, so this pull request is closed unmerged. Branch `{branch}` is kept."
    )
    return f"{lead}\n\n{_pr_section(reason)}".rstrip()


def _close(host: Any, repo: Path, number: int, branch: str, comment: str) -> dict[str, Any]:
    try:
        viewed = _gh(host, repo, ["view", str(number), "--json", "state,headRefName,isCrossRepository"])
        pull = json.loads(viewed.stdout)
        if pull["headRefName"] != branch or pull["isCrossRepository"]:
            return _account(number, branch, "not_closed", f"its head is not this repository's `{branch}`")
        if pull["state"] != "OPEN":
            return _account(number, branch, pull["state"].lower(), "")
        _gh(host, repo, ["close", str(number), "--comment", comment])
    except (HostError, ValueError, KeyError, TypeError) as exc:
        return _account(number, branch, "not_closed", str(exc))
    return _account(number, branch, "closed", "")


def _gh(host: Any, repo: Path, args: list[str]) -> Any:
    label = f"cancel pr {args[0]}"
    completed = github_ci._backend_call(
        host, ["gh", "pr", *args], label, cwd=repo, timeout=GITHUB_COMMAND_SECONDS
    )
    if completed.returncode != 0:
        raise HostError(f"{label} failed: {_tail(github_ci._answer(completed))}")
    return completed


def _account(number: int | None, branch: str, state: str, reason: str) -> dict[str, Any]:
    """One pull request's outcome; a null number means GitHub was not asked what the branch has open."""
    account = {"number": number, "branch": branch, "state": state}
    return {**account, "reason": reason} if reason else account
