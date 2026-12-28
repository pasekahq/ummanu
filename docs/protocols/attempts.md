# Attempt and review round protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Rejected SHAs and gate infrastructure reruns

A red review or a substantive red gate rejects its candidate SHA for the card in every attempt. The
dispatcher move that acts on the rejection (the rework, Assessment or Blocked transition) carries
`rejected_candidate` in its audit data: the SHA, its tree when an admitted `report:done` named it, the
source (`review` or `gate`) and, for a review, the verdict event id. A gate rejection's event is that
move. Events without the key reject nothing.

A `done` report on a rejected SHA does not move to CI, including the first report of a new
attempt after Blocked: the first sends the worker back to rework in the same workspace (a new commit is
required) with a comment naming the rejecting verdict or gate event. If the comment fails, the same
report can be retried without using up that rework round. A second consecutive `done` on a rejected
SHA in that attempt moves the card to Blocked. An accepted new candidate resets the count.

A card that reaches CI or Review on a rejected SHA by any other path (a kept record whose gate was
green, an adopted lost record, a gate or review stage resumed from Blocked) is Blocked before the
gate runs or a review launches, so it is never gated or reviewed again.
A gate that never reached CI (`publication`) judged no code: its SHA is refused only within the attempt.
If the code deliberately does not change for a substantive rejection (e.g. the defect is in a test or
the gate), the worker reports `--kind blocked` with the analysis.

Exception: a red GitHub gate classified from its failed job and step as an enumerated infrastructure
failure — action-download HTTP 5xx, unavailable image registry or Buildx registry setup, or an
unavailable runner during `Set up job`. Classification reads only the `gh run view --log-failed`
fragment: action download needs its runner notice adjacent to a failed-download 5xx entry; registry
failures need a container/Buildx step and either a named registry outage or a Docker daemon HTTP 5xx;
runner failures need a runner-service diagnostic. The closing step of the aggregate `test` job only
repeats other jobs' results: its red is infrastructure only when every other failed job of the run has a
log that classifies so, and a failed or cancelled job without one keeps it substantive. A setup-step name, card comment or manual flag never
classifies; a pytest assertion mentioning a registry or 503, or a broken workflow setup, stays
substantive. The SHA stays in its CI, Review or Assessment stage for an automatic retry with no worker round, no `gate-red`
transition and no `red_ci` budget event: the gate asks GitHub to rerun the failed run and treats the
rollup as pending until that run reaches a new terminal state. Reruns are SHA-scoped and bounded by
`UMMANU_GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS` (default 2); the rerun request uses the
`UMMANU_GATE_TRANSPORT_MAX_ATTEMPTS` ceiling. An exhausted ceiling, or a run GitHub cannot rerun,
moves the card to Blocked with the infrastructure class and count or unavailable-rerun cause. This
applies to the pre-review and pre-merge gates and the release re-check; the pending-stall ceiling
covers a rerun that never completes.

A local gate (`validation.ci: local`) runs its command under the project's
`validation.timeout_seconds` (default 900); other host commands keep the host's own bound. A timeout
on a candidate whose tree equals the tree of the round's admitted worker broad receipt is the
infrastructure class `local-gate-timeout`: the SHA stays in its stage with no worker round and no
budget event, and the gate runs again on a later tick, bounded per SHA by the same
`UMMANU_GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS`. The exhausted ceiling moves the card to Blocked with
`blocked_reason: infrastructure`, which the sprint budget does not charge. A timeout without that
evidence Blocks at once as a charged gate failure. This applies to the pre-review and pre-merge gates
and the release re-check.

At most one heavy local check runs per installation: a local gate run, or a full `ummanu check broad`
of a registered project, holds an exclusive `flock` on `<data_dir>/dispatcher/heavy-check.lock` while
its command runs, and the kernel releases it with the holder's process. A local gate that finds the
slot held is pending (`local-gate-deferred`), not red: the tick outcome names the holder and the card
gets one comment per SHA and stage. The wait does not count against `timeout_seconds`; the
pending-stall ceiling bounds it. `ummanu check broad` waits for the slot and names the holder on
stderr. A check nested inside the holder (a gate command that runs `ummanu check broad`) runs without
waiting.

A recovered stale worker result bearing that infrastructure class is accepted once into the same
bounded gate path; a further report of the unchanged SHA is Blocked, naming the class and prior retry.

The gate classes (`substantive` vs infrastructure) and the bring-up classes (`task` vs
`infrastructure`, [below](dispatcher.md#bring-up-outcomes)) are separate axes: a host failure is not a verdict about
the card in either.

The audit trail is always written to the board store. A command's data directory is `--data-dir`, else
`UMMANU_DATA_DIR`, else `data_dir` from instance config. A relative `data_dir` resolves against the
instance file. An unresolvable data directory is a usage error. The `data`, `backup` and `memory`
commands skip `UMMANU_DATA_DIR` on purpose: they write the data plane of the installation `--instance`
names, and every role head inherits the variable pointing at the live one.

## Repeated blockers and the no-observer ceiling

A RED verdict carries exactly one line `Open blockers: BLOCKER-a, BLOCKER-b`, with at least one
stable ID listing every blocker still open after the round, new and retained. Closed and
observer-rejected IDs are excluded. Verdict intake refuses a RED without this line; GREEN is
unchanged. A repeat is an ID in both the current RED's line and the immediately previous verdict's
line, only when that verdict is also RED. A GREEN or a previous RED without the line breaks the
comparison; historical prose does not supply an open set.

A repeated blocker on a card with no observer moves it to Blocked instead of opening another worker
round. The reason names the repeated IDs and says the PO that cut the card decides between its goal
and its wording. Only the terminals stop; the workspace and branch are kept. With an observer the
card parks in Assessment as usual, with the repeated IDs added to its move reason.

`task decide --kind rework` refuses a body that omits any repeated open ID, listing the missing IDs
in a validation error before recording a decision. A repeated blocker needs a changed approach:
narrow or reject the requirement, defer with an issue, give a structural contract, or reslice.
Accept, reslice and rework without a repeat are unaffected; intake checks ID coverage, not substance.

A first RED stays a local rework. After a repeated blocker or a second RED of one invariant family,
the observer gives a finite structural-rework contract or reslices or defers. The contract names the
producer, the states the current reader accepts, the consumers, the existing trust boundary and
explicit exclusions. It covers only values the current producer emits, states the current reader
accepts and existing security or compatibility promises; it names the single invariant enforcement
point, its order and recovery precedence. If that boundary is not finite, or needs a new product
decision or a wider trust model, reslice, defer with an issue, or cut a PO decision card.

The worker repairs inside the named boundary with no domain expansion. An unbounded structural
decision, or evidence that a requirement cannot be done as written, goes into
`report:blocked --classification wrong_task_definition`, naming the conflict and the decision needed
from the observer, or on a card with no sprint from the PO that cut it. Re-review audits the named
boundary and prior IDs without re-reviewing unrelated unchanged diff. A new finding outside that
boundary blocks only under [the blocking boundary](#code-style-in-the-worker-and-review-packets).

A card with no observer (no sprint, a sprint declaring `none`, a closed sprint, or an unreadable sprint
board) is bounded by a ceiling on substantive red reviews. The count is the card's own `review:red`
comments (a retried verdict write dedupes on its request id). Red mechanical gates and red CI rollups
leave no verdict marker and are not counted. The third red review moves the card to Blocked with a
reason naming the ceiling instead of opening another round; only the terminals stop, and workspace and
branch stay as the round left them. The ceiling does not apply to a card that parks for a decision. A
dead head is handled by the wait watchdog's per-kind respawn ceiling, observed or not.

## Routing telemetry per attempt

A card keeps no routing history (the resolved review head is cleared on leaving Validate or Review; the routing
block is reset on a return to Ready). Who worked and reviewed attempt N lives only in the append-only
journal as `kind: "routing"` events, written by the dispatcher through the normal pending/commit path
with no backend mutation, idempotent by request id.

An attempt (round) is one worker launch plus the review it earned. A claim opens attempt 1; each bounce
back to rework (red verdict, red gate) opens the next. Respawn, resume after a pause and restart after a
rejected SHA stay inside their attempt. A return to Ready followed by a new claim adds an attempt; the
number comes from the journal, so it survives a lost record and a restore. Both an operator retry of a
blocked card and a preempt or requeue of a live card count as a return to Ready: the dispatcher issues a
new attempt id then (so the next claim is not answered by the old committed claim) and stops the previous
attempt's heads. A previous head whose stop is unconfirmed makes the claim the claim-skip
`old-head-stop-unconfirmed`, naming that run and the refusal; the card stays in Ready.

```json
{"kind": "routing", "ref": "PROJECT-N", "payload": {
  "attempt": 2, "attempt_id": "...", "phase": "verdict", "outcome": "red",
  "heads": [{"role": "worker", "head": "codex-terra-high", "head_source": "card",
             "adapter": "codex", "model": "gpt-5.6-terra", "model_source": "profile",
             "effort": "high", "codex_mode": "tui",
             "resource": "openai-sub", "account": "openai-subscription",
             "session_id": "0198b0b0-...", "session_id_reason": "",
             "prompt_path": "/workspaces/PROJECT-N/TASK.md",
             "prompt_version": "sha256:..."}]}}
```

`phase` is `worker` (worker launch), `review` (reviewer launch) or `verdict` (the attempt's outcome,
carrying both heads). A verdict `outcome` is `green` or `red` from the reviewer; a mechanical-gate bounce
closes the attempt with its own value (`gate_red`, `merge-gate_red`, `review-freeze_red`, `e2e-gate_red`).
If the reviewer returned green and the merge gate then bounced, both events stay.

Head choice is made at claim time, with no substitution at launch, except when a head's first turn
ends on a provider error ([provider failure](delivery.md#provider-failure-of-a-heads-turn)): the role is then
relaunched on its chain and the new head is journalled as that attempt's active head. It reads the card
override or `role_defaults`, then resource health. A preferred head whose resource is red or spent is replaced
by the first launchable head along the registry's fallback chain for it (breadth-first, cycles read
once); a chain entry the registry no longer describes is dropped. `head_source` records where the id
came from: `card`, `role_default`, `fallback`, or `record` (pinned in the dispatcher record at an
earlier claim).

Two answers end the walk without a claim, leaving the card in Ready with the reason (dead resource and
probe verdict) on the tick: nothing launchable in the chain, or a transfer that would give worker and
reviewer the same head (a registry that itself points both roles at one head is claimed normally). Both
are claim-skips about one card: the Ready pass records it and considers the next card. Every claim-skip
kind is in one set the pass reads; a skip missing from that set ends the pass.

A failover head writes `resolved_worker_head` / `resolved_review_head` onto the card, adds one comment
naming the head, the replaced preference and the resource verdict, reports both in the tick, and the
reviewer's document names the head that wrote the branch when it differs from the card's.

A dispatcher that lost its record takes the head pair from the card's resolved fields when adopting.
If the claimed head has left the registry, nothing is launched: the card moves to Blocked with that
reason, the dispatcher record is dropped, and nothing is appended to the journal.

Each head carries its full launch configuration, snapshotted at bring-up and written to the journal as
is; the registry is re-read only for an adopted card launched in a previous dispatcher life.
`model_source` says where the model came from; `model` is empty only under `cli_default` (the CLI
picks), and the launch record rejects an empty model under any other source. The snapshot reads the
role launch environment (after the role-environment wrapper drops `runtime.env` variables outside the
role allowlist), not the dispatcher's own.

Each launch record carries the provider's durable `session_id` (Codex rollout or Claude jsonl
session); if unavailable at bring-up it is `null` with `session_id_reason`. `prompt_path` names the task
document delivered, and `prompt_version` is its `sha256:` content address at that bring-up.

Every launch inside an attempt writes its own event (respawn, restart after a pause, rework). The
request id includes a digest of the launch configuration and its run id, so retrying the record of one
launch commits once; every new launch adds an event and replaces the attempt's active head. The verdict
carries the head that earned it.

Reader: `ummanu.routing_journal.attempts(events, ref)` returns a finished card's attempts with heads
and outcome. These events travel in the recovery checkpoint with the rest of the event log.

## Head changes

A worker or reviewer head of a card that the dispatcher stopped is one journal-only
`kind: "head_changed"` record on that card, written through the normal pending/commit path. It is an
event of the card's history, not a card state: it moves nothing on the board, charges no budget and
wakes nobody. Each producer writes after the stop was confirmed; a refused or unconfirmed stop writes
nothing. `cause` names the producer:

- `stall`: the wait watchdog's confirmed stall (or its silence ceiling) respawned the head, or
  escalated the next stall to Blocked;
- `head_exit`: the watchdog saw the head's run end (`Dead`) and respawned the head, or escalated;
- `provider_failover`: a turn ended on a provider error and the role moved along its fallback chain,
  or the chain had nothing launchable and the card was Blocked;
- `operator_stop`: a pipeline freeze stopped the head; the reason is
  `pipeline freeze by <actor>: <reason>`.

```json
{"kind": "head_changed", "ref": "PROJECT-N", "occurred_at": "...", "payload": {
  "role": "worker", "change": "replaced", "cause": "stall",
  "reason": "no terminal output for 1900s",
  "before": {"run_id": "...", "profile": "codex-terra-high", "adapter": "codex",
             "model": "gpt-5.6-terra", "effort": "high"},
  "after": {"run_id": "...", "profile": "codex-terra-high", "adapter": "codex",
            "model": "gpt-5.6-terra", "effort": "high"},
  "requested": ""}}
```

`before` is the stopped `HeadRun`, which must be this card's own (a `card` `TaskRef` naming the card
and the worker or reviewer role), so observer, PO and standing heads never appear here; a run that had
already ended before the operation is not attributed to it. `after` is the successor actually launched
and recorded (`change: "replaced"`), or `null` (`change: "stopped"`) when the role was left without one.
A same-profile respawn differs in `run_id`. `requested` is the profile a failover walked its chain from,
which differs from `before.profile` when the stopped head was itself a fallback. The time of the change
is the record's `occurred_at`.

A respawn or failover owes its change on the dispatcher record (`head_changes_owed`, per role) from the
confirmed stop, with the original `before`, cause, reason, `requested` and request id. The role's next
launched run completes it as `replaced` when its routing is recorded: in the same tick, after a reviewer
infrastructure retry, or when a pending launch is adopted. A terminal effect of the round completes it
as `stopped`. Until one of these happens nothing is written. A freeze and the escalation of a second
stall write `stopped` at once.

The request id is the stopped run's (`dispatcher-<attempt>-head-change-<ref>-<role>-<run_id>`): a replay
commits nothing new and never rewrites recorded facts, and the next run's stop is a record of its own.
Stops from before these records existed are not reconstructed.

Readers: `task show` carries `head_changes`, oldest first, each with `at`, `request_id` and the payload.
The card page's Timeline draws each change between the transitions in time order: role, stopped or
replaced, cause, profile before -> after, run ids and reason. Raw events and their cursors are
unchanged.

## Outcome lineage

Worker and reviewer launches create a durable round handoff. The dispatcher adds the exact report,
verdict and decision event identities as it consumes each source. The terminal transition reads
that handoff to freeze the specification revision, sources, taxonomy and usage identities into
its durable `attempt_outcome_owed` record. Recovery publishes only that record; it never reopens
a card or infers a link from a request id, comment, timestamp or journal order.

When a worker report is accepted, the dispatcher persists the typed terminal path
(`outcome_terminal_path`) before looking up that report's event. Validate, gate, reviewer launch,
reviewer wait and post-gate terminal all read that path. A missing report handoff stays a named
incomplete lineage obligation; it cannot become a path claiming no report was consumed.
The resulting record follows [Attempt outcome ledger v1](#attempt-outcome-ledger-v1).

## Attempt outcome ledger v1

`attempt.outcome` (written as version 2; version 1 stays readable) is append-only observational telemetry,
written by the dispatcher lifecycle owner only after its terminal effect is confirmed. No card move, merge,
retry, admission, gate, observer decision or recovery decision reads it.

Dispatcher terminal effects cross one forward-only typed taxonomy before observational fields are
written. Disposition axis: `accept|rework|reslice|blocked|drop|operator_stop`; blocked-reason axis:
`implementation|review|task_contract|gate|provider|infrastructure|operator|other`. The transition keeps
the taxonomy's `source_evidence` beside its normalized reason (a worker `wrong_task_definition` report
maps to `task_contract` with that source token; `external_fact` stays source evidence under `other`).
Invalid forward values are rejected at that boundary. Events with no taxonomy read as explicit
`legacy`/`other` evidence, with no rewrite, backfill or inference from request ids, prose, timestamps or
live state.

The normalizer accepts the terminal cause once and persists a forward record with disposition, normalized
reason, source evidence and budget class. That immutable record travels with the lifecycle effect, supplies
its post-effect `attempt.outcome` obligation, and is the only forward input to budget reconciliation.
Recovery reads the committed record's own disposition (an assessment `reslice` to Blocked stays `reslice`
while its `blocked` budget class still charges). A block whose normalized reason is `infrastructure` is
uncharged `infrastructure_blocked`: a head bring-up failure of the `infrastructure` class, but also
exhausted local gate timeout reruns, a repeated infrastructure-classified done report, a refused headless
recovery (except `round_already_answered`, which is `operator` and charged) or an e2e run that ended on
infrastructure. Every other normalized block charges `blocked`. An event with no taxonomy keeps its durable
action-token budget class. These consumers cannot gate, reorder, retry or undo the lifecycle effect; a
malformed record yields the non-gating `terminal-taxonomy-invalid` budget diagnostic and later budget events
continue.

Natural key: exactly `(card_ref, attempt_id, report_generation)`; `attempt` is the observed ordinal and not
part of the key. The Card subject supplies `card_ref`; `data` carries `version: 2`, `lineage_required`
(which lineage facts the outcome must carry: the specification revision and each source event; absent in
version 1), non-empty `attempt_id`, positive `attempt` and `report_generation`, nullable `sprint_ref` and
`specification_revision`, `terminal_state` (`done`, `blocked`, or `in_progress` for a rework), `verdict`
(`green|red|blocked|missing|legacy`), `disposition` and nullable `blocked_reason` (present exactly when
disposition is `blocked`).

`source_event_ids` always contains nullable `report`, `verdict`, `decision`, `effect`, `worker_usage`
and `review_usage`. `usage_completeness` always contains `worker` and `review`, each
`collected|degraded|missing|legacy`; collected or degraded usage has its usage-event ref, missing and
legacy have none. An unknown report/verdict/decision reference stays null and is never inferred.
`null`, `missing` (no forward occurrence), `degraded` (occurrence without usable measurement) and
`legacy` (predates the contract) are distinct; a null field is not zero. Historical events are not
rewritten or backfilled.

An exact replay returns the staged or committed occurrence. A different payload for the same natural
key raises `AnalyticsOutcomeConflict`. A crash after stage reuses the pending event; a crash before stage
remains owed on the confirmed terminal lifecycle event, whose immutable obligation carries round
identity and disposition, and the lifecycle owner reconstructs the occurrence from that event and other
typed journal occurrences only. Unreadable, conflicting, staging or append failures are degraded
analytics diagnostics and leave the lifecycle effect and teardown unchanged. Unknown versions, fields
and enums are rejected by the typed board-event reader.

Only a dispatcher-owned transition that closes a started round with durable round context carries an
obligation; waiting, reviewer-launch and pre-claim refusal/retry paths do not. A lost claimed record
that cannot be adopted still commits its Blocked effect but produces no outcome. Operator stop/drop
produces an outcome only where the stopping lifecycle record carries a durable attempt id, round and
generation.

## Offline analytics projection v1

`ummanu.board.analytics.project_analytics_checkpoint(directory)` is the offline reader for one
copied `state/board` checkpoint. It first calls `verify_analytics_checkpoint(directory)`, and only then
parses the logical `cards.ndjson`, `sprints.ndjson` and `events.ndjson`, read through the checkpoint
reader in either layout ([Recovery](../RECOVERY.md#board-checkpoint-layout)). `export.json` is verified only as a count
summary. The reader has no live board, dispatcher, provider session, comment, transcript or lifecycle
dependency and never mutates a checkpoint. `cards.ndjson` and `sprints.ndjson` are membership sources
for typed event subjects; repeated references and rows without a usable reference create no analytics
identity and do not invalidate unrelated evidence.

The versioned result has `checkpoint_id`, `rows`, `incomplete` and `incomplete_reasons`; `ndjson()` emits
one deterministic object per row. Each row is keyed by `card_ref`, `attempt_id` and `report_generation` and
carries the outcome's round fields, terminal taxonomy, `source_event_ids`, `usage_completeness`,
`lineage_completeness`, and nullable `worker_usage` and `review_usage` objects (usage event id, typed phase
identity, collection outcome and all three nullable token accounts; never synthesized or zeroed).

The only usage join is a non-null `source_event_ids.worker_usage` or `.review_usage`. The referred
event must be a typed `attempt.usage` on the same Card with the same attempt id, attempt and report
generation; worker requires role/phase `worker`/`worker`, review requires `reviewer`/`review`.
`collected` requires a collected occurrence; `degraded` a typed non-collected one. No order, timestamp,
request id, prose, marker, provider state or live Card field participates in a join.

The projection fails closed with `AnalyticsProjectionError` codes `analytics_malformed_row`,
`analytics_read_failed`, `analytics_invalid_typed_event`, `analytics_conflicting_event_identity`,
`analytics_conflicting_request_ownership`, `analytics_conflicting_outcome_natural_key`,
`analytics_dangling_card_ref`, `analytics_dangling_sprint_ref`, `analytics_dangling_source_event_ref`,
`analytics_incompatible_source_event_ref`, `analytics_incompatible_lineage_specification`,
`analytics_incompatible_lineage_effect` and `analytics_incompatible_usage_join`, each naming its file and
record number. An exact replay of the same typed event and request is one occurrence. A cut with no
outcome reports no rows and `no_attempt_outcome_v1`; legacy outcome or usage evidence sets explicit
incompleteness. The checkpoint seal is in [Recovery](../RECOVERY.md#analytics-checkpoint-seal-v2).

## What a finished phase cost

Every completed worker phase and review phase leaves one `attempt.usage` event on the card: a typed
board protocol event (`kind: "attempt.usage"`, Card subject) with no backend mutation, written through
the append-only audit and carried by board/audit export. There is no backfill; a card without a usage
record is not a zero.

**When.** On the acceptance path, only for an accepted terminal outcome: a `report:done`, `report:blocked`
or `report:partial` the dispatcher accepts, and a `review:green` or `review:red` it acts on. A done report
bounced at an already-rejected checkout writes nothing. The write happens while the completed run and its
provider session are still on the record (a retained worker before its freeze; a reviewer after its head is
confirmed stopped).

**Fields.** Card ref and subject, numeric attempt and attempt id, the report generation closed, role
(`worker`/`reviewer`) and phase (`worker`/`review`), head id, adapter, resolved model and
`model_source`, launch id, provider `session_id` or its typed absence with reason, collection outcome,
and three token accounts. Identity fields come from the routing journal's launch snapshot.

**What actually ran.** `model` is the configured name (an alias such as `opus`, or empty under
`cli_default`). Beside it the occurrence carries what the provider journal says the CLI resolved,
read from the same session records as the tokens and session-wide through the phase's end:
`resolved_models` (every distinct model id in order of last use), `resolved_model` (the last of them,
e.g. `claude-opus-5-5`; empty when the journal named none) and `resolved_effort` (the last reasoning
effort the journal recorded; empty when none). Claude: `message.model` of assistant records (a CLI
`<synthetic>` message names none) and the record's `effort`. Codex: `model` and `effort` (older
rollouts `reasoning_effort`) of each `turn_context` record. They are filled whatever the token
outcome whenever the journal was read, and never copied from `model`. An occurrence written before
these fields has none of them and reads as unknown; when present, all three are present,
`resolved_models` holds non-empty distinct ids and `resolved_model` is its last entry.

**Token dimensions.** `input` (uncached input), `cache_input` (cache creation/write input),
`cache_read_input` (input served from cache), `output` (total generated output, including reasoning)
and `reasoning` (subset of `output`), each a non-negative integer or `null`. The additive total is
`input + cache_input + cache_read_input + output`; never add `reasoning` again. Where both are known,
`reasoning <= output`. `null` means the provider did not report the dimension. Accounts: `tokens` (the
interval this phase owns), `session_totals` (running provider-session total at phase end) and
`phase_baseline` (the boundary it started from).

Accounts are nullable per dimension and independently. For every dimension the phase owns,
`tokens = session_totals - phase_baseline`. An unattributable dimension is `null` in both `tokens` and
`phase_baseline`, while `session_totals` keeps what the provider reported. A `collected` outcome reports
at least one `session_totals` dimension (`tokens` and `phase_baseline` may be entirely null). Every
degraded outcome reports no dimension in any account. There is no price table or monetary conversion.

**Phase-attribution lattice.** One rule for every provider and lifecycle path (first or retained phase,
live acceptance, staged or replayed obligation):

- **No predecessor occurrence.** Each known dimension starts from a zero boundary; the phase owns its
  whole value. An unreported dimension is `null` in `tokens` and `phase_baseline`.
- **Predecessor, both values known and nondecreasing.** The phase owns the difference.
- **Predecessor, either value unavailable.** `null` in `tokens` and `phase_baseline`; no zero invented.
  The phase's `session_totals` value is kept, so the next phase subtracts from it normally.
- **Predecessor, current value below it.** The whole occurrence is `arithmetic_contradiction` and
  publishes no account.

Containment is validated when accounts are produced and when written: `reasoning` escaping `output` in
any account degrades the occurrence the same way. (A Claude journal can stream a detail-less record
before the completed duplicate, so a phase may end with no reasoning detail that the next phase on the
same session sees in full.)

**Canonical projection.** One repository projection reads the card's committed and staged TaskAudit
records under the audit lock, validates every `attempt.usage` record through the typed schema, and
returns each immutable occurrence with a separate `pending` flag. An exact committed-plus-pending copy
is one occurrence. A request id with another payload, an event id with another request owner, an
unreadable record, or conflicting phase ownership makes the projection unavailable; readers fail closed.
The flag affects only export visibility: a successful stage is immediately an accounted occurrence.

One session can serve several phases (a retained worker resumed into the next round). A phase owns the
usage recorded after the previous authoritative terminal boundary for the same card, role, adapter and
provider `session_id`, through its own boundary. The predecessor is selected by explicit causal identity
(attempt, attempt id ownership, report generation, phase), never by iteration or append order. A session
with no matching prior occurrence starts at zero. A matching predecessor whose degraded occurrence
carries no `session_totals` at all is an audit failure (no zero baseline is invented); a predecessor that
recorded some dimensions is handled per dimension by the lattice. An unreadable or conflicting
projection is an audit failure. A held candidate reviewed again after a re-claim repeats the attempt
number and report generation under a new attempt id: each attempt id owns its own phase slot and accounts
its own session. One session in the same slot of two attempt ids has no causal order and is an audit
failure.

**Order and failure precedence.** First projection integrity and causal identity (a session
already accounted in this slot by another attempt id fails closed regardless of the read); second the
provider read (a whole-session total only); third attribution and cross-account validation, in one place;
fourth immutable staging; last publication recovery. A degraded provider read needs no interval
arithmetic, does not consult the predecessor, writes its named outcome and proceeds.

**Codex aggregation.** Codex writes cumulative `token_count` snapshots, and a new user turn can reset
`total_token_usage` within the same session and rollout file. A decrease in any raw counter starts a new
segment; the session total is the sum of each segment's final snapshot, and repeated snapshots within a
segment add nothing. `cached_input_tokens` and `cache_write_input_tokens` are contained in
`input_tokens`; `reasoning_output_tokens` is contained in `output_tokens`. At each segment endpoint:
`input = input_tokens - cached_input_tokens - cache_write_input_tokens`, `output = output_tokens`,
`reasoning = reasoning_output_tokens`. All five raw fields and valid containment are required, otherwise
the snapshot is malformed.

**Claude aggregation.** One `usage` object per assistant message; `input_tokens` already excludes
`cache_creation_input_tokens` and `cache_read_input_tokens`, which map directly to `input`,
`cache_input` and `cache_read_input`. The session total is the sum over distinct message ids, each
contributing its last usage object once. `output_tokens` maps to `output`. `reasoning` is the sum of
`output_tokens_details.thinking_tokens` only when every contributing usage object supplies a valid
detail (explicit zero included); otherwise aggregate `reasoning` is `null` while `output` stays. A
missing, malformed or out-of-range detail (not an object, or a thinking count that is not a non-negative
integer within that message's output) costs only reasoning, is counted in `skipped_records`, and keeps
the message's other counts. A `usage` that is not an object or has no usable count contributes nothing.

**Outcomes.** `collected`; `arithmetic_contradiction` (current total below an immutable earlier
boundary, or reasoning escaping output); `adapter_unsupported` (adapter has no structured usage
records); `session_unavailable` (no provider session bound to the run); `source_unavailable` (record
source never bound, or names no journal); `source_unreadable`; `records_malformed` (a record declaring
itself usage — a Codex `token_count`, an assistant message with `usage` — with an unpublished schema, or
a journal where nothing parsed); `usage_absent` (the journal parsed and holds no usage record). A
truncated tail line is skipped, not a failed read. `skipped_records` counts unparseable lines and
schema-invalid declared usage records; `records` counts what the aggregation used.

**Idempotency.** One occurrence per completed phase, keyed by attempt id, phase, attempt number and
report generation. A replayed request or re-entered acceptance commits the event that already owns the
id, so recovery against a grown session file can neither add nor overwrite an occurrence. A repeated
done report inside one round (the infrastructure-classified gate retry) returns that round's occurrence.

**Durability order.** On every worker-report and reviewer-verdict path the occurrence is staged under
its request id and appended *before* the control event and transition. A card may advance past a staged
obligation (a later tick publishes it), never past nothing.

**Settling staged obligations.** Every production tick, once singleton, pause and mutation guards permit
work and before observer fencing, `ACTIVE_STATES` selection, active-card reconciliation, phase-boundary
reads and new claims, publishes every occurrence the projection marks pending. It uses no dispatcher
record, board lookup or card state. A publication failure keeps the exact staged occurrence pending and
reports a degraded `attempt-usage-recovery` action naming the cards owed; it is retried on every later
permitted tick. Publication always finishes the exact staged occurrence and is idempotent; a tick that
owes nothing reports nothing.

**Non-blocking.** Provider reading never decides anything: degraded outcomes are recorded in the
occurrence and the report or verdict is accepted normally. Failing to make the occurrence durable is an
audit failure and is raised: the card's tick ends with the phase unadvanced and the report or verdict
still on the board, and the next tick retries the same acceptance.

## The report generation

A worker round is identified by a report generation, a counter in the dispatcher record: 1 at claim,
advanced by one whenever a new report round opens (red mechanical gate, red review, or a done report
bounced at an already-rejected checkout). It never repeats within an attempt and never goes backwards. A
respawn inside a round does not advance it. A red transition reserves the round's generation in the
intent it writes before moving the board, and the completing tick assigns that reservation, so a
re-entered completion does not spend a second generation.

The generation is the suffix of the `done`, `partial` and `blocked` request ids in `TASK.md` and of the
report body paths those commands name; each block classification gets its own id. It is persisted before any
document names it, `TASK.md` is written from it, and the prompt waking a retained worker names it and the
suffix the round's commands carry.

A stale command with a new body is refused with `validation` (exit 2); an identical retry is answered
from its committed event with `replayed: true` and adds no marker. When the next round opens, all round
body files are deleted, including the new round's, so a replayed command reading one fails on its first
step. Guarantee: a command from an ended round never records a report of the current round; it can
still answer its caller with a success belonging to its own round.

The dispatcher ends a round on two facts of its own. First, a report belongs to a round only by the
request id its command carried (the audit keeps it beside the marker), and that id encodes attempt and
generation: ids from an ended round, an earlier attempt or an invented id end nothing and leave the card
where it was. Second, a head that stopped with its round unreported is pointed at the current command
once and then the card is blocked. Wait mechanics: [Operations](../OPERATIONS.md).

Which ids a round issued is read from the checkout first and dispatcher state only as fallback. Only ids
naming the open generation are taken from the document. When the checkout cannot be read, the ids are
those the dispatcher would issue from the record's attempt and open generation, so a live worker holding
older ids is bounced once and re-materialised on the same round.

The document is read through a hidden record, never by scanning for commands: every worker `TASK.md` ends
with `<!-- report-round generation=N ids=... -->` carrying the round's request ids base64-encoded,
written after every section a description or decision is rendered into, matched as a whole line, last
such line taken. The checkout's generation is read from the same record.

Only a committed audit event ends a round; a staged `reported` event does not. A report whose comment
landed but whose audit append failed leaves the round open until the audit is repaired (retrying the
same command does that). The report protocol itself is unchanged.

A dispatcher that lost its record recovers the generation from the checkout's `TASK.md` and from the
count of consumed reports; both are lower bounds and the larger wins, so a recovered generation may
skip a number but never reuses one. Unconsumed reports are not counted.

The comment index a new report marker is scanned against is a separate comment count.
`review_baseline` is only the comment index the next verdict is read from and the round key of the
reviewer's verdict identity.

## The observer decision a rework round is opened on

A round opened by a `rework` decision carries that decision to its worker. The decision text is frozen
with the generation: written into the red transition's intent before the board moves, assigned to the
record when the transition completes, and rendered into every `TASK.md` of that round (replacement or
retained head). It is never looked up again at document-build time, so a later decision does not
replace the instruction the round runs under.

In the document the decision comes first, under a heading naming it the instruction to follow, with the
reviewer's red body below it as context; where they disagree the decision wins. The prompt waking a
retained worker names the decision as the authoritative instruction.

Every round carries only the decision that opened it. The red transition assigns it unconditionally;
the stale-done bounce clears it in the same mutation that advances the generation. Rounds opened by a
red gate or bounced done report carry no decision.

A lost record recovers the decision from the checkout: every worker `TASK.md` ends with
`<!-- observer-decision generation=N body=... -->` carrying it base64-encoded (empty body when none),
and recovery reads the last such line.

## Return from Blocked

A Blocked card goes back to work through one command: `task move --to ready` with a reason, by the PO,
observer or steward, or a `rework` decision by the observer, which moves it to Ready with a new
instruction ([Decisions on a parked card](delivery.md#decisions-on-a-parked-card)); there is no resume verb. The
next claim continues the round the card's last dispatcher Blocked move interrupted, at the stage it
stopped at (`admission`, `worker`, `gate` or `review`). One reader, `resume_point` in
`dispatch/claim.py`, decides it from the card's audit on every claim path. Only the dispatcher's own
Blocked moves out of In progress, CI, Review, Validate or Assessment are read, and a claim made after one ends it:
such a card resumes nothing and opens a fresh round at generation 1.

A refusal before the card had a checkout resumes at the `admission` stage. Any other Blocked move out
of In progress resumes at the worker stage, and so does a Blocked move out of CI, Review, Validate or
Assessment that judged the candidate itself (a red review ceiling or repeated blockers, a rejected
candidate, a reslice decision). Any other Blocked move out of
CI, Review, Validate or Assessment is a gate or review stage; the stage only names which check failed, since both
continue in CI for code or Validate for research/infra.

A gate or review stage continues on an unchanged candidate with no worker round, unless a rework
decision returned the card. That holds when the interrupted round's last worker report is its admitted
`report:done`, the retained checkout's HEAD is that report's `worker_check.candidate_sha`, and the
checkout's `TASK.md` still names that round. The claim opens a new attempt whose record keeps the
round's generation, report ids and decision, and the dispatcher moves the code card In progress -> CI,
so the gate and the reviewer read the round's own admission evidence. The CI path then runs: a candidate in the card's rejected ledger is Blocked naming the verdict before either check,
the gate runs under its receipt rules, and the reviewer is launched on the same SHA.

Every other return opens a worker round:

- The claim opens a new attempt whose worker round runs in the same workspace and branch. It requires
  the existing checkout, or the card branch cleanup kept after removing it; with neither, the bring-up
  fails with cause `workspace_contract`. A card that never had a head gets a fresh one: it was refused
  before it had a checkout (sprint reservation, live-root project, broad-check contract or Git access
  preflight, Codex fan-out policy), its bring-up failed before the checkout was created, or the tick
  died right after the claim. A `routing` event, a worker report or a later Blocked move on the card
  proves that a head came up.
- The round continues the card's generation: it takes the one after the highest generation any worker
  report of the card was filed under.
- The round carries the observer decision the interrupted round was opened on, and its `TASK.md`
  renders it as [above](#the-observer-decision-a-rework-round-is-opened-on). The decision persists
  across every return until a new decision or a fresh round replaces it: a round opened by a claim
  with no interrupted round before it, a red gate or a bounced done report carries none, nor does a
  card Blocked out of Assessment, whose round the observer has already decided on.
- A rework decided on the Blocked card replaces that decision. It opens the round at the worker stage
  whatever stage was interrupted, and after a Blocked move by hand it still carries the decision and
  continues the generation; the claim then reuses the checkout when one exists. The round's report and
  review packet bind to it as to an Assessment rework, and a done on a candidate in the card's rejected
  ledger is still refused.
- Verdicts already on the card do not count: the new round reads a `review:*` marker only after its
  claim, so an earlier attempt's `review:red` never parks or blocks it.

## Revision-bound worker feedback

The description in a worker `TASK.md` is authoritative. A create or description edit has an immutable
audit event and description digest; its event id is the card's current specification revision.
Reviewer verdicts and observer decisions record that revision and digest. The task-document feedback
selector renders a red review, or a rework decision with any supporting red review, only when each
rendered item is bound to the current revision. A correctly bound rework decision stays the instruction
that opened the round even when no red review exists or the red review predates the revision. A reslice
followed by a description edit therefore starts a fresh worker without the prior reviewer's
instructions. Missing, malformed or ambiguous binding omits historical feedback.

## Card comments the worker is handed

Comments from the PO, the owner and the observer (markers `po`, `owner`, `observer`) refine the spec,
and when one contradicts the description the comment wins. Every worker `TASK.md`, first launch and
every rework or continuation alike, renders all of them in one section, *Comments from the PO, the
owner and the observer*, right after the description and before the observer decision and the red
review and gate bodies. They are listed in board order (creation time), each under its role and
timestamp with its full text. A card with none has no such section. Comments of every other role
(dispatcher, worker, reviewer, steward, retro) are left out: the review and gate bodies have their own
sections, and the observer's Assessment decision reaches the worker as the dispatcher's own prose. Unlike
the revision-bound feedback above, these are not filtered by specification revision: a comment written
before the description's last edit is still shown.

Each comment is keyed by the `commented` audit event that wrote it, paired by marker and body digest.
A comment no such event accounts for (a move reason, a restored comment) is keyed by marker, digest and
occurrence. The keys a document renders are recorded on its last lines as
`<!-- worker-comments keys=... -->`, base64-encoded.

**Mid-round continuation.** While the worker is running a round (record `claimed`, not paused, no
continuation retained or pending, heartbeat a live match and not suspended, the conversation
addressable), a tick that finds a key neither in the checkout's `TASK.md` record line nor in the
record's `worker_comment_deliveries` points the worker at it once: the keys are added to the record and
saved, `TASK.md` is re-rendered for the same generation and decision, and only then the pointer, "re-read
its comments section", goes out through the same worker delivery as the report prompt. A tick repeat or
a restarted dispatcher sends nothing again; a failed send is recorded as delivery evidence and not
retried, and the next round's `TASK.md` carries the comment either way. A send the head refuses because
it is mid-turn is not a failure: its keys move to `worker_comments_owed` and a later tick points the
worker at them once the turn ends. A worker that is parked in Assessment,
held for validation, paused or between rounds is sent nothing and nothing is recorded; the next round's
`TASK.md` carries the comment. `decision` and `operation` cards have no worker and are unaffected.

## The round summary at the top of a worker TASK.md

Every worker `TASK.md` opens with `## This round`: the report generation and, measured against the
`TASK.md` the checkout already holds, which round-bound sections are new (observer decision, protocol
prerequisites, reviewer findings, mechanical gate failure) and how many comments arrived, plus the
previous submission's SHA and outcome. A checkout without a `TASK.md` gets "read it whole". The full
document below it is unchanged and stays authoritative.

## Code style in the worker and review packets

Every worker `TASK.md`, for any project, card kind and head family, carries `## Code style`: the text of
`packaging/worker-style.md`, with its code and docs rules, before the report dispositions. A product
run's `TASK.md` carries the same section last. Both read the file from the checkout the process runs
from, like the other `packaging/` assets. A project's `AGENTS.md` wins on conflict.

Reviewer, worker and observer share one blocking boundary. A RED blocker other than S1-S4 needs a
concrete reachable scenario grounded in at least one of: a path named by the card's AC or sprint DoD;
a value the current producer emits or a state the current reader accepts; a regression of existing
behaviour; a security or data-loss outcome on a reachable path; missing mandatory evidence. A finding
that depends only on damaged or hand-edited input from a trusted role, a crash or race window, a
historical format absent from the live installation, or behaviour the AC do not promise is a
non-blocking observation with a proposed tail-issue line. If such an edge can lose data or breach
security, it blocks only for a fail-closed refusal, not a new branch of logic. The observer rejects an
out-of-boundary blocker in the decision and records one tail issue. A worker owes no repair of a
non-blocking observation in rework; AC demanding every edge are `wrong_task_definition`.

A code card's `REVIEW.md` carries the style checklist S1-S7 for added lines. S1-S4 block with file:line
as `BLOCKER-style-S<n>` without a scenario. S1 covers new tests of absence, checked-in docs, prompts,
skills, Markdown or product source as text. Runtime output the product generates and delivers, such
as worker `TASK.md`, `REVIEW.md` and rendered reports, is exempt. S2 covers aliases or `X as X`
re-exports no released public API needs. S3 covers references to real work items and dates in code,
comments, docstrings and test names; synthetic fixture values fed as data to the system under test
(refs, sprint ids, timestamps) are exempt. S4 covers new private helpers duplicating existing ones.
S5-S7 are observations unless the card says otherwise. These scopes mirror the mechanical lint in
[Testing](../TESTING.md#style-of-added-lines).

## Head heartbeat identity

Every dispatcher-launched worker, reviewer and observer writes one atomically replaced version-1 JSON
heartbeat before its shell `exec`s the provider: pid, Linux boot id, process start ticks, durable
`HeadRun` id, role, card or sprint binding, and the head's leaf once known. Head creation and the
writer are unordered, so the launcher first atomically writes a matching leaf handoff beside the
heartbeat: a later writer incorporates it in its first record, and an already-written matching record
gets a guarded second atomic replace. The writer re-checks the handoff after its base replace, and a late
binder never annotates another process that reused the pid-file path.

Readers classify a matching live record, a dead record, a live identity mismatch, a not-yet-written
record and an unreadable record separately. Boot, start ticks, run id, role, task and a known leaf must
all agree. Lifecycle and recovery consumers use one HeadRun classification boundary, which builds the
expected identity before a stop can persist `finishing` or `stopped_by`, a review launch can become
`reviewing`, or a head or workspace can be stopped or relocated. A mismatch is an operator-facing degraded
state: retention, launch recovery, watchdogs, stop paths and observer reconciliation leave the prior run
unattributed and never open a replacement beside it. The guard is rechecked immediately before every
destructive head stop, workspace stop and heartbeat signal. Raw command overrides write no heartbeat
and get no synthetic identity; they keep only the launch grace and output fallbacks.

A head is alive only by its own observation: a live matching heartbeat whose process is running or
suspended, or an advancing provider cursor bound to the same `HeadRun`. Only the heartbeat may say a
head is gone. Anything else is `unproven`, including a role with a head identity but no durable
`HeadRun`. Terminal readings never enter the answer. `ummanu head-status` shows the answer
and which source proved it; see [Head status in a live workspace](../operations/upgrade.md#head-status-in-a-live-workspace).
Stall ageing, rungs and the destructive guard are in [Head vitality](../HEAD_VITALITY.md).

## Worker retention through validation and review

After a worker reports `done`, the dispatcher suspends its live, addressable session before moving the
card to CI (Validate for research/infra). A head that is not addressable is stopped with a confirmed stop instead. The retained
state stays on the record through the mechanical gate and the following review, so the worker cannot
change the checkout while it is judged. Before the reviewer starts, the suspension is confirmed from the
heartbeat; an unconfirmable session gets a confirmed stop and the round loses its continuation. The
reviewer runs as a second supervised process in the same worktree.

While retention is on the record, no vitality path wakes the session: a confirmed retention reduces to
`Retained`, which earns no recovery rung and is refused by the destructive guard. A head stopped without
an active retention keeps the ordinary suspension ladder. A retained session that is provably gone still
reduces to `Dead`, and one running again is caught by the heartbeat confirmation before the delivery
boundary, which stops and replaces it once. See
[Head vitality](../HEAD_VITALITY.md#retention).

Substantive red verdicts return the card to In progress through one transition that hands the round
back to the session that wrote the code. (An enumerated infrastructure gate red instead stays in
CI; see [Rejected SHAs and gate infrastructure reruns](#rejected-shas-and-gate-infrastructure-reruns).)
A substantive red mechanical gate opens the rework directly. A red review on a card whose sprint
declares a concrete observer parks it in Assessment once the reviewer's stop is confirmed, and the
transition runs on the tick that performs a recorded `rework` decision. A red review on a card with no
observer opens the rework directly after the confirmed stop unless
[repeated blockers or the no-observer ceiling](#repeated-blockers-and-the-no-observer-ceiling) stop it. Nothing else
moves a card to In progress for rework. The transition order:

1. The red intent — phase, baseline of the report it closes, reserved generation, opening observer
   decision if any, and the reason — goes to disk.
2. The card moves.
3. The reserved generation and decision become the record's, and are persisted.
4. Delivery: a confirmed-suspended session takes the continuation; anything else gets a confirmed stop
   and exactly one replacement. Either way the head gets a `TASK.md` for the new generation before it is
   woken or launched.

A round with nothing to reuse opens the same durable intent. A tick dying after step 1 is recovered by
re-entering this transition against the current board, never by replaying the submission handoff. An open
intent outranks everything: every tick finishes it before reading the gate, a report marker or a verdict,
and before starting a reviewer. The intent is immutable and carries its reason, so a rollup turning green
cannot retract an owed red round, and the card moves once.

The suspension of the session to reuse is re-confirmed from the heartbeat immediately before the
delivery boundary, on recovery as on the first attempt; an unconfirmed session is stopped and replaced
once. The dispatcher updates `TASK.md` with the failure and the round's report identity, persists a
pending-delivery boundary before SIGCONT, and checkpoints confirmation only after the provider durably
records the continuation user turn. Terminal activity is only a recovery hint for records without that
boundary. A delivery the runtime refuses as busy (the supervisor has a turn open) is busy evidence,
not a transport failure: the check runs before SIGCONT, so HeadRun, handle binding, workspace and pending
continuation stay as recorded, and its bounded retry delay authorizes no stop, replacement or new
attribution. Unavailable transport, malformed evidence and `stale_handle` remain separately
typed conservative failures; absent fields on older evidence are unknown, never busy. Recovery cannot
mistake the previous `done` for a new completion, replay an incomplete delivery as confirmed, or
overwrite a confirmed continuation. A checkpointed delivery finishes on the next tick, and reuse is
recorded on the card once. A pending delivery whose head is awake by the next tick fails confirmation
and takes the confirmed stop and single replacement.

All supported Codex and Claude workers are interactive and accept a continuation. The routing record
and card comment name the outcome as a reused continuation or a replacement, with worker profile, model,
effort, reason and timestamp. A dead session, unavailable continuation transport or lost handle falls
back explicitly: confirm the old worker stopped, write a durable launch intent, start exactly one
replacement. The transition changes hands only once that intent write succeeds; otherwise the red
transition stays on the record and the next tick finishes it. Retention and stop signal the head's
private process group. An unconfirmed stop never permits a second writer in the workspace.

Retention is scoped to one round: the report that opened it, the gate and review that judge it, the park
the verdict opens, and the decision that hands it back. A preempt or requeue to Ready, a
`report:blocked`, a move to Blocked and a reconciliation onto another card all stop the worker head and
clear retained state. A green review ends the round too: the merge tears the worktree down, waking the
suspended head before it is killed.

### Retained-continuation provider liveness

`worker_continuation_liveness` is version 1 state bound to the exact retained `HeadRun`: run id and
digest of immutable launch facts, first busy observation, last provider observation, last fresh provider
progress, opaque provider cursor/source fingerprint, persisted source baseline, busy count, recovery
rung and terminal outcome. It holds no prompt, composer or provider text. A record is created only when
the retained delivery boundary is written. Missing, malformed, unsupported or HeadRun-mismatched values
are durably `unknown`; the only unbound serialised shape is explicit `unknown`. Older busy counts are
audit data and cannot bind a later run, reset the ladder or spend a rung.

Before every retained-continuation retry, one admission step validates the durable episode and exact
`HeadRun`, resolves its launch-bound provider source, and persists/uses the v1 baseline for that source.
Codex reads only the bound session journal selected from its pre-launch baseline; Claude reads only the
exactly-one transcript selected from its pre-launch baseline; neither uses a workspace-wide newest-file
mtime. A changed opaque cursor is fresh progress: it keeps run, workspace, claim, continuation intent
and retry owner, resets only the no-progress ladder, and makes a busy delivery refusal non-destructive.
Source absence, ambiguity, a foreign or malformed source, or an episode without a baseline is typed
unavailable or unknown and cannot become progress, reset or advance the ladder, or authorise recovery
or replacement. Fan-out telemetry and recorder failures never enter this decision. The worker/reviewer
watchdog carries the same typed source result: provider-unavailable, stale handle, identity mismatch,
confirmed dead and busy are distinct, and only admitted progress renews liveness.

Once an episode rejects a foreign or changing source it is sealed as `unknown`: its HeadRun binding,
baseline, cursor and ladder become audit-only and cannot be re-admitted. The shared worker/reviewer
status seam checks every apparently accepted provider observation against the persisted HeadRun before
it renews the watchdog clock.

Codex preflight writes the immutable run descriptor: run id, HeadRun fingerprint, resolved workspace,
role and task reference. Binding selects exactly one journal and keeps that descriptor verbatim, adding
only verified journal identity, range, cursor and bind time. Ingress and the shared provider reader both
validate the descriptor before admitting a cursor; a missing, overwritten or foreign field is
unavailable or identity mismatch.

An unchanged cursor records `completed_turn_residual_composer` (equal non-empty composer and output
fingerprints prove the composer is residual) or `active_or_unknown_turn`; screen text never decides.
After three unchanged admitted busy observations the dispatcher persists a single
`safe_recovery_pending` rung before asking for an explicit provider/terminal-safe capability. There is no
raw interrupt, generic key chord or screen-derived action. The current host has no such capability: it
records the typed absence and takes the confirmed-stop/HeadRun fence to one replacement. A capability
must return a safe receipt bound to the same run; its response window is rechecked for admitted progress
and may return to normal delivery once; otherwise the recorded replacement path follows. A source
identity failure is a typed blocked outcome and never touches a potentially foreign head. A stop that
cannot yet be confirmed stays identity-fenced and never opens a second worker.
