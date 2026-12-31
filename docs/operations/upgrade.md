# Upgrade operations

Part of the operator runbooks: [Operations](../OPERATIONS.md).

## Upgrade

`ummanu upgrade --instance <dir>` pulls a new product version and re-materialises the installation. It is
idempotent once materialized state, including an active web process receipt, is current.

Run it from the installation user's account through `sudo`, because it uses the Docker socket and writes systemd
units. `ummanu` is in the checkout's `.venv`, and under `sudo` the default checkout is `/root/ummanu`, so name both:

```bash
sudo ~/ummanu/.venv/bin/ummanu upgrade --instance INSTANCE --product-root ~/ummanu --dry-run   # write nothing
sudo ~/ummanu/.venv/bin/ummanu upgrade --instance INSTANCE --product-root ~/ummanu
```

Without `sudo` it works only for a user who can reach the Docker socket and has passwordless `sudo`.

Each step prints `changed`, `unchanged`, `skipped` or `failed`; the first failure stops the run:

| step | what it does |
| --- | --- |
| `pull` | `git fetch` plus `merge --ff-only`; a dirty checkout or a detached HEAD is refused |
| `registries` | read the skill manifest, instance overlay, head canon and memory pack; an unreadable or undeliverable registry stops the run before any write |
| `memory-pack` | materialize the shipped memory pack into the memory canon |
| `runtime-owner` | after a root-run upgrade, give `runtime.env`, `.gitignore` and `.git` back to the runtime user; a malformed `runtime.env` fails here |
| `dependencies` | compare the venv with the checkout through the dependency receipt (tracked-manifest digest, extras, venv path); on a mismatch, a snapshot install or a wrong Ruff pin, `pip install -e <root>[dev,…]` with every extra this installation uses, then write the receipt. The old receipt is removed before pip starts, so a failed install is repeated |
| `dependency-provenance` | import `ummanu`, psycopg, SQLAlchemy and Alembic with `-P` from the selected root and venv |
| `board-store-provision` | no-op before provisioning; otherwise verify/start the pinned `postgres:16` service and volume without rotating credentials; a missing volume is refused |
| `board-store` | connect as owner and apply Alembic to the shipped head |
| `board-store-roles` | verify owner/app/read credentials, attributes and privilege boundaries |
| `memory-clients` | reconcile the `po_memory` MCP entries (Claude, `~/.codex` and an existing `DATA_DIR/codex-home`, seeding what it lacks) without touching provider login state |
| `codex-home` | seed `AGENTS.md` and `config.toml` copy-once into `DATA_DIR/codex-home`; never `auth.json`, never the legacy Orca home ([Codex home](../OPERATIONS.md#codex-home-codex_home)) |
| `git-hooks` | point the runtime user's global `core.hooksPath` at the product's shipped hooks ([Host pre-push hook](../OPERATIONS.md#host-pre-push-hook)) |
| `po-workspace` | materialize the PO head's working directory; its notes file is never rewritten |
| `interactive-workspace` | compose `DATA_DIR/interactive/AGENTS.md` from the product's shared part and the live root's `persona/AGENTS.md`, write `CLAUDE.md`, hand the tree to the runtime user ([The interactive head](po-head.md#the-interactive-head-and-its-workspace)) |
| `head-registry` | generate `<data>/heads/heads.yaml` and `<data>/heads/source.yaml` from the canon; no Git call |
| `instance-packing` | on a live root that is still a Git work tree, keep its local Git packing controls bounded, with implicit `gc --auto` off (`gc.auto=0`, `maintenance.auto=false`); `skipped` on a plain live root ([Recovery](../RECOVERY.md#local-git-packing-controls)) |
| `role-worktrees` | fast-forward role worktrees onto the base branch |
| `pipeline-state` | restore the dispatcher's untracked run journals (`state/pipeline/`) from the instance checkpoint; a live journal that does not extend the checkpoint fails the step and is never overwritten |
| `role-skills` | `role_skills sync` into shell skill directories |
| `po-workspace-owner` | hand the whole PO workspace, delivered skills included, to the runtime user |
| `web-front-config` | render `DATA_DIR/webfront/Caddyfile` from `host.web_front.sites` before `host` starts the front; with no sites in instance config the existing file is kept byte for byte |
| `host` | `reconcile apply`: units from `packaging/systemd`; `daemon-reload` after a change, and also when systemd reports `NeedDaemonReload` for an unchanged unit |
| `memory` | start a stopped memory service; restart an active one whose process receipt is missing, belongs to another process or binds another revision, source, dependency digest, `MEMORY_MODEL`, pack digest or unit file (or whose code, unit or pack this run changed); then a bounded `memory_list` read and a new receipt |
| `po` | start a stopped `ummanu-po.service`; restart an active one whose process receipt is missing, of another process or bound to another revision, digest or unit file, without killing a running PO turn (idle, it restarts now; busy, the restart is reported deferred); skipped when the component is opted out |
| `web` | for an active transport, verify its process receipt or restart, probe loopback, write the receipt after 200 |
| `po-mcp` | restart `ummanu-po-mcp.service`, or start it when it is stopped, on every run; a connected client's running call has about 5 seconds to finish; then a loopback request without a token must get `401` within 20 seconds, or the step fails. `skipped` unless `po.executor` is `external` and the unit is neither opted out nor foreign ([External PO clients](external-po.md#the-service)) |
| `verify` | repeat dry run; the second rollout must be a no-op |

Flags: `--no-pull`, `--base-branch`, `--product-root`, `--runtime-user`, `--json`.

`dependencies` and `memory` decide by installed state, not by what this run's `pull` moved, so a checkout
moved outside `upgrade` (a manual reset or pull, `--no-pull`, a recreated checkout) is caught by the next
run. Each line names what it compared, for example `unchanged dependencies: venv matches checkout (deps
sha256 1a2b3c4d5e6f, extras dev,memory)` or `changed dependencies: …: deps sha256 1a2b3c4d5e6f ->
4d5e6f7a8b9c`. The required extras are `dev`, plus `memory` when the memory unit is
installed or active or `ummanu-po-mcp.service` is wanted, plus any declared extra whose distributions the venv already carries. The receipts are
`DATA_DIR/upgrade/dependency-receipt.json` and `DATA_DIR/upgrade/memory-process-receipt.json` (mode 0600,
excluded from backups). A missing, unreadable or malformed receipt means the work is done, never
`unchanged`; do not copy or edit them.

Process receipts for memory, web (`DATA_DIR/web/process-receipt.json`) and PO
(`DATA_DIR/po-service/process-receipt.json`) share the bounded reader and private atomic publisher in
`ummanu.infra.process_receipts`. Memory and web bind a unit; PO publishes its own process identity
without a unit field. The inputs also cover the files an upgrade writes and a service reads only at start,
so a restart that an interrupted upgrade still owes is made by the next one: the installed unit file
(`unit_sha256` for memory and PO, `web_units_sha256` for web) and, when the front is enabled and
`host.web_front.sites` is set, the rendered Caddyfile (also in `web_units_sha256`). After a render by hand
the next upgrade therefore restarts the web pair once. A receipt without `unit_sha256`, from an earlier release or from a PO service that
could not read its unit file, stays valid and is not compared on it. Reads reject
nonregular files, final symlinks, files over 64 KiB and malformed envelopes, including boolean versions.
Existing valid receipts need no migration or deletion. Missing or stale receipts are repaired by the
normal producer: upgrade after a successful memory/web probe, or the PO service when it starts.

The packaged systemd timers are the only schedule owner of the background roles (curator, retro,
steward). Before sprint:1459 they ran as Orca automations; upgrade no longer creates, repoints or
deletes any, and `doctor` does not report them.

A root run changes the product checkout as the checkout's owner: Git and `pip install` cross through
`runuser` with that account's home and Git credentials, so the owner can run the next upgrade. `pull`
first gives that owner every file under the checkout that root owns (only those in `.git` under
`--dry-run`); files with a second hard link are left alone. Git on a role worktree crosses only when one
account owns the worktree and the product's repository; otherwise it runs as root.

When `pull` advances the checkout, the process re-executes `python -P -m ummanu` from the pulled checkout
with the same arguments and changed paths, so steps new in that revision run in the same upgrade.
`--no-pull` runs the current schedule once; `--dry-run` fetches and reports without moving anything.

If `host` reports `unowned names in our namespace`, resolve it as in
[Ownership and fail-closed behaviour](#ownership-and-fail-closed-behaviour).

### Upgrading from another checkout

`--product-root` names the checkout to install; every step reads only it (skill manifest and roles,
`packaging/systemd`, agent specs, role worktrees, and its head canon when the installation owns none).
`ummanu role-skills audit|sync --product-root <checkout>` delivers skills alone.

Without `--product-root`, install and upgrade materialize the configured checkout (`UMMANU_REPO`, else
`$HOME/ummanu`), not the directory the command runs in. `install` and `recover` refuse a path with no
product. A first install from a checkout other than `~/ummanu` names it with `--product-root`.

The selected checkout is written into the dispatcher unit as `UMMANU_REPO` and rendered into every
launched head's command line, so heads import the installed product.

### Path precedence

No absolute product path is shipped. First hit wins:

| what | order |
| --- | --- |
| the installation | `--instance` / `UMMANU_INSTANCE`, else `~/ummanu-data/instance` (refused when absent) |
| the product checkout a head imports | `UMMANU_REPO`, else `$HOME/ummanu` |
| the checkout an install or upgrade materializes | `--product-root`, else `UMMANU_REPO`, else `$HOME/ummanu` |
| the product skill manifest | `--product-root`, else `UMMANU_ROLE_SKILLS_MANIFEST`, else the configured checkout's |
| the checkout a launcher starts a role out of | `UMMANU_RUNTIME_PYTHONPATH`, else `UMMANU_REPO`, else `$HOME/ummanu` |
| the packaged units a plan or a doctor run compares against | the checkout named by the command, else the one `<data>/heads/source.yaml` recorded, else `UMMANU_REPO`, else `$HOME/ummanu` |
| the account an upgrade materializes for | `--runtime-user`, else the owner of the instance directory |
| a skill's shell root | the manifest's `root`, expanded against the installation owner's home |
| a skill's command link | `UMMANU_BIN_DIR`, else `<owner home>/bin` |
| a role worktree | `UMMANU_WORKSPACES_ROOT`, else `<owner home>/orca/workspaces` |
| the role runtime env file | `UMMANU_RUNTIME_ENV_FILE`, else `TA_RUNTIME_ENV_FILE`, else `<instance>/runtime.env` |
| the head registry a tick reads | `UMMANU_HEADS_REGISTRY`, else the selected instance's `<data>/heads/heads.yaml` (a missing one is an error naming `ummanu upgrade`), else, with no instance selected, the running checkout's default |

`~` in a shipped manifest and `$HOME` in a shipped entry point mean the installation owner's home, resolved
once per upgrade, so a repair run as root writes under the owner rather than `/root`. Skill sources resolve
beside their manifest. `ummanu role-skills sync` run by hand uses the caller's home. Nothing falls back
to the checkout the running module was imported from; an offline `doctor` compares against the checkout
recorded in `<data>/heads/source.yaml`.

### The installation's head registry

A live tick reads only the installation's `<data>/heads/heads.yaml` and matching `source.yaml` (canon,
checkout, revision, snapshot digest); a stale or incomplete pair fails before routing. Only `ummanu
upgrade` (and `recover`) writes that pair, as generated state in the data directory that is never
committed or pushed, so editing a product checkout's canon does not affect a running installation.

A live root's own `heads/heads.yaml` and `heads/source.yaml` are never read. When
`<data>/heads/heads.yaml` is absent, every reader fails with an error that names `ummanu upgrade
--instance LIVE_ROOT`, which generates the pair ([Recovery](../RECOVERY.md#fresh-install-and-recovery)).

An installation owns its registry by keeping `heads/heads.toml`; otherwise it materialises from the
product's small shipped default (a Claude and an OpenAI subscription, cross-family fallbacks, one default
per role, no installation policy). A present but unusable `heads/heads.toml` fails the upgrade by name.

The old top-level `heads` array in `instance.yaml` remains accepted but is ignored; it does not select
models or create systemd services. Existing `systemd:head:*` ownership records and their unit files
are retained. If a packaged unit needs the same name, reconcile refuses until the operator explicitly
resolves that legacy ownership, even when the old unit file is missing.

`ummanu status --json` returns `installation.head_registry` (`snapshot`, `canonical`, `canonical_owner`
`instance`/`product`, `product_root`, `revision`, `error`). `error` is set when the pin was never written on
this version or the snapshot is broken.

`[role_defaults]` routes worker and reviewer heads and the curator, retro and steward heads; it does not
route observers (`role_defaults.observer` only labels an observer record with no sprint to read). An
`automation.toml` `head` is a last resort. Packaged role units export `UMMANU_INSTANCE` and their
`runtime.env` path; dispatcher-launched heads get both on their command line. `UMMANU_INSTANCE` in a
`runtime.env` never overrides them.

### Manual curator routing in an instance canon

This is a deferred, manual operator procedure for an installation whose private
`INSTANCE/heads/heads.toml` already declares the Terra tier `profiles.codex-terra-high`. It changes only that instance
canon. Do not add the curator's profile choice, its model, or its account policy to
`src/ummanu/runtime/heads.toml`: the product file remains the portable fallback for an installation
with no canon of its own.

Before changing the role default, record the current `role_defaults.curator` as `PREVIOUS_PROFILE`. Inspect the
existing `profiles.codex-terra-high` without editing it: it must remain a Codex profile with
`model = "gpt-5.6-terra"` and `effort = "high"`, and its declared `fallback` sequence must name existing profiles.
The fallback is instance policy. Record its current order and do not invent, delete, or reorder it as part of this
routing change. If the profile is missing, malformed, has a different model or effort, or has an invalid fallback,
stop. That is a separate canon-policy decision, not a reason to edit the portable registry or make a replacement
profile here.

Change the existing instance table only as follows:

```toml
[role_defaults]
curator = "codex-terra-high"
```

`ummanu-curator.timer` is the sole scheduler owner when the curator component is enabled. The Orca curator
automation must remain disabled: it is a leftover of the schedule before sprint:1459, and removing it is a PO action
(A20 step 10). This installation's curator component must remain disabled for this deferred route change. Verify the latter read-only against the selected installation:

```bash
UMMANU_INSTANCE=INSTANCE python3 -P -m ummanu automations health
```

The output must retain the `DISABLED curator` line. Do not change `host.components.curator`, run `systemctl`, start or stop a service or timer, invoke the curator, run a production
baseline/backfill, write or delete a fact, reindex, or run a canary. Routing a role authorizes none of those actions.

After a separately approved instance-canon edit, materialize it manually with the normal instance rollout, for
example `ummanu upgrade --no-pull --instance INSTANCE --product-root PRODUCT_ROOT`. Confirm with
`ummanu status --json --instance INSTANCE` that the head-registry canonical owner is `instance` and that the new
snapshot was written. The routing assignment has no automatic rollout, shim, migration, or dependency step. The
routing change takes effect only for a later eligible scheduled run; it does not justify a
manual invocation. To roll back, restore `role_defaults.curator = "PREVIOUS_PROFILE"` in the same private canon,
leave `profiles.codex-terra-high` and its fallback untouched, repeat that same manual materialization, and confirm the
resulting instance snapshot. Do not delete the profile or alter scheduler ownership during rollback.

The role route does not widen the curator protocol. A fact-bearing pending batch remains bound to its curator workspace, run and
session identity, its selected-project or all-backlog selector, and its starting cursors. Replay or advance with a
different identity or selector fails closed.

A role-workspace move is the one supported resolution of a foreign identity: run `ummanu automations curator rebind
--dry-run`, read the plan, then `ummanu automations curator rebind` with the curator's identity (from the role
workspace, or with `UMMANU_CURATOR_WORKSPACE` set to it). Run it after a move of the curator's workspace and Claude
project directories, such as the sprint:1475 rename, and before the next tick, which otherwise refuses with
`belongs to a different run identity` and names this verb. It follows only the known moves
(`automations.agents.curator.move_paths.claude_move_paths`), never a string replace, and runs under the cursor-settlement lock:

- the pending identity is rebound only when its workspace is a known old path that no longer exists and the rebound
  identity is the current run's; the facts in the batch are kept, its cursor keys follow the same moves and its batch
  id is re-signed. A workspace outside the moves, an old workspace that still exists, or a pending starting cursor
  that disagrees with the carried cursor is refused with a named reason, and nothing is written;
- a watermark cursor under a moved Claude project directory goes to its new key only when the old file is absent,
  the new file exists, and the new key holds no cursor or one equal to or behind it. A new key already ahead wins and
  the old key is dropped; a cursor never moves backwards. Keys outside the moves, keys whose old file still exists
  and cursors of different kinds are left as they are. A carried transcript is read from its cursor, so only its new
  turns are harvested;
- a run that changes state first appends one `rebind` line to `runs.jsonl` (append-only: never read or replaced)
  with the counts (rebound, carried, superseded, pending keys, skipped by reason), the from/to workspace and
  `state_digest`, the digest of the `pending.json` and `watermark.json` it is about to publish; only then does it
  publish them. A failed append changes nothing. A failed publication is rolled back and followed by a `rebind-failed`
  line with the same digest; the retry appends a new `rebind` line, and the applied attempt is the one whose digest
  matches the published state. A second run finds nothing and writes nothing. `--dry-run` writes nothing.

`ummanu doctor` reports `automation_busy_without_advance` for a standing agent whose dispatch has been answered
`supervised-busy-skip` past its threshold (`BUSY_WITHOUT_ADVANCE_HOURS`: 6 h for the curator and the steward's
three-hourly sweep; the first skip for retro and the steward's deep sweep) with no progress record (`advance`,
`deep-sweep-advance` for the deep sweep, or a successful `memory_write`) and no head started since. The head is stuck:
inspect and stop it rather than wait. `ummanu automations health` is red for an agent whose last three head
dispatches were busy skips. A steward tick refused over a head launched more than `STALE_BUSY_HEAD_SECONDS` (6 h)
ago closes its report card Blocked with the run id, launch time and refusal; a shorter skip closes it Done.
Both commands are also red for a role whose ticks answer while it does no work:
- `automation_pending_refused`: its last precheck refused the pending record, which stays for the operator;
- `automation_start_failed`: the last dispatch of a stream raised no head (`supervised-start-failed`,
  `no-supervised-head`, `supervised-owner-conflict`);
- `automation_starts_without_advance`: three or more heads started in a row and none advanced.
An advance or a later successful tick clears them.
Doctor reports `automation_lock_refused` (red) when an agent's latest three or more `runs.jsonl` records are all
`lock-refused`, naming the holder pid and the first refusal; any later record from a tick clears it. Every
`runs.jsonl` record carries `source`: `unit:<service>`, `automation:<head scope>` or `manual`.
A standing head launched with its prompt on its command line that exits within `LAUNCH_CONFIRM_SECONDS` (10 s)
fails its tick: `supervised-start-failed`, a nonzero unit exit, and the steward report closed with the failure.
A head that only finished its turn and sat idle (a Codex TUI keeps its composer open after the turn) is
not this finding any more: the next tick ends it with `stop_if_quiescent` once its supervisor shows no turn
open, no delivery in flight and no output for `IDLE_HEAD_GRACE_SECONDS` (10 min), logs
`supervised-idle-stop` with the retired run id, and raises a fresh head in the same tick.

A later intentional baseline is a separate manual operation. It requires one registered canonical project
or the reserved `review:po` selector,
an explicit actor, a non-empty reason, and exactly one current opaque cutoff or pending-batch identity. It cannot
bypass a pending record or use all-backlog mode. The baseline audit records the project, actor, redacted reason,
evidence identity, outcome, and hashed cursor identities/count only. Legacy line watermarks remain readable only through the released conversion
path; unversioned, stale, foreign, corrupt or cursor-only pending state, a changed source, an incomplete tail, or a
failed write is refused and left for manual resolution rather than guessed forward. The detailed protocol is in
[Memory](../protocols/memory.md#memory) and [Project baseline settlement](../protocols/memory.md#project-baseline-settlement).

A broken snapshot stops the tick and names the reason (missing table, wrong shape, unknown resource or
adapter, a role default naming a missing head). A process given `UMMANU_INSTANCE` whose snapshot is
missing or unreadable fails on that path; the shipped registry is only for a checkout with no installation
selected. The dispatcher answers `invalid_heads`; the fix is `ummanu upgrade`.

### Ownership and fail-closed behaviour

`reconcile apply` writes only what the managed manifest confirms. A name under the unit prefix that is in
neither the plan nor the manifest is a conflict, and any conflict aborts the run before the first write.
A stopped or failed unit whose file is gone (`not-found` in `systemctl list-units`) is not on the host and
is no conflict. Resolve one:

- the unit is ours and matches the packaged file byte for byte:
  `ummanu reconcile adopt --instance <dir> --logical-id systemd:unit:<name> --yes`;
- the name belongs to something else: list it in `host.foreign_units` in `instance.yaml`.

A differing unit is not adopted: remove it and let `apply` install the canonical one, or find out why the
host diverged. An `orca` record an older reconcile left in the managed manifest is kept, untouched
(A20 step 8).

Switch off a component in config, not by removing its unit:

```yaml
host:
  components:
    curator:
      enabled: false
      reason: "load shedding"
```

A disabled component whose unit is installed and owned is stopped and removed.

### Health suite

A deterministic gate before and after an upgrade:

```bash
ummanu doctor --instance <dir>
ummanu role-skills audit --check
ummanu dispatcher production-tick --instance <dir> --probe
python3 -m tests.broad
```

The `ummanu` commands check the installation; `python3 -m tests.broad` runs the `unit` and `component`
suites of the code it runs, not repository-wide discovery. This is an operator gate, not the test contract:
that is the dispatcher-owned exact-SHA CI run ([Testing](../TESTING.md)). When an upgrade touches packaging,
recovery, memory, the local-PTY runtime or the board seam, run that suite directly, for example `python3
scripts/ci_test_shards.py packaging`.

`--probe` is a real dry tick: same lock, guards, observer fence, card scan and decisions, but the first write
of a card, or the first host action that is not a read, aborts and is reported as what the next tick would do.
A card the fence holds is reported as skipped. A resource probed for a claim keeps its verdict in the head
health cache, as in the tick.

### Worker-local broad receipt

Receipt ownership and travel are in [Receipt names](../protocols/delivery.md#receipt-names); broad-check handling in
[Protocols](../protocols/delivery.md#broad-check-handling).

These check commands are worker commands. Reviewer heads refuse every `ummanu check` form with
125, including show and reuse, and read receipt snapshots from the packet or artifacts. A fresh code
done report requires the full declared complete green receipt for committed HEAD; its immutable audit
event retains the admission evidence. See [Testing](../TESTING.md) for activation drain preconditions.

```bash
python3 -m ummanu check broad --module tests.broad
python3 -m ummanu check show --module tests.broad
```

When the registered project's adapter declares a `broad_check` module, `ummanu check broad --reuse` and
`ummanu check show` select it with no flag; `--module` must match the declared module.
With `broad_check.local`, use `ummanu check`, `ummanu check <module path>` or
`ummanu check <node-id>`; the selector forms execute without creating or reusing a full receipt.
See [the local contract and adapter examples](../TESTING.md#control-host-local-profile). A project that declares none and passes
none is refused as `no_broad_check_module`. Task-packet commands use the registered production source and
interpreter with `-P`; when a contract omits `broad_check.interpreter`, the inner suite uses
`.ummanu-task-env/venv/bin/python3`.

`check broad` streams output to stderr, exits with the check's status (`128+N` for a signal), and writes one
receipt under `state/checks/` in the workspace (ignored, never committed): check set and digest, working
directory, import provenance, timing, exit code, parsed verdict and counts, bounded output tail. In a workspace
whose `.ummanu-task-env/` the dispatcher owns, writer, `check show` and `--reuse` all use
`.ummanu-task-env/checks/` instead, so owned cleanup removes the receipt with the namespace. A raw exit
code that disagrees with the runner's result is refused as `receipt_status_mismatch`. The check runs in its own
session. `--timeout-seconds`, an interrupt, `SIGTERM` or `SIGHUP` ends its whole process group.

Two shapes:

- The adapter's `--module` records working directory, interpreter and project package
  import. An adapter sets `broad_check.interpreter` (relative to the workspace unless absolute) and
  `broad_check.import_package`. Every registered project that gets cards must declare `broad_check`;
  otherwise `broad_check_not_declared`, here and at the dispatcher preflight. A checkout matching no
  registered project uses the CLI default (`module_contract.source: cli_default`, reason
  `no_project_binding` or `project_binding_disabled`). Adding `broad_check` changes the adapter digest, so
  run `project gate` again. An interpreter that cannot start gives `interpreter_start_failed`, exit 2, no
  receipt.
- In an unregistered manual checkout, `--command '<shell>'` records `origin: unobservable`, claims no
  import and is never reused. Registered profiles refuse shell replacement and undeclared subsets.

The dispatcher's preflight refuses an unavailable or invalid adapter, a missing or incomplete `broad_check`,
and an absolute interpreter that cannot start, before any workspace or head, with the infrastructure class
([Bring-up outcomes](../protocols/dispatcher.md#bring-up-outcomes)). A relative interpreter is resolved later in the
workspace, which is why relative spelling is recommended.

A receipt may replace a run only when the check imported the configured package from this workspace. A
missing or unreadable record, an empty or unresolvable path, a path outside the candidate (for example via
`PYTHONPATH`), or an import from the interpreter's own environment such as `.venv/.../site-packages` is
refused for reuse.

A check is identified by its structured check set, not its rendering: `--module-arg 'one two'` and
`--module-arg one --module-arg two` are different checks.

`check show` runs nothing. It compares the recorded git tree id (tracked edits and untracked files included)
with the current one and exits non-zero when they differ. A truncated or edited receipt, a killed or
timed-out run, a run that ended on other content than it started on, an unresolvable checkout, an import from outside the candidate, or a shape that attests no
import is "not usable". `load_receipt` also refuses result combinations no run could produce. `check broad
--reuse` skips the run exactly when `check show` would call the receipt usable.

### Head readiness

Before a worker, reviewer or observer launch the dispatcher probes the profile's resource from
the installed `heads.yaml`. Verdicts are cached in the data directory for 300 seconds:

```bash
ummanu dispatcher resource-health --instance <dir>
```

- `ready` allows a launch.
- Every other status forbids it (docs/protocols/delivery.md "Resource probe statuses"). A repeat worker launch on
  a taken card blocks it; an observer launch is deferred.
- `unknown` (the provider answered with something unclassifiable) forbids a launch and is probed again
  after the TTL.
- `probe_broken` (command, interpreter or import missing) forbids a launch. Probes run with the
  dispatcher's interpreter directory first on `PATH`.

`ummanu doctor` reports every resource's probe and names broken probes as findings, reusing a fresh
dispatcher verdict; `--offline` reports only what is recorded.

For a card in Ready, a forbidden verdict walks the registry's fallback chain to the first head whose resource
allows a launch; the tick, a card comment and the reviewer's document name the substitution. No launchable
head, or a fallback that would make worker and reviewer the same head, leaves the card in Ready with the
reason under `skipped_ready`, and the scan continues with the next card. If the registry cannot resolve
the worker or reviewer profile, the same scan skips that card and reports the lookup error under
`skipped_ready`. Correct the override or restore the missing profile to let a later tick claim it.

- `unauthenticated`: re-authenticate that runtime's CLI in the profile's runtime home, then wait for the TTL.
- `unavailable`: do not restart cards; check provider status and re-read after the TTL.
- `exhausted`: wait for the quota; cards with a fallback already moved.
- A red verdict with an expiry is probed again every hour and a ready probe ends it early.
  A limit of one model family (`model_limits` in the entry) lasts until its reset for heads on that family.
  `ummanu dispatcher resource-reprobe --instance <dir> --resource <id>` probes now and records the
  answer, replacing a held verdict; a ready answer also ends the limits of single models.
- `probe_broken`: run the registry's probe string by hand under the dispatcher's environment and repair
  what it names; `doctor` prints the failing line.

### Claim capacity

`head_capacity` in `instance.yaml` (default 3) bounds the cards with a head (code, research, infra)
active at once across the installation; decision, operation and wait cards take no slot. A project's
`policy.code_concurrency` (default 1, 0 claims none) bounds its own active code cards inside that.
`ummanu status` prints both. A card the limits keep in Ready is skipped with the reason `waiting for a
slot` and the cards holding the slots.

### Head status in a live workspace

Whether a workspace that looks empty has a head:

```bash
ummanu head-status --instance <dir> --workspace <path>
```

It prints one row per dispatcher-held head (worker and reviewer apart) with an actionable `summary`. Exit 0
for an answer, 3 for degraded (no workspace path, or a host in `noop` mode). No held head means no rows.

- `head` — `alive`, `absent` or `unproven`, from the vitality snapshot only and bound to the head's
  `run_id`. `alive`: heartbeat process running or suspended, or an advancing provider cursor bound to the
  run. `absent`: from the heartbeat alone. Anything else is `unproven`, with `unavailable_sources` and
  per-source `evidence`.
- `episode` — the persisted vitality conclusion: `quiet_seconds`, `dark_progress_sources`,
  `missing_progress_sources`, `last_progress`, and `next_recovery_deadline` (or `null` with
  `deadline_note`). Ladder semantics: [Head vitality](../HEAD_VITALITY.md).

A head on the `local-pty` runtime (worker, reviewer or sprint observer; `kind` names which) is read from
its own supervisor (`runtime: local-pty`, the backend its recorded run names): `process` and `heartbeat`
from its launch identity (state, pid), `supervisor` from the supervisor's `status` (`alive`,
`turn_open`, `turn`, `draining`, `stopping`), `lease` from the kernel's lock table (`held` with
`holder_pid`, or `free`), and `journal.tail`, the last eight journal records; a journal with skipped,
torn or untimed lines is `degraded`, with the reason. A source that did not answer is listed in
`unavailable_sources`, never read as a gone head. A legacy record (a run on `orca-legacy`, or a head
identity with no durable run) says `runtime: orca-legacy` and `legacy_record: true`, and is read through
its pid heartbeat alone.

Readings are advisory. No disconnected or unreadable source is evidence that a head is
absent; never drop the claim, kill the workspace or restart the card on that basis. The command only reads:
no lifecycle call, no rebinding, no harder probing.

The web card page lists the card's heads under **Heads** (role, run id, state); each local-pty one links to
`/tasks/<ref>/heads/<run_id>` (JSON: `/api/tasks/...`), a read-only view with no input or control and the
journal tail. The page does not render the head's PTY output. The sprint page links its observer head the
same way, at `/sprints/<ref>/heads/<run_id>` (JSON: `/api/sprints/...`).
