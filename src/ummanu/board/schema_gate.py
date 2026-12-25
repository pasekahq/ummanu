"""The board store's schema gate: operational code refuses a schema older than itself (§7.4).

Every operational connection to the board store reads Alembic's version table once when it opens,
through :func:`require`, before any statement that depends on the schema; doctor reads the same answer
through :func:`assess`.

* **current**: exactly `migrate.EXPECTED_SCHEMA_REVISION`. The path of every healthy read: one read,
  and no Alembic or SQLAlchemy import.
* **owed**: a revision of this build's lineage short of its head, or no version table. Refused with code
  `schema_owed` and the owed migrations. Nothing is cached, so the same client reads again after the
  upgrade.
* **ahead**: a revision outside this build's lineage. Not refused: the previous build's dispatcher
  finishes its work while a release applies additive migrations. A migration that drops or renames
  what the older build reads is not made safe here.

Provisioning, migration and restore use their own connections and never pass this gate, which would
refuse the run that repairs the refusal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ummanu.board.migrate import EXPECTED_SCHEMA_REVISION

#: The refusal code, whatever family of error carries it.
SCHEMA_OWED = "schema_owed"

CURRENT = "current"
OWED = "owed"
AHEAD = "ahead"
#: Doctor's further answers (:func:`inspect_instance`): nothing to read, or no reading.
NOT_CONFIGURED = "not_configured"
UNAVAILABLE = "unavailable"

VERSION_QUERY = "SELECT version_num FROM alembic_version"


@dataclass(frozen=True)
class SchemaAssessment:
    """What one read of the version table says about the store against this build."""

    state: str
    #: The revisions the version table holds, sorted; empty when there is no schema at all.
    actual: tuple[str, ...]
    expected: str
    #: The migrations this store owes, in application order; empty unless `state` is owed.
    pending: tuple[str, ...] = field(default=())

    @property
    def owed(self) -> bool:
        return self.state == OWED

    @property
    def actual_text(self) -> str | None:
        return ", ".join(self.actual) or None

    def describe(self) -> str:
        if self.state == CURRENT:
            return f"the board store schema is current at {self.expected}"
        if self.state == AHEAD:
            return (
                f"the board store is at schema revision {self.actual_text}, which this build's "
                f"migrations (head {self.expected}) do not contain: a later build migrated it, and "
                "this build keeps reading it as additive"
            )
        where = (
            f"is at schema revision {self.actual_text}"
            if self.actual
            else "has no schema at all (no Alembic version table)"
        )
        return (
            f"the board store {where} and this build expects {self.expected}; it owes "
            f"{len(self.pending)} migration(s), in order: {', '.join(self.pending)}. "
            "Refusing to read or write through a schema older than this build: the upgrade "
            "applies them"
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "actual": self.actual_text,
            "expected": self.expected,
            "pending": list(self.pending),
        }


class SchemaOwed(Exception):
    """The mixin every family's schema refusal carries: code `schema_owed` and the assessment.

    Concrete classes subclass this and their own family (`TaskError`, `PoStoreError`,
    `OwnerEventsUnavailable`), so a caller keeps catching its family.
    """

    code = SCHEMA_OWED
    assessment: SchemaAssessment

    @property
    def actual(self) -> str | None:
        return self.assessment.actual_text

    @property
    def expected(self) -> str:
        return self.assessment.expected

    @property
    def pending(self) -> tuple[str, ...]:
        return self.assessment.pending


def classify(actual: tuple[str, ...], expected: str = EXPECTED_SCHEMA_REVISION) -> SchemaAssessment:
    """The assessment of a version table holding `actual`, against `expected`.

    Only a store that is not current consults the Alembic graph, for its lineage.
    """
    actual = tuple(sorted(actual))
    if actual == (expected,):
        return SchemaAssessment(CURRENT, actual, expected)
    from ummanu.board.migrate import lineage

    walked = lineage(expected)
    if not actual:
        return SchemaAssessment(OWED, actual, expected, walked)
    if any(revision not in walked for revision in actual):
        return SchemaAssessment(AHEAD, actual, expected)
    furthest = max(walked.index(revision) for revision in actual)
    return SchemaAssessment(OWED, actual, expected, walked[furthest + 1 :])


def assess(connection: Any, expected: str = EXPECTED_SCHEMA_REVISION) -> SchemaAssessment:
    """Read the version table on a psycopg connection and classify it.

    A missing version table means never migrated; any other driver failure is raised untranslated. The
    read leaves a transaction open (aborted when the table was missing) for the caller to end.
    """
    import psycopg

    try:
        rows = connection.execute(VERSION_QUERY).fetchall()
    except psycopg.errors.UndefinedTable:
        rows = []
    return classify(tuple(str(row[0]) for row in rows), expected)


def inspect_instance(instance_dir: Any, *, role: str = "read") -> dict[str, Any]:
    """Doctor's read-only view of one installation's store: :func:`assess` as a JSON-ready dict.

    Beyond the states of :func:`classify`: `not_configured` (no `board-store.env`) and `unavailable`
    (configured, but the version table could not be read), each with a `reason`.
    """
    from ummanu.board.store import BoardStoreError, enforce_exclusion, parse, store_path

    base: dict[str, Any] = {"actual": None, "expected": EXPECTED_SCHEMA_REVISION, "pending": []}
    path = store_path(instance_dir)
    if not path.exists() and not path.is_symlink():
        return {
            **base,
            "state": NOT_CONFIGURED,
            "reason": "no board-store.env; the board store is not configured",
        }
    try:
        # `board_store.resolve`'s refusal of a tracked file, without the exclusion write it would make.
        enforce_exclusion(instance_dir, dry_run=True)
        credentials = parse(path).for_role(role)
        import psycopg
    except (BoardStoreError, ImportError) as exc:
        return {**base, "state": UNAVAILABLE, "reason": f"the board store is not usable: {exc}"}
    try:
        with psycopg.connect(credentials.conninfo(), connect_timeout=5) as connection:
            try:
                assessment = assess(connection)
            finally:
                connection.rollback()
    except psycopg.Error as exc:
        first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        return {**base, "state": UNAVAILABLE, "reason": f"the board store schema could not be read: {first}"}
    except Exception as exc:  # noqa: BLE001 - an unreadable migration graph is an unavailable answer too
        return {
            **base,
            "state": UNAVAILABLE,
            "reason": f"the board store schema could not be assessed: {exc}",
        }
    return {**assessment.to_json(), "message": assessment.describe()}


def require(connection: Any, refusal: type[SchemaOwed]) -> SchemaAssessment:
    """:func:`assess`, raising `refusal(assessment)` when the store owes migrations."""
    assessment = assess(connection)
    if assessment.owed:
        raise refusal(assessment)
    return assessment


__all__ = [
    "AHEAD",
    "CURRENT",
    "NOT_CONFIGURED",
    "OWED",
    "SCHEMA_OWED",
    "UNAVAILABLE",
    "VERSION_QUERY",
    "SchemaAssessment",
    "SchemaOwed",
    "assess",
    "classify",
    "inspect_instance",
    "require",
]
