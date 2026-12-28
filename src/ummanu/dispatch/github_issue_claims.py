"""Show on GitHub that an open sprint works on an Issue's linked GitHub issue.

An open sprint assigns the issue to the account `gh` is authenticated as and posts one claim comment; a
sprint closed without a Done card closing the Issue undoes the assignment and posts one release comment.
A stopped sprint keeps its claims, and an issue that a sprint not yet closed also claims is not released:
the closed sprint's entry goes once the other claim holds the assignee. A hidden marker naming the sprint
keeps each comment single.
"""

from __future__ import annotations

from typing import Any

from ummanu.board.models import CardState, EntityKind, GitHubIssueLink
from ummanu.board.tick_snapshot import select_sprints
from ummanu.dispatch import github_ci
from ummanu.dispatch.helpers import _tail
from ummanu.dispatch.types import HostError

#: The production-state key, `{sprint ref: {issue ref: entry}}`. An entry holds the link and its settled
#: actions, or `outside`: the opted-in projects whose repositories the link is not in.
CLAIMS_KEY = "github_issue_claims"
STEP = "github-issue-claims"
CLAIM_TEXT = "In progress in sprint {sprint} (agent factory); please pick another issue."
RELEASE_TEXT = "Released: sprint {sprint} closed without a fix; this issue is free again."
CLAIM_ACTIONS = (("assigned", "--add-assignee"), ("claim_comment", "claim"))
RELEASE_ACTIONS = (("unassigned", "--remove-assignee"), ("release_comment", "release"))


def reconcile_github_issue_claims(runtime: Any, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Claim the GitHub issues of open sprints and release those of sprints closed without their fix.

    Claims run first, so a release sees every claim of this tick. One Issue's failure is a degraded
    outcome and leaves its action for a later tick.
    """
    try:
        sprints = select_sprints(runtime.sprints, statuses={"open", "closed"})
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        return [_degraded("", "", exc)]
    held: dict[str, dict[str, dict[str, Any]]] = dict(payload.get(CLAIMS_KEY) or {})
    repositories: dict[str, str] = {}
    outcomes: list[dict[str, Any]] = []
    closed = {str(sprint["ref"]) for sprint in sprints if sprint["status"] == "closed"}
    for sprint in sorted(sprints, key=lambda sprint: sprint["status"] == "closed"):
        ref = str(sprint["ref"])
        try:
            if ref not in closed:
                outcomes += _claim(runtime, sprint, held, repositories)
            elif ref in held:
                outcomes += _release(runtime, ref, held, closed)
        except Exception as exc:  # noqa: BLE001 - one sprint's failure never hides another's claims
            outcomes.append(_degraded(ref, "", exc))
    payload[CLAIMS_KEY] = held
    return outcomes


def _claim(
    runtime: Any,
    sprint: dict[str, Any],
    held: dict[str, dict[str, dict[str, Any]]],
    repositories: dict[str, str],
) -> list[dict[str, Any]]:
    ref = str(sprint["ref"])
    opted = sorted(
        project
        for project in sprint.get("reservations") or []
        if runtime.catalog.github_issue_claims(project)
    )
    if not opted:
        return []
    entries = held.setdefault(ref, {})
    outcomes = []
    for issue_ref in sprint.get("issues") or []:
        try:
            outcome = _claim_issue(runtime, ref, issue_ref, opted, entries, repositories)
        except Exception as exc:  # noqa: BLE001 - one Issue's failure never hides another's claim
            outcome = _degraded(ref, issue_ref, exc)
        if outcome is not None:
            outcomes.append(outcome)
    if not entries:
        del held[ref]
    return outcomes


def _claim_issue(
    runtime: Any,
    ref: str,
    issue_ref: str,
    opted: list[str],
    entries: dict[str, dict[str, Any]],
    repositories: dict[str, str],
) -> dict[str, Any] | None:
    reader = runtime.host.issue_reader
    if reader is None:
        raise HostError("the dispatcher host has no Issue reader")
    link = reader.read(EntityKind.ISSUE, issue_ref).github_issue
    if link is None:
        return None
    entry = entries.get(issue_ref)
    settled = entry is not None and (
        entry.get("outside") == opted or all(entry.get(name) for name, _ in CLAIM_ACTIONS)
    )
    if settled and entry["link"] == str(link):
        return None
    if entry is None or entry["link"] != str(link) or "outside" in entry:
        if not _in_scope(runtime, link, opted, repositories):
            entries[issue_ref] = {"link": str(link), "outside": opted}
            return None
        entry = entries[issue_ref] = {"link": str(link)}
    _settle(runtime.host, ref, link, entry, CLAIM_ACTIONS, CLAIM_TEXT)
    return {"status": "ok", "step": STEP, "sprint": ref, "issue": issue_ref, "action": "claimed"}


def _release(
    runtime: Any, ref: str, held: dict[str, dict[str, dict[str, Any]]], closed: set[str]
) -> list[dict[str, Any]]:
    entries = held[ref]
    # The link of each claim of a sprint not yet closed, and whether that claim holds the assignee yet.
    kept: dict[str, bool] = {}
    for other, claims in held.items():
        for entry in claims.values():
            if other not in closed and "outside" not in entry:
                kept[entry["link"]] = kept.get(entry["link"], False) or bool(entry.get("assigned"))
    claimed = [issue_ref for issue_ref, entry in entries.items() if entry.get("assigned")]
    fixed = _fixed_issues(runtime, ref) if claimed else set()
    outcomes: list[dict[str, Any]] = []
    for issue_ref in list(entries):
        entry = entries[issue_ref]
        if issue_ref not in claimed or issue_ref in fixed or kept.get(entry["link"]):
            del entries[issue_ref]
            continue
        if entry["link"] in kept:
            continue
        try:
            _settle(
                runtime.host, ref, GitHubIssueLink.parse(entry["link"]), entry, RELEASE_ACTIONS, RELEASE_TEXT
            )
        except Exception as exc:  # noqa: BLE001 - one Issue's failure never hides another's release
            outcomes.append(_degraded(ref, issue_ref, exc))
            continue
        del entries[issue_ref]
        outcomes.append(
            {"status": "ok", "step": STEP, "sprint": ref, "issue": issue_ref, "action": "released"}
        )
    if not entries:
        del held[ref]
    return outcomes


def _fixed_issues(runtime: Any, ref: str) -> set[str]:
    """The Issues a Done card of the sprint closes, archived cards included."""
    cards = runtime.reader.list(sprint=ref, states={CardState.DONE}, include_archived=True)
    return {str(issue) for card in cards for issue in card.get("closes_issues") or []}


def _in_scope(runtime: Any, link: GitHubIssueLink, opted: list[str], repositories: dict[str, str]) -> bool:
    """Whether the link's repository is the GitHub repository of one of the opted-in projects."""
    for project in opted:
        if project not in repositories:
            checkout = runtime.catalog.binding(project)["repo"]
            repositories[project] = github_ci.name_with_owner(runtime.host, checkout)
        if repositories[project].lower() == link.repository.lower():
            return True
    return False


def _settle(
    host: Any,
    ref: str,
    link: GitHubIssueLink,
    entry: dict[str, Any],
    actions: tuple[tuple[str, str], tuple[str, str]],
    text: str,
) -> None:
    """Run one action's assignee edit, then its marked comment; each is recorded once it succeeded."""
    (edited, assignee), (commented, kind) = actions
    if not entry.get(edited):
        _gh(
            host,
            ["gh", "issue", "edit", str(link.number), "--repo", link.repository, assignee, "@me"],
            "issue edit",
        )
        entry[edited] = True
    if not entry.get(commented):
        marker = f"<!-- ummanu-issue-{kind} {ref} -->"
        comments = f"repos/{link.repository}/issues/{link.number}/comments"
        listed = _gh(host, ["gh", "api", "--paginate", comments, "--jq", ".[].body"], "issue comments")
        if marker not in listed:
            body = f"{text.format(sprint=ref)}\n\n{marker}"
            _gh(
                host,
                ["gh", "issue", "comment", str(link.number), "--repo", link.repository, "--body", body],
                "issue comment",
            )
        entry[commented] = True


def _gh(host: Any, args: list[str], label: str) -> str:
    """The output of a `gh` call; a refusal is a HostError carrying its answer."""
    completed = github_ci.backend_call(host, args, f"{STEP} {label}")
    if completed.returncode != 0:
        raise HostError(f"{STEP} {label} refused: {_tail(github_ci.answer(completed)) or '(no output)'}")
    return completed.stdout or ""


def _degraded(ref: str, issue_ref: str, exc: Exception) -> dict[str, Any]:
    return {
        "status": "degraded",
        "step": STEP,
        "sprint": ref,
        "issue": issue_ref,
        "reason": f"{type(exc).__name__}: {exc}",
    }
