"""How a Product or an Issue is kept as a row of the Pipeline board: lookup, metadata and typed reading."""

from __future__ import annotations

import json
from typing import Any

from ummanu.board.legacy_codec import positive_int as _positive_int
from ummanu.board.models import META_ISSUE_GITHUB, GitHubIssueLink, Issue, IssueState, Product, ProductState
from ummanu.board.swimlanes import product_swimlane_id
from ummanu.board.task_protocol.rows import _digest, all_project_cards
from ummanu.board.transitions import BoardProtocolError


class ProductIssueRowsMixin:
    """Reads over `self.client`; nothing here stages an event or writes a row."""

    def _issues_board(self) -> tuple[int, int]:
        board = self.client.call("getProjectByName", name="Pipeline")
        if not isinstance(board, dict) or not isinstance(board.get("id"), int):
            raise BoardProtocolError("Pipeline board is unavailable")
        columns = self.client.call("getColumns", project_id=board["id"]) or []
        first = columns[0] if isinstance(columns, list) and columns else None
        if (
            not isinstance(first, dict)
            or first.get("title") != "Issues"
            or not isinstance(first.get("id"), int)
        ):
            raise BoardProtocolError("Pipeline first column is not Issues")
        return board["id"], first["id"]

    def _issues_swimlane(self, board_id: int, entity: Product | Issue) -> int:
        """The product lane of this record, by the one rule both secretarial writers share."""
        return product_swimlane_id(
            self.client,
            board_id,
            entity.ref if isinstance(entity, Product) else entity.product_ref,
        )

    def _raw_by_ref(self, ref: str) -> dict[str, Any] | None:
        board_id, _ = self._issues_board()
        row = self.client.call("getTaskByReference", project_id=board_id, reference=ref)
        return row if isinstance(row, dict) else None

    def _raw_by_marker(self, request_id: str) -> dict[str, Any] | None:
        board_id, _ = self._issues_board()
        marker = self._create_marker(request_id)
        matches = [
            row
            for row in all_project_cards(self.client, board_id)
            if isinstance(row, dict) and row.get("description") == marker
        ]
        if len(matches) > 1:
            raise BoardProtocolError("Product/Issue create correlation is ambiguous")
        return matches[0] if matches else None

    def _row_for_create(self, entity: Product | Issue, request_id: str) -> dict[str, Any] | None:
        return self._raw_by_ref(entity.ref) or self._raw_by_marker(request_id)

    @staticmethod
    def _row_id(row: dict[str, Any]) -> int:
        task_id = _positive_int(row.get("id"))
        if task_id is None:
            raise BoardProtocolError("board store returned an invalid Product/Issue row")
        return task_id

    def _normalized_row(self, row: dict[str, Any], *, allow_incomplete: bool = False) -> Product | Issue:
        task_id = self._row_id(row)
        metadata = self.client.call("getTaskMetadata", task_id=task_id) or {}
        if not isinstance(metadata, dict):
            raise BoardProtocolError("board store returned invalid Product/Issue metadata")
        record_type = metadata.get("record_type")
        if record_type == "product":
            projects = json.loads(str(metadata.get("product_projects") or "[]"))
            if not allow_incomplete and (not isinstance(projects, list) or not projects):
                raise BoardProtocolError("Product metadata remains incomplete")
            return Product(
                str(row.get("reference") or ""),
                str(row.get("title") or ""),
                ProductState.ARCHIVED if int(row.get("is_active", 1) or 0) == 0 else ProductState.ACTIVE,
                tuple(str(value) for value in projects),
                str(row.get("description") or ""),
            )
        if record_type == "issue":
            return Issue(
                str(row.get("reference") or ""),
                str(row.get("title") or ""),
                f"product:{metadata.get('issue_product') or ''}",
                IssueState.CLOSED if int(row.get("is_active", 1) or 0) == 0 else IssueState.OPEN,
                str(metadata.get("issue_priority") or ""),
                str(metadata.get("issue_kind") or ""),
                str(row.get("description") or ""),
                str(metadata.get("issue_closed_reason") or "") or None,
                GitHubIssueLink.from_metadata(metadata.get(META_ISSUE_GITHUB)),
            )
        if allow_incomplete:
            # Staged create proves the unique effect; finish supplies its typed shape.
            ref = str(row.get("reference") or "")
            if ref.startswith("product:"):
                return Product(
                    ref,
                    str(row.get("title") or ""),
                    projects=("pending",),
                    description=str(row.get("description") or ""),
                )
            return Issue(
                ref,
                str(row.get("title") or ""),
                "product:pending",
                priority="pending",
                issue_kind="pending",
                description=str(row.get("description") or ""),
            )
        raise BoardProtocolError("row is not a Product or Issue")

    @staticmethod
    def _metadata_for(entity: Product | Issue) -> dict[str, str]:
        if isinstance(entity, Product):
            return {
                "record_type": "product",
                "product_id": entity.ref.removeprefix("product:"),
                "product_projects": json.dumps(list(entity.projects), separators=(",", ":")),
            }
        metadata = {
            "record_type": "issue",
            "issue_product": entity.product_ref.removeprefix("product:"),
            "issue_kind": entity.issue_kind,
            "issue_priority": entity.priority,
        }
        if entity.github_issue is not None:
            metadata[META_ISSUE_GITHUB] = str(entity.github_issue)
        return metadata

    @staticmethod
    def _create_marker(request_id: str) -> str:
        return "[ummanu-product-issue-transaction:" + _digest(request_id) + "]"
