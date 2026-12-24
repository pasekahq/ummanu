# Sprint protocol owners

`ummanu.sprints` retains the released `SprintReader` and `SprintWriter` constructors and
the imports used by CLI, PO, dispatcher, web, export/restore and task guards. The writer
inherits one cohesive close/reopen capability from
`board/sprint_protocol/lifecycle.py`. It contains 29 methods, including staging, planning,
closeout, issue/card dispositions, replay checks, reopen and observer preimage capture.
The released source had 81 writer, 13 reader and two audit traversal methods; there
are now 98, 14 and two. The proposed seam's estimate of 27 methods was one too high.

`board/sprint_protocol/shared.py` owns `_sql_atomic`, `lock_sprint_operations` (the one
place that takes advisory lock 1600), the three lifecycle event kinds, and the derived
close request identifiers. `reservations.py` owns the existing guard index and admission
locks, shared by core and lifecycle. Neither owner imports the upper facade. The package initializer exports no implementations.

The public writer MRO is `SprintWriter`, `SprintLifecycleMixin`, `object`. Its constructor
stays in the facade; inherited methods continue calling collaborators through `self`.
There are no `super`, private name-mangling or concrete writer-class references in the
moved methods. `TaskReader` and `TaskWriter` in lifecycle retain the identities from
`ummanu.tasks`. Method defaults, annotations, decorators, errors and operation ordering
are retained. The shared decorator changes only its internal `wrapped(self: SprintWriter)`
annotation to `Any`; `functools.wraps` still copies the decorated method's public
annotations and signature. Its thread-local nesting path, complete SQL transaction,
advisory lock 1600, rollback/drop order and exception mapping are unchanged.

The two intentional behavior changes are `SprintReader.list(create=False)` as the
default, and `show` using `_sprint_board(create=False)` with the existing
`TaskError("not_found", "sprint was not found", 2)` when the board is absent. Constructors
do not initialize anything. Explicit `list(create=True)` and writer `_finish_create`'s
`ensure_sprint_board` remain initialization paths. Failed lookups retain their errors;
released malformed/falsy response classifications are retained. Default show still
fetches and renders comments when cards are requested, even with
`include_comments=False`; this cut does not alter that released output.

The four close-path `ummanu.sprints.TaskReader/TaskWriter` patches in
`tests/test_observer_voice.py` now target `ummanu.board.sprint_protocol.lifecycle`.
Core reader `TaskReader`, `task_audit_for`, `_now`, create/admission/reference and guard
patches remain in the facade. Public-class and instance method patches still reach
inherited methods. Core `update_active_sprint_projects` producers are patchable in
`ummanu.sprints`; lifecycle producers are patchable in the lifecycle module. Reservation
helper internals execute in `reservations`, without facade aliases that broadcast patches.
The cleanup foundation identity guard follows `CleanupJournal` to its actual lifecycle
caller, and its primitive-consumer scan includes both new consumers. The identity
assertion remains strict; no facade alias is retained solely for that old guard.

For ummanu-265, the card-scoped source inventory compares the fetched base
`405e06f214ca909f50e6a5fa23d4a133e24c1d1e` with the candidate. Of 137 function/method
definitions, 134 have identical ASTs, one differs only by the annotation above, and two
are the intentional reader deltas. All 39 moved definitions and all moved constant
values are accounted for. Imports are compared separately, including executing global
bindings and explicit patch retargets. Historical AST inventories stay in the worker's
evidence artifacts, rather than becoming permanent source pins. Current native guards
check unique ownership, the 3,000-line boundary, MRO and reverse imports, including
planted duplicate, oversized, nested, relative, dynamic and string-reference cases.

Validation belongs to the declared unit/component profile and exact-candidate CI.
The missing-board protocol probe rejects every write and demonstrates the old fallback
to `createProject`; it is not a supported alternative Sprint store. PostgreSQL always
exposes a virtual sprint-board sentinel, so native SQL CI probes instead trap mutating
RPC/SQL and compare persisted project/sprint/audit rows and guard-index bytes around
fresh and established default reads, including linked cards and freshness. Positive
writer create/restore probes retain initialization and idempotent request replay.
Existing PostgreSQL close/reopen fault, restore, reservation, staged intent and golden
tests retain their manifest owners and assertions. The fixture storage/count guard is
unchanged because its four counted suites were not edited.

Native result/request/key-order goldens record the released source contract; they do
not imply an independently executed before-run. The two missing-board regressions
were actually run through the allowed adapter subset before changing production and
both failed at `createProject`. The original frozen uncut coupling scanner runs only
in the existing graph CI workflow, now also triggered by sprint owners and changed
consumers. Wider SQL consolidation, CON-12, audit closure and deployment remain
separate work.

## Settings, DoD and budget capabilities

`ummanu.sprints` reached 2999 lines, one short of the source limit, so three more writer
capabilities moved out verbatim, with no change to any method:

- `board/sprint_protocol/settings.py` (`SprintSettingsMixin`): current tasks, the PO session,
  allowed productions, executors and the PO session switch.
- `board/sprint_protocol/dod.py` (`SprintDodMixin`): owner decisions and the Definition of Done
  item writes.
- `board/sprint_protocol/budget.py` (`SprintBudgetMixin`): manual e2e charges, the e2e budget,
  recorded usage, the hard stop and resume.
- `board/sprint_protocol/fields.py`: the PO channel field names and the small value helpers
  (`_sprint_number`, `_required`, `_structured`, `_timestamp`, `_budget_json`, the DoD callable
  aliases) that both the facade and the mixins use, so no mixin imports the facade.

The mixins import nothing from the uncut source graph's largest cycle, so they do not join it
(`tests/test_kernel_source_graph.py` caps that cycle at 60 modules). The writer steps that do
reach into the cycle stay on `SprintWriter` in the facade: `_set_current_task_atomic`,
`allow_production`, `_switch_po_session_atomic`, `_decision_inputs`, `_dod_write_atomic`,
`_charge_manual_e2e_atomic`, `raise_e2e_budget` and `_raise_e2e_budget_atomic` (they read cards
through `TaskReader`, product issues or the PO sprint channel).

The public writer MRO is now `SprintWriter`, `SprintSettingsMixin`, `SprintDodMixin`,
`SprintBudgetMixin`, `SprintLifecycleMixin`, `object`. The new mixins come before lifecycle and
share no method name with it or with the facade, so every lookup resolves to the same function
as before. The writer still has 98 methods in total. `ummanu.sprints` keeps every name another
module or test imports from it (`PO_SESSION_FIELD`, `ALLOWED_PRODUCTIONS_FIELD`,
`_sprint_number`, `BUDGET_EVENT_TYPES`, `BUDGET_RECORDED_EVENT_TYPES`). A module-global patch
targets the module executing the call: the resume probe in `tests/test_dispatcher_observer.py`
patches `_now` in `budget` as well as in the facade, which still stamps the audit event.
