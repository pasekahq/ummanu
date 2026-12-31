"""The board store's schema as SQLAlchemy models: the source of truth for ``docs/BOARD_STORE.md`` §3.

The Alembic revisions build the database; ``tests/test_board_store_schema.py`` compares the migrated
result with this metadata and fails on drift. Closed vocabularies are `CheckConstraint`, never reference
tables, and every constraint §3.13 defers to step 2 carries ``use_alter=True``. Alembic's own
``alembic_version`` table is not declared here.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TIMESTAMP
from sqlalchemy.orm import DeclarativeBase

from ummanu.board.budget_candidates import CANDIDATE_PREDICATE

#: The only time type in this schema (§3).
TIMESTAMPTZ = TIMESTAMP(timezone=True)


class Base(DeclarativeBase):
    pass


metadata = Base.metadata

#: The allocator for `sprint:N` (§9). Not a column default: the number is handed out before the row exists.
SPRINT_NUMBER_SEQ = sa.Sequence("sprint_number_seq", metadata=metadata)

#: The board-client identity of Cards, separate from the public per-project task numbers.
CARD_BOARD_KEY_SEQ = sa.Sequence("card_board_key_seq", metadata=metadata, start=1, maxvalue=1_999_999_999)


# --- §3.1 Products, projects, repositories ------------------------------------------------


class Product(Base):
    __tablename__ = "products"

    product_id = sa.Column(sa.Text, primary_key=True)  # "ummanu"
    board_key = sa.Column(sa.BigInteger, nullable=False, unique=True)
    ref = sa.Column(sa.Text, sa.Computed("'product:' || product_id", persisted=True))
    title = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=False, server_default=sa.text("''"))
    state = sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'"))
    extensions = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    updated_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.UniqueConstraint("ref"),
        sa.CheckConstraint("title <> ''"),
        sa.CheckConstraint("state IN ('active','archived')"),
    )


class Project(Base):
    __tablename__ = "projects"

    project_id = sa.Column(sa.Text, primary_key=True)  # registry id, e.g. "ummanu"
    enabled = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true"))
    plane = sa.Column(sa.Text, nullable=False, server_default=sa.text("'project'"))
    adapter = sa.Column(sa.Text)
    orca_binding = sa.Column(sa.Text)
    # false: referenced by history, absent from the registry
    registry_present = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true"))


class Repository(Base):
    __tablename__ = "repositories"

    repository_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    project_id = sa.Column(sa.Text, sa.ForeignKey("projects.project_id"))
    path = sa.Column(sa.Text, nullable=False)  # absolute working-tree path
    remote = sa.Column(sa.Text)
    default_branch = sa.Column(sa.Text, nullable=False, server_default=sa.text("'main'"))
    role = sa.Column(sa.Text, nullable=False, server_default=sa.text("'primary'"))

    __table_args__ = (
        sa.CheckConstraint("role IN ('primary','curator_root')"),
        sa.UniqueConstraint("path"),
        sa.Index(
            "repositories_one_primary",
            "project_id",
            unique=True,
            postgresql_where=sa.text("role = 'primary'"),
        ),
    )


class ProductProject(Base):
    """`Product.projects`."""

    __tablename__ = "product_projects"

    product_id = sa.Column(
        sa.Text, sa.ForeignKey("products.product_id", ondelete="CASCADE"), primary_key=True
    )
    project_id = sa.Column(sa.Text, sa.ForeignKey("projects.project_id"), primary_key=True)


# --- §3.2 Issues --------------------------------------------------------------------------


class Issue(Base):
    __tablename__ = "issues"

    issue_id = sa.Column(sa.Text, primary_key=True)  # the 20-hex suffix of issue:<id>
    board_key = sa.Column(sa.BigInteger, nullable=False, unique=True)
    ref = sa.Column(sa.Text, sa.Computed("'issue:' || issue_id", persisted=True))
    product_id = sa.Column(sa.Text, sa.ForeignKey("products.product_id"), nullable=False)
    title = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=False, server_default=sa.text("''"))
    issue_kind = sa.Column(sa.Text, nullable=False)
    priority = sa.Column(sa.Text, nullable=False)
    state = sa.Column(sa.Text, nullable=False, server_default=sa.text("'open'"))
    close_reason = sa.Column(sa.Text)
    github_repository = sa.Column(sa.Text)  # owner/repo of the mirrored GitHub issue
    github_number = sa.Column(sa.Integer)
    # Provenance the schema does not name, like `tasks.extensions` (§8.2).
    extensions = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))  # (J6)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    updated_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.UniqueConstraint("ref"),
        sa.CheckConstraint("title <> ''"),
        sa.CheckConstraint("issue_kind IN ('bug','feature','question','improvement')"),
        sa.CheckConstraint("priority IN ('P0','P1','P2','P3')"),
        sa.CheckConstraint("state IN ('open','closed')"),
        sa.CheckConstraint("close_reason IN ('resolved','invalid','duplicate','wont_do')"),
        sa.CheckConstraint(
            "(state = 'closed') = (close_reason IS NOT NULL)",
            name="issue_close_reason_matches_state",
        ),
        sa.CheckConstraint(
            "(github_repository IS NULL) = (github_number IS NULL)",
            name="issue_github_link_is_whole",
        ),
    )


# --- §3.3 Sprints -------------------------------------------------------------------------


class Sprint(Base):
    __tablename__ = "sprints"

    # The identity is the reference (§9), because not every reference is numbered; `sprint_number`
    # serves §9's allocator.
    ref = sa.Column(sa.Text, primary_key=True)  # "sprint:<N>", or another "sprint:..." spelling
    board_key = sa.Column(sa.BigInteger, nullable=False, unique=True)
    sprint_number = sa.Column(sa.Integer, autoincrement=False)  # N in sprint:N, NULL when unnumbered
    goal = sa.Column(sa.Text, nullable=False)
    definition_of_done = sa.Column(sa.Text, nullable=False)
    product_id = sa.Column(sa.Text, sa.ForeignKey("products.product_id"))
    status = sa.Column(sa.Text, nullable=False, server_default=sa.text("'open'"))
    observer = sa.Column(JSONB)  # (J1)
    worker_pin = sa.Column(sa.Text)
    reviewer_pin = sa.Column(sa.Text)
    # The sprint's PO session, and the productions its operations may touch; null and empty mean undeclared.
    po_session = sa.Column(sa.Text)
    allowed_productions = sa.Column(ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]"))
    owner_decisions = sa.Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    # Addressable DoD items; NULL for a sprint whose DoD is only the text above.
    dod_items = sa.Column(JSONB)
    local_run_exceptions = sa.Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    # Runs the sprint may dispatch and runs it dispatched, one `sprint_e2e_charges` row each.
    e2e_budget = sa.Column(sa.Integer, nullable=False, server_default=sa.text("3"))
    e2e_used = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    # Both cursors are scoped to this sprint by composite foreign key, not by a bare existence check (§3.3).
    current_task_ref = sa.Column(sa.Text)
    resume_id = sa.Column(sa.BigInteger)
    close_reason = sa.Column(sa.Text)
    closeout_document = sa.Column(sa.Text)  # state/knowledge path, not the prose
    source_audit = sa.Column(JSONB)  # (J2)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    updated_at = sa.Column(TIMESTAMPTZ, nullable=False)
    closed_at = sa.Column(TIMESTAMPTZ)

    __table_args__ = (
        sa.UniqueConstraint("sprint_number"),
        sa.CheckConstraint("ref ~ '^sprint:'", name="sprint_ref_is_a_sprint_reference"),
        # A numbered reference has exactly its own number, so `sprint_number_seq` cannot hand out a
        # number some `sprint:N` already spells.
        sa.CheckConstraint(
            "(ref ~ '^sprint:[0-9]+$') = (sprint_number IS NOT NULL) AND "
            "(sprint_number IS NULL OR ref = 'sprint:' || sprint_number)",
            name="sprint_number_agrees_with_ref",
        ),
        sa.CheckConstraint("status IN ('open','closed','stopped')"),
        sa.CheckConstraint("(status = 'open') = (closed_at IS NULL)", name="sprint_closed_has_time"),
        sa.CheckConstraint("e2e_budget >= 0 AND e2e_used >= 0", name="sprint_e2e_counts_are_not_negative"),
        sa.CheckConstraint(
            "jsonb_typeof(owner_decisions) = 'array'", name="sprint_owner_decisions_are_array"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(local_run_exceptions) = 'array'", name="sprint_local_runs_are_array"
        ),
        sa.CheckConstraint(
            "dod_items IS NULL OR jsonb_typeof(dod_items) = 'array'", name="sprint_dod_items_are_array"
        ),
        # Both relations are mutual, so they are emitted as ALTER TABLE after every table is created (§3.13).
        sa.ForeignKeyConstraint(
            ["current_task_ref", "ref"],
            ["tasks.task_ref", "tasks.sprint_ref"],
            name="sprint_current_task_is_in_this_sprint",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["resume_id", "ref"],
            ["sprint_resumes.resume_id", "sprint_resumes.sprint_ref"],
            name="sprint_resume_is_of_this_sprint",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
    )


class SprintRepository(Base):
    __tablename__ = "sprint_repositories"

    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), primary_key=True)
    repository_id = sa.Column(sa.BigInteger, sa.ForeignKey("repositories.repository_id"), primary_key=True)
    ordinal = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))


class SprintIssue(Base):
    __tablename__ = "sprint_issues"

    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), primary_key=True)
    issue_id = sa.Column(sa.Text, sa.ForeignKey("issues.issue_id"), primary_key=True)
    ordinal = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))


class SprintCurrentTask(Base):
    """One current card of a sprint; `sprints.current_task_ref` names the lowest ordinal."""

    __tablename__ = "sprint_current_tasks"

    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), primary_key=True)
    task_ref = sa.Column(sa.Text, primary_key=True)
    ordinal = sa.Column(sa.Integer, nullable=False)

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["task_ref", "sprint_ref"],
            ["tasks.task_ref", "tasks.sprint_ref"],
            name="sprint_current_task_set_is_in_this_sprint",
            deferrable=True,
            initially="DEFERRED",
        ),
    )


class SprintResume(Base):
    """Append-only; `sprints.resume_id` names the live one."""

    __tablename__ = "sprint_resumes"

    resume_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), nullable=False)
    selected_step = sa.Column(sa.Text, nullable=False)
    selected_why = sa.Column(sa.Text, nullable=False)
    rejected_alternatives = sa.Column(sa.Text, nullable=False)
    current_task = sa.Column(sa.Text, nullable=False)
    dod_state = sa.Column(sa.Text, nullable=False)
    next_safe_step = sa.Column(sa.Text, nullable=False)
    recorded_at = sa.Column(TIMESTAMPTZ, nullable=False)
    # Restore keeps malformed legacy evidence so freshness can report it as stale.
    recorded_at_source = sa.Column(sa.Text)
    po_request = sa.Column(JSONB)

    # The target a scoped foreign key needs; redundant with the primary key by design.
    __table_args__ = (
        sa.UniqueConstraint("resume_id", "sprint_ref"),
        sa.CheckConstraint(
            "po_request IS NULL OR jsonb_typeof(po_request) = 'object'",
            name="sprint_resume_po_request_is_object",
        ),
    )


# --- §3.4 Budget --------------------------------------------------------------------------


class SprintE2eCharge(Base):
    """One e2e run charged to a sprint's e2e budget (`board/e2e_budget.py`).

    Written with `sprints.e2e_used`'s increment, in the transaction of the run's dispatch intent; the
    dispatch id is the key, so a run is never charged twice.
    """

    __tablename__ = "sprint_e2e_charges"

    dispatch_id = sa.Column(sa.Text, primary_key=True)
    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), nullable=False)
    task_ref = sa.Column(sa.Text, nullable=False)
    charged_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (sa.Index("sprint_e2e_charges_by_sprint", "sprint_ref"),)


class SprintBudgetEvent(Base):
    __tablename__ = "sprint_budget_events"

    budget_event_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), nullable=False)
    event_type = sa.Column(sa.Text, nullable=False)
    charged = sa.Column(sa.Boolean, nullable=False)
    task_ref = sa.Column(sa.Text)
    reason = sa.Column(sa.Text, nullable=False)
    request_id = sa.Column(sa.Text, nullable=False)  # references `requests`; see §3.9
    occurred_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.CheckConstraint(
            "event_type IN ('red_review','blocked','red_ci','preempt','recreated_task','hotfix',"
            "'infrastructure_blocked')"
        ),
        sa.CheckConstraint(
            "charged = (event_type <> 'infrastructure_blocked')", name="budget_charge_matches_type"
        ),
        sa.ForeignKeyConstraint(
            ["task_ref", "sprint_ref"],
            ["tasks.task_ref", "tasks.sprint_ref"],
            name="budget_card_is_in_this_sprint",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "sprint_ref"],
            ["requests.request_id", "requests.ref"],
            name="budget_event_claims_its_request",
            use_alter=True,
        ),
    )


# --- §3.5 Cards (tasks) -------------------------------------------------------------------


class Task(Base):
    __tablename__ = "tasks"

    task_ref = sa.Column(sa.Text, primary_key=True)  # "<project>-<task_number>"
    board_key = sa.Column(
        sa.BigInteger,
        CARD_BOARD_KEY_SEQ,
        server_default=CARD_BOARD_KEY_SEQ.next_value(),
        nullable=False,
        unique=True,
    )
    # NULL for a card that names no project: the board's silence is stored, not refused or invented.
    project_id = sa.Column(sa.Text, sa.ForeignKey("projects.project_id"))
    task_number = sa.Column(sa.Integer, nullable=False)
    title = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=False, server_default=sa.text("''"))
    # NULL for a card that names no type, never an invented one.
    task_type = sa.Column(sa.Text)
    state = sa.Column(sa.Text, nullable=False)
    # Whether the card is reviewed, as its creator chose; readers take NULL (no stored choice) as `required`.
    review = sa.Column(sa.Text)
    # A research card that touches live systems within the bounds its description declares.
    live_impact = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false"))
    archived = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false"))
    position = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    sprint_ref = sa.Column(
        sa.Text,
        sa.ForeignKey("sprints.ref", deferrable=True, initially="DEFERRED"),
    )
    claim_worker = sa.Column(sa.Text)
    claimed_at = sa.Column(TIMESTAMPTZ)
    # workspace
    slug = sa.Column(sa.Text)
    base_branch = sa.Column(sa.Text)
    seed_ref = sa.Column(sa.Text)
    # routing
    complexity = sa.Column(sa.Text, nullable=False, server_default=sa.text("'standard'"))
    family_preference = sa.Column(sa.Text, nullable=False, server_default=sa.text("'auto'"))
    head_override = sa.Column(sa.Text)
    review_head_override = sa.Column(sa.Text)
    resolved_worker_head = sa.Column(sa.Text)
    resolved_worker_family = sa.Column(sa.Text)
    resolved_review_head = sa.Column(sa.Text)
    resolved_review_family = sa.Column(sa.Text)
    routing_reason = sa.Column(sa.Text)
    quota_snapshot_at = sa.Column(TIMESTAMPTZ)
    codex_launch_mode = sa.Column(sa.Text)
    retry_same = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    retry_switch = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    extensions = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))  # (J3)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    updated_at = sa.Column(TIMESTAMPTZ, nullable=False)
    # NULL is an honest unknown for rows created before the store observed column moves.
    date_moved = sa.Column(TIMESTAMPTZ)

    __table_args__ = (
        sa.CheckConstraint("title <> ''"),
        sa.CheckConstraint(
            "task_type IS NULL OR task_type IN ('code','research','infra','decision','operation','wait')",
            name="task_type_is_a_known_type_or_nothing",
        ),
        sa.CheckConstraint(
            "review IS NULL OR review IN ('required','skipped')",
            name="task_review_is_a_known_choice_or_nothing",
        ),
        sa.CheckConstraint(
            "NOT live_impact OR task_type IS NOT DISTINCT FROM 'research'",
            name="task_live_impact_is_research_only",
        ),
        sa.CheckConstraint(
            "state IN ('issues','ready','in_progress','validate','ci','review','assessment','post_merge_ci',"
            "'blocked','done')",
            name="task_state_in_vocabulary",
        ),
        sa.CheckConstraint("complexity IN ('cheap','standard','hard','frontier')"),
        sa.CheckConstraint("family_preference IN ('auto','claude','codex')"),
        sa.CheckConstraint("codex_launch_mode IN ('tui')"),
        sa.CheckConstraint("retry_same >= 0"),
        sa.CheckConstraint("retry_switch >= 0"),
        sa.CheckConstraint(
            "board_key > 0 AND board_key < 2000000000", name="task_board_key_is_in_card_range"
        ),
        sa.CheckConstraint("task_number < 2000000000", name="task_number_is_in_card_key_range"),
        sa.UniqueConstraint("project_id", "task_number"),
        # The target of the sprint's scoped cursor and decision keys (§3.3, §3.8); redundant with the
        # primary key by design.
        sa.UniqueConstraint("task_ref", "sprint_ref"),
    )


class TaskRetryHead(Base):
    """`retry_heads`."""

    __tablename__ = "task_retry_heads"

    task_ref = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref", ondelete="CASCADE"), primary_key=True)
    ordinal = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    head = sa.Column(sa.Text, nullable=False)


class TaskIssue(Base):
    __tablename__ = "task_issues"

    task_ref = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref", ondelete="CASCADE"), primary_key=True)
    issue_id = sa.Column(sa.Text, sa.ForeignKey("issues.issue_id"), primary_key=True)


class TaskDependency(Base):
    """`blocked_by`.

    `depends_on` is always the reference as the card writes it, even when the board holds no such card;
    `depends_on_task` is the same reference as a foreign key, set exactly when it does.
    """

    __tablename__ = "task_dependencies"

    task_ref = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref", ondelete="CASCADE"), primary_key=True)
    depends_on = sa.Column(sa.Text, primary_key=True)
    depends_on_task = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref"))

    __table_args__ = (
        sa.CheckConstraint("task_ref <> depends_on", name="no_self_dependency"),
        sa.CheckConstraint(
            "depends_on_task IS NULL OR depends_on_task = depends_on",
            name="dependency_resolution_is_the_same_reference",
        ),
    )


class TaskSupersession(Base):
    """`supersedes`."""

    __tablename__ = "task_supersessions"

    task_ref = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref", ondelete="CASCADE"), primary_key=True)
    supersedes = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref"), nullable=False)
    recorded_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (sa.CheckConstraint("task_ref <> supersedes", name="no_self_supersession"),)


# --- §3.6 Reservations --------------------------------------------------------------------


class SprintProject(Base):
    __tablename__ = "sprint_projects"

    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), primary_key=True)
    project_id = sa.Column(sa.Text, sa.ForeignKey("projects.project_id"), primary_key=True)
    ordinal = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    reserved = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("true"))
    reserved_at = sa.Column(TIMESTAMPTZ, nullable=False)
    released_at = sa.Column(TIMESTAMPTZ)

    __table_args__ = (
        sa.CheckConstraint("reserved = (released_at IS NULL)", name="reserved_matches_release"),
        sa.Index(
            "sprint_projects_one_live_reservation",
            "project_id",
            unique=True,
            postgresql_where=sa.text("reserved"),
        ),
    )


# --- §3.7 Comments ------------------------------------------------------------------------


class SprintComment(Base):
    __tablename__ = "sprint_comments"

    comment_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), nullable=False)
    marker = sa.Column(sa.Text)  # "po", "sprint:resume", NULL for unmarked
    body = sa.Column(sa.Text, nullable=False)
    actor_role = sa.Column(sa.Text)
    actor_id = sa.Column(sa.Text)
    # Unique per claimed request. `requests` (§3.9) is created later, hence a §3.13 step 2 foreign key.
    request_id = sa.Column(sa.Text)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.UniqueConstraint("request_id"),
        sa.ForeignKeyConstraint(
            ["request_id", "sprint_ref"],
            ["requests.request_id", "requests.ref"],
            name="sprint_comment_claims_its_request",
            use_alter=True,
        ),
    )


class TaskComment(Base):
    __tablename__ = "task_comments"

    comment_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    task_ref = sa.Column(sa.Text, sa.ForeignKey("tasks.task_ref", ondelete="CASCADE"), nullable=False)
    marker = sa.Column(sa.Text)  # role, or report:/review:/decision:*
    body = sa.Column(sa.Text, nullable=False)
    actor_role = sa.Column(sa.Text)
    actor_id = sa.Column(sa.Text)
    request_id = sa.Column(sa.Text)  # FK added in §3.13 step 2
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.UniqueConstraint("request_id"),
        sa.Index("task_comments_by_task", "task_ref", "created_at"),
        sa.ForeignKeyConstraint(
            ["request_id", "task_ref"],
            ["requests.request_id", "requests.ref"],
            name="task_comment_claims_its_request",
            use_alter=True,
        ),
    )


class IssueComment(Base):
    __tablename__ = "issue_comments"

    comment_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    issue_id = sa.Column(sa.Text, sa.ForeignKey("issues.issue_id", ondelete="CASCADE"), nullable=False)
    marker = sa.Column(sa.Text)  # role, or issue:* (§8.1)
    body = sa.Column(sa.Text, nullable=False)
    actor_role = sa.Column(sa.Text)
    actor_id = sa.Column(sa.Text)
    request_id = sa.Column(sa.Text)  # FK added in §3.13 step 2
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    # The generated ref the composite claim key joins on.
    issue_ref = sa.Column(sa.Text, sa.Computed("'issue:' || issue_id", persisted=True))

    __table_args__ = (
        sa.UniqueConstraint("request_id"),
        sa.Index("issue_comments_by_issue", "issue_id", "created_at"),
        sa.ForeignKeyConstraint(
            ["request_id", "issue_ref"],
            ["requests.request_id", "requests.ref"],
            name="issue_comment_claims_its_request",
            use_alter=True,
        ),
    )


class ProductComment(Base):
    __tablename__ = "product_comments"

    comment_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    product_id = sa.Column(sa.Text, sa.ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)
    marker = sa.Column(sa.Text)
    body = sa.Column(sa.Text, nullable=False)
    actor_role = sa.Column(sa.Text)
    actor_id = sa.Column(sa.Text)
    request_id = sa.Column(sa.Text)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    product_ref = sa.Column(sa.Text, sa.Computed("'product:' || product_id", persisted=True))

    __table_args__ = (
        sa.UniqueConstraint("request_id"),
        sa.Index("product_comments_by_product", "product_id", "created_at"),
        sa.ForeignKeyConstraint(
            ["request_id", "product_ref"],
            ["requests.request_id", "requests.ref"],
            name="product_comment_claims_its_request",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
    )


# --- §3.8 Sprint decisions ----------------------------------------------------------------


class SprintDecision(Base):
    __tablename__ = "sprint_decisions"

    decision_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    sprint_ref = sa.Column(sa.Text, sa.ForeignKey("sprints.ref", ondelete="CASCADE"), nullable=False)
    subject_kind = sa.Column(sa.Text, nullable=False)
    # Both subjects are scoped to this sprint below; neither is a bare existence check.
    issue_id = sa.Column(sa.Text)
    task_ref = sa.Column(sa.Text)
    verdict = sa.Column(sa.Text, nullable=False)
    actual = sa.Column(sa.Text)
    reason = sa.Column(sa.Text, nullable=False)
    # References `requests`, deliberately NOT unique: one close claims one id and writes one decision
    # per declared issue and per remaining card (§3.9).
    request_id = sa.Column(sa.Text, nullable=False)
    decided_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.CheckConstraint("subject_kind IN ('issue','card')"),
        sa.CheckConstraint(
            "(subject_kind = 'issue' AND issue_id IS NOT NULL AND task_ref IS NULL) OR "
            "(subject_kind = 'card'  AND task_ref IS NOT NULL AND issue_id IS NULL)",
            name="decision_subject_is_exactly_one",
        ),
        sa.CheckConstraint(
            "(subject_kind = 'issue' AND verdict IN "
            "('resolved','invalid','duplicate','wont_do','open','already_closed')) OR "
            "(subject_kind = 'card'  AND verdict IN ('done','drop','already_moved'))",
            name="decision_verdict_in_vocabulary",
        ),
        sa.CheckConstraint(
            "(verdict IN ('already_closed','already_moved')) = (actual IS NOT NULL)",
            name="decision_actual_only_on_confirmation",
        ),
        sa.CheckConstraint("reason <> ''"),
        sa.Index(
            "sprint_decisions_one_per_issue",
            "sprint_ref",
            "issue_id",
            unique=True,
            postgresql_where=sa.text("issue_id IS NOT NULL"),
        ),
        sa.Index(
            "sprint_decisions_one_per_card",
            "sprint_ref",
            "task_ref",
            unique=True,
            postgresql_where=sa.text("task_ref IS NOT NULL"),
        ),
        sa.ForeignKeyConstraint(
            ["sprint_ref", "issue_id"],
            ["sprint_issues.sprint_ref", "sprint_issues.issue_id"],
            name="decided_issue_is_declared_by_this_sprint",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["task_ref", "sprint_ref"],
            ["tasks.task_ref", "tasks.sprint_ref"],
            name="decided_card_is_in_this_sprint",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "sprint_ref"],
            ["requests.request_id", "requests.ref"],
            name="decision_belongs_to_its_close_request",
            use_alter=True,
        ),
    )


# --- §3.9 Request ownership, events and idempotency ---------------------------------------


class Request(Base):
    __tablename__ = "requests"

    request_id = sa.Column(sa.Text, primary_key=True)  # the whole installation's one namespace
    operation = sa.Column(sa.Text, nullable=False)  # "card.comment", "sprint.close", …
    intent = sa.Column(JSONB, nullable=False)  # (J5) frozen at claim, never updated
    status = sa.Column(sa.Text, nullable=False)
    # A protocol occurrence may never be replaced by a generic stage; see §3.9's rule.
    protocol = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false"))
    entity_kind = sa.Column(sa.Text)
    ref = sa.Column(sa.Text)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    settled_at = sa.Column(TIMESTAMPTZ)

    __table_args__ = (
        sa.CheckConstraint("status IN ('staged','committed','discarded')"),
        sa.CheckConstraint("entity_kind IN ('product','issue','sprint','card')"),
        sa.CheckConstraint(
            "(status = 'staged') = (settled_at IS NULL)", name="request_settled_matches_status"
        ),
        # The target of every child's composite claim key; redundant with the primary key by design.
        sa.UniqueConstraint("request_id", "ref", name="requests_ref_identity"),
        # One index per narrowing `SqlTaskAudit` reads with, so a read costs its slice.
        sa.Index(
            "requests_committed_by_ref",
            "ref",
            "settled_at",
            "created_at",
            "request_id",
            postgresql_where=sa.text("status = 'committed'"),
        ),
        sa.Index(
            "requests_committed_in_claim_order",
            "settled_at",
            "created_at",
            "request_id",
            postgresql_where=sa.text("status = 'committed'"),
        ),
        sa.Index(
            "requests_staged_in_claim_order",
            "created_at",
            "request_id",
            postgresql_where=sa.text("status = 'staged'"),
        ),
        sa.Index("requests_by_kind", sa.text("(intent ->> 'kind')"), "status"),
        sa.Index("requests_by_event_id", sa.text("(intent ->> 'event_id')"), "created_at", "request_id"),
        sa.Index(
            "requests_owing_outcome",
            "request_id",
            postgresql_where=sa.text("(intent -> 'data') ? 'attempt_outcome_owed'"),
        ),
        # Only the budget pass's candidates, in claim order (`budget_candidates`).
        sa.Index(
            "requests_budget_candidates",
            "settled_at",
            "created_at",
            "request_id",
            postgresql_where=sa.text("status = 'committed' AND " + CANDIDATE_PREDICATE),
        ),
    )


class BoardEvent(Base):
    __tablename__ = "board_events"

    # globally unique, as SqlTaskAudit.event_id_owner requires
    event_id = sa.Column(sa.Text, primary_key=True)
    request_id = sa.Column(sa.Text, sa.ForeignKey("requests.request_id"), nullable=False)
    kind = sa.Column(sa.Text, nullable=False)
    entity_kind = sa.Column(sa.Text, nullable=False)
    ref = sa.Column(sa.Text, nullable=False)
    actor_role = sa.Column(sa.Text, nullable=False)
    actor_id = sa.Column(sa.Text, nullable=False)
    head_run_ref = sa.Column(sa.Text)
    reason = sa.Column(sa.Text, nullable=False)
    source_state = sa.Column(sa.Text)
    target_state = sa.Column(sa.Text)
    related_refs = sa.Column(ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'"))
    data = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))  # (J4)
    occurred_at = sa.Column(TIMESTAMPTZ, nullable=False)
    committed = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false"))
    committed_at = sa.Column(TIMESTAMPTZ)

    __table_args__ = (
        sa.UniqueConstraint("request_id"),
        sa.CheckConstraint(  # EventKind, §3.12
            "kind IN ("
            "'entity.created','entity.updated','product.archived','issue.closed','issue.reopened',"
            "'sprint.closed','sprint.stopped','sprint.reopened',"
            "'card.readied','card.started','card.submitted','card.assessed','card.reworked',"
            "'card.released','card.blocked','card.unblocked','card.returned','card.moved',"
            "'card.reported','card.verdict','card.decided','card.decision_refused',"
            "'attempt.usage','attempt.outcome')",
            name="board_event_kind_in_vocabulary",
        ),
        sa.CheckConstraint("entity_kind IN ('product','issue','sprint','card')"),
        sa.Index("board_events_by_ref", "ref", "occurred_at"),
        sa.ForeignKeyConstraint(
            ["request_id", "ref"],
            ["requests.request_id", "requests.ref"],
            name="board_event_claims_its_request",
            use_alter=True,
        ),
    )


# --- PO head sessions, turns and feed -----------------------------------------------------


class PoSession(Base):
    """One conversation of the PO head with one CLI, run turn by turn by `ummanu.po.runner`."""

    __tablename__ = "po_sessions"

    session_id = sa.Column(sa.Text, primary_key=True)
    cli = sa.Column(sa.Text, nullable=False)
    model = sa.Column(sa.Text, nullable=False)
    cwd = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    state = sa.Column(sa.Text, nullable=False)
    # Claude's is chosen at creation; Codex's is its thread_id, known after turn 1.
    cli_session_id = sa.Column(sa.Text)
    # The owner's close: both set exactly when the session is closed, never cleared.
    closed_at = sa.Column(TIMESTAMPTZ)
    closed_by = sa.Column(sa.Text)
    # The reasoning effort chosen at creation; `default` passes the CLI no effort flag.
    effort = sa.Column(sa.Text, nullable=False, server_default=sa.text("'default'"))
    # A readable name the owner or the PO sets; null is untitled. A sprint's session is `sprint:<N>`.
    title = sa.Column(sa.Text)

    __table_args__ = (
        sa.CheckConstraint("cli IN ('claude','codex')", name="po_session_cli_in_vocabulary"),
        sa.CheckConstraint("state IN ('open','closed')", name="po_session_state_in_vocabulary"),
        sa.CheckConstraint(
            "(state = 'closed') = (closed_at IS NOT NULL) AND (state = 'closed') = (closed_by IS NOT NULL)",
            name="po_session_closed_iff_audited",
        ),
    )


class PoTurn(Base):
    __tablename__ = "po_turns"

    session_id = sa.Column(
        sa.Text, sa.ForeignKey("po_sessions.session_id", ondelete="CASCADE"), primary_key=True
    )
    seq = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    started_at = sa.Column(TIMESTAMPTZ, nullable=False)
    finished_at = sa.Column(TIMESTAMPTZ)
    state = sa.Column(sa.Text, nullable=False)
    stdout_path = sa.Column(sa.Text, nullable=False)
    pid = sa.Column(sa.Integer)
    # Boot id and kernel start time of `pid`: recovery kills only the process it started.
    process_identity = sa.Column(sa.Text)
    reason = sa.Column(sa.Text)
    # The model the CLI reported it ran for this turn, null when it reported none.
    resolved_model = sa.Column(sa.Text)

    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('running','completed','failed','interrupted')",
            name="po_turn_state_in_vocabulary",
        ),
        sa.CheckConstraint("seq > 0", name="po_turn_seq_is_positive"),
        sa.CheckConstraint(
            "(state = 'running') = (finished_at IS NULL)", name="po_turn_finished_unless_running"
        ),
        sa.Index(
            "po_turns_one_running_per_session",
            "session_id",
            unique=True,
            postgresql_where=sa.text("state = 'running'"),
        ),
    )


class PoFeedEntry(Base):
    """The owner's messages and the agent's final answers; never tool calls or reasoning."""

    __tablename__ = "po_feed"

    entry_id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    session_id = sa.Column(sa.Text, nullable=False)
    turn_seq = sa.Column(sa.Integer, nullable=False)
    role = sa.Column(sa.Text, nullable=False)
    text = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    input_metadata = sa.Column("metadata", JSONB, nullable=True)

    __table_args__ = (
        sa.CheckConstraint(
            "metadata IS NULL OR jsonb_typeof(metadata) = 'object'", name="po_feed_metadata_is_object"
        ),
        sa.CheckConstraint("role IN ('owner','agent')", name="po_feed_role_in_vocabulary"),
        sa.ForeignKeyConstraint(
            ["session_id", "turn_seq"],
            ["po_turns.session_id", "po_turns.seq"],
            name="po_feed_entry_belongs_to_its_turn",
            ondelete="CASCADE",
        ),
        sa.Index("po_feed_by_session", "session_id", "entry_id"),
    )


class PoRequest(Base):
    """A /po form request id and the one operation, with fixed inputs, it belongs to."""

    __tablename__ = "po_requests"

    request_id = sa.Column(sa.Text, primary_key=True)
    operation = sa.Column(sa.Text, nullable=False)
    fingerprint = sa.Column(sa.Text, nullable=False)
    session_id = sa.Column(
        sa.Text, sa.ForeignKey("po_sessions.session_id", ondelete="CASCADE"), nullable=False
    )
    # The turn a send started; NULL for a session create.
    seq = sa.Column(sa.Integer)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)

    __table_args__ = (
        sa.CheckConstraint(
            # `ummanu.po.store.REQUEST_OPERATIONS` is the same list.
            "operation IN ('po_session_create','po_send','po_sprint_session')",
            name="po_request_operation_in_vocabulary",
        ),
        sa.CheckConstraint(
            "(operation = 'po_send') = (seq IS NOT NULL)", name="po_request_seq_only_for_a_send"
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "seq"],
            ["po_turns.session_id", "po_turns.seq"],
            name="po_request_names_its_turn",
            ondelete="CASCADE",
        ),
    )


class OwnerEvent(Base):
    """What needs the owner, and what the owner should know.

    Written only through `board.owner_events.record`, idempotent on `dedup_key`. The CHECKs below restate
    `owner_events.KIND_CLASS`: a new kind joins the vocabulary and the class rule together.
    """

    __tablename__ = "owner_events"

    id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    kind = sa.Column(sa.Text, nullable=False)
    event_class = sa.Column("class", sa.Text, nullable=False)
    # A card, sprint or issue ref, `po-session:<id>`, or nothing.
    subject_ref = sa.Column(sa.Text)
    text = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    read_at = sa.Column(TIMESTAMPTZ)
    dedup_key = sa.Column(sa.Text, nullable=False)

    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
            "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
            "'delegated_card_settled','e2e_budget_spent','e2e_after_merge','card_waits_for_person','po_card_escalated',"
            "'po_session_moved','po_session_moved_account','sprint_stalled','po_question_waiting')",
            name="owner_event_kind_in_vocabulary",
        ),
        sa.CheckConstraint(
            "class IN ('needs_owner','notice','stall')", name="owner_event_class_in_vocabulary"
        ),
        sa.CheckConstraint(
            "(class = 'needs_owner') = (kind IN ('card_handed_to_owner','steward_needs_human','po_card_escalated',"
            "'po_session_moved_account')) AND (class = 'stall') = (kind IN ('sprint_stalled'))",
            name="owner_event_class_follows_kind",
        ),
        sa.UniqueConstraint("dedup_key", name="owner_event_dedup_key_is_unique"),
        sa.Index("owner_events_by_subject", "subject_ref"),
    )


class OriginReturn(Base):
    """What a delegated card owes its PO session (`board.origin_outbox`).

    One row per transition into Done or Blocked of a card with a PO origin, written by
    `SqlTaskAudit.append` in the transaction that commits the transition; the dispatcher records its
    delivery once (`dispatch/origin_returns.py`).
    """

    __tablename__ = "origin_returns"

    id = sa.Column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    task_ref = sa.Column(sa.Text, nullable=False)
    event_id = sa.Column(sa.Text, nullable=False)
    # The audit record (`requests.request_id`) that committed the transition.
    request_id = sa.Column(sa.Text, nullable=False)
    target_state = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(TIMESTAMPTZ, nullable=False)
    delivered_at = sa.Column(TIMESTAMPTZ)
    status = sa.Column(sa.Text)
    notice = sa.Column(sa.Text)
    session = sa.Column(sa.Text)
    po_request_id = sa.Column(sa.Text)

    __table_args__ = (
        sa.CheckConstraint("target_state IN ('done','blocked')", name="origin_return_target_is_terminal"),
        sa.CheckConstraint(
            "status IS NULL OR status IN ('delivered','skipped')", name="origin_return_status_in_vocabulary"
        ),
        sa.CheckConstraint(
            "(delivered_at IS NULL) = (status IS NULL)", name="origin_return_status_with_its_delivery"
        ),
        sa.UniqueConstraint("event_id", name="origin_return_event_is_unique"),
        sa.Index("origin_returns_undelivered", "id", postgresql_where=sa.text("delivered_at IS NULL")),
        sa.Index("origin_returns_by_card", "task_ref"),
    )


#: The three §5.5 role names, the same in every installation; `board-store.env` carries only the passwords.
OWNER_ROLE = "ummanu_owner"
APP_ROLE = "ummanu_app"
READ_ROLE = "ummanu_read"

#: The credentials §5.5's roles need, named the way the revision asks for them.
PASSWORD_PARAMETERS = ("app_password", "read_password")

#: The columns §3.10 declares `jsonb`, and the only ones in the schema.
JSONB_COLUMNS = (
    ("po_feed", "metadata"),
    ("sprint_resumes", "po_request"),
    ("sprints", "owner_decisions"),
    ("sprints", "dod_items"),
    ("sprints", "local_run_exceptions"),
    ("products", "extensions"),
    ("sprints", "observer"),
    ("sprints", "source_audit"),
    ("tasks", "extensions"),
    ("issues", "extensions"),
    ("board_events", "data"),
    ("requests", "intent"),
)

#: What §3.13 defers to step 2: every constraint emitted as `ALTER TABLE` after the tables.
DEFERRED_CONSTRAINTS = (
    "sprint_current_task_is_in_this_sprint",
    "sprint_resume_is_of_this_sprint",
    "budget_card_is_in_this_sprint",
    "decided_issue_is_declared_by_this_sprint",
    "decided_card_is_in_this_sprint",
    "board_event_claims_its_request",
    "task_comment_claims_its_request",
    "issue_comment_claims_its_request",
    "product_comment_claims_its_request",
    "sprint_comment_claims_its_request",
    "budget_event_claims_its_request",
    "decision_belongs_to_its_close_request",
)

__all__ = [
    "APP_ROLE",
    "DEFERRED_CONSTRAINTS",
    "JSONB_COLUMNS",
    "OWNER_ROLE",
    "PASSWORD_PARAMETERS",
    "READ_ROLE",
    "SPRINT_NUMBER_SEQ",
    "TIMESTAMPTZ",
    "Base",
    "BoardEvent",
    "Issue",
    "IssueComment",
    "OwnerEvent",
    "Product",
    "ProductComment",
    "ProductProject",
    "Project",
    "Repository",
    "Request",
    "Sprint",
    "SprintBudgetEvent",
    "SprintComment",
    "SprintCurrentTask",
    "SprintDecision",
    "SprintE2eCharge",
    "SprintIssue",
    "SprintProject",
    "SprintRepository",
    "SprintResume",
    "Task",
    "TaskComment",
    "TaskDependency",
    "TaskIssue",
    "TaskRetryHead",
    "TaskSupersession",
    "metadata",
]
