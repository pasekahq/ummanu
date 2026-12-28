"""Waiting for the base CI of the exact merge commit, and publishing its immutable result.

Only the current release can settle; a superseded watch retires after its result is published.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch.gate_workflows import push_trigger_absent_reason
from ummanu.dispatch.github_ci import (
    actions_run_id as _actions_run_id,
    backend_call as _backend_call,
    check_name as _check_name,
    check_result as _check_result,
    check_rollup as _rollup,
    failed_log as _failed_log,
    name_with_owner as _name_with_owner,
    required_checks as _required_checks,
    selected_checks as _selected_checks,
    without_superseded,
)
from ummanu.dispatch.helpers import safe_one_line
from ummanu.dispatch.types import HostError, MergeLanding
from ummanu.infra.env import positive_int
from ummanu.kernel.errors import TaskError
from ummanu.tasks import POST_MERGE_CI_KEY, post_merge_ci_fact

WATCHES_KEY = "post_merge_watches"
#: Watches that only publish: merges whose card was Blocked by a refused production activation. They stay
#: out of `watches`, because a watch there authorizes a release of its card.
RESULT_WATCHES_KEY = "post_merge_result_watches"
CEILING_ENV = "UMMANU_POST_MERGE_CI_CEILING_SECONDS"
DEFAULT_CEILING_SECONDS = 3600
#: How many failed runs have their logs read for the classification; the rest are listed only.
_CLASSIFIED_RUNS = 3
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def ceiling_seconds() -> int:
    return positive_int(CEILING_ENV, DEFAULT_CEILING_SECONDS)


def watches(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The live watches in the dispatcher production state, created on first use."""
    raw = payload.get(WATCHES_KEY)
    if not isinstance(raw, dict):
        raw = {}
        payload[WATCHES_KEY] = raw
    return raw


def pr_merge_commit(run: Callable[..., Any], branch: str, cwd: Path) -> str:
    """The merge commit of `branch`'s pull request, or "" while no full 40-hex commit can be read."""
    if not branch:
        return ""
    try:
        completed = run(
            ["gh", "pr", "view", branch, "--json", "mergeCommit", "-q", ".mergeCommit.oid"],
            "post-merge commit",
            cwd=cwd,
        )
    except (HostError, OSError):
        return ""
    sha = str(getattr(completed, "stdout", "") or "").strip()
    return sha if _SHA_RE.fullmatch(sha) else ""


def open_watch(
    task: dict[str, Any],
    payload: dict[str, Any],
    landing: MergeLanding,
    *,
    workspace: str,
    release: dict[str, Any],
    now: float | None = None,
) -> dict[str, Any]:
    """Record a landed merge once, reading base CI triggers before checkout teardown."""
    ref = task["ref"]
    live = watches(payload)
    if ref in live:
        raise HostError(
            f"post-merge watch already exists for {ref}; preserve its result before another merge"
        )
    live[ref] = _new_watch(task, landing, workspace=workspace, release=release, now=now)
    return live[ref]


def open_result_watch(
    task: dict[str, Any],
    payload: dict[str, Any],
    landing: MergeLanding,
    *,
    workspace: str,
    release: dict[str, Any],
) -> None:
    """Watch a landed merge that gives its card no completion; its result is published, nothing settles."""
    live = payload.setdefault(RESULT_WATCHES_KEY, {})
    key = f"{task['ref']}@{landing.sha or landing.branch}"
    if key not in live:
        live[key] = {
            **_new_watch(task, landing, workspace=workspace, release=release),
            "activation_refused": True,
        }


def _new_watch(
    task: dict[str, Any],
    landing: MergeLanding,
    *,
    workspace: str,
    release: dict[str, Any],
    now: float | None = None,
) -> dict[str, Any]:
    if landing.ci != "github":
        absent = (
            f"the project validates with `validation.ci = {landing.ci}`, not GitHub CI, so the "
            "merge starts no CI run the dispatcher could read"
        )
    else:
        absent = push_trigger_absent_reason(workspace, landing.base) if workspace else ""
    started = time.time() if now is None else now
    return {
        "version": 1,
        "id": uuid.uuid4().hex[:16],
        "ref": task["ref"],
        "project": str(task.get("project") or ""),
        "sprint": str(task.get("sprint") or ""),
        "base": landing.base,
        "merge_sha": landing.sha,
        "merge_path": landing.path,
        "branch": landing.branch,
        "release": dict(release),
        "ci": landing.ci,
        "started_at": started,
        "absent_reason": absent,
        "repo": "",
        "last_state": "",
        "result": None,
    }


def release_merge_marker(watch: dict[str, Any]) -> dict[str, Any]:
    """The release transition's merge identity, awaiting its exact CI result."""
    return {
        "base": str(watch.get("base") or ""),
        "merge_sha": str(watch.get("merge_sha") or ""),
        "path": str(watch.get("merge_path") or ""),
    }


def reconcile_post_merge_watches(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Resolve and publish every watch that has an answer this tick."""
    live = watches(payload)
    outcomes = _publish_result_watches(runtime, payload, records, now=now)
    for ref in sorted(live):
        watch = live[ref]
        if not isinstance(watch, dict):
            del live[ref]
            continue
        if ref in records:
            continue
        if not watch.get("result"):
            result = resolve(runtime, watch, now=now)
            if result is not None:
                # Durable before publication: a replay publishes this fact, never a re-read one.
                watch["result"] = result
                runtime.save_records(payload, records)
        try:
            if watch.get("result") and not watch.get("published"):
                publish(runtime, watch)
                watch["published"] = True
                runtime.save_records(payload, records)
            state = runtime.reader.show(ref)["state"]
            if state not in {CardState.POST_MERGE_CI, CardState.DONE}:
                # A failed release or rework cannot inherit this merge's completion authority.
                if watch.get("published"):
                    del live[ref]
                    runtime.save_records(payload, records)
                    outcomes.append(
                        {
                            "status": "ok",
                            "step": "post-merge-ci",
                            "pilot_ref": ref,
                            "action": "post-merge-ci-release-superseded",
                            "state": state,
                            "result": watch["result"]["result"],
                            "merge_sha": watch["result"].get("merge_sha", ""),
                        }
                    )
                continue
            green = bool(watch.get("result") and watch["result"]["result"] == "green")
            runtime.writer.settle_post_merge_ci(
                actor=runtime.owner,
                reference=ref,
                merge=release_merge_marker(watch),
                result_request_id=_request_id(watch, "card"),
                request_id=_request_id(watch, "done" if green else "await"),
                complete=green,
            )
        except (TaskError, HostError, OSError, ValueError, TypeError) as exc:
            outcomes.append(
                {
                    "status": "degraded",
                    "step": "post-merge-ci",
                    "action": "post-merge-ci-publish-failed",
                    "pilot_ref": ref,
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        if not watch.get("result"):
            continue
        from ummanu.dispatch.e2e_after_merge import enqueue

        queued = enqueue(runtime, payload, watch)
        if queued.outcome is not None:
            outcomes.append(queued.outcome)
        # The queued card is saved before the watch is dropped; `enqueue` is idempotent, so a replay of
        # a save lost in between queues it once.
        runtime.save_records(payload, records)
        if not queued.settled:
            continue
        del live[ref]
        runtime.save_records(payload, records)
        outcomes.append(
            {
                "status": "ok",
                "step": "post-merge-ci",
                "pilot_ref": ref,
                "result": watch["result"]["result"],
                "merge_sha": watch["result"].get("merge_sha", ""),
            }
        )
    return outcomes


def _publish_result_watches(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], *, now: float | None
) -> list[dict[str, Any]]:
    """Publish and drop every publish-only watch with an answer, whatever its card does meanwhile."""
    live = payload.get(RESULT_WATCHES_KEY) or {}
    outcomes: list[dict[str, Any]] = []
    for key in sorted(live):
        watch = live[key]
        if not isinstance(watch, dict):
            del live[key]
            continue
        outcome = {"step": "post-merge-ci", "pilot_ref": watch["ref"]}
        if not watch.get("result"):
            watch["result"] = resolve(runtime, watch, now=now)
            if watch["result"] is None:
                continue
            # Durable before publication, as for a release's own watch.
            runtime.save_records(payload, records)
        try:
            publish(runtime, watch)
        except (TaskError, HostError, OSError, ValueError, TypeError) as exc:
            outcomes.append(
                {
                    **outcome,
                    "status": "degraded",
                    "action": "post-merge-ci-publish-failed",
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        del live[key]
        runtime.save_records(payload, records)
        outcomes.append(
            {
                **outcome,
                "status": "ok",
                "action": "post-merge-ci-result-published",
                "result": watch["result"]["result"],
                "merge_sha": watch["result"].get("merge_sha", ""),
            }
        )
    return outcomes


def resolve(runtime: Any, watch: dict[str, Any], *, now: float | None = None) -> dict[str, Any] | None:
    """The watch's result, or None while it is pending."""
    current = time.time() if now is None else now
    waited = max(0, int(current - float(watch.get("started_at") or current)))
    if watch.get("absent_reason"):
        return _fact(watch, "absent", waited, reason=str(watch["absent_reason"]))
    read = _read_ci(runtime, watch)
    if read is not None:
        return {**read, **_fact(watch, read["result"], waited)}
    ceiling = ceiling_seconds()
    if waited >= ceiling:
        return _fact(
            watch,
            "timeout",
            waited,
            reason=(
                f"no terminal CI result for the merge within {ceiling // 60} min "
                f"(last seen: {watch.get('last_state') or 'nothing'})"
            ),
            runs=list(watch.get("last_runs") or []),
        )
    return None


def _fact(
    watch: dict[str, Any],
    result: str,
    waited: int,
    *,
    reason: str = "",
    runs: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    fact: dict[str, Any] = {
        "result": result,
        "card": str(watch.get("ref") or ""),
        "base": str(watch.get("base") or ""),
        "merge_sha": str(watch.get("merge_sha") or ""),
        "waited_seconds": waited,
    }
    if watch.get("activation_refused"):
        fact["activation_refused"] = True
    if watch.get("repo") and watch.get("merge_sha"):
        fact["merge_url"] = f"https://github.com/{watch['repo']}/commit/{watch['merge_sha']}"
    if reason:
        fact["reason"] = safe_one_line(reason)
    if runs is not None:
        fact["runs"] = runs
    return fact


def _repo_dir(runtime: Any, project: str) -> Path | None:
    try:
        return Path(str(runtime.catalog.binding(project)["repo"])).expanduser()
    except (KeyError, TypeError, ValueError, AttributeError, HostError):
        return None


def _read_ci(runtime: Any, watch: dict[str, Any]) -> dict[str, Any] | None:
    """A terminal green or red reading of the base CI for the merge commit, or None while pending.

    Only `read_merge_ci` judges the answers. A question that cannot be put yet (no merge commit, no
    repository name) is pending too.
    """
    host = runtime.host
    project = str(watch.get("project") or "")
    repo_dir = _repo_dir(runtime, project)
    try:
        if not watch.get("merge_sha"):
            sha = pr_merge_commit(host._run, str(watch.get("branch") or ""), repo_dir or Path("."))
            if not sha:
                watch["last_state"] = "the merge commit is not readable yet"
                return None
            watch["merge_sha"] = sha
        sha = str(watch["merge_sha"])
        if not watch.get("repo"):
            if repo_dir is None:
                watch["last_state"] = "the project checkout is not registered"
                return None
            watch["repo"] = _name_with_owner(host, str(repo_dir))
        repo = str(watch["repo"])
        required = _required_checks(host, {"project": project})
        run_pages, pages, status = _fetch_answers(host, repo, sha)
        reading = read_merge_ci(
            run_pages,
            pages,
            status,
            sha,
            required,
            lambda run_id: _answer(host, f"repos/{repo}/actions/runs/{run_id}"),
        )
    except (HostError, OSError, ValueError, TypeError, AttributeError) as exc:
        watch["last_state"] = safe_one_line(f"CI unreadable: {exc}", limit=300)
        return None
    runs = _runs(repo, list(reading.checks))
    if runs:
        watch["last_runs"] = runs
    watch["last_state"] = reading.reason or reading.result
    if reading.result == "pending":
        return None
    if reading.result == "red":
        classification, reasons = _classify(host, repo, list(reading.failed))
        return {
            "result": reading.result,
            "runs": runs,
            "failed_checks": sorted({safe_one_line(_check_name(item)) or "?" for item in reading.failed}),
            "classification": classification,
            **({"classification_reason": ", ".join(reasons)} if reasons else {}),
        }
    return {"result": reading.result, "runs": runs}


#: Lists are read in pages of this size, at most this many; a larger set never reads complete and times
#: out instead of being judged on a part.
_PAGE_SIZE = 100
_MAX_PAGES = 20


def _answer(host: Any, path: str) -> str | None:
    """One raw `gh api` answer, or None for a transport failure or any non-zero exit."""
    try:
        completed = _backend_call(host, ["gh", "api", path], "post-merge gh api")
    except HostError:
        return None
    if completed.returncode != 0:
        return None
    return str(completed.stdout or "")


def _json_object(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _fetch_answers(host: Any, repo: str, sha: str) -> tuple[list[str | None], list[str | None], str | None]:
    """Every page of the commit's workflow runs, then of its check runs, and the combined status.

    The workflow runs are read first, so one they call completed has all its check runs in the later answer.
    """
    runs = _fetch_pages(host, f"repos/{repo}/actions/runs?head_sha={sha}&", "workflow_runs")
    checks = _fetch_pages(host, f"repos/{repo}/commits/{sha}/check-runs?", "check_runs")
    return runs, checks, _answer(host, f"repos/{repo}/commits/{sha}/status?per_page={_PAGE_SIZE}")


def _fetch_pages(host: Any, query: str, key: str) -> list[str | None]:
    """The raw pages of a list answer up to its own `total_count`; `query` ends where a parameter goes.

    An unusable page stops the reading, and `read_merge_ci` then finds it short.
    """
    pages: list[str | None] = []
    read = 0
    for page in range(1, _MAX_PAGES + 1):
        text = _answer(host, f"{query}per_page={_PAGE_SIZE}&page={page}")
        pages.append(text)
        parsed = _json_object(text)
        items = parsed.get(key) if parsed is not None else None
        total = _count(parsed.get("total_count")) if parsed is not None else None
        if not isinstance(items, list) or total is None or not items:
            break
        read += len(items)
        if read >= total:
            break
    return pages


def _joined_pages(pages: list[str | None], key: str, what: str) -> tuple[list[dict[str, Any]], str]:
    """Every `key` item across the pages, and why the list is not complete ("" when it is)."""
    joined: list[dict[str, Any]] = []
    total: int | None = None
    for number, text in enumerate(pages, start=1):
        page = _json_object(text)
        items = page.get(key) if page is not None else None
        count = _count(page.get("total_count")) if page is not None else None
        if page is None or not isinstance(items, list) or count is None:
            return joined, f"{what}s page {number} is not a readable answer"
        if total is not None and count != total:
            return joined, f"{what}s total_count changed between pages"
        total = count
        for item in items:
            if not isinstance(item, dict):
                return joined, f"a {what} is not an object"
            joined.append(item)
    if total is None:
        return joined, f"no {what}s answer"
    if len(joined) != total:
        return joined, f"read {len(joined)} of {total} {what}(s)"
    return joined, ""


@dataclass(frozen=True)
class CiReading:
    """What `read_merge_ci` made of one tick's answers."""

    result: str  # "green" | "red" | "pending"
    reason: str = ""
    # Every well-formed check seen, for the run list; the selected ones on a terminal reading.
    checks: tuple[dict[str, Any], ...] = ()
    failed: tuple[dict[str, Any], ...] = ()


_STATUS_STATES = {"success", "failure", "error", "pending"}


def read_merge_ci(
    workflow_run_pages: list[str | None],
    check_run_pages: list[str | None],
    status_answer: str | None,
    sha: str,
    required: list[str],
    run_by_id: Callable[[str], str | None],
) -> CiReading:
    """Judge complete answers for one merge SHA, recovering unlisted runs before the gate rollup.
    Dynamic and superseded checks do not count. An incomplete reading stays pending.
    """

    def pending(reason: str, seen: list[dict[str, Any]] | None = None) -> CiReading:
        return CiReading("pending", reason, tuple(seen or ()))

    if not _SHA_RE.fullmatch(sha):
        return pending("the merge commit is not a full commit id")
    runs, short = _joined_pages(check_run_pages, "check_runs", "check run")
    if short:
        return pending(short, runs)
    workflow_runs, short = _joined_pages(workflow_run_pages, "workflow_runs", "workflow run")
    if short:
        return pending(short, runs)
    if not all(_count(run.get("id")) is not None for run in workflow_runs):
        return pending("a workflow run has no id", runs)
    listed = {str(run["id"]) for run in workflow_runs}
    for item in runs:
        run_id = _actions_run_id(item)
        if not run_id or run_id in listed:
            continue
        detail = _json_object(run_by_id(run_id))
        if detail is None or str(_count(detail.get("id"))) != run_id:
            return pending(f"workflow run {run_id} is not readable yet", runs)
        if detail.get("head_sha") != sha:
            return pending(f"workflow run {run_id} does not name the merge commit", runs)
        if not isinstance(detail.get("event"), str) or not detail["event"].strip():
            return pending(f"workflow run {run_id} has no event", runs)
        workflow_runs.append(detail)
        listed.add(run_id)
    managed = {str(run["id"]) for run in workflow_runs if run.get("event") == "dynamic"}
    runs = [item for item in runs if _actions_run_id(item) not in managed]
    for item in runs:
        if item.get("head_sha") != sha:
            return pending("a check run does not name the merge commit", runs)
        status = item.get("status")
        if not isinstance(item.get("name"), str) or not item["name"].strip() or not isinstance(status, str):
            return pending("a check run has no name or status", runs)
        conclusion = item.get("conclusion")
        if status.lower() == "completed" and (not isinstance(conclusion, str) or not conclusion):
            return pending(f"check run {safe_one_line(item['name'])} completed without a conclusion", runs)
    runs = without_superseded(runs, workflow_runs)
    combined = _json_object(status_answer)
    statuses = combined.get("statuses") if combined is not None else None
    count = _count(combined.get("total_count")) if combined is not None else None
    if combined is None or not isinstance(statuses, list) or count is None:
        return pending("the combined status is not a readable answer", runs)
    if combined.get("sha") != sha:
        return pending("the combined status does not name the merge commit", runs)
    if count != len(statuses):
        return pending(f"read {len(statuses)} of {count} commit status(es)", runs)
    for item in statuses:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("context"), str)
            or not item["context"].strip()
            or str(item.get("state")) not in _STATUS_STATES
        ):
            return pending("a commit status has no context or state", runs)
    checks = runs + statuses
    unfinished = any(
        run.get("status") != "completed" for run in workflow_runs if str(run["id"]) not in managed
    )
    rollup, _first = _rollup(checks, required, runs_unfinished=unfinished)
    selected = _selected_checks(checks, required)
    if rollup == "SUCCESS":
        return CiReading("green", "", tuple(selected))
    if rollup == "FAILURE":
        failed = [item for item in selected if _check_result(item) == "fail"]
        return CiReading("red", "", tuple(selected), tuple(failed))
    present = {_check_name(item) for item in checks}
    missing = [name for name in required if name not in present]
    if missing:
        return pending("required check(s) not posted: " + ", ".join(missing), checks)
    return pending(f"{rollup.lower()} ({len(selected)} check(s))", selected)


def _runs(repo: str, items: list[dict[str, Any]]) -> list[dict[str, str]]:
    seen: list[str] = []
    for item in items:
        run_id = _actions_run_id(item)
        if run_id and run_id not in seen:
            seen.append(run_id)
    return [{"id": run_id, "url": f"https://github.com/{repo}/actions/runs/{run_id}"} for run_id in seen]


def _classify(host: Any, repo: str, failed: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """The gate's classification of a red: `infrastructure` only when every failed run read is.

    One failed job per run is read, at most `_CLASSIFIED_RUNS` runs; an unreadable log counts as product.
    """
    by_run: dict[str, dict[str, Any]] = {}
    for item in failed:
        by_run.setdefault(_actions_run_id(item), item)
    classes: list[str] = []
    reasons: list[str] = []
    for item in list(by_run.values())[:_CLASSIFIED_RUNS]:
        fragment = _failed_log(host, repo, item)
        classes.append(fragment.failure_class)
        if fragment.failure_reason:
            reasons.append(fragment.failure_reason)
    if classes and all(value == "infrastructure" for value in classes):
        return "infrastructure", reasons
    return "product", reasons


def render_fact(fact: dict[str, Any]) -> str:
    """One post-merge CI fact in words, for the card, the sprint comment and the observer wake."""
    result = str(fact.get("result") or "")
    card = str(fact.get("card") or "")
    base = str(fact.get("base") or "")
    sha = str(fact.get("merge_sha") or "")
    where = f"`{base}` @ `{sha}`" if sha else f"`{base}` (merge commit unknown)"
    raw_runs = fact.get("runs")
    runs: list[Any] = raw_runs if isinstance(raw_runs, list) else []
    run_text = ", ".join(
        f"{run.get('id')} ({run.get('url')})" for run in runs if isinstance(run, dict) and run.get("id")
    )
    lines = [f"Post-merge CI {result.upper()} for {card}: merge {where}."]
    if result == "green":
        lines.append("Every selected check on the merge commit finished successfully.")
    elif result == "red":
        lines.append(
            "The release merged, but the base's CI failed on the merge commit: this is not a plain Done."
        )
        raw_failed = fact.get("failed_checks")
        failed: list[Any] = raw_failed if isinstance(raw_failed, list) else []
        lines.append("- failed checks: " + (", ".join(str(name) for name in failed) or "(unnamed)"))
        classification = str(fact.get("classification") or "product")
        detail = str(fact.get("classification_reason") or "")
        lines.append(f"- classification: {classification}" + (f" ({detail})" if detail else ""))
    elif result == "absent":
        lines.append("No CI run validates the base after this merge.")
    elif result == "timeout":
        lines.append("The base's CI gave no terminal result for the merge commit within the ceiling.")
    lines.append("- run(s): " + (run_text or "none"))
    if fact.get("merge_url"):
        lines.append(f"- merge: {fact['merge_url']}")
    if fact.get("reason"):
        lines.append(f"- reason: {fact['reason']}")
    if fact.get("activation_refused"):
        lines.append(
            "- production activation of this merge was refused; the card takes no disposition for it"
        )
    return "\n".join(lines)


def _request_id(watch: dict[str, Any], kind: str) -> str:
    return f"post-merge-ci-{kind}-{watch.get('id') or ''}-{watch.get('ref') or ''}"


def _sprint_writer(runtime: Any) -> Any:
    writer = getattr(runtime, "sprint_writer", None)
    if writer is not None:
        return writer
    from ummanu.sprints import SprintWriter, budget_thresholds

    instance = getattr(runtime.catalog, "instance", {})
    return SprintWriter(
        runtime.reader.client,
        data_dir=Path(getattr(runtime, "data_dir", None) or Path(runtime.audit.board_dir).parent),
        thresholds=budget_thresholds(instance if isinstance(instance, dict) else None),
    )


def publish(runtime: Any, watch: dict[str, Any]) -> None:
    """Write the recorded result: the card event, then the sprint comment. Both are idempotent."""
    fact = dict(watch["result"])
    body = render_fact(fact)
    runtime.writer.post_merge_ci(
        actor=runtime.owner,
        reference=str(watch["ref"]),
        body=body,
        fact=fact,
        request_id=_request_id(watch, "card"),
    )
    sprint = str(watch.get("sprint") or "")
    if sprint:
        _sprint_writer(runtime).comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=sprint,
            body=body,
            request_id=_request_id(watch, "sprint"),
        )


def wake_facts(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The post-merge CI facts among observer wake events, in order, each with its event id."""
    facts = []
    for event in events:
        fact = post_merge_ci_fact(event)
        if fact is not None:
            facts.append({**fact, "event_id": str(event.get("event_id") or "")})
    return facts


__all__ = [
    "CEILING_ENV",
    "DEFAULT_CEILING_SECONDS",
    "POST_MERGE_CI_KEY",
    "RESULT_WATCHES_KEY",
    "WATCHES_KEY",
    "open_result_watch",
    "open_watch",
    "publish",
    "reconcile_post_merge_watches",
    "release_merge_marker",
    "render_fact",
    "resolve",
    "wake_facts",
]
