# Memory and knowledge protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Memory

Facts are stored flat as `memory/facts/global/<slug>.md` or `memory/facts/<project-id>/<slug>.md`, one
distilled markdown record per fact. The curator is the writer role; other agents read through
`memory_search`, `memory_get` and `memory_list`.

```bash
python3 -P -m ummanu memory verify --instance INSTANCE
python3 -P -m ummanu memory propose --instance INSTANCE --actor ACTOR \
  --scope SCOPE --slug SLUG --file FACT.md
python3 -P -m ummanu memory commit --instance INSTANCE --actor ACTOR --propose-id ID
python3 -P -m ummanu memory supersede --instance INSTANCE --actor ACTOR \
  --scope SCOPE --slug SLUG --file FACT.md --supersedes OLD-ID
python3 -P -m ummanu memory move-scope --instance INSTANCE --actor ACTOR --from DIR --to SCOPE
python3 -P -m ummanu memory reindex --instance INSTANCE
```

A project scope is `project:<id>` with the id of a registered project binding, in the machine
identifier grammar `[a-z0-9][a-z0-9-]*`; `propose` refuses any other spelling and `commit`, `supersede`
and `move-scope` also refuse an id the registry does not hold. `move-scope` moves every fact under one
canon directory into such a scope with its bytes unchanged, all or nothing, and refuses when a fact id
already exists in the target; `ummanu doctor` names each stored scope directory outside the grammar.

Write authority is split. `propose` stages a fact in the curator inbox
(`<data_dir>/memory/.staging/<propose-id>`) and touches no canon; `commit` and `supersede` write
`state/memory` of the live root as files, without Git, all or nothing ([Recovery](../RECOVERY.md#writers));
their `commit` field is the canon's content revision. **Proposer** roles: `curator`, `ummanu`, `operator`,
`butler`. **Canonical writer** roles: `curator`, `ummanu`, `operator`. A butler's `commit` or `supersede` is
refused with a permission error saying butler proposals await curator review. Every actor except `ummanu`
and `operator` may use only a `source` of its own role, so a butler proposal stays butler-sourced through
commit. An actor commits its own proposal; a `ummanu` or `operator` actor may commit anyone's.

`curator memory-write` reuses a saved proposal only when the input file contents and write options
match. A duplicate slug remains a validation error from the writer, with `same_content` indicating
whether the prepared fact matches the stored bytes under the writer lock. Only a match lets the
curator report `op: skip`. To replace a card, choose a new slug and pass `--supersedes OLD-ID`, or set
`supersedes` in the fact file's frontmatter; the option overrides the key. A named fact that does not
exist refuses the write.

Writer operations require an actor and go through the journal protocol; direct edits bypass the audit
trail. `reindex` changes only the derived index and must not overlap another index writer. Model and
dimension come from instance configuration.

The memory service checks for changes from the start of each successful indexing pass. A fact written
during startup is picked up on the next poll. If the model or index cannot load, the service retries
at the same interval without waiting for another write.

Facts whose owner needs product-owner judgment use the `review:po` scope
(`state/memory/facts/po-review`): a triage basket, not operational truth. Entries carry the
`pending-review` tag, their source sprint/session and candidate project scopes. Interactive PO, curator
and retro identities may read it; worker, reviewer, observer and steward grants never do. The PO reads it
with `scope=review:po` and publishes the resolved fact into `global` or `project:<id>` with
`supersede`, atomically removing the review entry.

Curator input is a bounded, two-phase batch protocol. Each source is routed from the selected
instance's project registry before selection: a normalized descendant of one registered `repo` routes to
its canonical `id`; an optional safe `orca_binding` adds that binding's Orca workspace tree
(`<workspaces root>/<orca_binding>/...`), which still routes a recorded cwd after the per-card worktree
is removed; optional absolute `curator_roots` name ad-hoc historical checkout trees (curator input
only, no execution authority). Exact directory boundaries and an unambiguous route are required; empty,
relative, unreadable, malformed, unregistered or ambiguous paths are `unknown`; installation-wide
sources are `global`. An observer workspace `workspaces/observers/sprint-<token>` restores the
`sprint:` prefix before consulting the board: one registered reservation routes to that project;
multiple distinct registered reservations route to `review:po`; malformed, duplicate or unregistered
sets are `unknown`.

Harvest, precheck and advance share one cursor-settlement transaction: a curator-local advisory flock
serializes `watermark.json` and `pending.json` (released by the OS if its holder exits).
`harvest --project <canonical-id|unknown|review:po>` filters routes before taking the deterministic bounded
prefix; omitting `--project` means all backlog. A pending batch records and signs its selector, so a
retry or advance with a different selector fails closed.
`curator backlog [--project <canonical-id|unknown|review:po>] [--json]` reports only aggregate route/head
metadata (session, signal-turn and memory-file counts, timestamp bounds); for a selected project with
no pending batch and baseline-valid cursors, JSON also carries `cutoff.id` and `cutoff.cursor_count`.
It creates no pending record and moves no cursor.

A selected batch with turns or memory is written as a versioned pending record bound to the current
curator workspace/run/session identity and selector; a retry replays it exactly. A scan that classified
only complete non-emitting records advances those cursors atomically without writing `pending.json`.
Advance accepts only the fact-bearing pending form, verifies its identity and each source's starting
cursor, then moves only the listed cursors. Line-based watermarks stay readable until a source advances
to a byte cursor; unversioned, stale, foreign, corrupt or cursor-only pending data is never guessed,
rewritten or advanced. The watermark moves before the pending record is removed, so a record whose
every cursor the watermark already holds is a settlement killed in between: the next harvest, precheck,
advance or baseline with the same `batch_id` only removes it. A row-limited scan records the complete
non-emitting or oversized records it classified, so noise prefixes cannot stall a source. A complete
line that is not a JSON object, or whose message is not an object, is skipped the same way, and
`runs.jsonl` gets one `malformed-transcript` record with the file and the number of skipped lines; half
of a split emoji becomes U+FFFD. An incomplete trailing JSONL record is
source-local: that cursor stays at its last complete record while other safe records settle, and the
partial source is reported and retried after its writer completes the row. Precheck takes the
transaction nonblocking; contention returns the dedicated `102` defer result, which the gate answers
successfully without dispatch or cleanup.

### Project baseline settlement

`python3 -P -m ummanu automations curator baseline` settles existing curator input without running the
curator, changing its schedule or writing facts. It takes one registered canonical project id,
`unknown` or `review:po`, an explicit actor, a non-empty one-line reason, and exactly one evidence identity:

```bash
python3 -P -m ummanu automations curator backlog --project PROJECT --json
python3 -P -m ummanu automations curator baseline \
  --project PROJECT --actor OPERATOR --reason 'reviewed historical backlog' --cutoff-id CUTOFF_ID

# The same audited flow settles manually reviewed multi-project observer input.
python3 -P -m ummanu automations curator backlog --project review:po --json
python3 -P -m ummanu automations curator baseline \
  --project review:po --actor OPERATOR --reason 'reviewed multi-project observer backlog' --cutoff-id CUTOFF_ID

# Or settle the exact fact-bearing pending batch already returned by `harvest --json`.
python3 -P -m ummanu automations curator baseline \
  --project PROJECT --actor OPERATOR --reason 'approved pending batch' --batch-id BATCH_ID
```

The cutoff id (from `backlog --json`) binds the project, each selected source's starting watermark and
its current complete terminal cursor; it is metadata only, never a path, cursor value, transcript or
memory body. A changed source, incomplete JSONL tail, malformed watermark, stale proof or empty cutoff is
refused. A fact-bearing pending batch is bound by its versioned identity, selector and starting cursors;
its `batch_id` is the alternative evidence. A baseline never accepts the all-backlog selector, cannot
bypass a pending record, and rejects a foreign, ambiguous, mismatched, malformed or stale source before
state changes.

The callable API is `ummanu.automations.agents.curator.cli.baseline_settlement` with the same required
`project`, `actor`, `reason` and exactly one of `cutoff_id` or `batch_id`, under the same cursor-settlement
lock. The transition first appends to `baseline-audit.ndjson` in the curator state directory, then publishes
the watermark and, when settling that batch, removes the selected pending record. If that publication fails
the cursors are unchanged and the audit record stays; a retry with the same evidence publishes without a
duplicate record. Each audit event records version, time, project, actor, redacted reason, evidence kind/id,
outcome, and hashed affected cursor identities/count; no transcript, memory or fact text, raw source payload
or credential. Output names only the selected project and cursor count.

### Memory read identity

The Memory MCP endpoint requires Bearer authentication. Before a head is opened, its launcher
writes a digest-only access grant bound to that exact `HeadRun` and puts the opaque bearer in the
launched process, not in `runtime.env`. The service resolves the grant and rechecks the HeadRun
heartbeat on every read. Missing, expired, malformed, foreign or stopped bindings return a typed
data-free denial. `caller`, `scope` and other tool arguments are never authority. The bearer never
goes on a launch command line, which sudo logs. `ummanu memory revoke --grant <id>` (the bearer part
before `.`) deletes one grant so its bearer resolves as unknown.

Resolved read policy: an interactive PO has installation-wide read; a worker or reviewer has exactly its
card's `project:<id>` plus `product:ummanu` (also when the project is `ummanu`); an observer has
its sprint reservations plus `product:ummanu`; the curator and retro standing duties have
installation-wide read; steward has `project:ummanu` and `product:ummanu`. Other runtime roles
have no grant. A requested scope only narrows the set; search never retries wider, and `memory_get` and
`memory_list` use the same guard.

An ordinary Claude or Codex session reaches the interactive identity through the installation-owned
`ummanu-memory-po-bridge` stdio MCP server in its user configuration. The bridge creates a PO
HeadRun, keeps the bearer inside the bridge process, and deletes its heartbeat and grant on exit.
A grant lasts 12 hours; before a request the bridge extends its own once half of that has passed, so
an open session keeps its access. A revoked grant is not extended.
Dispatcher-launched Claude heads use `--strict-mcp-config`; Codex heads disable `po_memory` with a
command-line override. Both get only the direct HTTP `memory` server and their launch-bound bearer.
Client setup: [Operations](../OPERATIONS.md#memory-access-from-claude-and-codex).

The memory search log is an authorization audit: every record names its action and the resolved role,
subject, scopes and outcome with result ids/scores, never fact text, queries or bearer material.
Consumers wanting search evidence filter `action == "memory_search"`.

Bearer delivery assumes processes of the same host user are mutually trusted: that user can read
another same-user process's environment or command line. The protocol limits cross-user and stale-head
access and keeps the capability out of durable output; it is not same-user credential isolation.

### Restart health contract

A Memory restart requested by an upgrade, unit change, product-code/dependency change or shipped-pack
reconciliation is not healthy merely because systemd reports it active. Upgrade creates a short-lived
steward `HeadRun` and its launch-bound grant, hands the temporary bindings tree to the configured runtime
account, and a dropped-privilege child of that account publishes the versioned heartbeat and performs
`initialize` then `tools/call(memory_list)` over the MCP endpoint, so the service verifies bearer,
heartbeat and read guard as for heads. The probe supplies neither `caller` nor `scope`, expects a
Ummanu/product-scoped row, and removes its temporary grant and heartbeat afterwards. An unavailable
service, stale or denied identity, malformed MCP reply or missing expected row fails the `memory`
upgrade step visibly; a denial is final, not retried into a timeout. The list tool may return one JSON
text block per row or structured content; the probe normalizes every supported form to rows.

### Upgrade source coherence

`upgrade.run_steps` owns a lazy `installation.upgrade.fingerprints.SourceCut`. The first
memory/web/PO input consumer, after pull or pulled-code handoff, selects the resolved product root,
exact HEAD and ordered Git tracked path sets for `src/` and its bundled-schema subset. It observes
all regular files before acquisition, opens each source payload once through a no-follow,
nonblocking descriptor, compares descriptor metadata before/after the read with the path metadata,
and checks the whole selection again. The same bytes feed the released product and schema digest
domains, in their original path order. Dirty tracked bytes count; untracked files and bytecode do
not. Dependency manifests retain their separate acquisition and wire contract.

Every reuse checks root resolution, directory identity, HEAD, tracked membership and each file's
device, inode, mode, link count, uid/gid, size and nanosecond mtime/ctime. Step boundaries, current
decisions and memory/web publication check the cut again. Verify's `dataclasses.replace` shares the
active owner; exiting `run_steps`, including exceptions, closes it and clears the context binding.
A copied context holding the closed owner cannot reacquire through it. A new invocation receives
a new lazy owner. Standalone helpers and PO startup have no shared owner and read fresh inputs;
PO self-publication remains bound to its own pid, start ticks and invocation ID. Runtime model/pack,
web units and registry, process identities, probes and pending PO restart checks remain fresh.

`SourceCutInvalidated`, a common `ReceiptError` and `WebProcessReceiptError` subtype, produces the
existing failed-step/CLI exit envelope with `source cut acquisition failed:` or
`source cut invalidated:` detail. Changed or unavailable evidence forbids publication/current;
the invocation never retries with another cut, and existing receipt bytes remain intact. Even a
harmless touch is conservatively invalidated. Incomplete stat evidence is refused. Unrelated
directory timestamp changes from creating bytecode do not invalidate regular tracked payloads.

This proof assumes a local filesystem whose identity and nanosecond mtime/ctime expose normal
writes, replacement and permission changes. Metadata observations are bounded fresh fences, not
a filesystem transaction or cryptographic attestation against metadata forgery, coarse/unreliable
timestamps, hostile mount changes or writers acting after the last observation. The owner provides
no process-global/persisted cache and no proof of what another process imported. Archive/restore's
INEF-09 half and the remaining DUP-I1 restart framework are separate work.

## Knowledge

Long recoverable documents live in `state/knowledge/<section>/<document>.md` for the installation and
`state/knowledge/projects/<project id>/<section>/<document>.md` for a connected project. Relation to
memory and the board: [Architecture](../ARCHITECTURE.md#knowledge-planes).

```bash
python3 -P -m ummanu knowledge write --instance INSTANCE --actor ACTOR \
  --path decisions/2026-07-25-sprint-1.md --file DOC.md
python3 -P -m ummanu knowledge write --instance INSTANCE --actor ACTOR \
  --path projects/codegen-orchestrator/brainstorms/qa-node.md --file DOC.md
python3 -P -m ummanu knowledge delete --instance INSTANCE --actor ACTOR \
  --path decisions/2026-07-25-sprint-1.md
python3 -P -m ummanu knowledge list --instance INSTANCE
```

Path segments are ASCII letters, digits, `.`, `_` and `-`; an imported non-ASCII filename is renamed.
`write` replaces a document wholesale under the shared writer lock and starts no Git child; the next
checkpoint (the legacy live-root commit or the exporter's cut) carries it out (no manual `git commit`).
A document containing a secret is rejected with code 2 and nothing reaches disk. Rewriting identical
content reports `changed: false` and writes nothing. The answer's `commit` is the content revision
of what was written (`sha256:...`), not a Git commit ([Recovery](../RECOVERY.md#writers)).

`delete` removes one document under the same lock, with any directory it leaves empty; the next
checkpoint drops it and the repository history keeps it. Its `commit` is the content revision of the
removed document. A path that names no document is refused with code 2.

`write` takes exactly one of `--file` and `--dir`. With `--dir`, `--path` names a directory below
`state/knowledge` (same segment rules, no `..`, not absolute), and under one writer lock its whole
contents are replaced by the source directory's, so a file the source no longer has disappears; a
directory that already holds exactly the source's files is left as it is. It is how the dispatcher
moves a research report into `state/knowledge/reports/<card ref>/`.

```bash
python3 -P -m ummanu knowledge write --instance INSTANCE --actor ACTOR \
  --path reports/project-1 --dir REPORT_DIR
```

Refused with code 2 before anything is written: a missing source or one with no files; a symlink,
special file or an entry Git reads (`.git`, `.gitignore`, `.gitattributes`, `.gitmodules`)
anywhere in it (any other dot name, `.github` included, is copied); a text file (UTF-8 without NUL bytes) that contains a secret; a total
size over 20 MiB. Binary files are copied unchanged and are **not** secret-scanned. Empty
subdirectories are not kept. If the write fails at any step the previous directory is put back and
`state/knowledge` is byte-identical to before.

The swap is staged outside `state/knowledge`, in `state/.knowledge-swap/` on the same filesystem: the
new contents are written there, the previous directory is moved beside them, and a file names the
target. A crash mid-swap therefore leaves nothing under `state/knowledge` for a checkpoint to pick
up. Every knowledge write (`--file` or `--dir`) first recovers interrupted swaps under the state
repository lock: a previous directory whose target is gone is moved back, and the rest is removed.
