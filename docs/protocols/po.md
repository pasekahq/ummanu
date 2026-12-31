# PO protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## PO delegation

A PO turn is a conversation with the owner. Work that would take longer than about a minute, or read
more than about ten files, becomes a card the PO cuts (the rule its instructions state,
`packaging/po-workspace/AGENTS.md`), and the card's result comes back to the session that cut it as a
new input. Nothing waits in the turn, and a background job is not a way to wait: a
long wait is a [wait card](tasks.md#wait-cards).

**Origin.** `task create --role po` inside a PO turn records the card's origin: the turn's session
(`UMMANU_PO_SESSION`) and the request id of the input the turn answers (`UMMANU_PO_REQUEST`), both set by
the PO service in every turn. There is no flag for it: the CLI reads the two variables for `--role po` only,
any other role's create ignores them, and `TaskWriter.create(origin=...)` refuses an origin for any role but
`po` (`validation`), with dispatcher exceptions that carry an existing card's origin onto a card cut for it:
the decision a spent e2e cap needs, the hotfix of a red after-merge e2e run ([After
merge](e2e.md#after-merge)), and the operation for a refused production activation, for an after-merge run
without a confirmed result or for a red run's unowned hotfix. Outside a PO turn no origin is recorded. The
origin is one typed field of the extension bag, `extensions.extra.po_origin` (JSON `{session, request}`),
written once by create and part of its request identity (`po_origin` in the create payload: the same turn's
retry replays, another turn's is a conflict); nothing writes it afterwards. `task show` and `task list`
carry an `origin` block: `po_session`, `request_id`, `current_session` (the session a result goes to now:
the origin, or the successor that replaced it), `executor` (below) and `returns`, the card's outbox rows
(below), oldest first (`event_id`, `state`, `created_at`, `delivered_at`, `status`, `notice`, `session`,
`request_id`). The dispatcher's side is a second bag field, `po_return` (`executor`, `successors`), written
only by the dispatcher (`TaskWriter.record_po_return`).

**The outbox.** What a delegated card owes is written down when it becomes owed. The board store keeps
one table, `origin_returns` (revision `0022_origin_returns`, `board/origin_outbox.py`): one row per
transition into Done or Blocked of a card that carries an origin and is not a wait card, with the card
ref, the transition's event id (unique) and audit request id, the column it entered, when, and its
delivery (`delivered_at`, `status` `delivered` or `skipped`, the session that took it, the input's
request id; `notice` is read only). The row is written by `SqlTaskAudit.append`, the one place a committed
audit record is written, in the same transaction as the record, and a card transition's move and its
event commit in one transaction (`TaskWriter._transition_card`): the move, its event and its row stand
or fall together, and no writer can commit one without the other. Every writer of a transition into
Done or Blocked reaches it: `task move` of any role (the dispatcher's edges, a release's Done, the wait
edges, which owe nothing since a wait card writes no row), `task complete`, and a pending transition
finished by repair. Archive, reopen and any later move write no row and touch none. The
normalized-board restore replays history through `append(..., restoring=True)` and imports the
saved outbox as state, keyed by `event_id`, in the same restore transaction. Pending, delivered and
skipped rows retain their order, audit request id, timestamps, notice, recipient session and
`po_request_id`; the last field is the PO delivery key, distinct from the audit `request_id`.
Conflicting deliveries fail and roll back the import. Restore sends no return and starts no PO
session. A saved pending row does not prove that its PO session is available: PO session/request
portability is outside this checkpoint's coverage. Released version-1 board exports have no outbox
coverage; recovery reports that boundary and never reconstructs unknown deliveries from history.
The portable file and integrity checks are specified in [Recovery](../RECOVERY.md#board-import).

**Return of the result.** Each tick, after the claim pass, the dispatcher reads the undelivered
outbox rows in id order, one indexed query, and scans no card (`dispatch/origin_returns.py`).
`pending_returns` is that query, and it is the only thing that decides what is returned: nothing reads
a card's present column or picks "the latest" event. A card that was Done or Blocked and was since
reopened, moved on or archived before any pass still has its row. Rows are made oldest first; the
first row of a card that does not complete stops that card for the tick, and its later rows wait for
the next; no row is skipped because a later one exists. For each row, the dispatcher reads the card
(`task show` finds an archived card) and its audit, finds the row's event by its event id, and submits
one input to the origin session through `PoService.submit`, `source: dispatcher`, request id
`dispatcher-origin-return-<card>-<event id>`, with the facts `{card_ref, kind: <the card's kind>,
touches_production: null, sprint_ref, input: delegated_result}` (any kind, in a sprint or not; no rights
section). The input carries the card ref, kind and title, the terminal state and when, the sprint, and
the result: for Done the completion record when the Done move carries one (`[completion:...]`, with the
decision the move names), else the worker's done report of that round, else the Done move's reason; for
Blocked the Blocked move's reason and a classification (the round's `report:blocked` classification,
else `board: <blocked_reason>` of the move's terminal taxonomy, else `unclassified`), with the worker's
blocked report when it differs. The links are every GitHub pull request and Actions run URL in the
card's audit up to that move, and the merge a release recorded. Everything about the state is the
event's: the column it entered and when, and its result; the card's present column is never read, so
the same row always renders the same text.

The delivery is complete when, in this order: (1) the PO submit, idempotent by its request id, was
accepted; (2) the row is marked delivered. The row is the only delivery record, and the delivery writes
no owner event. A crash between the two repeats the submit next tick under the same request id: the
service takes it as the earlier input (a `request_conflict` on an id the service holds for the session
is taken as it), so there is no second input. A marked row is never selected again, even when the turn
that took the input fails: the failed turn may already have acted on the result, so nothing repeats it.
When it failed because every PO account is held red, the owner is told which card's result it carried
([Owner events](#owner-events-and-the-bell)).

The PO delivery is the one the wait cards use (`dispatch/po_delivery.py`). A service that does not
answer, or refuses, postpones it to the next tick (`origin-return-postponed`, degraded). A closed or
missing origin session never loses the result: the dispatcher opens one successor, through
`sprint_session` when it is the recorded session of the card's open sprint, through `create_session`
with its CLI, model and effort otherwise (`po.models.successor_choice`), under request id
`dispatcher-origin-successor-<card>-<closed session>`, recorded in `po_return.successors` (route before
the call, session after it). The successor is the card's origin line from then on: later results, and
an out-of-sprint card's execution, go to it, and a successor closed in turn gets its own. With
`po.executor: external` no successor is opened for a result: the return stays postponed with that reason
until the session is open ([The external executor](tasks.md#the-external-executor)).

**Exceptions.**

- A `wait` card delivers only through its own return addresses (above); its transitions write no
  outbox row, so its origin session never gets the outcome twice. Inside a PO turn `--wait-return` may be omitted and
  then names the origin session.
- A Done is skipped only on proof, carried by that Done's own transition, that the origin's line already
  has the result; it is decided per event.
  `task complete` records the PO session whose turn ran it (`UMMANU_PO_SESSION`, present in every PO
  turn; no flag) in the completion transition's data as `po_session`; `task handover` records it in the
  handover record's payload the same way. Neither restricts who may run the command. When the Done's
  recorded `po_session` is the origin session or one of its recorded successors (`po_return.successors`),
  the Done's row is marked `skipped`, with no input, so it is never pending again. Anything else is delivered normally,
  with its input: a completion that ran outside a PO turn (no session recorded), one by another
  session, any Done not made by `task complete`, and every Blocked. The session the dispatcher handed the
  card to (`po_return.executor`) proves nothing and is not asked.

**Out-of-sprint decision and operation cards.** Created by the PO inside a PO turn with no `--sprint`,
such a card is accepted; the dispatcher claims it and submits it to its origin line (see
[Decision and operation cards](tasks.md#decision-and-operation-cards)), under the same request ids, the same
waiting and settle rules, the handover and the owner's answer, and a turn that settles without
completing it Blocks it. Production rights have no sprint allowance to read; the PO service's rights
section says what applies ([Production rights](tasks.md#production-rights)). With no sprint and no origin it is
refused at create; a legacy one is Blocked at claim. With `po.executor: external` any of these cards waits
for the client instead, and its origin session gets no input to execute it ([The external
executor](tasks.md#the-external-executor)).

## Owner events and the bell

What needs the owner, and what the owner should know, is one board entity: the table `owner_events`
(revision `0018_owner_events`; later revisions restate its kind CHECKs), written and read only
through `ummanu.board.owner_events`. A row is
`id`, `kind`, `class`, `subject_ref` (a card, sprint or issue ref, `po-session:<id>`, or null), `text`,
`created_at`, `read_at` (null while unread) and `dedup_key` (unique).

**Kinds and classes.** The bell carries five things only: the end of a sprint, an open sprint that
stalled, a PO session that fell over to the other CLI family, a card that waits for the external
client, and a fact only the owner can move on.
The class is derived from the
kind (`owner_events.KIND_CLASS`); the database holds the kind vocabulary, the class vocabulary and that
rule as CHECKs.

| kind | class | written by, at | subject | dedup key |
| --- | --- | --- | --- | --- |
| `card_handed_to_owner` | `needs_owner` | `TaskWriter.handover` (`task handover`, inside a PO turn), in the handover transaction | the card | `card_handed_to_owner:<card>:<handover event id>` |
| `po_card_escalated` | `needs_owner` | `TaskWriter.escalate_po_card` (the dispatcher), in the escalation transaction, for an unresolved timed or failed PO episode (below) | the card | `po_card_escalated:<card>:<claim or answer event id>` |
| `po_question_waiting` | `notice` | the dispatcher tick's question step (`dispatch/po_questions.py`), below | the card | `po_question_waiting:<card>:<claim or answer event id>` |
| `steward_needs_human` | `needs_owner` | `TaskWriter.move` of a steward report card to Blocked by role `steward` whose reason carries a non-empty "Needs a human" section | the report card | `steward_needs_human:<card>:<move event id>` |
| `po_session_moved_account` | `needs_owner` | the PO service, when its runner moved a turn to the other CLI family after an auth, plan or quota refusal (`PoRunner._fall_over`) | `po-session:<id>` | `po_session_moved_account:<session>:<seq>` |
| `po_session_moved_account` | `needs_owner` | the same, when a turn ran on another account of its CLI because its own was refused or held red | `po-session:<id>` | `po_session_moved_account:<session>:<left resource>:<joined resource>:<left until>` |
| `po_session_moved_account` | `needs_owner` | the same, when a refused turn failed with every account it could use held red | `po-session:<id>` | `po_session_moved_account:no-account:<resource>@<until>,...` |
| `po_session_moved_account` | `needs_owner` | the same, when that turn's input was a delegated card's result or a wait card's outcome; the text names the card | `po-session:<id>` | `po_session_moved_account:lost-result:<session>:<seq>` |
| `po_session_moved` | `notice` | the same, for any other provider refusal (429, 5xx, reconnect exhaustion) | `po-session:<id>` | `po_session_moved:<session>:<seq>` |
| `sprint_closed` | `notice` | `SprintWriter.close`, after the close commits | the sprint | `sprint_closed:<sprint>:<close event id>` |
| `sprint_stopped` | `notice` | `SprintWriter` in the budget charge that reached the hard limit (the dispatcher's budget pass), in its transaction | the sprint | `sprint_stopped:<sprint>:<charge request id>` |
| `sprint_stalled` | `stall` | the dispatcher tick's stall step (`dispatch/sprint_stall.py`), below | the sprint | `sprint_stalled:<sprint>:<last movement time>` |
| `provider_red` | `notice` | `HeadHealth`, the resource-health writer, whenever it writes a resource `unauthenticated` (expired key or missing login): the dispatcher's probe, a provider failure of a worker's, reviewer's or observer's turn, and a PO turn's refusal; and `ummanu doctor` (not `--dry-run`) for an `unauthenticated` probe. The other non-ready verdicts are transient or covered by the cross-family fallback and write nothing | none | `provider_red:<resource>:unauthenticated:<UTC day>`, so a resource raises one per UTC day whichever writer found it |

A Blocked card, a card handed to the PO, a failed PO turn, a dead head, a sprint budget signal, an
after-merge or e2e budget outcome and a delegated card's returned result write no owner event: the
pipeline, the observer or the PO resolves them. The CHECKs still admit the kinds earlier releases wrote
for those facts (`owner_events.READ_ONLY_KINDS`: `card_waits_for_person`, `e2e_budget_spent`,
`e2e_after_merge`, `budget_signal`, `observer_dead`, `head_dead`, `po_turn_failed`,
`delegated_card_settled`), so their rows stay listed under `?all=1`; the writer refuses them.

**The writer never fails its caller.** Every advisory producer calls `owner_events.record(kind,
subject_ref, text, dedup_key, to=...)` once, at the place its fact is decided; the handover and the
escalation write through `record_required_wait` inside their card transaction instead, and its failure
rolls that transaction back. The stall and question steps write through `record_checked`, which raises
where `record` swallows, so their failure is a degraded tick outcome (below). `record` is idempotent on the dedup key (`ON
CONFLICT DO NOTHING`) and swallows and logs every failure: a store that does not answer, a board that
owes migrations (merged code runs before the upgrade applies them; refused as `schema_owed`, see
[Board schema gate](installation.md#board-schema-gate)), no board store at all. A producer's
own write never depends on it.

**Stalled sprints.** Each working tick, after the observers are reconciled, the dispatcher judges every
`open` sprint. Its last movement (`sprint_stall.is_movement`) is the latest committed event over the
sprint and its cards that is a recorded card transition of any source, target or actor (claims
included), a successful event of the worker, reviewer, observer, PO or steward role (reports, verdicts,
decisions, created cards, comments, the observer's resume, current-task and DoD writes), or an
observer wake (`is_significant_observer_event`: post-merge CI results, stale rounds, hotfix cards,
budget events). Other dispatcher comments (vitality, claim announcements, gate telemetry) are not
movement. With no movement, the sprint's creation counts. The quiet window starts at the later of
that movement and the last pipeline resume from a drain or freeze. A resume does not settle a stall
or change its key. After `STALL_THRESHOLD_SECONDS` (30 minutes), the step records `sprint_stalled` under
the dedup key
`sprint_stalled:<sprint>:<last movement time, RFC 3339 UTC>`, so repeated ticks over one stall record
one event. A live observer is no reason to stay silent. A paused dispatcher (any pause mode) and a
sprint whose observer record is paused record nothing. The text names the sprint, every card not in
Done with its state, each Blocked card, each card's current ready-skip reason, the last movement time
and the quiet minutes, and the observer record's launch state, `idle_since`, `wake_attempts` and
`wake_failures`. The production state keeps each sprint's open stall key (`sprint_stalls`); a later
movement changes the key, and the step then marks that sprint's unread `sprint_stalled` events read
(`settle_kind`), so the next stall is a new event under its own key. A sprint that leaves `open`
(closed or stopped) with a held key has its unread `sprint_stalled` events marked read the same way
before the key is dropped. The step writes through
`record_checked`, which raises where `record` would swallow: a sprint that cannot be read or an
owner-event store that does not answer becomes a `degraded` tick outcome with step `sprint-stall`
and the sprint ref, and the tick and the other sprints go on.

**Waiting questions.** With `po.executor: external`, each tick records `po_question_waiting` for every
card it reports as `po-card-waiting-client` ([The external executor](tasks.md#the-external-executor)).
The key names the event that started the wait, the claim or the recorded owner answer, so one wait is
one event. The text gives the card's kind, title, sprint when it has one, the production it touches and
whether the wait follows a recorded owner answer, never the card's body. The production state keeps each
card's open question key (`po_questions`). Every tick, a frozen one included, rereads those cards and marks
the notice read (`settle_kind`) once the card is handed to the owner, closed, superseded or out of In
progress, waits in a later episode, or has an input the PO service took. A card that cannot be read or a
store that does not answer is a `degraded` tick outcome with step `po-question` and the card ref; the
card is processed as usual and the next tick repeats the write. Nothing records the kind under `builtin`.

**Owner-turn precedence.** A current unanswered explicit handover comes first; otherwise an
unresolved timed/failed PO episode; otherwise a routine notice or no live wait. `po_card_escalated`
is `needs_owner`, with an explicit failure/deadline reason and dedup key
`po_card_escalated:<card>:<claim or answer event_id>`. The dispatcher counts 30 minutes from the
persisted board claim, including queued time, or from the recorded answer for its follow-up. It
checks current card and turn state; completed, interrupted, superseded/cancelled and handed-over
work does not become a routine timeout. Restart and retry cannot reset that clock. A replaced/ended
episode settles its escalation in the card transaction.

**Stay-unread.** A current unanswered handover or unresolved PO escalation holds its matching event.
The refusal names the unanswered handover or the escalation reason. A recorded answer, the owner's own
comment or one the PO relayed ([Handover to the owner](tasks.md#handover-to-the-owner)), ends the
handover before card completion; a refused comment under role `owner` leaves the event unread.
Per-event read is allowed for notices, stalls and unheld events; bulk
read marks notices and stalls (every class but `needs_owner`) and reports the count. A zero-notice bulk button is disabled with its reason.
Historical routine events are reclassified without changing IDs, quotations or read history.

**The web.** The header of every page shows the bell, the unread count read from the board for that
render (`?` with the reason when the board cannot count, for instance while it owes migrations); it links to the
unread view. `GET /owner-events` lists the unread events, open `needs_owner` events pinned first, then
newest first, each with its class badge (`needs the owner`, `notice`, `stalled`) and a link to its subject; `?all=1` lists every event, unread
rows highlighted. `?unread=1` from an older link, or any other value, is the unread default. A
notice's "Mark read" posts `/owner-events/{id}/read`; "Mark all notices read" posts
`/owner-events/read-all`; both return to the view they were pressed from, and bulk read displays the marked notice count, all remaining needs_owner events, the held count and the
unheld count that can be read individually (including steward escalations), or says that they could not be
counted when the store fails after the write. A board without the table lists no events, with the source `unavailable`, and
refuses the two writes (503). From a terminal: `ummanu owner-events list`
([Operations](../operations/owner-events.md#owner-events)).

## The sprint's PO session and productions

Two fields a sprint records at `sprint create` (board-store revision `0016`, columns
`sprints.po_session` and `sprints.allowed_productions`):

| field | set by | meaning |
| --- | --- | --- |
| `po_session` | `--po-session SESSION_ID`, default `$UMMANU_PO_SESSION` | the PO session that opened the sprint; `null` when neither is given (a `--role steward` create outside a PO turn) |
| `allowed_productions` | `--allow-production PROJECT_ID`, repeatable | registered projects whose production the sprint's operations may touch; empty by default |

The PO service gives every PO turn `UMMANU_PO_SESSION=<session_id>` (new turns, re-runs and
relaunches alike), so a `sprint create` inside a PO turn records its session with no flag. Beside it,
`UMMANU_PO_REQUEST=<request id>` names the request id of the input the turn answers (read from the
PO store, so a re-run names the same one; unset when the input carried none), which a card created in
the turn records ([PO delegation](#po-delegation)). A session id
that is not an existing, open PO session is refused (`validation`), and so is an `--allow-production`
that is not a project of the instance registry. Nothing is inferred: no production is allowed that was
not named, the sprint's own reserved projects included. Both checks are reads made with the ownership
checks, for a fresh request only, so a refused create writes nothing. Both fields are inputs of the
request: the recorded intent carries each only when set, so a repeat with a different value is
`validation` and an intent recorded before them replays unchanged.

`sprint show`, `sprint status`, `sprint list` and the sprint protocol documents carry `po_session` (a
session id or `null`) and `allowed_productions` (a list); a sprint opened before `0016` reads `null` and
`[]`. The observer launch document prints both, as `## PO session` and `## Allowed productions`. The
checkpoint export carries each only where set, restore writes it back, and sprint parity compares both.
Neither is changed after create except `po_session` by the PO service's resolver below (the audit kind
of that write is `po_session_set`, role `po`, actor `po-service`) and by the PO's switch below, and
`allowed_productions`, which the
PO only extends with `sprint allow-production` ([Production rights](tasks.md#production-rights), audit kind
`production_allowed`).

**The resolver.** `sprint_session(sprint_ref, request_id)` is an operation of the PO service
(`ummanu.po.client.PoServiceClient.sprint_session`, [Operations](../operations/po-head.md#the-po-service)). It
answers `{session_id, created, repeated}`:

- the recorded `po_session` exists and is open within its context budget, or has a running turn or
  pending input: that session, `created: false`, nothing written;
- it is `null`, missing from the store or closed: a fresh session, `created: true`. It takes the recorded
  session's CLI, model and effort when that row exists, else the new-session form's preselection (the
  first CLI offering a model in `po.models`, its first model). Its effort is never `default`: a recorded
  session's effort is reused unless it is `default` or no longer offered for that CLI in `po.efforts`,
  and then, as with no recorded session, it opens at the first effort offered for the chosen CLI. A CLI
  that offers no effort is refused (`validation`) and nothing is opened. Its first input is a
  seeding message naming the sprint and why the session was opened, quoting the sprint's why-document —
  the one `state/knowledge/decisions/*.md` of the live root that names the sprint ref as a whole
  word; with none or several it says so and lists the paths — and telling the head to read `NOTES.md`
  in its workspace. The sprint gets a comment (role `po`, actor `po-service`): `the PO session <old or
  none> no longer exists; opened <new> seeded with <why-doc path | no why-document found> and NOTES.md`,
  and then records the new session as its `po_session`. Closed replacements say `is closed`;
  missing replacements say `no longer exists`.

**The switch.** The PO points an open sprint at another open PO session:

```bash
python3 -P -m ummanu sprint set-po-session --ref <sprint> --role po --session <session id> --request-id <ID>
```

The session has to exist and be open, else `validation`. The write records `po_session_set` (role `po`,
the caller's actor, payload `po_session` and `previous`) and a sprint comment (role `po`, actor
`po-service`): `the PO session of <sprint> switched from <old or none> to <new> by <actor>`. A repeat of
the request id replays; the same request id with another session is `validation`; a session equal to
the recorded one answers `already_set` with nothing written; a sprint that is not open is refused
(`closed`). The switch seeds nothing: the session is already one the owner works in.

`po.context_budget_bytes` in `instance.yaml` declares the sprint session budget, default `262144`.
It must be a positive integer; malformed or unreadable configuration refuses before writes.
The metric is UTF-8 bytes of stored conversation: each native committed feed input and answer once,
including historical rows without service metadata. It is a deterministic context-budget proxy for
both CLIs, not provider-reported tokens/window usage or cumulative billing. An unreadable feed never
claims a zero measurement. Native PO session readback carries the measurement, threshold and unit.
At strictly more than the threshold, the next idle normal sprint resolution opens a successor using
the same CLI/model/explicit effort choice. Exactly at the threshold reuses the session. Running turns
and pending inputs defer the check until the next normal resolve; nothing is cancelled or moved.
Ordinary non-sprint session creation and submission do not consult this budget.

Rollover creation uses a deterministic native `po_sprint_session` request identity derived from the
sprint and predecessor. Each caller request is bound to that same successor in `po_requests` before
the seed/comment/record writes. Retry, another caller ID and service restart converge on that native
request. The guard permits intentional open-session replacement only when that exact canonical
request names the successor and the predecessor is idle. The predecessor remains open and readable;
its feed, accepted comment position, frozen queued/claimed card targets and follow-up request targets
are retained. Requests produced by released resolvers still replay their original target and cannot
replace a different open session. No closure, table, migration or owner handover is introduced.
If the predecessor is closed during a partial rollover, its canonical request still owns the queued
or committed first seed and the comment/record IDs; retry does not open another successor.

Fresh resolver seeds use durable structured sprint data: standing owner decisions with their
addressable IDs and verbatim quotation bases in owner-answer order (latest applicable answer wins),
the latest structured observer resume identified as the durable sprint summary, the existing
single why-document selection, and the predecessor's latest native PO answer when present. The head
must read the actual NOTES.md in the permanent workspace first. Missing notes, why-document,
summary and predecessor answer are explicit. Large sources are labelled excerpts with full file,
native sprint-show or predecessor-session pointers; excerpts imply no new consent. The seed is at
most 16384 bytes and below half the declared threshold. A configured budget too small to carry the
source labels and a useful bounded seed, or the complete standing decision quotations, refuses before
opening a session. Standing decisions are preserved in full; summary/document/answer excerpts share
the remaining seed budget.

Rollover's first service input freezes predecessor/successor, measured size, threshold, unit and seed
sources in the existing queue/feed metadata. Its audited sprint comment uses that frozen readback,
then the sprint session is recorded last. `/po` links the successor, whose service input visibly
explains the byte threshold and links predecessor history; full instructions remain collapsed.
The new actual session starts its own DoD5 accepted comment boundary, so its first card brings the
sprint's comments again: the newest that fit in 64 KiB or a quarter of the budget, whichever is less,
and a line that names the older ones left out. The newest comment is always there, so only a budget of
a few KiB can still be used up by the comments of each new session. Routine rollover emits no
`needs_owner` event.

The request id is bound to the sprint (`po_sprint_session` in `po_requests`, an operation the CHECK
`po_request_operation_in_vocabulary` admits since `0016`; reserved by `PoService._reserve` like every
other id). A repeat of a resolve that created a session answers the same
session (`repeated: true`) and creates nothing; one that failed after the session was claimed answered
`outcome_unknown`, and its repeat finishes the seed, comment and record, each under its own id derived
from the request id. Resolves are serialized under the service lock and read the sprint's session inside
it, so two resolves of one sprint with different ids open one session. An unknown sprint and a sprint
that is not open are refused (`validation`, nothing written).

## Standing owner decisions on a sprint

The PO records verbatim owner answers at creation with `sprint create --role po
--owner-decisions-file <JSON>`, or later with `sprint record-owner-decisions --ref sprint:<ID>
--role po --decisions-file <JSON> --request-id <request>`. Read the addressable list with
`sprint show --ref sprint:<ID>` or the sprint page's Owner decisions tab. The JSON is a list:

```json
[
  {"id":"production-1","scope":"ummanu","kind":"production","value":true,"quotation":"You may deploy ummanu."},
  {"id":"grant-1","scope":"sprint","kind":"e2e_grant","value":2,"quotation":"Two more e2e runs."},
  {"id":"stop-1","scope":"sprint","kind":"e2e_refusal","value":"no_more_e2e","quotation":"No more e2e in this sprint."},
  {"id":"consent-1","scope":"ummanu","kind":"advance_consent","value":{"action":"restart the service","max_uses":1},"quotation":"You may restart it once."}
]
```

Each entry has a nonempty quotation and immutable ID, scope, kind and value. The PO assigns an
ID to each distinct owner answer and keeps it on retries, including retries under another request
ID. Existing IDs with identical content add no authority or budget; different content is refused.
A new request ID for an already recorded entry is audited without applying it again. Repeating a
request with different content is refused. Observer, dispatcher and steward cannot record these
entries; role-masquerade admission still applies. Project scopes must be registered. Validation
of the whole list precedes any write. IDs starting `owner-comment:` belong to the genuine
owner-comment adapter and cannot be supplied to this command.

Array append order is precedence, including within a creation batch, independent of timestamps.
The last production decision for a project allows or refuses it. Every e2e grant adds its finite
runs once; the last e2e grant/refusal controls new admission. A later grant supersedes refusal;
a later refusal prevents new runs even with unused numerical budget. Previous paid runs and
charges remain. Advance consents name only an action, scope and finite maximum number of uses.
They are explicit bounds for the PO/observer, never inferred from prose, and do not authorize
automatic budget raises or production permissions. A later consent for the same action and scope
supersedes the earlier bound; count uses from the sprint's recorded operations before acting.

Writes atomically store the list with PO actor, request ID, event ID and time, and project onto
released `allowed_productions` and e2e budget interfaces. Revision 0027 adds an empty array;
it fabricates no quotation from permissions, counters, charges or old audit events. Normalized
checkpoint/export restores the entries and their attribution, budget, counters and charges.

Compatibility has real callers: `sprint allow-production` is used by released PO instructions
and the production-rights input; it retains existing allowances but cannot override an explicit
quoted refusal. Released dispatcher budget cards and PO inputs use `sprint e2e-budget
--authorized-by <owner-comment event>`. That authenticated adapter keeps its audited raise event
and appends the same kind of grant record, using the actual owner-comment body as quotation.
Previously applied owner comments remain spent, proved by released `e2e_budget_raised` events.
No historical event is converted into invented consent. Card-cap grants outside sprints retain
their existing genuine owner-comment path. Released `task complete` budget decisions are consumed
by the two dispatcher budget-recheck functions for their existing generation waits. Completion
prose is not converted into a quoted sprint-wide refusal; record that answer through the new list.

A covered e2e refusal creates no budget decision card, joins none, and asks nobody again.
Before merge it uses Blocked with decision ID and quotation; its persisted `e2e.budget_decline`
names that exact transition request. The generic person-wait hook suppresses the resulting
needs_owner event and read-side human wait. Every different transition clears the marker.
After merge it uses the existing declined mark and comment, which emit no owner notification.
Paid runs settle before admission is reconsidered. Pending waits and later arriving cards both
consult the same standing answer. Without a standing answer the released PO budget-card route
remains; it grants no runs automatically.


### Observer PO channel

Observer-to-PO questions use decision/operation cards. Sprint comments carry notes and evidence,
not requests. `board/po_channel.py:requests_po` is the admission rule shared by comment and resume
writes. It examines active sentence starts: `[observer:request]`; English `ask/request/need/await
PO`, `wait/waiting for/on PO`, requests for a decision/action/answer/approval from PO, and direct
`PO, ...`, `PO <verb>` or `PO to/must/needs to/please <verb>`; Russian `прошу/просим/попросить/запросить ПО`,
`ждём/жду/ожидаем/ожидаю/ожидать/ждать/дождаться решения/действия/ответа/согласования ПО`,
`нужно/нужен/нужна/требуется решение/действие/ответ/согласование ПО`, `нужно, чтобы ПО <verb>`,
and `ПО, ...`, `ПО <verb>` or `ПО должен/нужно/прошу <verb>`. Optional `please`, `we`, `нам`, list bullets and
`next [safe step]:` / `следующий [безопасный] шаг:` prefixes do not hide the request.
Sentence boundaries are line breaks and `. ! ? ;`. Block quotations, fenced code and inline
backtick/double-quote/guillemet quotations are evidence; negated sentences and future implementation
mentions do not start the request grammar. This bounded grammar is not a classifier of every PO
mention. Other request wording must use the explicit marker or typed wait representation.
Request context establishes the role before any ambiguity restriction:

- A request object before the role (`decision/answer/action/approval from/by/of
  [the] PO`, or `решение/решения/ответ/ответа/действие/действия/согласование/согласования
  [от] ПО`) names the addressee. Complements after PO do not change that, including
  `Need a decision from PO on the route` and `Ждём ответа ПО на вопрос`.
- `ask/request/need/await/wait/waiting for/on [a/an/the] PO to/must/need/needs to/please
  <word>` and direct `PO to/must/need/needs to/please <word>` establish the actor.
  Action words are unrestricted within these explicit frames: `Ask PO to pick the
  route` and `PO must improve telemetry next` are requests. `Ask PO for [a/an/the]
  decision/answer/action/approval` is also a request, with the object boundary below.
- Russian actor frames `ПО должен/должна/нужно/прошу <word>` and `нужно/требуется,
  чтобы ПО <word>` likewise need no action-word vocabulary. After a request/wait
  prefix, an infinitive ending in `ть/ти/чь` or a supported direct verb establishes
  the actor, e.g. `Прошу ПО перепроверить ограничения`. Cyrillic `ПО` is uppercase
  and case-sensitive; lowercase `по` is always a preposition.
- Ambiguous objects after the role, including possessive `PO's`, must end the
  sentence, precede address punctuation, or start a complement with English
  `for/on/about/from/by/of/to/regarding` or Russian `по/на/о/об/для/от`.
  A following bare noun is a component phrase, not a bounded request object.
  Thus `Need PO answer delivery fix`, `Need PO approval flow rework` and
  `Wait for PO decision card ummanu-80 to merge` are ordinary notes. Bare direct
  English `PO answer/review` requires end/address or a complement introduced by
  `the/a/an/this/that/for/on/about`; `PO review fix ummanu-80 is in CI` and
  `PO answer delivery is fixed` remain notes.
- Bare direct English verbs `decide/choose/assign/approve/act/resolve/confirm`
  and Russian `выбрать/выбери/выберите/выбрал`, `назначить/назначь/назначьте/назначил`,
  `решить/реши/решите/решил`, `ответить/ответь/ответьте/ответил`,
  `согласовать/согласуй/согласуйте/согласовал`,
  `подтвердить/подтверди/подтвердите/подтвердил` are supported request forms.
- An otherwise bare role after a request/wait prefix must end the sentence or
  precede address punctuation. Hyphenated/word-attached role tokens are modifiers.
  Unlisted component nouns, plurals and translations require no denylist:
  `Need PO context rollover`, `Wait for PO turns to drain`, `Need PO telemetry repair`
  and `Ждём ПО телеметрию` remain code-card notes without `po_request`.

`The PO must decide`, `Awaiting PO decision` and `Let the PO decide` are outside this
finite grammar: use `[observer:request]` or a typed `po_request` for these wordings.

A future PO wait resume retains the six required prose fields and adds
`"po_request":{"card":"ummanu-N","action":"the missing decision/action"}`. That card must be a ref
the resume's `current_task` names (it may name several) or one of the sprint's current cards. The board row is locked and read inside the resume write transaction: the
card must be a live, nonsuperseded decision/operation in this sprint, Ready or In progress. A bare
recognized PO wait in `next_safe_step` or `selected_step` is refused even if prose contains a ref.
A typed request is validated even when prose uses different wording. No comment, resume or successful
request/delivery acknowledgement commits on refusal. A denial audit uses a separate request/content
key, so a corrected retry can use the original request ID and exact delivery pair. Duplicate successful
resumes retain normal idempotency. Released six-field resumes remain readable and restore verbatim;
no historical prose is retroactively reinterpreted. PO comments and genuine owner answers keep their
existing channels and launch/role identity checks still precede observer admission.

### Standalone pipeline PO execution

Uncovered e2e questions use their existing budget-generation, spent-batch or run identity. A supported
open source sprint routes to its PO session; otherwise a genuine PO origin routes to its session or
successor. With neither, a dispatcher e2e decision/operation has an explicit `po_execution` extension:
immutable `{request,purpose,sources}` plus native service resolution `initial`, `executor`, `successors`.
The supported purposes are `e2e_budget` and `e2e_disposition`, admitted only for the corresponding
dispatcher create ID and real project code sources. Ordinary out-of-sprint headless admission does
not change. This assignment is not `po_origin` and creates no origin-return outbox obligation.

With `po.executor: external` the card waits for the client and its assignment opens no session ([The
external executor](tasks.md#the-external-executor)). Otherwise the assignment opens a dedicated service
session with installed default CLI/model and explicit effort, under `<create request>-po-session`. Choice
is frozen before the native create; the session is recorded before submission. Closed/missing sessions use
native successor resolution under `<create request>-po-successor-<closed session>`. Monotone card writes
preserve committed sessions and successors against stale ticks. `/po` lists cards assigned to the
executor, and task readback exposes the assignment. Claim/submission IDs, restart reconstruction, completed-without-response Blocked,
new handovers, answer delivery, degraded reads and the persisted 30-minute/failed-execution escalation
all use `dispatch/po_cards.py:_episode_outcome`. No second attention lifecycle is introduced.

Spent pre-merge caps and after-merge batches wait on one PO decision without spending more. Later
covered cards join it. A red unowned hotfix stays Blocked and a per-run PO operation owns its route
assignment; released 0024 Blocked hotfixes recover via their real create ID and carrier run. Refused or
unidentified dispatches, ambiguous identity, wrong SHA and unreachable result evidence have per-run PO
operations and no automatic paid retry. Still-pending 0024 uncertain outcomes recover through their
actual carrier/run with a new linkage comment; their original notice/comment audit remains intact.
Planned cancellation/deadline and cancelled/timed_out/skipped
workflow conclusions safely requeue through normal budget admission; cleanup and transient machine
reads retry without questions. Adapter removal declines pending work under that explicit configuration.
Standing refusal is applied before questions or paid retries, and already paid runs retain their history.
A decision completed without a genuine grant declines further runs. Sprint quotations are the native
monetary path; released genuine owner-comment grants remain consumed by the existing authorization
writer. Assignment and an uncovered question grant no money. Only the PO explicitly hands over a new
uncovered owner question. Actual steward escalation, failed PO execution and its deadline remain valid.

### Native after-merge PO dispositions

Every uncertain run and unowned red-hotfix return route has one operation under
`dispatcher-e2e-am-disposition-<dispatch id>`. Its create audit, actual carrier run and
covered merge identities bind its result. All producers and released 0024 recovery use
`TaskWriter.reconcile_after_merge_disposition` and `board/e2e_disposition.py`, including
committed-but-not-linked creates, closing-run recovery and drained project queues.

Native `task complete --kind operation --body-file ...` preserves an optional
`## E2E disposition` section containing a plain JSON object. Required fields are
`operation` (this operation ref), `carrier`, `run` (actual dispatch id), `covered`
(the exact ordered `{ref,merge_sha}` objects in the operation), `action` and nonempty
`evidence` (investigation and verification). Actions:

- `retry`: additionally requires `prior_effect` equal to `not_started` or `finished`.
  The PO attests investigation resolved the uncertain prior effect. It re-admits
  pending work through the current adapter/target, standing decisions and ordinary
  all-or-none budget/cap admission. This record grants no money or production rights.
- `decline`: settles the run's obligation, retaining its operation/evidence and paid
  records; the completed operation is no longer an active wait.
- `follow_up`: additionally requires `holder`, a separate actual planned code/infra/
  research/decision/operation card in an open supported sprint or from a genuine PO
  turn, in this project. Dependents wait on that live card. Its Done settles the
  original disposition; missing, superseded or unrouted work becomes neutral.
  Native Done retention does not invalidate a completed operation/follow-up.

Only the native atomic PO In progress -> Done completion with the matching rendered
record and an actual session in the supported execution route is consumed. Extra
fields, copied identities, empty investigation, unresolved prior effects, bare Done
and free prose never authorize retry. Invalid/incomplete completion produces a durable
neutral reason with no closed-card holder; the historical completion remains on the operation.
The PO repairs it by native
`task move --ref <operation> --to ready --role po --reason-file <reason-file>`.
For a card in a reserved open sprint, this existing move authority requires
`--sprint-override --sprint-override-reason-file <reason-file>`; it changes this card,
not the sprint contract. The dispatcher claims the reopened Ready operation, and a new
actual native PO turn supplies the corrected bound completion with a new completion
request ID. Replaying the old Done ID repeats the old record and cannot correct it.
Reuse the supported session or its native successor, not fabricated origin provenance.
Ready/In progress again restores the operation as the live holder; corrected completion
then reaches the same consumer. Old charges, run evidence and both completion events
remain historical. Nothing spends again until current ordinary admission succeeds.

Reconciliation takes sorted operation/carrier/source/hotfix/follow-up row locks
in its SQL transaction, then rereads run identity, committed create,
completion, supersession and current covered marks, preserving newer merge/run/holder state. Receipt and marks commit in
one transaction before queue projection saves and publication. `disposition_result`
on the existing e2e run holds the receipt; `after_merge.holder` distinguishes a live
obligation from the historical `decision` link. Omitted/null holder reads the released
decision-as-holder format; empty holder means no live wait. The existing extension bag
and normalized exports carry both fields without a new table/column or reinterpretation
of released records. Terminal receipts apply once. Pending marks rebuild deleted queues
and current ancestry chooses the target; neither restart nor a lost queue save repeats
completion, enqueue, charge or dispatch. Per-item degraded reads leave durable evidence
intact and do not starve other carriers. Production/live validation remains DoD9.
Before creating or recovering an operation, the writer applies the same
`board/e2e_disposition.py` source/pending/`owns_mark` rule under those locks.
Retention closure alone never ends an unresolved paid, pending or budget-wait
obligation. Actual supersession, current merge/run/holder replacement, decline or
native terminal disposition does. Missing/unreadable evidence degrades rather than
pretending the question was answered. The existing complete board snapshot read
includes retained sources/carriers; released0024 hotfix create audit also discovers
its actual carrier. No retention exemption or new recovery index is needed.

An actual open, unowned Blocked hotfix is an independent return-route obligation:
its committed dispatcher create must bind this run/hotfix. Even all-newer source
marks leave that question needing its one PO operation. Historical red runs with
neither current sources nor unresolved hotfix create no operation or fresh hotfix.
Creation and run linkage commit before queue projection, preserving released
committed-create-before-link recovery by the same stable request ID.

For this unowned hotfix, a native `follow_up` names supported planned work, and
native `decline` records the terminal route disposition; `retry` alone cannot answer
its route question. The consumer atomically copies its bound receipt to the actual
hotfix's `e2e.hotfix_route` (`carrier`, `run`, `result`) and maintains its native
`blocked_by` dependency, with a dispatcher audit/comment naming the outcome.
The public e2e view shows that receipt and the single live route holder. Terminal
or neutral receipts have no Done-holder wait. Only settled receipts suppress the
otherwise generic Blocked-to-observer wait for this answered route; a neutral
receipt keeps "Blocked work returns to the sprint observer". Live waiting/follow-up
holders and explicit owner handover/escalation retain their precedence. The code card
remains Blocked for its historical code state; no dispatcher impersonates PO or
fabricates a code completion. Follow-up Done clears its dependency and settles
both receipts, including retained Done follow-up. Receipt/marks/hotfix publication
fail together, and repeated ticks/native completion/restarts do not ask or spend
again. Bare/malformed completion remains neutral with PO repair of the same operation.
Superseded pending work cannot be revived by a retained or deleted-queue projection.
