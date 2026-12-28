# Head runtime

A head runs on `local-pty`: `LocalPtyHeadRuntime` owns a supervisor, process group, PTY,
socket and journal. Profiles may set `runtime = "local-pty"` or omit the key. Old Orca records
remain readable as `orca-legacy`; they cannot launch a head or receive delivery.
The lifecycle boundary is in [Architecture](ARCHITECTURE.md#head-runtime-ownership), liveness in
[Head vitality](HEAD_VITALITY.md), and scope ownership and host reconciliation in
[Head scopes](HEAD_SCOPES.md).

## Worker and reviewer Docker guard

Reviewers inspect code and worker/CI evidence without running tests or any `ummanu check` form; the
role launcher enforces it for candidate and external Python. See [Testing](TESTING.md) for
admission, supported recovery and production activation preconditions.

The shared launcher puts a product-owned `docker` executable before native Docker in worker and
reviewer environments, login profiles included. It runs on the product's managed interpreter and
source: candidate code, interpreters and inherited guard bindings cannot select its implementation.
A missing or unexecutable guard, interpreter or native backend refuses the launch or command. A test
harness that scrubs the launch bindings but keeps PATH still reaches the guard and loses only the
heavy-operation exceptions. PO and dispatcher Docker paths are not guarded.

Every role the launcher builds an environment for runs gh and git without the owner's GitHub
login, so a head push or `gh` call fails authentication. `GH_CONFIG_DIR` names an empty directory and
`GIT_CONFIG_GLOBAL` a gitconfig holding only the owner's `user.name` and `user.email` and the product's
hooks path, both under `~/.local/state/ummanu/head-config`. System and inherited command-scope git config and
`SSH_ASKPASS` are dropped, `GIT_ASKPASS` is empty and git never prompts for credentials. Dispatcher
Git operations use the managed credential; the PO keeps the owner's environment. `ummanu doctor`
reports `head_env_github_login`, naming the role and file, when a worker or reviewer environment
resolves a `gh` login, or git reads a credential helper or URL rewrite there. It reports
`head_env_git_identity` when the owner's global configuration, its included files too, sets no
`user.name` or `user.email`: a head then commits under a guessed `login@host` unless the repository
sets its own.

Exceptions come only from the sprint's creation-only `local_run_exceptions`
([Control-host local runs](protocols/sprints.md#control-host-local-runs)). One immutable snapshot of the
card's project entries per head round serves both packet and launch, including an empty or unavailable
result; unbound and standing launches have none.

Heavy operations refuse before native execution with status 125 and a use-CI message unless the
snapshot grants the exact argv: `docker run|create|build`, `compose up|run|build`,
`container run|create`, `image build`, `builder build`, `buildx build` and `buildx b`. Spelling, order,
flag placement, values and empty arguments must match, without path or alias normalization. Unknown or
unresolved options grant no execution. Authorized commands retain argv, output and status. Arbitrary
plugins and additional heavy commands are not covered. Local broad tests must not require Docker;
report such a dependency on the card.

Explicit `docker rm|stop|kill` targets, including `docker container` aliases, must all carry
`ummanu.test-board=<positive decimal owner PID>` (ASCII digits, no sign, whitespace or leading zero)
and no `ummanu.production-board` key. Any production marker protects the container, even malformed or
beside a valid test label; the reserved value is `true`. Names, images, Compose projects and
missing/malformed labels confer no ownership. `runtime.container_labels` owns the label names.

The guard pins the endpoint that native flags, environment and context resolve, inspects the entire
target batch before effects and passes full IDs. Any unsafe or unresolved target refuses the
invocation. Force/volumes, stop timeouts, stop/kill signals and `--log-level` are supported; a global
short log level must precede removal. Unknown flags, combined short flags, ambiguous syntax and link
removal (`--link`, `-l`) refuse, as do named contexts with stored TLS material or TLS verification
overrides: use explicit `--host` and TLS CLI settings. Read-only calls and allowed cleanup keep native
output, status and signal handling.

Compose `down|rm|stop|kill` and every prune form (container, system, volume, image, network,
builder, buildx) refuse regardless of force, filters or global options. Refusals exit 125 with
`docker-guard:`; launch-boundary refusals use `role-env:`. This guards accidental commands in
trusted roles: absolute Docker paths, raw sockets and deliberate environment/PATH evasion are
outside the threat model.

## Supervisor progress journal

**Progress.** During an open turn the supervisor models the PTY screen, examines it every 0.5 seconds
and writes `provider.progressed` only for a normalized line not seen in that turn. Digit runs are
masked; spinner glyphs, whitespace, empty lines, colour and other non-text controls are not progress. At
most 4096 lines are remembered per turn; eviction does not make a still-visible line progress again.
Windows with no new line add their bytes and `folded_windows` to the next progress record or
`turn.finished`, whose `output_bytes` counts all turn output. A turn closes after the quiet window only
when the terminal holds no unread output, so a supervisor stall is not taken for the head's silence.

**Retention.** `journal.jsonl` is schema 1 JSONL with increasing sequence numbers, written only by the
supervisor. A record, newline included, is at most 1 MiB; a larger one is refused as
`journal_record_too_large` before disk or sequence mutation, without its contents. Nothing is truncated.
The active file is at most 8 MiB after every successful append. Before an append would cross that, the
file is atomically replaced by a retained set of original records: the first `run.started`, the current
incarnation's `scope.bound`, `run.started`, `drain.requested`, `run.stopping` and `run.exited`, and at
most 1 MiB of recent complete records. Older progress, inputs and turn boundaries may be evicted;
current terminal outcomes and launch-time attestation are never reconstructed. There are no archives:
active and staging files total at most 15 MiB, not counting an old file a reader still holds open.

Reopen and rotation refuse a duplicate current scope invocation, multiple starts on one binding,
substituted paths, symlinks, hard links and files outside owner-only regular-file permissions. A torn
or malformed journal is refused, not trimmed or converted into clean history. Released unrotated
schema-1 journals remain readable; one above 8 MiB is reduced on reopen, before the first append.

A failed journal write does not end a running head. What it means depends on the record:

- `scope.bound` and `run.started` refuse the launch: the head is stopped and the reason goes to
  `startup.error`.
- Every later record keeps its sequence number and original time, is held in memory and is retried
  every 5 seconds in sequence order, only into the file this supervisor left.
- Above 256 KiB of held records the oldest `provider.progressed` are dropped, then the oldest turn
  boundaries. Their sequence numbers stay unused, so readers see a gap. `input.accepted`,
  `drain.requested`, `run.stopping` and `run.exited` are never dropped.
- A delivery stays `in_flight` in `status`, and further input is refused as `input_in_flight`, until
  its `input.accepted` is on disk: an ended delivery is always in the journal.
- After the head ends, the supervisor keeps answering for up to 30 seconds while `run.exited` cannot
  be written. Then, or on a signal, it exits with an error and puts the exit facts in
  `supervisor.error` and its log.

`status` reports the last sequence as `journal_seq` and the last one on disk as
`journal_written_seq`; the supervisor's log says when writing stops and resumes. Held records are
lost if the supervisor itself is killed.

**Readers.** Journal readers return the retained records and report `partial_head` for an evicted prefix or
an interior sequence gap, distinct from torn, malformed and unordered. The run's first record is exposed
only as task, role, run ID and time, never command or proof.

An exit answers only for the current incarnation. PO wait also matches the launched head PID and start
sequence and refuses damaged evidence. A torn append is pending, within the caller's deadline, while the
exact PO supervisor lives; a supervisor gone without trustworthy exit evidence is an unavailable
terminal outcome.

Missing evidence is never proof. A retained start or exit above the captured sequence floor witnesses a
launch even if intervening progress was evicted. Admission refuses partial history, and vitality resets
its fold at every gap. Handoff and delivery recovery require every sequence above their floor: without
it, missing typed/submit evidence means unavailable, never nothing landed or permission to replay input.
With no record above the floor, only an intact tail containing the floor record proves the handoff has
not started.

### Refused journal recovery

A torn, malformed, foreign or substituted journal is retained as evidence. `ummanu head-status
--workspace PATH` reads the dispatcher's recorded head witnesses; it repairs no journal. Dispatcher
stop/recovery and the PO service's `stop_turn` verify the recorded HeadRun identity and scope generation
and require a recursive empty proof of the scope; `run.exited` alone cannot settle descendants. Failure
to prove ownership or emptiness leaves recovery unresolved.

After confirmed settlement a caller that allocates a fresh launch identity (the PO runner does) gets a
new run directory; one that retains a damaged run_id still receives the refusal. If the owning product
cannot allocate a fresh run, an authorized external operation must arrange the replacement after
confirmed scope settlement, preserving the damaged directory for audit. There is no journal repair, and
upgrade or host reconciliation neither cleanses the journal nor grants adoption. Never unlink or
truncate a live journal or start a new head beside an unresolved scope.

## Supported protocol and prompt contracts (CON-13 / CON-14)

`SupervisorClient.attach`, `resize`, `next_event` and `stream` and pushed output/dropped/exited events
are supported protocol surface; `LocalPtyHeadRuntime.attach` returns the connected stream. `next_event`
returns `None` for both timeout and closed stream, so lifecycle conclusions use status, launch identity
and journal evidence. The local-PTY socket path limit is 100 UTF-8 bytes (`protocol.SUN_PATH_MAX`),
distinct from the PO service's native 107-byte bound.

Prompts are trusted product-generated text or authorized operator instructions. Dispatcher handoffs
point at a task document (`NudgePointer.at_document`), pointer plus note at most 256 bytes;
`NudgePointer.line` validates nothing. Local-PTY delivery applies the 64 KiB input limit and promises
neither control-character validation nor bracketed-paste framing.
`agent_prompt_transport.prepare_agent_prompt` has that policy but no product caller.

## Production prompt handoffs

Prompt delivery types the line, waits for its echo turn to close, sends Enter alone and confirms
a turn took it. Interactive callers wait for completion. A production `advance_active` pass
shares one `HandoffBudget` of 4 seconds (`HANDOFF_WAIT_BUDGET_SECONDS`) across worker continuations
and reviewer launches; pending `PromptHandoff`s continue on later ticks.

- Each card gets the remaining allowance divided by the cards still to serve, charged by elapsed time;
  exhaustion grants no minimum or second offer. Admitted writes continue, and the next pass reads their
  result. A request cut off before admission has no effect.
- The journal sequence floor and opening time are persisted before any effect. No floor means no wake or
  typing in that pass. Each pass reads status and journal evidence above the floor. A typed line,
  accepted Enter or Enter in flight is never resent, and at most `SUBMIT_ATTEMPTS` submits occur. Spinner
  output proves no submission.
- A partial line closes delivery immediately; its drain stays owed on later passes, and confirmed stop
  precedes replacement. A journal window missing the floor, a changed incarnation or duplicate line
  returns `prompt_handoff_unestablished`, for caller recovery rather than retyping. Expired confirmation
  returns `prompt_typed_but_no_turn_started` with the head busy.
- Unfinished stages return `HEAD_BUSY` with `handoff_stage=settle|typed|submitted` and spend no busy or
  launch attempt.
- Only the exact-source provider cursor of the exact HeadRun proves progress. An unmoved cursor spends one
  attempt at each durable busy-schedule interval (30, 90, 210 seconds). Worker exhaustion reaches safe
  recovery, then identity-fenced replacement; recorded terminal debt, unavailable or unanswered recovery
  goes to confirmed stop before delivery, without calling recovery twice. The one return to delivery after
  recovery is persisted before the effect. Missing or foreign sources take existing terminal outcomes.
- Reviewer pending liveness is resolved before heartbeat grace, backoff, pending receipts or adoption.
  Before the first prompt an unavailable source is counted on the same schedule; exhaustion or a foreign
  source ends the launch through confirmed stop and relaunch, without spending a delivery attempt. A
  report or verdict already on the card wins.
- The worker is stopped, or a retained worker confirmed suspended, before a reviewer launch is raised and
  again before each later delivery pass.

Tick telemetry reports actual `handoff_ms` per card and bounded `{stage, subject, ms, allowed_ms,
outcome}` entries in `cards[].handoffs`; tick `handoff` carries allowance and elapsed cost. Card
`ms - handoff_ms` is non-handoff cost. `cards[].stages` splits the same total by effect site
(`dispatch/tick_telemetry.py`), with any remainder `unclassified`; handoffs stay inside their stages. Old
records without stage telemetry remain unknown.

## The runtime default

- Profiles: `HEAD_RUNTIMES=("local-pty",)` and `DEFAULT_HEAD_RUNTIME="local-pty"`. An absent
  profile key selects it. Any other name, including `orca-legacy`, refuses at registry validation
  with the profile ID and the fix: set `runtime = "local-pty"` or drop the key. No profile is
  silently rewritten; the shipped registry omits the key.
- Records: `RECORD_RUNTIME_WHEN_ABSENT="orca-legacy"`. A durable HeadRun without a runtime,
  or explicitly naming that one, loads and round-trips as legacy; `head-status` and the web show it.
  `build_head_runtime` raises `LegacyHeadRecordError` rather than launching or falling back. Unknown
  runtime names also refuse.
- Dispatcher ownership: cards and observers use owned git worktrees. A record with a legacy
  worker/reviewer/observer run, or a workspace under the Orca root which is not an owned git
  worktree, refuses launch, delivery, stop and teardown with `LegacyDispatcherRecord` before
  child execution or backend construction. The card is blocked with its record's reason and
  neither re-placed nor torn down. Legacy head status uses its PID heartbeat.
- Memory grants: a legacy runtime record is not `runtime_identity_malformed` for that alone. Grants
  depend on process liveness, with missing/stale identities denied as `runtime_identity_unbound` or
  `runtime_identity_stale`.

A standing-agent tick without a usable `local-pty` profile starts no head and exits 1: registry,
role routing, HeadSpec or command failures and unsupported runtime names all fail closed.
It stops no head, creates/closes no report and leaves `head_run.json` and `active_report.json`
unchanged. An existing supervisor finishes its turn; a later usable tick busy-skips or replaces it.

Read the last `automation-state/<agent>/runs.jsonl` entry under `UMMANU_STATE` (normally
`~/ummanu-data/automation-state`; aliases are in [Environment names](ENVIRONMENT.md), and recovery
guidance names the one the installation selected):
`action="no-supervised-head"`, `result="error"` and `error` give the cause, also written to
`journalctl -u ummanu-<agent>.service`. Any remaining `terminal_handle.json`, even empty, unreadable or
lacking a handle, refuses with `action="supervised-owner-conflict"` and exit 1. The tick neither deletes
it nor launches beside it; remove it only after confirming the pane-era head it names is gone.
`head_profile.json` and `terminal_generation.json` are historical evidence that ticks neither read,
rewrite nor remove. Legacy files receive no migration or automatic cleanup.

## Orca migration history

The Orca migration completed on 2026-09-25 (A20): the Orca backend, dispatcher/agent paths, pane
inventory, legacy launch-home fallback and host coupling are gone. `orca_binding` and old worktree roots
remain only for curator routing.
See git history at [5c8b7191](https://github.com/vladmesh/ummanu/commit/5c8b7191) for the criteria, checklist and evidence.
