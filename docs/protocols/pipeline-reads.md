# Pipeline read and run protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Reading the pipeline

`ummanu.webproto` is one read layer for "what is running", "what is this card doing" and "what
happened next", used by every transport. It knows nothing about HTTP, sockets, rendering or frameworks,
and writes nothing (no board mutation, dispatcher state, repair or cache). Design:
[Architecture](../ARCHITECTURE.md#the-read-layer).

```bash
python3 -P -m ummanu web-read system --instance INSTANCE [--offline] [--json]
python3 -P -m ummanu web-read task --instance INSTANCE --ref REF [--events N] [--json]
python3 -P -m ummanu web-read events --instance INSTANCE --ref REF [--cursor C] [--limit N] [--json]
```

Every document validates against the packaged `web-read` schema and carries `schema_version`, a `kind`
of `system`, `task` or `task_events`, and `observed_at`. Identities are the pipeline's own: a card is its
reference, a project its registered id.

**`system_snapshot()`** — installation health (`collect_status`, as `ummanu status --json`), the
registered projects from validated bindings, the cards in `ready`, `in_progress`, `validate`, `ci`,
`review`, `assessment`, `post_merge_ci` and `blocked`, and every head the dispatcher holds with its card and project.

**`task_snapshot(ref)`** — the card as `ummanu task show` reads it, its project and whether that
project is registered, what the dispatcher durably holds for it (attempt, round, gate state, workspace,
heads, pause), the heads working it, what each role ran (`heads`, below), the tail of its history with a
cursor, and its result: the worker's
`report:done` / `report:blocked` (with classification), the reviewer's `review:green` / `review:red`, the
observer's `decision:*`, and the latest of them, marked `terminal` when the card is Done. `card.value`
also carries the card's `origin` ([PO delegation](po.md#po-delegation), with its `returns`), `wait`
([Wait cards](tasks.md#wait-cards)), `e2e` ([The e2e stage](e2e.md#the-e2e-stage)) and `relayed_owner_answer`
([Handover to the owner](tasks.md#handover-to-the-owner)) blocks as `task show` gives them,
each null for a card without one, and `review_required`, the card's stored review choice; the card
page shows a `no review` chip when it is `false`.

`task_snapshot.pipeline`, native `task show.pipeline` and each board tile's `pipeline` share
`webproto.pipeline.pipeline_summary`. The read-only shape is
`{stage, label, tone, ci: {status, sha, reason}, previous, source}`. `stage` is the board state;
`label` is the compact stage/CI caption rendered above the card's task and on its board tile,
with existing chip tones. The card shows identities and reasons beneath it; the tile keeps them
in its tooltip. Native `task show` retains its card fields and committed `head_changes`.
`ci.status` is `waiting` for a code card in CI before an answer, `pending` when
`gate_pending_since` records a nonterminal answer, or `unknown` for missing/unreadable records
and transport errors. Review is labelled Review, never CI waiting. `green` requires the record's
`gate_state` plus a valid executed `gate_attestation`; a recorded review commit must match it.
That receipt describes only its `validated_sha`, not an inspected checkout or a new admission.
A card with an unresolved Post-merge CI watch shows `pending` with the watch's latest
`last_state` in `ci.reason` when available, even after the dispatcher retires the attempt.
Pending/waiting has `sha: null`: a published ref is not a round-bound pending candidate identity.
Non-code cards have `not_applicable` and keep their own board stage.

`previous` is null or `{status: red|not_run, sha, failure_class, reason, evidence}`, copied from
`rejected_sha`, `rejected_failure_class`, `rejected_failure_reason` and `rejected_gate_evidence`.
A reviewer rejection is excluded. During the recorded `gate_red` return intent in CI, that
result is current `ci.status`; after the move to In progress it is historical `previous`.
The In progress caption names only the stage: retained rejection fields do not establish the
cause of the current return or the latest CI result after a later green round. A new report or
pending candidate keeps the historical rejection's SHA without inheriting its red status.
Publication refusal is `not_run`, explicitly "CI did not run" in the rejection details.
The source uses the existing availability contract: unavailable does not mean empty or green.
Card reads reuse their single dispatcher read; native `task show` adds one guarded dispatcher
read. The projection never reads Git, GitHub, heads or reports, and writes no state or audit.

**`task_events(ref, cursor, limit)`** — the history, one page at a time, with `next_cursor`.

**`po_delegated(session)`** — the cards whose `po_execution.executor` is this PO session (`relation:
assigned`), whose `origin.po_session` is (`delegated`) or whose `origin.current_session` is
(`inherited`: the session succeeded the origin), each
`{ref, title, type, state, relation, last_return}`, `last_return` being the card's newest outbox row or
null. One Pipeline listing (`TaskReader.list`: one `getAllTasks`, the metadata in one batch, the outbox
rows in one read) and nothing per card; `items` is null, never `[]`, with an unavailable `source` when
the board could not be read.

**`board_view(project=None, sprint=None)`** — every work card (a task with a `task_type`) in its
column (`issues`, `ready`, `in_progress`, `validate`, `ci`, `review`, `assessment`, `post_merge_ci`, `blocked`, `done`, in that
order), each column with its `count` and its `cards`, the oldest `date_moved` first and an unknown
one counted as oldest. One board store statement (`SqlCardClient.board_cards`) over `tasks`, their
`task_comments` and `sprints`, whatever the filter and the card count; Product and Issue rows are
never read, and nothing comes from the audit journal. A column holds the live
cards in its state; `done` holds the Done cards moved in the last 48 hours and every Done card,
archived ones included, of an open sprint. `project` keeps that project's cards of this window,
`sprint` that sprint's, and `sprint="none"` the cards of no sprint; both together intersect, and a
value no card matches is empty columns. The document echoes them as `filter: {project, sprint}`.
A tile is `{ref, title, type, project, sprint, head, moved, blocked_reason, waiting_owner, review_required, ready_skip, pipeline}`: `sprint`
is `{state: linked|none|unreadable, ref}`; `head` is the chosen head else the resolved one, the worker's in `in_progress` and the reviewer's in `validate` or `review`; CI names no running reviewer,
null elsewhere; `moved` is `{at, age_seconds}`, null for a missing, future or out-of-range
`date_moved`; `blocked_reason` comes from the comment the move into Blocked wrote: the earliest
comment marked with a moving role (`dispatcher`, `observer`, `po` or `steward`) at or after
`date_moved`, the latest such comment when `date_moved` is unknown, so a later note never replaces
it. When that comment is the dispatcher's relay of a worker's block (`BLOCKED_RELAY` in
`dispatch/worker_report.py`), the reason comes from the worker's latest `report:blocked` comment at
or before it. The shown line is the first line that says something: the marker, empty lines, a bare
`classification: <value>` line and a heading that is only a label (`## Blocker`) are skipped, and
heading marks, a leading `classification: <value>` clause and a leading `Blocker:` label are
stripped. It is null when no such line is left; `waiting_owner` is the PO's handover mark;
`review_required` is the card's stored review choice (`false` for `skipped`, shown as a `no review` chip);
`ready_skip` is `{reason, since}` from the dispatcher's `production-state.json` for a Ready card its
claim pass skipped (as in a sprint's [`ready_skips`](#what-a-sprint-is-doing)), and null for any other
card. One production-state file read supplies both ready skips and dispatcher records for all
tiles, without per-card filesystem, GitHub, head or TaskReader calls. Skip and record decoding
fail apart. That file supplies `ready_skips.source` and each tile's `pipeline.source`: when it
cannot be read every `ready_skip` is null, CI is unknown, and the board stands. Malformed
dispatcher records leave tiles and skips readable with unavailable pipeline evidence.
A text value that is missing or not a string is null. Any failure of the read is the document's
unavailable `source` with its reason and `columns` null, never a refusal.

**`board_filters()`** — what the board can be narrowed to: `projects`, the registered project ids
from the instance bindings, and `sprints`, the open sprint references newest first from one board
store statement (`SqlCardClient.open_sprint_refs`). Each is `{source, items}` read apart; one that
cannot be read is its unavailable `source` with `items` null.

### Sources fail apart

Reading and converting one source catches any source exception, including a dispatcher record whose
shape this release refuses. It marks that source unavailable and leaves independent sections readable.
The shared `webproto.section.read_source` boundary does not cover section or document assembly, or
formatting a refusal; defects there propagate. Cancellation is not a source refusal.

Each section of each document always carries a source record: `state` (`available` or `unavailable`),
`reason`, `observed_at` and `data_age_seconds`. An answering source is stamped with the read time and age
0; a refusing one carries why and dates the newest evidence still on disk. An empty list therefore always
means an answer, and an unreachable board store blanks the card list, not the page.

### The four states of an agent

Liveness is process state only. A head's shell publishes a launch-identity heartbeat (pid, boot id,
process start ticks, run id, role, task) before it `exec`s, and the layer classifies it against the
durable `HeadRun`. A terminal or window is never consulted.

| state | what it means |
| --- | --- |
| `running` | a live process whose recorded identity matches this head's run |
| `finished` | the run's stop was confirmed, or its process ended after a stop was asked for |
| `process_failed` | the run still expects a process and the heartbeat names none that is alive |
| `source_unavailable` | the heartbeat itself could not be read; nothing is proven either way |
| `unknown` | no evidence yet: no durable run, no heartbeat published, or a foreign pid |

Every agent row carries the `evidence` it was decided from (heartbeat state, pid, pid file) and states
the invariant in words. It says nothing about the model: that is the head run's row (`heads`, below),
joined to the agent by `run_id`.

### What each run was, and what it ran

`task_snapshot(ref).heads` is one row per head run the card recorded, oldest first, read from the card's
whole committed history and the dispatcher's record in the one traversal the history tail already makes
(:mod:`ummanu.webproto.head_view`), so it outlives the dispatcher's record and a finished card still
answers. A run is a `launch_id` a `routing` or `attempt.usage` event names, or a run the dispatcher record
holds now (`current: true`). Each row joins three sources by that id:

- identity and liveness — `run_id`, `role`, `head`, `current`, `runtime`, `local_pty`, `state`
  (`running`, `finished` or `unknown` from the local-pty supervisor lock) and `reason`; a local-pty
  run has a view at `/tasks/{ref}/heads/{run_id}`;
- the launch configuration from the routing snapshot that recorded the run — `attempt`, `adapter`,
  `model` as configured (an alias such as `opus`, null when the CLI picks), `model_source` and `effort`;
- what the provider journal says the CLI actually ran, from that same run's latest `attempt.usage`
  occurrence by report generation — `resolved_model`, `resolved_models`, `resolved_effort` and
  `resolved_report_generation` (e.g. `claude-opus-5-5` for `opus`; see
  [What a finished phase cost](attempts.md#what-a-finished-phase-cost)).

The resolved fields are null (and `resolved_models` empty) until a phase of that run finished, and for an
occurrence written before they existed. Because the join is by run, a model one launch resolved is never
shown beside another launch of the same role, and a retained worker resumed for a second round stays one
row. A routing head recorded before launches carried an id is not a run and has no row.

### Continuing a read

The cursor is a position in the committed board audit: the reader resolves the installation's card
client and asks `ummanu.tasks.task_audit_for` for its audit owner, the committed `requests`
traversal ([Board store](../BOARD_STORE.md), §7.3). The file projection under `<data>/board` is never
consulted.

The cursor is opaque: a base64 document carrying the card, a position and its kind, `ordinal` (how
many of this card's committed records precede the next). A cursor of any other kind, or with no kind,
is refused (`validation`), never reinterpreted. After a refusal, a client reads a fresh task snapshot, whose `next_cursor` is valid for
the installation's store.

A committed record's position never changes, so:

* reading with a page's `next_cursor` returns what was appended after that page, exactly once;
* reading the same cursor twice returns the same page;
* a cursor issued before new events, read after them, returns exactly those new events.

A page ends with `next_cursor` (always present, even on an empty page) and `has_more` (true only when
`limit` cut the page short). Both record shapes are returned — typed board protocol events and generic
audit records — told apart by `typed`. Uncommitted staged records are not events and no cursor lands
inside them. Omitting `--cursor` starts at the beginning; the `next_cursor` a task snapshot returns is
the end, so a polling client is never handed an event it was just shown.

### Errors

Failures other than a source outage are typed exceptions with the task protocol's codes. The CLI prints
`{"error": {"code", "message"}}` on stderr and exits 2 on `not_found` and `validation`, 1 on
`backend_unavailable`.

| exception | code | when |
| --- | --- | --- |
| `TaskNotFound` | `not_found` | the board answered and holds no card under that reference |
| `InvalidCursor` | `validation` | a cursor this layer did not issue, one belonging to another card, or one past the end of the journal — never silently reset to the beginning |
| `InstallationUnavailable` | `backend_unavailable` | the instance config does not validate, so there is no data plane to read |

`ummanu.webproto.boundary.ProtocolBoundary` wraps every public method of the read and run layers at
class creation and turns implementation exceptions (`RunStoreError`, `OSError`, an unparsable document)
into `backend_unavailable`; a layer defect such as `TypeError` travels as itself. Every file the package
writes goes through `ummanu.webproto.store_io.write_document`, which turns the atomic writer's
`RuntimeError` into `RunStoreError` and therefore `backend_unavailable`. Both are enforced by
`tests/test_web_run_protocol.py` (`ErrorContractTests`, `FileWriteSeamTests`).

## Running the pipeline

Three operations of `ummanu.webproto` raise a real Codex worker for one card, raise a real Claude
reviewer on that worker's result, and read a run. No HTTP, sockets or framework; failures are typed
codes. Design: [Architecture](../ARCHITECTURE.md#the-product-runtime).

```bash
python3 -P -m ummanu web-run start  --instance I --ref REF --request-id ID --profile P [--instruction TEXT]
python3 -P -m ummanu web-run review --instance I --worker-run RUN --request-id ID --profile P
python3 -P -m ummanu web-run state  --instance I --run-id RUN
python3 -P -m ummanu web-run list   --instance I --ref REF
```

Every document validates against the packaged `web-run` schema and carries `schema_version`, a `kind`
of `product_run`, `product_review` or `product_runs` (the listing), and `observed_at`. A run id is
`pr-` prefixed.

`--profile` is required, with no default. The profile comes from the head registry and must declare the
`local-pty` runtime; a profile naming any other runtime is refused. `--heads-registry` (or
`UMMANU_HEADS_REGISTRY`) points one run at another registry.

**`run_start(ref, request_id, profile)`** cuts a workspace, raises a worker head into it and points it at
a task document. **`run_review(request_id, profile, worker_run)`** settles the worker run first and
refuses while it is open, then raises a reviewer head in the same workspace with the worker's result.
**`run_state(run_id)`** reads one run and is where a run's ending becomes durable.
**`run_list(ref)`** lists every product run of one card, each item the whole `product_run` document
`run_state` returns.

### The lifecycle of a run, and the order it holds

A run passes through `claimed → raising → raised → settled`, moved only by
`ummanu.webproto.lifecycle.RunLifecycle.advance`. Within `ummanu.webproto`, the backend's `start`
and `stop` and the run store's `settle` are called only from that module (test-enforced).

1. **Write-ahead.** Before a spawn, the record carries what is needed to find and stop the head: run
   directory, pid path and a head description addressed by run id (`raising`). A failure to bind the
   handle after a successful spawn orphans nothing.
2. **Ownership from disk.** The supervised backend addresses a head from the run id and the run's pid
   file and confirms an ending from the launch identity on that path; the write-ahead record alone
   suffices to stop the head.
3. **A possibly-live process outranks closing the record.** Closing a run ends its head first and
   settles only on a confirmed ending. An unconfirmed ending puts the run in `unresolved`: state
   `unknown`, not over, unsettled (so it fences the card). Every later `web-run state` retries the same
   stop, and the run settles when the ending is confirmed, with the state read off the process at that
   moment (a head that published its result and ended settles `finished`).
4. **"Over" and "how it ended" are stored apart.** `ended` (on the record and on `state`) says the
   process is provably gone — a confirmed stop, a launch identity showing nothing there — or none was
   spawned. `state.value` is one of the five words, derived from evidence. Only `ended` frees a card.

`phase`, `ended` and `state` are on every run document.

### What the product owns

The workspace is a detached `git worktree` of the project repository at its declared default branch,
in `<data>/webproto/workspaces/<run-id>`; it has no branch, and nothing here commits, pushes or opens a
PR. The head's process is held by the product's supervisor under `<data>/webproto/heads/<run-id>`, with
`head.pid`, `journal.jsonl`, `supervisor.log`, the task document and `result.json`. The run record is
`<data>/webproto/runs/<run-id>.json`. All paths are on the run document.

`RunStore` and `SprintRequestStore` share `webproto.request_index.RequestIndex` for request-id
digest paths, index document I/O and operation/fingerprint matching. Each store keeps its own
lock and record conversion. Run claims write the run before its compact request index; sprint
claims write the full indented request record before the board operation. A recorded sprint
reference is final, and an empty reference leaves the outcome unknown. Reads prepare no directory.

A head receives `UMMANU_RUN_RESULT` (the only place a result may appear), `UMMANU_RUN_ID`,
`UMMANU_RUN_ROLE`, `UMMANU_RUN_REF` and `UMMANU_RUN_WORKSPACE`. A `run_state` that finds the
result file ends the head holding it. A run that publishes nothing is ended at its deadline
(`--deadline-seconds`, default one hour), whatever its phase: a run whose starter was killed before the
head was up ends there too, after any head it left has been stopped.

### One owner of a card

`ummanu.webproto.admission.admit` is the single gate for both start paths, before anything is built
or spawned. Order:

1. the board holds the card — otherwise `not_found`;
2. the card's project is registered and enabled — otherwise `validation`;
3. no open sprint reserves that project (read from `sprints/active-repositories.json`, the index the
   board's write guard uses);
4. the card is not in the production dispatcher's lane (`ready`, `in_progress`, `validate`, `ci`,
   `review`, `assessment`, `blocked`), so a product run takes a card only from `issues`;
5. the dispatcher's durable production state holds no record for the card; an unreadable state file
   refuses too;
6. this layer holds no run for the card that is not over (decided by `ended` only). A run whose cleanup
   could not be confirmed is not over. This is asked again under the run store's lock as the request id
   is claimed, so of two simultaneous starts only one raises a head.

Refusals in 3–6 are `owner_conflict`. The dispatcher state is read, never written.

### Idempotency

`start` and `review` are idempotent on `--request-id`. The id is claimed under the run store's lock with
the run id and every decided path before anything is provisioned or spawned, so a repeat returns the
same run and never raises a second head or cuts a second workspace. There is no distributed lock.

The record owned by the id carries the operation (`run_start` or `run_review`) and a digest of its
inputs — card reference, profile and instruction for a start; card reference, worker run and profile for
a review. A repeat disagreeing with either is refused with `validation`. Only the digest is stored.

### What a run ended as

`state.value` uses the agent vocabulary; the process exit status is `state.exit`; `state.ended` says
whether the run is over and is never derived from the value.

| state | exit | ended | what it means |
| --- | --- | --- | --- |
| `running` | — | no | a live process matches this run's launch identity |
| `finished` | any | yes | the run published its result and its process has ended |
| `finished` | `code: 0` | yes | the process ended normally, having published nothing |
| `process_failed` | `code: N` | yes | the process exited with a non-zero status |
| `process_failed` | `signal: N` | yes | the process was ended by a signal |
| `process_failed` | none | yes | the process is gone, published nothing, and nothing recorded how it ended |
| `source_unavailable` | — | yes | the head is gone and its journal could not be read: it ended, and how was not established |
| `source_unavailable` | — | no | the launch identity itself could not be read; nothing is proven about the process either way |
| `unknown` | — | no | no evidence yet: no head raised, or no heartbeat published, or a foreign pid; or a run whose cleanup could not be confirmed (`phase: unresolved`), where nothing establishes what the process is doing |

A settled run is over whatever value it carries.

Evidence is the launch-identity heartbeat, the supervisor journal and the result file; a window or
terminal screen is never evidence. A result file that is not JSON, or that holds a value PostgreSQL's
`jsonb` refuses (a NUL character, half of a surrogate pair, a number that is not finite), counts as
published: `state.result.value` is null and `state.result.reason` says why. The first observation of an ended run settles it, recording state,
reason, exit status and result together, and a settled run answers the same forever, even after its run
directory is swept. A failed bring-up settles `process_failed` with its named cause.

### Where a run is read back

A run publishes exactly two events, `product_run.started` and `product_run.finished`, into the board's
append-only journal, so `ummanu web-read events --ref REF` and `web-read task` show them. There is no
separate run history store. Both are idempotent through the audit's request-id ownership. They are
generic audit records, not typed Card events: a product run moves no card and wakes no observer.

Every path restores publication: a `start` or `review` returning an existing run, and every `run_state`
of a settled run, republish what that run owes before answering, and a publication failure is reported,
not swallowed. Both events are pure functions of the run record (including `occurred_at`), so a replay
matches the journal's record. The run record keeps the exit status and result so the terminal event can
be rebuilt after the run directory is swept.

### Errors

The read layer's exceptions plus two only a mutation can raise. The CLI prints
`{"error": {"code", "message"}}` on stderr and exits 2 on `not_found` and `validation`, 3 on
`owner_conflict`, 1 on `backend_unavailable`.

| exception | code | when |
| --- | --- | --- |
| `TaskNotFound` / `RunNotFound` | `not_found` | no such card, or no such run on this installation |
| `ValidationRefused` | `validation` | no request id, a request id already owning another operation or another request's inputs, no profile, an unlaunchable profile, one on another backend, or an unregistered project |
| `OwnerConflict` | `owner_conflict` | somebody else owns this card — an open sprint, the dispatcher's lane, its durable record, an unsettled run of this layer's, or a worker run that has not ended yet |
| `RuntimeUnavailable` | `backend_unavailable` | the workspace, the head or the run's own record could not be made |

## Opening and watching a sprint

Three operations open, comment on and close a sprint; five reads answer what a sprint can be built from,
what one sprint is doing, what every sprint is doing, what happened to one comment, and what one close
decided. Same properties as the layers above: no transport knowledge, typed codes, per-section
availability.

Every document validates against the packaged `web-sprint` schema and carries `schema_version`, a
`kind` of `sprint_options`, `sprint`, `sprint_list`, `sprint_created`, `sprint_comment`,
`sprint_comment_delivery`, `sprint_closed` or `sprint_close_result`, and `observed_at`. Identities: a
sprint is `sprint:N`, a product its id, an issue `issue:*`, a project its registered id, a head profile
its registry id.

Every rule stays with its writer. `SprintWriter.create` decides what a sprint may be (existing product,
at least one open issue of it, registered projects, no project another open sprint reserves, an observer
that is a registry profile or `none`, executor pins from the same registry); the operation calls it. No
second admission gate, audit, reservation index or transaction; see [Sprints](sprints.md#sprints).

There is no "start" operation: the production tick raises one observer per open sprint that has none, so
opening a sprint with an observer starts it. The operation returns where the sprint is (launch states
below).

### What a sprint can be built from

**`sprint_options()`** answers four sections:

| section | source | what is in it |
| --- | --- | --- |
| `products` | `ProductIssueStore.catalogue` | id, label, ref, and the projects the product names |
| `issues` | `ProductIssueStore.catalogue` | the **open** issues only, each with the product that owns it |
| `projects` | `registered_projects` plus `sprints/active-repositories.json` | id, label, and `reserved_by`: the open sprints holding it |
| `heads` | the installation's generated `<data>/heads/heads.yaml` | every profile with its model, effort, adapter and resource |

Only open (admissible) issues are offered. `reserved_by` is `null`, never `[]`, when the reservation
index could not be read.

Head profiles are read from the installed registry. Each entry carries `id`, a `label` built from the
registry (`codex · gpt-5.6-sol · medium effort`), `model`, `effort`, `adapter`, `resource`, the roles it
is the registry default for, and `observer`: whether a sprint may declare it as observer, decided by
calling `check_observer_profile` (the same call create makes). `heads.observer` carries `none` and the
registry's observer default.

### Opening one

**`sprint_create(request_id, actor, product, goal, issues, projects, observer, …)`** opens a sprint and
answers `kind: sprint_created`: the request id, whether this call claimed it, and the full `sprint`
document.

`observer` is required: a profile id or `none`. `worker` and `reviewer` are optional; `None` travels
into `SprintWriter._executor_intent` and the row gets no field for that role. `""` and `none` are
refused. See [The optional executor pins](sprints.md#the-optional-executor-pins).

### Idempotency

`sprint_create` is idempotent on `request_id`. The id is claimed in the layer's request index
(`<data>/webproto/sprint-requests/<digest>.json`, id digested) **before** the writer is called, passed
down to `SprintWriter.create`, and the produced sprint reference is recorded under the id afterwards. A
repeat finding a recorded reference answers from it without calling the writer. The record carries the
operation and an input digest; a repeat with different product, goal or pin is `validation`. No
distributed lock.

**A partial failure is repeated, not restarted.** Between the writer's
commit and the recorded reference a sprint may exist that the request index does not name. The repeat with
the same request id is answered from the writer's committed event. Such a create is refused with
`backend_unavailable` and an `OperationPending` whose `data` says so:

```json
{"code": "backend_unavailable",
 "message": "...",
 "data": {"reason": "sprint_create_pending_repair",
          "action": {"operation": "sprint_create", "repeat_request": true,
                     "request_id": "…", "reference": null}}}
```

`repeat_request` is the only safe action (a new request id would open a second sprint). `reference` is
filled in when the layer knows which sprint the request holds.

Once `SprintWriter.create` has returned, every remaining step (recording the reference, reading the
sprint back) runs in one region that answers this way whatever raises, with the cause chained. The
message states the durable fact (which sprint exists, that repeating is safe) before the cause.

### Watching one

**`sprint_state(ref)`**: the goal and Definition of Done, product, issues, reserved projects,
repositories, status, current card, each executor pin's state, the last observer resume entry, whether
its observer is up, and what the sprint is doing (`work`, below).

The sprint's fields and the observer's liveness fail apart: an unreadable dispatcher state leaves the
sprint's fields and marks liveness unavailable. The sprint is read through `SprintReader.list`, never
`show` (which would create the sprint board).

Liveness comes from the dispatcher's production state, classified by the same `observer_snapshot` rows
`ummanu sprint status` shows; no terminal screen is evidence. `observer.launch.state` is one of:

| state | what it means |
| --- | --- |
| `not_started` | the entity is saved and the production tick holds no observer record for it yet |
| `running` | the dispatcher holds a record and its head is alive |
| `unavailable` | the production state could not be read, or the sprint board could not be: nothing is established either way |
| `stopped` | a record exists and its head is not alive — which is neither of the two above |
| `not_declared` | the sprint declared `--observer none`, so the tick raises none for it |
| `ended` | the sprint is closed or stopped: the tick stopped its observer and holds no record |

`observer.declared` carries what the row declares: `declared`, `absent` or `malformed`. With the sprint
board unavailable, `launch` is `unavailable` sourced from the sprint board and `declared` is `unknown`.

### Commenting on a running sprint

**`sprint_comment(request_id, actor, reference, body, role="po")`** puts one comment on a sprint entity
and answers `kind: sprint_comment`. It is the PO's intervention in a running sprint; no operation edits
the sprint's executor cards.

| field | what it carries |
| --- | --- |
| `request_id` | required; the idempotency key of this one comment (below) |
| `ref` | the sprint the comment is on |
| `comment_id` | the **durable identifier of the comment**: the committed audit event id `SprintWriter._write` minted for it. It is what a later read takes back, and it is deliberately not a board row number a caller would have to know how to interpret |
| `saved` | whether *this* call saved the comment. `false` is a repeat that found it already saved and wrote nothing |
| `delivery` | the whole `sprint_comment_delivery` document below, embedded exactly as a create embeds the sprint |

`SprintWriter.comment` owns the rules: allowed roles (`po`, `dispatcher`, `worker`, `reviewer`,
`observer`, `steward`, `retro`) and a non-empty body. A closed or stopped sprint accepts a comment; see
[A comment on a sprint that has ended](sprints.md#a-comment-on-a-sprint-that-has-ended).

**Idempotency** is the audit's own claim: `SprintWriter._write` claims `request_id` in the committed
audit before the board is touched, and a repeat is answered from the committed event without calling
the mutation — no second comment, audit event, observer wake or head launch. There is no second request
index. `sprint_comment` compares the event the id already owns (kind, sprint, actor, body digest) with
the request and refuses a mismatch with `validation`.

**A comment is one transaction.** A store failure rolls it back and is `backend_unavailable`; repeat the
same request id.

### What happened to a comment

**`sprint_comment_delivery(ref, comment_id)`** answers three separate things:

* **`comment`** — whether the committed audit holds this comment on this sprint (`saved`), holds no such
  event (`absent`), or could not be read (`unknown`). Sourced `journal`;
* **`delivery`** — where the dispatcher's observer delivery has got it. Sourced `liveness`, needing
  `journal`;
* **`acceptance`** — read from no source, always `established: false`: neither of the above means the
  observer read or accepted the comment. The answer names `issue:cf5c9f03ee0f92d3d347` as the mechanism
  that would establish it.

Delivery is a batch fact: the dispatcher cursor is `through_event` over the installation's committed
event stream, so the answer is the relation between this comment's event and the cursors:

| what the record says | answer | why |
| --- | --- | --- |
| no observer record for this sprint | `unknown` | nothing here establishes where the comment is — never "not delivered" |
| the production state could not be read | `unknown` | the source that would say refused; the section is sourced `liveness` and unavailable |
| the committed audit could not be read | `unknown` | the comment and the cursors cannot be placed in one order; sourced `journal` and unavailable |
| a cursor names an event the audit does not hold | `unknown` | the same: the comment cannot be placed against it |
| `acknowledged_through` is this comment's event or a later one | `handed_over` | the batch that carried it was acknowledged by the head that was woken for it |
| stage `waiting_for_idle` | `waiting` | a batch is owed and is held until the head is idle; it carries everything after the acknowledged cursor |
| stage `delivery_intent` or `awaiting_ack`, `through_event` at or after this comment | `waiting` | the batch was fixed and sent and is not acknowledged |
| stage `retry_deferred` over the same range | `error`, with `last_failure_reason` | the batch failed and the dispatcher is retrying it |
| stage `idle`, or an active batch fixed *before* this comment arrived | `saved` | no batch carries it yet; an event appended after a delivery intent is deliberately left for the next batch |
| the sprint is closed or stopped | `not_deliverable` | no batch will *ever* carry it: the tick stops the observer of a sprint that is no longer open and drops its record. Answered before the dispatcher is consulted at all, because a dropped record would otherwise read as `unknown` for something that is exactly known |

`unknown` is never folded into another answer.

`batch` carries the delivery record the answer stands on — stage, delivery and cursor ids, wake and
launch failure counts, last failure reason, and the `delivery_evidence_summary` line — or `null` when
there is no record.

Limits:

* `handed_over` means a batch carrying the comment was acknowledged, not that the observer read or acted
  on it, or that the comment caused the batch;
* a comment by a role other than `po` is not a semantic wake (`is_significant_observer_event`); it is
  carried when a later significant event moves the cursor past it;
* the answer is as fresh as the durable state; it consults no terminal or head.

The read performs no delivery: no wake, nudge, retry, head launch or dispatcher-state write.

### Closing one

**`sprint_close(request_id, actor, reference, reason, closeout, decisions, role="po")`** closes a sprint
and answers `kind: sprint_closed`. It takes the owner's reason, the decisions file
([The decisions a close carries](sprints.md#the-decisions-a-close-carries)) and the closeout body, and calls
`SprintWriter.close`.

| field | what it carries |
| --- | --- |
| `request_id` | required; the idempotency key of this one close, and the id whose repeat answers a committed one |
| `ref` | the sprint that was closed |
| `event_id` | the **durable identifier of the close**: the committed audit event id, and what `sprint_close_result` takes back |
| `definition_of_done` | `satisfied: false`, always, with the sentence saying why the question is not what a close answers |
| `result` | the whole `sprint_close_result` document below, embedded exactly as a comment embeds its delivery |

Every close rule (decisions, pre-write refusal, terminal phase order, admission lock, per-step request
ids, `live_work`, `close_conflict`, confirmations, rollback, the
knowledge closeout) belongs to `SprintWriter.close` and `ummanu.sprint_close`; the operation adds no
store, lock or scheduler.

The closeout is required by this operation; its content is the caller's, verbatim.

**Idempotency** is the writer's: a repeat of a committed close is answered from its event, and is refused
with `validation` when it states other decisions, reason or closeout. A close that failed left no plan, so
a repeat is a fresh close.

**A failed close is repeated.** A store failure rolls it back and is `backend_unavailable`; repeat the same
request id. `live_work` and `close_conflict` are `owner_conflict`: settle the running head or the moved
object, then repeat.

**The close ends no head.** It releases reservations; the production tick stops the observer of a sprint
that is no longer open.

### What a close decided

**`sprint_close_result(ref, event_id)`** is the read half:

* **`close`** — what the committed audit records: verdict per declared issue and which were closed,
  disposition per card and which were archived, who closed and why, the closeout's path and commit.
  `absent`: the journal holds no such close; `unknown`: unreadable. Sourced `journal`;
* **`reservations`** — which declared projects the installation still holds for the sprint, from
  `sprints/active-repositories.json`. Sourced `reservations`, needing `sprints`. An unreadable index
  answers `null`, never "released";
* **`sprint`** — the sprint's record with its new status. Sourced `sprints`;
* **`definition_of_done`** — from no source, always `satisfied: false`.

### One place says which source answered

> A source that refused, or that was never read, may not delete, shadow or fabricate an answer
> another source already gave. Every section says which source answered it, and an answer is
> attributed to the source that actually produced it.

`ummanu.webproto.section` enforces this; every section of every sprint document is assembled there:

* a **source is read once** per document, as a `Reading`, whose payload is unreadable when it did not
  answer;
* a **section is decided by rules**, each naming the source it answers from and every source it needs; a
  rule does not run unless all of them answered. The section carries and names the `Source` of the rule
  that answered;
* **what a refusal may say is declared once per section** as the field values that claim nothing. When no
  rule can answer, the section is that blank, attributed to the first refused source in the precedence
  order below, with its reason. Answering under a refused source fails;
* a section that **cannot answer when every source answered** is raised as a layer defect;
* **a section carries its provenance**: `render` refuses a plain mapping or a section this module did not
  decide, and `SectionSet` wraps every public method of `SprintSections` so each must return a section
  produced by `decide` or `mark`. A directly constructed section cannot reach a document.

Pinned by `tests/test_web_sprint_protocol.py` (`SectionSeamTests`, `SourceIsolationMatrixTests`).

**Sources, in precedence order** (the order a refusal is attributed in):

| source | what it is | what it alone can settle |
| --- | --- | --- |
| `installation` | `instance.yaml`, validated | where this installation keeps its data, and its own budget thresholds |
| `sprints` | the sprint board, one pass with batched metadata | which sprints exist, and everything on their rows |
| `cards` | the Pipeline, one listing with batched metadata | which column each of a sprint's cards stands in |
| `journal` | the committed audit in the board store (`tasks.task_audit_for`) | when the last significant event on an open sprint's cards happened, and when the current card last moved |
| `liveness` | `dispatcher/production-state.json` | whether a head is really behind a card, and behind a sprint |
| `heads` | the installed head registry (`<data>/heads/heads.yaml`) | which adapter, model and effort each profile a sprint names configures |

The journal is its own source, read once and handed to `SprintReader.status_views`. Both documents carry
`cards`, `journal`, `liveness` and `installation` beside their items.

### What a sprint is doing

A listing item and the watched sprint's `work` are built by the same call over the same sources.

**Per-section source contract** (exhaustive: the builders of `SprintSections`):

| section | may be answered by | what it says with an input missing |
| --- | --- | --- |
| `sprint` (watched) / `sprints` (listing) | `sprints` | `value: null` / `items: null` — never an empty listing, which would claim this installation holds no sprints |
| `current_task` | `sprints` | `ref: null`, `live: false`, sourced `sprints` |
| `current_card_state` | `sprints` for `not_applicable`; `journal` otherwise, which also needs `cards` | `unknown` with `state`, `since` and `age_seconds` null, sourced by whichever of `sprints`, `cards`, `journal` was missing first; `card` still names the current card wherever the row answered |
| `decision` | `sprints` | `entry: null`, sourced `sprints` |
| `decision.freshness` | `sprints` for a closed or stopped sprint (its record is frozen); `journal` for an open one, which also needs `cards` | `value: null`, sourced by whichever of `sprints`, `cards`, `journal` was missing first |
| `cards` | `cards` | `states: null`, never `{}` |
| `degraded_cards` | `liveness` | `items: null`, never `{}` |
| `ready_skips` | `liveness`, which also needs `sprints` and `cards` | `items: null`, never `{}` |
| `checks` | `sprints` for `not_applicable`; `liveness` otherwise | `unknown`, sourced `sprints` or `liveness`; `card` still names the current card wherever the row answered |
| `waiting` | `sprints`, then `cards`, then `liveness`, then `journal`, then `cards`, then `liveness` (below) | `unknown`, sourced by the first missing input, and its reason names the column the board *did* establish where it did |
| `head_profiles` | `heads` (the installed head registry), which also needs `sprints`, and `liveness` when it answered | every role `null`, sourced by the first of `sprints`, `liveness`, `heads` that was missing; a `liveness` alone missing costs only `via: launched` |
| `observer.declared` | `sprints` | `unknown` — never `absent`, which would be a claim about a row nobody has seen |
| `observer.launch` | `liveness`, which also needs `sprints` | `unavailable`, sourced `sprints` or `liveness` — never `not_started` |
| `comment` (delivery document) | `journal` | `unknown`, sourced `journal`; `id` still names which comment the answer would have been about |
| `delivery` (delivery document) | `journal` when it holds no such comment; `sprints` for a closed or stopped sprint, which also needs `journal`; `liveness` otherwise, which also needs `journal` | `unknown` with `batch: null`, sourced by whichever of `sprints`, `journal`, `liveness` was missing first |

In a sprint's `work`, an unreadable `journal` alone marks only `decision.freshness` and `current_card_state`
(also inside `current_cards`), each only where it needs the journal. `waiting` is still answered, but a card
in Post-merge CI whose merge CI was not green then reads as waiting for its green merge CI; `waiting` names
`journal` only when `liveness` is missing too. An unavailable `sprints` yields no affirmative observer
claim.

**`waiting_on`** is what the sprint waits for, beside `waiting` (which is about the current card only): a
list of `{kind, card, detail}`, one entry per waiting live card of the sprint, derived at read time from
the sprint's cards in the Pipeline listing and nothing else -- no dispatcher record, no journal, nothing
stored. It is a list rather than a section; the document's `cards` mark is its source.
`kind` is exactly one of:

| kind | a card of the sprint that is | `detail` |
| --- | --- | --- |
| `run` | a `wait` card not Done or Blocked whose `wait.state` is `waiting` or `result_ready` | `waits for <run URL, card reaching states, or time> since <t>, deadline <d>` (and `result ready, delivery pending`) |
| `run` | a card not Done with an e2e run still `dispatching`, `identifying`, `wait_card_pending` or `waiting`; or any card carrying such an after-merge run | `e2e run <run URL> on <sha>: <state>` |
| `run` | a merged card whose after-merge mark is `covered` -- every card a coalesced run covers, not only its carrier -- unless the carrier's own record of that run has answered | `after-merge e2e run <run URL> carried by <carrier>, covering merge <sha>` (the dispatch id while the run is not identified) |
| `run` | a merged card whose after-merge mark is `pending` (queued, no run covers it yet) | `queued for the next after-merge run` |
| `owner` | a card carrying the `waiting_owner` mark ([Handover to the owner](tasks.md#handover-to-the-owner)) | `<kind> handed to the owner: <reason>` |
| `owner` | an unresolved timed/failed PO episode | the explicit escalation reason |
| `dependency` | a card waiting on an e2e budget decision (`e2e.mark`) | the mark and `holder`, linked to the decision card |
| `observer` | routine Blocked work | its return to the sprint observer |
| `po` | a `decision` or `operation` card In progress without the mark | `<kind> card with the PO` |

One card may carry more than one entry (a run and a budget mark), but one run is said once per card:
the carrier's run record and its own `covered` mark are one entry, deduplicated by (card, run URL or
dispatch id). A `green`, `red` or `declined` after-merge mark waits for nothing. The list is empty when nothing is
waited for and for a closed sprint; it is null, never `[]`, when the sprint board or the listing did not
answer. `ummanu sprint status` prints it under `work.waiting_on`, every `sprint_list` item carries it,
and the sprint page draws it as "Waiting on", each entry linking its card and any URL in its detail.

**`waiting`**, in decision order:

| answer | source | when |
| --- | --- | --- |
| `ended` | the sprint row | the sprint is closed |
| `blocked` | the sprint row | the sprint is stopped, with its stop reason |
| `waiting` | the sprint row | the sprint has no current card |
| `blocked` | the Pipeline listing | the current card stands in Blocked, with its `blocked_by` — answered before the production state is consulted at all, readable or not |
| `waiting` | the Pipeline listing | the current card is a `decision` or `operation` card In progress: it is with the PO, handed to the owner, or has an unresolved owner escalation — answered before the production state is consulted |
| `waiting` | the Pipeline listing | the current card is in Ready, Issues or Done, and the dispatcher has nothing to add: its state could not be read, or it holds no record for the card |
| `blocked` | the production state | the current card stands in an active column with no worker the dispatcher can name |
| `waiting` | the production state | the dispatcher holds no record for a card in an active column |
| `working` | the production state | the dispatcher's record for the current card, and the state it is in |
| `waiting` | the production state | the current card is merged and the dispatcher still watches its post-merge CI, with the watch’s `last_state` when available |
| `waiting` | the journal | the current card stands in Post-merge CI and the release merge its last transition records has a committed `red`, `absent` or `timeout` result: it waits for a manual disposition (`task dispose-post-merge`) |
| `waiting` | the Pipeline listing | the current card stands in Post-merge CI with no such result: it waits for its exact green merge CI |
| `unknown` | the production state | the card is in an active column and the production state could not be read — the reason still names the column, because that much *was* established |
| `unknown` | the Pipeline listing | neither the listing nor the production state could be read: the listing is the first input the chain was missing, so it is what the section names |
| `unknown` | the sprint row | the sprint board could not be read, so there is no sprint here to be waiting |

A column is not evidence that a head is behind it, so the board alone settles only Blocked, Ready, Issues,
Done, Post-merge CI, and a `decision` or `operation` card In progress. `checks` is `not_applicable` from the
sprint row for an ended sprint or one with no current card, never under an unavailable production state.

A closed sprint has no current card: `current_task.ref` (and `sprint.value.current_task`) is null
whatever its row stores, and the reason names no card (`ummanu.board.sprint_read.public_current_task`, the
same rule `ummanu sprint show` prints through). A stopped sprint may be resumed, so it keeps its
card, and `current_task.live` qualifies it as the record of an ended sprint rather than work in
progress. `sprint.value.current_tasks` is the whole stored set under the same rule.

**`current_cards`** lists every current card in set order, less those the Pipeline listing shows Done or
closed, each as `{current_task, current_card_state, checks}` decided by the same builders with that card as
the current one; `current_task`, `current_card_state`, `checks` and `waiting` beside it are about the first
card of the stored set, which may be Done and so absent from this list. It is empty for a closed sprint, one
with no current card or one whose current cards are all Done or closed, and `null` when the sprint board
could not be read. With the Pipeline listing unreadable, no card is dropped. The watched sprint document
carries the sprint's `status` as its first key, so `ummanu sprint status` names it first. `cards.states` and
`degraded_cards.items` are `null`, never `{}`, when their source is unreadable.

**`ready_skips`** is why the dispatcher does not take a Ready card: `items` maps each Ready card of the
sprint that the claim pass skipped to `{reason, since}`, the latest skip reason (for example `blocked_by
task is not Done`, a code slot wait, a head whose resource is not ready) and the UTC moment that reason
started. The dispatcher keeps one streak per skipped card under `ready_skips` in
`production-state.json`, restarted when the reason changes and dropped when a full pass does not skip
the card. One reader, `ready_skip_reasons` (`dispatch/ready_skips.py`), serves this section and the
board's Ready tiles; a card with no streak is absent.

**`current_card_state`** is where the current card stands and since when, and it is a section of its own
because `current_task` is the sprint row's alone: a journal or a Pipeline listing that could not be read
marks this section and never blanks the card's reference or the sprint's row. `state` is the column the
Pipeline listing holds the card in, and `title` the card's title from that same listing entry (null when
the listing holds no such card, or the section is `not_applicable` or `unknown`). `since` is the card's **last state transition** on the committed
audit -- read in both shapes history holds, a typed event's `transition.source`/`transition.target` and a
legacy `moved` event's `payload.from`/`payload.to` (`ummanu.tasks.recorded_card_transition`) -- and never
`updated_at`, which moves for a comment, a report or any other edit, and never the newest event of any
kind. `age_seconds` is how old that moment was when the document was read. `transition` is `recorded`
when the journal holds one, `absent` when it answered and holds none for this card (which is never
spelled as a zero age), `not_applicable` for a sprint with no current card or one whose card is where it
ended -- decided from `current_task.live` rather than by re-deriving the rule -- and `unknown` for a
source nobody could read. The journal is walked once for the whole document, as every other source is.

**`head_profiles`** is `{observer, worker, reviewer}`, each `{profile, via, registered, label, adapter,
model, effort}` joined against the installed head registry, so a page never joins a sprint against the
registry itself. The observer's profile is the head its dispatcher record runs (`via: launched`): the
fallback head when the dispatcher launched one, as in `observer.launch.record.head`. Without a record it is
the row's declaration (`declared`; `none` for a sprint without one, `undeclared` when the row names no
profile). A worker or reviewer is the row's executor pin (`pinned`); an unpinned role has no profile and
`via: unset` (or `malformed`), because the dispatcher then chooses per card and that choice belongs to the
card (`web-read task` `heads`). A profile the registry no longer describes keeps its id with `registered:
false` and null details. `model` and `effort` are what the profile configures (an alias such as `opus`);
the model a CLI actually resolved is known per card only.

`checks` is the mechanical gate as the dispatcher record holds it; nothing is re-run and no CI backend is
called. `gate` carries only the recorded `state`, attested SHA, whether a run is pending, last transport
error and the record's state. `unknown` means no dispatcher record names the card (or the state is
unreadable) and is never folded into `not_green`. `not_applicable` is a sprint with no current card, or
one that has ended.

### Listing them all

**`sprint_list(statuses=…)`**: `sprints.items` has one entry per sprint with `ref`, `goal`, `status`,
product, issues, reservations, repositories, executor pins, budget, its `observer` section as
`sprint_state` gives it, and the `work` sections above.

`statuses` filters on `open`, `closed` and `stopped` after the single board pass; an unknown status is
`validation`.

Cost per document regardless of sprint count: one sprint-board pass with batched metadata, one Pipeline
listing with batched metadata, one read of production state, at most one committed-audit traversal. No
sprint comments, card opens, CI calls or terminals. `cards.source`, `journal.source`,
`liveness.source` and `installation.source` carry document-level availability.

`ummanu sprint list` and `ummanu sprint status` are clients of these two reads and map codes as
`web-read` does (`not_found`/`validation` → 2, `backend_unavailable` → 1). `ummanu sprint comment`
and `ummanu sprint comment-delivery` are clients of the comment operations the same way, with
`sprint comment` using `web-run`'s table so `owner_conflict` exits `3`. `sprint comment` on a `closed` or
`stopped` sprint succeeds with exit status `0` and the saved comment on stdout
([A comment on a sprint that has ended](sprints.md#a-comment-on-a-sprint-that-has-ended)); its delivery reads
`not_deliverable`. `owner_conflict` (exit `3`) remains for `sprint resume` and `sprint current-task` on
an ended sprint and for create and close conflicts. The comment command mints a `--request-id` when none
is given; retry with the same id to get the same comment back.

The installation config is one more source. An invalid config removes only the data-plane location and
the installation's budget thresholds (which fall back to defaults). With an explicit `--data-dir` and a
usable board transport, `sprint list` and `sprint status` still answer and report `installation`
unavailable; without a data directory the caller is refused with `backend_unavailable`.

The reads create nothing: sprints via `SprintReader.list(create=False)`, cards via `TaskReader`.

### Errors

The writer's `TaskError` codes are mapped once, in `ummanu.webproto.sprint_ops`; the identity refusals
`role_masquerade`, `observer_identity_unbound` and `observer_sprint_mismatch` keep their own codes:

| writer code | exception | code | when |
| --- | --- | --- | --- |
| `validation`, `role_forbidden` | `ValidationRefused` | `validation` | a closed or foreign issue, an unregistered project, an unknown observer or executor profile, a missing request id, a repeat over different inputs |
| `not_found` | `TaskNotFound` | `not_found` | the board holds no such product, issue or sprint |
| `sprint_conflict`, `resource_conflict`, `closed`, `live_work`, `close_plan_forbidden`, `close_conflict` | `OwnerConflict` | `owner_conflict` | an open sprint already reserves one of these projects, this installation is at its open-sprint limit, the sprint a resume or a current task names has ended (a comment on it is accepted, not refused), a close names a sprint that is already closed, or a close would dispose of a card with live dispatcher work (`live_work`), needs a move or an early close its role may not make (`close_plan_forbidden`), or met a conflicting change (`close_conflict`) |
| `audit_pending` | `OperationPending` | `backend_unavailable` | the create, the comment or the close is part-done and repairable with the same request id (above); a repeated close continues the same terminal phase and writes no second closeout; the `data` action names which operation |
| `backend_error`, anything else | `RuntimeUnavailable` | `backend_unavailable` | a durable source of this installation refused |

## What has been commanded, and what became of a request

`ummanu.webproto.command_reads` adds two reads over the committed audit:

```bash
python3 -P -m ummanu web-read commands --instance INSTANCE [--cursor C] [--limit N] [--json]
python3 -P -m ummanu web-read request  --instance INSTANCE --request-id ID [--json]
```

Both documents validate against the packaged `web-command` schema and carry `schema_version`, a `kind`
of `command_history` or `command_request`, and `observed_at`.

**`command_history(cursor, limit)`** — a page of the last commands across every entity, newest first.
Each row has `actor`, `action`, `entity` (reference, plus entity kind where the record carries one) and
`result` (the `reason` of a typed protocol event, or the `outcome` of a generic audit record; never
renamed into each other). No second store, index, cache or scheduler.

**`command_request(request_id)`** — what became of one request id:

| state | what it means |
| --- | --- |
| `committed` | the operation finished. Its action, entity, actor, result and event id are on the answer, and `staged` says whether an uncleared staged record still stands beside it (an owed audit repair) |
| `pending` | a staged record exists and no committed one does. What it did is durably recorded and may be part-done; `continuation` names the safe move -- repeat this same request id |
| `not_found` | the audit answered and holds neither a committed nor a staged record under this id |
| `unknown` | the audit could not be read, so nothing is established. Never folded into `not_found`: "this installation never saw that request" and "nobody could say" are opposite answers |

It reads the audit's `committed_event` and `pending_event` (the pair `SprintWriter._write` consults) and
never performs, retries, resumes or repairs the operation. Both reads write nothing.

### Paging and honesty

The cursor (`ummanu.webproto.cursor`) is a position in the traversal's append-ordered sequence, bound
to no entity; a card cursor and a history cursor are not interchangeable. `next_cursor` continues into
older commands; `has_more` is true only when the limit cut the page. `DEFAULT_LIMIT` is 50 and
`MAX_LIMIT` 500. Newest first is reversed append order, not a sort by `occurred_at`.

Both reads go through `ummanu.tasks.task_audit_for`, whose canon is the `requests` table
([Board store](../BOARD_STORE.md), §7.3); the file journal is never consulted.

An unreadable audit is an unavailable source, never an empty history: `items` is `null` with a reason,
including a store that will not answer. An empty
`requests` table is an honestly empty history. A record's entity kind is `null` when not carried, never
inferred.

### Operation identity, in one place

Every mutation of the layer either takes a `request_id` or deliberately takes none. The table is
published as `ummanu.webproto.command_reads.OPERATION_IDENTITY`, travels on every `command_request`
answer, and is derived from the operation signatures by `tests/test_web_command_protocol.py`, which holds
this table to it.

| operation | identity | what a repeat means, or why there is no key |
| --- | --- | --- |
| `run_start` | `request_id` | returns the same run; it raises no second head and cuts no second workspace |
| `run_review` | `request_id` | returns the same reviewer run over the same worker result, and raises no second reviewer head |
| `sprint_create` | `request_id` | resumes the sprint this request already opened, finishing whatever step was owed; a new id would open a second sprint beside the half-written one |
| `sprint_comment` | `request_id` | returns the comment this request already saved, and never writes a second one |
| `sprint_close` | `request_id` | resumes the staged close, keeps its plan and repeats no committed step; a new id would open a second close beside a half-finished one |
| `pause_drain` | none | the pause is idempotent in its own mode: a drain over a draining pipeline changes nothing and says so, and a drain over a freeze is refused as a conflict |
| `pause_resume` | none | a resume over a pipeline that is not paused is a no-op that reports itself as one; its idempotence is the state of the flag, not a recorded request |

Part-done and related failures:

* **`OperationPending`** (code `backend_unavailable`) — durably part-done and repairable; repeat *this*
  request id, which `data.action` carries with `repeat_request`, the operation name and the reference
  where known.
* **`audit_pending`** (exit status `4`) — the writer's spelling of the same fact; the staged record is
  kept and a repeat with the same request id resumes it.
* **`close_conflict`** (exit status `3`) — refused on the state of the world; nothing was written; not
  part-done.
* **`PauseCommandCompleted`** — the pause or resume completed and only its report could not be rendered;
  the command answers with what it did.

### Errors

Neither read has a code of its own; any other durable-source failure is `backend_unavailable` through
`ummanu.webproto.boundary`.

| read | code | when |
| --- | --- | --- |
| `command_history` | `validation` | the cursor is one this reader did not issue, belongs to a card, or is past the end of a journal that only grows |
| `command_history` | `backend_unavailable` | the instance config does not validate and no data directory was given |
| `command_request` | `validation` | no request id was given |
| `command_request` | `backend_unavailable` | the instance config does not validate and no data directory was given |
