# Installation protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Checks and host ownership

```bash
python3 -P -m ummanu doctor --instance INSTANCE
python3 -P -m ummanu doctor --offline --instance INSTANCE
python3 -P -m ummanu doctor --instance INSTANCE --host-fixture DIR
```

`doctor` is read-only. A normal run checks config, data and live inventory; `--offline` keeps only
config and data; `--host-fixture` replaces live inventory with a deterministic fixture and cannot be
combined with `--offline`. Exit `0`: no unaccepted findings; `1`: unaccepted findings (or warnings under `--strict`); `2`:
invalid input or unreachable inventory. Without `--strict`, warnings alone stay green.

`doctor.accepted_findings` in the selected instance accepts an exact raw finding object with a
nonblank reason. Matching uses full structural equality, independent of object key order. Text
retains the row with an explicit accepted designation and reason; JSON adds `accepted: true` and
`acceptance_reason`. JSON `ok` and diagnostic exit `0`/`1` depend on unaccepted rows. Diagnostic
unavailability still exits `2`, including when its row is accepted. Recorded schema 1/2 documents
retain these annotations; released unannotated rows remain active. The shared doctor page,
dashboard and lamp display accepted doctor rows neutrally, without suppressing status faults or
unusable/stale/stuck recorded reads. See [operator declarations](../operations/web-transport.md#known-doctor-findings-and-foreign-project-directories).

`host.foreign_projects` lists immediate child directory names under `host.projects_root`.
Doctor normalizes each child through the existing project-path convention and excludes it only
from unmanaged-project parity. Absent foreign children are not required; an overlapping registered
checkout remains required. These names create no desired resource and change no reconcile install
or removal operation.

### Board schema gate

Every operational board-store connection reads Alembic's version table when it opens
(`board/schema_gate.py`, [Board store §7.4](../BOARD_STORE.md#74-schema-versioning-and-migrations)).
A store at an earlier revision of this build's migrations, or with no schema at all, is refused
before any schema-dependent statement with code `schema_owed`, the actual and expected revisions,
and every owed migration in application order; the upgrade's `board-store` step applies them. A
store at a revision this build does not know was migrated by a later build and is read as additive,
not refused. Bootstrap, provisioning, migration and restore are exempt: they are how an owed schema
is inspected and applied.

A normal `doctor` run reads the same assessment on the `read` role and never writes. Text prints a
`board schema:` line (`current at …`, `owed: …` followed by `board schema pending: …`, `ahead: …`,
`unavailable: …` or `not configured: …`); JSON carries the same dict as `board_schema`. An owed
schema adds the finding `schema_owed` with `actual`, `expected` and `pending`, and a store that is
configured but cannot be read adds `board_schema_unavailable`; both exit `1`. A current, ahead or
unconfigured store adds no finding. `--offline` and `--host-fixture` read no live board store and
report it `not inspected`; in JSON their status snapshot skips the sprints too
(`installation.sprints.skipped`), since sprints are read from that store.

Live parity uses the same desired state as `reconcile`: each project checkout is checked against the
normalised absolute path from its binding, including a path outside the projects root; the projects
root is only used to find unmanaged checkouts. An unreachable or unnormalisable expected checkout
makes project inventory unavailable (exit `2`), not a missing-on-host finding. Unit files and the
enabled/active state of long-running services and timers are
checked; a missing resource or unhealthy required state is a finding (exit `1`); a oneshot service
may be inactive. Units in `foreign_units` are excluded from managed parity.

```bash
python3 -P -m ummanu reconcile plan --instance INSTANCE [--host-fixture DIR]
python3 -P -m ummanu reconcile adopt --instance INSTANCE --logical-id ID [--yes]
```

`reconcile plan` reads desired state and inventory, applies nothing and writes no manifest;
`--offline` is rejected. Exit `0`: no conflicts; `1`: conflicts; `2`: invalid input or unreachable
inventory.

`reconcile adopt` touches one existing desired systemd unit. It adopts it only when the installed file
matches the shipped file's digest byte for byte, shows a fingerprint, and is a preview without `--yes`.
A confirmed run atomically adds a managed record without changing systemd or worktrees; any other
resource kind has no verifiable adoption identity and is refused.

## Connecting a project

Low-level onboarding stages:

```bash
python3 -P -m ummanu project add ...
python3 -P -m ummanu project provision-start ...
python3 -P -m ummanu project provision-apply ...
python3 -P -m ummanu project gate ...
```

A project's identity is set once by the top-level binding: `id`, `repo`, `adapter`, `default_branch`.
The mutable `plane`, `policy` and `remote` fields, the optional legacy `orca_binding` (never written
for a new project) and curator-only `curator_roots` are not identity and are carried over by a repeat
`project add`. Scanner and provisioning prepare changes
but do not enable a binding; enabling happens only through a passing gate tied to verified revisions, a
provision run and a write set.

An enabled binding is never rewritten by an ordinary `project add`. `project add --re-onboard` disables
the binding and drops its canonical adapter in the same transition that publishes the new draft, so the
project has no executable adapter until a new gate passes. The binding is written last, so an
interrupted re-onboarding stays visible as the enabled binding it started from and a retry completes it.
It enables nothing and grants the scanner and provision agent nothing.

A disabled binding on another adapter (e.g. `inventory-only`) is moved onto the project's own adapter by
a plain `project add` and stays disabled; provision and gate state reset to pending, and provision run
ids derive from the adapter. An enabled one still refuses.

A takedown opens a new onboarding cycle, recorded in the draft as `onboarding_cycle`; the provision run
id derives from it, so provision results and gate receipts from an earlier cycle cannot be reused on an
unchanged scanner head.

Registration needs no commit. `project add`, `provision-apply` and `gate` write `projects/<id>.yaml`
and `adapters/<id>.yaml` straight into the live root, and the next snapshot exporter window carries
them to the snapshot repository ([Recovery](../RECOVERY.md#writers)); drafts, provision runs and gate
receipts stay in `<data>/onboarding/` and are not exported. The live root itself is never a project:
a card whose project repository resolves to it is refused at admission
([Operations](../OPERATIONS.md#changing-installation-config)).

Diagnosis, stale draft recovery, re-onboarding and verification:
[Operations](../OPERATIONS.md#connecting-a-project-gate-and-stale-input-recovery).

## Secrets

```bash
python3 -P -m ummanu secret init --instance INSTANCE
python3 -P -m ummanu secret set --instance INSTANCE --id ID --scope SCOPE --purpose PURPOSE \
  --stdin [--environment VAR] [--materialize runtime-env|file [--materialize-path PATH]|none]
python3 -P -m ummanu secret list --instance INSTANCE
python3 -P -m ummanu secret import --instance INSTANCE --file ENV_FILE --scope SCOPE \
  --purpose PURPOSE [--materialize runtime-env|file [--materialize-path PATH]]
python3 -P -m ummanu secret remove --instance INSTANCE --id ID [--delete-file]
python3 -P -m ummanu secret materialize --instance INSTANCE [--target runtime-env|file]
```

A secret value never travels through argv: `set` reads stdin or `--file`; `import` takes a `KEY=VALUE`
env file (LF-separated, no comments or blank lines, one secret per variable). No command prints a value:
`list` returns catalog metadata only; `import` and `materialize` print ids and variable names. Reading a
value is internal API only.

For an existing secret, `--environment` and `--materialize` flags that are not given keep the stored
values, so `secret set --id ... --stdin` rotates a value without repeating the binding; the command
prints the binding in force afterwards. An explicit `--materialize none` removes the binding, and the
variable leaves the env file at the next `secret materialize` while another secret still writes that
file; once it was the file's last binding the stale line stays in it, as with a removed secret, until
the operator deletes the file or that line.

Host `runtime.env` uses a single-line subset of systemd `EnvironmentFile` syntax. The installer
and role launchers decode the same values as systemd: interior spaces and `#` in unquoted values
are literal, an unquoted backslash escapes the next character, and a whole value may be single-
or double-quoted. Double quotes preserve backslashes except before a double quote, backslash,
backtick or dollar sign. There is no variable expansion. For example, `KEY=a b` and `KEY="a b"`
both deliver `a b`; `KEY=a#b` delivers `a#b`. A literal backslash in an unquoted value is written
twice. Multiline values, continuations, quote concatenation and `export KEY=...` are refused.
Operator-written runtime files may contain blank lines and `#`/`;` comments; repeated variables
use the last assignment. Runtime diagnostics name the line and error, never its value.

The secret store keeps the **serialized right-hand side**, including its quotes and escapes,
so import followed by materialize still reproduces the source bytes and line order. The stricter
import rules above preserve that guarantee: comments, blank lines, CRLF, duplicate variables and
padding are refused. A stored value targeting an env file must use the supported serialization;
an unsupported value is refused before replacing that file. `secret set` refuses it earlier, before
anything is stored, whenever the secret is bound to an env file: by `--materialize` in the same
command, or by the binding an existing secret already has. A value that ends in a newline is the
common case, because `echo "$VALUE"` appends one; write
`printf '%s' "$VALUE" | ummanu secret set ... --stdin` instead. Redaction matches both the stored
serialization and the decoded runtime credential. Materialized files remain private (0600) and
outside the snapshot export allowlist.

`secret init` is interactive: it refuses when stdin or stderr is not a terminal, checked before the
recovery phrase is generated. The phrase is printed once to stderr, the operator confirms, screen and
scrollback are cleared, and `init` asks for a few words back before creating the store.

`init`, `set`, `import`, `remove` and `checkpoint-github set` take the live-root writer lock and write
`secrets/` all or nothing, starting no Git child; the next checkpoint carries the exported store files
out, and the answer's `commit` is the store's content revision ([Recovery](../RECOVERY.md#writers)). An
unchanged value is never re-encrypted. `list` takes no lock and writes nothing. `materialize` takes
the lock, writes only the materialisation targets outside `secrets/`, and refuses a target inside the
live root that the export allowlist would copy. Catalog metadata passes the same
redaction gate as `state/`; a secret pasted into `purpose` stops the write.

`materialize` visits only files that a catalog entry names, so the file of a removed last secret keeps its
plaintext. `remove` names it as `leftover_file`; with `--delete-file` it deletes the whole file and answers
`deleted_file`. The deletion is refused while other secrets still use that file, and where the environment
overrides `runtime.env` with a file `materialize` would refuse. `init` refuses when any part of a store
exists: a new key would lock the values that remain.

The installation key belongs to the installation user. The store does not isolate workers: no broker or
grants, and the key opens every secret. Store layout and recovery (`locked`/`missing`/`damaged` report):
[Recovery](../RECOVERY.md#secrets). Runbooks: [Operations](../OPERATIONS.md#runtime-secrets).
