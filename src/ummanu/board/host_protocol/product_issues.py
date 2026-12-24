"""Product and Issue mutations of the board host, each under one typed event."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ummanu.board.events import MutationEventTransaction, event_id
from ummanu.board.host import (
    Create,
    DescriptionAppend,
    DescriptionEdit,
    FieldEdit,
    MutationResult,
    Replace,
    TransitionRequest,
)
from ummanu.board.host_protocol.product_issue_rows import ProductIssueRowsMixin
from ummanu.board.host_protocol.records import (
    _comment_saved,
    _entity_payload,
    _event_data,
    _issue_from_payload,
    _product_from_payload,
    _require_description_append,
    _require_description_edit,
    _require_field_edit,
)
from ummanu.board.legacy_codec import positive_int as _positive_int
from ummanu.board.models import (
    BoardEntity,
    EntityKind,
    Event,
    EventKind,
    Issue,
    IssueState,
    Product,
    ProductState,
    RelatedRefs,
)
from ummanu.board.task_protocol.rows import _digest
from ummanu.board.transitions import BoardProtocolError, transition
from ummanu.product_issues import META_ISSUE_GITHUB


class ProductIssueMixin(ProductIssueRowsMixin):
    """Create, edit and lifecycle writes, with the recovery that resumes a pending one."""

    def create(self, operation: Create) -> MutationResult:
        if operation.entity.kind not in {EntityKind.PRODUCT, EntityKind.ISSUE}:
            self._migration_pending("create", operation.entity.kind)
        self._require_product_issue_configuration()
        entity = operation.entity
        if not isinstance(entity, (Product, Issue)):
            raise BoardProtocolError("Product/Issue create requires a normalized Product or Issue")
        request_id = self._request_id(operation.request_id, f"{entity.kind.value}-create")
        related = self._related(entity, operation.related_refs)
        existing = self._existing(request_id, entity, operation.actor, operation.reason)
        if existing is not None and self.canon.committed(request_id) is not None:
            return MutationResult(self.read(entity.kind, entity.ref), existing)
        # Pending occurrence is validated recovery evidence, independent of mutable inputs.
        if existing is None:
            self._validate_create(entity)
        event = existing or self._entity_event(
            EventKind.ENTITY_CREATED, entity, operation.actor, operation.reason, related, request_id
        )
        # Resolve or provision the lane before staging; retries only confirm staged effects.
        board_id, column_id = self._issues_board()
        swimlane_id = self._issues_swimlane(board_id, entity)

        def effect() -> None:
            if self._raw_by_ref(entity.ref) is not None:
                raise BoardProtocolError(f"{entity.kind.value} already exists")
            # This is preparatory evidence, not part of the uncertain write
            # window.  A failure here proves that createTask was never issued,
            # so MutationEventTransaction must discard the staged occurrence.
            reply = self.client.call(
                "createTask",
                project_id=board_id,
                title=entity.title,
                description=self._create_marker(request_id),
                column_id=column_id,
                swimlane_id=swimlane_id,
                reference=entity.ref,
            )
            task_id = _positive_int(reply)
            if task_id is None:
                # Discard only after both reads prove absence; otherwise retain pending.
                try:
                    reference_row = self._raw_by_ref(entity.ref)
                    marker_row = self._raw_by_marker(request_id)
                except Exception:  # noqa: BLE001 - failed correlation retains the uncertain occurrence
                    return
                if reference_row is not None or marker_row is not None:
                    return
                raise BoardProtocolError("board store refused the Product/Issue row")

        def confirm() -> dict[str, Any]:
            row = self._row_for_create(entity, request_id)
            if row is None:
                raise BoardProtocolError("Product/Issue create is not proven on the board store")
            return row

        def finish(_created: dict[str, Any]) -> None:
            row = self._row_for_create(entity, request_id)
            if row is None:
                raise BoardProtocolError("created Product/Issue row was not found")
            task_id = self._row_id(row)
            if (
                row.get("reference") != entity.ref or row.get("description") != entity.description
            ) and not self.client.call(
                "updateTask", id=task_id, reference=entity.ref, description=entity.description
            ):
                raise BoardProtocolError("board store rejected Product/Issue details")
            if (
                self.client.call("saveTaskMetadata", task_id=task_id, values=self._metadata_for(entity))
                is not True
            ):
                raise BoardProtocolError("board store rejected Product/Issue metadata")
            confirmed = self._raw_by_ref(entity.ref)
            if confirmed is None or self._normalized_row(confirmed) != entity:
                raise BoardProtocolError("Product/Issue create remains incomplete")

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm, finish=finish
        )
        return MutationResult(self.read(entity.kind, entity.ref), event)

    def replace(self, operation: Replace) -> MutationResult:
        if isinstance(operation.entity, Product):
            return self._replace_product(operation)
        if not isinstance(operation.entity, Issue):
            self._migration_pending("replace", operation.entity.kind)
        self._require_product_issue_configuration()
        entity = operation.entity
        append = operation.description_append
        edit = operation.description_edit
        fields = operation.field_edit
        if sum(evidence is not None for evidence in (append, edit, fields)) > 1:
            raise BoardProtocolError("Issue replace requires one description or field operation")
        if (edit is not None or fields is not None) and (
            operation.actor.role != "po" or not operation.reason.strip()
        ):
            raise BoardProtocolError("Issue edit requires the PO and a non-empty reason")
        request_id = self._request_id(operation.request_id, "issue-replace")
        related = self._related(entity, operation.related_refs)
        existing = self._existing(
            request_id, entity, operation.actor, operation.reason, append=append, edit=edit, fields=fields
        )
        if existing is not None and self.canon.committed(request_id) is not None:
            return MutationResult(self.read(EntityKind.ISSUE, entity.ref), existing)
        if existing is None:
            current = self.read(EntityKind.ISSUE, entity.ref)
            if not isinstance(current, Issue) or current.state is not IssueState.OPEN:
                raise BoardProtocolError("cannot replace a closed Issue")
            if edit is not None:
                _require_description_edit(current, entity, edit)
            elif fields is not None:
                _require_field_edit(current, entity, fields)
            elif append is not None:
                _require_description_append(current, entity, append)
            elif (
                entity.title,
                entity.product_ref,
                entity.state,
                entity.issue_kind,
                entity.description,
                entity.github_issue,
            ) != (
                current.title,
                current.product_ref,
                current.state,
                current.issue_kind,
                current.description,
                current.github_issue,
            ) or entity.priority is None:
                raise BoardProtocolError("Issue replace only supports a non-empty priority change")
        event = existing or self._entity_event(
            EventKind.ENTITY_UPDATED,
            entity,
            operation.actor,
            operation.reason,
            related,
            request_id,
            append=append,
            edit=edit,
            fields=fields,
        )
        if edit is not None:
            return self._edit_description(entity, edit, event, request_id)
        if fields is not None:
            return self._edit_fields(entity, fields, event, request_id)
        if append is not None:
            return self._append_description(entity, append, event, request_id)
        content = f"[issue:priority]\n{operation.reason}\n[request-id:{request_id}]"

        def effect() -> None:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            task_id = self._row_id(row)
            comments = self.client.call("getAllComments", task_id=task_id) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                saved = self.client.call("createComment", task_id=task_id, user_id=0, content=content)
                if not _comment_saved(saved):
                    raise BoardProtocolError("board store rejected issue priority comment")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Issue priority change is not proven")
            comments = self.client.call("getAllComments", task_id=self._row_id(row)) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                raise BoardProtocolError("Issue priority comment is not proven")
            return self._normalized_row(row)

        def finish(_confirmed: BoardEntity) -> None:
            row = self._raw_by_ref(entity.ref)
            if (
                row is None
                or self.client.call(
                    "saveTaskMetadata", task_id=self._row_id(row), values={"issue_priority": entity.priority}
                )
                is not True
            ):
                raise BoardProtocolError("board store rejected issue priority")
            row = self._raw_by_ref(entity.ref)
            confirmed = self._normalized_row(row) if row is not None else None
            if not isinstance(confirmed, Issue) or confirmed.priority != entity.priority:
                raise BoardProtocolError("Issue priority remains incomplete")

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm, finish=finish
        )
        return MutationResult(self.read(EntityKind.ISSUE, entity.ref), event)

    def _replace_product(self, operation: Replace) -> MutationResult:
        """Change a Product's project set, title or description, under one `entity.updated` event.

        The lifecycle state is never changed here: archiving is the `product.archived` transition.
        """
        self._require_product_issue_configuration()
        entity = operation.entity
        assert isinstance(entity, Product)
        if operation.description_append is not None or operation.description_edit is not None:
            raise BoardProtocolError("Product replace changes only its projects, title and description")
        request_id = self._request_id(operation.request_id, "product-replace")
        related = self._related(entity, operation.related_refs)
        existing = self._existing(request_id, entity, operation.actor, operation.reason)
        if existing is not None and self.canon.committed(request_id) is not None:
            return MutationResult(self.read(EntityKind.PRODUCT, entity.ref), existing)
        if existing is None:
            current = self.read(EntityKind.PRODUCT, entity.ref)
            if (
                not isinstance(current, Product)
                or current.state is not ProductState.ACTIVE
                or entity.state is not current.state
                or not entity.title.strip()
                or not entity.projects
                or len(set(entity.projects)) != len(entity.projects)
            ):
                raise BoardProtocolError(
                    "Product replace only supports an active Product with a title and a non-empty project set"
                )
        event = existing or self._entity_event(
            EventKind.ENTITY_UPDATED, entity, operation.actor, operation.reason, related, request_id
        )

        def effect() -> None:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Product was not found")
            task_id = self._row_id(row)
            if (str(row.get("title") or ""), str(row.get("description") or "")) != (
                entity.title,
                entity.description,
            ) and not self.client.call(
                "updateTask", id=task_id, title=entity.title, description=entity.description
            ):
                raise BoardProtocolError("board store rejected the Product title or description")
            saved = self.client.call("saveTaskMetadata", task_id=task_id, values=self._metadata_for(entity))
            if saved is not True:
                raise BoardProtocolError("board store rejected the Product projects")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(entity.ref)
            confirmed = self._normalized_row(row) if row is not None else None
            if confirmed != entity:
                raise BoardProtocolError("Product change is not proven")
            return confirmed

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm
        )
        return MutationResult(self.read(EntityKind.PRODUCT, entity.ref), event)

    def _transition_product(self, operation: TransitionRequest) -> MutationResult:
        """Archive an active Product along its one declared edge, with the PO's reason.

        The audit comment and the closed row are the effect; the archived Product stays readable and
        keeps its projects, title and description. Its Issues and sprints are the caller's to settle
        first.
        """
        self._require_product_issue_configuration()
        if operation.target is not ProductState.ARCHIVED:
            raise BoardProtocolError("Product transitions only archive a Product")
        if operation.actor.role != "po" or not operation.reason.strip():
            raise BoardProtocolError("Product archive requires the PO and a non-empty reason")
        request_id = self._request_id(operation.request_id, "product-archive")
        known = self.canon.event(request_id) if self.canon is not None else None
        current = self.read(EntityKind.PRODUCT, operation.ref)
        if not isinstance(current, Product):
            raise BoardProtocolError("Product transition resolved a non-Product entity")
        if known is not None:
            if (
                known.entity_kind is not EntityKind.PRODUCT
                or known.ref != operation.ref
                or known.actor != operation.actor
                or known.reason != operation.reason
                or known.target_state != operation.target.value
            ):
                raise ValueError("request id belongs to another operation or payload")
            successor = _product_from_payload(known.data)
            kind = known.kind
        else:
            moved, declaration = transition(current, operation.target)
            if not isinstance(moved, Product):
                raise BoardProtocolError("Product transition resolved an invalid successor")
            successor = moved
            kind = declaration.event_kind
        related = self._related(current, operation.related_refs)
        existing = self._existing(
            request_id, successor, operation.actor, operation.reason, target=operation.target.value
        )
        if existing is not None and self.canon.committed(request_id) is not None:
            return MutationResult(self.read(EntityKind.PRODUCT, operation.ref), existing)
        event = existing or self._entity_event(
            kind,
            successor,
            operation.actor,
            operation.reason,
            related,
            request_id,
            source=current.state.value,
            target=operation.target.value,
        )
        content = f"[product:archived]\n{operation.reason}\n[request-id:{request_id}]"

        def effect() -> None:
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError("Product was not found")
            task_id = self._row_id(row)
            comments = self.client.call("getAllComments", task_id=task_id) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                saved = self.client.call("createComment", task_id=task_id, user_id=0, content=content)
                if not _comment_saved(saved):
                    raise BoardProtocolError("board store rejected the Product archive comment")
            if int(row.get("is_active", 1) or 0) != 0 and not self.client.call("closeTask", task_id=task_id):
                raise BoardProtocolError("board store rejected the Product archive")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError("Product archive is not proven")
            comments = self.client.call("getAllComments", task_id=self._row_id(row)) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                raise BoardProtocolError("Product archive comment is not proven")
            confirmed = self._normalized_row(row)
            if confirmed != successor:
                raise BoardProtocolError("Product archive is not proven")
            return confirmed

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm
        )
        return MutationResult(self.read(EntityKind.PRODUCT, operation.ref), event)

    def _append_description(
        self, entity: Issue, append: DescriptionAppend, event: Event, request_id: str
    ) -> MutationResult:
        """Write the appended description over exactly the text its block was computed from."""

        def effect() -> None:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            if _digest(str(row.get("description") or "")) != append.description_sha256_was:
                # Nothing is written over a description that changed since the block was computed.
                raise BoardProtocolError("Issue description changed before the block was appended")
            saved = self.client.call("updateTask", id=self._row_id(row), description=entity.description)
            if not saved:
                raise BoardProtocolError("board store rejected the issue description")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(entity.ref)
            if row is None or str(row.get("description") or "") != entity.description:
                raise BoardProtocolError("Issue description append is not proven")
            return self._normalized_row(row)

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm
        )
        return MutationResult(self.read(EntityKind.ISSUE, entity.ref), event)

    def _edit_description(
        self, entity: Issue, edit: DescriptionEdit, event: Event, request_id: str
    ) -> MutationResult:
        """Replace the description over exactly the text named in the edit evidence."""

        def effect() -> None:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            if _digest(str(row.get("description") or "")) != edit.description_sha256_was:
                # Refuse to overwrite a description that changed since this edit was prepared.
                raise BoardProtocolError("Issue description changed before the edit")
            saved = self.client.call("updateTask", id=self._row_id(row), description=entity.description)
            if not saved:
                raise BoardProtocolError("board store rejected the issue description")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(entity.ref)
            if row is None or str(row.get("description") or "") != entity.description:
                raise BoardProtocolError("Issue description edit is not proven")
            return self._normalized_row(row)

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm
        )
        return MutationResult(self.read(EntityKind.ISSUE, entity.ref), event)

    def _edit_fields(self, entity: Issue, fields: FieldEdit, event: Event, request_id: str) -> MutationResult:
        """Write the named fields; every write shares the store's one transaction."""

        def effect() -> None:
            row = self._raw_by_ref(entity.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            task_id = self._row_id(row)
            if "title" in fields.fields and not self.client.call(
                "updateTask", id=task_id, title=entity.title
            ):
                raise BoardProtocolError("board store rejected the issue title")
            if (
                "issue_kind" in fields.fields
                and self.client.call(
                    "saveTaskMetadata", task_id=task_id, values={"issue_kind": entity.issue_kind}
                )
                is not True
            ):
                raise BoardProtocolError("board store rejected the issue kind")
            link = "" if entity.github_issue is None else str(entity.github_issue)
            if (
                "github_issue" in fields.fields
                and self.client.call("saveTaskMetadata", task_id=task_id, values={META_ISSUE_GITHUB: link})
                is not True
            ):
                raise BoardProtocolError("board store rejected the issue's GitHub issue")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(entity.ref)
            confirmed = self._normalized_row(row) if row is not None else None
            if confirmed != entity:
                raise BoardProtocolError("Issue field edit is not proven")
            return confirmed

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm
        )
        return MutationResult(self.read(EntityKind.ISSUE, entity.ref), event)

    def recover_product_issue(self, request_id: str) -> MutationResult:
        """Resume one typed Product/Issue occurrence without consulting legacy journals."""
        self._require_product_issue_configuration()
        assert self.canon is not None
        event = self.canon.event(request_id)
        if event is None or event.entity_kind not in {EntityKind.PRODUCT, EntityKind.ISSUE}:
            raise BoardProtocolError("pending event is not a recoverable Product/Issue occurrence")
        if event.entity_kind is EntityKind.PRODUCT:
            entity = _product_from_payload(event.data)
        else:
            entity = _issue_from_payload(event.data)
        if event.kind is EventKind.ENTITY_CREATED:
            return self.create(Create(entity, event.actor, event.reason, event.related_refs, request_id))
        if event.kind is EventKind.ENTITY_UPDATED and isinstance(entity, Product):
            return self.replace(Replace(entity, event.actor, event.reason, event.related_refs, request_id))
        if event.kind is EventKind.PRODUCT_ARCHIVED and isinstance(entity, Product):
            return self.transition(
                TransitionRequest(
                    EntityKind.PRODUCT,
                    entity.ref,
                    entity.state,
                    event.actor,
                    event.reason,
                    event.related_refs,
                    request_id,
                )
            )
        if event.kind is EventKind.ENTITY_UPDATED and isinstance(entity, Issue):
            try:
                append = (
                    DescriptionAppend.from_event_data(event.data["append"])
                    if "append" in event.data
                    else None
                )
                edit = DescriptionEdit.from_event_data(event.data["edit"]) if "edit" in event.data else None
                fields = FieldEdit.from_event_data(event.data["fields"]) if "fields" in event.data else None
            except ValueError as exc:
                raise BoardProtocolError(
                    "pending Issue event has invalid description or field evidence"
                ) from exc
            return self.replace(
                Replace(
                    entity, event.actor, event.reason, event.related_refs, request_id, append, edit, fields
                )
            )
        if event.kind in {EventKind.ISSUE_CLOSED, EventKind.ISSUE_REOPENED} and isinstance(entity, Issue):
            return self.transition(
                TransitionRequest(
                    EntityKind.ISSUE,
                    entity.ref,
                    entity.state,
                    event.actor,
                    event.reason,
                    event.related_refs,
                    request_id,
                )
            )
        raise BoardProtocolError("pending event is not a recoverable Product/Issue occurrence")

    def _transition_issue(self, operation: TransitionRequest) -> MutationResult:
        """Close an open Issue with its reason, or reopen a closed one, along a declared edge.

        The audit comment is the effect; the closed state and its reason, one fact on the row, follow
        in ``finish``: written on close, cleared on reopen.
        """
        self._require_product_issue_configuration()
        if not isinstance(operation.target, IssueState):
            raise BoardProtocolError("Issue transitions require an IssueState target")
        from dataclasses import replace

        request_id = self._request_id(operation.request_id, "issue-transition")
        closing = operation.target is IssueState.CLOSED
        known = self.canon.event(request_id) if self.canon is not None else None
        current = self.read(EntityKind.ISSUE, operation.ref)
        if not isinstance(current, Issue):
            raise BoardProtocolError("Issue transition resolved a non-Issue entity")
        if known is not None:
            if (
                known.entity_kind is not EntityKind.ISSUE
                or known.ref != operation.ref
                or known.actor != operation.actor
                or known.reason != operation.reason
                or known.target_state != operation.target.value
            ):
                raise ValueError("request id belongs to another operation or payload")
            successor = _issue_from_payload(known.data)
            kind = known.kind
        else:
            moved, declaration = transition(current, operation.target)
            if not isinstance(moved, Issue):
                raise BoardProtocolError("Issue transition resolved an invalid successor")
            successor = replace(moved, close_reason=operation.reason if closing else None)
            kind = declaration.event_kind
        related = self._related(current, operation.related_refs)
        existing = self._existing(
            request_id, successor, operation.actor, operation.reason, target=operation.target.value
        )
        if existing is not None and self.canon.committed(request_id) is not None:
            return MutationResult(self.read(EntityKind.ISSUE, operation.ref), existing)
        event = existing or self._entity_event(
            kind,
            successor,
            operation.actor,
            operation.reason,
            related,
            request_id,
            source=current.state.value,
            target=operation.target.value,
        )
        verb = "close" if closing else "reopen"
        content = (
            f"[issue:{'closed' if closing else 'reopened'}]\n{operation.reason}\n[request-id:{request_id}]"
        )

        def effect() -> None:
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            task_id = self._row_id(row)
            comments = self.client.call("getAllComments", task_id=task_id) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                saved = self.client.call("createComment", task_id=task_id, user_id=0, content=content)
                if not _comment_saved(saved):
                    raise BoardProtocolError(f"board store rejected issue {verb} comment")

        def confirm() -> BoardEntity:
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError(f"Issue {verb} is not proven")
            comments = self.client.call("getAllComments", task_id=self._row_id(row)) or []
            if not any(
                isinstance(comment, dict) and comment.get("comment") == content for comment in comments
            ):
                raise BoardProtocolError(f"Issue {verb} comment is not proven")
            return self._normalized_row(row)

        def finish(_confirmed: BoardEntity) -> None:
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            task_id = self._row_id(row)
            reason = operation.reason if closing else ""
            if (
                self.client.call("saveTaskMetadata", task_id=task_id, values={"issue_closed_reason": reason})
                is not True
            ):
                raise BoardProtocolError(f"board store rejected issue {verb} reason")
            row = self._raw_by_ref(current.ref)
            if row is None:
                raise BoardProtocolError("Issue was not found")
            if (
                closing
                and int(row.get("is_active", 1) or 0) != 0
                and not self.client.call("closeTask", task_id=task_id)
            ):
                raise BoardProtocolError("board store rejected issue closure")
            row = self._raw_by_ref(current.ref)
            if row is None or self._normalized_row(row) != successor:
                raise BoardProtocolError(f"Issue {verb} remains incomplete")

        MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect, confirm=confirm, finish=finish
        )
        return MutationResult(self.read(EntityKind.ISSUE, operation.ref), event)

    def _require_product_issue_configuration(self) -> None:
        if self.canon is None or self.data_dir is None or self.instance is None:
            raise BoardProtocolError(
                "Product/Issue mutations require configured data and instance directories"
            )

    def _existing(
        self,
        request_id: str,
        entity: Product | Issue,
        actor,
        reason: str,
        *,
        target: str | None = None,
        append: DescriptionAppend | None = None,
        edit: DescriptionEdit | None = None,
        fields: FieldEdit | None = None,
    ) -> Event | None:
        assert self.canon is not None
        event = self.canon.event(request_id)
        if event is None:
            return None
        if (
            event.entity_kind is not entity.kind
            or event.ref != entity.ref
            or event.actor != actor
            or event.reason != reason
            or event.target_state != target
            or event.data != _event_data(entity, append, edit, fields)
        ):
            raise ValueError("request id belongs to another operation or payload")
        return event

    @staticmethod
    def _related(entity: Product | Issue, related: RelatedRefs) -> RelatedRefs:
        if isinstance(entity, Issue) and entity.product_ref not in related.refs:
            return RelatedRefs(related.refs + (entity.product_ref,))
        return related

    def _validate_create(self, entity: Product | Issue) -> None:
        if isinstance(entity, Product):
            if (
                entity.state is not ProductState.ACTIVE
                or not entity.projects
                or not entity.ref.startswith("product:")
                or not entity.ref.removeprefix("product:").strip()
            ):
                raise BoardProtocolError("Product create requires an active Product with projects")
            from ummanu.product_issues import registered_projects

            unknown = sorted(set(entity.projects) - registered_projects(self.instance or ""))
            if unknown:
                raise BoardProtocolError("Product has unknown registered project(s): " + ", ".join(unknown))
            return
        if (
            entity.state is not IssueState.OPEN
            or not entity.ref.startswith("issue:")
            or entity.issue_kind is None
            or entity.priority is None
        ):
            raise BoardProtocolError("Issue create requires an open Issue with a valid kind and priority")
        product = self.read(EntityKind.PRODUCT, entity.product_ref)
        if not isinstance(product, Product) or product.state is not ProductState.ACTIVE:
            raise BoardProtocolError("Issue create requires an active Product")

    def _entity_event(
        self,
        kind: EventKind,
        entity: Product | Issue,
        actor,
        reason: str,
        related: RelatedRefs,
        request_id: str,
        *,
        source: str | None = None,
        target: str | None = None,
        append: DescriptionAppend | None = None,
        edit: DescriptionEdit | None = None,
        fields: FieldEdit | None = None,
    ) -> Event:
        identity: dict[str, Any] = {
            "request_id": request_id,
            "kind": kind.value,
            "entity": _entity_payload(entity),
            "actor": [actor.role, actor.id, actor.head_run_ref],
            "reason": reason,
            "related_refs": list(related.refs),
            "source": source,
            "target": target,
        }
        if append is not None:
            identity["append"] = append.event_data()
        if edit is not None:
            identity["edit"] = edit.event_data()
        if fields is not None:
            identity["fields"] = fields.event_data()
        return Event(
            event_id(identity),
            kind,
            entity.kind,
            entity.ref,
            actor,
            reason,
            datetime.now(UTC),
            related,
            source,
            target,
            _event_data(entity, append, edit, fields),
        )
