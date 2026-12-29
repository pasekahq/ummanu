# Local web transport operations

Part of the operator runbooks: [Operations](../OPERATIONS.md).

## The local web transport

`ummanu web-serve` serves the dashboard and card pages over the `web-read` and `web-run` operations.
It answers on loopback only. Routes and codes: [Protocols](../protocols/web.md#serving-the-pipeline-locally).

> **It is never published directly.** A non-loopback bind is refused in code with: "this service has no
> password, no TLS and no authorisation, and its routes start real heads on this installation, so it
> binds a loopback address only. External access is published by the guarded front instead (`ummanu
> web-front`, DoD 5), which terminates TLS, checks a password and proxies here; this refusal is what makes
> that front the only way in". Do not weaken it and do not forward the port. Outside access is
> [the published web front](web-front.md#the-published-web-front).

The packaged `ummanu-web.service` runs it on `127.0.0.1:8787`. To run another by hand:

```bash
# start it in the foreground; Ctrl-C stops it
python3 -P -m ummanu web-serve --instance INSTANCE

# a second one beside the first, or a different data plane
python3 -P -m ummanu web-serve --instance INSTANCE --port 8788 --data-dir DIR

# head profiles from a registry other than the installation's own
python3 -P -m ummanu web-serve --instance INSTANCE --heads-registry REGISTRY
```

| flag | default | what it is |
| --- | --- | --- |
| `--instance` | `UMMANU_INSTANCE`, else `~/ummanu-data/instance` | instance directory or `instance.yaml` |
| `--data-dir` | the instance's own | override the data plane, or `UMMANU_DATA_DIR` |
| `--host` | `127.0.0.1` | bind address; refused unless every resolved address is loopback |
| `--port` | `8787` | bind port |
| `--heads-registry` | the installation's own | where `--profile` values resolve, or `UMMANU_HEADS_REGISTRY` |
| `--offline` | off | collect installation health without inspecting the live host |

**Stopping it** loses nothing: cursors belong to browsers. It does not stop heads its runs raised; a run
is ended by `ummanu web-run state --run-id RUN` when its result arrives or its deadline passes.

**Diagnosing it.** It logs one line per request on stderr. Direct reads:

```bash
curl -s localhost:8787/api/system | python3 -m json.tool | head -40      # the dashboard's document
curl -s -o /dev/null -w '%{http_code}\n' localhost:8787/api/tasks/REF   # 200, 404, 503 …
python3 -P -m ummanu web-read system --instance INSTANCE              # the same read, no HTTP
```

An unavailable source renders as a marked block with reason and age, never an empty list; an unreadable
record under `<data-dir>/webproto/runs/` marks that section and the JSON route answers 503
`backend_unavailable` naming the file. If the document is right and the page wrong, the transport is at
fault; if both agree, the source is. A port in use fails the bind naming it; a non-loopback `--host` exits
2 with `validation`.

### The operator's screen

Every fact is drawn once. What the bottom bar carries on every page — the provider windows and the
doctor lamp — has no panel of its own anywhere, and a page repeats nothing its header already says.
Long text (a goal, a decision, a report body) is in the page once, in the reading face: held to two
lines (eight for a report body on a card) and grown in place by `show more`, never a one-line preview
followed by the whole text again.

The dashboard (`/`) has three parts that fail apart:

1. **pipeline** — running, drained or frozen (since when, by whom), the dispatcher phase, the number of
   running PO turns, and the opposite control (`Drain…` opens a reason and the button; `resume`).
2. **attention** — while installation health reports a problem, a banner names the first one and links
   to `/doctor`; health that could not be read is the marked block every unreadable source gets. The
   facts behind health (checkpoint, disk, memory, load, cards, attempts, last tick, failed units) are one
   collapsed `Installation` panel.
3. **open sprints** — one card per sprint: goal (two lines), the card in hand with its state, age, gate
   and title, the heads (observer, worker, reviewer) with model and effort, and the card budget as a thin
   secondary line — a spend, not progress.

A sprint page (`/sprints/{ref}`) has a `Now` panel (the card in hand, the gate, what the observer is
doing, the heads, the budget line), the observer's call (decision in prose, its reasons and rejected
alternatives behind a disclosure, the next step), and tabs for the cards by state, the Definition of Done
rendered from its Markdown, the rest of the last resume, and the issues. The side panel says what no chip
does: projects, repositories, the declared observer and whether it is up (the held head is named only when
it is not the declared one), and the worker and reviewer pins. Closing an open sprint is under `More
actions`.

A card page (`/tasks/{ref}`) is headed by its ref and the card's title, which wraps rather than being
cut, and opens on its **Task** tab: the card's full description, rendered from its Markdown. Beside it
are the work (report, verdict, decision, result), the timeline of transitions with the records that made
them and the head changes between them ([Protocols](../protocols/attempts.md#head-changes)), and the raw event tail.
The timeline and the raw events are one vertical feed: each entry's kind, actor, one-line reason and
time (`3h ago`, the exact moment on hover and a link to the entry) on one line, and a long text under it
rendered from its Markdown at the full width of the column, collapsed past eight lines behind
`Show more`. The side panel starts with the card's facts as label and value; a long path or id keeps its
end in view and is cut in the middle, the whole value on hover. The side panel's `Heads`
lists every run the card recorded, by role: the latest run of each role is a chip with the model that ran
it — the exact id the run reported (`claude-opus-5-5`, shown as `Opus 5.5`), else the configured one
marked as configured — its effort (five bars and a word; hollow bars when no effort flag was passed and
the CLI default applies) and whether its process is alive; the runs before it are one line each, with
their own model, effort and attempt. A run a local-pty supervisor held links to its read-only view: the
tail of its terminal and its journal.

Card pages carry a comment and a move with reason (a second reason past the sprint's reservation); sprint
pages carry a comment and, when open, the close. All post to the routes in
[Protocols](../protocols/web.md#routes) as role `po`, actor `web`. There is no browser `decide`. Every page reloads
every 30 seconds unless a field has focus or holds other text than the page came with, or an image is
attached to an unsent `/po` message — a half-written message is never discarded by it, and a password field counts, so the `/po` token being typed in is never cleared by a
tick; the checkbox on the bottom bar turns the reload off. A page rendered as the answer to a POST — a refusal, normally — carries no reload at
all, because reloading one is the browser offering to send the submission again.

### The bottom status bar

Every HTML page the transport serves — the dashboard, sprints, projects, cards, `/history`, the sprint
form, `/po` and its sessions, and refusal pages too — ends in one bar fixed to the bottom of the viewport.
It shows what each provider subscription has left: for Claude and for Codex, every usage window the
provider reported, its remaining percentage and **how long is left until it resets** — `2d 12h left`,
`6h 45m left`, `42m left` or `less than a minute left`. A reset moment that has already gone by is
rolled forward by whole window lengths to the next one ahead, and the percentage is then drawn as
`stale`, because the reading predates that reset; a past moment with no usable window length, or a
reading with no moment, says `no reset time recorded` rather than showing a dash. One provider is one group and reads as one: its name is the group's heading, a
rule separates it from the next provider, each window is a chip of its own (`5-hour 73% · 1h 6m left`),
and the percentage follows the window's name at the chip's own gap. A percentage is drawn as the layer
rounded it, with a trailing `.0` dropped: `73%`, and `95.4%` when the reading really is fractional.
The exact moment is not lost: it is the hover title of that element, as the ISO
UTC string the reading carried. The time left is counted from when the page was drawn, not from when
the reading was taken, so a reading served from the cache does not overstate what is left. The bar is
the one place the windows are drawn. A `stale` reading that carries windows shows its last percentages
behind a `stale` chip, with the reason, how old it is (`2h old`, counted from its `observed_at` to the
render, which is its hover title) and, when rate limited, the next try (`next try in 42m`, the ISO moment
as its title). An unavailable provider, a stale reading with no window and a missing provider show the
word and the reason and no percentage at all: on a bar a number is read as what is left *now*, so no
reading is drawn as words rather than as a figure. An available reading taken a while ago says how old
it is. The bar's height is reserved under the page rather than overlaid, so it
covers nothing, the `/po` composer included. Up to 1100 px wide the bar's row wraps instead of cutting
off its tail, and the bar sits at the end of the page, stuck to the bottom of the viewport, as tall as
its rows need.

Its data is the cached provider layer (`ummanu.web.provider_usage`): each provider keeps in process its
last successful reading and its own next-attempt moment, five minutes after any read; a `429` moves that
moment to its `Retry-After` (delta-seconds or an HTTP-date), or without one to a doubling backoff from
`RATE_LIMIT_BACKOFF_START` up to `RATE_LIMIT_BACKOFF_CEILING` that the next success resets. A failure
after a success serves that success's windows as `stale` with the failure as its reason, a rate limit
adds `next_attempt_at`, and concurrent renders on a due provider share one request. A Codex reset
credit spent from the bar makes only Codex due.
With no fresh CLI observation (configured below), the Claude HTTP token is the first non-empty one of: `~/.claude/.credentials.json`
`claudeAiOauth.accessToken`, `CLAUDE_CODE_OAUTH_TOKEN` in the web process environment, and
`CLAUDE_CODE_OAUTH_TOKEN` under `env` in `~/.claude/settings.json`; an unreadable file or a missing key
only passes to the next source. All three are read again on every due fetch. The panel never copies,
logs or refreshes the token: it sends it only in the usage request, and an unavailable or rejected
login names the source, never the value.
Claude usage requests send the OAuth beta header and the pinned CLI-compatible
`User-Agent: claude-code/2.1.319 (ummanu)`. That header is no guarantee against HTTP 429,
even when the token works in the CLI. The same cache and `Retry-After` rules apply to this request.
**Rendering a page never adds a provider
call**: the transport hands the bar the cached read, so a hundred page loads inside one cache window ask
each provider once, and JSON routes, which render no page, ask nothing. A process built without the
provider layer, and a read that refuses, both still serve every page; the bar then carries the reason
where the numbers would be.


#### Claude CLI usage capture

Claude's bottom-bar percentages prefer a local Claude Code `statusLine.rate_limits`
observation over OAuth polling. Claude Code emits these after a normal interactive
response, including with a working inference-only setup token. This source needs no
extra provider request or OAuth refresh. See the [upstream statusLine contract](https://code.claude.com/docs/en/statusline).

Configure the user's `~/.claude/settings.json` statusLine command to run the installed
interpreter with `-I -m ummanu.runtime.claude_usage`. If a command already exists, pass its
complete shell-quoted command as `--forward COMMAND`; it receives the original stdin
and retains its stdout. Preserve the other statusLine options and all other settings.
Back up settings privately with mode 0600 under `~/.claude/` before editing; it may
hold credentials. Keep that backup out of repositories and the exported data directory. Configuration is
an explicit operator action, not something the web reader or upgrade silently does.
Use the absolute installed venv interpreter with `-I` to ignore a head workspace's
Python environment and same-named modules in its cwd. Removing this module requires
restoring the previous command first; rehearse restoring the backup before deployment.
Claude can hot-reload settings in existing sessions; no head restart is required.
New ordinary Claude interactive turns then refresh `~/.claude/ummanu-usage.json`.
Print/noninteractive turns may not emit statusLine; there is no background model call.

The collector atomically writes a 0600 file containing only two validated usage
windows and a conservative observation time from the transcript file mtime (stat only,
no transcript content read). Identical windows never refresh that timestamp, even on
a new reply, so idle re-renders cannot make old figures fresh. Concurrent writers are
serialized and older transcript timestamps cannot replace a newer snapshot. The stored
time therefore records the last changed reading, not every render. It discards session/transcript identifiers and
all other input. Missing/malformed windows leave the last snapshot intact. Readers
reject malformed, oversized or future-dated snapshots. A snapshot older than 15 min,
or whose window has reset, is visibly stale, never silently reset to zero. With a
fresh snapshot the bar does not call OAuth usage. Without one it retains the existing
OAuth sources, cache and Retry-After rules, using an older CLI reading when it is the
newest available evidence. New CLI data is visible even during an HTTP cooldown;
it never causes an early HTTP retry. Idle installations can show stale figures until
the next normal interactive Claude response. Remove the wrapper and restore the prior
statusLine command to disable capture; delete the cache to discard its last reading.


#### The doctor lamp, and the page behind it

The bar also carries a doctor lamp, at its left, on every page. Its state follows recorded findings:

- **red** — the installation cannot be trusted to run work, or its health is unknown. Any of
  `unit.failed`, `unit.missing`, `checkpoint.blocked`, `checkpoint.last_failed`,
  `checkpoint.rpo_exceeded`, `checkpoint.cut_lag_exceeded`, `checkpoint.unit_unhealthy`,
  `snapshot.foreign_commit`, `secret_store.key_unusable`, `health.unreadable` or
  `doctor.collection_stuck`.
- **yellow** — it runs, but somebody should look. Any of `pipeline.paused`, `dispatcher.divergences_open`,
  `host.inventory_unreadable`, `memory.index_missing`, `provider.red`. A problem whose code nobody has
  classified is yellow too — never green.
- **green** — health was read, and it reports no unaccepted problem.
- **unknown**: recorded doctor is not yet collected and status reports no problems. This initial
  state uses a neutral grey lamp. A real status finding still makes it yellow or red.

Each problem carries that stable code beside the sentence a person reads, and the **code**, not the
wording, is what the colour is decided from (`ummanu.webproto.reads.PROBLEM_SEVERITY`). Red wins
over yellow, and yellow over green: one red problem is a red lamp however many yellow ones there are.

**Health that could not be read is red and never green.** A reading that did not happen — an instance
that does not validate, a collector that refused — is reported as the problem `health.unreadable`,
with the reason, and the lamp goes red. An empty list is never drawn as a clean installation.

The lamp is a link to `/doctor` from every page. That page lists the current problems, each with its
code and its message, grouped by the severity that decides the colour, with the red group first; when
there are none it says so plainly; when health could not be read it says that, with the reason.

Refreshing the lamp combines status health with the latest recorded real doctor findings. The
dashboard's attention banner, Installation panel, lamp and `/doctor` share `DoctorLayer`'s one-minute
cache over `ReadLayer.health_snapshot`: `collect_status` with no sprints or panel probes, plus a local
read of `DATA_DIR/doctor/latest.json`. Page reads never launch doctor, provider or SSH probes. Status
severity remains unchanged; any unaccepted doctor finding, including an unknown future code, makes the lamp
non-green. Both sources retain their problems. `/doctor` shows finding code/message and identity/details,
doctor run/completion/exit and the web reading time separately; lamp hover text includes doctor run time.
Malformed, unreadable, stale, wrong-installation, wrong-mode and failed records remain explicit red
doctor problems. Missing first results and an ordinary first collection say `unknown / not yet
collected`, with no `health.unreadable` finding. A process built without the layer remains red.

#### Known doctor findings and foreign project directories

Edit the selected installation's `instance.yaml` through the normal instance configuration
workflow. Obtain the current complete row from `ummanu doctor --instance INSTANCE --json` under
`findings`, then copy that object as `finding` and give its acceptance a nonblank reason. For example,
if doctor emits `{"code": "restore_problem", "message": "memory index has not been rebuilt"}`:

```yaml
doctor:
  accepted_findings:
    - finding:
        code: restore_problem
        message: memory index has not been rebuilt
      reason: Rebuild is scheduled during the maintenance window.
host:
  projects_root: /srv/projects
  foreign_projects:
    - unrelated-checkout
```

Copy every field and value, including severity, target and measurements when present. For an
already accepted JSON row, omit only the added `accepted` and `acceptance_reason` fields. Object key
order does not matter; changed content or another target with the same code requires explicit
acceptance again. There are no code selectors, wildcards, regular expressions or prose matching.
Acceptance belongs to this instance. Remove its entry to restore ordinary classification on the
next doctor collection. Checks still run, and accepted rows remain visible with their reason in
text, JSON, the dashboard Installation panel and the doctor page. Only unaccepted doctor rows
affect the lamp; status faults and unavailable, failed, stale, wrong-installation, wrong-mode or
stuck diagnostic reads retain their normal classification.

A relative `host.projects_root` resolves from `instance.yaml`, like a relative `data_dir`, never from
the current directory.

Foreign projects are literal immediate child directory names, not registry IDs or paths. Empty
or whitespace-only names, `.`, `..`, separators, absolute paths and wildcard syntax are refused.
Doctor excludes present foreign paths from unmanaged-project findings. It does not require absent
foreign children, and a registered project with the same path still receives its normal
missing/present checks. This declaration does not create ownership or authorize cleanup.

The periodic recording below picks up configuration edits on its next collection. The shared web
cache then refreshes within one minute; refreshing a page alone does not run doctor. To collect
immediately, use the supported `ummanu doctor-record --instance INSTANCE` command. A direct
`ummanu doctor` run displays the new disposition but does not publish the lamp's recorded result.

#### Periodic doctor recording

The catalog materializer owns `ummanu-doctor.service` and `ummanu-doctor.timer`. The timer starts
30 seconds after boot and 60 seconds after the previous oneshot becomes inactive, with one-second
accuracy. It uses the installation runtime user, home, runtime.env and installed product venv. The
timer must be enabled/active; its triggered oneshot need not remain active. Component disabled/foreign
declarations retain their existing ownership boundary. Daily instance Git maintenance is independent.

The rendered command is `PRODUCT_ROOT/.venv/bin/ummanu doctor-record --instance INSTANCE --data-dir DATA_DIR`.
It calls this installed product's `python -P -m ummanu doctor --instance INSTANCE --json --findings-only`,
so the record does not grow with the number of sprints. That command's
`run_doctor_json`/`collect_doctor_inspection` remain the sole diagnostic evaluator. Manual fixture/offline
runs can pass `--host-fixture DIR`/`--offline`; records retain their mode, and a live web reader refuses
to treat those modes as a live diagnostic success. No scheduler runs in dispatcher ticks or page requests.

`DATA_DIR/doctor/latest.json` is a bounded document, schema version 2. Both parts share the installation
identity. `completed` holds the last completed attempt (including failures), or null before the first
completion. `collecting` holds only the current run's start and mode, or null after completion:

```json
{
  "schema_version": 2,
  "installation": {"instance": "/srv/instance/instance.yaml", "data_dir": "/srv/data"},
  "completed": {
    "run_at": "2026-09-29T00:00:00Z",
    "completed_at": "2026-09-29T00:00:02Z",
    "mode": "live",
    "outcome": "result",
    "exit_code": 1,
    "reason": null,
    "result": {"schema_version": 1, "ok": false, "findings": [{"code": "recovery_bypass", "message": "ambient credential configuration", "capability": "checkpoint-git-authentication"}]}
  },
  "collecting": {"run_at": "2026-09-29T00:01:02Z", "mode": "live"}
}
```

The recording command takes a nonblocking `doctor/record.lock`, atomically retains the validated
completed attempt alongside a new collection marker, then evaluates in a child process group with a 40-second
deadline and a 2 MiB output bound. The unit's outer deadline is 50 seconds and kills its control group.
Timeout kills the collector group, including its probes. Exit 1 with findings is a recorded diagnostic
result: the recording command succeeds. Exit 2 is `unavailable` and preserves diagnostic findings;
process/parse failures publish `failed`, without raw stdout/stderr or exception text. No secrets or
environments are stored. Publication uses a private sibling, file fsync, atomic replace and directory
fsync. Completion atomically replaces `completed` and clears `collecting`. A killed attempt leaves
the previous completed attempt readable with its original timestamps, or an honest initial unknown.
A write refusal fails the unit/journal and never refreshes the prior timestamp; the prior result
expires normally. No result history is stored.

Precedence is shared by all consumers: completed findings and freshness come from `completed` alone.
Collection metadata is current only when its start is strictly later than that completion; an older
or equal marker cannot make the completed run look stuck or override its mode. Producer UTC timestamps
retain microsecond precision so sequential invocations within the same second remain distinguishable;
released whole-second timestamps remain readable. Both parts are
validated under the same installation identity. An ordinary current marker adds no problem and
the dashboard and `/doctor` show `run in progress since <run_at>` beside the completed reading.
After more than 60 seconds it adds the separate red `doctor.collection_stuck` finding, with elapsed
time, threshold and a service/journal inspection hint. Exactly 60 seconds does not trigger it.
This allows 20 seconds beyond the normal 40-second child deadline (and 10 beyond the unit's outer
deadline) for termination and publication. An interruption can leave a marker behind; a subsequent
successful collection clears it. Genuine completed-result staleness remains red during collection.

Released schema-version-1 completed records remain readable and are retained by the next producer
run. A version-1 `collecting` record already erased its predecessor: it reads unknown/not yet
collected until completion, and its start still supplies the same stuck-run threshold. No historical
result is fabricated.

Freshness is 180 seconds from the completed attempt's UTC run start, not from current collection,
web collection time or file mtime. Future/invalid
times are malformed. An expired result retains its findings and says stale. Cache reuse can delay a
new result or expiry by at most another 60 seconds; each response uses one pinned reading throughout.

The dashboard's banner and `Installation` panel read that same cached reading, not a collection of their
own: one cache, one window, so they and the lamp cannot disagree, and they are up to one minute stale
exactly as the lamp is. A cache refresh is one collection however many requests arrive during it (they wait
for it and share it), and one response draws its panel and its lamp from one reading even when the
window expires mid-request. A warm dashboard render starts no subprocess and opens no `board/*.ndjson`. For the same
reason `web-serve` runs the board store's git-exclusion guard (`board-store.env` untracked and ignored)
once at start-up instead of on every request; a refusal it finds there holds for the life of the
process, and a store repaired or created later is picked up by restarting `ummanu-web.service`.

### Running a card through the installed service

The two POST routes, through the front, as `curl`. `~/.ummanu-owner.curlrc` is a mode-0600 file with
`user = "owner:..."` and `cacert = "DATA_DIR/webfront/caddy/pki/authorities/local/root.crt"`, so the password
never reaches a command line or history.

```bash
F=https://HOST
K=~/.ummanu-owner.curlrc

# 1. a card this installation may run: a registered project, no open sprint reserving it, Issues
curl -sS -K $K "$F/api/tasks/REF" | python3 -m json.tool | head -30

# 2. raise the worker. `request_id` is the client's, and it is what makes a retry safe
curl -sS -K $K -H 'Content-Type: application/json' "$F/api/runs/start" \
  -d '{"ref":"REF","request_id":"ID","profile":"WORKER_PROFILE","instruction":"..."}'

# 3. watch it. A reload of /tasks/REF resumes; so does the same GET from a kept cursor
curl -sS -K $K "$F/api/runs/RUN" | python3 -m json.tool

# 4. review it, by its result, once it has ended
curl -sS -K $K -H 'Content-Type: application/json' "$F/api/runs/review" \
  -d '{"request_id":"ID2","profile":"REVIEWER_PROFILE","worker_run_id":"RUN"}'
```

Profiles come from the installation's head registry and must declare `runtime = "local-pty"`; others are
refused by name. After a registry change, see [Updating the service](#updating-the-service).

Repeating a request with the same `request_id` and inputs returns the existing run (same run id, pid,
workspace); different inputs are refused. That is the recovery for a reload, reconnect or retry.

On a card page the state column is what the process did (`running`, `finished`, `process_failed`,
`source_unavailable`, `unknown`, with `(open)` or `(over)`); the outcome column is what it produced
(verdict, result summary, exit status).

### Opening a sprint from the browser

Routes `GET /sprints/new`, `POST /sprints` and `GET /sprints/{ref}`; contract in
[Protocols](../protocols/web.md#opening-a-sprint-from-a-browser). The form offers this installation's products,
open issues, registered projects and head profiles. Fill in goal and Definition of Done, tick at least one
issue and one project, choose the observer, and leave worker and reviewer on "the observer chooses" unless
a role must be pinned. It calls the same `sprint_create` operation as the CLI, as role `po`, actor `web`.
The browser does not offer `none`; use `ummanu sprint create --observer none` for that.

"Start this sprint" is the create; the tick raises the observer. The sprint page says:

| what the page says | what to do |
| --- | --- |
| saved — no observer is up for it yet | wait for the next tick; `ummanu sprint status --ref REF` agrees |
| running — an observer head is up | nothing |
| stopped — an observer was raised for it and is not alive | look at the dispatcher; do not resubmit |
| no observer — this sprint declared none | nothing |
| not established — this could not be read at all | production state unreadable; the sprint fields are still true |

`saved` long after a tick is a dispatcher question, not a create problem.

The form keeps one request id while open, so double submits reach one sprint. If it says the sprint exists
and its request did not finish, submit **the same form again** without reloading; a reloaded form is a new
request id and can create a second sprint. A refusal returns the form with your values, the reason in the
board's words, and a fresh request id (except the part-done case, which keeps id and values); the block at
the top says which.

A POST from another site is refused with 403 based on `Origin`. Clients sending none (`curl`, `ummanu
web-run`, the diagnostics above) are unaffected; to imitate a browser send `-H "Origin: https://HOST"`.

### Updating the service

Code: `ummanu upgrade` moves the checkout and its `web` step restarts and probes the transport
([Updating the published application to `main`](web-front.md#updating-the-published-application-to-main)).

Head profiles: edit the canonical registry, then materialize:

```bash
$EDITOR INSTANCE/heads/heads.toml
cd ~/ummanu && python3 -P -m ummanu upgrade --instance INSTANCE --no-pull
```

Never edit `<data>/heads/heads.yaml`: it is a generated snapshot pinned by `<data>/heads/source.yaml`, and an edited one
is rejected by the tick. The web process caches the registry, so a regenerated snapshot is a `web` step
restart reason (`the head registry snapshot changed`). If the upgrade stopped before its `web` step, restart
by hand:

```bash
sudo systemctl restart ummanu-web.service            # the front is PartOf= and comes with it
curl -s -o /dev/null -w '%{http_code}\n' localhost:8787/api/system   # 200
```

A `validation` refusal saying a profile "is not launchable" right after a registry change usually means
the process was not restarted.
