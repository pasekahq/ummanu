"""Publication of the candidate branch under a lease, and ownership of its pull request's text.

Publication and authorship records are committed through the host, so a later tick reuses only recorded
ownership.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path

from ummanu.board.models import GitHubIssueLink
from ummanu.candidate_history import without_ai_attribution
from ummanu.dispatch import github_ci
from ummanu.dispatch.gate_receipt import is_exact_sha
from ummanu.dispatch.gate_types import PR_BODY_SECTION_CHARS, GateResult, _fingerprint
from ummanu.dispatch.helpers import _last_marker_body, _tail, safe_one_line, scrub_host_output
from ummanu.dispatch.state import GatePrAuthorship, GatePublishedRef
from ummanu.dispatch.types import GateTransportError, HostError
from ummanu.runtime import git_hooks

# Board references and host paths mean nothing outside this installation and can name its users.
_INTERNAL_REF_RE = re.compile(r"\b(?:issue|sprint|task|research):[A-Za-z0-9][\w.-]*")
_HOST_PATH_RE = re.compile(r"(?<![\w.])/(?:home|tmp|var|srv|opt|root|run|mnt|etc)/\S*")

# A sentence made only of closing references to issues of the pull request's own repository.
_CLOSE_REF = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+#\d+"
_CLOSING_SENTENCE_RE = re.compile(rf"(?=[CFR])(?i:{_CLOSE_REF}(?:(?:,|\s)\s*(?:and\s+)?{_CLOSE_REF})*)[.!]?")
_QUOTED_RE = re.compile(r"`[^`]*`|\"[^\"]*\"|“[^”]*”|«[^»]*»")


# A push refused because the branch is not where it was expected: `stale info` under a lease, the other two
# without one. Any other refusal (protected branch, pre-receive hook, permission) says nothing about where
# the branch points and stays a HostError.
_LEASE_REFUSED_RE = re.compile(
    r"(?im)^\s*!\s*\[(?:remote )?rejected\][^\n]*\((?:stale info|fetch first|non-fast-forward)\)\s*$"
)


def _published_ref_entry(record, branch: str) -> GatePublishedRef | None:
    """What the dispatcher last published to `branch`, or None when it published nothing there."""
    entry = getattr(record, "gate_published_ref", None)
    published = getattr(entry, "published_ref", None)
    if published is None:
        published = GatePublishedRef.from_json(entry)
    if published is None or published.branch != branch:
        return None
    return published


def _remember_published_ref(host, record, branch: str, sha: str) -> None:
    """Record the object id this gate just put on the remote branch, before another tick pushes.

    The next push is leased against this record, not against a fresh remote read: a read taken at push time
    would authorise the foreign push the lease exists to refuse.
    """
    entry = GatePublishedRef(branch=branch, sha=sha)
    commit = getattr(host, "commit_gate_published_ref", None)
    if callable(commit):
        commit(record, entry)
    else:
        # Focused gate hosts own no state file but need the same tick-to-tick identity.
        record.gate_published_ref = entry.to_json()


def _remote_branch_sha(host, workspace: str, branch: str, project: str) -> str:
    """The object id of `origin/<branch>`, or "" when the remote has no such ref."""
    listing = github_ci.backend_call(
        host,
        ["git", "-C", workspace, "ls-remote", "origin", f"refs/heads/{branch}"],
        "gate remote branch sha",
        project=project,
    )
    if listing.returncode != 0:
        raise HostError(f"gate could not read the remote branch: {_tail(github_ci.answer(listing))}")
    first = (listing.stdout or "").strip().splitlines()
    sha = first[0].split()[0].strip() if first and first[0].split() else ""
    return sha if is_exact_sha(sha) else ""


def _contained_in_candidate(host, workspace: str, sha: str, head: str) -> bool:
    """Whether `sha` is reachable from the candidate head, so publishing over it loses nothing.

    An unreadable answer is not containment.
    """
    if not is_exact_sha(sha) or not is_exact_sha(head):
        return False
    contained = host.run_capture(
        ["git", "-C", workspace, "merge-base", "--is-ancestor", sha, head],
        "gate remote branch containment",
    )
    return contained.returncode == 0


def _push_leased(host, workspace: str, branch: str, sha: str, expected: str, project: str):
    """Push the candidate `sha` under a lease on `expected`; the empty string means "must not exist".

    The commit is pushed, not the local branch: the checks are asked for HEAD, and a worker may have
    committed on another branch.
    Only this push opts out of the host pre-push hook: the lease is its fence against foreign writes.
    """
    return github_ci.backend_call(
        host,
        [
            "git",
            "-C",
            workspace,
            "push",
            f"--force-with-lease=refs/heads/{branch}:{expected}",
            "origin",
            f"{sha}:refs/heads/{branch}",
        ],
        "gate publish branch",
        project=project,
        extra_env={git_hooks.REWRITE_OPT_OUT_ENV: "1"},
    )


def _publish_branch(host, record, workspace: str, branch: str, sha: str, project: str) -> GateResult | None:
    """Publish the candidate branch under a lease on the object id last recorded for it.

    Without a record, the remote's id is leased only when HEAD contains it or an attempt of this card
    published it. With one, a moved remote that HEAD contains is re-leased once. Any other movement is a
    red verdict: another writer is never overwritten.
    """
    if not is_exact_sha(sha):
        # An empty source in the refspec would delete the remote branch.
        raise HostError(f"gate has no exact candidate commit to publish on {branch!r}")
    published = _published_ref_entry(record, branch)
    expected = published.sha if published is not None else ""
    leased = bool(expected)
    if not leased:
        expected = _remote_branch_sha(host, workspace, branch, project)
        if (
            expected
            and not _contained_in_candidate(host, workspace, expected, sha)
            and expected not in host.published_shas(branch)
        ):
            return _publication_unowned(branch, sha, expected)
    push = _push_leased(host, workspace, branch, sha, expected, project)
    if push.returncode != 0:
        text = _tail(github_ci.answer(push))
        if not _LEASE_REFUSED_RE.search(text):
            raise HostError(f"gate publish branch failed: {text}")
        observed = _remote_branch_sha(host, workspace, branch, project)
        if leased and _contained_in_candidate(host, workspace, observed, sha):
            push = _push_leased(host, workspace, branch, sha, observed, project)
            text = _tail(github_ci.answer(push))
        if push.returncode != 0:
            if not _LEASE_REFUSED_RE.search(text):
                raise HostError(f"gate publish branch failed: {text}")
            return _publication_refused(branch, sha, expected, observed)
    _remember_published_ref(host, record, branch, sha)
    return None


def _publication_refused(branch: str, sha: str, expected: str, observed: str) -> GateResult:
    """The red verdict for a remote branch that moved: a publication refusal, not a failed build."""
    return GateResult(
        "red",
        f"branch `{branch}` was not published: `origin/{branch}` is at "
        f"`{(observed or '(absent)')[:12]}`, not the `{(expected or '(absent)')[:12]}` this "
        "dispatcher last published — someone else pushed to the card branch, so the candidate "
        f"`{sha[:12]}` was not written over it",
        f"expected origin/{branch} = {expected or '(absent)'}\n"
        f"observed origin/{branch} = {observed or '(absent)'}\n"
        f"candidate HEAD = {sha or '(unavailable)'}",
        fingerprint=_fingerprint("publish-lease", branch, expected, observed),
        failure_class="publication",
        failure_reason="remote-branch-moved",
    )


def _publication_unowned(branch: str, sha: str, observed: str) -> GateResult:
    """The red verdict without a lease: no attempt of this card published `observed`."""
    return GateResult(
        "red",
        f"branch `{branch}` was not published: `origin/{branch}` is at `{observed[:12]}`, which this "
        "dispatcher has no record of publishing and the candidate does not contain, so the candidate "
        f"`{sha[:12]}` was not written over it; merge that commit into the candidate to publish it",
        f"observed origin/{branch} = {observed}\ncandidate HEAD = {sha or '(unavailable)'}",
        fingerprint=_fingerprint("publish-lease", branch, "", observed),
        failure_class="publication",
        failure_reason="remote-branch-moved",
    )


def _pr_title(task: dict, branch: str) -> str:
    """`<ref>: <card title>`, the line `main`'s history shows."""
    ref = safe_one_line(task.get("ref") or "", limit=80) or branch
    title = safe_one_line(task.get("title") or "", limit=180)
    # GitHub refuses a title longer than 256 characters.
    return (f"{ref}: {title}" if title else ref)[:240].rstrip()


class _PrTextError(Exception):
    """GitHub did not serve or accept a pull request text, or gave no answer."""


def _pr_paragraph(text: object) -> str:
    """The first prose paragraph of a board text, scrubbed of secrets, board refs and host paths."""
    cleaned = scrub_host_output(str(text or "")).replace("\r\n", "\n")
    cleaned = _HOST_PATH_RE.sub("<path>", _INTERNAL_REF_RE.sub("(internal ref)", cleaned))
    return next(
        (
            block.strip()
            for block in re.split(r"\n\s*\n", cleaned)
            if block.strip() and not block.lstrip().startswith(("#", "```", "<!--"))
        ),
        "",
    )


def _pr_cut(paragraph: str) -> str:
    """The paragraph within the section limit, cut between words so an issue number is never cut short."""
    if len(paragraph) <= PR_BODY_SECTION_CHARS:
        return paragraph
    kept = paragraph[:PR_BODY_SECTION_CHARS]
    if not paragraph[PR_BODY_SECTION_CHARS].isspace():
        kept = re.sub(r"\s\S*\Z", "", kept)
    return kept.rstrip()


def _pr_section(text: object) -> str:
    """The first prose paragraph of a board text, scrubbed and bounded."""
    paragraph = _pr_paragraph(text)
    kept = _pr_cut(paragraph)
    return kept if kept == paragraph else kept + "\n\n… (truncated; the full text is on the card)"


def _closing_numbers(paragraph: str) -> list[int]:
    """Issue numbers a paragraph closes in sentences of their own; quotes and other prose never count."""
    sentences = re.split(r"(?<=[.!?])\s+", _QUOTED_RE.sub("(quoted)", paragraph))
    closing = [sentence for sentence in sentences if _CLOSING_SENTENCE_RE.fullmatch(sentence)]
    return [int(number) for sentence in closing for number in re.findall(r"#(\d+)", sentence)]


def _cut_fixes_lines(report: object) -> list[str]:
    """`Fixes #N` for each issue the report's first paragraph closes only past the section limit."""
    paragraph = _pr_paragraph(report)
    kept = _closing_numbers(_pr_cut(paragraph))
    return [f"Fixes #{number}" for number in _closing_numbers(paragraph) if number not in kept]


def _pr_digest(title: str, body: str) -> str:
    """Digest a PR title and body exactly: canonicalizing either would hide a human edit."""
    payload = f"{title}\n\n{body}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fixes_lines(closes: Sequence[GitHubIssueLink], repository: str) -> list[str]:
    """One `Fixes` line per distinct GitHub issue, by repository and number; `#N` in `repository`."""
    if closes and not repository:
        raise ValueError("a Fixes line needs the pull request's owner/repo")
    distinct = {(link.repository.lower(), link.number): link for link in closes}
    return [
        f"Fixes #{link.number}" if link.repository.lower() == repository.lower() else f"Fixes {link}"
        for _key, link in sorted(distinct.items())
    ]


def _pr_body(
    task: dict,
    branch: str,
    sha: str,
    required: list[str],
    closes: Sequence[GitHubIssueLink] = (),
    repository: str = "",
) -> str:
    """The PR description: What, Why, How verified, the `Fixes` lines, then the card ref.

    Deterministic, so `_refresh_pr` can detect a no-op. Authorship lives in `record.gate_pr_authorship`,
    never in the text.
    """
    ref = safe_one_line(task.get("ref") or "", limit=80) or branch
    card_title = _pr_section(safe_one_line(task.get("title") or "", limit=180))
    report = _last_marker_body(task, "report:done")
    what = _pr_section(report) or card_title or ref
    why = _pr_section(task.get("description")) or card_title or "(the card carries no statement)"
    checks = (
        ", ".join(f"`{safe_one_line(name, limit=120)}`" for name in required)
        or "every check of the `pull_request` workflow"
    )
    verified = f"CI runs {checks} on `{sha[:12]}`; the merge waits for them to pass."
    fixes = list(dict.fromkeys([*_fixes_lines(closes, repository), *_cut_fixes_lines(report)]))
    return "\n".join(
        [
            "## What",
            "",
            what,
            "",
            "## Why",
            "",
            why,
            "",
            "## How verified",
            "",
            verified,
            "",
            *([*fixes, ""] if fixes else []),
            f"Card: `{ref}`",
        ]
    )


def _pr_authorship(record) -> GatePrAuthorship | None:
    """The durable record of the last pull request text the gate wrote for this card."""
    entry = getattr(record, "gate_pr_authorship", None)
    authorship = getattr(entry, "authorship", None)
    return authorship if authorship is not None else GatePrAuthorship.from_json(entry)


def _remember_pr(host, workspace: str, record, number: int, title: str, body: str) -> None:
    """Persist ownership of a PR text the gate just wrote.

    `digest` hashes GitHub's read-back, `sent` what the gate sent. A failed read-back raises and claims
    nothing.
    """
    try:
        stored = _pr_view(host, workspace, number)
    except _PrTextError as exc:
        raise _PrTextError(
            f"{exc}; the gate cannot prove it wrote this text and will not rewrite it"
        ) from None
    host.commit_gate_pr_authorship(
        record,
        GatePrAuthorship(
            number=int(number),
            digest=_pr_digest(str(stored.get("title") or ""), str(stored.get("body") or "")),
            sent=_pr_digest(title, body),
        ),
    )


def _gate_owns_pr(record, number: int, title: str, body: str) -> bool:
    """Whether the gate may replace this PR's title and body: they still match its record of this PR.

    Anything else is human prose and stays untouched.
    """
    entry = _pr_authorship(record)
    if entry is None or entry.number != int(number):
        return False
    return entry.digest == _pr_digest(title, body)


def _pr_view(host, workspace: str, number: int) -> dict:
    """Title and body of PR `number`; an unreadable text raises, so the gate leaves it alone."""
    completed = _pr_text_call(
        host, workspace, ["gh", "pr", "view", str(number), "--json", "title,body"], "gate pr view"
    )
    try:
        data = json.loads((completed.stdout or "").strip() or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise _PrTextError("gate pr view returned invalid JSON")
    return data


def _pr_text_call(host, workspace: str, args: list[str], label: str):
    try:
        completed = github_ci.backend_call(host, args, label, cwd=Path(workspace))
    except GateTransportError as exc:
        raise _PrTextError(str(exc)) from None
    if completed.returncode != 0:
        raise _PrTextError(f"{label} failed: {_tail(github_ci.answer(completed))}")
    return completed


def _refresh_pr(host, workspace: str, record, number: int, title: str, body: str) -> None:
    """Bring an open PR's title and body up to date when the gate owns them.

    The sent digest avoids repeating an update. In a PR the gate does not own only AI attribution lines
    change: they are removed. A failed read or edit raises and leaves the record, so the next tick retries.
    """
    entry = _pr_authorship(record)
    if entry is not None and entry.number == int(number) and _pr_digest(title, body) == entry.sent:
        return
    current = _pr_view(host, workspace, number)
    current_body = str(current.get("body") or "")
    if not _gate_owns_pr(record, number, str(current.get("title") or ""), current_body):
        cleaned = without_ai_attribution(current_body)
        if cleaned != current_body:
            _edit_pr(host, workspace, number, {"body": cleaned})
        return
    _edit_pr(host, workspace, number, {"title": title, "body": body})
    _remember_pr(host, workspace, record, number, title, body)


def _edit_pr(host, workspace: str, number: int, fields: dict[str, str]) -> None:
    _pr_text_call(host, workspace, _patch_command(number, fields), "gate pr edit")


def _patch_command(number: int, fields: dict[str, str]) -> list[str]:
    """Write PR fields over REST: `gh pr edit` of the supported gh 2.45.0 queries the removed projectCards and fails."""
    sent = [arg for name, value in fields.items() for arg in ("-f", f"{name}={value}")]
    return ["gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{number}", "--method", "PATCH", *sent]


def _ensure_pr(
    host,
    workspace: str,
    task: dict,
    record,
    branch: str,
    base: str,
    sha: str,
    required: list[str],
    closes: Sequence[GitHubIssueLink] = (),
    repository: str = "",
) -> str:
    """Ensure the branch has an open PR into `base`, without which its pull_request CI never runs.

    Returns why the PR text may not describe `sha`, or "": text is no condition on the code. A failed
    create raises unless the backend answers that a PR is open.
    """
    title = _pr_title(task, branch)
    body = _pr_body(task, branch, sha, required, closes, repository)
    open_pr = _open_pr(host, workspace, branch)
    if open_pr is not None:
        number = int(open_pr["number"])
        _retarget_pr(host, workspace, record, number, str(open_pr["base"]), base)
        try:
            _refresh_pr(host, workspace, record, number, title, body)
        except _PrTextError as exc:
            return f"PR #{number} @ `{sha[:12]}`: {exc}"
        return ""
    created = github_ci.backend_call(
        host,
        ["gh", "pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body],
        "gate pr create",
        cwd=Path(workspace),
    )
    if created.returncode == 0:
        try:
            _remember_created_pr(host, workspace, record, branch, title, body)
        except _PrTextError as exc:
            return f"new PR of `{branch}` @ `{sha[:12]}`: {exc}"
        return ""
    text = github_ci.answer(created)
    try:
        # gh refuses a duplicate PR, or a concurrent tick opened one first: tolerated only when the
        # backend also answers that a PR is open.
        if _open_pr_number(host, workspace, branch) is not None:
            return ""
    except HostError as exc:
        if isinstance(exc, GateTransportError):
            raise
        raise HostError(
            f"gate could not open a PR for {branch!r}: {_tail(text)}; and the open-PR probe failed too: {exc}"
        ) from None
    raise HostError(f"gate could not open a PR for {branch!r}: {_tail(text)}")


def _retarget_pr(host, workspace: str, record, number: int, observed: str, base: str) -> None:
    """Repair the integration base of the branch's PR and retrigger its CI.

    Changing the base alone does not rerun pull_request CI, so the PR is closed and reopened. The
    candidate and the PR text stay untouched. The repair is recorded before it starts, so a later tick
    finishes one cut off after the base change. A refused close blocks the card and drops its record, so
    the old base is put back: the next attempt then sees a base to repair.
    """
    open_repair = getattr(record, "gate_retarget", None) or {}
    owed = open_repair.get("number") == number
    if observed == base and not owed:
        return
    if observed != base:
        _remember_retarget(host, record, {"number": number, "base": observed})
        _retarget_step(host, workspace, _patch_command(number, {"base": base}), "gate pr retarget", number)
    previous = observed if observed != base else str(open_repair.get("base") or "")
    try:
        _retarget_step(host, workspace, ["gh", "pr", "close", str(number)], "gate pr close", number)
    except GateTransportError:
        raise
    except HostError as exc:
        if previous:
            restore = _patch_command(number, {"base": previous})
            try:
                _retarget_step(host, workspace, restore, "gate pr base restore", number)
            except GateTransportError:
                # The record is kept, so the next tick repeats the close.
                raise
            except HostError as failed:
                raise HostError(f"{exc}; its CI has not run for base {base!r}, and {failed}") from None
        raise
    _retarget_step(host, workspace, ["gh", "pr", "reopen", str(number)], "gate pr reopen", number)
    _remember_retarget(host, record, {})


def _retarget_step(host, workspace: str, args: list[str], label: str, number: int) -> None:
    completed = github_ci.backend_call(host, args, label, cwd=Path(workspace))
    if completed.returncode != 0:
        raise HostError(f"{label} failed for PR #{number}: {_tail(github_ci.answer(completed))}")


def _remember_retarget(host, record, repair: dict[str, object]) -> None:
    commit = getattr(host, "commit_gate_retarget", None)
    if callable(commit):
        commit(record, repair)
    else:
        record.gate_retarget = repair


def _remember_created_pr(host, workspace: str, record, branch: str, title: str, body: str) -> None:
    """Claim the text of the PR just created, under the number the backend lists for the branch."""
    try:
        number = _open_pr_number(host, workspace, branch)
    except HostError as exc:
        raise _PrTextError(f"its number is unknown, so the gate will not rewrite its text: {exc}") from None
    if number is None:
        raise _PrTextError(
            "its number is unknown, so the gate will not rewrite its text: no open PR is listed"
        )
    _remember_pr(host, workspace, record, number, title, body)


def _open_pr(host, workspace: str, branch: str) -> dict | None:
    """Number and base of the repository's own open PR for the branch, or None when none is listed.

    A fork's PR can carry the same branch name and is never the card's. A failed call raises, so it never
    reads as an empty list.
    """
    completed = github_ci.backend_call(
        host,
        [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,baseRefName,isCrossRepository",
        ],
        "gate pr list",
        cwd=Path(workspace),
    )
    if completed.returncode != 0:
        raise HostError(f"gate pr list failed: {_tail(github_ci.answer(completed))}")
    text = (completed.stdout or "").strip()
    if not text:
        return None
    try:
        rows = json.loads(text)
    except ValueError:
        raise HostError("gate pr list returned invalid JSON") from None
    if not isinstance(rows, list):
        return None
    own = next((row for row in rows if isinstance(row, dict) and not row.get("isCrossRepository")), None)
    if own is None:
        return None
    try:
        number = int(own.get("number"))
    except (TypeError, ValueError):
        return None
    return {"number": number, "base": str(own.get("baseRefName") or "")}


def _open_pr_number(host, workspace: str, branch: str) -> int | None:
    """Number of the branch's open PR, or None when the backend lists none."""
    entry = _open_pr(host, workspace, branch)
    return entry["number"] if entry else None
