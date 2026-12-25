# ummanu

[![CI](https://github.com/pasekahq/ummanu/actions/workflows/ci.yml/badge.svg)](https://github.com/pasekahq/ummanu/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/pasekahq/ummanu/badge)](https://scorecard.dev/viewer/?uri=github.com/pasekahq/ummanu)
[![License: AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue)](LICENSE)

Portable personal appliance for running multiple AI agent heads across many projects from a remote
VPS. The repository contains the CLI, the task and memory protocols, the dispatcher runtime, restore
logic, schemas and generic skills.

The product repository holds no installation data. Private installation configuration and portable
state live in the installation's live root, a plain directory; the snapshot exporter commits it into a
local snapshot repository and pushes that to a private instance remote, the recovery checkpoint. Local
mutable and derived runtime state lives in a local data directory. Install and recovery are documented in
[Recovery](docs/RECOVERY.md).

## Documentation

- [Vision](docs/VISION.md) — what the appliance is for and who it is for
- [Roadmap](docs/ROADMAP.md) — product states, milestones and open questions
- [Architecture](docs/ARCHITECTURE.md) — storage boundary, runtime flow, security model
- [Head runtime](docs/HEAD_RUNTIME.md): runtime defaults, Docker guard, progress journal and prompt handoffs
- [Head scopes](docs/HEAD_SCOPES.md): scope ownership, memory exits and host reconciliation
- [Head vitality](docs/HEAD_VITALITY.md) — observation axes, snapshots and their invariants
- [Outcome lineage](docs/protocols/attempts.md#outcome-lineage) — durable round handoffs between worker and reviewer launches
- [Board store](docs/BOARD_STORE.md) — board read/write inventory and the PostgreSQL schema
- [Requests growth](docs/BOARD_STORE.md#requests-growth-policy) — the decision to keep every `requests` row
- [Owned cleanup](docs/OPERATIONS.md#git-residue-read-the-manifest-then-replay-exact-targets) — who settles dispatcher-owned Git residue
- [Protocols](docs/PROTOCOLS.md) — command contracts for tasks, sprints, memory and secrets
- [Operations](docs/OPERATIONS.md) — runbooks for a running installation
- [Recovery](docs/RECOVERY.md) — the checkpoint contract, fresh install and restore
- [Testing](docs/TESTING.md) — CI suite taxonomy and local test boundaries
- [Old-name policy](docs/RENAME.md): allowed historical names and permanent guards

## Install

The host bootstrap supports Ubuntu 24.04. Prepare its Python prerequisite, then run the checkout
setup as the installation user from the product checkout (see [Recovery](docs/RECOVERY.md#fresh-install-and-recovery)
for account, checkout and private-remote setup):

```bash
sudo apt-get update
sudo apt-get install --yes python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[memory,dev]'
ummanu_product_root=$(pwd -P)
```

The editable install is required because the runtime also uses deployment assets from the checkout.
The shipped systemd units run `PRODUCT_ROOT/.venv/bin/…`, and `upgrade` installs dependencies only
into that `.venv`. Install and recovery verify the selected environment before materializing the host.

Bootstrap the host first:

```bash
sudo "$ummanu_product_root/.venv/bin/ummanu" bootstrap --instance-remote REMOTE --instance-dir INSTANCE \
  --installation-user INSTALL_USER
```

For a new installation, continue with:

```bash
sudo "$ummanu_product_root/.venv/bin/ummanu" install --instance-remote REMOTE --instance-dir INSTANCE \
  --installation-user INSTALL_USER --product-root "$ummanu_product_root"
```

To rebuild an existing installation from its private checkpoint, use `recover` instead of `install`:

```bash
sudo "$ummanu_product_root/.venv/bin/ummanu" recover --instance-remote REMOTE --instance-dir INSTANCE \
  --installation-user INSTALL_USER --product-root "$ummanu_product_root"
```

Bootstrap installs Docker and Compose from the distribution and provisions the loopback-only `postgres:16`
board-store container and persistent volume, with its local mode-0600 ignored `board-store.env`,
through the current Alembic head; see [Board store](docs/BOARD_STORE.md).

## Status

The project is pre-1.0. It is developed against one opinionated deployment
profile: a single trusted owner running one appliance on one host. See
[SECURITY.md](SECURITY.md) for the boundaries of that model.

## Contribute

Outside contributions are welcome. The project is built by AI agents with human review; if you have spare tokens, help us finish it.

- Find a task: [`help wanted`](https://github.com/pasekahq/ummanu/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22), [`good first issue`](https://github.com/pasekahq/ummanu/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22), [`token-heavy`](https://github.com/pasekahq/ummanu/issues?q=is%3Aissue+is%3Aopen+label%3Atoken-heavy) (big tasks), or [`help wanted` across pasekahq](https://github.com/issues?q=is%3Aopen+is%3Aissue+org%3Apasekahq+label%3A%22help+wanted%22).
- Every issue says where to start, how to check locally and when it is done; sizes are `size/S`, `size/M`, `size/L`.
- Claim an issue by commenting on it or asking to be assigned (label `claimed`); a claim is released after 14 days without a PR. One issue — one PR.
- Contributions are accepted under the project's license (AGPL-3.0-only); there is no CLA and no sign-off is required. See [CONTRIBUTING.md](CONTRIBUTING.md).
- Plans are in the [roadmap](docs/ROADMAP.md). Tests need no servers of ours: see [docs/TESTING.md](docs/TESTING.md).

## License

Copyright (C) 2026 the ummanu contributors.

Licensed under the [GNU Affero General Public License v3.0 only](LICENSE) (SPDX: `AGPL-3.0-only`).
If you run a modified ummanu for users over a network, section 13 asks you to offer them its source.
