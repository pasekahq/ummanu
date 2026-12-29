"""Card creation: role and field admission, sprint guard, reference allocation and the create write."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ummanu.board import (
    e2e_budget,
    e2e_record,
    owner_events,
    po_execution as execution_field,
    po_origin as origin_field,
    sprint_dod,
    wait_card,
)
from ummanu.board.backend import BOARD_STORE_KIND, entity_id
from ummanu.board.estimate import create_refusal as estimate_create_refusal, parse_minutes
from ummanu.board.legacy_codec import positive_int as _positive_int
from ummanu.board.models import EntityKind, IssueState
from ummanu.board.owner_handover import CLEAR_MARK, OWNER_ESCALATION, attention_record, carries_mark_fields
from ummanu.board.production_rights import (
    ACTIVATION_OPERATION_REQUEST_PREFIX,
    NO_PRODUCTION,
    create_refusal as production_create_refusal,
)
from ummanu.board.roles import CREATE_ROLES, PROPOSAL_CREATE_ROLES, Role
from ummanu.board.task_protocol.rows import (
    _CODEX_LAUNCH_MODES,
    _audit_repair_required,
    _CommittedWriteError,
    _create_metadata,
    _digest,
    _is_steward_report,
    _matching_swimlane,
    _now,
    _origin_request,
    _po_card_create_refusal,
    _revision,
    _target_column_id,
    _task_number,
    _wait_request,
    next_project_reference,
    project_card_by_reference,
)
from ummanu.board.task_routing import (
    FAMILY_PREFERENCE_VALUES,
    PO_EXECUTED_TYPES,
    TASK_COMPLEXITY_VALUES,
    TASK_TYPE_VALUES,
    FamilyPreference,
    TaskComplexity,
    TaskReview,
    TaskType,
    default_review,
    impact_bounds_refusal,
)
from ummanu.dispatch.ownership import reference_lock
from ummanu.kernel.errors import TaskError
from ummanu.kernel.identifiers import is_machine_id, machine_id_refusal
from ummanu.projects.integration_base import integration_base_refusal, seed_ref_refusal
from ummanu.runtime.references import reference_allocation_lock


def _closing_refs(refs: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ref.strip() for ref in refs))


def _open_sprint(client: Any, reference: str) -> dict[str, Any]:
    """The sprint a new card names, refused unless it is open."""
    from ummanu.sprints import SprintReader

    sprint = SprintReader(client).show(reference, include_cards=False)
    if sprint["status"] != "open":
        raise TaskError("closed", "cannot link a new card to a closed or stopped sprint", 3)
    return sprint


def _recorded_admission(
    recorded: Mapping[str, Any], *, head: str, review_head: str, pinned: bool, override_reason: str
) -> tuple[str, str, dict[str, str]]:
    """The heads and the override payload a replay compares, as admission settled them the first time.

    A sprint pin fills only a head the caller left out, and an override is recorded only when a sprint
    held the project.
    """
    payload = recorded.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    if pinned:
        head = head or str(payload.get("head") or "")
        review_head = review_head or str(payload.get("review_head") or "")
    override = {"sprint_override_reason": override_reason} if "sprint_override_reason" in payload else {}
    return head, review_head, override


class TaskCreationMixin:
    """Card creation: role and field admission, sprint guard, reference allocation and the create write."""

    def create(
        self,
        *,
        role: str,
        actor: str,
        project: str,
        task_type: str,
        title: str,
        description: str = "",
        target: str = "ready",
        reference: str = "",
        blocked_by: str = "",
        head: str = "",
        review_head: str = "",
        slug: str = "",
        base_branch: str = "",
        seed_ref: str = "",
        supersedes: str = "",
        complexity: str = TaskComplexity.STANDARD.value,
        family_preference: str = FamilyPreference.AUTO.value,
        codex_launch_mode: str = "",
        sprint: str = "",
        dod_item: str = "",
        priority: str = "",
        budget_event: str = "",
        sprint_override: bool = False,
        sprint_override_reason: str = "",
        review: str = "",
        live_impact: bool = False,
        touches_production: str = "",
        estimate_minutes: str = "",
        closes_issues: Sequence[str] = (),
        wait: Mapping[str, Any] | None = None,
        origin: Mapping[str, Any] | None = None,
        po_execution: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        restoring: bool = False,
    ) -> dict[str, Any]:
        """Create a task under admission rules.

        Only a `wait` card takes the `wait` fields (`run`, `run_id`, `card`, `states`, `until`,
        `deadline`, `returns`, `transient_window`). `origin={session, request}` is part of the create's
        identity; only the PO records it, and the dispatcher carries it onto cards it cuts.
        """
        return self._create(
            role=role,
            actor=actor,
            project=project,
            task_type=task_type,
            title=title,
            description=description,
            target=target,
            reference=reference,
            blocked_by=blocked_by,
            head=head,
            review_head=review_head,
            slug=slug,
            base_branch=base_branch,
            seed_ref=seed_ref,
            supersedes=supersedes,
            complexity=complexity,
            family_preference=family_preference,
            codex_launch_mode=codex_launch_mode,
            sprint=sprint,
            dod_item=dod_item,
            priority=priority,
            budget_event=budget_event,
            sprint_override=sprint_override,
            sprint_override_reason=sprint_override_reason,
            review=review,
            live_impact=live_impact,
            touches_production=touches_production,
            estimate_minutes=estimate_minutes,
            closes_issues=closes_issues,
            wait=wait,
            origin=origin,
            po_execution=po_execution,
            request_id=request_id,
            restoring=restoring,
            steward_report=False,
        )

    def _create(
        self,
        *,
        role: str,
        actor: str,
        project: str,
        task_type: str,
        title: str,
        description: str = "",
        target: str = "ready",
        reference: str = "",
        blocked_by: str = "",
        head: str = "",
        review_head: str = "",
        slug: str = "",
        base_branch: str = "",
        seed_ref: str = "",
        supersedes: str = "",
        complexity: str = TaskComplexity.STANDARD.value,
        family_preference: str = FamilyPreference.AUTO.value,
        codex_launch_mode: str = "",
        sprint: str = "",
        dod_item: str = "",
        priority: str = "",
        budget_event: str = "",
        sprint_override: bool = False,
        sprint_override_reason: str = "",
        review: str = "",
        live_impact: bool = False,
        touches_production: str = "",
        estimate_minutes: str = "",
        closes_issues: Sequence[str] = (),
        wait: Mapping[str, Any] | None = None,
        origin: Mapping[str, Any] | None = None,
        po_execution: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        restoring: bool = False,
        steward_report: bool,
    ) -> dict[str, Any]:
        # Restore bypasses new-work admission only; all other guards still apply. The dispatcher creates
        # only a wait, a decision, the `code` hotfix of a red after-merge e2e run and the operation of a
        # production activation or an e2e disposition, the last three under their own request-id
        # prefixes. Every other kind it names is refused before anything is read.
        task_type = task_type.strip()
        activation_operation = task_type == TaskType.OPERATION.value and str(request_id or "").startswith(
            ACTIVATION_OPERATION_REQUEST_PREFIX
        )
        disposition_operation = task_type == TaskType.OPERATION.value and str(request_id or "").startswith(
            execution_field.DISPOSITION_PREFIX
        )
        dispatcher_creates = (
            task_type in {TaskType.WAIT.value, TaskType.DECISION.value}
            or (
                task_type == TaskType.CODE.value
                and str(request_id or "").startswith(e2e_record.AFTER_MERGE_HOTFIX_REQUEST_PREFIX)
            )
            or activation_operation
            or disposition_operation
        )
        role = self._role(
            role,
            CREATE_ROLES | {Role.DISPATCHER} if dispatcher_creates else CREATE_ROLES,
            actor=actor,
        )
        # A repeated create answers with its card. The board has moved on since then, so nothing below
        # judges a replay against live state: the sprint, a dependency, an Issue, a session or the clock.
        recorded = self.recorded_request(request_id)
        project = project.strip()
        title = title.strip() if restoring else self._redact_for_board(title.strip())
        description = description if restoring else self._redact_for_board(description)
        target = target.strip()
        reference = reference.strip()
        blocked_by = blocked_by.strip()
        head = head.strip()
        review_head = review_head.strip()
        slug = slug.strip()
        base_branch = base_branch.strip()
        seed_ref = seed_ref.strip()
        supersedes = supersedes.strip()
        complexity = complexity.strip() or TaskComplexity.STANDARD.value
        family_preference = family_preference.strip() or FamilyPreference.AUTO.value
        codex_launch_mode = codex_launch_mode.strip()
        sprint = sprint.strip()
        priority = priority.strip()
        budget_event = budget_event.strip()
        touches_production = touches_production.strip()
        sprint_override_reason = (
            sprint_override_reason.strip()
            if restoring
            else self._redact_for_board(sprint_override_reason.strip())
        )
        if not project:
            raise TaskError("validation", "create requires a non-empty project", 2)
        try:
            task_type_value = TaskType(task_type)
        except ValueError:
            known = ", ".join(sorted(TASK_TYPE_VALUES))
            raise TaskError("validation", f"unknown task type {task_type!r} (known: {known})", 2) from None
        task_type = task_type_value.value
        if refusal := estimate_create_refusal(task_type, estimate_minutes):
            raise TaskError("validation", refusal, 2)
        estimate = parse_minutes(estimate_minutes)
        # Whether review runs is the review choice; who reviews is the reviewer head and the sprint pin.
        # Only a caller contradicting itself is refused.
        review = review.strip()
        if review:
            try:
                review_value = TaskReview(review)
            except ValueError:
                known = ", ".join(sorted(member.value for member in TaskReview))
                raise TaskError("validation", f"review must be one of: {known}", 2) from None
        else:
            review_value = default_review(task_type_value)
        review = review_value.value
        # Only the PO has a turn a create runs in, and only its environment names it.
        origin_record = _origin_request(origin)
        execution_record = None
        if po_execution is not None:
            try:
                execution_record = execution_field.PoExecution.from_document(po_execution)
            except (ValueError, TypeError) as exc:
                raise TaskError("validation", str(exc), 2) from None
            supported = (
                task_type == "decision"
                and execution_record.purpose == "e2e_budget"
                and (
                    str(request_id or "").startswith(e2e_budget.decision_prefix(execution_record.sources[0]))
                    or str(request_id or "").startswith("dispatcher-e2e-budget-")
                    or bool(e2e_budget.batch_decision_cards(str(request_id or "")))
                )
            ) or (disposition_operation and execution_record.purpose == "e2e_disposition")
            if (
                role != "dispatcher"
                or not supported
                or sprint
                or origin_record
                or execution_record.request != request_id
                or execution_record.initial
                or execution_record.executor
                or execution_record.successors
            ):
                raise TaskError(
                    "validation",
                    "PO execution assignment is only for a dispatcher e2e question without sprint or origin",
                    2,
                )
            for source in execution_record.sources if recorded is None else ():
                source_card = self.reader.show(source)
                if source_card.get("type") != "code" or source_card.get("project") != project:
                    raise TaskError(
                        "validation", "PO e2e assignment sources must be code cards of this project", 2
                    )
                if str(request_id or "").startswith("dispatcher-e2e-budget-") and not str(
                    request_id
                ).startswith(e2e_budget.decision_prefix(str(source_card.get("sprint") or ""))):
                    raise TaskError(
                        "validation",
                        "standalone sprint-budget disposition must name its actual source sprint",
                        2,
                    )
        # The dispatcher carries a card's origin onto the decision, hotfix or operation it cuts for that
        # card, so the outcome returns to the PO session that cut the card.
        carried_origin = role == Role.DISPATCHER.value and task_type in {
            TaskType.DECISION.value,
            TaskType.CODE.value,
            TaskType.OPERATION.value,
        }
        if origin_record and role != Role.PO.value and not carried_origin:
            raise TaskError(
                "validation", f"only the PO records the PO session a card came from; {role} cannot", 2
            )
        po_executed = task_type_value in PO_EXECUTED_TYPES
        waits = task_type_value is TaskType.WAIT
        # No head runs: nothing to pin, no reservation to take, no override for the PO.
        headless = po_executed or waits
        if headless:
            refusal = _po_card_create_refusal(
                task_type,
                role=role,
                sprint=sprint,
                head=head,
                review_head=review_head,
                review=review_value,
                live_impact=live_impact,
                seed_ref=seed_ref,
                base_branch=base_branch,
                origin=bool(origin_record),
                activation_operation=activation_operation or disposition_operation,
                execution=execution_record is not None,
            )
            if refusal:
                raise TaskError("validation", refusal, 2)
        if role == Role.DISPATCHER.value and activation_operation and touches_production != project:
            raise TaskError(
                "validation",
                "the dispatcher's activation operation touches the production of its own project "
                f"{project!r}, not {touches_production or 'nothing'!r}",
                2,
            )
        wait_request = _wait_request(wait)
        spec: wait_card.WaitSpec | None = None
        if waits and recorded is None:
            # Inside a PO turn a wait with no --wait-return reports to the session of that turn.
            returns = wait_request.get("returns") or (
                [wait_card.PO_SESSION_PREFIX + origin_record["session"]] if origin_record else []
            )
            try:
                spec = wait_card.build_wait_spec(
                    **{**wait_request, "returns": returns}, sprint=sprint, now=datetime.now(UTC)
                )
            except wait_card.WaitSpecError as exc:
                raise TaskError("validation", str(exc), 2) from None
            # `card:<ref>` is the dispatcher's own address for the code card whose e2e run it waits for.
            if role != Role.DISPATCHER.value and any(wait_card.returned_card(a) for a in spec.returns):
                raise TaskError(
                    "validation",
                    "a card:<ref> return address is the dispatcher's own; it is not a --wait-return",
                    2,
                )
        elif wait_request and not waits:
            raise TaskError(
                "validation", f"the --wait-* flags belong to a wait card; a {task_type} card takes none", 2
            )
        # The request binds the caller's description; a wait card given none carries its spec in prose.
        card_description = (
            description
            if spec is None or description.strip()
            else wait_card.describe_wait(spec, sprint=sprint, dod_item=dod_item)
        )
        # The production an operation card touches, checked against the registry `sprint create
        # --allow-production` reads, and refused on every other kind.
        registered = None
        if recorded is None:
            if task_type_value is TaskType.OPERATION and touches_production not in ("", NO_PRODUCTION):
                from ummanu.product_issues import registered_projects

                registered = registered_projects(self.instance_dir)
            if refusal := production_create_refusal(task_type, touches_production, registered):
                raise TaskError("validation", refusal, 2)
        if live_impact and task_type_value is not TaskType.RESEARCH:
            raise TaskError(
                "validation", f"--live-impact is a research attribute; a {task_type} card cannot carry it", 2
            )
        if live_impact and (bounds_refusal := impact_bounds_refusal(description)):
            raise TaskError("validation", bounds_refusal, 2)
        if not title:
            raise TaskError("validation", "create requires a non-empty title", 2)
        if target not in {"ready", "issues", "in_progress"}:
            raise TaskError("validation", "create target must be ready, issues or in_progress", 2)
        if target == "in_progress" and not (role == "steward" and steward_report):
            raise TaskError("transition_forbidden", "only a steward report may be created In progress", 3)
        if steward_report and (role != "steward" or target != "in_progress"):
            raise TaskError("role_forbidden", "steward report creation requires steward In progress", 3)
        if steward_report and (task_type != TaskType.RESEARCH.value or not slug or reference or sprint):
            raise TaskError(
                "validation",
                "a steward report requires research, a slug, no explicit reference and no sprint",
                2,
            )
        # A steward report was validated above; every other steward create is a proposal.
        if role in PROPOSAL_CREATE_ROLES and not steward_report:
            if target != "issues":
                raise TaskError("role_forbidden", f"{role} may create only proposals in Issues", 3)
        elif target == "issues":
            raise TaskError("transition_forbidden", "execution tasks cannot be created in Issues", 3)
        try:
            complexity_value = TaskComplexity(complexity)
        except ValueError:
            raise TaskError(
                "validation", "complexity must be one of: " + ", ".join(sorted(TASK_COMPLEXITY_VALUES)), 2
            ) from None
        complexity = complexity_value.value
        try:
            family_preference_value = FamilyPreference(family_preference)
        except ValueError:
            raise TaskError(
                "validation",
                "family preference must be one of: " + ", ".join(sorted(FAMILY_PREFERENCE_VALUES)),
                2,
            ) from None
        family_preference = family_preference_value.value
        if codex_launch_mode and codex_launch_mode not in _CODEX_LAUNCH_MODES:
            # Refuse unknown launch modes before any board call.
            known = ", ".join(sorted(_CODEX_LAUNCH_MODES))
            raise TaskError("validation", f"codex launch mode must be {known}", 2)
        if priority:
            raise TaskError("validation", "tasks do not accept product priority", 2)
        if slug and (not is_machine_id(slug) or len(slug) > 30):
            raise TaskError("validation", machine_id_refusal("slug", slug) + ", at most 30 characters", 2)
        # A restore carries whatever base an admitted card held; the dispatcher refuses such a base
        # when it next runs the card.
        if not restoring:
            base_refusal = integration_base_refusal(base_branch) if base_branch else ""
            if base_refusal:
                raise TaskError("base_branch_not_integration_target", base_refusal, 2)
            seed_refusal = seed_ref_refusal(seed_ref) if seed_ref else ""
            if seed_refusal:
                raise TaskError("validation", seed_refusal, 2)
            if supersedes and not seed_ref:
                raise TaskError(
                    "validation", "supersedes names the predecessor of a seed; it requires --seed-ref", 2
                )
            if seed_ref and not supersedes:
                # A seed is inherited content: without its predecessor nobody can tell an intentional
                # reslice from a stray ref.
                raise TaskError(
                    "validation",
                    "a seed requires --supersedes naming the predecessor card it inherits from",
                    2,
                )
        if budget_event not in {"", "recreated_task", "hotfix"}:
            raise TaskError("validation", "budget event must be recreated_task or hotfix", 2)
        if budget_event and not sprint:
            raise TaskError("validation", "budget event requires a linked sprint", 2)
        request_id = request_id or str(uuid.uuid4())
        if recorded is None:
            head, review_head, closing, override_payload = self._admit_create(
                role=role,
                actor=actor,
                project=project,
                target=target,
                reference=reference,
                blocked_by=blocked_by,
                supersedes=supersedes,
                head=head,
                review_head=review_head,
                review=review_value,
                sprint=sprint,
                dod_item=dod_item,
                closes_issues=closes_issues,
                sprint_override=sprint_override,
                sprint_override_reason=sprint_override_reason,
                request_id=request_id,
                restoring=restoring,
                steward_report=steward_report,
                waits=waits,
                headless=headless,
                wait_returns=spec.returns if spec is not None else (),
                origin_session=origin_record["session"] if origin_record else "",
            )
        else:
            # The caller's own identity is no board state, so a replay proves it like a first create.
            self._guard_observer_identity(
                role=role,
                actor=actor,
                project=project,
                card_sprint=sprint,
                request_id=request_id,
                reference=reference,
            )
            head, review_head, override_payload = _recorded_admission(
                recorded,
                head=head,
                review_head=review_head,
                pinned=bool(sprint) and not restoring and not headless,
                override_reason=sprint_override_reason if sprint_override else "",
            )
            closing = _closing_refs(closes_issues)
        payload: dict[str, Any] = {
            "project": project,
            "task_type": task_type,
            "target": target,
            "reference": reference or None,
            "blocked_by": blocked_by or None,
            "head": head or None,
            "review_head": review_head or None,
            "slug": slug or None,
            "base_branch": base_branch or None,
            "seed_ref": seed_ref or None,
            "supersedes": supersedes or None,
            "complexity": complexity,
            "family_preference": family_preference,
            "codex_launch_mode": codex_launch_mode or None,
            "sprint": sprint or None,
            "dod_item": dod_item or None,
            "budget_event": budget_event or None,
            "review": review,
            **({"live_impact": True} if live_impact else {}),
            **({"touches_production": touches_production} if touches_production else {}),
            **({"estimate_minutes": estimate} if estimate is not None else {}),
            **({"closes_issues": list(closing)} if closing else {}),
            # The flags as given: a retry recomputes the same request, never the same clock.
            **({"wait_request": wait_request} if waits else {}),
            # Part of the identity, so a replay is the same turn's.
            **({"po_origin": origin_record} if origin_record else {}),
            **({"po_execution": execution_record.to_document()} if execution_record else {}),
            **({"steward_report": True} if steward_report else {}),
            **override_payload,
            "title_sha256": _digest(title),
            "description_sha256": _digest(description),
        }
        # Allocate and stage automatic references under the board lock.
        committed = self.audit.committed_event(request_id)
        if committed is not None:
            self.audit.require_claim(committed, kind="created", reference=None, identity=payload)
            try:
                event_id = self.audit.append(request_id, committed)
            except OSError:
                raise _audit_repair_required() from None
            return {
                "action": "created",
                "task": self.reader.show(str(committed["ref"])),
                "event_id": event_id,
                "replayed": True,
            }
        pending = self.audit.pending_event(request_id)
        if pending is not None:
            self.audit.require_claim(pending, kind="created", reference=None, identity=payload)
            try:
                self._finish_pending_cleanup(pending, None)
                task = self._pending_create_task(pending)
                pending["task_id"] = task["id"]
                pending["backend"]["revision"] = _revision(task)
                self.audit.stage(request_id, pending)
                event_id = self.audit.append(request_id, pending)
            except (TaskError, OSError, KeyError, TypeError):
                raise _audit_repair_required() from None
            return {"action": "created", "task": task, "event_id": event_id, "replayed": True}

        event = {
            "event_id": "evt_" + uuid.uuid4().hex,
            "schema_version": 1,
            "occurred_at": _now(),
            "actor": {"role": role, "id": actor},
            "kind": "created",
            "outcome": "success",
            "task_id": "",
            "ref": reference,
            "backend": {
                "kind": BOARD_STORE_KIND,
                "task_id": None,
                "revision": "pending",
                "reference_assignment": "atomic",
            },
            "request_id": request_id,
            # The spec rides in the event beside the identity, so a pending create is repaired whole.
            "payload": {**payload, "wait_spec": spec.text()} if spec is not None else payload,
        }
        # One transaction from the claim to the committed record (§7.1), so the claim, the card and the
        # event stand or fall together and `requests.ref` names the reference allocated in between. A
        # client without transactions gets no such guarantee. A reference the caller names may be a live
        # card's, so its lock comes before the transaction, as every other writer takes it.
        with (
            reference_lock(self.data_dir, reference) if reference else contextlib.nullcontext(),
            self._mutation(),
        ):
            self.audit.stage(request_id, event)
            try:
                if sprint and not restoring:
                    # Asked again: the staged request holds the lock a close takes before it reads its
                    # cards, so no close can commit between this answer and the card.
                    _open_sprint(self.client, sprint)
                created_ref = self._create_backend(
                    project=project,
                    task_type=task_type,
                    title=title,
                    description=card_description,
                    target=target,
                    reference=reference,
                    blocked_by=blocked_by,
                    head=head,
                    review_head=review_head,
                    slug=slug,
                    base_branch=base_branch,
                    seed_ref=seed_ref,
                    supersedes=supersedes,
                    complexity=complexity,
                    family_preference=family_preference,
                    codex_launch_mode=codex_launch_mode,
                    sprint=sprint,
                    dod_item=dod_item,
                    review=review,
                    live_impact=live_impact,
                    touches_production=touches_production,
                    estimate_minutes=estimate,
                    closes_issues=closing,
                    wait_spec=spec.text() if spec is not None else "",
                    po_origin=(
                        origin_field.origin_text(origin_record["session"], origin_record["request"])
                        if origin_record
                        else ""
                    ),
                    po_execution=execution_record.text() if execution_record else "",
                    steward_report=steward_report,
                    event=event,
                    request_id=request_id,
                )
                if supersedes:
                    try:
                        previous = self.reader.show(supersedes)
                    except TaskError as exc:
                        if exc.code != "not_found":
                            raise
                        previous = {}
                    if carries_mark_fields(previous) or attention_record(previous, OWNER_ESCALATION):
                        owner_events.settle_required_wait(supersedes, to=self.client)
                        self.client.call(
                            "saveTaskMetadata",
                            task_id=_task_number(previous),
                            values={**CLEAR_MARK, OWNER_ESCALATION: ""},
                        )
            except _CommittedWriteError:
                raise self._post_effect_refusal("the create") from None
            except Exception:
                self._discard_after_failure(request_id)
                raise
            try:
                task = self.reader.show(created_ref)
            except Exception:  # noqa: BLE001 - any post-create read failure is an ambiguous commit.
                raise self._post_effect_refusal("the create") from None
            event["task_id"] = task["id"]
            event["ref"] = created_ref
            event["backend"]["revision"] = _revision(task)
            self.audit.stage(request_id, event)
            try:
                event_id = self.audit.append(request_id, event)
            except OSError:
                raise self._post_effect_refusal("the create") from None
            return {"action": "created", "task": task, "event_id": event_id, "replayed": False}

    def recorded_request(self, request_id: str | None) -> dict[str, Any] | None:
        """The record this request id already owns, or None for a new request."""
        if not request_id:
            return None
        return self.audit.committed_event(request_id) or self.audit.pending_event(request_id)

    def _admit_create(
        self,
        *,
        role: str,
        actor: str,
        project: str,
        target: str,
        reference: str,
        blocked_by: str,
        supersedes: str,
        head: str,
        review_head: str,
        review: TaskReview,
        sprint: str,
        dod_item: str,
        closes_issues: Sequence[str],
        sprint_override: bool,
        sprint_override_reason: str,
        request_id: str,
        restoring: bool,
        steward_report: bool,
        waits: bool,
        headless: bool,
        wait_returns: Sequence[str],
        origin_session: str,
    ) -> tuple[str, str, tuple[str, ...], dict[str, str]]:
        """Admit a new card against the live board: its dependency, sprint, Issues and reservations.

        Answers the heads the sprint pins, the Issues the card closes and the granted override payload.
        """
        review_head_asked = review_head
        if blocked_by and not restoring:
            self._refuse_unreleasable_dependency(blocked_by, supersedes)
        linked_sprint: dict[str, Any] | None = None
        if sprint:
            linked_sprint = _open_sprint(self.client, sprint)
            # A wait card touches no repository, so no reservation admits or refuses it.
            if project not in linked_sprint.get("reservations", []) and not waits:
                raise TaskError(
                    "sprint_project_unreserved",
                    f"project {project!r} is not reserved by sprint {sprint}",
                    3,
                )
            # A PO-executed or wait card has no head to pin: the PO service or the dispatcher runs it.
            if not restoring and not headless:
                pinned_head, pinned_review = self._sprint_executor_pins(
                    sprint_ref=sprint,
                    head=head,
                    review_head=review_head,
                    sprint=linked_sprint,
                )
                head, review_head = pinned_head or "", pinned_review or ""
            if review is TaskReview.SKIPPED:
                self._refuse_unpinned_reviewer_on_skipped(
                    sprint_ref=sprint, review_head=review_head_asked, sprint=linked_sprint
                )
        elif review is TaskReview.SKIPPED:
            self._refuse_unpinned_reviewer_on_skipped(sprint_ref="", review_head=review_head_asked)
        try:
            sprint_dod.card_item(linked_sprint, dod_item, required=not restoring)
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None
        closing = self._closing_issues(closes_issues, sprint=sprint, linked_sprint=linked_sprint)
        # The session of the running turn is not asked about: it is the one creating the card.
        self._refuse_unknown_po_sessions(
            session for session in wait_card.po_sessions(wait_returns) if session != origin_session
        )

        override_payload = self._guard_sprint_write(
            role=role,
            actor=actor,
            project=project,
            card_sprint=sprint,
            linked_sprint=linked_sprint,
            sprint_override=sprint_override,
            sprint_override_reason=sprint_override_reason,
            request_id=request_id,
            reference=reference,
            steward_report=steward_report,
            po_card=headless,
        )
        # Admission follows ownership; Issues proposals and restores are not new work.
        # The PO may cut a card outside every sprint; the dispatcher decides at admission whether it
        # runs. The dispatcher's e2e wait follows its code card, which may belong to no sprint.
        if (
            target == "ready"
            and not sprint
            and not restoring
            and not override_payload
            and role not in {"po", "dispatcher"}
        ):
            raise TaskError("validation", "task creation requires an open sprint", 2)
        return head, review_head, closing, override_payload

    def create_steward_report(
        self,
        *,
        actor: str,
        project: str,
        title: str,
        slug: str,
        description: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create the steward's accounting artifact directly in In progress, through the generic create."""
        return self._create(
            role="steward",
            actor=actor,
            project=project,
            task_type=TaskType.RESEARCH.value,
            title=title,
            description=description,
            target="in_progress",
            slug=slug,
            steward_report=True,
            request_id=request_id,
        )

    def _create_backend(
        self,
        *,
        project: str,
        task_type: str,
        title: str,
        description: str,
        target: str,
        reference: str,
        blocked_by: str,
        head: str,
        review_head: str,
        slug: str,
        base_branch: str,
        seed_ref: str,
        supersedes: str,
        complexity: str,
        family_preference: str,
        codex_launch_mode: str,
        sprint: str,
        review: str,
        live_impact: bool,
        touches_production: str,
        steward_report: bool,
        event: dict[str, Any],
        request_id: str,
        dod_item: str = "",
        estimate_minutes: int | None = None,
        closes_issues: Sequence[str] = (),
        wait_spec: str = "",
        po_origin: str = "",
        po_execution: str = "",
    ) -> str:
        # Held from the high-water read through createTask, so two local creates cannot count to one
        # reference.
        with reference_allocation_lock(self.data_dir):
            board_id, columns, swimlanes = self.reader._board()
            created_ref = reference or next_project_reference(self.client, board_id, project)
            with reference_lock(self.data_dir, created_ref), self._mutation():
                # A caller-supplied reference may name an existing card, and an allocated one is only as
                # free as the enumeration it was counted from, so the backend is asked about the exact
                # reference. Archived rows hold theirs for good.
                if project_card_by_reference(self.client, board_id, created_ref):
                    raise TaskError("validation", f"task reference {created_ref} is already claimed", 2)
                column_id = _target_column_id(columns, target)
                if column_id is None:
                    raise TaskError("backend_error", "board schema is invalid", 1)
                swimlane_id = _matching_swimlane(swimlanes, project)
                # Staged before the backend write, so a process that dies after createTask leaves a
                # recoverable, already reserved reference.
                event["ref"] = created_ref
                self.audit.stage(request_id, event)
                task_id = _positive_int(
                    self.client.call(
                        "createTask",
                        project_id=board_id,
                        title=title,
                        description=description,
                        column_id=column_id,
                        swimlane_id=swimlane_id or 0,
                        reference=created_ref,
                    )
                )
                if task_id is None:
                    raise TaskError("backend_error", "board store rejected the write", 1)
                event["task_id"] = entity_id("task", task_id)
                event["backend"]["task_id"] = task_id
                try:
                    self.audit.stage(request_id, event)
                except OSError as exc:
                    raise _CommittedWriteError() from exc
                try:
                    reference_persisted = self.reader.show_id(task_id)["ref"] == created_ref
                except Exception as exc:
                    raise _CommittedWriteError() from exc
                if not reference_persisted:
                    raise _CommittedWriteError()
                try:
                    values = _create_metadata(
                        task_type=task_type,
                        project=project,
                        complexity=complexity,
                        family_preference=family_preference,
                        review=review,
                        live_impact=live_impact,
                        touches_production=touches_production,
                        estimate_minutes=estimate_minutes,
                        wait_spec=wait_spec,
                        po_origin=po_origin,
                        po_execution=po_execution,
                        blocked_by=blocked_by,
                        head=head,
                        review_head=review_head,
                        slug=slug,
                        base_branch=base_branch,
                        seed_ref=seed_ref,
                        supersedes=supersedes,
                        codex_launch_mode=codex_launch_mode,
                        sprint=sprint,
                        dod_item=dod_item,
                        steward_report=steward_report,
                        closes_issues=closes_issues,
                    )
                    self.client.call("saveTaskMetadata", task_id=task_id, values=values)
                    if steward_report:
                        created = self.reader.show_id(task_id)
                        if not (
                            created["state"] == "in_progress"
                            and created["project"] == project
                            and created["type"] == "research"
                            and created.get("record_type") == "task"
                            and created["claim"]["worker"] == slug
                            and _is_steward_report(created)
                        ):
                            raise _CommittedWriteError()
                except Exception as exc:
                    raise _CommittedWriteError() from exc
                return created_ref

    def _closing_issues(
        self, refs: Sequence[str], *, sprint: str, linked_sprint: Mapping[str, Any] | None
    ) -> tuple[str, ...]:
        """The Issues a new card closes: each is open and, on a sprint card, declared by that sprint."""
        closing = _closing_refs(refs)
        for ref in closing:
            if not ref.startswith("issue:") or ref == "issue:":
                raise TaskError("validation", f"--closes-issue takes issue:<id>, not {ref!r}", 2)
            try:
                issue = self.board_host.read(EntityKind.ISSUE, ref)
            except TaskError as exc:
                if exc.code != "not_found":
                    raise
                raise TaskError("validation", f"closing Issue {ref} does not exist", 2) from None
            if issue.state is IssueState.CLOSED:
                raise TaskError("validation", f"closing Issue {ref} is closed", 2)
            if linked_sprint is not None and ref not in linked_sprint.get("issues", []):
                raise TaskError("validation", f"closing Issue {ref} is not among the issues of {sprint}", 2)
        return closing

    def _refuse_unreleasable_dependency(self, blocked_by: str, supersedes: str) -> None:
        """A new card's `blocked_by` must name a card that can still reach Done."""
        if blocked_by == supersedes:
            raise TaskError(
                "dependency_unreleasable",
                f"blocked_by names {blocked_by}, the card this one supersedes; a successor does not wait for it",
                2,
            )
        dependency = self.reader.show(blocked_by)
        if dependency["closed"] or dependency["state"] == "blocked":
            held = "archived" if dependency["closed"] else "Blocked"
            raise TaskError(
                "dependency_unreleasable",
                f"blocked_by names {blocked_by}, which is {held}; nothing would release this card from Ready",
                2,
            )
