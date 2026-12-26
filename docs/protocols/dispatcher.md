# Dispatcher protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Codex provider-internal fan-out policy

Codex fan-out is a best-effort operational preference, not a lifecycle or security boundary. Every
worker, reviewer and observer launch uses the strongest validated low-fan-out CLI configuration and
an explicit instruction to do its turn in the current head without spawning or delegating to
children. A rare provider-internal child is acceptable. The launch policy is practical suppression,
not capability isolation.

`ummanu.runtime.codex_preflight` is the one pre-launch preparation boundary. Its v1 record
keeps `schema_absent`, `schema_unknown`, `allowed`, `unknown` and `violation` as diagnostics; none of
these fan-out states permits or refuses a launch. Workspace trust is the hard pre-launch requirement.
Launches proceed with `schema_absent`, an unbound structured journal source where available, and the
low-fan-out launch configuration.

Provider-edge collection is bound to the same run. It appends one of `collaboration_call`,
`child_thread_edge`, `unknown_thread_edge` or `unparseable_provider_event`, with parent and child
thread identities when present, tool name when known, SHA-256 raw-event digest, source
sequence/location and capture time. A collaboration call or non-empty child edge is a violation. An
unknown tool or relation, missing expected parent, malformed event or failed event write is unknown.
These states are telemetry only: they never stop or replace the HeadRun, block a card or sprint,
refuse prompt delivery, or affect continuation liveness. Telemetry loss is non-fatal. An observed
edge is recorded and the run continues.

The Codex source is its structured session-event JSONL, not a terminal read and not the workspace-level
session liveness lookup. The pre-launch attestation stores the v1 source root and the set of journal
paths that existed before the head started. The collector reads the journal's `session_meta` and
`event_msg` envelopes, never terminal text. The TUI collaboration shape is
`event_msg.payload.item.type = CollabAgentToolCall`, with `tool`, `sender_thread_id` and
`receiver_thread_ids`; the `collab_tool_call` shape is also normalized. An unfamiliar
collaboration-shaped item is `unknown`, never ordinary output.

Before the first prompt, exactly one newly created journal for that workspace must supply one
session identity. An explicit parent `thread.started` is preferred; a journal that omits it uses the
selected `session_meta` id as parent/root identity. That path and identity, durable first/root/last
record anchors and a digest of the initially observed range are written onto the same `HeadRun` with
a zero cursor anchored to the first raw record. The scanner classifies the complete selected range
from that first record through the root and every already-present tail line before delivery;
pre-root records are not exempt. Ordinary records may durably advance the cursor. A malformed,
collaboration, child-edge, unknown-relation or cursor-write failure becomes typed diagnostic evidence
where writable and never gates a prompt. Recovery reopens the same path where available and verifies
its complete initial range, session id, workspace, parent identity and prior cursor before reading a
later line. Missing, unreadable, changed or ambiguous source evidence is non-fatal `unknown`.

### Post-delivery HeadRun handoff

There is one authoritative `HeadRun` after a launch delivery. Writer order: construct and validate the
run; persist its handleless preflight identity in the role launch intent; start the supervised head;
persist its handle (the supervisor socket) and leaf; bind and persist the Codex source when applicable;
capture that post-delivery run; then write routing, role state and clear the intent. `head_ops.spawn`
returns the captured run, and worker, reviewer and observer launchers, intent confirmation and adoption
consume that value, not a pre-delivery copy.

The provider callback owns source facts. A later launcher or lifecycle writer may add only the head
address it proved and its own forward lifecycle evidence. It cannot remove a bound source, move a
cursor backwards, replace a bound session/range, or replace run id, spec, workspace, task, role or
pid identity. A conflicting, stale, malformed or foreign candidate is an identity fence: it is not
adopted, resumed, signalled, stopped, replaced or attributed. Worker, reviewer and observer recovery
use the same merge. Source binding never gives fan-out telemetry lifecycle authority.

Observer event delivery: when a retained Codex observer HeadRun carries its v1 source descriptor, the
dispatcher persists a versioned `wake_liveness` episode before it interprets the head's readiness
(busy while its supervisor has a turn open). The episode
names the exact run id and HeadRun fingerprint, source fingerprint and opaque cursor, first
observation, last admitted progress, no-progress rung and terminal outcome. A new admitted cursor
keeps the same head and event batch and resets only that batch's no-progress ladder. Missing,
malformed, incomplete and foreign source evidence is typed unavailable or identity-mismatch and
cannot refresh, reset or rebind an episode. A bound unavailable episode keeps its binding and
observation across dispatcher reload; without an admitted baseline a later cursor cannot create one
for the same batch. This is provider-progress liveness only; fan-out events have no stop, delivery,
replacement, cleanup or blocking authority. At an identity-fenced observer replacement the old
episode is terminalized and retained as audit evidence; the replacement launch intent opens a fresh
episode bound only to the new HeadRun, carrying the unchanged delivery id and event high-water mark.

## Production dispatcher

```bash
python3 -P -m ummanu dispatcher production-tick --instance INSTANCE
python3 -P -m ummanu dispatcher production-observe --instance INSTANCE
python3 -P -m ummanu dispatcher production-run --instance INSTANCE
```

The systemd timer runs the one-shot `production-tick`. The runtime handles only supported task
transitions, persists claim and review state, and checks the live board before recovery. The
production owner is recorded in dispatcher state; an owner mismatch, a dirty workspace, a missing
report or an unresolved audit state stops a transition rather than falling back.

Before the unit invokes the `ummanu` entry point, the configured production interpreter runs
`src/ummanu/dispatch/runtime_preflight.py` with `-I` (standard-library code executed by pathname).
It binds the configured product root and production interpreter and inspects that interpreter's plain
editable `.pth` files, executable editable finders and `direct_url.json` records for `ummanu`. The
result names the classification (`valid`, `wrong_root`, `workspace_targeted_editable`,
`missing_import` or `interpreter_unavailable`), interpreter, product root, observable import origin,
metadata source and offending target. Containment is decided on resolved paths, so a sibling such as
`ummanu-old` or a symlink escape does not pass.

Only `valid` execs `ummanu dispatcher production-tick`. A refusal exits `78` before candidate
package code, reconciliation or metadata change, and atomically writes the minimal `runtime_provenance`
and unhealthy-tick diagnostic into the production-state file. The pipeline health line and steward
incident reducer consume that telemetry, so repeated refusals are one incident and the first later
healthy tick records one recovery. A valid preflight clears only a prior refusal; it does not claim the
following tick completed.

If the existing state cannot be read as a JSON object, preflight leaves it untouched. A refusal writes
the latest diagnostic to `dispatcher/production-state.preflight.json` instead. This file is evidence
only. The dispatcher stays blocked until the production state is repaired.

`ummanu doctor` reports a failed check as the read-only `production_runtime_provenance` finding with
the exact target and metadata source. Repair is manual and never automated; see
[Operations](../OPERATIONS.md#production-interpreter-provenance).

### Bring-up outcomes

A bring-up is everything between giving a card to a head and that head existing. When one produces no
head, the outcome is classified in one place for the worker path (claim, respawn, rework) and the
reviewer path (`start_review`). A closed set of causes decides the class:

- `infrastructure` — `launch_aborted` (a launch that may have left a head running, never turned into
  a second one); `host_unavailable` (anything else the host could not do: a head that would not start,
  a supervisor that would not answer, a registry that cannot supply a usable broad-check contract);
- `task` — `workspace_contract` (the checkout the card was requeued onto is gone, or is not the
  worktree on the branch its claim recorded); `base_branch_contract` (an integration base the project
  cannot integrate into, or a seed the project remote does not carry); `project_not_enabled` (the
  instance does not enable the card's project for workloads);
- `admission` — `admission_refused` (the sprint admission refused the card before any bring-up: no host
  failed and no attempt ran).

The cause decides the class; no caller pairs them freely, and an unrecognised cause is ignored. A host
failure carries no verdict about the card; only the card's own contract is a `task` failure.

For a new transition the immutable taxonomy record is the durable budget classification: a blocked terminal
whose normalized reason is `infrastructure` (an infrastructure bring-up outcome among them) writes
`infrastructure_blocked`; every other normalized blocked terminal writes `blocked`. A transition without
taxonomy keeps its action-token accounting and reads as `legacy`/`other`. The classification is not card
metadata.

The card's Blocked reason and the tick's outcome are built from one object. The reason ends in a clause
naming class, cause, stage (`claim`, `respawn`, `rework`, `review`), head and attempt id (none for
`admission`), followed by the class sentence (for infrastructure: the head never came up, so this is not a
verdict about the card). The tick outcome carries `failure_class`, `failure_cause`, the same
`failure_reason` string, and a `bring_up` object with the same fields plus the host's detail.

The dispatcher classifies and presents the evidence and stops there: after an infrastructure outcome it
opens no attempt, schedules no return and moves the card nowhere else. Whether to retry or block the
sprint is the observer's decision, carried out by moving the card out of Blocked; a card back in Ready
is claimed under a fresh attempt id.

The reviewer's bounded relaunch over a green candidate
([Review infrastructure retries](delivery.md#review-infrastructure-retries)) ends in an infrastructure outcome.

An infrastructure outcome charges nothing. It is recorded as the uncharged event type
`infrastructure_blocked`, shown as `budget.uncharged` in `sprint show` and `sprint status`, and enters
neither `total` nor the `signal` and `hard` thresholds. Every other block charges `blocked`. Both go
through the same budget write, distinguished by the taxonomy record. A sprint row without the field
reads as zero.

## Pause

The pause is pipeline-wide and sits on top of the product dispatcher:

```bash
python3 -P -m ummanu pause-scope  --instance INSTANCE          # what a pause would reach
python3 -P -m ummanu pause drain|freeze --instance INSTANCE --reason "why"
python3 -P -m ummanu resume --instance INSTANCE
python3 -P -m ummanu pause-status --instance INSTANCE
```

`drain` stops claiming new cards and dispatching background roles; running cards finish their cycle.
`freeze` also stops live worker, reviewer and sprint observer heads (a stop, never a teardown) and freezes
the tick: nothing advances and no watchdog fires on a head stopped on purpose. `resume` brings stopped
worker and reviewer heads back up in the same workspaces, leaves observers to the next tick, hands a card
whose report already arrived to the next tick, and restarts watchdog windows.

The flag is `<data_dir>/dispatcher/pause.json`, read by every `production-tick`. Background roles read
a mirror flag written and cleared by the same command. During a freeze `--exclude-workspace` excludes
the operator's own workspace (used by the manual archive command to freeze from inside a worker).

A freeze set by an automation on the configured allowlist expires after a TTL
(`UMMANU_HARD_PAUSE_AUTO_RESUME_TTL_S`, default 45 minutes): the tick checks this before skipping on freeze
and lifts the pause through the ordinary `resume` under the same tick lock. A freeze set by a person
holds until an explicit `resume`. A frozen tick moves no cards but sends new owner events to the owner
inbox; the independent checkpoint service keeps its cadence and pushes. Runbooks:
[Operations](../OPERATIONS.md#pause-or-breakage).

### The pause as protocol operations

The same pause through the transport-independent layer (`ummanu.webproto.pause_ops`,
`ummanu.webproto.pause_reads`): two operations and two reads. Every rule stays in
`ummanu.dispatch.pause_ops`; the layer adds no rule, flag, lock or store.

| operation | inputs | answers with | errors |
| --- | --- | --- | --- |
| `pause_drain` | `actor`, `reason` | a `pause_command` document | `validation` (empty actor or reason, or a head registry that does not validate), `owner_conflict` (already paused in the other mode), `backend_unavailable` (an installation whose config does not validate, or a durable source or the host refused) |
| `pause_resume` | `actor` | a `pause_command` document, with `restored` | `validation` (a head registry that does not validate), `backend_unavailable` (an installation whose config does not validate, or a durable source or the host refused) |
| `pause_state` | — | a `pause_state` document | `backend_unavailable` (an installation whose config does not validate, with no data directory to fall back on) |
| `pause_scope` | — | a `pause_scope` document | `backend_unavailable` (the same) |

The table is checked against `ummanu.webproto.pause_ops.PAUSE_ERRORS`. Every operation of the
package can also answer `backend_unavailable` for an implementation failure caught by
`ummanu.webproto.boundary` (layer-wide, not listed per row).

Properties every document states as fields:

1. **Pipeline-wide.** One flag, every `production-tick`; no per-sprint pause. Every document carries
   `extent` (`{"scope": "pipeline", "per_sprint": false, …}`), read from no source, so it is present
   even when every source refused. The scope read lists every open sprint and every Pipeline card, each
   with the sprint holding it or `null`.
2. **A drain stops no running head.** It stops Ready claims, background role dispatch and raising an
   observer for a sprint opened during the pause. `modes.drain.does_not_stop` says so, and the heads a
   drain leaves alone are reported under `heads` as `running`. `stopped_worker`, `stopped_reviewer` and
   `stopped_observer` are filled only by a freeze.
3. **A freeze is never an implicit upgrade.** The layer has no freeze operation
   (`modes.freeze.operation` is `null`). `pause_drain` takes no mode and passes the literal `drain`. A
   drain while frozen is `owner_conflict` and writes nothing.
4. **A resume says what it put back.** `restored` carries `resumed_mode`, the `relaunched`, `parked`
   and `skipped` lists, and `observers_resumed`. After a drain the lists are empty with a statement that
   a drain stopped nothing. Where a freeze's resume completed but its report could not be read back, the
   lists are `null`, not `[]`.

**`pause_scope`** is a read: before any command, it says the pause is pipeline-wide, which dispatcher
and files a command would write (`target.pause_file`, `target.state_file`,
`target.legacy_mirror_file`), which sprints are open, which cards are on the Pipeline and which sprint
holds each, which heads are running, and separately what a drain does not stop and what a freeze would.
It sets no flag, takes no tick lock, stops or starts no head, and writes nothing. It lists every card
from the one Pipeline listing, except Product and Issue records (`ummanu.tasks._TYPED_RECORD_TYPES`),
which a pause never reaches.

**Repeat and conflict.** The pause is idempotent in its own mode, so these operations carry no request
index: a repeated `pause_drain` answers `action: "noop"`, `changed: false`, writes nothing, and the flag
keeps the original actor and reason. A `pause_resume` of an unpaused pipeline answers the same way. A
`pause_drain` while frozen is `owner_conflict`; after a `resume` it is admitted. `action` is `paused`,
`noop` or `resumed`, `changed` its boolean, and a refusal never reaches a document.

**A command that did something says so even when the state cannot be rendered afterwards.**
`dispatch.pause_ops.pause` and `resume` write the flag and then render status through `pause_status`,
which converts every dispatcher record; a semantically corrupt `production-state.json` can make that
render refuse after the pause took effect. The caller then gets the ordinary `pause_command` document:
its `action` and `changed`, the render refusal under `warnings`, and the embedded `state` with the
failing source marked unavailable.

That action is the one `dispatch.pause_ops` decided inside the production tick lock, in the code that
performed the command, and it travels out with the render failure on
`dispatch.pause_ops.PauseCommandCompleted`. It is never inferred from observing the flag: a flag
observed before and after an unlocked command is not evidence of which command set it (a concurrent
`resume` and re-drain look identical to a noop). Rendering stays outside the lock.

Nothing is repaired or re-decided: a command that did not complete raises unchanged; a `validation` or
`pause_conflict` refusal is never turned into an action; a freeze's resume whose own answer never
arrived has `null` `restored` lists. `PauseCommandCompleted` carries the render failure's code, message
and exit status, so `ummanu pause freeze` and the tick's auto-resume answer as before. The tick's
auto-resume names a failed recovery by exception class, so it unwraps the completed command and reports
the render's own class; any wrapper added there must do the same.

**Sources and precedence.** Every section goes through `SourceSet.decide` or `mark`; a refused source
reaches no claim:

| source | what it is | what it alone can settle |
| --- | --- | --- |
| `installation` | `instance.yaml`, validated | where this installation keeps its data, and therefore which files a pause acts on |
| `pause` | `<data_dir>/dispatcher/pause.json` | whether the pipeline is paused, in what mode, by whom, since when, and what a resume would put back |
| `liveness` | `<data_dir>/dispatcher/production-state.json` | which dispatcher this is and which heads are behind its cards and sprints |
| `sprints` | the sprint board, one pass | which sprints are open |
| `cards` | the Pipeline, one listing | which cards exist and which sprint holds each of them |

| section | may be answered by | what it says with its input missing |
| --- | --- | --- |
| `target` | `installation` | every field `null` — it is the answer to "which flag", so it survives a flag nobody can read |
| `dispatcher` | `liveness` | `kind: null`, never "production" under a state nobody read |
| `state` | `pause` | every field `null`, `paused` included, sourced `pause` |
| `heads` | `liveness` | `cards: null` and `observers: null`, never `[]` |
| `sprints` | `sprints` | `items: null`, never `[]` — an empty list would claim no sprint is inside a pipeline-wide pause |
| `cards` | `cards` | `items: null`, never `[]`. It does not need `sprints`: which cards exist is the listing's own answer, so an unreadable sprint board does not take the card list with it |

An unreadable pause flag is the `pause` source refusing, and its `reason` states the product's rule:
every production tick reads an unreadable flag as a freeze (`ProductionPause.load`) until repaired.
`paused` stays `null`. `ummanu backup create` treats an unestablished pause state as paused.

A durable file that parses but cannot be converted (a pause flag whose `stopped_worker` is `1`, a
production record whose `attempt_round` is `"not-an-integer"`) is also a refused source: conversions
happen inside the source read. A source read catches everything raised while reading and converting its
one document and returns a refused `Reading` with the cause's type and message. Assembling sections and
documents (`PauseSections`) is outside every such span, so a layer defect travels as itself. A
semantically corrupt flag gets its own reason (the tick still parses and obeys it), not the
unreadable-flag sentence.

**The commands are clients.** `ummanu pause drain`, `ummanu resume`, `ummanu pause-status` and
`ummanu pause-scope` call these operations, print the document, and map codes to exit status as
`ummanu web-run` does: `validation`/`not_found` → 2, `owner_conflict` → 3 (a `pause_conflict`),
`backend_unavailable` → 1. An installation whose config does not validate is `backend_unavailable`
(exit 1), the code every layer gives it.
With an explicit `--data-dir` and an invalid config, the two reads answer from the flag and dispatcher
state and report `installation` unavailable. `ummanu pause freeze` does not go through the layer and
keeps its own path.
