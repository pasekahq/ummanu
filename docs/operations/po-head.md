# PO and interactive head operations

Part of the operator runbooks: [Operations](../OPERATIONS.md).

## The PO workspace

The product owner head runs with `DATA_DIR/po` as its working directory (`DATA_DIR` is `data_dir`
of `instance.yaml`). Install and upgrade materialize it in the `po-workspace` step; after
`role-skills` has delivered into it, `po-workspace-owner` hands the whole tree to the runtime user on
every root-invoked upgrade (symlinks and hardlinked files are not followed), so a skill root left
root-owned by an earlier run is repaired:

| Path | Content | On upgrade |
| --- | --- | --- |
| `AGENTS.md` | copy of `packaging/po-workspace/AGENTS.md` from the product checkout | rewritten |
| `CLAUDE.md` | the single line `@AGENTS.md` | rewritten |
| `NOTES.md` | the PO's local notes | created if absent, never rewritten |
| `.mcp.json` | Claude project MCP entry `po_memory` | only that entry reconciled |
| `.codex/config.toml` | Codex `[mcp_servers.po_memory]` | only that section reconciled |
| `.claude/skills/` | PO skills for Claude | `role-skills sync` |
| `.agents/skills/` | PO skills for Codex 0.154, which reads this root in its cwd | `role-skills sync` |

The MCP entries are the same stdio bridge as the [user-scoped ones above](../OPERATIONS.md#memory-access-from-claude-and-codex), written by the same
writers. The skills are the `po` role of `skills/manifest.toml`: `open-sprint`, `open-issue`,
`grilling`, `knowledge-doc`, delivered through targets whose root starts with `@po/`. A skill entry
`ummanu/open-sprint` reads the skill from the ummanu role's tree, so shared skills have one
source. `role-skills audit|sync` resolves `@po/` from the instance's `data_dir`, or `--data-dir`;
with no `instance.yaml` those targets are listed as unresolved and skipped.

`role-skills sync` removes a skill copy from a target root once no manifest declares that skill for
that root, but only a copy it can prove it delivered: one carrying the `.ummanu-role-skill`
marker it writes into every copy, or, for copies delivered before the marker existed, one whose
`SKILL.md` is byte for byte a version the manifest's repository shipped under that name. Other
directories in a shell root are never touched. `audit` lists pending removals under `retired`.

A delivered copy is the whole tree of its source. The marker lists the files `sync` wrote. `audit`
compares their bytes with the source and lists the differences under `drift`: `changed`, and
`dropped` for a delivered file the source no longer has. `sync` copies the first and deletes the
second. A file the marker does not list is not reported, and is deleted only with the whole copy when
the skill is retired. `__pycache__` is ignored. A copy whose marker has no list yet is `drift` until
the next `sync`. A skill directory that is a link to its own source is always in sync.

Check:

```bash
ls -la DATA_DIR/po DATA_DIR/po/.claude/skills DATA_DIR/po/.agents/skills
ummanu role-skills audit --instance INSTANCE
```

## The interactive head and its workspace

The owner's interactive head starts with `ummanu shell` and no alias:

```bash
ummanu shell                     # the registry's role_defaults.new_card head
ummanu shell --head codex        # any adapter or heads.toml profile id
ummanu shell --print             # cd DATA_DIR/interactive && <launch command>; starts nothing
ummanu shell --workspace DIR     # another cwd and Codex trust directory, without the persona
```

Without `--workspace` the head's cwd and its Codex trust directory are `DATA_DIR/interactive`, the
data dir of the selected installation (`UMMANU_DATA_DIR`, `UMMANU_INSTANCE`, the `--env-file`'s
instance, else the default instance). An explicit `--workspace` wins. The shell never materializes
the workspace: a missing one is refused, exit 2, with a message that names the path and
`ummanu upgrade`. The head registry comes from the same data dir (`DATA_DIR/heads/heads.yaml`); the product's
own registry is read only when `--workspace` is given and no installation resolves.

Install, upgrade and recover materialize it in the `interactive-workspace` step and hand it to the
runtime user on a root-invoked run ([The persona boundary](../ARCHITECTURE.md#the-persona-boundary)):

| Path | Content | On upgrade |
| --- | --- | --- |
| `AGENTS.md` | the shared part `packaging/interactive-workspace/AGENTS.md` from the product checkout, a separator, then the personal part `INSTANCE/persona/AGENTS.md` byte for byte (the shared part alone when that file is absent) | rewritten |
| `CLAUDE.md` | the single line `@AGENTS.md` | rewritten |
| `.sources.json` | the digests of both parts and of `AGENTS.md` | rewritten |

The persona lives in two places, and neither is this directory: the shared role contract in the
product (changed by a product card), the owner's part in the live root's `persona/AGENTS.md` (changed
by a PO operation and `ummanu config check`, exported with the snapshot). Edits made here are
overwritten by the next upgrade, which reports `changed` whenever either part changed and
`unchanged` otherwise. No other head's workspace and nothing under `~/.claude` receives the persona.

The legacy `instance.yaml` fields `persona.name` and `persona.style` still validate but are ignored;
they do not affect these instructions. `host.orca_repos` also remains accepted and ignored for
compatibility: it does not create, check or remove Orca registrations.

`ummanu doctor` and `ummanu status` print one line for it, and `status --json` carries it under
`installation.interactive_workspace`:

```text
interactive workspace: DATA_DIR/interactive (shared sha256:<12 hex>, personal sha256:<12 hex>|absent)
```

A workspace not yet materialized reads `(absent; ...)`, one edited by hand since reads
`AGENTS.md differs from its sources`; both name `ummanu upgrade` as the repair.

## PO head sessions and turns

`ummanu.po.runner` runs the PO head headless, without a head runtime. A **session** is one
conversation with one CLI (`claude` or `codex`), one model and one reasoning effort, with `DATA_DIR/po` as cwd. A **turn**
is one CLI process with full permissions (`--dangerously-skip-permissions`,
`--dangerously-bypass-approvals-and-sandbox`), in its own systemd scope, with the owner's message on stdin:

| CLI | turn 1 | later turns | final answer |
| --- | --- | --- | --- |
| Claude | `claude -p --output-format json --session-id UUID` (UUID chosen at session creation) | `--resume UUID` once a turn completed; before that `--session-id UUID` again | `result` of the JSON result object |
| Codex | `codex exec --json -C DATA_DIR/po -` | `codex exec resume THREAD_ID -` (`thread_id` from turn 1's event stream) | the `-o` file |

**Effort.** Every turn carries the session's effort: Claude `--effort LEVEL`, Codex
`-c model_reasoning_effort=LEVEL` (both checked on Claude Code 2.1.280 and Codex 0.155.1). A new session's
effort is always explicit (`po/models.py::require_explicit_effort`, used by the web, the PO service and
the runner). `default` survives only as the stored value of sessions opened before that rule (every
session from before efforts existed, and later ones opened on `default`): they still resume with no flag,
so the CLI runs with its own configured effort, and the pages say their effort is `not set`.

**Resolved model.** Each settled turn records the model the CLI actually ran (`po_turns.resolved_model`),
e.g. `claude-opus-5-5` for `opus`. Claude: the first key of `modelUsage` in its JSON result — the
session's own model; subagent models follow it (`claude-opus-5-5[1m]` is the long-context variant, kept
as reported). Codex: its `--json` event stream names no model, so it is the `model` of the last
`turn_context` in the thread's rollout, `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-THREAD_ID.jsonl`. A turn that reported nothing (no result object,
no rollout) keeps `null`; the session reads show the latest turn's non-null value.
**Environment.** A turn gets the `po-serve` environment (HOME, auth, `UMMANU_*`, `TA_*` kept) with
the directory of the interpreter running `po-serve` (the product runtime, `/home/dev/ummanu/.venv/bin`
on prod) first on `PATH` and the product source it imports first on `PYTHONPATH`. So `python3 -P -m
ummanu ...` and `ummanu ...` from the PO workspace run the product, not the system Python.
`PoRunner.turn_environment()` computes it for every turn and re-run; an explicit `env=` replaces it.
A codex turn runs with `CODEX_HOME` set to the pipeline heads' home (`resolve_codex_home` over the data
dir, normally `DATA_DIR/codex-home`), whatever the service environment says. Without a login there a
codex session is refused at create; `ummanu doctor` prints the PO service's codex home (`po codex home:`).
Check, as the runtime user from `DATA_DIR/po` (prints the service interpreter, then `ok`):

```bash
BIN=$(dirname "$(tr '\0' '\n' </proc/$(systemctl show -p MainPID --value ummanu-po.service)/cmdline | head -1)"); echo "$BIN"; env PATH="$BIN:$PATH" sh -c 'python3 -P -m ummanu --help >/dev/null && ummanu --help >/dev/null && echo ok'
```

Board store tables (revisions `0008_po_sessions`, `0009_po_requests`, `0010_po_session_close`,
`0015_po_effort_resolved_model`):

| Table | Holds |
| --- | --- |
| `po_sessions` | id, cli, model, cwd, created_at, state (`open`/`closed`), the CLI's session id, `closed_at` and `closed_by` (set exactly when closed), `effort` (always an explicit offered one for a new session; `default` only on sessions opened before that rule, which resume with no effort flag and read `not set`) |
| `po_turns` | session, seq, started/finished, `running`/`completed`/`failed`/`interrupted`, stdout path, pid, process identity, reason (why it failed or was interrupted; on a re-run turn, why it was re-run), `resolved_model` |
| `po_feed` | the owner's messages and the agent's final answers only; no tool calls, no reasoning |
| `po_requests` | each /po form request id: operation (`po_session_create`, `po_send`, or `po_sprint_session` for a resolver's session, since 0016), fingerprint of its inputs, the session and, for a send, the turn it made |

A partial unique index allows at most one `running` turn per session; the PO service keeps a second
message queued until the running turn ends ([The PO service](#the-po-service)). Different sessions run
turns in parallel.

**Close.** `PoStore.close_session(session, actor)` locks the session row and, in one transaction, sets
`state = 'closed'`, `closed_at = now()` and `closed_by`; the CHECK `po_session_closed_iff_audited`
refuses a closed row without both. A running turn refuses the close (`TurnInProgress`) and writes nothing;
closing a closed session answers it unchanged with its first `closed_at`/`closed_by`. A send into a closed
session is refused in the transaction that would create the turn (`SessionClosed`): no turn, feed entry,
request row or process. A replay of a send made before the close still answers its turn. Nothing is
deleted and a closed session is not reopened; its feed and raw output stay. Check:

```bash
sudo docker exec ummanu-board-store-postgres-1 psql -U ummanu_read -d ummanu -c "SELECT session_id, state, closed_at, closed_by FROM po_sessions ORDER BY created_at DESC LIMIT 10"
```

Raw output of a turn is in `DATA_DIR/po-runs/SESSION/turn-NNNN.{prompt,stdout,stderr,last-message}`,
outside the workspace. A non-zero exit, or no final answer, makes the turn `failed`; `reason` names the
exit status and quotes the stderr tail.

**Stop** stops the turn's scope and marks it `interrupted`. The session continues with
resume. A Codex turn stopped before its event stream named a `thread_id` leaves no id, and the next
turn starts a new Codex thread. A Claude session whose turns were all stopped or failed may or may not
have a saved conversation: the next turn uses `--session-id`, and if Claude answers
`Session ID UUID is already in use` the same turn is relaunched with `--resume`. Both attempts' output
is appended to the turn's files.

**Missing Claude conversation.** Claude can lack a session's conversation: its own cleanup removed the
file, or the session moved to a new conversation and its first turn there was stopped before Claude saved
it. Claude then answers `--resume` with `No conversation found with session ID: UUID`, and the same turn is
relaunched in a new conversation with a new id. Its prompt begins with the session's recent feed, bounded
as after a provider refusal; the rest of the old conversation is not carried over. The journal of the PO
service names both ids. A session restored from a checkpoint is not relaunched this way.

If the process of a turn starts but cannot be recorded in the store, its scope is stopped and the turn
is `failed`. If the store does not answer at all, the row stays `running` with no pid until the PO
service's recovery pass re-runs it, in the same service run or at its next start.

## The PO service

`ummanu-po.service` (`ummanu po-serve --instance INSTANCE`, `Type=simple`, `Restart=always`, the
runtime user, the web unit's environment) is the one owner of PO turns: it holds the installation's only
`PoRunner`, and every turn process runs in its own systemd scope bound to it (`BindsTo=`,
[Head scopes](../HEAD_SCOPES.md)). It has no `PartOf=`/`BindsTo=` tie to
`ummanu-web.service`, so **a web restart touches no turn**: a running turn finishes and its answer
reaches the feed. `reconcile apply` and `upgrade` install and enable it with the other catalogue units,
doctor lists it, and `host.components.po.enabled: false` opts out (then no PO turn runs anywhere). The
service takes an exclusive lock, `DATA_DIR/po-service/service.lock`; a second `po-serve` on the same data
dir refuses to start.

**Queue.** The service rejects blank messages and messages containing a NUL character before
it reserves the request id or writes a queue file. A corrected message can use the same request id.
A message is one file in `DATA_DIR/po-queue/` (`<time_ns>-<pid>-<n>.json`: `session_id`,
`text`, `request_id`, `source` — `web`, `dispatcher` or `po-service` — and `queued_at`, plus the
`card` facts of a dispatcher input and, for an operation card, the service's production rights `note`
that the turn's prompt ends with), written to a temporary name, fsynced and
renamed before the submitter gets an answer. The service takes inputs oldest first per session and runs
one turn per session at a time; a message for a busy session waits in the queue, neither refused nor lost,
and sessions run in parallel. An input leaves the queue only after its turn row exists (`claim_turn`
under the input's request id), so a crash between the claim and the removal is answered by the same turn
on the next hand-over and creates nothing. An input that can never become a turn (session gone or closed,
request id taken by something else) moves to `DATA_DIR/po-queue/refused/` with its `reason`. A session
with queued messages refuses a close (409). Queued messages survive any restart of either service. A
`backup create` archive, core and full, carries `po-queue/` with `refused/` (the in-flight temporary dot
files stay out), and `restore` puts them back. Every queue write takes the PO recovery target lock, and
the board checkpoint carries the queue as inert data only ([PO queue capture](../RECOVERY.md#po-queue-capture)).

**Request ids.** One check, `PoService._reserve`, decides every request id, for `submit` and
`create_session` alike (and any later operation that takes one), under the lock that serializes them. An
id belongs to one operation with fixed inputs from the moment it is acknowledged, wherever it is recorded:
a `po_requests` row, a message pending in `po-queue/`, or a message set aside in `po-queue/refused/`. The
same operation with the same inputs is a replay; anything else is 409 `request_conflict`. So a session
create can never take the id of a message still waiting in the queue.

**Endpoint.** The Unix socket `DATA_DIR/po-service/po.sock` (mode 0600 in a 0700 directory): one JSON
request line, one JSON answer line, ops `submit`, `create_session`, `sprint_session`, `stop_turn`,
`close_session`, `rename_session`, `status` and `restart` (`ummanu.po.client`). The web is only a client: it reads the
store and the queue directory and sends every write here. The service runs a request only once its
whole line arrived.

**Accepted is accepted.** A message is accepted when its queue file is written, a session when its
`claim_session` commits. From then on the service answers "accepted" from what it knew at that moment —
the message queued under its id, or the session — even if a later step (the hand-over to a turn, the
lookup of the turn it became) fails; that lookup only adds detail. A failure *during* the accepting write,
which may have landed, is `outcome_unknown`. One wrapper in the service (`PoService._answer_id_operation`)
applies this to every operation that takes a request id.

**A refused form keeps its request id**, so sending it again is a replay of whatever the first attempt
did, never a second message or session. Only refusals marked, where they are raised, as having written
nothing (`data.nothing_written`) get a fresh id:

- nothing reached the service (no socket, connection refused, the send failed before the line ended):
  503, `the PO service is not running ... nothing was sent or written`;
- the input was refused before its id was reserved (empty text, a model or effort not offered, an unknown
  CLI): 400;
- the id already belongs to another request: 409 `request_conflict`;
- the session is unknown or closed: 404, 409 `session_closed`.

Everything else keeps the id: a lost or late answer (`the PO service may have accepted this message;
sending again with the same form is safe`, `data.reason = outcome_unknown`), a store that failed, any
unexpected error. A lost answer to a stop or a close says repeating it is safe (both are idempotent).
The web never starts a turn itself.

When the store cannot read the form's own page either, the answer is a page with the refusal and the
same form alone: its request id, text, images or title.

**Turn environment.** Every turn process gets `UMMANU_PO_SESSION=<session_id>` beside the product
runtime's `PATH`/`PYTHONPATH`, on its first launch, a re-run and a relaunch alike. `sprint create` inside
a turn takes it as the default of `--po-session`, so the sprint records the session that opened it.
Beside it, `UMMANU_PO_REQUEST=<request id>` names the input the turn answers (read from `po_requests`
for that turn, so a re-run names the same one; unset when the input carried no request id, and never
inherited from the service's own environment). `task create --role po` inside a turn records both as
the card's origin, and the card's result comes back to that session when it settles
([Protocols](../protocols/po.md#po-delegation)).

**Session title.** `po_sessions.title` (0019) is a readable name, null for an untitled session. The owner
sets it from the session page (`POST /po/sessions/ID/title`, field `title`); the PO sets its own with
`ummanu po rename --instance I --title TEXT [--session ID]`, whose `--session` defaults to
`$UMMANU_PO_SESSION`. Both go through the service's `rename_session` to `PoStore.set_title`, the one
rule: trimmed, one line (no C0/C1 control character), at most 120 characters; empty clears it. It carries
no request id and writes no `po_requests` row: a repeat sets the same value. A closed session may be
renamed. The resolver titles a sprint's new session with the sprint's ref (`sprint:<N>`). The CLI prints
`{"kind": "po_session_renamed", "session_id", "title"}`; a refused title or an unknown session exits 2, a
service that did not answer 1, as `web-run` does.

**A sprint's session (the resolver).** `sprint_session(sprint_ref, request_id)` answers the live PO session
of a sprint ([Protocols](../protocols/po.md#the-sprints-po-session-and-productions)). The session the sprint
recorded, while it exists, is open and is busy or within `po.context_budget_bytes` (default 262144), is the
answer and nothing is written. Otherwise the service **re-seeds**, once: it opens a fresh session (the old
one's CLI, model and effort, or the new-session form's defaults when the old row is gone), queues as its
first input a seeding message of at most 16384 bytes, or half the context budget if that is less (the
sprint, why the session was opened, the instruction to read `NOTES.md` in the workspace, the standing owner
decisions in full, and excerpts of the observer resume, the sprint's why-document from
`state/knowledge/decisions/` and the old session's last answer), comments on the sprint as `po-service`
(`the PO session <old or none> no longer exists; opened <new> seeded with ... and NOTES.md`, or `is closed`,
or `PO context rollover <old> -> <new>`) and records the new id as the sprint's `po_session`, in that order.
The seed input is queued with `source: po-service`. Resolves run under the service lock, so concurrent
resolves of one sprint open one session; a repeat of the same request id opens nothing and finishes whatever
a failed attempt left. Check:

```bash
ummanu sprint show --ref sprint:ID | jq '{po_session, allowed_productions}'
ummanu sprint show --ref sprint:ID | jq '.comments[] | select(.body | test("no longer exists|is closed; opened|PO context rollover"))'
```

**The dispatcher, a second source.** The dispatcher submits `decision` and `operation` cards
([Protocols](../protocols/tasks.md#decision-and-operation-cards)) through the same socket: one `sprint_session`
and one `submit` with `source: dispatcher` per claimed card, under request ids derived from the card
ref and the claim attempt. It repeats an unanswered request with the same id on its next tick and
never starts a turn itself. After the submit it reads only the store (`po_requests` for the turn its
input became, `po_turns` for that turn's state) and the queue directory (an input set aside in
`po-queue/refused/` Blocks the card), never the service. The input is queued like any other, so it
waits behind the sprint session's seed or a running owner turn. A card the PO handed to the owner
(`task handover`) waits instead of Blocking; each owner comment on it becomes one follow-up `submit`
(`owner_request_id`, `owner_submitted` on the record). Check what it did for a card:

```bash
jq '.records["REF"].po_submission | del(.text, .owner_text)' DATA_DIR/dispatcher/production-state.json
```

**Production rights.** Each dispatcher `submit` carries the card's facts (`card`: `card_ref`, `kind`,
`touches_production`, `sprint_ref`, `input`), and the service evaluates an operation card's own input
against its sprint's `allowed_productions` when it queues it ([Protocols](../protocols/tasks.md#production-rights)).
This is the only place the rule is evaluated, and it refuses nothing: every operation is queued as a
normal PO turn, with the service's `## Production rights (the PO service)` section after the card's text
(the `note` of its queue file; the turn's prompt and the `/po` feed show it). An operation touching `none`
or an allowed production says the sprint allows it and runs with no confirmation. Any other production
goes to the PO to decide under the owner's standing rule (ummanu production by default; others only as
agreed at sprint planning). The journal says:

```text
ummanu po: <card> queued for the PO to decide: touches production <p>; sprint <ref> allows [<list>]
```

The PO then either records the allowance (`sprint allow-production --role po`, audit kind
`production_allowed`) and runs the operation in the same turn, or hands the card to the owner with `task
handover`, like any card it may not decide. The service never hands a card over itself. The owner's answer
on a handed-over card (`input: owner_answer`) is queued without a rights section: the owner decided. Missing
facts, an operation naming no production and a sprint the service cannot read are refused `unavailable`:
nothing is queued, the dispatcher repeats the submit each tick (`po-service-unanswered`), and the journal
says `ummanu po: dispatcher input <id> not queued: <what is missing>` or `ummanu po: <card> not
queued: sprint <ref> cannot be read for its allowed productions (...)`. Check a card and its sprint:

```bash
ummanu task show --ref REF | jq '{touches_production, waiting_owner}'
ummanu sprint show --ref sprint:ID | jq '.allowed_productions'
journalctl -u ummanu-po.service | grep -e 'queued for the PO to decide' -e 'not queued'
```

**Service start.** Every turn left `running` is looked at once:

- its recorded process still alive (same PID and identity, not a zombie): killed first, then as below;
- no re-run recorded yet: **re-run once**. The reason `re-run: the PO service restarted while this turn was
  running` is written on the running row (`PoStore.mark_rerun`) and stays on it when it completes; the
  same prompt goes to the same conversation: Claude `--resume` once a turn of the session completed, else
  `--session-id` and, when Claude says the id is in use, `--resume`; Codex `exec resume THREAD_ID` when the
  interrupted attempt named its thread, else a new `exec`. Its output is appended to the same turn files;
- already a re-run (the reason is set): settled `interrupted` with `the PO service restarted again during
  this turn's re-run; not re-run a second time (it was re-run because: ...)`.

A turn the owner stopped was settled `interrupted`/`stopped by the owner` by the stop and is never re-run.
The re-run allowance is spent (`mark_rerun`) only after everything the re-run needs is loaded — the
owner's message from the feed, the session, the prompt file; a store that fails before that leaves the row
untouched for the next pass. A re-run that cannot be prepared for good (no owner message) is settled
`failed` with the reason; one whose launch fails after the allowance is settled `failed` (`the re-run did
not start: ...`), by the next pass if the store did not answer the first time. Recovery counts as done
only when every `running` row has a process under this service or is settled; until then it is retried,
first after a second and then doubling up to 30 s (journal: `still running without a process; recovery
retries in Ns`), and the sessions of those rows take no queued input while every other session goes on.
So a restart of the PO service costs at most the turn it interrupted, re-run.

**Upgrades never kill a running turn.** The PO itself runs `ummanu upgrade` inside a turn. The `po`
step of `ummanu upgrade` asks for a restart when the service's process inputs moved (product code or
dependencies, bundled schemas, the unit file) or its **process receipt** does not match the checkout,
and the service decides by one rule
(`PoService.request_restart`): idle, it exits at once and `Restart=always` starts the new code, which the
step waits for (`restarted ummanu-po.service while idle`); busy, it starts no queued
turn (new messages keep queueing) and exits by itself as soon as its running turns settle — the step reports `PO service restart
deferred: N turn(s) running` and does not fail. The request is the marker `DATA_DIR/po-service/restart-pending`;
the next process removes it at start. A stopped service is started.

**Process receipt.** This run's pull delta alone cannot tell whether the service runs current code: the
dispatcher's release fast-forwards the checkout before the PO runs `upgrade`, so the pull is empty.
Like the web and memory services, the service is bound to what it was started on. Each process
writes `DATA_DIR/po-service/process-receipt.json` at start, before it removes the
restart marker and takes the queue: its pid, kernel start ticks and systemd `INVOCATION_ID`, and the
checkout it runs from — product revision and the sha256 of the tracked product source, dependencies and
bundled schemas, computed as for the web and memory receipts — and the sha256 of its installed unit file,
left out when the process cannot read it. It is one private (0600) atomic
replacement, so a new process generation replaces the previous one's; no backup carries it. The `po`
step asks for a restart when the receipt is missing (`the PO process receipt is missing`), belongs to
another generation (`... belongs to a different process generation`), or names another revision or
digest (`the PO process receipt is stale: product revision A -> B; ...`); with a matching receipt and no
other reason it answers `unchanged` with `PO process receipt verified: pid N, revision R, ...`. A process
not started by systemd writes none (journal: `no process receipt was written`). The `verify` step
reports the receipt too: a current one is named, a non-current one fails the upgrade unless a restart is
pending (`PO service restart pending: ...`, the deferred case), and an uninstalled or stopped unit is
named as not checked. Check:

```bash
systemctl status ummanu-po.service
journalctl -u ummanu-po.service | grep 'ummanu po'   # recovery, re-runs, set-aside inputs, deferred restarts
ls -l DATA_DIR/po-queue/ DATA_DIR/po-queue/refused/ DATA_DIR/po-service/
jq . DATA_DIR/po-service/process-receipt.json                # compare .process.pid with MainPID
cat DATA_DIR/po-queue/*.json                               # what waits, oldest first by name
sudo docker exec ummanu-board-store-postgres-1 psql -U ummanu_read -d ummanu -c "SELECT session_id, seq, state, reason FROM po_turns WHERE state <> 'completed' OR reason IS NOT NULL ORDER BY started_at DESC LIMIT 10"
```

## The PO head in the dashboard

`/po` is a client of the PO service ([The PO service](#the-po-service)): its pages read the board store
and the queue, and every create, send, stop and close goes over the service's socket. `ummanu
web-serve` builds no runner and recovers no turn. `/po` is behind the front's password like every other
page. Routes: [Protocols](../protocols/web.md#routes).

**The page.** `/po` lists open sessions, newest activity first, and opens a new one with a CLI, a model from
the list below and a reasoning effort (the CLI's first offered one preselected; there is no `CLI default`
option). A create with no effort or `default` is refused on the form with the offered list, and nothing is
opened. A row's link is the session's title, with its first owner message under it, or without a title the
start of that message (whitespace collapsed, at most 80 characters with `…` when cut, plain text; `no
message yet` before the first message), then its last activity (the latest of creation, any turn's start or
finish, and any feed entry), the model — the one its last turn reported (`claude-opus-5-5`, said `Opus
5.5`), else the one it was opened with, the CLI beside it and the exact id on hover — its effort (bars and
the word; `not set` for a session stored with `default`), state, whether a turn runs, the short session id
and a `close` button. The panel links to `closed sessions (N)`, `/po?closed=1`, which lists closed sessions
the same way with their `closed_at` instead of state and turn, and links back to the open ones. A session
page names its model and effort beside its title and shows the owner's messages, the PO head's final answers
and each turn's state (`running`, `completed`, `failed` or `interrupted` with its reason), newest first,
under a message box (Enter sends, Shift+Enter inserts a newline; the form goes out once until its turn
updates the page; a send during an image upload waits for it, and is taken back when the message is
changed meanwhile or an image is lost). **Every control is one row under that box, never at the end of the feed**, which the
newest-first order puts behind the whole scroll: `send` opens the row, and at its far end, set apart from
`send`, come `stop turn` while a turn runs, `close` while none does, and `new session` always. `close` and
`new session` are forms of their own and HTML has no nested form, so they stand beside the message form and
`send` reaches it by `form="po-send"`. `close` posts to `/po/sessions/ID/close` as actor `owner` and returns
to `/po`; pressed while a turn runs (from a list row) it renders the session refused (409) and closes
nothing. `new session` posts the `/po` form's own route, `POST /po/sessions`, with the CLI, the model and
the effort of the session being read and the page's request id suffixed `-new-session` (one id belongs to
one operation, so the create never takes the id the message box carries); it opens a second session and
leaves this one exactly as it was — sessions run side by side, and nothing here closes one. A pair the
installation no longer offers is refused the way the `/po` form's create is, on `/po`, with the list of what
it does offer. A closed session's page stays readable, says `closed AT by owner`, and has no message box, no
`send` and no `close` — only `new session`; a message posted to it anyway is refused (409 `session_closed`).
The running-turn count counts turns, whatever their session's state. The PO head's answers are rendered
server-side as a safe Markdown subset (headings, emphasis, code, lists, quotes, rules, `http(s)`/`mailto`
links; the text is escaped first, so raw HTML shows as text); the owner's messages are shown as typed. While
a turn runs or a message is queued the page polls `/po/api/sessions/ID` every 3 seconds and updates in place
when the turn ends or the queued message starts. A message sent while a turn runs is queued: it shows at the
top of the feed marked `queued` and becomes the next turn when the running one ends. Each form carries a
request id minted when the page was served. It belongs to one operation with fixed inputs,
installation-wide: `po_requests` binds it to a session create (CLI, model and effort; a `default` effort is
left out of the fingerprint, so an id recorded before efforts existed still binds the same inputs) or a send
(session and the exact text), and is written in the transaction that creates the session or the turn.
Sending the same form again answers with what it made — the session, the message still queued, or the turn
running, completed, or failed with its reason even when its CLI never started — and writes and launches
nothing. The same id reused for anything else is refused (409 `request_conflict`). A queued message has no
request row until its turn is claimed; its id is bound by the queue file meanwhile. The dashboard's pipeline
strip shows only the number of running PO turns with a link to `/po`; it needs no token, and a PO store that
does not answer hides the number.

**The `po` section.** `instance.yaml`:

```yaml
po:
  executor: builtin
  models:
    claude: [claude-opus-5-6]
    codex: [gpt-6-astra, gpt-6-sol, gpt-5.6-terra]
  efforts:
    claude: [high, low, medium, xhigh, max]
    codex: [high, low, medium, xhigh]
```

`executor` says who answers the `decision` and `operation` cards: `builtin`, the default, or `external`
([External PO clients](external-po.md)). Under `external` the PO service and `/po` keep running: the owner talks to
the PO in its sessions as before, the PO finishes the cards it had already taken, and an open session still
gets the results addressed to it. Every other card waits for the client ([The external
executor](../protocols/tasks.md#the-external-executor)).

Without `po.models` or `po.efforts` the product default is exactly the lists above. The first entry per CLI is
preselected in the new-session form: `claude-opus-5-6` and `high` when Claude is chosen, `gpt-6-astra` and
`high` when Codex is; a model id is shown as people say it (`claude-opus-5-6` is `Opus 5.6`), the id stays
the posted value. A CLI left out keeps its default; an empty list offers that CLI nothing. Creating a
session with a CLI, model or effort outside the list is refused (400), and so is a create with no effort or
`default`: a listed `default` is dropped from the offered efforts. A sprint's session opened by the PO
service reuses the previous session's CLI, model and effort, taking the CLI's first offered model instead
when that one is no longer offered and its first offered effort when that one is `default` (or no longer
offered), and with no previous session opens at the form's preselection. `new session` on a session page
sends that session's effort, or for a `default` session the CLI's first offered one, and says so beside the
button. The lists are read on every request, so an edit needs no restart.
