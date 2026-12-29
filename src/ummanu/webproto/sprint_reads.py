"""The read half of the sprint surface: the sprint catalogue, sprint state and listing, comment
delivery, and what a close decided. See docs/protocols/pipeline-reads.md, "Opening and watching a sprint".

Every value is read from the source that owns it: products/issues from `ProductIssueStore`,
projects from `registered_projects` plus `sprints/active-repositories.json`, head profiles from
`installed_heads` (observer eligibility via `check_observer_profile`), a close from its committed
audit event, the sprint from `SprintReader`, and observer liveness from `observer_snapshot`.

- `sprint_list` and `sprint_state` are one read (`_read_once`) with two framings and identical
  `work` sections; each source is read once for all sprints, never per sprint.
- Sources (`installation`, `sprints`, `cards`, `journal`, `liveness`) fail apart. The journal is its
  own source so an unreadable board store audit cannot blank the sprint rows.
- Sections are assembled by `ummanu.webproto.sprint_sections` through `ummanu.webproto.section`,
  which attributes each answer to its source and substitutes the declared no-claim shape on refusal.
- A closed sprint has no current card (`public_current_task`); a stopped one keeps it with
  `live` false. Either way the observer is `ended` and checks are `not_applicable`.
- An invalid installation config is a refused source, not a refused operation, when an explicit
  data directory is given.
- Reads write nothing (`SprintReader.list(create=False)`, never `show`, which creates the board).
- Liveness and comment delivery only read the dispatcher's records and cursors; nothing is launched
  or scheduled. Delivery is a batch fact, and never acceptance (:data:`ACCEPTANCE_ISSUE`).
"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from ummanu.board.backend import PRODUCT_ISSUE, SPRINT, board_client
from ummanu.board.models import CardState
from ummanu.board.sprint_read import public_current_tasks
from ummanu.config import InstanceReport, validate_instance
from ummanu.dispatch.headless import headless_cards
from ummanu.dispatch.observer_audit import _cursor_refs
from ummanu.dispatch.observer_view import observer_snapshot
from ummanu.head_registry import HeadRegistryConfigError, installed_heads, installed_pair
from ummanu.kernel.errors import TaskError
from ummanu.product_issues import ProductIssueStore, registered_projects
from ummanu.sprint_close import CLOSE_NOT_DONE
from ummanu.sprint_observer import (
    EXECUTOR_FIELDS,
    NONE_SPELLING,
    ObserverMetadataError,
    check_observer_profile,
    head_choice,
    installed_head_profiles,
    stored_executors,
)
from ummanu.sprints import (
    SPRINT_STATUSES,
    SPRINT_TERMINAL_STATUSES,
    SprintReader,
    active_sprint_projects,
    audit_traversal,
    require_active_sprint_projects,
    sprint_guard_index_initialized,
)
from ummanu.tasks import task_audit_for
from ummanu.webproto import sources
from ummanu.webproto._values import _reason
from ummanu.webproto.boundary import ProtocolBoundary
from ummanu.webproto.errors import (
    InstallationUnavailable,
    RuntimeUnavailable,
    TaskNotFound,
    ValidationRefused,
    installation_refusal,
)
from ummanu.webproto.section import Reading, SourceSet, read_source, render
from ummanu.webproto.sprint_observers import ACCEPTANCE_ISSUE, ACCEPTANCE_NOTICE
from ummanu.webproto.sprint_sections import SECTIONS
from ummanu.webproto.sprint_sources import (
    SOURCE_CARDS,
    SOURCE_CATALOGUE,
    SOURCE_CLOSED_CARDS,
    SOURCE_HEADS,
    SOURCE_INSTALLATION,
    SOURCE_JOURNAL,
    SOURCE_LIVENESS,
    SOURCE_REGISTRY,
    SOURCE_RESERVATIONS,
    SOURCE_SPRINTS,
    _Production,
    _Sprint,
)
from ummanu.webproto.sprint_waits import _waiting_on

SCHEMA_VERSION = 1


class SprintReadLayer(ProtocolBoundary):
    """One installation's sprints, read with no knowledge of who is asking.

    Construction does no I/O; each read resolves the instance, board and registry when called.
    `board_client` is a seam for tests or transports, not a mode.
    """

    def __init__(
        self,
        instance: str | Path,
        *,
        data_dir: str | Path | None = None,
        board_client: Any | None = None,
        owner_events: Any | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.instance = Path(instance)
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._board_client = board_client
        self.owner_events = owner_events
        self._clock = clock

    # -- shared plumbing -------------------------------------------------------------------

    def report(self) -> InstanceReport:
        """The validated installation, or `InstallationUnavailable`; used only to resolve the data dir."""
        report, refused = self._installation(now=self._clock())
        if report is None:
            raise InstallationUnavailable(str(refused.source.reason))
        return report

    def data_dir(self, report: InstanceReport | None = None) -> Path:
        if self._data_dir is not None:
            return self._data_dir
        report = report if report is not None else self.report()
        assert report.data_dir is not None
        return report.data_dir

    def _installation(self, *, now: float) -> tuple[InstanceReport | None, Reading]:
        """The installation config as a source, and the refusal only it can force.

        An invalid config refuses only what it owns (data plane location, budget thresholds); with an
        explicit data directory the rest is still answered. Without one the operation is refused.
        """
        report = validate_instance(self.instance)
        if report.ok and report.data_dir is not None:
            return report, Reading(SOURCE_INSTALLATION, sources.available(now), report)
        reason = installation_refusal(report)
        if self._data_dir is None:
            raise InstallationUnavailable(reason)
        return None, Reading(
            SOURCE_INSTALLATION,
            sources.unavailable(reason, now=now, evidence=report.instance_path),
            None,
        )

    # -- operations ------------------------------------------------------------------------

    def sprint_options(self) -> dict[str, Any]:
        """What a sprint can be built from, from the sources that own it.

        Issues are the admissible ones (open, each carrying its owning product), so a client cannot
        assemble a create `_check_ownership` would refuse. Every entry has a `label` beside its id.
        """
        now = self._clock()
        report, installation = self._installation(now=now)
        data_dir = self.data_dir(report)
        read = SourceSet(
            [
                installation,
                self._catalogue(data_dir, now=now),
                self._registry(data_dir, now=now),
                self._head_profiles(now=now),
            ]
        )
        return render(
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "sprint_options",
                "observed_at": sources.isoformat(now),
                "products": SECTIONS.products(read),
                "issues": SECTIONS.issues(read),
                "projects": SECTIONS.projects(read),
                "heads": SECTIONS.heads(read),
                "installation": read.mark(SOURCE_INSTALLATION),
            }
        )

    def sprint_list(self, *, statuses: Sequence[str] | None = None) -> dict[str, Any]:
        """Every sprint and what it is doing; the same `_read_once` and sections as :meth:`sprint_state`.

        `statuses` (`open`, `closed`, `stopped`) filters after the one board pass, at no extra cost.
        """
        now = self._clock()
        wanted = _wanted_statuses(statuses)
        report, installation = self._installation(now=now)
        read = self._read_once(
            report, installation, self.data_dir(report), now=now, listing=frozenset(wanted)
        )

        waits = self._waits()

        def items() -> list[dict[str, Any]]:
            rows, views = read.value(SOURCE_SPRINTS)
            return [
                {
                    **_identity(row, view),
                    **self._work(read.replacing(SOURCE_SPRINTS, (row, view)), now=now, waits=waits),
                    "observer": self._observer(read.replacing(SOURCE_SPRINTS, (row, view))),
                }
                for row, view in zip(rows, views, strict=True)
                if not wanted or str(view["status"]) in wanted
            ]

        return render(
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "sprint_list",
                "observed_at": sources.isoformat(now),
                "filter": {"statuses": sorted(wanted)},
                "sprints": SECTIONS.listing(read, items),
                # Source marks for the document too, so an unreadable board is distinguishable from
                # an installation with no sprints.
                **self._marks(read),
            }
        )

    def sprint_state(self, ref: str) -> dict[str, Any]:
        """One sprint, its observer liveness, and its `work` (the same object a listing item carries).

        Sprint fields and liveness fail apart: an unreadable dispatcher state is reported as unknown
        liveness, not as an observer that is down.
        """
        now = self._clock()
        reference = str(ref or "")
        if not reference:
            raise TaskNotFound("a sprint reference is required")
        report, installation = self._installation(now=now)
        read = self._read_once(report, installation, self.data_dir(report), now=now, sprint=reference)
        row, view = _find(read, reference)
        if row is None and read.answered(SOURCE_SPRINTS):
            raise TaskNotFound(f"the board holds no sprint {reference!r}")
        sprint = read.replacing(SOURCE_SPRINTS, (row, view))
        return render(
            {
                # First key, as `ummanu sprint status` prints it; null when the board did not answer.
                "status": str((row or {}).get("status") or "") or None,
                "schema_version": SCHEMA_VERSION,
                "kind": "sprint",
                "observed_at": sources.isoformat(now),
                "ref": reference,
                "sprint": SECTIONS.sprint(sprint),
                "observer": self._observer(sprint),
                "work": self._work(sprint, now=now, waits=self._waits()),
                **self._marks(read),
            }
        )

    def sprint_comment_delivery(self, ref: str, comment_id: str) -> dict[str, Any]:
        """What happened to one saved comment, from durable state only; writes and wakes nothing.

        `comment` is whether it is on the committed audit, `delivery` where the observer delivery
        machinery has got it to, and `acceptance` states that neither means the observer accepted
        it, naming the deferred issue.
        """
        now = self._clock()
        reference = str(ref or "")
        if not reference:
            raise TaskNotFound("a sprint reference is required")
        identifier = str(comment_id or "")
        if not identifier:
            raise ValidationRefused(
                "reading what happened to a comment needs the identifier the write answered with"
            )
        report, installation = self._installation(now=now)
        read = self._read_once(
            report, installation, self.data_dir(report), now=now, sprint=reference, own_events=True
        )
        row, view = _find(read, reference)
        if row is None and read.answered(SOURCE_SPRINTS):
            raise TaskNotFound(f"the board holds no sprint {reference!r}")
        # Narrowed to this sprint first: `delivery` depends on whether this sprint has ended.
        read = read.replacing(SOURCE_SPRINTS, (row, view))
        return render(
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "sprint_comment_delivery",
                "observed_at": sources.isoformat(now),
                "ref": reference,
                "comment_id": identifier,
                "comment": SECTIONS.comment(read, reference, identifier),
                "delivery": SECTIONS.delivery(read, reference, identifier),
                # Not a section: a fixed statement of what this answer does not mean.
                "acceptance": {"established": False, "issue": ACCEPTANCE_ISSUE, "reason": ACCEPTANCE_NOTICE},
                **self._marks(read),
            }
        )

    def sprint_close_result(self, ref: str, event_id: str) -> dict[str, Any]:
        """What one close decided and left behind; the read half of `SprintOperationLayer.sprint_close`.

        `close` (committed audit), `reservations` (reserved-project index) and `sprint` (board) fail
        apart. `definition_of_done` is a fixed statement that closing never means the goal was reached.
        Writes nothing.
        """
        now = self._clock()
        reference = str(ref or "")
        if not reference:
            raise TaskNotFound("a sprint reference is required")
        identifier = str(event_id or "")
        if not identifier:
            raise ValidationRefused(
                "reading what a close decided needs the identifier the close answered with"
            )
        report, installation = self._installation(now=now)
        read = self._read_once(
            report, installation, self.data_dir(report), now=now, sprint=reference, own_events=True
        )
        row, view = _find(read, reference)
        if row is None and read.answered(SOURCE_SPRINTS):
            raise TaskNotFound(f"the board holds no sprint {reference!r}")
        sprint = read.replacing(SOURCE_SPRINTS, (row, view))
        return render(
            {
                "schema_version": SCHEMA_VERSION,
                "kind": "sprint_close_result",
                "observed_at": sources.isoformat(now),
                "ref": reference,
                "event_id": identifier,
                "close": SECTIONS.close(sprint, reference, identifier),
                "reservations": SECTIONS.reservations(sprint, reference),
                "sprint": SECTIONS.sprint(sprint),
                "definition_of_done": {"satisfied": False, "reason": CLOSE_NOT_DONE},
                **self._marks(read),
            }
        )

    # -- assembly ----------------------------------------------------------------------------

    def _work(self, sprint: SourceSet, *, now: float, waits: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """What one sprint is doing, in the sections a listing and a watched page both carry."""
        current = SECTIONS.current_task(sprint)
        return {
            "current_task": current,
            "current_cards": self._current_cards(sprint, now=now),
            "current_card_state": SECTIONS.current_card_state(sprint, current, now=now),
            "decision": SECTIONS.decision(sprint, SECTIONS.freshness(sprint)),
            "cards": SECTIONS.cards(sprint),
            "degraded_cards": SECTIONS.degraded_cards(sprint),
            "ready_skips": SECTIONS.ready_skips(sprint),
            "checks": SECTIONS.checks(sprint),
            "waiting": SECTIONS.waiting(sprint),
            "waiting_on": _waiting_on(sprint),
            "attention": self._attention(sprint, waits),
            "head_profiles": SECTIONS.head_profiles(sprint),
        }

    def _current_cards(self, sprint: SourceSet, *, now: float) -> list[dict[str, Any]] | None:
        """Every current card in set order, each with its own `current_task`, `current_card_state` and
        `checks` decided as the sprint's would be for it alone; null when the board did not answer.
        With the cards answered, a Done or closed card drops out (`_in_work`)."""
        if not sprint.answered(SOURCE_SPRINTS):
            return None
        row, view = sprint.value(SOURCE_SPRINTS)
        refs = _currents((row, view))
        if sprint.answered(SOURCE_CARDS):
            reference = str((view or row or {}).get("ref") or "")
            linked = list(sprint.value(SOURCE_CARDS).get(reference) or [])
            if SOURCE_CLOSED_CARDS in sprint and sprint.answered(SOURCE_CLOSED_CARDS):
                linked += sprint.value(SOURCE_CLOSED_CARDS).get(reference) or []
            refs = _in_work(refs, linked)
        cards = []
        for card in refs:
            narrowed = sprint.replacing(SOURCE_SPRINTS, (_naming(row, card), _naming(view, card)))
            current = SECTIONS.current_task(narrowed)
            cards.append(
                {
                    "current_task": current,
                    "current_card_state": SECTIONS.current_card_state(narrowed, current, now=now),
                    "checks": SECTIONS.checks(narrowed),
                }
            )
        return cards

    def _waits(self) -> Callable[[], dict[str, Any]]:
        """The bell's board reading for one document: taken (and copied) at most once, however many
        sprints the document holds, and only when a sprint needs it."""
        return functools.cache(lambda: self.owner_events.snapshot())

    def _attention(self, sprint: SourceSet, waits: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Only this sprint's open human-wait events, from the bell's same board reading (`waits`)."""
        if (
            self.owner_events is None
            or not sprint.answered(SOURCE_SPRINTS)
            or not sprint.answered(SOURCE_CARDS)
        ):
            return {"state": "unknown", "event_ids": [], "reason": "human wait source is unavailable"}
        row, _view = sprint.value(SOURCE_SPRINTS)
        if not row or row.get("status") != "open":
            return {"state": "none", "event_ids": [], "reason": None}
        snapshot = waits()
        if snapshot["state"] != "available":
            return {"state": "unknown", "event_ids": [], "reason": snapshot["reason"]}
        identifiers = [
            wait["event_id"] for wait in snapshot["human_waits"] if wait["sprint_ref"] == row["ref"]
        ]
        return {"state": "waiting" if identifiers else "none", "event_ids": identifiers, "reason": None}

    def _observer(self, sprint: SourceSet) -> dict[str, Any]:
        """The sprint's declaration and its observer's liveness (`observer_snapshot`), as two sections."""
        return {"declared": SECTIONS.declaration(sprint), "launch": SECTIONS.launch(sprint)}

    def _marks(self, read: SourceSet) -> dict[str, Any]:
        """The availability of every source of the document, said once for the document."""
        return {
            key: read.mark(key)
            for key in (SOURCE_CARDS, SOURCE_JOURNAL, SOURCE_LIVENESS, SOURCE_INSTALLATION)
        }

    # -- the sources -------------------------------------------------------------------------

    def _read_once(
        self,
        report: InstanceReport | None,
        installation: Reading,
        data_dir: Path,
        *,
        now: float,
        listing: frozenset[str] | None = None,
        sprint: str | None = None,
        own_events: bool = False,
    ) -> SourceSet:
        """Read each source once, preserving independent failures of cards, rows and audit.
        Scope journal reads to selected sprints' current work and structured delivery facts.

        `own_events` also reads the events of `sprint` itself, whether or not it has ended or its row
        could be read, and those its observer's delivery cursors name.
        """
        client = self._client()
        liveness = self._production(data_dir, now=now)
        reader = SprintReader(client, data_dir=data_dir, thresholds=_thresholds(report))
        rows: list[dict[str, Any]] | None = None
        refused: Exception | None = None
        try:
            rows = reader.list(statuses=set(listing or ()), create=False)
            if sprint is not None:
                rows = [row for row in rows if str(row.get("ref") or "") == sprint]
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            refused = exc
        # Only the listed sprints' cards: the whole board holds every card ever archived. With no
        # rows the slice is empty and still reads the store, so the cards' mark is a real attempt.
        cards = self._linked_cards(
            reader, data_dir, now=now, sprints={str(row.get("ref") or "") for row in rows or []}
        )
        linked = cards.value if cards.answered else {}
        closed = Reading(
            SOURCE_CLOSED_CARDS,
            cards.source,
            {ref: [card for card in items if card.get("closed")] for ref, items in linked.items()}
            if cards.answered
            else None,
        )
        production: _Production | None = liveness.value if liveness.answered else None
        # With no rows the slice is empty; the journal's mark then comes from the store's probe.
        references = None if listing is None and sprint is None else _journal_references(rows or [], linked)
        cursors: set[str] = set()
        if own_events and sprint and references is not None:
            references.add(sprint)
            cursors = _delivery_cursors(production, sprint)
        journal = self._journal(client=client, now=now, references=references, cursors=cursors)
        try:
            if rows is None:
                raise refused or LookupError("the sprint board answered nothing")
            reader.project_dod(
                rows,
                linked if cards.answered else None,
                audit=audit_traversal(journal.value if journal.answered else []),
                unavailable=(
                    cards.source.reason
                    if not cards.answered
                    else journal.source.reason
                    if not journal.answered
                    else None
                ),
            )
            linked = {
                ref: [card for card in items if not card.get("closed")] for ref, items in linked.items()
            }
            if cards.answered:
                cards = Reading(SOURCE_CARDS, cards.source, linked)
            # Status-view rules stay in `SprintReader`; it gets the journal handed in, so it cannot
            # fail for the journal's reasons.
            views = reader.status_views(
                rows,
                linked,
                observers=production.observers if production is not None else {},
                headless=headless_cards(production.payload if production is not None else {}),
                audit=audit_traversal(journal.value if journal.answered else []),
            )
            sprints = Reading(SOURCE_SPRINTS, sources.available(now), (rows, views))
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            sprints = Reading(
                SOURCE_SPRINTS,
                sources.unavailable(
                    f"the sprint board could not be read: {_reason(exc)}",
                    now=now,
                    evidence=data_dir / "board" / "cards.ndjson",
                ),
                None,
            )
        return SourceSet(
            [
                installation,
                sprints,
                cards,
                journal,
                liveness,
                self._reservations(data_dir, now=now),
                closed,
                # Last: only `head_profiles` uses it, so its refusal is never attributed elsewhere.
                self._head_profiles(now=now),
            ]
        )

    def _reservations(self, data_dir: Path, *, now: float) -> Reading:
        """The reserved-project index, read once; refused rather than answered `{}`.

        `{}` is safe for the write guard but would wrongly report every reservation as released here.
        """
        path = data_dir / "sprints" / "active-repositories.json"
        try:
            index = require_active_sprint_projects(data_dir)
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_RESERVATIONS,
                sources.unavailable(
                    f"the reserved-project index could not be read: {_reason(exc)}",
                    now=now,
                    evidence=path,
                ),
                None,
            )
        return Reading(SOURCE_RESERVATIONS, sources.available(now), index)

    def _production(self, data_dir: Path, *, now: float) -> Reading:
        """The dispatcher's production state, read and classified once; a refusal is never "nothing runs"."""
        path = data_dir / "dispatcher" / "production-state.json"

        def produce() -> _Production:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise TypeError("the dispatcher production state is not an object")
            return _Production(payload, _observer_rows(payload))

        return read_source(
            SOURCE_LIVENESS,
            produce,
            refusal=lambda exc: f"the dispatcher production state could not be read: {_reason(exc)}",
            now=now,
            evidence=path,
        )

    def _journal(
        self,
        *,
        client: Any,
        now: float,
        references: set[str] | None = None,
        cursors: Collection[str] = (),
    ) -> Reading:
        """The committed audit via `task_audit_for` (`docs/BOARD_STORE.md` §7.3), or a slice of it.

        With `references` the store filters to those refs. An empty slice still goes through the
        store's bounded probe, so the journal's mark is always backed by a real attempt.

        `cursors` are event ids the reader places among those events. One that names an event outside
        the slice, such as one of a card since moved to another sprint, widens it by that event's ref.
        """
        try:
            audit = task_audit_for(client)
            events = audit.events() if references is None else audit.events(references=references)
            missing = set(cursors) - {str(event.get("event_id") or "") for event in events}
            if references is not None and missing:
                named = _cursor_refs(audit, missing) - references
                if named:
                    events = audit.events(references=references | named)
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_JOURNAL,
                sources.unavailable(
                    f"the committed audit journal could not be read: {_reason(exc)}", now=now
                ),
                None,
            )
        return Reading(SOURCE_JOURNAL, sources.available(now), events)

    def _linked_cards(
        self, reader: SprintReader, data_dir: Path, *, now: float, sprints: set[str]
    ) -> Reading:
        """These sprints' cards, in one Pipeline listing, or the reason there are none to show."""
        try:
            linked = reader.linked_cards(sprints=sprints)
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_CARDS,
                sources.unavailable(
                    f"the Pipeline board could not be read: {_reason(exc)}",
                    now=now,
                    evidence=data_dir / "board" / "cards.ndjson",
                ),
                None,
            )
        return Reading(SOURCE_CARDS, sources.available(now), linked)

    def _catalogue(self, data_dir: Path, *, now: float) -> Reading:
        """Products and issues from one `catalogue` pass; one failure marks both sections alike."""
        try:
            store = ProductIssueStore(self._client(), data_dir=data_dir, instance=self._instance_dir())
            # `include_closed=False` matches `_check_ownership`, which refuses closed issues.
            raw_products, raw_issues = store.catalogue(include_closed=False)
            products = [
                {
                    "id": str(product.get("id") or ""),
                    "label": str(product.get("title") or "") or str(product.get("id") or ""),
                    "ref": str(product.get("ref") or ""),
                    "projects": [str(project) for project in product.get("projects") or []],
                }
                for product in raw_products
                if str(product.get("id") or "")
            ]
            issues = [
                {
                    "ref": str(issue.get("ref") or ""),
                    "label": str(issue.get("title") or "") or str(issue.get("ref") or ""),
                    "product": str(issue.get("product") or ""),
                    "kind": str(issue.get("kind") or "") or None,
                    "priority": str(issue.get("priority") or "") or None,
                }
                for issue in raw_issues
                if str(issue.get("ref") or "")
            ]
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_CATALOGUE,
                sources.unavailable(
                    f"the board could not be read: {_reason(exc)}",
                    now=now,
                    evidence=data_dir / "board" / "cards.ndjson",
                ),
                None,
            )
        return Reading(
            SOURCE_CATALOGUE,
            sources.available(now),
            (
                sorted(products, key=lambda item: item["id"]),
                sorted(issues, key=lambda item: item["ref"]),
            ),
        )

    def _registry(self, data_dir: Path, *, now: float) -> Reading:
        """The registered projects and which open sprint holds each, from the sources a create
        refuses against (`registered_projects`, the guard index).
        """
        try:
            registered = sorted(registered_projects(self.instance))
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_REGISTRY,
                sources.unavailable(
                    f"the project registry could not be read: {_reason(exc)}",
                    now=now,
                    evidence=self._instance_dir() / "projects",
                ),
                None,
            )
        # The guard index reads unreadable as empty ("held by nobody"), so ask whether it is
        # established first; `reserved_by` is null when it is not.
        reserved_known = sprint_guard_index_initialized(data_dir)
        held = active_sprint_projects(data_dir) if reserved_known else {}
        return Reading(
            SOURCE_REGISTRY,
            sources.available(now),
            [
                {
                    "id": project,
                    "label": project,
                    "reserved_by": (sorted(held.get(project, [])) if reserved_known else None),
                }
                for project in registered
            ],
        )

    def _head_profiles(self, *, now: float) -> Reading:
        """The installed head profiles; observer eligibility asked of `check_observer_profile`."""
        try:
            registry = installed_heads(self.instance)
            eligible = installed_head_profiles(self.instance)
        except Exception as exc:  # noqa: BLE001 -- confined to this source read
            return Reading(
                SOURCE_HEADS,
                sources.unavailable(
                    f"the head registry could not be read: {_reason(exc)}",
                    now=now,
                    evidence=self._head_registry_evidence(),
                ),
                None,
            )
        profiles = registry.get("profiles") or {}
        role_defaults = {
            str(role): str(profile)
            for role, profile in (registry.get("role_defaults") or {}).items()
            if isinstance(profile, str) and profile
        }
        defaults_by_profile: dict[str, list[str]] = {}
        for role, profile in sorted(role_defaults.items()):
            defaults_by_profile.setdefault(profile, []).append(role)
        items = []
        for profile_id in sorted(profiles):
            entry = profiles[profile_id] if isinstance(profiles[profile_id], dict) else {}
            observer_ok, observer_reason = _observer_eligibility(profile_id, eligible)
            items.append(
                {
                    "id": profile_id,
                    "label": _profile_label(profile_id, entry),
                    "adapter": str(entry.get("adapter") or "") or None,
                    "model": str(entry.get("model") or "") or None,
                    "effort": str(entry.get("effort") or "") or None,
                    "resource": str(entry.get("resource") or "") or None,
                    "observer": observer_ok,
                    "observer_reason": observer_reason,
                    "role_default_for": defaults_by_profile.get(profile_id, []),
                }
            )
        return Reading(
            SOURCE_HEADS,
            sources.available(now),
            {
                "items": items,
                "observer": {"none": NONE_SPELLING, "default": role_defaults.get("observer")},
                "role_defaults": role_defaults,
                "executor_roles": list(EXECUTOR_FIELDS),
            },
        )

    # -- plumbing --------------------------------------------------------------------------

    def _client(self) -> Any:
        """One client for both boards this layer reads: sprints and Product/Issue."""
        try:
            return self._board_client or board_client(self._instance_dir(), serves=(SPRINT, PRODUCT_ISSUE))
        except TaskError as exc:
            raise RuntimeUnavailable(f"the sprint board is not usable: {exc.message}") from exc

    def _head_registry_evidence(self) -> Path:
        """The snapshot a reader would have read, or `instance.yaml` when even its place is unknown."""
        try:
            return installed_pair(self.instance).snapshot
        except HeadRegistryConfigError:
            return self._instance_dir() / "instance.yaml"

    def _instance_dir(self) -> Path:
        return self.instance.parent if self.instance.is_file() else self.instance


def _find(read: SourceSet, reference: str) -> _Sprint:
    """One sprint's row and status view, or `(None, None)` when the board did not answer."""
    if not read.answered(SOURCE_SPRINTS):
        return None, None
    rows, views = read.value(SOURCE_SPRINTS)
    for row, view in zip(rows, views, strict=True):
        if str(row.get("ref") or "") == reference:
            return row, view
    return None, None


def _currents(sprint: _Sprint) -> list[str]:
    """Every current card of the sprint, in set order, under `public_current_tasks`."""
    row, view = sprint
    held = view or row
    if held is None:
        return []
    return public_current_tasks(str(held.get("status") or ""), held["current_tasks"])


def _in_work(refs: list[str], linked: list[dict[str, Any]] | None) -> list[str]:
    """`refs` in set order, less those whose linked card is Done or closed; an unlinked ref stays."""
    ended = {
        str(card.get("ref") or "")
        for card in linked or []
        if isinstance(card, dict) and (card.get("closed") or str(card.get("state") or "") == CardState.DONE)
    }
    return [ref for ref in refs if ref not in ended]


def _naming(held: dict[str, Any] | None, card: str) -> dict[str, Any] | None:
    """A sprint row or view narrowed to one of its current cards."""
    return None if held is None else {**held, "current_task": card}


def _delivery_cursors(production: _Production | None, reference: str) -> set[str]:
    """The event ids this sprint's observer delivery stands on, as the dispatcher's record names them."""
    row = production.observers.get(reference) if production is not None else None
    delivery = (row or {}).get("delivery")
    if not isinstance(delivery, dict):
        return set()
    return {str(delivery.get(name) or "") for name in ("acknowledged_through", "through_event")} - {""}


def _journal_references(rows: list[dict[str, Any]], linked: dict[str, list[dict[str, Any]]]) -> set[str]:
    """Scope audit to current work and structured DoD facts, including archived linked cards."""
    references: set[str] = set()
    for row in rows:
        if str(row.get("status") or "") in SPRINT_TERMINAL_STATUSES and not row["dod"]["structured"]:
            continue
        reference = str(row.get("ref") or "")
        references.add(reference)
        references.update(str(card) for card in row["current_tasks"])
        references.update(
            str(card.get("ref") or "") for card in linked.get(reference) or [] if isinstance(card, dict)
        )
    references.discard("")
    return references


def _wanted_statuses(statuses: Sequence[str] | None) -> set[str]:
    """The status filter; an unknown status is a `validation` refusal, never an empty listing."""
    wanted = {str(status) for status in statuses or ()}
    unknown = sorted(wanted - SPRINT_STATUSES)
    if unknown:
        raise ValidationRefused(
            f"unknown sprint statuses: {', '.join(unknown)}; this product has "
            + ", ".join(sorted(SPRINT_STATUSES))
        )
    return wanted


def _identity(row: dict[str, Any], view: dict[str, Any]) -> dict[str, Any]:
    """Which sprint this is, and what it was opened for, from the status view that already has it."""
    return {
        "ref": str(view.get("ref") or ""),
        "goal": str(view.get("goal") or ""),
        "status": str(view.get("status") or ""),
        "product": view.get("product"),
        "issues": view.get("issues"),
        "reservations": view.get("reservations"),
        "repositories": row.get("repositories") or [],
        "executors": view.get("executors") or stored_executors({}),
        "po_session": view.get("po_session"),
        "allowed_productions": list(view.get("allowed_productions") or []),
        "owner_decisions": list(view.get("owner_decisions") or []),
        "local_run_exceptions": view.get("local_run_exceptions", []),
        "dod": row["dod"],
        "budget": view.get("budget"),
    }


def _thresholds(report: InstanceReport | None) -> dict[str, int] | None:
    """The installation's budget thresholds, or `None` (product defaults) when the config is invalid."""
    instance = report.instance if report is not None else None
    thresholds = instance.get("sprint_budget") if isinstance(instance, dict) else None
    return thresholds if isinstance(thresholds, dict) else None


def _observer_rows(production: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The dispatcher's observer rows, keyed by sprint, classified once for the whole document."""
    if production is None:
        return {}
    return {
        str(row.get("sprint") or ""): row
        for row in observer_snapshot(production)
        if str(row.get("sprint") or "")
    }


def _profile_label(profile_id: str, profile: dict[str, Any]) -> str:
    """A pickable label: adapter, pinned model (or "default model") and effort; the id stays separate."""
    parts = [str(profile.get("adapter") or "").strip() or profile_id]
    parts.append(str(profile.get("model") or "").strip() or "default model")
    effort = str(profile.get("effort") or "").strip()
    if effort:
        parts.append(f"{effort} effort")
    return " · ".join(parts)


def _observer_eligibility(profile_id: str, eligible: set[str]) -> tuple[bool, str | None]:
    """Whether a sprint may declare this profile as its observer, decided by the create's own check."""
    try:
        check_observer_profile(head_choice(profile_id), eligible, subject="sprint")
    except ObserverMetadataError as exc:
        return False, exc.message
    return True, None


__all__ = ["SCHEMA_VERSION", "SprintReadLayer"]
