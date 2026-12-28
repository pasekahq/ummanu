# Published web front operations

Part of the operator runbooks: [Operations](../OPERATIONS.md).

## The published web front

`ummanu-web-front.service` is Caddy (Ubuntu archive) terminating TLS and checking a password with
`basicauth`, proxying to the loopback transport. The bcrypt hash comes from the secret store. Commands and
guard contract: [Protocols](../protocols/web.md#publishing-the-pipeline-the-guarded-front).

**The address** is `https://HOST/` for each rendered `--site`; the account is `owner`. Plain `http://`
redirects.

**Certificates.** A site that is a DNS name gets a publicly trusted certificate from a public CA
through Caddy's automatic ACME: the name needs public DNS pointing at this host and inbound 80 and 443
open for the HTTP-01 or TLS-ALPN-01 challenge. Caddy keeps the account and certificate under
`DATA_DIR/webfront/caddy` and renews it. An IP literal or a local name (`localhost`, `*.localhost`, a
single-label name, `*.local`, `*.internal`) has no public certificate, so it gets one from Caddy's
internal CA, and the rest of this section applies to it.

**First visit.** On an internal-CA site, browsers show a full-page warning
(Firefox *Warning: Potential Security Risk Ahead*; Chrome *Your connection is not private*,
`NET::ERR_CERT_AUTHORITY_INVALID`). The connection is TLS either way; accept the warning (*Advanced* →
*Accept the risk* / *Proceed*) and the password prompt follows.

**Trusting the root.** The root is `DATA_DIR/webfront/caddy/pki/authorities/local/root.crt` on the host.
The front never installs it anywhere. Copy it to the browser's machine:

```bash
# copy it to the machine the browser runs on
scp USER@HOST:ummanu-data/webfront/caddy/pki/authorities/local/root.crt ummanu-root.crt
```

Import it as a trusted **certificate authority**: Firefox *Settings → Privacy & Security → Certificates →
View Certificates → Authorities → Import* with *Trust this CA to identify websites*; macOS Keychain Access
(*System* keychain, *Always Trust*); Chrome on Linux *Settings → Privacy and security → Security → Manage
certificates → Authorities*. Skipping this is fine: only the warning changes.

### Setting or reading the password

Values never travel through argv:

```bash
# the owner types their own, and it is read from stdin
python3 -P -m ummanu web-front set-password --instance INSTANCE --stdin

# or the product generates one from `secrets` and stores it
python3 -P -m ummanu web-front set-password --instance INSTANCE --generate
```

Read the current one back (writes a mode-0600 env file outside the repository):

```bash
python3 -P -m ummanu secret materialize --instance INSTANCE --target file
cat ~/ummanu-data/webfront/owner-password.env      # UMMANU_WEB_FRONT_PASSWORD=...
```

A new password takes effect after render and restart:

```bash
python3 -P -m ummanu web-front render --instance INSTANCE \
  --site https://HOST [--site https://ADDRESS ...]
sudo systemctl restart ummanu-web-front.service
```

### Web front sites

The addresses the front answers on are instance config, `host.web_front.sites` in `instance.yaml`:

```yaml
host:
  web_front:
    sites:
      - "https://HOST"
      - "https://ADDRESS"
      - "https://[IPV6-ADDRESS]"
```

The rendered Caddyfile is data-directory state, outside every checkpoint and snapshot, because it
holds the hash; `instance.yaml` travels with the live root. So `install`, `recover` and `upgrade`
render `DATA_DIR/webfront/Caddyfile` from this list in their `web-front-config` step, before the
`host` step enables and starts the front. The step runs `ummanu web-front render` as the owner of the
installation key (as root it crosses to that account, the way instance Git does), so the file is
written by the account whose Caddy reads it. A file already holding the same text is left alone
(`unchanged web-front-config: … current`); a rewrite makes the `web` step restart the pair.
The front proxies to the port the installed `ummanu-web.service` serves as systemd starts it: the
last `ExecStart=` across the unit file and its `ummanu-web.service.d/*.conf` drop-ins in lexical
order, an empty `ExecStart=` resetting it. A drop-in that moves the transport to another loopback
port therefore survives upgrades, and the `web` step probes that same address.

**Changing them.** Edit the list in `instance.yaml`, as any other instance config, then:

```bash
ummanu upgrade --instance INSTANCE --no-pull     # renders, then restarts the pair
```

`ummanu web-front render … --site …` by hand still works, but the next install, recover or upgrade
renders the configured list again.

**Without the setting.** An enabled front with no `host.web_front.sites`:

- `upgrade` keeps an existing Caddyfile byte for byte and renders nothing
  (`unchanged web-front-config: … kept as it is: host.web_front.sites is not set`); with no file
  either, the step is `skipped` with the same advice, and the `host` step's `caddy validate` fails
  on the missing file as it always did;
- `install` and `recover` refuse at prerequisites (`web-front prerequisite failed: …`), naming the
  setting and the render command, before any live write.

To move an installation that rendered its file by hand onto the setting, copy the site line of the
current file into the list (each comma-separated address becomes one entry) and run the upgrade
above; the same addresses render the same file:

```bash
grep -E '^https://' ~/ummanu-data/webfront/Caddyfile     # e.g. https://HOST, https://ADDRESS {
```

### Starting, updating and stopping

```bash
sudo systemctl status ummanu-web.service ummanu-web-front.service
sudo systemctl restart ummanu-web-front.service       # after a render; the unit has no reload
sudo systemctl stop ummanu-web-front.service          # off the public interfaces, now
python3 -P -m ummanu status --instance INSTANCE   # both units, enabled and active
```

The front is `PartOf=ummanu-web.service`: restarting or stopping the transport does the same to the
front. Both are `Restart=always` with a three-second delay. Units roll out through `ummanu reconcile
apply`; the Caddyfile does not, because it holds the hash — `web-front render` writes it under
`~/ummanu-data/webfront/`, mode 0600, untracked, from the [configured sites](#web-front-sites). `ExecStartPre` runs `caddy validate`, so a broken
render fails the start instead of taking down a running front.

### Updating the published application to `main`

`ummanu-web.service` runs the product from the configured editable checkout. A running process keeps
the code it imported at start but reads bundled schemas and other lazy files from the checkout as it is
now, so a checkout that moves under a running process can stop it answering. The supported update is one
command:

```bash
ummanu upgrade --instance INSTANCE      # `pull` fast-forwards ~/ummanu onto main
```

Its `web` step runs after `pull`, `dependencies`, `head-registry` and `host` succeed, restarts
`ummanu-web.service` (the front follows) and probes it. A failure in an earlier step stops the run before
the restart. Run the upgrade as the installation owner from the installed checkout
(`/home/dev/ummanu/.venv/bin/ummanu`), never from a task workspace: without `--product-root` it
materializes the configured checkout.

The `host` step uses the complete `packaging/systemd` catalogue of the selected target checkout,
including steward, retro and deep sweep. Component opt-outs and `host.foreign_units` exclude units
from its desired state. The existing managed manifest authorizes writes and runtime repairs;
an installed name alone does not confer ownership. An unchanged owned timer that is enabled but
inactive needs `start`; a disabled required unit needs `enable --now`. Healthy repeated runs leave
both the files and runtime unchanged. `--dry-run` names these repairs without applying them.

Upgrade verify and doctor use `host.unit_runtime_expectations` and `host.assess_unit_runtime`.
Required timers and long-running services must be enabled and active. Timer-triggered oneshot
services remain installed and owned but need neither persistent state. Verify collects fresh
runtime state after materialization, so unchanged bytes and a current manifest cannot hide an
inactive timer or a missing catalogue file. Doctor uses the installation-pinned checkout's
catalogue; upgrade uses its explicit target. Neither selects units from the caller's working tree.

Packaged units use the system manager in `/etc/systemd/system`, with services running as the
resolved installation owner. `infra.systemd.SystemdObservation` supplies the shared bounded probes
through `systemctl --system`, independently of root or another shell account. An execution or
manager/bus connection failure is explicitly unavailable and suppresses inventory comparisons;
a native nonzero status carrying `inactive` is an observed inactive state. The historical
unreachable operator user bus does not establish a user-unit installation or Orca schedule owner.
Fixture and offline diagnostics retain their no-live-probe behavior. Web, memory and PO process
receipts bind the PID, kernel start ticks, invocation id and process inputs
([Upgrade](upgrade.md#upgrade)); the PO's deferred-until-idle restart is unchanged.

Restart reasons, from repository-relative changed paths:

| reason | what moved |
| --- | --- |
| `product code or dependencies changed` | `src/` (`ummanu`, the background agents' `ummanu.automations` included), `pyproject.toml`/`uv.lock`/`requirements.txt`, or a reinstall by `dependencies` |
| `bundled schemas changed` | `src/ummanu/schemas/` |
| `a web unit file changed` | `ummanu-web.service` or the front unit |
| `the head registry snapshot changed` | `<data>/heads/heads.yaml` regenerated |
| `the web front configuration was rendered` | `web-front-config` rewrote `<data>/webfront/Caddyfile` |

| line | meaning |
| --- | --- |
| `changed   web: restarted ummanu-web.service and probed http://127.0.0.1:8787/api/system -> 200; wrote web process receipt: ...` | replaced, answered, receipt written |
| `unchanged web: web process receipt verified: ...` | the active process generation matches the receipt for this revision and inputs |
| `skipped   web: ummanu-web.service is not installed …` / `… is installed but not active; an upgrade does not start it` | the web receipt step has no active transport to reconcile; `host` starts enabled canonical services and `verify` checks their required state |
| `failed    web: …` | see below |

An empty pull does not prove the process is current: a checkout the dispatcher advanced, or a missing
receipt, makes `--no-pull` restart once. Between upgrades, `ummanu doctor` reports such a process as
`process_stale` (`` web runs <old>, checkout is <new>; run `ummanu upgrade` ``) or
`process_receipt_unreadable`, and the dashboard's Installation panel shows the same line per web,
memory and PO process, as a warning when stale or unreadable and as `<service> runs <revision>,
current` otherwise ([Status and doctor](../OPERATIONS.md#status-and-doctor)). Neither restarts anything.
`DATA_DIR/web/process-receipt.json` (mode 0600) is runtime evidence of the process generation,
revision and input hashes, excluded from backups. A missing or
mismatched receipt is stale, never `unchanged`; do not copy or edit it.

`--dry-run` compares `HEAD` with `origin/<branch>`, names the actions the target revision would cause
(`would restart ummanu-web.service and probe ...`), and writes nothing.

`upgrade` restarts onto the dependency set `dependencies` left. That step reinstalls when the venv does
not match the checkout by its receipt ([Upgrade](upgrade.md#upgrade)); it does not inspect a venv edited by hand
behind a matching receipt.

#### When the restart or the probe fails

*The restart failed* (`restarting ummanu-web.service failed: …`): nothing was probed; the old process may
or may not run.

```bash
systemctl is-active ummanu-web.service
sudo journalctl -u ummanu-web.service -n 50 --no-pager
```

*The probe failed* (`ummanu-web.service restarted but the loopback probe failed:
http://127.0.0.1:8787/api/system did not answer 200 within 20s …`): the new process cannot serve. The
message gives the last answer (`HTTP 500` or a socket error). An unexpected failure is a `500` carrying a
reference; the journal line under it names the exception and call site:

```bash
sudo journalctl -u ummanu-web.service -n 50 --no-pager     # the reference, the class, the frames
curl -s -o /dev/null -w '%{http_code}\n' localhost:8787/api/system
```

**Rollback** is the checkout plus `upgrade --no-pull` (`upgrade` is `--ff-only`):

```bash
git -C ~/ummanu log --oneline -3                  # the revision to go back to
git -C ~/ummanu switch --detach <previous-sha>
ummanu upgrade --instance INSTANCE --no-pull
```

`git switch` alone leaves the head-registry pin, units, dependencies and the memory and web processes as
the upgrade put them. `upgrade --no-pull` realigns them against the moved checkout: the venv and the memory
service through their receipts, the web transport through its own (the front is `PartOf=` and comes with
it). See [Taking the slice down, and rolling the application back a
revision](#taking-the-slice-down-and-rolling-the-application-back-a-revision).
For a target revision older than `bb43b5f`, that revision's `upgrade` has no
dependency or memory receipts. After `ummanu upgrade --no-pull`, also run
`"$HOME/ummanu/.venv/bin/pip" install -e "$HOME/ummanu[dev,memory]"` and restart
`ummanu-memory.service`.

When an upgrade did not finish, or a service was restarted by hand, check whether the process is newer than
the checkout:

```bash
git -C ~/ummanu rev-parse --short HEAD                        # which revision is checked out
git -C ~/ummanu reflog show --date=iso -1 HEAD                # when that checkout last moved
systemctl show -p ExecMainStartTimestamp ummanu-web.service   # when the process started
```

The process start (UTC) must be later than the reflog time (local time with offset). If the reflog has no
entry, ask the running process for a route only the expected code has, for example
`curl -s -o /dev/null -w '%{http_code}\n' localhost:8787/sprints/new`. The head-registry pin in
`<data>/heads/source.yaml` (printed by `ummanu status`) is written early in the upgrade and never proves the
upgrade finished or the process was replaced; a pin ahead of the checkout indicates a `git switch` rollback
without `upgrade`.

A request in flight during the restart fails; a reload a moment later reaches the new code.

### Taking the slice down, and rolling the application back a revision

**Taking the slice down** is `sudo systemctl stop ummanu-web-front.service`; the transport and pipeline
keep running ([Rolling back to before this front existed](#rolling-back-to-before-this-front-existed)).

**Rolling the application back a revision** while staying published: move the tree, then run
`upgrade --no-pull` against it (the upgrade last):

```bash
git -C ~/ummanu log --oneline -10     # `git -C ~/ummanu reflog` says what was installed when
git -C ~/ummanu switch --detach <revision>
ummanu upgrade --instance INSTANCE --no-pull
```

- `upgrade --no-pull` compares the venv and the memory service with the moved checkout through the
  dependency and memory process receipts ([Upgrade](upgrade.md#upgrade)), and reconciles both: it reinstalls the
  product with every extra the installation uses when the dependency manifests differ, and restarts the
  memory service when its revision, code, dependencies, model, pack or unit file differ. The `web` step restarts the
  transport through its own receipt. Do not install `[dev]` or restart units by hand.
- The rollback does not downgrade the board store. When the newer release migrated it, the `board-store` step
  answers `unchanged`, names the store's revision and applies nothing. The older release then reads the newer
  schema, which works only if the migration was additive; it is not checked here.
- An `upgrade` that ends `status: failed` did only the steps printed before the failure; it rolls nothing
  back.

For a target revision older than `bb43b5f`, that revision's `upgrade` has no
dependency or memory receipts. After `ummanu upgrade --no-pull`, also run
`"$HOME/ummanu/.venv/bin/pip" install -e "$HOME/ummanu[dev,memory]"` and restart
`ummanu-memory.service`.

A detached checkout makes the next upgrade's `pull` refuse by name, also under `--dry-run`. The installed
revision's own code decides this, so check it after a rollback:

```bash
git -C ~/ummanu grep -q 'detached HEAD' HEAD -- src/ummanu/installation/upgrade/checkout.py && echo refuses
```

Without `refuses`, a plain `ummanu upgrade` fast-forwards off the rollback with no warning: pass `--no-pull`
until you return. Return explicitly, the same way:

```bash
git -C ~/ummanu switch main
ummanu upgrade --instance INSTANCE --no-pull
```

### A snapshot of the whole thing, in one go

No password, nothing written to the installation:

```bash
{
  date -Is
  git -C ~/ummanu rev-parse HEAD
  git -C ~/ummanu status --porcelain
  systemctl show -p ActiveState -p SubState -p ExecMainStartTimestamp \
    ummanu-web.service ummanu-web-front.service
  ss -ltnp '( sport = :8787 or sport = :443 )'
  ummanu status --instance INSTANCE
  ummanu web-front check --instance INSTANCE
  for path in / /api/system /api/tasks/project-1/events; do
    printf '%s ' "$path"
    curl -sk -o /dev/null -w '%{http_code} %{size_download}\n' "https://HOST$path"
  done
} 2>&1 | tee ~/ummanu-data/webfront/snapshot-$(date -u +%Y%m%dT%H%M%SZ).txt
```

It shows the served revision and tree cleanliness, both units, that the transport is on `127.0.0.1:8787`
and only Caddy on `443`, the installation view, unguarded routes, and what an unauthorised client gets.

### Auditing what is exposed

```bash
python3 -P -m ummanu web-front check --instance INSTANCE
```

It parses the running configuration against every published route and prints `"unguarded": []`, or exits
3 naming the routes.

Over the wire, an unauthorised client must get 401 and no body:

```bash
for path in / /tasks/project-1 /api/system /api/tasks/project-1 \
            /api/tasks/project-1/events /api/runs/x; do
  printf '%s ' "$path"
  curl -sk -o /dev/null -w '%{http_code} %{size_download}\n' "https://HOST$path"
done
curl -sk -o /dev/null -w '%{http_code}\n' -X POST -d '{}' https://HOST/api/runs/start
```

Every line must read `401 0`. A `200` is an incident: `sudo systemctl stop ummanu-web-front.service`
removes the public listener at once and leaves the pipeline running; then investigate.

### Rolling back to before this front existed

Nothing in the pipeline depends on either unit. In increasing permanence:

```bash
# 1. off the public interfaces, this second; the transport and the pipeline keep running
sudo systemctl stop ummanu-web-front.service

# 2. rehearse or run guarded on loopback only — the same file, one line different
python3 -P -m ummanu web-front render --instance INSTANCE \
  --site https://HOST --bind 127.0.0.1
sudo systemctl restart ummanu-web-front.service

# 3. permanently: disable both halves, then let reconcile remove the units
sudo systemctl disable --now ummanu-web-front.service ummanu-web.service
```

For 3, set `host.components.web.enabled: false` and `host.components.web-front.enabled: false` in
`instance.yaml` and run `ummanu reconcile apply`. Delete `~/ummanu-data/webfront/` if wanted; drop the
password and hash with `ummanu secret remove --id web-front-password` and `--id
web-front-password-hash`. Remove Caddy with `sudo apt-get remove caddy`; `caddy.service` is masked so the
package never starts an unconfigured listener (`sudo systemctl unmask caddy.service` to undo).

### When it is unreachable

| symptom | what it means | what to do |
| --- | --- | --- |
| connection refused / times out from outside | the front is not listening, or the network is in the way | `ss -ltn '( sport = :443 )'`; `sudo systemctl status ummanu-web-front.service` |
| the unit is `activating (auto-restart)` | `caddy validate` refused the configuration | `journalctl -u ummanu-web-front.service -n 50`; re-render |
| `permission denied` binding 443 | the capability is not in effect | `systemctl cat ummanu-web-front.service` must show `AmbientCapabilities=CAP_NET_BIND_SERVICE` |
| a certificate warning that will not go away | no trusted root | see *Trusting the root*; not a failure |
| 401 with the right password | the running configuration is older than the store | re-render and restart; `web-front check` prints the file the unit reads |
| 502 after the password | the loopback transport is down | `sudo systemctl status ummanu-web.service`, then `curl -s localhost:8787/api/system` |
| a section is marked unavailable | a source below the transport refused | see [*Diagnosing it*](web-transport.md#the-local-web-transport) |
| every route answers `500` with `reference: <id>` | an unexpected failure escaped; a stale process against a moved checkout is the known cause | grep the reference in `journalctl -u ummanu-web.service`, then *Updating the published application to `main`* |

SSH is unaffected by the front; if it is wedged, SSH in and stop it.
