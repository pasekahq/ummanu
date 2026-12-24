"""A card's metadata mapping over the `tasks` columns, satellite tables and extension bag (§8.1, §8.2)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ummanu.board.backend import record_key_kind
from ummanu.board.extension_bag import EXTENSION_BAG
from ummanu.board.sql_connection import SqlCardError
from ummanu.board.sql_rows import (
    grouped as _grouped,
    json_document,
    now as _now,
    rfc3339 as _rfc3339,
    text as _text,
    timestamp as _timestamp,
)
from ummanu.board.task_routing import live_impact_flag

if TYPE_CHECKING:
    from ummanu.board.sql_cards import SqlCardClient

#: §8.1's metadata keys that are `tasks` columns, and the column each one is.  Everything else a
#: caller writes lands in `extensions[EXTENSION_BAG]` (§8.2).
_METADATA_COLUMNS = {
    "project": "project_id",
    "task_type": "task_type",
    "claim": "claim_worker",
    "slug": "slug",
    "base_branch": "base_branch",
    "seed_ref": "seed_ref",
    "complexity": "complexity",
    "family_preference": "family_preference",
    "head": "head_override",
    "review_head": "review_head_override",
    "resolved_head": "resolved_worker_head",
    "resolved_review_head": "resolved_review_head",
    "routing_reason": "routing_reason",
    "codex_launch_mode": "codex_launch_mode",
    "sprint_ref": "sprint_ref",
    "review": "review",
}

#: `live_impact` is a boolean column and `"1"` or absence on the board.
_METADATA_FLAG = ("live_impact", "live_impact")

#: The two counters, which are integers in the store and decimal strings on the board.
_METADATA_COUNTERS = {"retry_same": "retry_same", "retry_switch": "retry_switch"}

#: The columns whose closed vocabulary has a default the board spells as absence (§3.12).
_ENUM_DEFAULTS = {"complexity": "standard", "family_preference": "auto"}

#: `quota_snapshot_at` is a `timestamptz` column and an RFC3339 string on the board.
_METADATA_TIMESTAMP = ("quota_snapshot_at", "quota_snapshot_at")

#: Metadata keys with satellite tables rather than columns (§3.5).
_METADATA_LINKS = ("retry_heads", "blocked_by", "supersedes", "issues")


def _ensure_project_row(client: SqlCardClient, project_id: str) -> None:
    """Insert a missing `projects` row with the id only, inside the caller's transaction (§3.1)."""
    client._execute(
        "INSERT INTO projects (project_id) VALUES (%s) ON CONFLICT (project_id) DO NOTHING",
        (project_id,),
    )


class CardMetadataMixin:
    """The metadata half of `SqlCardClient`: the set-based read and the one-row write."""

    def _card_metadata(self, task_ids: list[Any]) -> dict[int, dict[str, str]]:
        """Card metadata for every transport key: one `tasks` read and one per satellite."""
        keys = self._card_keys(task_ids)
        rows = {
            int(values[0]): values[1:]
            for values in self._query(
                "SELECT board_key, task_ref, project_id, task_type, claim_worker, slug, base_branch, "
                "seed_ref, complexity, family_preference, head_override, review_head_override, "
                "resolved_worker_head, resolved_review_head, routing_reason, codex_launch_mode, "
                "sprint_ref, retry_same, retry_switch, quota_snapshot_at, extensions, review, "
                "live_impact FROM tasks WHERE board_key = ANY(%s::bigint[])",
                (keys,),
            )
        }
        self._missing_card(keys, rows)
        refs = [str(rows[key][0]) for key in keys]
        heads = _grouped(
            self._query(
                "SELECT task_ref, head FROM task_retry_heads WHERE task_ref = ANY(%s::text[]) "
                "ORDER BY task_ref, ordinal",
                (refs,),
            )
        )
        blocked = _grouped(
            self._query(
                "SELECT task_ref, depends_on FROM task_dependencies WHERE task_ref = ANY(%s::text[]) "
                "ORDER BY task_ref, depends_on",
                (refs,),
            )
        )
        supersedes = _grouped(
            self._query(
                "SELECT task_ref, supersedes FROM task_supersessions WHERE task_ref = ANY(%s::text[])",
                (refs,),
            )
        )
        issues = _grouped(
            self._query(
                "SELECT task_ref, issue_id FROM task_issues WHERE task_ref = ANY(%s::text[]) "
                "ORDER BY task_ref, issue_id",
                (refs,),
            )
        )
        names = (
            "project",
            "task_type",
            "claim",
            "slug",
            "base_branch",
            "seed_ref",
            "complexity",
            "family_preference",
            "head",
            "review_head",
            "resolved_head",
            "resolved_review_head",
            "routing_reason",
            "codex_launch_mode",
            "sprint_ref",
        )
        result: dict[int, dict[str, str]] = {}
        for key in keys:
            ref, *values = rows[key]
            meta: dict[str, str] = {}
            for name, value in zip(names, values[: len(names)], strict=True):
                if value is not None and _text(value):
                    meta[name] = _text(value)
            for name, value in (("retry_same", values[15]), ("retry_switch", values[16])):
                if value:
                    meta[name] = str(value)
            if values[17] is not None:
                meta["quota_snapshot_at"] = _rfc3339(values[17])
            if values[19] is not None:
                meta["review"] = _text(values[19])
            if values[20]:
                meta["live_impact"] = "1"
            if heads.get(ref):
                meta["retry_heads"] = ",".join(heads[ref])
            if blocked.get(ref):
                meta["blocked_by"] = ",".join(blocked[ref])
            if supersedes.get(ref):
                meta["supersedes"] = supersedes[ref][0]
            if issues.get(ref):
                meta["issues"] = ",".join(f"issue:{issue_id}" for issue_id in issues[ref])
            bag = json_document(values[18])
            for name, value in (bag.get(EXTENSION_BAG) or {}).items():
                if name != "swimlane":
                    meta[name] = _text(value)
            # The table is the record type (`sql_product_issues.py`): a `tasks` row is a task
            # whatever its bag says; a stale bag value never renames it.
            meta["record_type"] = "task"
            result[key] = meta
        return result

    def _rpc_saveTaskMetadata(self, *, task_id: int, values: dict[str, Any]) -> bool:
        kind = record_key_kind(task_id)
        if kind == "sprint":
            result = self.sprints.save_metadata(int(task_id), values)
            self._commit_unless_nested()
            return result
        if kind is not None:
            result = self.records.save_metadata(int(task_id), values)
            self._commit_unless_nested()
            return result
        ref = self._ref_of(task_id)
        # The read states a `tasks` row's kind from the table; a bag value naming another kind
        # would be a Product or Issue written into the wrong table, so it is refused here.
        declared = _text(values.get("record_type"))
        if declared not in {"", "task"}:
            raise SqlCardError(f"card {ref} is a task; it cannot carry record_type {declared!r}")
        assignments: list[str] = []
        params: list[Any] = []
        bag_updates: dict[str, Any] = {}
        bag_removals: list[str] = []
        for key, raw in values.items():
            text = _text(raw)
            if key == "project" and text:
                # §3.1: `projects` only backs the foreign key; the registry files are canonical.
                # A fresh store has no rows at all, so the write that names an id inserts it,
                # with the id only, as a Product's project-set write does.
                _ensure_project_row(self, text)
            if key in _METADATA_COLUMNS:
                column = _METADATA_COLUMNS[key]
                assignments.append(f"{column} = %s")
                params.append(text or _ENUM_DEFAULTS.get(key))
                if text:
                    bag_removals.append(key)
                else:
                    bag_updates[key] = ""
            elif key == _METADATA_FLAG[0]:
                assignments.append(f"{_METADATA_FLAG[1]} = %s")
                params.append(live_impact_flag(text))
                bag_removals.append(key)
            elif key in _METADATA_COUNTERS:
                assignments.append(f"{_METADATA_COUNTERS[key]} = %s")
                params.append(int(text) if text.isdigit() else 0)
            elif key == _METADATA_TIMESTAMP[0]:
                assignments.append(f"{_METADATA_TIMESTAMP[1]} = %s")
                params.append(_timestamp(text))
                if text:
                    bag_removals.append(key)
                else:
                    bag_updates[key] = ""
            elif key in _METADATA_LINKS:
                self._write_link(ref, key, text)
                if text:
                    bag_removals.append(key)
                else:
                    bag_updates[key] = ""
            elif text:
                bag_updates[key] = text
            else:
                bag_removals.append(key)
        # Removals alone historically leave the clock untouched. Capture that condition
        # before the shared extensions assignment makes a removal look like a typed write.
        update_time = bool(assignments or bag_updates)
        if bag_updates or bag_removals:
            bag_expression = f"coalesce(extensions->'{EXTENSION_BAG}', '{{}}'::jsonb)"
            if bag_updates:
                bag_expression = f"({bag_expression} || %s::jsonb)"
                params.append(json.dumps(bag_updates))
            if bag_removals:
                # Merge first, then subtract the entire bound text[] in this same row write.
                bag_expression += " - %s::text[]"
                params.append(bag_removals)
            assignments.append(
                f"extensions = jsonb_set(coalesce(extensions, '{{}}'::jsonb), '{{{EXTENSION_BAG}}}', "
                f"{bag_expression}, true)"
            )
        if assignments:
            if update_time:
                assignments.append("updated_at = %s")
                params.append(_now())
            params.append(ref)
            self._execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE task_ref = %s", tuple(params))
        self._commit_unless_nested()
        return True

    def _write_link(self, ref: str, key: str, text: str) -> None:
        """The three metadata keys that are satellite rows rather than a column (§3.5)."""
        # Each list is one INSERT over `unnest`, so a link list costs two statements at any length.
        parts = [part.strip() for part in text.split(",") if part.strip()]
        if key == "retry_heads":
            self._execute("DELETE FROM task_retry_heads WHERE task_ref = %s", (ref,))
            if parts:
                self._execute(
                    "INSERT INTO task_retry_heads (task_ref, ordinal, head) "
                    "SELECT %s, ordinal - 1, head FROM unnest(%s::text[]) WITH ORDINALITY AS h(head, ordinal)",
                    (ref, parts),
                )
        elif key == "blocked_by":
            self._execute("DELETE FROM task_dependencies WHERE task_ref = %s", (ref,))
            depends_on = [value for value in parts if value != ref]
            if depends_on:
                self._execute(
                    "INSERT INTO task_dependencies (task_ref, depends_on, depends_on_task) "
                    "SELECT %s, d.value, t.task_ref FROM unnest(%s::text[]) WITH ORDINALITY AS d(value, ordinal) "
                    "LEFT JOIN tasks t ON t.task_ref = d.value ORDER BY d.ordinal",
                    (ref, depends_on),
                )
        elif key == "supersedes":
            self._execute("DELETE FROM task_supersessions WHERE task_ref = %s", (ref,))
            if text and text != ref and self._query("SELECT 1 FROM tasks WHERE task_ref = %s", (text,)):
                self._execute(
                    "INSERT INTO task_supersessions (task_ref, supersedes, recorded_at) VALUES (%s, %s, %s)",
                    (ref, text, _now()),
                )
        elif key == "issues":
            self._execute("DELETE FROM task_issues WHERE task_ref = %s", (ref,))
            if parts:
                self._execute(
                    "INSERT INTO task_issues (task_ref, issue_id) "
                    "SELECT %s, i.issue_id FROM unnest(%s::text[]) WITH ORDINALITY AS w(issue_id, ordinal) "
                    "JOIN issues i ON i.issue_id = w.issue_id ORDER BY w.ordinal",
                    (ref, [value.removeprefix("issue:") for value in parts]),
                )
