# Sprint protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Sprints

A sprint is a data entity of its own in the board store: one row of the `sprints` table per sprint.
References have the form `sprint:ID`, separate from `PROJECT-N`.

```bash
python3 -P -m ummanu sprint create --role po --goal GOAL --dod-file DOD.md \
  --product PRODUCT_ID --issue issue:ID --project PROJECT_ID \
  --observer HEAD_PROFILE --repository REPO --request-id REQUEST_ID \
  [--worker HEAD_PROFILE] [--reviewer HEAD_PROFILE] \
  [--po-session SESSION_ID] [--allow-production PROJECT_ID ...] [--e2e-budget N] \
  [--local-run-exceptions-file EXCEPTIONS.json]
python3 -P -m ummanu sprint list --status open
python3 -P -m ummanu sprint show --ref sprint:ID
python3 -P -m ummanu sprint status --ref sprint:ID
python3 -P -m ummanu sprint comment --role worker --ref sprint:ID --body-file NOTE.md
python3 -P -m ummanu sprint current-task --role dispatcher --ref sprint:ID --task|--add|--clear PROJECT-N
python3 -P -m ummanu sprint budget --role dispatcher --ref sprint:ID --type red_ci
python3 -P -m ummanu sprint resume --role observer --ref sprint:ID --body-file RESUME.json
python3 -P -m ummanu sprint reopen --role po --ref sprint:ID --observer HEAD_PROFILE
python3 -P -m ummanu sprint allow-production --role po --ref sprint:ID --project PROJECT_ID --reason WHY
python3 -P -m ummanu sprint e2e-budget --role po --ref sprint:ID --authorized-by EVENT_ID [--add N]
python3 -P -m ummanu sprint close --role po --ref sprint:ID --reason WHY \
  --decisions-file DECISIONS.yaml --closeout-file CLOSEOUT.md
python3 -P -m ummanu sprint close-result --ref sprint:ID --event-id evt_ID
```

### Control-host local runs

Reviewers read code and worker/CI evidence without test execution, including every `ummanu check`
form, receipt readback and reuse. The reviewer role grants no remote orchestration authority.
Worker tests on the control host use only the project's adapter-declared broad check and subsets.
Integration shards, Docker/container runs, stands, provisioning and network-heavy checks on that
host run in CI only, except for exact vectors in the sprint's creation-only `local_run_exceptions`
field. Code and research packets require acceptance evidence from that local profile or the
corresponding CI shard and report; their execution authority does not include infra orchestration.
Development convenience, an acceptance criterion and missing/none/noop gate receipts grant no
additional authority. An excessive local heavy run is a non-blocking observation, never grounds
for RED. Exclude its results from validation evidence, even if tests passed; CI or an allowed
local check supplies that evidence. Review verdicts depend on code and valid evidence, and
reviewers request missing validation from the worker or CI. The observer does not order rework or
charge the budget for such a run alone. Historical verdicts remain in the audit and are not
reopened. Missing required valid evidence or a code defect can still block release. Receipt reuse
and mandatory dispatcher-owned exact-SHA CI gates still apply.

Infra workers may use lightweight provider API and SSH commands on the control host to orchestrate
an explicitly authorized remote target. Before effects they record its provider resource ID and SSH
target identity and establish that it is distinct from the control host. Resource-intensive
installation, model downloads, DB, containers, provisioning and recovery execute on that target.
The infra type grants no paid, production or resource access; the operation requires separate
resource, spending and production authority. Local tests retain the declared-profile bounds above.
Heavy suites, model work, containers and local provisioning on the control host still require exact
creation-only exceptions. Localhost, aliases, SSH back to the control host, local containers,
sockets, environment redirection and shell wrappers cannot turn local execution into remote
orchestration. Exception binding and the Docker guard remain in force.

Authorized remote operational evidence satisfies infra acceptance criteria. The no-candidate
`report:done` records target identity, authority, commands, timeline, outcomes and cleanup in
`What was done` and `How to verify`. That evidence requires neither CI nor a local full-profile
receipt and does not replace a code candidate's exact-SHA gate. Tests, if required, use the declared
local profile, exact exceptions or their CI owner. Validation must not publish unmerged product
changes into the live control-host installation or agents' homes; use candidate-scoped product
checks. Separately authorized remote infra effects follow the target and authority bounds above.

Initial worker preparation, replacement and retained continuation render the complete task-kind
policy into `TASK.md`. A retained handoff already started or confirmed keeps its delivered document;
a render alone proves no delivery to that head. To replace a contract already read by a blocked
worker, activate the generator revision, then use the supported Blocked-to-Ready move on the same
card. The dispatcher claims a fresh attempt, prepares the workspace, replaces `TASK.md` and launches
a fresh worker with the instruction to read it whole. Verify the emitted packet and launch delivery
evidence before operational effects. This lifecycle step creates no new card or spending authority.

The shared worker/reviewer [Docker guard](../HEAD_RUNTIME.md#worker-and-reviewer-docker-guard)
refuses `run`, `create`, `build` and `compose up|run|build` unless the current card's project-scoped
sprint snapshot grants `["docker", *original_arguments]` by exact string-vector equality before
any parsing or translation. Inherited policy and `runtime.env` grant nothing. Cleanup ownership
checks remain mandatory even with an exact exception. Tests/broad must not require local Docker;
report a declared broad-suite dependency on Docker on the card instead of weakening the guard.

Create with `--local-run-exceptions-file EXCEPTIONS.json`, or pass `local_run_exceptions` to
`SprintWriter.create` or `SprintOperationLayer.sprint_create`. The web creation form accepts the
same JSON list. The default is `[]`, including released sprints and recorded requests missing the
field. An entry has exactly three keys:

```json
[{"project":"ummanu","argv":["python3","-m","tests.integration","--case","two words"],"rationale":"Owner requires this exact local probe for this sprint"}]
```

`project` must be registered and reserved by the sprint. `argv` is a nonempty list of strings,
starting with a nonempty executable; every argument boundary, including an empty argument, is
preserved. `rationale` is nonempty text. Control characters are refused in all strings. Each
entry grants only its exact vector, with no shell parsing, wildcard or inferred suite. Nonempty
declarations are stored, audited and included in request identity: changing them under the same
request id is refused. Empty defaults are omitted from request identity to preserve old retries.
There is no post-creation mutation verb. Snapshots and restores preserve declarations.

Both packet types render only entries for that card's sprint and project, and literal `none`
otherwise. Malformed state or failed sprint reads authorize no exception. Card text, DoD prose,
sprint comments and a head's judgement never grant one. A missing adapter module is a configuration
gap: report the gap and evidence obtainable through CI or declared exceptions; workers cannot
choose a replacement module, invent a command or run repository-wide discovery.

The roles each sprint write admits:

| Verb | Roles |
| --- | --- |
| `sprint create` | `po`, `steward` |
| `sprint comment` | `po`, `dispatcher`, `worker`, `reviewer`, `observer`, `steward`, `retro` |
| `sprint current-task`, `sprint resume` | `po`, `dispatcher`, `observer`, `steward` |
| `sprint budget` | `po`, `dispatcher`, `steward` |
| `sprint reopen` | `po` |
| `sprint e2e-budget` | `po`, with the owner's comment as `--authorized-by` ([The e2e run budget](e2e.md#the-e2e-run-budget)) |
| `sprint close` | `po` (any sprint), `observer` (its own sprint) |

A write of role `observer` passes the [identity guard](#the-sprint-guard) first: it must name the sprint
the head was launched for. A comment is stored under its role's marker, `[observer]` for the observer's;
it does not wake the observer ([Resume and observer wakes](#resume-and-observer-wakes)). An observer's
close takes the same `--reason`, `--decisions-file` and `--closeout-file` as the PO's, and every step it
takes (archive, issue close, card disposition) is written with role `observer` and the observer's actor;
the observer's disposition moves need no sprint override. Before anything is written, every disposition
move the plan would make is checked against the Card transition table for the closing role; a close with
a move its role may not make (for the observer, any card still in Assessment) is refused whole as
`close_plan_forbidden` (exit 3, `owner_conflict` in the operation layer), naming each card and its
column, and writes nothing. The observer decides such a card with `task decide` before it closes. No
role's close moves a card out of Post-merge CI: a plan with `done` or `drop` for one is refused the same
way, and a non-green result is closed with [`task dispose-post-merge`](#manual-disposition) first.

A write whose role is `po` and whose actor is `observer` is refused as `role_masquerade` (exit 3), with a
message naming `--role observer`, before anything is read or written. It is one check,
`ummanu.tasks.admit_role`, the role admission every role-taking sprint, task and issue write makes
first, so it covers every verb: `sprint` comment, close and the other sprint writes, every `task` write,
`product create` and every `issue` write. The operation layer carries the code through unchanged, as
it does `observer_identity_unbound` and `observer_sprint_mismatch` (exit 3 from the CLI, 403 over
HTTP). No other role or actor is affected.

Stored fields: goal, Definition of Done text, repositories, owning product, its issues, reserved
projects, `open`/`closed`/`stopped` status, declared observer, optional worker and reviewer pins, the PO
session and allowed productions
([The sprint's PO session and productions](po.md#the-sprints-po-session-and-productions)), a budget counter by
event type, current card and a structured resume entry.

The six charged budget event types are `red_review`, `blocked`, `red_ci`, `preempt`, `recreated_task`
and `hotfix`. Production derives them from durable card audit events: a red review, a move to Blocked,
a red mechanical gate, a preempt of an active card back to Ready, or a tagged recreation or hotfix
creation. The card-event id is the budget request id, so a repeated tick cannot charge twice. Green
cards and observer activity do not move the counter. One further type, `infrastructure_blocked`, is
recorded in its own field and never charged; see [Bring-up outcomes](dispatcher.md#bring-up-outcomes).

A new sprint belongs to a Product, serves at least one of its open Issues and reserves at least one
registered project: `--product` names an existing Product, every `--issue` is an open Issue of that
Product, every `--project` is an id from the instance project registry. `--repository` is the
write-guard scope; a repository root is canonicalized when declared (absolute path persisted; an
unresolvable root is refused with the value). An Issue of another Product and a closed Issue are
refused with their own messages. Conflict and limit rules are in
[The open-sprint limit](#the-open-sprint-limit). Every check is a read, so a refused sprint leaves no
board row, metadata or audit event. A repeated `--request-id` returns the first event.

`create`, `reopen` and `close` hold one exclusive lock on the data directory
(`sprints/admission.lock`) across check and write. The lock holds no sprint state.

Admission order for `create` and `reopen` (each one PostgreSQL transaction):

1. take the admission lock;
2. settle the request id: a committed intent with the same id is returned as is, before any
   live-state check; the same id with a different payload is `validation`;
3. for a fresh request only, check product, issues, registry and both conflict rules;
4. apply the steps; a store failure rolls all of them back and is `backend_error`, or
   `backend_unavailable` when the store cannot be reached. Repeat the same request id: it is free again,
   or answers the create or reopen if its commit had landed;
5. commit one audit event.

A caller-supplied sprint reference is used as given; otherwise `sprint:N` is allocated from the
sprint board's high-water mark over open and archived rows, with the same claim check as a card. A
create that rolled back allocates anew.

The row is inserted with its reference and becomes visible only at the commit, so an interrupted create is
never observed as an open sprint.

A step refused after the row was created rolls the row back with everything else, so an unfinished
create or reopen leaves nothing to repair and cannot block the checkpoint.

Sprints without ownership fields stay readable, exportable and restorable; `show`, `status`, the board
export and the checkpoint omit the three fields rather than answering `""`/`[]`. `reopen` re-checks
every rule, so such a sprint is refused naming what it lacks (open a new sprint instead). `reopen` is
also refused when the sprint's issues have closed or its projects are held elsewhere.

`sprint close` freezes the active cards linked to the sprint, archives its terminal Done tasks with the
normal archive audit, and returns that list. The Done transition clears the completed worker claim and
resolved routing fields so terminal archival is not blocked; `archive` still refuses a live claim. Cards
without that `sprint_ref` are not considered. Product and Issue records are never closure targets, even if
malformed metadata links one to the sprint. The close is one PostgreSQL transaction: a failure rolls back
every archive, issue close, disposition and status write, and a retry is a fresh close that may state other
decisions. The close locks its cards and the issues it closes before that transaction, as every other writer
of them does. It waits up to 30 s for a write or a workspace cleanup that holds one of them (once more for
each card that arrives meanwhile), then writes nothing and answers `backend_unavailable` naming it: repeat
the same request id. A card created meanwhile is either among the cards the close decides on, or refused
with `closed`. A repeat of a committed close is answered from its one close event; a repeat stating other
decisions, another reason or another closeout is refused. Sprints without reservations are closed without
archiving cards and declare no issues, so they need no decisions.

### The decisions a close carries

A close states what became of every declared issue and every card still in a working state:

```yaml
issues:
  - ref: issue:e6e8c24e9de7a7cad54b
    verdict: resolved          # resolved | invalid | duplicate | wont_do close the issue; open keeps it
    reason: the nudge fix landed in this sprint
  - ref: issue:32a78b7822bb013ef99a
    verdict: already_closed    # somebody else closed it; name what they closed it as
    actual: duplicate
    reason: another PO closed it as a duplicate while this sprint ran
cards:
  - ref: project-1
    verdict: drop              # done | drop
    reason: superseded by the next sprint's cut
  - ref: project-2
    verdict: already_moved     # somebody else took it there; name the state it is in
    actual: ready
    reason: its own head put it back in Ready before the close got to it
```

Both sections are optional in the file; neither is optional in the close. Every declared issue needs a
verdict and every active card not in Done needs a disposition; a close short of one is refused with
`validation` before the transaction opens, naming the undecided issues and the cards with their states,
and writes nothing. Also refused that way: an unknown ref, a ref decided twice, an unknown verdict, an
empty reason, an unknown field or section, a non-string key (`1: x`), an unparsable file. `actual` is
required by the two confirmations and refused on every other decision.

A repeat of a committed close under its request id answers that close. Under any other id a `closed`
sprint is refused with `closed` (exit 3), naming the close on record; a `stopped` sprint can be closed.

Already archived cards are outside the close's frozen active target set. They remain visible through
`task list --sprint`, while close and its retries preserve their rows, audit and cleanup obligations.

A closing verdict closes the issue through the `issue close` lifecycle with that reason. `open` writes
nothing to the issue; the close event carries the basis.

A disposition ends with the card archived. `done` moves it to Done; `drop` moves it through Ready (the
edge that releases a retained worker). Both moves carry the disposition's reason as the card comment,
and the archive carries it again. A card whose dispatcher work is still live is refused with
`live_work`, naming it; settle the head first. A card in Post-merge CI is refused with
`close_plan_forbidden`, with live work or without.

`closed` is published as the last step. The terminal phase order is the verdicts on the declared issues, the archival of the Done cards, the dispositions, the knowledge closeout, then the
status, then the reserved-project index and completion of the transaction. An interrupted close rolls back:
the sprint stays open and still reserves its projects, so no successor can be created on them until a
close succeeds. Because dispositions move cards of a still-open sprint, the close carries the guard's
own `sprint_override` with reason `disposed by the close of <sprint-ref>: <the disposition's reason>`.

A refusal at any step rolls back every board write of the close and keeps its own code; a store failure
is `backend_error`, or `backend_unavailable` when the store cannot be reached. Only a closeout document
already written stays on disk ([below](#the-closeout-a-close-writes)). No plan stays, so a retry may
state other decisions.

Every step — issue verdict, archival, disposition move and its archival — runs under a request id
derived from the close's, and that id's committed event is the only proof the step happened. A step
without one fails the close, which rolls back. Observed object state is never proof. Whether a
disposition needs its move is read from the state frozen into the close's plan.

An object changed under a close with no committed step of this close to account for it is settled by
explicit decision:

- **Before any write.** Preflight reads every declared issue. A closing verdict, or `open`, for an
  issue somebody else already closed is refused with `validation`, naming each ref and its reason. The
  closer confirms with `already_closed` and that reason in `actual`. Confirming an open issue, or naming
  a reason the issue does not carry, is refused the same way.
- **In flight** (preflight passed, writes begun). The close stops with `close_conflict`, naming the ref, the
  stated verdict and the actual fact, and rolls back. The retry states what is now true: `already_closed`
  with the issue's reason, or `already_moved` with `actual: ready` for a card now in Ready. A card now in
  Done is left out of the file: the close archives it, and a disposition for it is refused.

A confirmation writes nothing to its object. `already_closed` leaves the issue's reason;
`already_moved` skips the move and archives the card where it stands, accepted only for a card
in Ready. Both are recorded in the close event with their prose.

#### The closeout a close writes

A close writes one knowledge document as a step of the close, into `state/knowledge` through
`write_knowledge_document`. Its path, `closeouts/<day>-<sprint-ref>-<close>.md`, uses the UTC day of the
close and a short hash of its request id, so a close after a reopen keeps the earlier closeout.

The step runs under a derived request id like every other terminal step, but the document is a file outside
the SQL transaction: a close that fails after writing it leaves it there. A retry with the same request id
on the same day replaces it; a retry with another id or on a later day writes a second document. The step
runs before the status, so a sprint that reads `closed` has its closeout.

The account of what was achieved, what is unfinished and the owner's decision about the remainder is
supplied by the caller and carried verbatim. The close adds what only it knows: the sprint, who closed
it and why, the verdict on every declared issue, the disposition of every card not done and, for a sprint
with Definition of Done items, each item's state with its evidence or descope reason.

A close is not a completed Definition of Done. The closeout carries that sentence; a close answer
carries `definition_of_done` with `satisfied: false` only. Closing a sprint states what became of its
work; it is not a statement that the sprint's Definition of Done was reached.

#### Definition of Done items

A sprint created with `--dod-item` (repeated, in order) carries addressable items `d1`, `d2`, ...: wording,
state `open`, `met` or `descoped`, a weight and, once met, its evidence and who met it. `sprint show`,
`sprint list` and the sprint read layer return them as `dod` with `progress`, the met weight over the
weight of every item not descoped; until every such item is weighed each counts 1 and `estimated` is
false. A descoped item has share 0, is left out of `total`, and carries `descoped`: who, when and why. A sprint without items (every sprint opened before
them) reads `structured: false` with no items and no progress; nothing is parsed out of its text.

`sprint dod set-weight` (observer or PO) sets an item's weight, 1, 2, 3, 5, 8 or 13, with a reason; a
repeat re-estimates it, and each call is its own `dod_item_weighed` history event. `sprint dod meet` needs
`--evidence`; `sprint dod reopen` takes a met item back with a reason. `sprint dod add` (PO only) appends
items with a reason, which is also how a free-text sprint becomes addressable.

Delivery and live verification are independent: `dod.in_main` counts items in main, while
`dod.met` counts verified items over the same `dod.total` (excluding descoped items). Each item's
`delivery` names its state, source, linked cards, merge facts and excluded cards. Automatic delivery
requires at least one counted card and a committed dispatcher Done transition with `release_merge`
(`base: main`, nonempty `merge_sha`) for every counted card. The set comes from explicit `sprint`
and `dod_item` metadata on all active and archived cards. Only successful PO/observer `cancelled`,
`superseded` or `wait_cancelled` audit records withdraw a card; archives alone and seed `supersedes`
relationships do not withdraw work. A new unmerged linked card removes automatic delivery.
Unlinked cards, ordinary Done, reports, review, CI and observer resume text prove no merge.

`sprint dod in-main --ref sprint:N --item dN --role observer --evidence <proof> --request-id ID`
(also PO) records delivery only for an item with no linked cards, including archived or withdrawn
cards. It uses the usual sprint/identity guards and request replay, with a `dod_item_in_main` audit
event and optional `in_main_manual` evidence/role/actor/at in the existing item metadata. Any later
card makes that manual evidence ineffective. Delivery never meets or reopens an item and never
relaxes sprint close. A missing card or audit source yields `delivery.state: unknown` with its
reason and `dod.in_main: null`, preserving met, weights and evidence. Default `SprintReader.show`
uses snapshot-backed card selections and leaves delivery unknown without loading archive or delivery
audit facts; metadata-only reads also leave it unknown. Display readers explicitly request
`show(..., include_delivery=True)` with cards, or the shared batched `project_dod` for status/list
and web reads. CLI sprint show/status/list and the sprint page expose both counts and each item's
delivery basis beside its live evidence.

The goal and the items are the owner's contract, so two more verbs are PO only and need an open sprint.
`sprint dod edit --item dN --text <wording> --reason <why>` rewords an open or met item; its id, weight,
state and evidence stay, and its `dod_item_edited` event records the new `text`, the `previous_text` and
the reason. `sprint dod descope --item dN --reason <why>` moves an open item to `descoped` with a
`dod_item_descoped` event. A met item is reopened before it is descoped; a descoped item takes no edit,
weight, meet or reopen, and is never brought back.

A close of a sprint with items needs every item met or descoped. The observer's close is refused with
`close_plan_forbidden` while one is open. The PO's close goes through and files each unmet item as a new
issue of the sprint's product, reason "sprint closed early by owner, item not met", naming the sprint and
the item's weight; `sprint close-result` lists them as `close.dod_issues`.

A close made with no closeout writes none. The protocol operation requires one
([Closing one](pipeline-reads.md#closing-one)); the writer takes it as an option for recovery and internal callers.

#### A comment on a sprint that has ended

A closed or stopped sprint accepts no current task and no observer resume. A comment is accepted. It
does not change status, reopen the sprint, restore a reservation, or wake or launch a head (the tick
stops the observer of a non-open sprint and drops its record). It is idempotent on `request_id` like
every sprint write. Its delivery reads `not_deliverable`.

What `SprintWriter._write` answers for every sprint write it handles when the sprint is `closed` or
`stopped` (the complete set; pinned by a test that derives the kinds from `SprintWriter`):

| sprint write | a `closed` or `stopped` sprint |
| --- | --- |
| `budget_recorded` | `accepted` |
| `commented` | `accepted` |
| `current_task_set` | `refused` — `closed`, exit status `3` |
| `dod_item_descoped` | `refused` — `closed`, exit status `3` |
| `dod_item_edited` | `refused` — `closed`, exit status `3` |
| `dod_item_met` | `refused` — `closed`, exit status `3` |
| `dod_item_in_main` | `refused`, `closed`, exit status `3` |
| `dod_item_reopened` | `refused` — `closed`, exit status `3` |
| `dod_item_weighed` | `refused` — `closed`, exit status `3` |
| `dod_items_added` | `refused` — `closed`, exit status `3` |
| `e2e_budget_raised` | `refused` — `closed`, exit status `3` |
| `e2e_charged` | `refused` — `closed`, exit status `3` |
| `executors_set` | `refused` — `closed`, exit status `3` |
| `po_session_set` | `accepted` |
| `production_allowed` | `refused` — `closed`, exit status `3` |
| `owner_decisions_recorded` | `refused` — `closed`, exit status `3` |
| `restored` | `accepted` |
| `resume_recorded` | `refused` — `closed`, exit status `3` |

A late budget charge updates the totals `show` reports but cannot stop the sprint again or change its
status (the hard-limit edge is taken only from `open`). A restore rebuilds fields from a backup and is
accepted on any status. `po_session_set` is written by the PO service's resolver, which refuses to
start a re-seed on a sprint that is not open (a repeat that finishes one begun while the sprint was open
still records its session), and by `sprint set-po-session`, which refuses a sprint that is not open.

### Budget

Installation config may set `sprint_budget.signal` and `sprint_budget.hard`; defaults 3 and 6. Omitted
values resolve to defaults before a hard limit below the signal limit is rejected. Each charge is a
`budget_recorded` audit event; the charge that stops a sprint is paired with a `budget_hard_stopped`
event carrying the hard limit and the triggering card-event identity. `show` returns thresholds and
`signal_reached`/`hard_reached` with totals. The signal appears in a newly launched observer prompt
and does not stop work. At the hard limit the dispatcher marks the sprint `stopped`, stops its
observer and skips new linked claims; active cards continue their cycle. Only
`sprint reopen --role po` clears the stop.

This budget counts restarts. The e2e run budget, which counts paid e2e runs, is separate:
[The e2e run budget](e2e.md#the-e2e-run-budget).

### Observer card lanes

An observer keeps at most two `code` cards of its sprint active at once (Ready, In progress, Validate or
Assessment); a `research` or `infra` card counts as one of them, and `decision`, `operation` and `wait`
cards keep their own rules. A second card is allowed only when all of these hold:

- it serves a different DoD item from the first;
- the two touch disjoint subsystems and files, as named in both specs;
- neither has `blocked_by` on the other;
- the project's `policy.code_concurrency` admits two (each project admits one more when the cards are
  in different projects).

Otherwise work stays sequential, and a card that needs another's result is cut with `--blocked-by
<ref>`. Each card is still analysed on its own at Assessment; a red or Blocked card does not stop
deciding the other. The rule binds the observer; the dispatcher enforces only its claim capacity, so a
card beyond `policy.code_concurrency` waits in Ready for a slot.

### Resume and observer wakes

`sprint resume` accepts JSON with required string fields `selected_step`, `selected_why`,
`rejected_alternatives`, `current_task`, `dod_state` and `next_safe_step`. It is stored apart from
normal comments with a `[sprint:resume]` marker, as a concise semantic delta rather than a copy of
machine telemetry. For an open sprint, `show` and `status` compute freshness only from semantic
observer work: a card entering Assessment, Blocked or Done (except a Done whose release merged, see
[Post-merge CI](#post-merge-ci)); a post-merge CI result; a budget event; or a PO sprint comment.
Claims, reports, Validate moves, reviewer launches, routing and observer-authored events do not age a
resume. Missing data is `resume_missing`; a semantic transition may trail its resume for up to five
minutes, then `resume_stale`.

A closed or stopped sprint records no resume and takes no current task, so its freshness is read from
its row's last record alone. A post-close comment is accepted
([A comment on a sprint that has ended](#a-comment-on-a-sprint-that-has-ended)), and a terminal sprint's freshness never reads the audit the comment is recorded in. `reopen`
restores the ordinary comparison. A sprint summary reads the committed audit at most once per
operation, and not at all when every sprint has ended. Neither command reads an observer transcript.

The dispatcher records a durable delivery batch before it wakes or replaces an observer, coalesces
pending semantic events to one high-water mark, and owns all waiting for workers, reviewers and CI. An
observer acknowledges by passing the `--delivery-id` and `--through-event` from `status` to
`sprint resume` (audit payload, not resume fields). `ummanu status --json` exposes the same state
for every sprint in `installation.sprints.items` (stopped status and reason, budget, resume freshness,
observer state); an unreadable live board is reported in `installation.sprints.error`.

Only these open observer work: semantic card edges (Assessment, Blocked, Done), a post-merge CI
result, an eligible human control-plane return to Issues, sprint budget events and PO sprint comments.
Claims, routing, reports, validation telemetry and observer-authored writes do not. Delivery records only that the head took the
prompt; the next ordinary reconciliation reads one durable audit snapshot and closes the batch only on
the matching resume. Delivery never polls the board or calls an observer-facing `Monitor` command.

A replacement that starts or is adopted gets its full wake retry budget. Failed launches still count
in delivery evidence. A refused Codex fan-out check blocks the observer without a scheduled retry.
If the dispatcher stopped after initialising the observer repository, the next launch finishes the
root commit before creating a workspace.

#### Post-merge CI

After a release, the observer is woken on the post-merge CI result, not on the merge. When a release
merges a card (either merge path: the GitHub pull request or the fast-forward push of a local-CI
project), the dispatcher records a post-merge watch in its own
production state (`post_merge_watches`: card ref, project, integration base, the commit that actually
landed on the base, attempt id, attempt round, report generation, start time) before the Assessment → Post-merge CI release, which carries a
`release_merge` marker. The watch survives a restart outside head records. Teardown and the release
writer clear the round and claim; Post-merge CI takes no worker slot or new round and is not an active
card of [Observer card lanes](#observer-card-lanes). The merge fact counts toward DoD delivery before
final Done.

A release may reuse a landed watch only when its persisted attempt id, attempt round and report
generation match the releasing record. A missing or different identity blocks the release before
merge, teardown or use of the old marker. The same round retries an unreadable landed SHA without
merging twice. A watch without this identity can still settle its committed Done release, but
cannot authorize a new candidate.

Each tick reads the base's CI for that exact commit (its workflow runs, every check-runs page and the
combined status) and judges it in one place, `post_merge.read_merge_ci`, with the gate's rollup narrowed to
`validation.required_checks` when declared. The result is terminal only for a reading that is complete
and exact: every answer a well-formed JSON object of the expected shape, every check run and the status
naming the full merge commit, the check runs read across all pages adding up to `total_count`, every
Actions run named by a check accounted for and, for `green`, every required check present.
If the list omits a named run, the watch reads `actions/runs/{id}` once for that run in the tick.
An unreadable run or a mismatch in its id or full `head_sha` keeps the watch pending. Checks of
`dynamic` runs are excluded whichever way the watch found the run. The watch resolves to exactly one of:

- `green` — every selected check finished successfully and, without `validation.required_checks`, every
  workflow run on the commit except `dynamic` ones has completed;
- `red` — at least one failed; the result carries the run ids, the failed check names and the gate's
  classification (`infrastructure` only when every failed run read is infrastructure, else `product`);
- `absent` — the project validates without GitHub CI, or no workflow triggers on a push to the base
  (the gate's trigger analysis, read off the merged checkout); decided at once, without waiting;
- `timeout` — no terminal result within `UMMANU_POST_MERGE_CI_CEILING_SECONDS`, default 3600 (one
  hour).

If any one condition fails, the whole reading is pending, whatever the other answer says: a transport
error, an unreadable or malformed `gh` answer, a partial page set, a check for another commit, a
completed check without a conclusion, a run that has not started. Pending lasts until the ceiling and
then resolves `timeout`; none of it is ever `green`. A required check that runs only on pull requests therefore holds the watch to the
ceiling.

The result is written to the watch first and then published once, under fixed request ids: one
dispatcher card event (a comment carrying the `post_merge_ci` payload) and, for a sprint card, one
dispatcher comment on the sprint naming the card, the full 40-hex merge commit, result and runs. A replay after a crash
republishes the same fact and writes nothing new. The one enforcement place is the observer
significance predicate (`tasks.is_significant_card_event`): the Done of a release that merged is not a
wake, the post-merge result is. A Done with no merge (research and infra cards, a decision or
operation card the PO completed, a release that merged nothing, automerge off, a manual PO or steward
Done) wakes as before. The wake text states the result
with its runs, and for `red` the failed checks and classification; a red result is never worded as a
plain Done. After publication, `TaskWriter.settle_post_merge_ci` verifies the committed dispatcher
result against the release's base and full merge SHA. Only green moves Post-merge CI → Done,
under a stable watch request id; the `card.moved` event retains `release_merge` and links the result
with `post_merge_ci_event`. It needs no new accept, review, merge or teardown and creates no second
observer wake. The release into Post-merge CI emits `card.released`.

If the current card is outside Done and Post-merge CI, the watch keeps reading and publishing its
actual merge result, then retires without settlement or after-merge enqueue. The committed result
remains evidence; a Blocked or reworked card receives no completion authority from that watch.

A merge whose production activation was refused is watched apart, under `post_merge_result_watches`: its
result is published on the card and the sprint and the watch ends, whatever the card does meanwhile. It
authorizes no release, settles nothing and asks for no manual disposition.

Pending stays Post-merge CI. Red, absent and timeout publish their result and leave the card there
without a worker, automatic rework, hotfix or ignore. No role can use generic `task move` to enter
or leave this wait, except the admitted dispatcher release into it. A published non-green watch can
be dropped; the state and immutable result remain the unfinished obligation until a
[manual disposition](#manual-disposition). The wake for a non-green result names that command with
the result's event id.

##### Manual disposition

```text
task dispose-post-merge --ref <card> --role observer|po --result-event <result event_id>
  --action ignore-flake|issue|hotfix [--follow-up <ref>] --reason <why>|--reason-file <file>
  --request-id <id> [--sprint-override --sprint-override-reason-file <file>]
```

`TaskWriter.dispose_post_merge_ci` is its one writer. Under the card's reference lock and board
transaction it requires the card in Post-merge CI with its latest transition the dispatcher's
release carrying `release_merge`, and `--result-event` naming that card's committed dispatcher
`post_merge_ci` fact for the same card, base and full merge SHA with result `red`, `absent` or
`timeout`. A pending, staged, missing, green, foreign or other-merge result is refused, as is a card
outside Post-merge CI. `ignore-flake` accepts the risk and names no follow-up. `issue` names an open
Issue whose product owns the card's project; `hotfix` names an open code card of the same project,
never the card itself. The handle creates, starts or reruns nothing: the issue or hotfix exists
first, and a hotfix runs as an ordinary card.

Only the observer of the card's open sprint, or the PO within the sprint guard (an override with a
reason for a reserved project), may dispose; every other role is refused. The disposition moves
Post-merge CI → Done as `card.moved` by that role. Its reason states the non-green result, merge
SHA, action and follow-up, and its data keeps `release_merge`, `post_merge_ci_event` and
`post_merge_disposition` (`action`, `reason`, `ref`). It writes no green fact and repeats no accept,
review, merge or cleanup. Done here means a person closed the obligation, not that CI passed:
after-merge e2e is never queued from it and DoD delivery still reads the dispatcher's release merge.

The request id binds the payload. A repeat with the same id and payload returns the committed result
without another transition, comment or origin return; another action, reason, result, follow-up or
actor under that id is refused with `request_conflict`, and a later request finds the card Done and
is refused. A live watch reading the Done keeps publishing its result, sees the disposition bound to
that result and merge, and retires without moving the card back. The disposition is not an observer
wake; a delegated card returns its result to its origin once, from this Done.

A live watch from a released Done is settled by the same owner against its committed merge marker.
Unresolved and non-green obligations move Done → Post-merge CI with `card.moved`; an exact committed
green completes the already released Done without reconstructing intermediate history. Watches with
a saved result reuse it; published watches retry settlement and enqueue without republishing.
Historical Done cards without a live watch remain unchanged.

After green completion, a project whose e2e stage declares `placement: after_merge` queues the card
for that project's next after-merge e2e run ([After merge](e2e.md#after-merge)). The watch survives a failed
finalization or enqueue and is dropped only once the card is queued, or its project is established
not to be `after_merge`. After-merge e2e retains its separate admission, budget and red-result policy.

An Assessment entry is one decision visit. The first observer `task decide` is canonical for that
visit; a redelivered turn repeating the same kind returns that decision without another comment, and
a different kind is refused until the card enters Assessment again. The decision transaction (fresh
state read, visit resolution, staged board/audit write) is serialized per card.

### The open-sprint limit

The instance setting `open_sprint_limit` is an integer from `1` to `3`; absent means `1`. A value the schema refuses
fails closed to `1` (never widening the limit or stopping admission), and `validate_instance` reports
an `open_sprint_limit` finding. The limit is read from installation config at admission time, so
changes need no restart; an unreadable config answers `1`.

This section is the single statement of what admission checks. Each check reads live state before the
first board write, in this order:

1. **disjoint project reservations**, at either limit: a project another open sprint reserves is
   refused, naming the project and holder;
2. **a different product**, at a limit above 1 only: two open sprints may not share the owning Product. A
   sprint with no product cannot be proven disjoint and is refused, whichever side it is on (the
   candidate is judged on its own value first);
3. **non-overlapping canonical repository roots**, at a limit above 1 only, compared as absolute resolved
   paths; nesting counts as overlap. A stored root that is not absolute is refused on either side, not
   resolved at check time. The candidate's own roots are judged before any pairwise comparison, whether
   or not another sprint is open;
4. **the count**, at either limit: the installation already holds as many open sprints as it may.

Resource collisions are reported before the count, including at the limit, because a resource refusal
names the sprint holding it. At limit 1 only checks 1 and 4 run.

`create`, `reopen` and restore hold the same invariants under `sprints/admission.lock`. Restore judges
the exported open sprints as a set: once, before the first backend write of either set, admitting rows
one at a time in reference order against the rows already accepted, at the *target* installation's
limit, with the whole restore inside the admission lock.

### The declared observer

A sprint carries exactly one observer value in `sprint_observer`. There is no default, no inheritance
from `role_defaults.observer` and no missing-field fallback. Four tagged forms exist; only the first two
are executable:

| form | meaning |
| --- | --- |
| `{"kind": "head", "profile": "claude-opus-high"}` | the sprint is observed by that one head profile |
| `{"kind": "none"}` | the sprint runs without an observer |
| `{"kind": "historical", "profile": HEAD, "source": "observer_lifecycle_audit", "event_id": EVT}` | a closed row whose head was recovered from durable lifecycle events |
| `{"kind": "historical", "profile": null, "source": "migration_unknown"}` | a closed row that never launched an observer |

A `historical` value is provenance, not a declaration; an open sprint carrying one is corrupt.

`create` and `reopen` require `--observer`: `none` or one head profile from `heads.yaml` (absent, null,
empty, `default` and `inherited` are refused). A named profile is resolved against this installation's
head registry at create, reopen and the restore preflight; a sprint is never opened, reopened or
republished on a head that does not exist. Registry drift after declaration is handled by the fence.
`reopen` writes the new choice while the sprint is still closed and then changes status; `create`
writes it before the reference publishes the row.

The reader is strict: an open sprint whose observer metadata is missing, unreadable, historical, or
names a profile the registry lacks is corrupt. It is not launched from `role_defaults.observer`, its
cards do not move, and it does not become observer-free.

Restore validates the whole exported set, cards included, before the first backend write, and refuses
rather than publishing part of it. Every exported row, closed rows included, must carry a value; a row
without one is named and refused. Repair: declare the value on that row in the export's
`state/board/sprints.json` and restore again. The same repair applies to an open row whose declared head
left the registry.

### The optional executor pins

A sprint may fix the worker profile (`sprint_worker`) and the reviewer profile (`sprint_reviewer`)
its cards run on. Each is independent:

| state | meaning |
| --- | --- |
| the field is absent | the owner pinned no profile for that role; the sprint's observer chooses one per card under the current rules |
| the field holds a profile name | every card of this sprint runs that role on exactly that profile |
| the field holds anything else | corruption, reported as such; it is never read as "pinned nothing" |

`sprint show` always answers both roles as `{"state": "unset"}` or
`{"state": "pinned", "profile": HEAD}`; `sprint status` carries the same beside the observer state. No
read substitutes `role_defaults`, an empty string or `null`, and no pin is inferred from cards.

`none` and the empty string are refused at `sprint create`; a role is left unpinned by omitting its
option. A named profile is resolved against the head registry at `sprint create`, before any row,
field or audit event; an unknown profile or unreadable registry is refused. `sprint reopen` does not
restate pins; they survive a close.

The PO re-pins an open sprint with

```bash
python3 -P -m ummanu sprint executors --ref <sprint> --role po [--worker HEAD] [--reviewer HEAD] [--request-id ID]
```

At least one option; a role left out keeps its pin. The profiles are checked as at create, the write
holds the admission lock and records one `executors_set` audit event (`pins`, `previous`). Cards cut
after it run on the new pins; a card already cut keeps the profiles it was written with until a
`task edit` restates them. A repeat of the request id replays, the same request id with other pins is
`validation`, pins equal to the stored ones answer `already_set` with no event, and a sprint that is not
open is refused (`closed`).

The observer launch document prints both roles in an `## Executors` section: the pinned profile, or
that the owner fixed none and the observer chooses per card.

Every write of a card's `head` or `review_head` — `task create` (first, later or recreated card) and
`task edit` — goes through one check: it writes the pinned profile when the caller names none (including
an edit that would clear the field), and refuses a different profile with `sprint_executor_pinned`,
naming the sprint and pinned profile. An unreadable pin refuses both with `sprint_executor_unreadable`.
The dispatcher's `resolved_head` at claim is not a separate write path: it launches the profile the
card declares. A sprint that pins nothing adds no check.

Pins travel the recovery path: the normalized export carries a key per role only where pinned, absence
survives the round trip, both fields are compared by sprint parity, and an exported key that is not a
profile name stops restore in preflight before the first backend write.

### The observer fence

The production tick checks every open sprint's observer before it reconciles records, advances active
cards or claims Ready. The check reads the sprint board, head registry and observer records and
launches nothing.

A sprint is fenced when its declared head has not been launched, is dead, does not match the running
record, is parked behind a failed bring-up, or its declaration is corrupt. Fencing is project-local: it
excludes that sprint's reserved projects and linked cards from reconciliation, advancement and Ready
claims; other projects run. `{"kind": "none"}` passes with no launch and no probe.

An unreadable sprint board fences. Each successful pass records every open sprint's reservations in
production state; a pass that cannot read the board fences from that snapshot plus every card whose
metadata names a sprint. Cards in no sprint keep running. Known gap: a sprint admitted after the last
successful pass is in neither source, so a card in a project it reserves that does not name the sprint
can advance or be claimed until the next pass that reads the sprint board.

The fence writes one durable `observer_fence_raised` event with `outcome: critical` per reason (`deferred`
while no observer record exists yet, its first launch being due or waiting for the resume, and for the
drain's own deferral under a drain or freeze; the cards stay fenced and the tick is not degraded), and
`observer_fence_cleared` once adoption is confirmed: a record for that sprint naming exactly the declared
profile, with a live pid on disk. An unwritten pid does not clear it, so clearing normally happens on a
later tick than the launch.

If the fence check raises (e.g. its critical outcome cannot be staged on a full or unwritable volume),
the tick returns `observer-fence-unavailable` and runs no reconciliation, advancement, budget
accounting, observer reconciliation or Ready claim.

### The sprint guard

`task create --sprint` records the sprint reference in card metadata; `task show` and `task list`
expose it as `sprint`, and `task list --sprint` filters by it. `sprint show` derives `cards` from live
card metadata. New links are refused after a sprint is closed. `current-task` requires that the card
already carries this sprint reference.

A sprint's current card is a set of refs in the order they were set, one `sprint_current_tasks` row
each, scoped to a card of the sprint. `current-task --task` makes the set exactly that card, `--add`
appends one and refuses a ref the set holds, and `--clear` drops one and refuses a ref outside the
set. Each write is one `current_task_set` event whose payload names the ref as `task`, with `change:
add|clear` for the last two. Every reader shows `current_tasks`, the whole set, and `current_task`,
its first ref; `sprints.current_task_ref` stores that first ref for readers that know one card only.
A reader that holds the sprint's cards (`sprint show`, `sprint status`, the observer launch) leaves a
Done or archived (cancelled, superseded) card out of both while another current card is open and not
Done; the stored set keeps it until a write clears it. An export record carries `current_tasks` only
for a set of two or more.

`task create --sprint sprint:N --dod-item dN` links every fresh card of a structured sprint to
exactly one stored, non-descoped DoD item. The item is required for all card types in such a sprint;
unknown items, multiple items, a link without a sprint or a link to a free-text DoD are refused
before a card is created. An unsprinted card or a card of a free-text sprint needs no item. The link
is saved atomically with creation and participates in request-id identity. `task show` and every
task reader/list expose `dod_item` as the saved id or `null` for an unlinked card. Readers never
infer a link from prose, position or `current_task`; existing cards remain unlinked until assigned.
Dispatcher follow-up cards carry the source card's explicit saved item when they use its sprint;
an unlinked source supplies no inferred item and still requires an operator's assignment.

`task create --closes-issue issue:<id>` (repeatable) marks the card as the one that completes that
Issue. Each named Issue must exist and be open, and on a card with `--sprint` it must be among that
sprint's declared `issues`; otherwise the create is refused as `validation`, exit 2, before any card is
written. The marks are stored in `task_issues` with the card, take part in request-id identity, and
`task show` and `task list` expose them as `closes_issues: ["issue:<id>", ...]` (absent on an unmarked
card). They are not editable after create. The gate turns them into the `Fixes` lines of the card's
[pull request](delivery.md#the-pull-request-a-github-gate-opens). A project that opts in to
[GitHub issue claims](../OPERATIONS.md#github-issue-claims) keeps a sprint's linked GitHub issues
assigned while the sprint runs; a Done card carrying the mark keeps the closed sprint from releasing
that Issue.

`task bind-dod --ref PROJECT-N --sprint sprint:N --dod-item dN --role observer --request-id ID`
assigns an existing unlinked card, including a Done or archived card, to an item of its own open
structured sprint. The observer must be bound to that sprint. The PO may use the same handle with
`--role po` and the ordinary `--sprint-override --sprint-override-reason-file FILE` when its project
is reserved. Stored membership, sprint status and item scope are checked; reassignment to another
item is refused. Repeating the same link is safe; the same request id replays only the same payload.
The `dod_item_bound` audit event names the card in `ref`, and the sprint and item in `payload.sprint`
and `payload.dod_item`. Ordinary edit, report, rework and release paths preserve the saved link.
The link uses `tasks.extensions.extra.dod_item` through the board metadata seam, with no migration.

An open sprint holds every project in its `reservations`: only its observer may create a card of the sprint
there, and only with `--sprint` naming that sprint. Observer and dispatcher may move and edit linked cards.
The PO may create a card linked to the holding sprint, and move or edit a card linked to it, only with
`--sprint-override` plus a non-empty `--sprint-override-reason-file` (the reason is stored as its own audit
field); creating a `decision`, `operation` or `wait` card needs none. Without it the PO gets
`sprint_write_forbidden`, as do retro, steward and every other role; the refusal names the holding sprint.

A PO create, move or edit of a card linked to no sprint (and a create that links none) is not refused
because its project is reserved, for every kind and without an override; running it is decided at
[admission](tasks.md#cards-outside-a-sprint). This narrowing is inside the one guard every `create`, `move`
(including a replayed generic move) and `edit` passes, after the index is verified, so an index that
cannot be verified still refuses the write as `sprint_guard_unavailable`. An override passed anyway is
granted and audited as before.

Both guard answers are audited once per request id: a refusal as `sprint_guard_denied`; a granted
override as `sprint_guard_override` carrying project, holding sprint, override reason and the request id
of the authorized operation. Each has its own derived request id, and the grant is written before the
operation stages or effects anything; an override that could not be recorded does not happen. The
grant record is separate from the operation's own record, with the same shape across `move`, `create`
and `edit`.

A write with role `observer` is authenticated against the sprint it names first. The dispatcher binds
`UMMANU_OBSERVER_SPRINT` and `UMMANU_OBSERVER_GENERATION` into the head's command line;
`runtime.env` cannot supply or replace them. A card linked to another sprint, or `sprint resume` /
`sprint current-task` naming another sprint, is refused as `observer_sprint_mismatch`; a head with no
binding is refused as `observer_identity_unbound`. Both are audited as `sprint_guard_denied` with that
code.

The check keys off the declared role. `sprint comment` and `sprint close` of role `observer` are guarded
the same way, and an observer's `issue create` must be bound to a sprint. `sprint reopen` and the budget
write take role `po` with no binding. A head that declares `--role po` in the observer's name is refused
as `role_masquerade` (see [Sprints](#sprints)); the observer closes its own sprint as `--role observer`,
audited with that role.

The index of projects held by open sprints is kept next to the audit log, keyed by project id; an index
in an older key space is rebuilt from the sprints board before it answers. A project outside any open
sprint triggers no sprints-board read. For a write into a held project the sprint is re-read live; an
unreachable board returns `sprint_guard_unavailable`. Closing or stopping a sprint releases the hold.

### Task writes and the audit

Sprint mutations share the board event log and pending-audit recovery with card mutations, carry the
sprint reference as `ref`, and a repeated `--request-id` returns the committed event. An id is repeated
only for the same operation, sprint and input: with any other it is refused (`validation`) and writes
nothing. The input of `sprint resume` is the entry without `recorded_at`, plus the delivery it acknowledges;
`sprint allow-production` compares the project and not the reason.

Every write passes role guards and transition checks. A mutation first receives an append-only pending
audit event, is checked against the live board, and only then counts as committed. An unresolved
pending write blocks a consistent export and the recovery checkpoint until `reconcile-audit`, or until a
checkpoint tick settles it once it is staged longer than 15 minutes: committed when its effect is proven,
refused otherwise.

Card state changes (`move`, `claim`) run through the board host and are recorded as typed protocol
events in the board store (`requests` and `board_events`): `record_type` is `board.protocol_event`, the
edge is `transition: {source, target}`, and the reason is text. Older generic `moved` and `claimed` rows
stay readable as written; `report`, `verdict` and `decide` are typed events without a transition
(`card.reported`, `card.verdict`, `card.decided`), and every other operation (`routing`, comments,
create/edit/archive) keeps its generic record. Readers of card transitions must handle both shapes,
distinguished by `record_type`. A request id recorded as a generic `move` or `claim` keeps that
operation: a retry replays that record and finishes its cleanup.

One staged occurrence has one outcome owner, `MutationEventTransaction`, and one window in which its
record may be discarded: the call that issues the single column operation. Everything before that call
(reading the card, re-authorizing the edge) is inside the window. Everything after is fail-closed,
including the confirming read: a read that times out or finds another writer's column is
`backend_error`, and the surrounding SQL transaction takes back the column and the record together.

Follow-up board work runs inside the same transaction, after the column effect is confirmed and before
the event commits: claim metadata for `claim`, the routing and retry reset on a move into Ready, Done or
Post-merge CI, clearing the review head on a move out of Validate or Review, and the move's reason comment.
All of it is one SQL transaction: a refused or failed column move or follow-up rolls everything back and
leaves nothing.

A Card move therefore leaves no pending typed transition. For one already in the audit, recovery re-reads
the card and commits its exact event only when the requested target is live. It never repeats a column move
and refuses an unproven, contradicted or gone effect, leaving the pending record. Recomputable outstanding
work (the Ready and Done reset) is finished first, and the record is not closed while incomplete. A claim's
metadata (worker id, resolved heads) is not recomputable: recovery publishes the proven occurrence and
leaves the missing claim to the dispatcher's live claim check, which reports a controlled divergence instead
of launching. Retrying the same request id while the record is still pending also restores the metadata (no
admission check or column move is repeated); once `reconcile-audit` has published the occurrence, the retry
answers from the committed event and writes nothing.

A `--request-id` is an ownership claim over the operation it recorded. A retry under an id the audit
holds, committed or staged, is answered from that record only for the same event kind, card and
request — for `create`, `comment`, `report`, `verdict`, `decide`, `claim`, `move`, `edit`, `archive`,
`routing` and restore writes alike. For a report the comparison covers the marker, body digest and
classification, so a second `report --kind done` under the previous round's id with a new body is
refused with `validation` (exit 2): no second event, comment or false success. Three fields are excluded
because a retry cannot recompute them: the column a `move` left, the digests of text an `edit`
overwrote, and a restored comment's body until confirmed on the card.

Every task write result carries `replayed`: `false` when this call performed the write, `true` when it
answered from an event an earlier call under the same id had committed or staged.

`report --kind done` on a code card checks `git status --porcelain` of the worker's workspace first and
refuses with `uncommitted` when there are uncommitted changes (an untracked runtime tail does not count).
`--kind blocked` is not gated. The dispatcher's later check stays as defence in depth.

`report --kind blocked` requires `--classification`: `external_fact` (a fact outside the card must
change first) or `wrong_task_definition` (the card itself is wrong). It goes into the `reported` audit
payload as `classification` and into the report comment as a `classification:` line under the marker,
in the one backend write the report makes; it is not card metadata. `--kind done` refuses a
classification. An observer moving a card out of Blocked must give a non-empty reason (as the steward
must moving one in); it is a card comment carried by the transition event. The `reported` events are
the authoritative copy of block classifications. The report vocabulary is defined once, in
`ummanu.board.marker_payload`.

`report --kind partial` records progress the worker cannot finish in this card, as marker
`report:partial` with status `partial` and no classification (`--classification` is refused). Its body
must carry three non-empty level-2 sections: `## Done` (what works), `## Not working` (what the worker
cannot get working) and `## Propose to extract` (what should become a separate card); a missing or
empty one is refused with a `validation` error naming it, and nothing is written. On a card with a
candidate (`code`) it refuses an uncommitted workspace as `done` does, needs no broad-check receipt,
and records the checkout's HEAD as a full 40-character `partial_commit` in the `reported` event data,
the seed for a later reslice. A `research` or `infra` partial report records no commit. The worker's
`TASK.md` carries the partial command beside the done and blocked ones. The dispatcher consumes the
round's partial report like the others: it records the worker phase's usage, retains the worker's
conversation (or stops it confirmed when retention fails) and moves the card In progress ->
Assessment once, under a request id keyed on the park's comment baseline, so a crash between the
park intent and the move moves it once. No review runs; the report body is the Assessment evidence.
On a visit opened by a partial report (the last report before the park is `report:partial`), `task
decide --kind accept` is refused with a `validation` error; `rework` resumes the retained worker with
the decision as its next input, and `reslice` ends the attempt Blocked, as for a review park.
