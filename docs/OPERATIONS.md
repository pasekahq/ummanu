# Operations

Operator runbooks for a running installation. Install and restore are in [Recovery](RECOVERY.md);
command and route contracts are in [Protocols](PROTOCOLS.md). The state of a particular installation
comes from `ummanu status` and `ummanu doctor`, not from this file.

- [installation and host requirements](#install-and-check-the-code);
- [data, status and checkpoint operation](#data-plane);
- [connecting a project](#connecting-a-project-gate-and-stale-input-recovery);
- [sprints and observer heads](#starting-a-sprint);
- [recovery and the optional cold archive](#recovery);
- [dispatcher operation and watchdogs](#auto-merging-green-cards);
- [background roles, web service and units](#background-role-telemetry);
- [upgrade and runtime health](operations/upgrade.md#upgrade).

Runbooks in their own files:

- [PO and interactive heads](operations/po-head.md): the PO workspace, sessions and turns, the PO service, `/po`;
- [external PO clients](operations/external-po.md): connecting Claude Code or an assistant as the PO, its powers, the tokens and
  the MCP server;
- [owner events](operations/owner-events.md): the bell and the owner inbox relay;
- [timing](operations/timing.md): recorded durations and the dashboard measurement;
- [local web transport](operations/web-transport.md): `web-serve`, the operator's screen, the doctor lamp;
- [published web front](operations/web-front.md): the password, sites, publishing, rollback;
- [upgrade](operations/upgrade.md): upgrading, the head registry, curator routing, health, head readiness.

## Install and check the code

From the product checkout, owned by the installation user, prepare the environment explicitly
([Recovery](RECOVERY.md#fresh-install-and-recovery) has the full host sequence). Ubuntu 24.04 needs
`python3-venv` first:

```bash
sudo apt-get install --yes python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[memory,dev]'
.venv/bin/python -m tests.broad
```

The extras install the memory runtime and pinned linter. The
install is editable: the runtime reads deployment assets from the checkout, and `upgrade` treats a
non-editable (snapshot) install as drift and reinstalls. The shipped units run
`PRODUCT_ROOT/.venv/bin/…`. Install and recovery refuse a missing or foreign environment before
materializing the host. Run root commands by the absolute `PRODUCT_ROOT/.venv/bin/ummanu` path and
name `--product-root PRODUCT_ROOT` for install/recover; shell activation does not preserve a venv's
PATH through `sudo`. `ruff`
is pinned in `pyproject.toml` and any other version refuses to run; how to run it is in
[Testing](TESTING.md#python-lint). Host bootstrap supports Ubuntu 24.04,
installs Docker and Compose from the distribution and provisions the board store; `ummanu install` or
`ummanu recover` then applies the instance ([Recovery](RECOVERY.md)).

`ummanu status --instance <dir>` summarizes an installation; `--json` is a structured snapshot and
writes no state. `doctor` reports broken invariants (`--json` for structured findings). Changing the
host requires `reconcile plan` and a separate confirmed apply.

### Entrypoint activation

A target that removes `src/<PACKAGE>/dispatch/runtime_preflight.py` or the running package's
`[project.scripts]` console script is refused with `entrypoint_moved`.
`dispatch.entrypoint_guard` inspects the pinned target Git objects. Production release checks it
after ancestry and before board migrations or checkout advance; `upgrade.fast_forward` applies
the same fence before moving the checkout. Neither advances the checkout nor applies board
migrations for a missing entrypoint. A remote PR merge can still have landed on `main`: delivery
to the remote and activation of the live installation are separate facts.

The dispatcher persists the refused activation and its owed recovery requests, blocks the source
card, and creates one operation for the sprint PO. Request IDs deduplicate operation creation,
comments and blocking across replay. Existing recovery records retain their original facts and
text. Do not retry the release or run ordinary `upgrade` to activate this target; those paths
refuse the same missing entrypoint.

The PO must arrange a separate deliberate installation operation with allowed production
authority. Its plan must name the pinned target, replacement entrypoints, callers to stop/drain,
checkout and data paths, units and environment bindings, schema compatibility and recovery
boundary. Stop callers of the old tree before changing those bindings together; do not bypass
the guard or move the checkout/apply board migrations as a release retry. This is an operation
contract, not an executable rename procedure. Record the actual checkout SHA, entrypoint and
unit/environment checks, supported production upgrade where applicable, doctor findings and a
successful tick before completing the operation. Preserve the operation's request identity and
owed recovery obligation until its evidence establishes activation.

### Pointing a command at a live root

A command reads its live root from `--instance <dir>` (the directory or its `instance.yaml`), else
from `UMMANU_INSTANCE`, else from the default `~/ummanu-data/instance`. To reach a live root
anywhere else, name it:

```bash
ummanu doctor --instance /srv/other/instance        # one command
export UMMANU_INSTANCE=/srv/other/instance           # every command of this shell
sudo --preserve-env=UMMANU_INSTANCE ummanu upgrade   # sudo drops the variable otherwise
```

With neither given and no directory at the default, the command exits non-zero, names the default
path and asks for `--instance` or `UMMANU_INSTANCE`; it creates nothing. The packaged units and every
head the dispatcher launches set `UMMANU_INSTANCE` explicitly, so they never fall back.

## Runtime secrets

### Installation secrets

Installation secrets live in the recoverable store (`ummanu secret init/set/import`, the `secrets/`
directory of the private repository) and are materialised into env files. The store contract is in
[Recovery](RECOVERY.md#secrets). `runtime.env` next to `instance.yaml` can be a materialisation target;
whether it is shows under `secret_store.materialize` in `ummanu status --json`. The product does
not migrate it on its own. Either way the file is `0600`, outside the export allowlist and in no checkpoint or archive.
`ummanu shell` ([the interactive head](operations/po-head.md#the-interactive-head-and-its-workspace)) receives the whole file; dispatcher-launched workers and reviewers receive
non-secret runtime switches through the role-environment wrapper.

Migrate an existing `<instance>/runtime.env` with the CLI, never by copying values through a shell or
an argument list:

```bash
python3 -P -m ummanu secret init --instance INSTANCE
python3 -P -m ummanu secret import --instance INSTANCE --file INSTANCE/runtime.env \
  --scope installation --purpose runtime --materialize runtime-env
python3 -P -m ummanu secret materialize --instance INSTANCE --target runtime-env
```

`secret init` is interactive and shows the recovery phrase once. `reconcile` never decrypts the
store. A secret's catalog entry names one of two materialisation targets:

- `runtime-env` resolves to `runtime.env` of the installation `--instance` names and takes no
  `--materialize-path`. The override `UMMANU_RUNTIME_ENV_FILE` counts when `UMMANU_INSTANCE` names the same
  installation. Any other override, and one that names the file of another installation, is refused and
  nothing is written;
- `file` writes the env file at `--materialize-path` (`~` expands; a relative path resolves against
  the live root). Every secret naming the same path lands in that one file, written whole. The
  OpenRouter key `openrouter_api_key`, for example, is stored with catalog metadata
  `materialize: {target: file, path: ~/.hermes/.env}`.

### PostgreSQL board store

A fresh `ummanu bootstrap` creates `/opt/ummanu/postgres-compose.yml` (or checks the one root
installed), the `ummanu-board-store_board-db` volume and `<instance>/board-store.env`, runs Alembic to the
shipped head and verifies the owner/app/read logins and privilege boundary. PostgreSQL is the only
container on this path and publishes only `127.0.0.1:5432`. Schema and roles are in
[Board store](BOARD_STORE.md).

`board-store.env` holds nine keys and three independent passwords, mode 0600, outside the export allowlist. Do not
print it, put its values on an argument list or commit it. An upgrade with no file reports PostgreSQL
as not provisioned and continues. Once the file exists, an invalid file, unreachable server,
unexpected image/volume/port, role drift or migration failure stops the upgrade before consumers
restart: preserve the file, Compose definition and volume, repair the named cause and rerun the same
command. A rerun keeps the volume and credentials and applies only owed migrations.

A missing volume also stops the upgrade: it never creates an empty board in place of a lost one. If
Docker's data directory is only unmounted, mount it and rerun. If the volume is lost, follow
[A lost board on a live host](RECOVERY.md#a-lost-board-on-a-live-host): stop the units, then
`bootstrap` and `recover`.

No credential rotation command is shipped. Editing `POSTGRES_PASSWORD` does not rotate an owner in a
non-empty volume. Rotation is one explicit manual operation: `ALTER ROLE`, an atomic whole-file rewrite
of `board-store.env`, and a restart of the web and dispatcher consumers together.

### Checkpoint and project GitHub access

One managed token, `github.checkpoint-token`, serves the checkpoint push and every dispatcher Git
operation on registered GitHub HTTPS projects. Set or rotate it with `secret checkpoint-github set
--instance INSTANCE --stdin` (or a caller-owned mode-0600 `--file`); it needs read and write access to
the instance remote and every such project. Transport classification, recovery bootstrap credentials
and readiness rows are in [Recovery](RECOVERY.md#github-checkpoint-credential). A manual
`~/.git-credentials` entry is not checkpoint readiness; read `checkpoint.credential` in `status --json`.

Before claiming a Ready card the dispatcher runs a bounded `ls-remote` preflight. A missing, locked or
rejected credential blocks the card with `step: git-access-preflight` and a refusal code
(`credential-missing`, `credential-locked`, `credential-rejected`, `unsupported-https`,
`unsupported-transport`, `unsafe-remote`, `remote-unresolved`); no workspace or head is created and the
block is not retried. A preflight with no answer leaves the card in Ready. A credential refused later,
at the gate, blocks with `git_access_refusal`. To recover: read the `project-git:<project>` rows of
`ummanu doctor --instance INSTANCE`, rotate or unlock the token, return the card to Ready.

### Host pre-push hook

The product ships `src/ummanu/runtime/git-hooks/pre-push`. Install, upgrade and recovery point the
runtime user's global `core.hooksPath` at that directory of the product checkout, and every launched
role's managed git config names it too. The hook refuses a remote ref deletion and a non-fast-forward
update (what `--force` and `--force-with-lease` produce) and names the ref. Set
`UMMANU_ALLOW_REMOTE_REWRITE=1` on the one push that must rewrite or delete; launched roles never
inherit it. The dispatcher sets it only on its leased branch publication. The global path would hide a
checkout's default hooks directory, so the step refuses, naming each hook, while a registered checkout
or any of its linked worktrees has an executable hook there and no repository or worktree
`core.hooksPath` of its own. `ummanu doctor` reports
`git_hooks_path` when the hook is missing or the global path names anything else; `ummanu upgrade`
repairs it.

## Codex provider-internal fan-out policy

The policy and the telemetry it records are in
[Protocols](protocols/dispatcher.md#codex-provider-internal-fan-out-policy). Fan-out observations are telemetry
only: do not stop or replace a head, block work or refuse delivery because of one.

Rerun the capability matrix only when an approved disposable-auth probe is warranted (a Codex
binary/model change or a candidate provider control). Use `scripts/codex_capability_matrix.py` with a
freshly isolated empty git worktree and `CODEX_HOME`; never point it at a production home. The
harness copies an explicitly approved auth source only into the temporary home, deletes the copy
before the next row, and outputs only raw-stream digests and typed event summaries.

## System requirements

The memory runtime loads a local embedding model and is the dominant memory consumer; an index
rebuild is its peak. No supported minimum is declared: size the host from `ummanu status --json`
resource figures.

The model cache is `DATA_DIR/memory/fastembed-cache`, never `/tmp`. `host.memory_threads` sets the
ONNX Runtime inference limit (default `1`); parallel searches embed their queries one at a time.
`ummanu doctor` prints the cache path and warns when `data_dir` puts it under a temporary directory.

The default model uses `qdrant/multilingual-e5-large-onnx` revision
`66076b8dc6e367337e3e90e6fb309fb0f3addaf6`. The memory extra pins fastembed `0.10.1`,
ONNX Runtime `1.32.0`, huggingface-hub `2.8.0`, tokenizers `1.0.1` and NumPy `2.5.5`.
`ummanu.memory.model.MODEL_FILES` fixes SHA-256 for the graph, external weights, tokenizer and
three JSON configuration files. Tokenization truncates at 512 tokens and uses the pinned padding
and special tokens. Documents and queries use attention-masked mean pooling, followed by the
service's float32 L2 normalization; neither path adds a query or passage prefix.

Service initialization, explicit reindex and recovery prepare the same verified model directory
under `fastembed-cache/ummanu-models/multilingual-e5-large/REVISION`. Preparation first uses the
cached pinned snapshot, downloading that revision only when it is unavailable. It copies through
flat or shared-blob symlinks into independent regular files and publishes the complete directory
atomically. ONNX Runtime refuses external weights at an absolute or `../` location, or behind a
symlink that resolves outside the graph's directory and the hub's blob stores; the prepared
directory satisfies that without relying on the hub layout or on fastembed relinking snapshot files
into `onnx_snapshots`. Preparation needs about 2.26 GB of additional
disk space, leaves hub blobs intact and validates checksums on every initialization. A lock
serializes preparation; retries discard an interrupted private staging directory.

Retry the ordinary service start or `ummanu memory reindex --instance INSTANCE`; recovery uses
the same loader on retry. An existing verified prepared directory needs no hub access. On a
checksum or missing-file error, repair the named cache file from the pinned revision and retry.
The loader refuses the damaged model before publishing an index; the previous index and canon
remain available on disk. No cache clearing or dependency overrides are required.

`host.memory_model` and `host.memory_dim` select the embedding model and its matching dimension
(defaults `intfloat/multilingual-e5-large` and `1024`). Install, recover, explicit memory reindex and
the memory service resolve the same settings. A recovery retry rebuilds an incompatible, legacy or
unreadable index without reimporting an already-restored board.

The legacy `host.memory_reindex_python` and `host.memory_reindex_script` overrides affect only
explicit `ummanu memory reindex --instance INSTANCE`. With neither set, it uses the product indexer.
Setting either requires both: an executable Python file and an existing script; an incomplete pair
is refused. The script receives `--canon`, `--export`, `--target-db`, `--model` and `--dim`, with
`MEMORY_THREADS` and `MEMORY_CACHE_DIR` in its environment. Automatic install and recover use the
product indexer and ignore both overrides.

Heads run on `local-pty`, which ships with the product: no host-owned head runtime is installed,
ordered after or reported (A20 step 9, [Head runtime](HEAD_RUNTIME.md#orca-migration-history)).

## Data plane

```bash
python3 -P -m ummanu data init --instance INSTANCE
python3 -P -m ummanu data export --instance INSTANCE [--copy-transcripts]
```

`data init` creates the local layout and manifest. The memory-fact canon is
`INSTANCE/state/memory/facts`; the data directory keeps its export and index. `data export` writes
normalised board, memory, run, transcript and artifact exports; without `--copy-transcripts` only a
transcript inventory is kept. Transcripts come from `~/.claude/projects` and from the Codex sessions in
`DATA_DIR/codex-home`, in the `UMMANU_CODEX_HOME` of the command's own environment, in the legacy Orca
home and in `~/.codex`. Each workspace's `TASK.md` and `REVIEW.md` come from `DATA_DIR/workspaces` and the
legacy `~/orca/workspaces`. The command, like `backup create`, prints how many files each place gave and
warns when an expected one does not exist.

## Checkpoint writer

The snapshot exporter, its cadence and validation gate are in [Recovery](RECOVERY.md#writers).
Operationally: `ummanu-checkpoint.timer` starts the writer every minute, outside the dispatcher tick,
and checkpoint export and the cut run at most once per five-minute window (a due push forces a fresh
preparation). The gate is
fail-closed: pending task audit, an `export.json` counter mismatch or a detected secret blocks the
commit, the reason goes into `DATA_DIR/dispatcher/checkpoint-state.json`, and the next run retries.

The shipped memory pack `packaging/memory/product-ummanu` is materialized into the memory canon
during install and upgrade, with its ownership and digest record in
`INSTANCE/state/memory/packs/product-ummanu.json`. It publishes facts under `product:ummanu`. A
local fact at a shipped id stops the upgrade. `ummanu upgrade --no-pull` still compares the
checkout's pack digest to the ledger and restarts the memory service when reconciliation changed it.
The ledger stays `pending` until the export is published and readable by the service user; the next
upgrade retries.

### Memory access from Claude and Codex

Install and upgrade reconcile an installation-owned `po_memory` stdio MCP entry in the installation
user's `~/.claude.json`, `~/.codex/config.toml` and `DATA_DIR/codex-home`, preserving login state
and unrelated entries. The command is `PRODUCT_ROOT/.venv/bin/ummanu-memory-po-bridge`; its
environment names only the grant directory and loopback Memory URL, and no bearer is stored. A Codex
config that cannot be rewritten without changing another setting is left as it is and the step fails,
naming the file and what to change by hand.

The entry applies to Claude or Codex processes started afterwards; restart existing sessions to get
`po_memory`. `ummanu shell` and dispatcher-launched heads use the direct HTTP Memory endpoint with
a role-bound capability instead; a worker or reviewer gets scope `project:<card-project> +
product:ummanu`.

Inspect without exposing credentials:

```bash
ummanu upgrade --dry-run --no-pull --instance INSTANCE
rg -n 'po_memory|ummanu-memory-po-bridge' \
  ~/.claude.json ~/.codex/config.toml \
  DATA_DIR/codex-home/config.toml
```

### Claude account per profile (`claude_settings`)

Every `claude` profile draws on the login the `claude` CLI finds for the runtime user
(`~/.claude/settings.json`, `CLAUDE_CODE_OAUTH_TOKEN`, `~/.claude/.credentials.json`). A profile that
has to run on another Claude account names a settings file of its own:

```toml
[resources.claude-second]
account = "claude-subscription-second"
probe = "python3 -P -m ummanu.runtime.resource_probe --resource claude-sub --claude-settings /home/dev/ummanu-data/claude-accounts/second.settings.json"

[profiles.claude-opus-high-second]
resource = "claude-second"
adapter = "claude"
model = "opus"
effort = "high"
claude_settings = "/home/dev/ummanu-data/claude-accounts/second.settings.json"
runtime = "local-pty"
fallback = ["codex-terra-high"]
```

The head is launched with `claude --settings <file>`. Claude Code layers that file over the user's
settings, so its keys win, and the file holds the account as
`{"env": {"CLAUDE_CODE_OAUTH_TOKEN": "..."}}` (a `claude setup-token` value). The command line, the
run record and the routing journal carry only the path; keep the file `0600`, owned by the runtime
user, and outside the instance directory so the instance export never sees it. Everything else
(skills, hooks, `~/.claude.json` trust, session transcripts under `~/.claude/projects`) stays the
runtime user's, so vitality and usage readers need nothing new. The path must be absolute; a
non-`claude` profile that sets it is refused when the registry loads.

Give such a profile its own resource whose probe passes the same file with `--claude-settings`: the
resource then turns red on that account's own limit, and the other account's resource is unaffected.
Route work onto it by pinning the profile on a sprint (`sprint create --observer/--worker/--reviewer`)
or a card; role defaults keep their profiles. PO turns use such an account without pinning: a claude turn
runs on the first claude account not held red (the CLI's first resource, then each resource a profile
reaches through `claude_settings`) and a turn refused for its account moves to the next ready one before
the other CLI. Check a file before routing to it:
`claude --settings FILE -p --model haiku "Reply only PONG" </dev/null`.

### Confining a profile's heads (`sandbox`)

A head runs as the runtime user and can read whatever that user can: other projects' checkouts,
agent profiles, every transcript under `~/.claude/projects`, the installation's state. A `claude`
profile whose heads must not see that (one on an account other people can see, for one) sets:

```toml
[profiles.claude-opus-high-second]
# ... as above, plus:
sandbox = true
sandbox_read = ["/home/dev/.hermes/hermes-agent"]   # optional extra read-only roots
```

Each head of the profile then starts under `src/ummanu/runtime/head/sandbox.py`, which forks the
`claude` command into a Landlock ruleset (Linux 5.13 or later; `cat /sys/kernel/security/lsm` must list
`landlock`) and brokers its `connect()` calls through seccomp user notification. The head reads the
system, `~/.local/bin`, `~/.local/share/claude`, `~/.rustup`, `~/.cargo/bin` and the cargo config, the product checkout, the
installation's configuration (`instance.yaml`, `board-store.env`, `heads`, `projects`, `skills`,
`adapters`), the dispatcher's state directory and `DATA_DIR/data-manifest.json`, `~/.bashrc` and
`~/.profile`, its project's git store, its profile's `claude_settings` file and the `sandbox_read`
roots (a single file there is bound to its inode: a file its owner replaces by renaming over it is
refused from then on, so name its directory instead). It writes its workspace, that store's objects, refs and its own worktree admin dir, the cargo
caches, its own transcript directory, a private `/tmp/ummanu-sandbox-<uid>/<digest>` (its `TMPDIR`;
`/tmp` itself is refused, so the broad-check wrapper makes its per-run scratch there instead of in
`/tmp`, leaving a check 56 of the 108-byte Unix socket path for uid 1000) and the board's lock files. Its role, bound by the launch command (`BOARD_ROLE`, and for a worker or
reviewer `UMMANU_HEAD_CARD`), adds only what that role needs: a worker or reviewer writes its own
card's `DATA_DIR/artifacts/bodies/<card>/`, a reviewer also reads its own card's review documents in
`DATA_DIR/artifacts/prompts/<card>/` (both kept `0700`; the dispatcher's
`UMMANU_DISPATCHER_BODY_DIR`/`UMMANU_DISPATCHER_PROMPT_DIR` overrides are followed; other cards' prompts and bodies
stay refused), and
a worker, reviewer or observer reads `DATA_DIR/sprints/` (the reserved-project index, no secrets) and
writes only its `active-repositories.lock` and `admission.lock`, which the sprint guard of
`task move`/`task comment` and `sprint resume` take; such a head skips the index refresh, and any other
confined role's refused index write is an error. Everything else in
the home is refused by the kernel.

The board commands scrub secrets before they write, and the head can read neither the secret store
nor `runtime.env`. The launcher marks its child `UMMANU_HEAD_SANDBOX=1`; in a marked process a secret
store or env file the kernel refuses is skipped, and the sensitive-named values of the process's own
environment are scrubbed instead (a value the head cannot read cannot reach its text). Outside the
sandbox, or when the store can be read, it is read as always and a refusal stays an error. The git store is
the `repo` of `projects/<project>.yaml` for a workspace under `DATA_DIR/workspaces/<project>/`, or
the observer repository for `DATA_DIR/workspaces/observers/`; the head's own `.git` pointer only picks
a worktree inside it.

The broker performs each `connect()` itself, on a duplicate of the head's socket and from its own copy
of the address, so the head cannot change the address after the check. It allows a Unix socket inside
a write root (and systemd-resolved). Loopback, this host's own addresses and private, link-local and
shared ranges (containers, the LAN) are reachable only on the board port, the memory service (8077),
DNS (53) and listeners the head opened itself; any public address is reachable (GitHub, Anthropic). A
vsock address (the host or its VMs) is refused. TCP Fast Open sends and io_uring are refused.

Claude Code runs with `CLAUDE_CONFIG_DIR=~/.local/state/ummanu/head-sandbox/claude/<digest>`, one per
workspace: settings, trust, `~/.claude/CLAUDE.md` and the skills the product and installation
manifests declare, rewritten at each launch without following anything the head left there. Its
`projects/` links the workspace to the usual `~/.claude/projects/<workspace>`, so transcript and
vitality readers are unchanged. The user's hooks, status line and `CLAUDE_CODE_OAUTH_TOKEN` are not
inherited, so the account comes from `claude_settings` alone. The cleanup that removes a card's or an
observer's workspace removes its temp and Claude config directories too; the transcripts stay.

The launcher refuses to start the head, never runs it unconfined, when the kernel lacks Landlock or
seccomp user notification, or when any root resolves to the home directory or a directory above it.
Known limits: the board store is reached with the installation's credentials, so `ummanu task`,
`sprint` and `issue` still read every project's cards; `ummanu knowledge write` fails because the
knowledge tree is not writable; on a kernel before Landlock ABI 6 the head can still signal the
runtime user's other processes and read their `/proc/<pid>/cmdline` (not their environment, memory or
files); the host's own git commands in the workspace still read the config the workspace points to; and
only `connect()` is brokered, so a datagram sent with a destination address (`sendto`/`sendmsg` on an
unconnected UDP socket) reaches any port on loopback, this host and the LAN.

Check a profile by hand from a worktree of its project:

```bash
cd DATA_DIR/workspaces/PROJECT/SOME-WORKTREE
~/ummanu/.venv/bin/python3 -I ~/ummanu/src/ummanu/runtime/head/sandbox.py \
  --workspace "$PWD" --product-root ~/ummanu -- /bin/sh -c 'ls ~/projects; ls ~/.claude/projects'
```

Both listings must end in `Permission denied`.

### Codex home (`CODEX_HOME`)

Every Codex head launched by the dispatcher, and the `openai-sub` resource probe, runs with one
`CODEX_HOME`, resolved at each launch in this order:

1. the profile's `codex_home`;
2. `UMMANU_CODEX_HOME`;
3. `DATA_DIR/codex-home`, when it holds a login (a non-empty `auth.json`).

With none of them the launch fails closed: no Codex head starts, and the refusal names the fix, "log
in under `DATA_DIR/codex-home` (`CODEX_HOME=DATA_DIR/codex-home codex login`), or copy an `auth.json`
there". There is no fallback to the legacy Orca home (`~/.config/orca/...`).

Rung 3 needs to know the data dir. It comes from `UMMANU_DATA_DIR`. The production dispatcher
tick, the background agents and `ummanu shell` set that variable for their own run from the
selected instance, and the web unit sets it in its unit file. A process with no data dir, no profile
`codex_home` and no `UMMANU_CODEX_HOME` is refused.

Install and upgrade (the `codex-home` step) copy `AGENTS.md` and `config.toml` into
`DATA_DIR/codex-home` if they are missing. It is the only CODEX_HOME the installation manages: the
legacy Orca home is neither seeded nor reconciled, and is not moved or deleted either (that is a PO
action, if ever). Neither step copies or writes `auth.json`.

The managed home must hold the full `[mcp_servers.po_memory]` bridge entry (`command`, `args`,
`env`). Each head is launched with `-c mcp_servers.po_memory.enabled=false`, and on a home without
the entry that override creates a table with no `command` or `url`: Codex then refuses every command
with `invalid transport in mcp_servers.po_memory`. The packaged `config.toml` therefore carries no
such table. Seeding writes the entry into each `config.toml` it creates, in the same step. The
upgrade's `memory-clients` step reconciles it in `DATA_DIR/codex-home` whenever that directory
exists, since a login alone is enough for heads to select it: a file the home lacks is seeded first
through the same copy-once path, so the packaged defaults are never skipped, whichever of the
`memory-clients` and `codex-home` steps reaches the home first.

Check the login as the installation user:

```bash
ummanu doctor --offline --instance INSTANCE | grep 'codex home'
#   error: codex home: no Codex login for this installation: log in under DATA_DIR/codex-home ...
CODEX_HOME=DATA_DIR/codex-home codex login
ummanu doctor --offline --instance INSTANCE | grep 'codex home'
#   codex home: DATA_DIR/codex-home (data-dir home)
```

`doctor --json` returns the same answer in `codex_home` (`path`, `kind`, `data_dir_home`,
`login_missing`, `codex_required`). A missing login is a red finding (`codex_home_login_missing`,
with the fix text) whenever an installed head profile runs on the `codex` adapter; an installation
with no Codex profile only prints it.

Every session reader scans the `sessions/` of the current home and of the data-dir home, whichever
exist, and, read-only, the legacy Orca home's `sessions/`: on 2026-09-24 the curator had not yet
ingested 468 of the 3217 rollouts there (`runtime/codex_home.py`, `_LEGACY_SESSIONS`, which goes once
the curator's watermark names every one). No head is launched there. This covers the watchdog's
activity signal, the delivery confirmation for service heads, the dispatcher's continuation recovery
proof and the curator. Each reader counts a session only once. An explicit sessions override
(`UMMANU_CODEX_SESSIONS`, `UMMANU_CODEX_SESSIONS_DIR` or their `TA_*` aliases) is still the only root
while it is set.

### Read-only checkpoint and quiet-tick check

Observe an ordinary, already-authorized board transition; do not create a card change, invoke
`production-tick`, change a timer or force a push for this check. Before and after the next scheduled
tick and checkpoint run:

```bash
ummanu status --json --instance INSTANCE
ummanu dispatcher production-observe --instance INSTANCE
ummanu doctor --instance INSTANCE
journalctl -u ummanu-dispatcher-production.service -u ummanu-checkpoint.service --since "TIME"
```

A changed normalized board or run export gives one local checkpoint commit in the next due checkpoint run
(not an immediate push), visible under `checkpoint` in `status` and `production-observe`; `doctor`
reports a blocked gate, push failure, lag or divergence.

A quiet tick shows no card transition, `unchanged` checkpoint evidence, and for every
`observer-reconcile` result only `observer-live`, `observer-waiting` or `observer-idle` (or none). Any
other observer action — delivery, launch, relaunch or adoption, or an unrecognized one — fails the
observation.

## Status and doctor

`ummanu status --json --instance INSTANCE` is the read-only operational snapshot and safe to poll.
It reports managed services and timers, projects and heads, active dispatcher attempts (workspace,
watchdog liveness, progress, respawn state), sprint observers, pause state, checkpoint freshness,
memory index state, and host disk, memory and load. A live run reads each head's liveness the way the
dispatcher's watchdog does (`command_terminal_status`: the pid heartbeat and the exact-run provider
cursor) into the watchdog's `panel` field; `--offline` reports it as `not-probed`.

`ummanu doctor --json --instance INSTANCE` evaluates invariants over the same snapshot and exits
non-zero for a broken or unavailable host. Use `status` for what is running and `doctor` for what
needs repair. `--findings-only` prints only `schema_version`, `ok` and `findings` with the same exit
code and does not collect the status snapshot. Doctor's `status.installation.sprints` carries
open sprints only, with closed and stopped ones as counts in `terminal`, so its output does not grow
with sprint history; `status --json` keeps every sprint.

Doctor measures free bytes on the filesystem containing the configured `data_dir` (or its nearest
existing ancestor). Below 10 GiB it reports `root_disk_low` with `free_bytes` and
`threshold_bytes`; a failed or malformed probe reports `root_disk_unavailable` and exits as
unavailable. The threshold and the seven-day build-cache age are defined once in
`ummanu.infra.host_space_policy`. Offline doctor skips the host probe; dry-run remains read-only.

The same 10 GiB threshold admits work on the filesystem containing `DATA_DIR/workspaces`. Below it,
or when the probe fails, the dispatcher claims no Ready `code` card: each stays in Ready with a
`skipped_ready` reason naming the free space and the threshold in whole GiB (`workspaces filesystem
has 9 GiB free, below the 10 GiB admission minimum`) or `free space on the workspaces filesystem is
unknown`, visible in `sprint status` under `work.ready_skips` and, after a long streak, as a card
comment. Other card types are claimed as usual. Under the same condition `ummanu checkpoint-run` does
no checkpoint work, prints `{"status": "refused", "step": "checkpoint-run", "reason": ...}` with the
same reason, and exits 1, so `journalctl -u ummanu-checkpoint` shows the refusal and the unit fails.
Both resume on their own once space is freed.

The `recovery` object is shared with doctor:

- `resources` lists every resource in the installed head registry. `source` separates a fresh
  `dispatcher-cache` verdict, a `live-read-only-probe` and an unavailable observation; `freshness`,
  `observed_at`, `age_seconds` and `observed_state` expose staleness. Status never probes; doctor runs
  bounded read-only probes unless `--offline`. Neither writes the dispatcher cache.
- `credential_consumers` lists the managed checkpoint consumer (provider CLI logins stay unmanaged)
  and one `project-git:<project>` row per registered project with a checkout: `transport`,
  `managed_readiness`, `state`, `source`, `supported_next_action`. GitHub HTTPS rows take the managed
  state; local rows are `not-applicable`, SSH and other non-HTTPS `ambient/manual-bypass`, other HTTPS
  hosts `refused`. Consumer readiness does not borrow the last push outcome, and a locked store is
  `locked/unverifiable`. While any project uses an unmanaged HTTPS origin, doctor says to keep an
  ambient credential helper.
- `materializations` has one row per target file of the secret catalog (`runtime-env` and each
  `file` path): `path`, presence, `kind` and `mode`, and `variables`, one entry per variable that
  `ummanu secret materialize` would `add`, `overwrite` or `drop` there, each with its `secret_id` (a
  dropped variable takes the id of the catalog entry naming it, else the id `secret import` would
  give it). `live` is `present`, `missing` or `unreadable` (`live_reason` says why; a file the env
  parser refuses is unreadable). Doctor compares an overwritten value with the installation key and
  reports `equal`, `differs` or `unreadable`; without a usable key `comparison` and the value read
  `locked`. Status matches names only (`not-compared`). No value or digest is ever printed, and no
  recovery phrase is read. `materialization_error` names a catalog the rows could not be built from.
- `credential_files` lists the presence, never the content, of every catalog `file` target and of
  the file a resource probe reads its key from, with `expected_by`. A resource whose probe runs the
  builtin `--resource openrouter` probe names that file (`UMMANU_OPENROUTER_ENV_FILE`, else
  `~/.hermes/.env`) as its `probe_credential_file`; an installation with no such probe expects none.
- `paths`, `catalog_envelope_divergences` and `bypasses` are metadata-only. `bypasses` starts from the
  remote of the repository the checkpoint publishes and is empty until that repository has one. An ambient
  `~/.git-credentials` is a `manual-only` bypass row and never an expected credential file. Every
  unsupported row carries `supported_next_action`.

`doctor` raises secret-store findings when catalog and values diverge, when the key is missing or
unusable with a non-empty catalog, when the key is wider than `0600`, and for every stored value the key
does not open, by secret id. Without a usable key it says that the values were not checked. It raises
`materialization_divergence`, naming the path, variable and secret id, for every variable
materialize would drop or overwrite with a different value, and once for a live target file it
cannot read by variable. It raises `credential_file` for each missing or unverifiable expected
credential file; a missing `file` target raises that finding only, not a `materialization` one.
Text doctor prints each materialization row with its target, path and variables; the secret ids
appear only in `--json`.

With the production dispatcher enabled, the observer-root repository under the data directory belongs
to the installation. It is created on the first observer launch, so its absence on a fresh
installation is no finding. `reconcile` neither creates nor deletes it.

`host.processes` has one row for each of the web, memory and PO units the installation expects:
the unit's `active` state, the `product_revision` its process receipt records (`receipt_revision`, or
the reader's missing or malformed reason in `receipt_error`), the production checkout HEAD
(`checkout_revision`, or why it is unknown in `checkout_error`), `stale`, a `state` and the `line`
doctor and the dashboard show. The checkout is the one `ummanu upgrade` pulls (`UMMANU_REPO`, else
`~/ummanu`); a fixture host gives it in `product-revision.txt`. `stale` is null unless the unit is
active and both revisions are known, so an unreadable checkout is unknown, never current. `--offline`
and a dry run without `--host` inspect no unit and read no checkout; every row is then `unknown`.

Doctor raises one finding per active web, memory or PO unit that is stale or has no readable
receipt; a current, stopped or uninspected unit raises nothing, and an unknown checkout shows only in
`host.processes` and the dashboard:

| code | message | what to do |
| --- | --- | --- |
| `process_stale` | `` web runs a0ce250d1111, checkout is 25dbe3972222; run `ummanu upgrade` `` | the process still runs the code it started on; `ummanu upgrade` restarts it onto the checkout |
| `process_receipt_unreadable` | `` po: the PO process receipt is missing; run `ummanu upgrade` `` (or `is malformed`) | nothing binds the process to a revision; `ummanu upgrade` restarts it and writes a receipt |

Timer-started oneshot units are neither required enabled nor active; their state is still
reported. No unit outside the installation's own is expected or probed; before A20 step 9 the
host-owned Orca unit was ([Head runtime](HEAD_RUNTIME.md)).

Doctor also writes the owner's `provider_red` notice for a resource whose probe verdict is
`unauthenticated` ([Owner events](operations/owner-events.md#owner-events)); `--dry-run` writes none, and nothing else of doctor
writes anything.

## Record reconciliation and controlled divergences

Before advancing cards, every production tick walks the dispatcher records whose card is not among the
active (In progress, Validate, CI, Review, Assessment) cards, re-reads that card from the board immediately
before acting, and drops the record if the card really is out of the cycle (`record-removed` with the
reference and state). It touches bookkeeping only: the workspace and terminal stay, and dealing with them is
the PO's decision. If the board is unavailable the record is left for the next tick.

A controlled divergence records a board answer the dispatcher did not expect (a claim mismatch and
similar) with expected and actual values. While its card stays active it is open: `status --json` and
`doctor --json` list it and `doctor` raises an unresolved-controlled-divergence finding, including
under `--offline`. The same reconciliation pass closes it, with time and reason, once the card leaves
the active cycle.

`dispatcher.divergences` carries the open count, total and open items (reference, reason, open time).
`dispatcher.reconciliation` carries the tracked record count, the last tick finish time and the last
reconciliation pass time (`null` until a pass has run). `dispatcher.state_error` says why the dispatcher state
file could not be read; it is `null` when the file was read or does not exist yet. With an error `phase` is
`unavailable` and the other fields taken from that file are blank rather than facts (the pause is stored
elsewhere and stays true), `status` prints the error in place of the last tick, and `doctor` raises it as a
dispatcher finding, including under `--offline`.

## Connecting a project: gate and stale-input recovery

Stage contract, identity fields and re-onboarding semantics are in
[Protocols](protocols/installation.md#connecting-a-project). This is the order of work.

### Identity and mutable binding fields

Identity is `id`, `repo`, `adapter`, `default_branch`, repeated verbatim by the draft, the provision
task and the gate result; the provision result carries only `id` and `adapter`, and provisioning
rejects a mismatch as foreign. `plane`, `policy.code_concurrency` and the other mutable fields carry
over on a repeat `project add`, so refreshing a draft does not reset routing.

`project add` writes no `orca_binding`: a new project runs on local-pty heads in git workspaces.
`orca_binding` is optional legacy (A20 step 8). An existing one is kept; only curator routing reads
it, and card placement never does.

### Stale input or an invalid schema

Validity is checked first, freshness second.

A schema-invalid input never mentions HEAD: `project add` answers `draft.invalid`, and
`provision-*` and `gate` answer `draft_invalid` and publish nothing. Errors name a schema path. A
failed `project add` prints diagnostics but writes nothing; fix the source the errors name.

Stale input means the default branch gained a commit after the draft was written.
`provision-start` and `provision-apply` answer stale with the expected and actual scanner heads; the
gate publishes a stale result with a `stale.input` finding. The gate reports a conflict for other
desyncs: provisioning not drafted, an unreadable or invalid canonical adapter, or an enabled binding
with no matching passed result.

To tell them apart, compare the scanner head in `<data>/onboarding/adapter-drafts/<id>.yaml` with the tip of the
default branch. Different: stale, recover below. Equal and still refused: the named artifact is at
fault; do not loosen the guard, schema or policy.

Five `not-run` checks appear only when the gate on a fresh disabled draft saw HEAD move before building
its worktree; a stale result published mid-run keeps completed checks. A stale result on an enabled
binding exists only in command output.

### Refreshing a disabled draft

Do not edit instance files by hand; each stage rewrites its own artifacts.

```bash
python3 -P -m ummanu project add PROJECT_PATH --instance "$INSTANCE"
python3 -P -m ummanu project provision-start PROJECT_ID --instance "$INSTANCE"
# the provision agent writes result.yaml next to task.yaml, taking run_id and scanner head from the task
python3 -P -m ummanu project provision-apply PROJECT_ID --instance "$INSTANCE"
python3 -P -m ummanu project gate PROJECT_ID --instance "$INSTANCE"
```

A clean run: `project add` prints an ok scanner status and pending provision; `provision-start`
answers `task_ready` with the `task.yaml` path; `provision-apply` answers `drafted` with the binding
disabled; `gate` answers `passed`. Exit 0 only for success; any refusal exits 1.

There is no commit step. The binding (`projects/<id>.yaml`) and the canonical adapter
(`adapters/<id>.yaml`) are written into the live root, and the next snapshot exporter window carries
them ([Recovery](RECOVERY.md#writers)).

- `project add` rescans. If HEAD changed, provision and gate state reset to pending and the stale
  canonical adapter is deleted in the same transition. Uncommitted project changes are not read.
- `provision-start` is idempotent per run id (a digest of identity, scanner head and onboarding
  cycle).
- `provision-apply` reads `--result PATH` or the default path, rejects a foreign run id or scanner
  head, publishes the canonical adapter and keeps the binding disabled.
- `project gate` builds a temporary worktree at the recorded head, runs setup, smoke and validation,
  and is the only stage that enables the binding.

`project add` on an enabled binding refuses ("existing binding is enabled"). Run `project gate` on it
first: a stale input clears the enable and returns the project to the disabled state recovery starts
from.

A disabled binding on another adapter (typically `adapter: inventory-only`) is moved onto the
project's adapter by `project add` and stays disabled; its provision and gate state reset, a stale
`adapters/<id>.yaml` is deleted. An enabled binding on another adapter refuses, with `--re-onboard`
too ("existing binding has conflicting adapter").

### Re-onboarding an enabled legacy project

A project with `enabled: true`, a canonical adapter and no draft, provision run or gate result makes
the gate refuse with "enabled binding has no matching passed gate result". `--re-onboard` is the only
supported way out; do not edit the binding or adapter by hand:

```bash
python3 -P -m ummanu project add PROJECT_PATH --re-onboard --instance "$INSTANCE"
python3 -P -m ummanu project provision-start PROJECT_ID --instance "$INSTANCE"
python3 -P -m ummanu project provision-apply PROJECT_ID --instance "$INSTANCE"
python3 -P -m ummanu project gate PROJECT_ID --instance "$INSTANCE"
```

Identity must still match and the binding must validate; otherwise the command writes nothing and the
enable stays. `plane`, `policy`, `remote` and `orca_binding` carry over. On an already disabled
binding the flag does nothing.

A refusal or I/O error restores every touched file. After a crash or kill, rerun:

- killed after the draft, before the binding: the enable is still in place; rerun `project add
  --re-onboard`;
- killed after the binding, before the adapter delete: the binding is disabled; a plain `project add`
  deletes the stale adapter.

### Verifying the result

Read the three artifacts. Drafts, provision runs and gate runs are generated state under the data
directory (`$DATA`, `instance.yaml` `data_dir`); the binding is configuration in the instance:

```bash
cat "$DATA/onboarding/gate-runs/<project>/<run-id>/result.json"
cat "$INSTANCE/projects/<project>.yaml"
cat "$DATA/onboarding/adapter-drafts/<project>.yaml"
```

A passed result has empty findings, the four identity fields, scanner head and provision run id, the
adapter digest, and five passed checks: `clean_worktree`, `setup`, `smoke`, `validation`,
`artifact_policy`. The binding holds the identity and `enabled: true`; the draft's gate block is
passed with the same checks.

Verify by reading, not by running `project gate`: on an enabled binding it can change state.

- HEAD and adapter digest unchanged: returns the published passed result, exit 0, no change.
- HEAD moved, or the adapter was rewritten: clears the enable, prints a stale result, exit 1.

A clearing rewrites only the binding (disabled) and the draft (gate block failed, `stale.input`, five
`not-run`); the older passed result file stays on disk and the printed stale object may still show
passed checks. A result file describes its run, not current freshness.

`provision-apply` and `project gate` restore every touched file on an I/O error. After a crash or kill,
rerun the same command: the draft (for `provision-apply`) and the binding (for an enable) are written
last, so an unfinished transition enables nothing, and a gate that finds its own passed result without
the enable runs all checks again. Only a pass withdrawn by a clearing answers "passed result is
superseded".

### What this lifecycle does not prove

The gate does not check forge configuration. Without an explicit validation command it runs `git diff
--check HEAD`; a passed validation does not mean branch protection exists.

Each setup command, the smoke command and `validation.command` run with one fixed limit of 300 s on
the pipeline host; the adapter cannot change it. A command killed at the limit fails its check with
"timed out after 300 s (onboarding gate limit)". Keep `validation.command` a short environment proof,
not the whole suite: a suite that outgrows the limit passes the gate once and then blocks every
re-onboarding. With `ci: github` the gate is the only reader of `validation.command`, so narrowing it
changes no card protection.

The mechanical gate reads `validation.required_checks` from the adapter:

- set: only those names (Actions check-run name or legacy status context) colour the card; missing
  or unfinished leaves it pending for the pending watchdog, a failed one makes it red, all successful
  make it green. Other checks do not matter;
- unset: every check on the SHA counts and any failure makes it red; green also waits until every
  workflow run on the SHA has completed, because GitHub posts a job only after the jobs it needs. A run
  waiting for a manual approval therefore holds the card pending: declare the checks to avoid it.

## Changing installation config

Installation config is the live root's exported files: `instance.yaml`, `projects/`, `adapters/`,
`heads/heads.toml`, `persona/`, `skills/manifest.toml` and the curated `state/knowledge` and
`state/memory`. The live root is not a code project. No card branch lands in it: a card whose project
repository resolves to the live root is refused at admission ("project 'ID' names the live root PATH
as its repository"), before any workspace or head exists, and a release refuses it again (`nothing
was merged: ...`). Project registration has its own commands
([Connecting a project](#connecting-a-project-gate-and-stale-input-recovery)).

Any other config change is an operation card, executed in place, then:

```bash
python3 -P -m ummanu config check --instance "$INSTANCE"
```

It needs no Git and reads the live root the same with or without `.git`. Two checks:

- schema validation: `instance.yaml`, every binding, adapter and onboarding draft, and the data
  manifest, the same read the dispatcher makes every tick;
- the old-name guard ([Rename](RENAME.md#guard)): every exported path and text file, as the next
  cut copies it. The old product name passes only where an allowlist row covers it: the Hermes agent's
  own spellings, `secretary-instance`, old card refs, the `source:`/`supersedes:` lines of memory
  facts, and whole-file history (`state/knowledge`, except undated runbooks and `plans/current-*`).

Files outside the export allowlist (`runtime.env`, `board-store.env`, `secrets/installation.key`,
generated heads and onboarding state) are never opened. Each finding is one line on stdout and any
finding exits 1:

| finding | meaning |
| --- | --- |
| `schema: <file>: <field>: <message>` | the dispatcher would refuse this config; fix it first |
| `<path>:<line>: '<match>' in '<text>'` | the old name in an exported file, outside the allowlist |
| `<path>: path carries '<match>'` | the old name in an exported path |
| `export: ...` | a symlink or non-regular entry at an exported path; the exporter would block on it too |

A clean root prints `ummanu config check: ok (N exported file(s) in PATH)` on stderr and exits 0.
There is nothing to commit: the next exporter window carries the change.

## Starting a sprint

A person starts a sprint through an interactive ummanu session using the ummanu role skill
`open-sprint` (delivered by `ummanu role-skills sync`, in both Claude and Codex targets). The skill
gathers live context, checks that no other open sprint holds the needed repositories, interviews on
unresolved product forks and fixes a checkable Definition of Done. The goal is the person's choice.
A sprint needs its Product, at least one open Issue and at least one reserved registered project; an
installation holds one open sprint unless [two open sprints](#the-two-sprint-pilot) are enabled, and a
project another open sprint reserves is a resource conflict.

```bash
python3 -P -m ummanu sprint create --role po --actor <actor> \
  --goal "<one sentence>" --dod-file DOD.md \
  --product <product-id> --issue issue:<ID> --project <project-id> \
  --observer <head-profile|none> \
  --repository <repo> [--repository <repo>]
python3 -P -m ummanu sprint show --ref sprint:<ID>
python3 -P -m ummanu sprint status --ref sprint:<ID>
```

After that the sprint is not driven by hand: the production tick launches the observer head,
intervention goes through [comments on the entity](#a-po-comment-on-a-running-sprint), and status is
read with `sprint status`, `sprint list` and `task list --sprint`. The sprint entity is checkpointed
and restored with the cards ([Recovery](RECOVERY.md#what-the-checkpoint-contains)).

Goal, Definition of Done, repositories, status, budget, current card and resume are entity fields; a
knowledge document holds only the "why" and a pointer to the sprint reference.

## What is running right now

```bash
python3 -P -m ummanu sprint list                      # every sprint, with what each is doing
python3 -P -m ummanu sprint list --status open        # only the ones that are open
python3 -P -m ummanu sprint status --ref sprint:1431  # one sprint, plus its own fields
```

Both are reads over the same protocol operations and print one JSON document; the listing's
`sprints.items` entry and the watched sprint's `work` are the same object. Read it in this order:

1. **`status` and `current_task`.** `sprint status` prints the sprint's `status` as its first key.
   A closed sprint has no current card: `current_task.ref` is null (as it is in `sprint show`). A
   stopped sprint keeps the card it stopped on with `live: false`. A sprint with two current cards
   lists each in `current_cards`, with its own `current_card_state` and `checks`.
2. **`waiting.state`** (`working`, `waiting`, `blocked`, `ended`, `unknown`) with `waiting.reason` and
   `waiting.source`. `unknown` means the card is in an active column and whether a head is behind it
   could not be established; the reason still names the column.
3. **`checks`** — the recorded mechanical gate for the current card: `green` (with
   `gate.attested_sha`), `not_green` with reason, `unknown`, or `not_applicable`. Nothing is re-run.
4. **`decision`** — the observer's last resume `entry` and its `freshness`.

### Reading an answer that is only partly available

Every section carries a `source` (`available` with read time, or `unavailable` with reason and
evidence age) and `source.name`. `unavailable` means "nobody could say", never "nothing". The top-level
`cards.source`, `journal.source`, `liveness.source` and `installation.source` say which sources
answered. Which section each source can take away is in
[Protocols](protocols/pipeline-reads.md#one-place-says-which-source-answered) and
[Protocols](protocols/pipeline-reads.md#what-a-sprint-is-doing).

- `checks.state: unknown` with an `unavailable` source: production state unreadable; with an
  `available` source: no dispatcher record for the card yet. It never means the gate failed.
- With an invalid config, an explicit `--data-dir` and a reachable board still answer; without
  `--data-dir` the command exits `1` with `backend_unavailable`.

Exit statuses: unknown sprint or malformed filter `2` (`not_found` / `validation`), a refusing source
`1` (`backend_unavailable`). `ummanu sprint show --ref` reads the entity record, comments included.

### A card waiting on its e2e run

A code card of a project that declares `validation.e2e` waits for its e2e run after green CI and its
review ([Protocols](protocols/e2e.md#the-e2e-stage)). While it does:

- the code card stays in **Review** (in **CI** when its review is skipped, in **Assessment** when an accept
  decision is waiting for a run); its heads are not re-launched and its gate is not re-read;
- `task show --ref <card>` carries `e2e`: `runs_dispatched`, the sprint whose e2e budget it spends
  (`budget`) or, outside every sprint, its own `run_cap` (3 plus the owner's raises), and per run the
  SHA, the dispatch id, `state` (`dispatching`, `identifying`, `waiting`, then the conclusion or the
  wait outcome), the run link and the wait card;
- a **wait card** titled `E2E run <workflow> for <card> @ <sha>` sits in Ready, then In progress, in the
  card's sprint; `task show` of it carries `wait` with the run link, the deadline, `last_observation`
  (`run <repo>#<id> is in_progress`) and `last_error`;
- the dispatcher's tick outcome for the card is `e2e-identifying` (the run is not named or its SHA not
  checked yet; at most 15 minutes; when GitHub's answer was lost, `recovery_settles_at` says when the
  lookup may attach a run) or `e2e-waiting`, with `run`, `wait_card`, `deadline`, `observation` and `runs_dispatched`.

When the run concludes, the wait card goes Done (or Blocked for a missed deadline, an unreachable run or a
cancel) and comments `[wait:<outcome>]` on the code card, and the code card moves on the next tick:
Assessment or the release on `success` (with a `## E2E — green` comment), In progress for rework on
`failure` (Blocked instead when the failure is classified as infrastructure, or when the card was already in
Assessment with an accept decision), Blocked on anything else. A newer base merged in the meantime does not
cost a new run when only base history came in and the card's own paths are unchanged: the attestation then
carries an `E2E/base reconciliation` line. To give up on a run, `task cancel` its wait card; the code card
is then Blocked. A Blocked card brought back on the same SHA dispatches a new run, charged like any other.

### Gate attestation replay

Assessment delivery and release audit share `dispatch/gate_lifecycle.py:accept_green_gate`.
Each delivery first admits a fresh `AcceptedGreenGate` against current HEAD and the declared
gate mode. The latest observation remains in `gate_attestation`; reviewer packets, candidate
selection and sprint gate reads consume that receipt. Comment effects in
`gate_attestation_effects` preserve their original receipt, delivery context, request and body.
Their SHA-256 identity covers candidate, base, mode, every check name/result/URL, the complete
check-set digest, attempt/ref/actor/stage, report and review baselines, reviewed commit and
e2e reconciliation facts. Observation time alone does not select another effect.

The dispatcher saves the frozen effect before `TaskWriter.comment`, whose global audit claim remains strict.
After the Assessment attestation commits, the normal exact-generation reviewer stop must succeed before the
write-ahead park intent and its Assessment move. Stop refusal keeps the card in Review and the retained
worker; with review skipped there is no reviewer to stop. A crash before the park intent re-admits the gate
and replays the saved comment bytes. A crash after park intent, or after the move before state save,
finishes the existing park and move identity. Release similarly replays its comment before the separate
merge effect. A frozen comment never supplies current gate admission.

Released old-format comments, including an overwritten observation timestamp,
are supported through authoritative `audit.committed_event` and `TaskReader.show` reads. Adoption
requires successful commented kind, exact request/ref/dispatcher actor/marker, event id, one
original board body with the immutable audit digest, the canonical receipt/reconciliation
grammar and matching delivery context and fresh receipt semantics. The old Assessment key binds
the review baseline; a legacy release comment predating the current review baseline cannot be
adopted for that delivery. An independently admitted new receipt or reconciliation selects a
distinct v2 semantic request. Missing, unreadable, ambiguous, staged or unrelated legacy evidence
refuses delivery. Recovery does not rewrite audit facts or infer bytes from a current timestamp.
New additive dispatcher fields default empty when an older record is loaded; the body grammar
and latest receipt remain compatible with existing reviewers and observer consumers. Refresh
the ummanu dispatcher through its supported upgrade route before continuation; an older
dispatcher does not understand the v2 effect fence and must not resume its mutable writer path.

The caller uses the existing durable refusal/escalation convention: every failure records ref,
attestation stage, exact request, committed kind/ref/event and an operator-action reason in the
card record and degraded tick outcome. Three consecutive identical failures, persisted across
restarts, produce one idempotent operator comment and `gate-attestation-stalled`. The count caps
at three; later ticks create no additional comments or moves. Successful strict replay clears the
episode. Payload bodies, credentials and transcripts are excluded from diagnostics. Restore
authoritative evidence or investigate the conflicting ownership through supported audit reads;
changing a request's persisted audit identity is never a recovery action.

### When the e2e run budget is spent

Every e2e run pays for stands, so each sprint has an e2e run budget: 3 runs unless `sprint create
--e2e-budget N` said otherwise (sprints opened before it have 3). `sprint show --ref sprint:<N>` and
`sprint status --ref sprint:<N>` carry `e2e`, whose `summary` reads `e2e: <used> of <budget>`, with the
cards that spent the runs (`cards`) and each run (`charges`). Contract in
[Protocols](protocols/e2e.md#the-e2e-run-budget).

When a card of the sprint needs a run and none is left, nothing is dispatched. If a
standing `e2e_refusal` of yours already covers the sprint, the card goes to Blocked with it and no
decision card is cut. Otherwise the card is not Blocked. What you see:

- a `decision` card titled `E2E budget spent: sprint:<N>: PO disposition`
  in the sprint, listing the card waiting for e2e, every run spent with its link and result, and the
  question: raise the budget by how many runs, or no. The PO first applies your standing decisions or
  declines further runs, and hands it to you (`task handover`, `card_handed_to_owner` in the bell) only
  when it needs a new decision of yours;
- the waiting card stays in CI or Review (or Assessment), and `task show` of it says `e2e: budget spent,
  waiting on <decision card>`. Cards that need a run later join the same decision with a comment on
  it; there is one decision per spent budget.

What you do with a card handed to you: tell the PO in its session (it records your words with `ummanu sprint
record-owner-decisions`), or answer on the decision card as the owner (the card page's comment form, or
`ummanu task comment --ref <decision card> --role owner --actor owner --body-file ANSWER.md`) holding exactly
one of these two lines, in any case, with anything else you want to say around it:

```text
e2e budget: raise <N>
e2e budget: no
```

A comment with neither line, with both, or with two raise lines is not an answer. Your comment reaches
the PO session with its event id, and:

- on `e2e budget: raise <N>` the PO runs `ummanu sprint e2e-budget --ref sprint:<N> --role po
  --authorized-by <your comment's event id>` and completes the decision card. The raise is your N and
  nothing else: an `--add` other than it is refused. The waiting cards dispatch on the next tick. This
  command needs your comment: it refuses any authorization but your
  raise line on that sprint's budget decision card after its handover, and each of your comments
  raises once. `sprint show` then reads `e2e: <used> of <budget + N>`;
- on `e2e budget: no` the PO completes the decision card without a raise, and every card waiting on it goes to
  Blocked with the PO's completion text (not charged to the card as a code defect).

A card outside every sprint has its own cap of 3 runs; every dispatch attempt counts, one GitHub refused
included. If a PO session cut it, the same decision card goes to that session, answered only by your comment
on the card, and the raise is `ummanu task e2e-budget --ref <card> --role po --authorized-by <event id>`. If
nobody's PO session cut it, the decision card is assigned to a PO session of its own and the card waits for
it the same way.

### E2E after the merge

A project whose e2e workflow can only run on `main` (the Codegen mega waits for the releases of its exact
SHA, which only the post-merge CI of `main` publishes) declares `placement: after_merge` in
`validation.e2e`. Contract in [Protocols](protocols/e2e.md#after-merge). What you see:

- its cards do **not** wait for e2e before the merge: they go through review, Assessment and release as
  before, with no `e2e` wait;
- once a card's merge commit shows **Post-merge CI GREEN**, `task show --ref <card>` carries `e2e` with
  `placement: after_merge` and `state: pending`;
- at most one run per project is in flight. When none is, the dispatcher starts one on the newest green
  merge SHA, covering every pending card merged up to it; each covered card then says `state: covered by
  <run link>`, and the newest of them (the *carrier*) lists the run under `after_merge_runs`, with the
  branch `pipeline-e2e/<dispatch id>` it was dispatched on and the cards it covers. Cards merged while it
  runs wait for the next run, which covers all of them at once;
- a **wait card** titled `E2E after merge: <workflow> on <project> @ <sha>` waits for the run, in the
  carrier's sprint while it is open;
- the run is charged to the carrier's open sprint (`sprint status` counts it in `e2e: <used> of <budget>
  (<n> after merge)`), otherwise to every covered card's own cap of 3, all or none. With nothing left, no
  run starts: one decision card names every covered card (outside a sprint, with each card's cap and which
  ones need a raise, and the `task e2e-budget` command for each), and each covered card says `e2e: budget
  spent, waiting on <decision>` ([below](#when-the-e2e-run-budget-is-spent)). The owner's raise runs the
  whole batch on the next pass; a decision completed with no raise declines every card of the batch;
- `production observe` lists every project's queue under `e2e_after_merge`: `pending`, `in_flight`,
  `covered`, `budget_waits` and `refs_to_delete`.

When the run ends:

- **green**: every covered card gets `## E2E after merge — green` with the run link, the SHA and the
  covered cards, and says `state: green`;
- **red**: one `code` card titled `Hotfix: after-merge e2e red on main @ <sha> (<workflow>)`, with the
  run, the failed jobs and steps, the log fragment, the SHA and every covered card with its merge SHA.
  It goes to the carrier's sprint while that is open (its observer wakes on it), else to the carrier's
  PO session, else it is Blocked at once (`after-merge e2e red, no sprint or origin owns it`) and one PO
  operation, `PO disposition: after-merge e2e <dispatch id>`, owns its return route. Each
  covered card gets `## E2E after merge — red` and says `state: red ->
  <hotfix card>`;
- **cancelled, timed out, skipped or deadline passed**: no hotfix. Each covered card gets `## E2E after
  merge — requeued`, and the cards are pending again: the next run, charged as usual, starts on the next
  tick. To stop that, pause the pipeline or let the budget decision stop it;
- **anything else** (an infrastructure failure, the run unreadable, refused, not identified, or run on
  another SHA): no hotfix and no automatic paid retry. The covered cards say `state: blocked`, and one PO
  operation, `PO disposition: after-merge e2e <dispatch id>`, decides what follows.

The dispatcher deletes the `pipeline-e2e/...` branch once the run was acted on. A branch whose delete
GitHub did not confirm (no answer, or a refusal while the branch still exists) stays under
`refs_to_delete` and is tried again each tick until it is gone; a branch stuck there is one GitHub keeps
refusing to delete, so look at its repository's branch protection.

## What was commanded, and what became of a request

Both are reads: they write nothing and never re-send, retry or repair. Contract in
[Protocols](protocols/pipeline-reads.md#what-has-been-commanded-and-what-became-of-a-request).

### The last commands, across everything

```bash
python3 -P -m ummanu web-read commands --instance INSTANCE
python3 -P -m ummanu web-read commands --instance INSTANCE --limit 20
python3 -P -m ummanu web-read commands --instance INSTANCE --json
```

One line per command, newest first, across cards, sprints, products and issues: who, action, entity,
result. Pass a page's `next_cursor` as `--cursor` for older commands; `(more)` (`has_more`) appears only
when the limit cut the page. `commands: unavailable (...)` with `items: null` means the audit could not
be read; an empty history is `items: []`.

### What happened to a request id

```bash
python3 -P -m ummanu web-read request --instance INSTANCE --request-id ID
```

Use the `web-read request` form when a command failed, timed out or was interrupted, instead of
running it again to find out:

| answer | what to do |
| --- | --- |
| `committed` | nothing. If `staged` is true beside it, run `ummanu task reconcile-audit`; the operation itself is done |
| `pending` | repeat the operation **with the same request id**; a new id starts a second operation |
| `not_found` | the installation never saw it; safe to send |
| `unknown` | the audit could not be read; repair the journal and ask again. Not `not_found` |

`--json` carries the operation-identity table ([Protocols](protocols/pipeline-reads.md#operation-identity-in-one-place)).
Both commands exit `2` with `validation` for an invalid config, a foreign cursor or a missing request
id, `1` with `backend_unavailable` if the layer could not run.

## A PO comment on a running sprint

A PO intervenes in a running sprint with a comment on the entity, not by editing its cards.

```bash
python3 -P -m ummanu sprint comment --ref sprint:1431 --role po --actor <actor> \
  --request-id po-2026-09-06-slow-down --body-file NOTE.md
```

Keep `comment_id` from the output: the read below takes it. `saved: false` means this request id's
comment already existed and nothing new was written or woken. Keep `--request-id` for retries; without
one each run is a new comment. Reusing an id with a different body, sprint, role or actor is refused
with `validation`, exit `2`. A closed or stopped sprint accepts a comment too
([Commenting after the close](#commenting-after-the-close)).

### Reading what happened to that comment

```bash
python3 -P -m ummanu sprint comment-delivery --ref sprint:1431 --comment-id evt_<...>
```

It only reads; redelivery belongs to the production tick. States are defined in
[Protocols](protocols/pipeline-reads.md#what-happened-to-a-comment).

| `delivery.state` | what to do |
| --- | --- |
| `saved` | wait for the tick |
| `waiting` | wait; `batch.stage` says which stage |
| `handed_over` | nothing |
| `error` | the dispatcher retries; investigate the head if `batch` failure counts keep climbing |
| `not_deliverable` | nothing; the sprint has ended |
| `unknown` | read `delivery.source` and `delivery.reason` before concluding anything |

`handed_over` means the batch covering the comment was acknowledged, not that the observer read or
acted on it; `acceptance.established` is always `false`. To judge that, read the next resume entry
(`ummanu sprint status --ref sprint:ID`, `decision.entry`). Only a `po` comment wakes the observer;
other roles' comments ride along with a later significant event.

## Closing a sprint

Write two files first.

**The decisions file** states what became of every declared issue and every card outside Done; a
close missing one is refused before anything is written. Shape and vocabulary:
[Protocols](protocols/sprints.md#the-decisions-a-close-carries).

```yaml
issues:
  - ref: issue:1445748c5a2508769ef5
    verdict: resolved
    reason: the sprint's own cards landed it
  - ref: issue:9eee1d8ee505bc4ecdc2
    verdict: open
    reason: not reached before the sprint ended
cards:
  - ref: project-1
    verdict: drop
    reason: superseded by project-2
```

**The closeout file** is your prose account of what was achieved, what is unfinished and what you
decided about the remainder. The close writes it into `state/knowledge` and links it to the sprint.

```bash
python3 -P -m ummanu sprint close --role po --actor <actor> --ref sprint:1431 \
  --request-id close-2026-09-07-1431 \
  --reason "the goal is reached far enough to cut the next sprint; the rest is deferred" \
  --decisions-file DECISIONS.yaml --closeout-file CLOSEOUT.md
```

`result.close` carries issue verdicts, card dispositions and the closeout path and commit;
`result.reservations` shows `released` projects (`held` should be empty); `result.sprint` the new
status; keep `event_id`.

**A close is not a completed Definition of Done.** Whether the goal was reached is what your decisions
and closeout say.

**`--request-id` is the retry handle.** A close that fails on the store exits `1` and rolls back its
board writes: run the command again with the same id. If the close had committed, the repeat answers it.
A repeat of a committed close with other decisions, reason or closeout is
refused with `validation`, exit `2`; a close of a closed sprint under another id is refused with exit `3`.

| exit | code | what to do |
| --- | --- | --- |
| `2` | `validation` | fix the file the message names and rerun |
| `3` | `owner_conflict` (`live_work`) | settle the head still running on the disposed card, then repeat |
| `3` | `owner_conflict` (`closed`) | nothing: the sprint is already closed, and the message names the close on record |
| `3` | `owner_conflict` (`close_plan_forbidden`) | do what the message names, such as `task decide` or `task dispose-post-merge`, then repeat |
| `3` | `owner_conflict` (`close_conflict`) | state `already_closed` with the issue's reason, or `already_moved` with `actual: ready`; leave out a card now in Done; repeat |
| `1` | `backend_unavailable` | repeat the same request id |

The close stops no head. The next production tick stops the observer of a sprint that is no longer
open and drops its record; after one tick confirm with `ummanu sprint status --ref sprint:ID` that
the observer reads `ended`.

```bash
python3 -P -m ummanu sprint close-result --ref sprint:1431 --event-id evt_<...>
```

### Commenting after the close

`ummanu sprint comment` on a closed or stopped sprint saves and audits the comment and does nothing
else: no reopen, no reservation, no head. `sprint comment-delivery` answers `not_deliverable`.

## GitHub issue claims

While a sprint works on an Issue that mirrors a GitHub issue, every production tick marks that issue
as taken, so nobody outside the factory picks it up. The step is off by default; turn it on per
project in the binding:

```yaml
policy:
  github_issue_claims: true
```

An Issue of a sprint is in scope when it has a GitHub link (`owner/repo#N`) and the link's repository
is the GitHub repository (`gh repo view` in the project's checkout) of a project the sprint reserves
whose binding sets the field. Nothing else makes a `gh` call.

- An open sprint claims each in-scope Issue: `gh issue edit N --repo owner/repo --add-assignee @me`
  and one comment `In progress in sprint sprint:ID (agent factory); please pick another issue.`
- A closed sprint releases each Issue it claimed unless a Done card of the sprint names it in
  `closes_issues` (`task create --closes-issue`): `--remove-assignee @me` and one comment `Released:
  sprint sprint:ID closed without a fix; this issue is free again.` An issue that another open or
  stopped sprint also claims stays taken, without a comment, until the last of them closes. Once its
  Issues are settled, the sprint costs no further calls.
- A stopped sprint keeps its claims.

Each comment carries a hidden marker naming the sprint, and the step reads the issue's comments before
posting, so a lost dispatcher state or a restart never posts a second one. Progress lives in the
`github_issue_claims` key of the dispatcher's production state. A `gh` refusal or a missing answer is
a degraded tick action with `step: github-issue-claims`, the sprint and the Issue; the next tick
retries it, and no card or sprint changes.

The account `gh` is authenticated as on the dispatcher host is the assignee and the comment author,
and it needs the right to assign issues in that repository (triage or write access). The fix itself
closes the issue through the `Fixes` line the gate writes into the card's pull request
([Protocols](protocols/delivery.md#the-pull-request-a-github-gate-opens)); GitHub honours `Fixes #N` only on a
merge into the repository's default branch, so a card merged into another integration base leaves the
issue open, and the release step then leaves its assignee in place.

## The two-sprint pilot

The default is one open sprint per installation. Up to three are enabled by an instance setting.
Admission rules are in [Protocols](protocols/sprints.md#the-open-sprint-limit): in practice each sprint must
touch nothing another open sprint touches. Each sprint declares its own observer, and the dispatcher
runs one observer head per open sprint.

Role `po` operations `close`, `reopen` and `record_budget` take the sprint reference as an argument and
do not check the observer binding, so with two open sprints an observer head declaring `--role po` can
close the other sprint; the audit records `role=po` with the observer's actor id.

### Enabling it

Add to `instance.yaml` like any config change ([Changing installation config](#changing-installation-config)):

```yaml
open_sprint_limit: 2
```

Only `1`, `2` and `3` are accepted. Anything else keeps the limit at one and `ummanu doctor` reports an
`open_sprint_limit` finding. The value is read at each admission; nothing restarts.

### Verifying it took effect

A clean `doctor` does not distinguish `2` from absent. Read the effective limit (config read only):

```bash
python3 -c 'import sys; from pathlib import Path; from ummanu.sprints import instance_open_sprint_limit; print(instance_open_sprint_limit(Path(sys.argv[1])))' <instance>
```

`1` after writing `2` means a different file was read or the value was refused. The count refusal reads
`installation already has an open sprint` at limit one and `installation already holds its limit of 2
open sprints` at two.

### Reading a refusal

A refused `sprint create` writes nothing; fix the argument and repeat.

| refusal | what it says | what to do |
| --- | --- | --- |
| `resource_conflict` | `project(s) already reserved by an open sprint: <project> held by sprint:ID` | give the new sprint different projects, or close the holder |
| `resource_conflict` | `product <id> is already the product of open sprint sprint:ID; ...` | sequence the sprints, or use another Product |
| `resource_conflict` | `... declares no product, so it cannot be proven disjoint ...` | close the product-less sprint and open one that declares its Product |
| `resource_conflict` | `repository root <a> overlaps <b>, held by open sprint sprint:ID` | narrow the roots, or sequence the sprints |
| `resource_conflict` | `declares repository root '<value>', which is not an absolute path` | close that row or correct its `sprint_repositories` metadata |
| `sprint_conflict` | `installation already holds its limit of 2 open sprints: ...` | close one of the named sprints |

### What the pilot does not isolate

- **`pause drain` and `pause freeze` stop both sprints.** There is no per-sprint pause.
- **One production tick serves both sprints.** A bad tick or a stopped dispatcher is an outage of
  both, and the health line does not say which sprint caused it.
- **A tick that cannot read the sprint store fences the sprint-held work of both sprints.** It moves
  nothing identified as sprint work: projects the last successful pass recorded as reserved (a
  snapshot in production state) and cards whose metadata names a sprint. It reports
  `sprint_board_unavailable` as critical, naming the fenced sprints and projects, and clears when the
  store answers. Cards of no sprint keep running. Gap: a sprint admitted after the last successful pass
  is not in the snapshot, so an unlinked card already in a project it newly reserved can move during
  the outage. If the sprint store fails right after opening a sprint, `pause freeze` covers it; a
  `drain` covers only claims.

Per sprint: the declared observer and its bound writes, the observer fence when the store is readable,
the budget counter and hard stop, and the claim suppression a blocked card causes.

A sprint opened with `--observer none` has no observer at all: no resume entries, no parking; its
cards stop at [repeated blockers or the no-observer ceiling](protocols/attempts.md#repeated-blockers-and-the-no-observer-ceiling). Plan it as work a
person checks on.

### Rolling back to one open sprint

Lowering the limit closes nothing: an installation over its limit keeps both sprints ticking and
refuses every new `create` and `reopen`. A checkpoint taken with two open sprints cannot be restored
onto a limit-one installation (`restored open sprints are not admissible on this installation`).

1. Close the second sprint ([Closing a sprint](#closing-a-sprint)).
2. Confirm `python3 -P -m ummanu sprint list --status open` shows exactly one.
3. Set `open_sprint_limit: 1` in `instance.yaml` (or delete the key) and run `ummanu config check`.
4. Verify the effective limit is `1` with the read-back command.
5. Let `ummanu-checkpoint.service` write and push the checkpoint.

If the limit must drop before the close, lower it first and close afterwards; until then new admissions
and a restore of that window's archive are refused. Keep that window short.

## Dispatcher task Python isolation

Every new card workspace gets the dispatcher-owned `.ummanu-task-env/venv`, separate from the
adapter-owned `.venv`. Before creating it the dispatcher appends any missing lines to the repository's
`info/exclude`: `.ummanu-task-env/`, `/TASK.md` and `/state/checks/`. Projects need no `.gitignore`
entries; linked worktrees share the file, and the entries stay after cleanup.

Everything else the pipeline generates in a card workspace is owned too, so a settled Done workspace is
removable under the cleanup dirtiness rule. Worker and reviewer heads run with
`PYTHONPYCACHEPREFIX`, `RUFF_CACHE_DIR` and `MYPY_CACHE_DIR` pointing into `.ummanu-task-env/`; the
broad receipt lands there; and files the editable install creates in the source tree (for example
`src/*.egg-info/`) are recorded with their exact digests in the cleanup journal's `generated` map right
after the install, and dropped once the workspace is gone. A file that existed before the install, or that a head later rewrites, stays author work.
Tests often start child interpreters with an environment built from scratch, which drops
`PYTHONPYCACHEPREFIX`, so the venv's site-packages also holds `00-ummanu-task-pycache.pth`: it sets
`sys.pycache_prefix` to `.ummanu-task-env/pycache` for every interpreter of that venv unless an explicit
prefix is already set. A venv made ready before this file existed is still accepted and gains the file on
its next bring-up. Children started with an interpreter outside the workspace venv are not covered.

When the adapter declares `broad_check` without `broad_check.interpreter`, the candidate's
`.[dev,typecheck]` is installed into this environment, so worker and reviewer tools and the inner broad suite resolve there.
That install may need package-index access; an unavailable index is a bring-up failure, never
permission to install into the production virtualenv. An adapter with no `broad_check` gets a bare
environment. Adapter setup runs with neither virtualenv active and the production venv off `PATH`.
A worker claim records `.ummanu-task-env/setup-ready` only after all setup commands and smoke succeed.
A kept checkout with only the Python environment's `ready` marker runs the full sequence on the next
claim, including after an upgrade. Setup commands must tolerate a repeat. Rebuilding the environment
invalidates the setup marker. A retained older workspace gets the environment on its next rework or
review launch. Never run candidate
installs against `PRODUCT_ROOT/.venv`, and never use `PYTHONPATH` to hide or repair an editable install
that points elsewhere.

Gate, release and cleanup accept an absent namespace and fail closed on an existing unowned one. The
owner record is written atomically before population; a valid owner without a `ready` marker is
resumed by the next prepare. A namespace with no valid owner is not adopted: if it holds no operator or
adapter data, remove only that worktree's `.ummanu-task-env/` and retry bring-up; if uncertain, keep
the worktree and escalate. Never fabricate an owner record.

At prepare, launch, gate, release and before removal the dispatcher probes the production interpreter.
A failure (`interpreter_unavailable`, `missing_import`, `wrong_root`, `workspace_targeted_editable`)
blocks the card and retains its workspace. Inspect the reported interpreter, root, import origin and
metadata target, then repair from the registered production checkout only:

    PRODUCT_ROOT/.venv/bin/python3 -m pip install --no-deps -e PRODUCT_ROOT

Substitute the exact registered root for both occurrences. Do not restart or kill heads, rewrite task
metadata or delete the retained checkout as part of this repair.

`workspace_targeted_editable` covers both workspaces roots: the Orca workspaces root of A20 steps 8
and 11 (`UMMANU_DISPATCHER_WORKSPACES_ROOT`, default `~/orca/workspaces`) and `DATA_DIR/workspaces`,
where git-managed card and observer worktrees live. A workspace's owner is read from its path, so the
real dispatcher refuses to start (`workspace_roots_overlap`, naming both paths) when the two roots
are equal or one is inside the other. Point `UMMANU_DISPATCHER_WORKSPACES_ROOT` or the instance
`data_dir` elsewhere so the two are disjoint.

## Git residue: read the manifest, then replay exact targets

Card and observer Git residue (worktrees and `pipeline/*` refs) is settled by the cleanup owner. The
tick replays journaled obligations by itself. An operator cleans older residue in two steps. There is
no global batch: `--residue-replay` without `--project` and at least one `--target` is refused as a
usage error, and nothing is written.

A workspace is preserved only for work: a tracked change, an untracked file other than exact
pipeline-generated bytes, a commit no remote-tracking ref contains, or a `.ummanu-report/` that differs
from its `state/knowledge/reports/<ref>/` archive or holds a file the transfer left in the workspace.
Git-ignored files are not work. Before
`git worktree remove`, cleanup deletes each ignored entry Git matched through the pinned workspace
directory, never following a link. A card whose workspace is preserved loses its build caches as
soon as its release merge has landed: in the release teardown itself, and on every later replay while
the card is in Post-merge CI or Done. A card whose merge has not landed keeps them. The build caches
are ignored `__pycache__` directories, ignored directories holding a `CACHEDIR.TAG` (Cargo `target/`,
`.pytest_cache`), and the `tmp/`, `pycache/`, `ruff-cache/` and `mypy-cache/` of the dispatcher's
`.ummanu-task-env/`. An automatic replay cut short by its allowance after it removed
anything is due again on the next tick; one cut before removing anything waits out the hourly retry.

A card starts no head while one of its obligations has not proven its recorded heads stopped; the claim
pass names it under `skipped_ready` and goes on with the next card. A retry refused before it looked at
the heads, as for a card back in Ready, keeps the earlier proof; one that finds a head it cannot
settle, or a head the obligation never recorded, revokes it. An older attempt whose workspace cleanup
already removed settles its own heads and hands the workspace cut again at that path to the live attempt.

A checkout that was removed and added again by hand, or whose disk got another device number, is no longer
the one the attempt recorded. The card goes on working in it, cleanup never removes it, and once the
dispatcher has saved its state each tick reports `workspace-identity-conflict` for that card alone, with the
fields that differ. Move the card to Blocked and, once its heads have stopped, back to Ready: the new attempt
records the checkout that is there. For a card that finished meanwhile the cleanup stays `pending`: save what
the checkout holds and remove it with `git worktree remove`.

1. Read the project's manifest. This step performs no effect and writes nothing, not even the journal
   or its replay cursor:

       ummanu instance-maintenance --instance INSTANCE --residue-inventory --project PROJECT

   Only that binding's repository, audit and intents are read. An unregistered project is refused
   before any read. Without `--project` the command is a read-only report over every project.

   `manifest` has one entry for every residue row and every journaled intent of the project:
   - `target`: the intent key, `ref@tip` for branch-only residue, or `worktree:PATH` for a foreign
     worktree. A row with recorded owners of this project names their intent keys in `targets`. A
     row whose recorded owners conflict gets a `ref@tip` refusal entry, and is never replayable.
   - `effects`, in execution order: `request-settlement` (an owned attempt of a Done or archived
     card), `stop-head` (run ids), `drop-build-caches` (a preserved Done workspace's cache
     entries), `remove-worktree` (path, identity, dirty-check result, ignored entry count),
     `delete-ref` (ref and tip, base ref and base tip, merged and published proof), `settle-claim`.
   - `outcome`: `eligible`, `preserved`, `pending` or `completed`, with the exact preservation or
     pending `reason`. Preserved targets still list the head stops and claim settlement a replay
     would do.
   - `digest`: over the target, its effects, outcome and inputs.

   Branch-only residue counts as owned when all of the following hold:
   - the card's project is this binding;
   - the card is Done or archived;
   - the board audit has `card.started` by the `dispatcher` role (older `claimed` forms are still
     accepted; `card.started` by any other role is not);
   - no worktree is registered for the ref.

   A ref whose card belongs to another project is reported as foreign residue, and that project's
   audit is never read. The replay deletes the ref only through the exact-tip transaction, so an
   unmerged or unpublished ref stays preserved. Git is read without optional locks, so the inventory
   never refreshes an index.

2. Replay the targets you chose, each with the digest you read, in the same order (at most 20):

       ummanu instance-maintenance --instance INSTANCE --residue-replay --project PROJECT \
           --target TARGET --manifest DIGEST [--target TARGET --manifest DIGEST ...]

   Before any effect the target's manifest is recomputed. A different digest, an unknown target or
   another project's target is `refused` with nothing written. A branch-only target that is not
   `eligible` reports its outcome and is not adopted. An eligible one is adopted with the reviewed
   identity only: if the ref or base tip has moved since, it is `refused` and nothing is journaled.
   The ref transaction verifies the reviewed tip and base tip, so a later advance leaves the target
   `pending` and deletes nothing. Every save writes back only the target's own intent, so other
   intents and the replay cursor stay byte for byte as they were. `replay` reports each target's `status`, `reason` and `progress`. If a target is
   refused, read the manifest again before you retry. A target replay obeys the same hourly retry
   policy as the tick: an intent that is not due, or that ended
   terminally, reports `replayed: false` with its `next_attempt_at` or terminal kind, and nothing runs.

Code never chooses the targets. Protected candidates and audit branches stay until an operator
names them.

### Settle one cleanup intent now

When a card or sprint starts no head because of `previous cleanup has not verified head settlement for
REF`, never edit the journal files. Find the intent id: `--residue-inventory` without `--project` lists
every intent under `intents`, observer closeouts included, with `id`, `ref`, `status`, `reason` and
`next_attempt_at`. Remove the cause the `reason` names, then replay that one intent without waiting for
its hourly retry. An intent settled over 30 days ago lies in the journal's `settled/` instead of `intents/`,
and both the list and the replay find it:

    ummanu instance-maintenance --instance INSTANCE --settle-cleanup ID

It is the tick's own replay under the same locks, so it may run beside the dispatcher and waits for a
lifecycle operation already running on that card or sprint. It skips only the retry delay. Like the tick,
it stops the heads the intent recorded and may then remove a clean workspace and its branch. It never
declares a head stopped without the runtime's proof.

| exit | `status` | meaning |
|---|---|---|
| 0 | `ok` | the heads are proven stopped and the outcome is `completed` or `preserved`; `replayed: false` when the intent was already final |
| 1 | `pending` | not settled; `cleanup.reason` names why (a head that did not stop, missing head ownership, a close that has not committed). The intent stays open and a retry time still ahead does not move |
| 2 | `refused` | unknown id, or an attempt whose settlement nobody requested; nothing was written |

An observer that never launched has no head to stop, so its committed closeout settles at once.

Close stages its observer handoff in the cleanup journal using the original generation and
launch count. The external dispatcher enriches that obligation from the exact observer
registration, waits for the existing close transaction to finish and for card cleanup or
verified preservation, then processes the observer last. Retained observer user work appears
as preservation in the same inventory. Pending Git removal, registration, ref or claim settlement
blocks observer stop, including after exact card heads are stopped. Preservation permits handoff
only when the owner verified the retained disposition, or ended it terminally, and settled heads
and claims; missing ownership reported as preservation cannot stand in for that proof.
A failed handoff or stop remains pending after board closure.

A sprint may be reopened before its closeout is replayed. The committed close event names the handoff
it staged, so the replay tells a reopened sprint from one still closing and settles the old launch
without waiting for card cleanup: it stops every head that launch recorded and verifies the stop, also
when the sprint was reopened with the same profile. Until then no new observer starts. Only a handoff
whose record shows no launch attempt at all (zero launches, no head, handle or pid file) does not block
the new observer. A closeout refused because its close has not committed is due again on the next tick.
When that close rolled back, the dispatcher can still stop or replace the observer: a stop it requests
while the sprint is open does not wait for a close.
Neither the closing observer nor
a code worker cleans live residue. Installation and final residue proof belong to the subsequent
authorized PO operation.

## Sprint observer heads

The production tick keeps one observer head per open sprint. Observers claim no cards and use no
project slot. Observer fence and declared-observer contracts are in
[Protocols](protocols/sprints.md#the-observer-fence) and
[Protocols](protocols/sprints.md#the-declared-observer); vitality policy is in [Head vitality](HEAD_VITALITY.md).

While a sprint is open its observer is the only writer of the sprint's cards on its reserved projects. To
intervene on such a card, the PO passes `--sprint-override` and a non-empty `--sprint-override-reason-file`
to `ummanu task create`, `move` or `edit`; the reason goes to the audit. A PO card linked to no sprint
needs no override; on a reserved project the dispatcher admits it only as `research` or `infra`, and
blocks a `code` card at admission with `sprint-reservation-blocked` naming the reserving sprint
([Protocols](protocols/tasks.md#cards-outside-a-sprint)). Refusals: `sprint_write_forbidden` (names the
sprint), `sprint_guard_unavailable` (the sprint store could not be checked), `observer_sprint_mismatch`,
`observer_identity_unbound`. A running observer without a sprint binding (`bound: false` in
`status --json`) is stopped by the tick with `observer head predates the sprint binding` and relaunched
bound on the next tick; no operator step.

At the budget signal threshold the observer prompt carries a note to reconsider the plan. At the hard
threshold the sprint becomes `stopped`: the head is stopped, newly linked Ready cards are skipped, active
cards finish their cycle. `ummanu status --json` shows each sprint under `installation.sprints.items`
(status, hard-stop reason, budget, resume freshness, observer state) and an unreadable board under
`installation.sprints.error`. Only `ummanu sprint reopen --role po` continues a stopped sprint.

The observer profile comes only from the sprint's `sprint_observer` field (or `none`); a profile the
registry lacks is fenced, never launched on a default. The [head readiness](operations/upgrade.md#head-readiness) gate runs
first. The head is launched through the role-environment wrapper in its own registered worktree cut
from a separate observer repository the dispatcher creates under the data directory; do not delete it.
An unknown directory at the workspace path is removed and recreated. Stopping a head kills the
workspace's terminals and removes the worktree registration; an already unregistered worktree counts as
stopped.

### Tick actions

Each sprint's decision appears under the `observer-reconcile` step:

- `observer-launched` — an open sprint without a record got a head;
- `observer-live` — alive, nothing done;
- `observer-waiting` — working, no durable event needs a turn;
- `observer-idle` — ready for input, nothing owed;
- `observer-nudged` — a committed linked-card event woke an idle observer (after a release that merged,
  the post-merge CI result is that event, not the Done);
- `observer-wake-pending` — a sent batch awaits acknowledgement;
- `observer-wake-waiting` — an event arrived while working; the next tick with a ready observer nudges
  unless exact provider progress shows the run advancing. `admission` says what the provider source
  answered; an unadmitted source is held to the unproven turn ceiling;
- `observer-wake-progressing` — the admitted provider cursor advanced; nothing is sent or stopped;
- `observer-wake-no-progress` — the admitted cursor is unchanged while busy; the three-observation
  ladder advances, no raw input is sent;
- `observer-redelivered` — a batch was sent again (observer ready without acknowledgement, or the
  acknowledgement deadline ran out); the original batch is kept;
- `observer-wake-deferred` — the wake failed; after `UMMANU_OBSERVER_WAKE_MAX_ATTEMPTS` (3) failures
  the head is replaced (`observer-relaunched`);
- `observer-relaunched` — the head was replaced (dead pid, exhausted wake retries, or the no-progress
  ladder). A replacement over a quiet queue sets a launch cooldown;
- `observer-unreachable` — one batch already cost two replacements, for refused wakes or for no progress,
  and the last head did not take it either. That head is not replaced for these reasons again (a dead or
  provider-refused head still is). It is tried again on the capped wake backoff, and the sprint is fenced
  (`observer_unreachable`) until the head makes progress or acknowledges the batch;
- `observer-stopped` — the sprint closed or vanished; head stopped, record dropped;
- `observer-stop-failed` — the host rejected the stop or returned no terminal list; the record stays
  `stop-pending` and the next tick retries;
- `observer-launch-deferred` — resource not ready, role skill not delivered, bring-up failed, or an old
  terminal could not be closed; the reason is on the record and the next tick retries;
- `observer-adopted` — a launch intent from a dead tick names a live pid; that head is accepted. A live
  head whose journal proves it was never given its launch prompt is stopped and launched again instead;
- `observer-launch-pending` — a launch intent is still inside its pid-wait window;
- `observer-launch-skipped` — a drain is in progress; a deferred record is created so the sprint is
  visible, and the head launches after `resume`;
- `sprint-board-unavailable` — the sprint store could not be read; no live head is stopped.

The fence runs before these, as the `observer-fence` step with action `observer-fenced`. Its status:

| state | status | tick |
| --- | --- | --- |
| drained, the sprint's observer not launched yet (`observer_not_launched`) or deferred by the drain (`observer_launch_deferred`, reason `pipeline is draining`) | `deferred` | `ok`, exit 0 |
| anything else: a due launch that failed (a deferral with any other reason), a dead or mismatched head, an abandoned bring-up, a corrupt declaration; and every fence outside a pause | `critical` | `degraded`, exit 0 |

Either way the sprint's cards stay fenced. A recovered host with an open sprint, drained before its
first tick, therefore reports a green drained tick. On the first tick after `resume` the fence is
`critical` until the relaunched observer writes its pid.

Timers:

- `UMMANU_OBSERVER_ACK_DEADLINE_SECONDS` (30 minutes) — how long one sent batch may stay
  unacknowledged before redelivery, measured from the send.
- `UMMANU_OBSERVER_UNPROVEN_TURN_CEILING_SECONDS` (15 minutes) — for a record whose provider source
  never got admitted (unbound, foreign, unreadable). Past it the delivery takes the wake retries and then
  replacement, carrying the batch into the replacement's launch.
- `UMMANU_OBSERVER_TURN_CEILING_SECONDS` (3 hours) — for records with no provider-progress source.
- A head with an admitted cursor has no ceiling; its no-progress ladder decides. An unbound Codex source
  is retried for binding on every poll under the launch-time rules.

An observer is ready only when its supervisor reports no turn open and no delivery in flight, and idle only
when it is ready and its last-output time (the supervisor journal's last event) is readable. A delivery left
in `delivery-intent` by a dispatcher that died mid-send waits for the deadline rather than being sent twice.
A card in Ready, In progress, Validate, CI or Review is never by itself an idle observer. Never clear a
composer with Ctrl-C, Escape, a key chord or raw terminal input.

### The observer role skill

The `observer` role's `observe-sprint` skill is delivered by `ummanu role-skills sync` (the
`role-skills` step of `ummanu upgrade`) and checked by `ummanu role-skills audit --check`. If the
skill is not in the head's shell, the launch is deferred with a reason like:

```
observer role skill is not available to this head: observer/observe-sprint is not in the codex
skill directory (<root>/observe-sprint/SKILL.md); run `ummanu role-skills sync`
```

The same reason appears when `skills/manifest.toml` has no `observer` target for that shell or is
unreadable. It shows in `ummanu status --json`, `ummanu sprint status` and `ummanu dispatcher
production-observe`. Fix:

```bash
ummanu role-skills audit --check
ummanu role-skills sync
```

Both commands read the product manifest plus the optional `<instance>/skills/manifest.toml` of the
installation named by `--instance` (default `UMMANU_INSTANCE`). A skill may ship one executable
`<skill>.sh`, linked into the operator's bin directory as `<skill>` (see `skills/README.md`).

Liveness uses the versioned launch-identity heartbeat. A missing file counts as alive during the
initial-output window. A live file whose identity does not match the record is
`heartbeat-identity-mismatch`: not adopted, not stopped, no replacement beside it.

### Audit and launch intent

Lifecycle events are staged before the host call and committed after it, keyed by sprint reference,
record generation and launch counter.

- `observer-launch-deferred` with a staging reason, or `observer-stop-failed` mentioning staging —
  storage failed first; nothing happened; the next tick retries.
- An outcome with a pending audit field (degraded) — the action happened but its event is pending:

```bash
ummanu task verify-audit --instance INSTANCE     # .pending, .backend
ummanu task reconcile-audit --instance INSTANCE  # repaired/unresolved
```

Both read the card audit, the `requests` table ([Board store](BOARD_STORE.md) §7.3). `reconcile-audit`
answers `0/0`; a staged row is resolved by repeating its own request id.

The launch intent is written to production state before the host call:

- `observer-launch-deferred` with an intent-not-persisted reason — state is not writable; fix the disk
  or permissions;
- a record in a launching state with a pending launch — the tick died mid-launch. The next tick resolves
  it from the pid file (`observer-adopted`, `observer-launch-pending`, or close terminals and relaunch).
  Nothing to do by hand.

### Worker and reviewer launch intent

Card heads use the same intent on every launch path (claim, rework, watchdog respawn, relaunch on
resume). Delivery contracts are in
[Protocols](protocols/delivery.md#a-settled-head-is-not-a-delivered-prompt) and
[Protocols](protocols/delivery.md#a-live-head-is-not-a-delivered-pointer).

- Launch-intent-unwritable (degraded) — no head was launched; fix disk or permissions.
- A non-empty intent after a dead tick — the next tick resolves it from the heartbeat: launch-adopted,
  launch-pending, or drop and relaunch into the reserved round. A live identity mismatch stays degraded
  and untouched.
- Launch-aborted (degraded) — the terminal exists but the launch failed; the card is not blocked and the
  intent with its handle is resolved next tick.
- `worker-launch-undelivered` / `review-launch-undelivered` (degraded) — the pointer was not accepted
  (`busy`, `blocked`, `update-modal`, `starting`, `unknown-dialog`, or `refused` when found in the
  composer). The launch is not adopted as a claim, whatever the pid. After
  `UMMANU_LAUNCH_DELIVERY_MAX_ATTEMPTS` (5) the head is stopped (`*-launch-undeliverable`).
  Three consecutive launches stopped without delivery move the card to Blocked for infrastructure.
  Over a green candidate, a reviewer instead spends the existing `UMMANU_REVIEW_INFRA_RETRY_ATTEMPTS`
  budget (10), preserving the candidate and held worker. Delivery resets the count.
  A stop the host will not confirm reports `*-stop-unconfirmed` and keeps the
  intent; nothing is opened beside an unstopped head. A report of `pre-delivery-starting` after bytes were
  written is the normal path for a head still starting.
- Codex update prompt: preflight sets `dismissed_version` in the runtime `CODEX_HOME` `version.json`,
  best effort, before the head starts. No delivery ever upgrades Codex.
- The reviewer starts as a second supervised process in the worker's git worktree.
- A record written while heads were Orca panes (its workspace an Orca worktree, or a head run on
  `orca-legacy`) is refused by every launch, delivery, stop and teardown with a
  `legacy dispatcher record` reason, and the card goes Blocked naming the record. Nothing is torn down;
  clear that checkout by hand once its heads are confirmed gone.
- A stop the host did not confirm is not a stop: no replacement, no Blocked move, no freeze listing until
  confirmed. Check the head with [head-status](operations/upgrade.md#head-status-in-a-live-workspace): the stop is refused
  or the process ignores the signal.

State without reading a transcript:

```bash
ummanu status --json --instance INSTANCE                    # .dispatcher.observers
ummanu dispatcher production-observe --instance INSTANCE    # .observers
ummanu pause-status --instance INSTANCE                     # .heads.observers, .state.stopped_observer
```

An observer row carries sprint, profile, state (`running`, `waiting`, `idle-grace`, `wake-deferred`,
`launching`, `deferred`, `stop-pending`, `pause-stop-pending`, `stopped-by-pause`, `pending`), pid
liveness, launch count, workspace, handle flags, last action, deferred reason, a delivery object, and
`wake_liveness`.

### An infrastructure bring-up outcome

A card blocked because a head never came up says so. Vocabulary:
[Bring-up outcomes](protocols/dispatcher.md#bring-up-outcomes).

- On the card: the Blocked reason ends in `[bring-up outcome: class=infrastructure,
  cause=host_unavailable, stage=claim, head=worker, attempt=ATTEMPT_ID]`. Infrastructure causes:
  `launch_aborted`, `host_unavailable`; task causes: `workspace_contract`,
  `base_branch_contract`.
- In the tick: `failure_class`, `failure_cause`, `failure_reason`, `bring_up`, and `contract_refusal`
  for a broad-check contract preflight refusal.
- In the audit: the request id ends in `-infrastructure-blocked`.
- In the sprint: `budget.uncharged.infrastructure_blocked`; infrastructure outcomes charge no threshold.

`cause=workspace_contract` means the requeued checkout is gone or not the claimed worktree and branch,
or its branch lags the integration base and could not be rebased onto it (`base_sync` names the
conflicting or uncommitted paths; resolve them in the checkout);
`cause=base_branch_contract` means an integration base the project cannot integrate into or a seed the
remote lacks. Neither is fixed by relaunching.

Repair what the cause names (head, resource, adapter, checkout), then move the card out of Blocked with a
reason. The dispatcher schedules no retry; the observer decides, and a returned card is claimed under a
fresh attempt id. Before concluding a head is missing, ask [head-status](operations/upgrade.md#head-status-in-a-live-workspace).

## Checkpoint push

The push runs every 30 minutes, fast-forward only, never forced. Contract in
[Recovery](RECOVERY.md#failure-and-divergence). A push failure does not stop work; the next window
retries.

`remote diverged` stops the push and raises the alarm. Only the pusher publishes to the instance
remote, so a remote holding history the snapshot branch lacks was pushed from elsewhere. Do not merge
it into the snapshot repository: it is bare, and only the exporter commits there (any other commit is
a red `snapshot.foreign_commit`). Preserve both tips, find out who pushed, and decide with the owner;
never force-push or rewrite history. Once the remote tip is an ancestor of the snapshot branch again,
the next window pushes and the alarm clears. On an installation not yet cut over, whose live root is
still a work tree, merge the remote commits into that checkout by hand (`git -C INSTANCE fetch
origin`, then `git -C INSTANCE merge --no-edit FETCH_HEAD`).

`dispatcher production-observe` (`checkpoint`) and `doctor` show last commit, last push, lag in commits
and minutes (age of the oldest unpushed commit), blocked-gate reason and divergence. `doctor` raises a
finding on divergence, a blocked gate, or a change unpublished for more than 30 minutes.

### A checkpoint blocked by a Product/Issue transaction

A Product or Issue write is one PostgreSQL transaction and is never left staged. The checkpoint gate and
board export refuse on staged `requests` rows only. A transaction document an earlier release left does not
block them, but it refuses later writes to the same Product or Issue as `audit_pending`. Find and repair it
through the CLI; never move files under `board/product-issue-transactions/` or `board/pending-audit/`:

```bash
ummanu product transaction list --data-dir DATA_DIR
ummanu product transaction retry --request-id REQUEST_ID --data-dir DATA_DIR
ummanu product transaction discard --request-id REQUEST_ID --data-dir DATA_DIR
```

`retry` first: it resumes the operation and commits its event. `discard` is for a released transaction
the backend never accepted; it refuses with `live_write` if the row or comment exists, and always refuses
typed pending events. A document already outside the released journal comes back with `ummanu product
transaction adopt --path FILE`.

### A checkpoint blocked by duplicate card references

`board export is not restorable: ... duplicate references` stopped publication before touching the prior
pair or the Git index. Use the preview and exact-ID apply commands in
[Recovery](RECOVERY.md#repairing-historical-duplicate-card-references). Do not pick a row with `task
show`, and do not edit normalized files or board storage. After apply, retry the checkpoint and verify
its remote SHA before any recovery drill.

## An export whose sprint rows carry no observer

Restore validates the whole exported sprint set before its first write and refuses, by name, a row
without an observer value (damaged or taken before the field existed). Add the value to each named row
in the export's `state/board/sprints.json` and restore again:

```json
"observer": {"kind": "head", "profile": "<profile>"}
"observer": {"kind": "none"}
```

Use `none` for a row that ran without an observer. A closed row whose head is unknown takes
`{"kind": "historical", "profile": null, "source": "migration_unknown"}`; an open row may not. An open row
naming a profile the registry lacks is refused and repaired the same way. Forms:
[Protocols](protocols/sprints.md#the-declared-observer).

## Recovery

The checkpoint and the full sequence are in [Recovery](RECOVERY.md#fresh-install-and-recovery). On a
clean replacement host:

```bash
sudo ummanu bootstrap --instance-remote REMOTE --instance-dir INSTANCE --installation-user INSTALL_USER
sudo ummanu recover --instance-remote REMOTE --instance-dir INSTANCE --installation-user INSTALL_USER \
  --recovery-phrase-file PHRASE_FILE
```

The recovery command is `recover`, not `install`. Operator rules for a recovery that does not finish
cleanly:

- Rerun the identical `ummanu recover` after fixing the reported external cause. Completed board and
  memory phases are skipped, existing repositories are untouched, and only missing projects and their
  host state are retried. Do not edit `recovery-progress.json`, project registry files or Git credential
  files.
- A non-empty partial target from an older release: inspect it, then remove it or choose a fresh
  `--instance-dir`. Existing repositories are never reset or replaced.
- `checkpoint-publication` degraded: the local commit is retained. Repair only the destination or
  credential and rerun. Never reset, rebase, force-push, delete progress, create an empty commit or use an
  ambient credential helper.
- Unsupported local divergence, no trustworthy merge base, contract mismatch or conflict cleanup: preserve
  the checkout and stop. Do not deepen, resolve with `ours`/`theirs`, reset, rebase, delete or publish from
  it.
- `restore-board` reporting an uncertain card batch: rerun the same command without deleting backend
  rows, pending audit, restore state or the request namespace. An oversized `create`, `metadata/state` or
  `closure` payload is a pre-write refusal: fix the named record first. A duplicate reference or
  conflicting content is evidence to preserve and investigate.
- `failed` project rows make the result `degraded` and non-zero while everything else completes; dispatch
  refuses those bindings before any head or worktree.

`bootstrap --empty`, `restore-board`, `memory reindex`, `reconcile apply` and `restore-reconcile` are
diagnostic primitives, not the runbook. `restore-reconcile` exits non-zero `degraded` while a project
checkout is unavailable; repair it through `recover`.

## Optional cold archive

`backup create` and `backup verify` are a manual tool with no timer, offsite transfer or `doctor` gate;
the archive contract is in [Recovery](RECOVERY.md#backend-aware-cold-archives).

```bash
python3 -P -m ummanu backup create --instance INSTANCE --kind both
python3 -P -m ummanu backup verify ARCHIVE.tar [--strict]
```

`create` writes an unencrypted tar, mode `0600`, into `backups/` (`core`, `full` or `both`).
`board-store.env`, the raw installation key and the memory model cache are never included, and no
password reaches argv or logs. A new archive is published only after it passes `verify`; then `create`
removes every older `core` archive and `full` archives older than 48 hours. If it fails, nothing is
published or removed. If a run is killed, the next `create` lifts the freeze it left and removes its
staging directories; without one, the tick lifts the freeze when it expires
([rule](#a-freeze-that-lifts-itself)), and `ummanu resume` lifts it at once.
`verify` returns `0` on success, `1` for findings or strict warnings, `2` for an unreadable archive.

Legacy extraction is `ummanu restore ARCHIVE.tar`. A `full` archive restores into a separately
provisioned, migrated, empty target of the same instance with a different database endpoint:

```bash
python3 -P -m ummanu restore-postgres ARCHIVE.tar --instance TARGET
```

Neither command reconciles or starts processes.

## Auto-merging green cards

A green verdict on a card whose sprint declares an observer parks the card in Assessment
([Tasks](protocols/tasks.md#tasks)) once the mechanical gate is green; the merge runs on the tick that performs
a recorded `accept`. Red or pending gates resolve in CI or Review. A card with no observer merges on the
verdict's tick. Gate receipt rules are in [Receipt names](protocols/delivery.md#receipt-names).

A release the dispatcher cannot carry out takes the card to Blocked with the failure; it never sends the
card back for rework.

On release the dispatcher:

1. With `ci: github`, merges the card's pull request with a merge commit, only at the reviewed commit, or
   the one its green gate attested when review is skipped (`gh pr merge --merge --match-head-commit`).
   Otherwise pushes that same commit to the card's integration base, fast-forward only; a diverged base is
   rejected, never forced or resolved.
2. Fast-forwards the project's local checkout onto the new tip of the default branch (for the product
   repository this deploys the checkout it runs from). A card for another integration base lands on that
   base, and the checkout is still refreshed only from the default branch. A failed refresh does not send
   the card back.
   The production checkout the dispatcher runs from moves only after the board store is at the new
   tip's schema: the tip is pinned by commit id, its own owed migrations (only those declaring
   `release_safety = "additive"`) are applied under the migration lock with a bounded wait, and then the
   checkout fast-forwards to that commit ([Board store §7.4](BOARD_STORE.md#74-schema-versioning-and-migrations)).
   A refused migration keeps the checkout on its old commit, on both paths. The dispatcher retains
   the original `release_schema_refused` facts and delivered remote merge in its release record,
   then creates one `operation` for the sprint's PO with recovery (`ummanu upgrade` once the
   cause is fixed) and verification. If creation is refused, ordinary ticks retry the persisted
   request, including after restart; the source stays unsettled and activation is not retried.
   Once the operation commits, the canonical typed reason references it, the source goes to Blocked,
   and its release record is removed after durable settlement.
3. Stops the worktree's terminals and removes the worktree.

Nothing is ever merged into the live root. A card whose project repository is the live root is refused
at admission; one claimed before that refusal existed is refused here (`nothing was merged: ...`)
and goes to Blocked ([Changing installation config](#changing-installation-config)).

Teardown happens only on this path; parked and rework cards keep their workspace and branch.

A merge that landed opens a post-merge CI watch before the card reaches Done, and the observer is woken
on its result (`green`, `red`, `absent` or `timeout`), not on the Done
([Protocols](protocols/sprints.md#post-merge-ci)). `ummanu dispatcher production-observe` lists open watches
under `post_merge_watches`; each resolution is a `post-merge-ci` tick action, and the result is a
dispatcher comment on the card and on its sprint. `UMMANU_POST_MERGE_CI_CEILING_SECONDS` (3600)
bounds the wait. A card whose result is `red`, `absent` or `timeout` stays in Post-merge CI until the
observer or the PO closes it with `ummanu task dispose-post-merge`
([Protocols](protocols/sprints.md#manual-disposition)); its Done keeps the non-green result in history.

Kill switch: `UMMANU_DISPATCHER_AUTOMERGE=off` disables the merge (pull request or push) and the
fast-forward. The card still reaches done and needs a manual merge. Default on.

## Pausing the pipeline

Pause contract: [Protocols](protocols/dispatcher.md#pause).

```bash
python3 -P -m ummanu pause-scope  --instance INSTANCE                  # what a pause would reach
python3 -P -m ummanu pause drain  --instance INSTANCE --reason "why"
python3 -P -m ummanu pause freeze --instance INSTANCE --reason "why"
python3 -P -m ummanu resume       --instance INSTANCE
python3 -P -m ummanu pause-status --instance INSTANCE
```

`drain` stops claiming Ready cards, dispatching background roles and launching observers for new sprints;
in-flight work, running heads and live observers continue. Use it to stop inflow.

`freeze` also stops live worker, reviewer and observer heads and the tick advances nothing. Workspaces and
uncommitted work are untouched. Use it when the host must be free now (backup, reboot, incident).

`resume` lifts the pause, relaunches frozen worker and reviewer heads in their workspaces with fresh
watchdog windows, and leaves a card that reported during the freeze to the next tick. Observers come back
through the next tick's reconciliation.

If the host refused to stop an observer during a freeze, the `pause` response warns with the sprints and
the record stays `pause-stop-pending`; the frozen tick retries and goes degraded if the host refuses
again. A worker or reviewer it refused to stop is warned about the same way, with the card, the role and
the host's reason, and retried by every frozen tick; until then its head line stays `running`. A head
stopped on a retry comes back with the resume like the others.

A `freeze` that dies or cannot write its flag leaves the pipeline unpaused. The heads it had already
stopped come back with the next `resume` or the next tick (step `interrupted-freeze`), whichever is first.
To hold the host still, run `freeze` again.

Switching mode requires `resume` first; a repeat in the same mode is a `noop`. The flag is
`<data_dir>/dispatcher/pause.json`; background roles read a legacy mirror that `resume` removes only if
the pause wrote it.

### Read the scope first, then decide

```bash
python3 -P -m ummanu pause-scope --instance INSTANCE
```

It writes nothing and reports: `extent` (pipeline-wide, no per-sprint pause), `target` (the flag,
production state and legacy mirror), `sprints`, `cards` (every board card with its holding sprint or
`null`), `heads`, and `modes` (what drain and freeze each stop).

Then decide and read the result:

```bash
python3 -P -m ummanu pause drain --instance INSTANCE --reason "why"
python3 -P -m ummanu pause-status --instance INSTANCE
```

The response carries `action` (`paused`, `noop`, `resumed`), `changed` and the pause state. A drain while
frozen is refused with exit 3. After a drain, `pause-status` shows every `stopped_*` list empty and live
heads `running`; `resume` after a drain restores nothing and says so.

If production state is corrupt, a pause that took still answers with its `action`, the complaint under
`warnings` and the unreadable section as `unavailable`; read `<data_dir>/dispatcher/pause.json` directly
and repair production state. A command that really failed exits non-zero and leaves the flag untouched.
For a resume of a freeze in that state, `restored` lists are `null`, not empty.

`action` is decided under the tick lock, so trust it over comparing `pause-status` before and after.

### Pause or breakage

`pause-status` carries `state` (mode, actor, time), `target`, and per-head lines in `heads.cards` and
`heads.observers`, each with its source:

- `running` — alive;
- `stopped-by-pause` — stopped by the pause, workspace intact, `resume` brings it back;
- `not-running` — no head and not stopped by the pause: not reached yet, or a break
  ([Waiting watchdogs](#waiting-watchdogs)).

A frozen tick answers `skipped` with the reason and a pause snapshot; the health probe answers ok. It
sends new owner events to the [owner inbox](operations/owner-events.md#pushing-owner-events-to-the-inbox). The independent
checkpoint service keeps its cadence and pushes.

### A freeze that lifts itself

A freeze by an allowlisted automation actor expires after the configured TTL (45 minutes by default) and
the next tick resumes it. A freeze by any other actor never expires. TTL zero disables auto-resume.
`state.auto_resume` in `pause-status` is `fresh`, `manual-or-unknown-actor` or `disabled`; a tick that
lifted a pause reports its age and the heads it brought back.

## Waiting watchdogs

The dispatcher waits for a worker report (In progress) and a review verdict (Review, or Validate for
research and infra). Vitality observation and the recovery ladder are in [Head vitality](HEAD_VITALITY.md);
the headless-card contract is in
[Protocols](protocols/delivery.md#a-card-in-an-active-state-with-no-worker).

Each waiting tick reads the head as `head-status` does (`command_terminal_status`): its launch-identity
pid heartbeat, the exact-run provider cursor and its child processes, reduced to one vitality verdict
([Head vitality](HEAD_VITALITY.md#decision-path)). A heartbeat naming a gone process takes the stall
path: one respawn in the same workspace, then Blocked. A runtime that answers unavailable is not a dead
head; the waiting ceiling still runs as a fallback.

The launch-identity heartbeat, written by the launcher before `exec`, lives under
`UMMANU_DISPATCHER_BODY_DIR` (default `/tmp`) with its leaf handoff; respawn deletes both first. A
matching live heartbeat is positive liveness; a dead one takes the stall path; missing or unreadable
keeps the output fallback; a live mismatch is degraded and never authorizes a close, stop, signal,
adoption or replacement. The raw command override has no heartbeat and stays on output checks.

On a live mismatch the dispatcher still reads the recorded run's journal. A recorded exit proves
that run ended, without authorising action against the live process. With or without a recorded exit,
a mismatch that lasts past the wait ceiling brings one operator comment per cycle. The same bound
applies when nothing can observe the head. The tick reports the current ceiling and evidence, so a
change to either leaves the comment intact. A launch timestamp alone does not count as observed
terminal output.

Every fresh progress signal restarts the waiting window, so a ceiling measures silence, not task age. A
head that printed nothing since launch gets the short first-output window; TUI heads on an alternate
screen also count the session rollout file's modification time. First breach: one respawn; second:
Blocked.

A worker whose episode suspects or confirms a stall, with nothing landed for the round, first gets one
reminder per report round, delivered through its supervisor, to run the report command from its
`TASK.md` (`worker-report-prompted`, degraded). A suspicion never destroys: once the reminder is spent
the tick reports `worker-stall-suspected` (degraded) and waits. Under a confirmed stall, a spent
reminder, a head that cannot take one (exited, suspended or not addressable) or an unconfirmed send
takes respawn then Blocked. A head nobody could observe is never replaced on the clock: past the long
ceiling the tick escalates to the operator. The respawned worker gets the same `TASK.md`, commands and
generation.

A reviewer whose episode suspects or confirms a stall with no verdict gets the same treatment, once
per review head run (`review_verdict_prompted_run`): a reminder with the verdict body file and the
green and red `task verdict` commands (`review-verdict-prompted`, degraded), recorded as a
dispatcher comment on the card. A verdict on the next turn ends the wait. Under a confirmed stall, a
spent reminder, a reviewer that cannot take input (exec profile, suspended) or a refused send takes
respawn, then Blocked. A replacement reviewer gets its own reminder and card comment even when
the respawn count stays the same.

The card records each reviewer switch and its reason. Replaying a switch before launch keeps
the first reason, even if a later probe gives another answer. After another reviewer run, switching
between the same heads again gets a new comment. A red continuation uses the board's comment
time so a later retry can record the same decision once.

This idle bounce is a degraded tick and turns `ummanu automations health` red until a healthy tick follows.
The Blocked move after it is not degraded; the steward reports it as `new_blocked`. Every respawn writes a
board comment.

### A card in an active column with no worker at all

Before waiting, the tick checks there is a head to wait for. A card moved into an active column with
nothing running (a lost dispatcher record) is settled in that tick:

- `headless-worker-replacement-launched` (ok) — a replacement runs on the retained checkout; the outcome
  and a card comment name workspace, branch, candidate SHA and dirty flag. Nothing was reset.
- `headless-worker-recovery-refused` (blocked) — back to Blocked with `recovery_error`:
  `workspace_missing`, `workspace_unbindable`, `workspace_unreadable`, `candidate_unknown` (repair on
  disk), or `round_already_answered` (the round already has an accepted report; moving the card back was
  the wrong move).
- `orphan-worker-heartbeat-unbound` (degraded) — a live heartbeat at this card's worker pid path cannot be
  bound. Nothing is launched or signalled; find out whose process it is first.

Returning the same card again gets a fresh answer. While unresolved, `ummanu status` marks the attempt
`degraded` with `headless` details, and `ummanu sprint status` lists it under
`work.degraded_cards.items`. A card sitting in In progress is not on its own evidence that anything is running.

### Watchdog settings

- `UMMANU_INITIAL_OUTPUT_STALL_SECONDS` — first-output window, default 180.
- `UMMANU_REVIEW_VERDICT_STALL_SECONDS` — verdict ceiling after first output, default 5400.
- `UMMANU_WORKER_REPORT_STALL_SECONDS` — report ceiling after first output, default 21600.
- `UMMANU_HEAD_IDLE_STALL_SECONDS` — no production effect since the wait tick moved onto the vitality
  verdict; the vitality thresholds do not read it (see `docs/HEAD_VITALITY.md`, Thresholds).
- `UMMANU_LAUNCH_DELIVERY_MAX_ATTEMPTS` — ticks a head may hold an unaccepted pointer before relaunch,
  default 5.

The stall settings are read at check time; garbage or zero falls back to the default.

### Reports and verdicts

Heads write bodies to `ummanu-report-<ref>-<round>.md` and `ummanu-verdict-<ref>-<round>.md` in
`<data_dir>/artifacts/bodies/<ref>/` (or `UMMANU_DISPATCHER_BODY_DIR/<ref>/` when set), one directory per
card so a sandboxed head is given its own card's bodies only; the dispatcher keeps it and the root above
it at mode 0700 and refuses when another user owns it; files are left in place. `task report` and
`task verdict` read `--body-file` only as a regular file the caller owns, never through a symbolic link;
anything else is refused with `unsafe_body_file` and exit code 2. The round is part of the verdict request id.

A worker round ends only with a report under the request id the dispatcher issued, taken from the hidden
`<!-- report-round generation=N ids=... -->` line at the end of `TASK.md`. Do not edit that line. To report
for a worker by hand, copy the command from its `TASK.md`, ids included; a report under any other id is
written to the card and moves nothing.

`ummanu task report` answering `audit_pending` means the comment landed but the audit did not: rerun
the same command unchanged (answers `replayed`) or run `ummanu task reconcile-audit`.

## Background-role telemetry

```bash
python3 -P -m ummanu automations health
```

One line per role: timer state and freshness of the last healthy tick. Expected state comes from
`host.components` of the bound `instance.yaml`; an explicit `enabled: false` prints `DISABLED` and is
neutral. An unreadable config prints an error. Non-zero exit: an enabled role is red or the config is
unavailable.

- `scripts/ummanu-agent-gate.sh` runs every role through one environment and exit-code protocol
  (every role through `python3 -P -m ummanu automations`, which injects the board ports steward and retro need). It
  resolves the checkout as `UMMANU_RUNTIME_PYTHONPATH`, then `UMMANU_REPO`, then `$HOME/ummanu`, and
  uses only that checkout's `.venv/bin/python3`. A `configuration error` naming the checkout means its
  source tree or interpreter is missing, non-executable or another venv's; it fails before precheck.
  Inspect the rendered units or `ummanu doctor`, then repair as the owner from a healthy installed
  command:

  ```bash
  ummanu upgrade --no-pull --product-root /absolute/path/to/selected/checkout
  ```

  Do not use system-wide `pip`, copy site-packages or point `PYTHONPATH` at another checkout.

- curator, steward and retro run logs live under `$UMMANU_STATE/<agent>/`, by default `~/ummanu-data/automation-state/<agent>/`.
  Healthy is the last event whose result is neither `error` nor `board-unreachable`.
- Curator harvest limits (`UMMANU_CURATOR_MAX_TURNS`, `UMMANU_CURATOR_MAX_INPUT_BYTES`, `UMMANU_CURATOR_MAX_SOURCES`),
  routing and pending-batch rules are in [Protocols](protocols/memory.md#memory). Precheck exit 102 is a
  successful deferred tick. A lock file never needs stale-PID repair. An unversioned, stale, foreign,
  corrupt or cursor-only pending file is refused and left untouched.
- the `pipeline` line comes from the production dispatcher's tick telemetry: time, healthy or degraded,
  diagnostics. A degraded tick colours the line immediately; a Blocked card does not. A tick that died with
  an exception writes a failed record. A tick that never reached its state (lock taken, guard refused)
  writes nothing and shows up as missing freshness. A freeze is healthy unless the frozen tick failed again
  to stop an observer.

Readers resolve dispatcher state like the dispatcher: `--data-dir`, else `UMMANU_DATA_DIR`, else
`data_dir` from the instance (a relative value resolves from `instance.yaml`, `~` is expanded). Setting
`UMMANU_DATA_DIR` in `runtime.env` moves both writer and readers.

A continuous run of unhealthy ticks is one incident; the steward reports one unhealthy event (opening
reason, failed tick count, `retained_window` grouped by step/action and error code) and one recovery.
Deduplication uses monotonic incident/recovery counters and a telemetry `generation`; a changed
generation or a counter that moved backwards gives a telemetry-reset hit. The resource-flip signal reads
the dispatcher's readiness cache; an unreadable cache keeps the previous baseline.

## Units

Templates are documented in [packaging/systemd/README.md](../packaging/systemd/README.md). Units are rolled
out by `ummanu reconcile apply`; manual installation is neither needed nor a source of ownership. The
production dispatcher timer runs a one-shot tick. Memory, curator, steward and retro each have exactly one
scheduler owner.

### Production interpreter provenance

The dispatcher unit runs an isolated preflight before the `ummanu` entry point, catching an editable
install that points at a task workspace (even a vanished one). A refusal exits non-zero before importing
candidate code, records its classification and metadata target in tick telemetry, turns `triggered-agents
health` red, and gives the steward one incident.

`ummanu doctor --instance INSTANCE` reports `production_runtime_provenance` with the interpreter, product
root and offending target. The only supported repair is the command it prints:

```bash
PRODUCT_ROOT/.venv/bin/python3 -m pip install --no-deps -e PRODUCT_ROOT
```

Use Doctor's product root. Do not run `uv sync`, delete a task workspace, rewrite editable metadata, add
`PYTHONPATH`, attempt an automatic repair, or patch the unit by hand. The next valid tick closes the
incident.
