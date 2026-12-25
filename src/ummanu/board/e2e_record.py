"""A code card's e2e record: every GitHub Actions run the dispatcher dispatched for it.

It is one JSON text field, `e2e`, of the card's extension bag (docs/BOARD_STORE.md §8.2). A run record is
written as an intent before the workflow is dispatched, so a dispatcher that dies in between looks the
run up and never dispatches a second one. Every intent counts as a run, whatever GitHub answered: a card
of a sprint spends the sprint's budget (`board/e2e_budget.py`), any other card its own cap.

A project with `placement: after_merge` (`dispatch/e2e_after_merge.py`) runs e2e on `main`, one run for
the cards merged since the last. `after_merge` marks each merged card; `after_merge_runs` sits on the
run's carrier, the newest card it covers.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from ummanu.board import e2e_budget
from ummanu.board.extension_bag import bag_json

E2E_FIELD = "e2e"

#: The bound on runs one card outside every sprint may dispatch across all its SHAs, before a raise.
E2E_RUN_CAP = e2e_budget.CARD_E2E_CAP

#: A run record's dispatch status: unconfirmed (the call may or may not have reached GitHub), accepted
#: by GitHub, or refused by it.
INTENT = "intent"
SENT = "sent"
REFUSED = "refused"
_DISPATCH_STATES = (INTENT, SENT, REFUSED)

#: The one run conclusion that lets the card proceed, and the one that returns it to rework.
SUCCESS = "success"
FAILURE = "failure"

#: Where a project's e2e stage runs: on the candidate before the merge (the default), or on `main` after.
BEFORE_MERGE = "before_merge"
AFTER_MERGE = "after_merge"
PLACEMENTS = (BEFORE_MERGE, AFTER_MERGE)

#: Where a card stands in its project's after-merge e2e.
AM_PENDING = "pending"
AM_COVERED = "covered"
AM_GREEN = "green"
AM_RED = "red"
AM_BUDGET_WAIT = "budget_wait"
AM_DECLINED = "declined"

#: Two more resolutions of an after-merge run beside green and red: `requeued` for an infrastructure
#: failure or any other result, `blocked` for a run closed without one (refused, unidentified, ambiguous
#: or on another SHA). `blocked` is also the state of a mark that waits on a PO disposition.
AM_REQUEUED = "requeued"
AM_BLOCKED = "blocked"
_AM_STATES = (AM_PENDING, AM_COVERED, AM_GREEN, AM_RED, AM_BUDGET_WAIT, AM_DECLINED, AM_BLOCKED)

#: The `git_ref_state` of a run whose branch create got no answer. Dispatch follows only a recorded
#: `created`, so such a run was never dispatched and the create may be repeated.
REF_UNANSWERED = "unanswered"

#: The request-id prefix, before the dispatch id, of the one `code` card the dispatcher may create: the
#: hotfix of a red after-merge run.
AFTER_MERGE_HOTFIX_REQUEST_PREFIX = "dispatcher-e2e-am-hotfix-"


@dataclass
class E2eRun:
    """One dispatch of the declared workflow for one candidate SHA."""

    dispatch_id: str
    sha: str
    repo: str
    branch: str
    workflow: str
    intent_at: str
    # The adapter's deadline as read at the intent; the wait card's create repeats it unchanged.
    deadline: str = ""
    dispatch: str = INTENT
    dispatch_detail: str = ""
    run_id: int = 0
    run_url: str = ""
    # The SHA GitHub says the run ran on; empty until checked against `sha`.
    head_sha: str = ""
    # `answer` (GitHub's dispatch answer) or `recovery` (the lookup after the answer was lost), and for
    # `recovery` the rule it matched.
    identified_by: str = ""
    recovery_rule: str = ""
    wait_ref: str = ""
    # The wait card's frozen result, copied once: {outcome, conclusion, summary, evidence, key}.
    result: dict[str, str] | None = None
    # The gate's class of a `failure`; `infrastructure` when the CI service failed, not the candidate.
    failure_class: str = ""
    # The request id and reason of the Blocked move this run ended in, written before the move so a
    # replay repeats both. After that move the same SHA may spend a new run.
    closing: str = ""
    closing_reason: str = ""
    # The result was acted on (the card proceeded, went to rework or was Blocked on it).
    acted: bool = False
    # Base-only moves this green run was carried across (`reconcile_reviewed_base_move`'s record).
    reconciled: list[dict[str, Any]] = field(default_factory=list)
    # From here on after merge only. `covered` holds `{ref, merge_sha}`; `git_ref` is the dispatcher-owned
    # branch, its state `unanswered`, `created` or `deleted`; `charged_to` is a sprint, or `cards` for each
    # covered card's own cap; `resolution` is `green`, `red`, `requeued` or `blocked`.
    placement: str = ""
    covered: list[dict[str, str]] = field(default_factory=list)
    git_ref: str = ""
    git_ref_state: str = ""
    # When the branch was created: no dispatch was sent before it. Empty reads as `intent_at`.
    git_ref_at: str = ""
    charged_to: str = ""
    resolution: str = ""
    hotfix: str = ""
    # The PO card owning an unresolved result/return-route question, distinct from the code hotfix.
    disposition: str = ""
    # The applied completion receipt; it commits together with the marks.
    disposition_result: dict[str, str] | None = None

    @property
    def conclusion(self) -> str:
        return str((self.result or {}).get("conclusion") or "")

    @property
    def green(self) -> bool:
        return (
            self.result is not None
            and self.result.get("outcome") == "target_reached"
            and (self.conclusion == SUCCESS)
        )

    @property
    def infrastructure_failure(self) -> bool:
        """Whether the CI service failed, not the candidate's code."""
        return self.conclusion == FAILURE and self.failure_class == "infrastructure"

    def status(self) -> str:
        """One word for `task show`."""
        if self.dispatch == REFUSED:
            return "dispatch_refused"
        if self.result is not None:
            outcome = str(self.result.get("outcome") or "")
            return (self.conclusion or "no_conclusion") if outcome == "target_reached" else outcome
        if not self.run_id or not self.head_sha:
            return "identifying" if self.dispatch == SENT or self.run_id else "dispatching"
        return "waiting" if self.wait_ref else "wait_card_pending"

    @classmethod
    def from_json(cls, payload: Any) -> E2eRun | None:
        if not isinstance(payload, Mapping):
            return None
        texts = {
            name: str(payload.get(name) or "")
            for name in (
                "dispatch_id",
                "sha",
                "repo",
                "branch",
                "workflow",
                "intent_at",
                "deadline",
                "dispatch",
                "dispatch_detail",
                "run_url",
                "head_sha",
                "identified_by",
                "recovery_rule",
                "wait_ref",
                "failure_class",
                "closing",
                "closing_reason",
                "placement",
                "git_ref",
                "git_ref_state",
                "git_ref_at",
                "charged_to",
                "resolution",
                "hotfix",
                "disposition",
            )
        }
        if not (texts["dispatch_id"] and texts["sha"]) or texts["dispatch"] not in _DISPATCH_STATES:
            return None
        run_id = payload.get("run_id")
        result = payload.get("result")
        reconciled = payload.get("reconciled")
        covered = payload.get("covered")
        return cls(
            **texts,
            acted=payload.get("acted") is True,
            covered=[
                {"ref": str(item.get("ref") or ""), "merge_sha": str(item.get("merge_sha") or "")}
                for item in covered
                if isinstance(item, Mapping) and item.get("ref")
            ]
            if isinstance(covered, list)
            else [],
            reconciled=[dict(item) for item in reconciled if isinstance(item, Mapping)]
            if isinstance(reconciled, list)
            else [],
            run_id=run_id if isinstance(run_id, int) and not isinstance(run_id, bool) and run_id > 0 else 0,
            result=(
                {str(key): str(value) for key, value in result.items()}
                if isinstance(result, Mapping) and result.get("outcome")
                else None
            ),
            disposition_result=(
                dict(payload["disposition_result"])
                if isinstance(payload.get("disposition_result"), Mapping)
                else None
            ),
        )


@dataclass
class BudgetWait:
    """A card waiting on the decision its spent e2e budget needs."""

    decision: str
    # The sprint budget or card cap the runs were spent against, which keys the decision.
    generation: int
    # Whose budget is spent: `sprint` or `card`.
    scope: str
    since: str

    @property
    def mark(self) -> str:
        return f"e2e: budget spent, waiting on {self.decision}"

    @classmethod
    def from_json(cls, payload: Any) -> BudgetWait | None:
        if not isinstance(payload, Mapping) or not payload.get("decision"):
            return None
        generation = payload.get("generation")
        if isinstance(generation, bool) or not isinstance(generation, int):
            return None
        return cls(
            decision=str(payload["decision"]),
            generation=generation,
            scope=str(payload.get("scope") or ""),
            since=str(payload.get("since") or ""),
        )


@dataclass
class AfterMergeMark:
    """Where one merged card stands in its project's after-merge e2e."""

    merge_sha: str
    state: str = AM_PENDING
    # The run that covers (or covered) it, and the card that carries that run's record.
    dispatch_id: str = ""
    run_url: str = ""
    carrier: str = ""
    hotfix: str = ""
    # The budget decision it waits on (`budget_wait`), or the one that declined it.
    decision: str = ""
    # The last outcome that sent it back to the pending set, or why it was declined.
    note: str = ""
    # Dispatch ids charged to this card's own cap because no open sprint paid.
    charged: list[str] = field(default_factory=list)
    # The card the mark waits on. Empty means none; None is the older record form, where `decision` holds.
    holder: str | None = None

    def label(self) -> str:
        """The one line `task show` gives for the mark."""
        run = self.run_url or self.dispatch_id
        if self.state == AM_COVERED:
            return f"covered by {run}"
        if self.state == AM_RED:
            return f"red -> {self.hotfix or '(hotfix card pending)'}"
        if self.state == AM_BUDGET_WAIT:
            return f"e2e: budget spent, waiting on {self.decision}"
        return self.state

    @classmethod
    def from_json(cls, payload: Any) -> AfterMergeMark | None:
        if not isinstance(payload, Mapping) or not payload.get("merge_sha"):
            return None
        state = str(payload.get("state") or AM_PENDING)
        charged = payload.get("charged")
        return cls(
            merge_sha=str(payload["merge_sha"]),
            state=state if state in _AM_STATES else AM_PENDING,
            **{
                name: str(payload.get(name) or "")
                for name in ("dispatch_id", "run_url", "carrier", "hotfix", "decision", "note")
            },
            charged=[str(item) for item in charged if str(item)] if isinstance(charged, list) else [],
            holder=str(payload["holder"]) if payload.get("holder") is not None else None,
        )


@dataclass
class HotfixRoute:
    """The hotfix card's copy of its carrier run's disposition receipt."""

    carrier: str
    run: str
    result: dict[str, str]

    @classmethod
    def from_json(cls, value: Any) -> HotfixRoute | None:
        if not isinstance(value, Mapping) or set(value) != {"carrier", "run", "result"}:
            return None
        result = value.get("result")
        if (
            not all(isinstance(value.get(key), str) and value[key] for key in ("carrier", "run"))
            or not isinstance(result, Mapping)
            or not {"operation", "status", "action", "holder", "reason"} <= set(result)
            or set(result) - {"operation", "status", "action", "holder", "reason", "completion"}
            or any(not isinstance(item, str) for item in result.values())
            or result.get("status") not in {"waiting", "neutral", "follow_up", "settled"}
            or result.get("action") not in {"", "retry", "decline", "follow_up"}
            or not result.get("operation")
            or not result.get("reason")
        ):
            return None
        return cls(value["carrier"], value["run"], dict(result))


@dataclass
class E2eState:
    """The parsed `e2e` field of one card; `runs` are oldest first."""

    runs: list[E2eRun] = field(default_factory=list)
    budget_wait: BudgetWait | None = None
    after_merge: AfterMergeMark | None = None
    after_merge_runs: list[E2eRun] = field(default_factory=list)
    # {decision, request_id}: the declining decision and its Blocked move; any other transition clears it.
    budget_decline: dict[str, str] | None = None
    hotfix_route: HotfixRoute | None = None

    @property
    def dispatched(self) -> int:
        """Runs that count against this card's cap, across all its SHAs: every persisted intent, whatever
        GitHub answered. An after-merge run no open sprint paid for counts on every card it covers."""
        return len(self.runs) + (len(self.after_merge.charged) if self.after_merge is not None else 0)

    def after_merge_run(self, dispatch_id: str) -> E2eRun | None:
        """The after-merge run this card carries under that dispatch id, or None."""
        return next((run for run in self.after_merge_runs if run.dispatch_id == dispatch_id), None)

    def latest(self, sha: str) -> E2eRun | None:
        """The newest record for this SHA, or None."""
        return next((run for run in reversed(self.runs) if run.sha == sha), None)

    def green(self, sha: str) -> E2eRun | None:
        """A run that concluded `success` on exactly this SHA, or None."""
        return next((run for run in reversed(self.runs) if run.sha == sha and run.green), None)

    def last_green(self) -> E2eRun | None:
        """The newest run that concluded `success` on any SHA, or None."""
        return next((run for run in reversed(self.runs) if run.green), None)

    def to_json(self) -> dict[str, Any]:
        document: dict[str, Any] = {"runs": [asdict(run) for run in self.runs]}
        if self.budget_decline is not None:
            document["budget_decline"] = dict(self.budget_decline)
        if self.hotfix_route is not None:
            document["hotfix_route"] = asdict(self.hotfix_route)
        if self.budget_wait is not None:
            document["budget_wait"] = asdict(self.budget_wait)
        if self.after_merge is not None:
            document["after_merge"] = asdict(self.after_merge)
        if self.after_merge_runs:
            document["after_merge_runs"] = [asdict(run) for run in self.after_merge_runs]
        return document

    def text(self) -> str:
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, payload: Any) -> E2eState:
        runs = payload.get("runs") if isinstance(payload, Mapping) else None
        parsed = [E2eRun.from_json(run) for run in runs] if isinstance(runs, list) else []
        mapping = payload if isinstance(payload, Mapping) else {}
        waiting = BudgetWait.from_json(mapping.get("budget_wait"))
        mark = AfterMergeMark.from_json(mapping.get("after_merge"))
        raw_after = mapping.get("after_merge_runs")
        after = [E2eRun.from_json(run) for run in raw_after] if isinstance(raw_after, list) else []
        decline = mapping.get("budget_decline")
        if (
            not isinstance(decline, Mapping)
            or set(decline) != {"decision", "request_id"}
            or any(not isinstance(value, str) or not value.strip() for value in decline.values())
        ):
            decline = None
        return cls(
            [run for run in parsed if run is not None],
            waiting,
            mark,
            [run for run in after if run is not None],
            dict(decline) if decline is not None else None,
            HotfixRoute.from_json(mapping.get("hotfix_route")),
        )


def e2e_state(task: Mapping[str, Any]) -> E2eState:
    """The card's `e2e` field; one that does not parse reads as empty."""
    return E2eState.from_json(bag_json(task, E2E_FIELD))


def e2e_view(task: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `e2e` block of `task show`, or None for a card that never reached the stage.

    `budget` names the sprint that pays; without one `run_cap` is the card's own cap.
    """
    state = e2e_state(task)
    if (
        not state.runs
        and state.budget_wait is None
        and state.after_merge is None
        and not state.after_merge_runs
        and state.budget_decline is None
        and state.hotfix_route is None
    ):
        return None
    sprint = str(task.get("sprint") or "")
    after_merge = _after_merge_view(state)
    return {
        **after_merge,
        "runs_dispatched": state.dispatched,
        "run_cap": None if sprint else e2e_budget.card_cap(task),
        "budget": sprint or None,
        **({"hotfix_route": asdict(state.hotfix_route)} if state.hotfix_route else {}),
        **({"declined_by": state.budget_decline["decision"]} if state.budget_decline else {}),
        **(
            {"mark": state.budget_wait.mark, "waiting_on": state.budget_wait.decision}
            if state.budget_wait is not None
            else {}
        ),
        "runs": [
            {
                "sha": run.sha,
                "dispatch_id": run.dispatch_id,
                "workflow": run.workflow,
                "state": run.status(),
                "run": run.run_url or None,
                "identified_by": run.identified_by or None,
                **({"recovery_rule": run.recovery_rule} if run.recovery_rule else {}),
                **(
                    {"reconciled_to": [item.get("head_sha") for item in run.reconciled]}
                    if run.reconciled
                    else {}
                ),
                "wait_card": run.wait_ref or None,
                "dispatched_at": run.intent_at,
                "result": (
                    {key: run.result.get(key) for key in ("outcome", "conclusion", "summary")}
                    if run.result is not None
                    else None
                ),
                **({"detail": run.dispatch_detail} if run.dispatch_detail else {}),
            }
            for run in state.runs
        ],
    }


def _after_merge_view(state: E2eState) -> dict[str, Any]:
    """The after-merge half of the `e2e` block: `placement`, where the card stands, and the run link."""
    mark = state.after_merge
    if mark is None and not state.after_merge_runs:
        return {}
    view: dict[str, Any] = {"placement": AFTER_MERGE}
    if mark is not None:
        view.update(
            {
                "state": mark.label(),
                "merge_sha": mark.merge_sha,
                "run": mark.run_url or None,
                "covered_by": mark.dispatch_id or None,
                "carrier": mark.carrier or None,
                **({"hotfix": mark.hotfix} if mark.hotfix else {}),
                **({"decision": mark.decision} if mark.decision else {}),
                **({"note": mark.note} if mark.note else {}),
                **(
                    {
                        "mark": mark.note or mark.label(),
                        "waiting_on": mark.holder if mark.holder is not None else mark.decision,
                    }
                    if (mark.holder if mark.holder is not None else mark.decision)
                    and mark.state in {AM_BUDGET_WAIT, AM_RED, AM_BLOCKED}
                    else {}
                ),
            }
        )
    if state.after_merge_runs:
        view["after_merge_runs"] = [
            {
                "dispatch_id": run.dispatch_id,
                "sha": run.sha,
                "workflow": run.workflow,
                "ref": run.git_ref,
                "ref_state": run.git_ref_state or None,
                "covered": [dict(item) for item in run.covered],
                "charged_to": run.charged_to or None,
                "state": run.resolution or run.status(),
                "run": run.run_url or None,
                "wait_card": run.wait_ref or None,
                "dispatched_at": run.intent_at,
                **({"hotfix": run.hotfix} if run.hotfix else {}),
                **({"disposition": run.disposition} if run.disposition else {}),
                **(
                    {"disposition_result": dict(run.disposition_result)}
                    if run.disposition_result is not None
                    else {}
                ),
                **({"reason": run.closing_reason} if run.closing_reason else {}),
                "result": (
                    {key: run.result.get(key) for key in ("outcome", "conclusion", "summary")}
                    if run.result is not None
                    else None
                ),
            }
            for run in state.after_merge_runs
        ]
    return view


__all__ = [
    "AFTER_MERGE",
    "AFTER_MERGE_HOTFIX_REQUEST_PREFIX",
    "AM_BLOCKED",
    "AM_BUDGET_WAIT",
    "AM_COVERED",
    "AM_DECLINED",
    "AM_GREEN",
    "AM_PENDING",
    "AM_RED",
    "AM_REQUEUED",
    "BEFORE_MERGE",
    "E2E_FIELD",
    "E2E_RUN_CAP",
    "FAILURE",
    "INTENT",
    "PLACEMENTS",
    "REFUSED",
    "SENT",
    "SUCCESS",
    "AfterMergeMark",
    "BudgetWait",
    "E2eRun",
    "E2eState",
    "e2e_state",
    "e2e_view",
]
