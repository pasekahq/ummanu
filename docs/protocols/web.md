# Web protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Serving the pipeline locally

The web transport is a caller of `ummanu.webproto` beside `web-read` and `web-run`: one route is one
operation, with no snapshot, state derivation, liveness rule or mutation of its own. Design:
[Architecture](../ARCHITECTURE.md#the-web-transport); running it:
[Operations](../operations/web-transport.md#the-local-web-transport).

```bash
python3 -P -m ummanu web-serve --instance INSTANCE [--data-dir DIR] \
  [--host 127.0.0.1] [--port 8787] [--heads-registry REGISTRY] [--offline]
```

**Loopback only.** The service has no password, TLS or authorisation, and two routes start real heads.
`--host` is resolved before a socket exists and refused unless every resolved address is loopback;
the literal resolved address is bound. External access goes only through the guarded front
([below](#publishing-the-pipeline-the-guarded-front)). Pages call operations in-process, so there is no
second internal HTTP surface.

HTTP/1.1 requests accept at most 64 KiB of body (512 KiB on the PO message route, whose session page
checks the size before sending, and 10 MiB on the PO image route) with one decimal
`Content-Length`; `Transfer-Encoding`, ambiguous or malformed lengths and a body shorter than its
declared length are refused with 400, oversized bodies with 413. Every framing or size refusal closes
the connection and advertises `Connection: close`, so unread body bytes cannot become another request.
Successfully read requests retain ordinary keep-alive.
Pages use inline styles and system font fallbacks, with no external font or stylesheet requests.

### Routes

The table is the whole externally reachable surface. No route takes a command, script, path or module
to run, and there is no catch-all (`tests/test_web_transport.py`). An unrouted path is 404 and an
unrouted method on a routed path is 405; neither reaches a handler.

| method | route | operation | answers |
| --- | --- | --- | --- |
| GET | `/` | `reads.system_snapshot` (+ `po.po_running_count`) | the compact dashboard: pipeline controls and running PO turns, the current health problem, open sprints with their card, heads and budget, and links to the board and all sprints |
| GET | `/board` | `reads.board_view` (+ `reads.board_filters`) | every work card in one column per state with its count, narrowed by `?project=<id>` and `?sprint=<ref>` or `?sprint=none` (вне спринта), each a tile: ref, title on one line, type, project, sprint or "вне спринта", current head, age in the column, a Blocked card's reason (two lines at most, the whole in its tooltip), a skipped Ready card's "not taken since <since>: <reason>" (two lines at most), a mark for a card waiting for the owner and a "no review" chip for a card whose review is skipped; the page takes the full width and an empty column collapses to its header and count; on a desktop screen the board fits the viewport, each column scrolls its tiles and the board keeps its scroll across a reload in the same tab; a narrow screen stacks the columns; above them the active filter and a GET form (the registered projects, вне спринта, the open sprints) with a reset to the whole board; a filter no card matches is an empty board; an unreadable board is a "board not readable" notice with its reason |
| GET | `/tasks/{ref}` | `reads.task_snapshot` (+ `ops.card_runs`, `po.po_session_titles`) | one card: its full description, state, attempt, heads with model and effort, product runs, worker and reviewer output, result, event tail; and, when the card carries them, the **Delegation** block ("Delegated by" the PO session's title linked to `/po/sessions/<id>`, its short id when untitled or gone, the successor the result goes to now, and each return: state, delivery, when, which session received it), the **Wait** block (the target as a run link, a card link with the awaited states, or a time; waiting since, deadline, state, the frozen result with its evidence link, and each return address with its delivery) and the **E2E** block (each run's SHA, link, state or result and wait card; the budget or cap, the budget mark with its decision card, and the after-merge state and runs). A PO store that does not answer marks the titles unavailable and leaves the rest of the page |
| GET | `/tasks/{ref}/heads/{run_id}` | `reads.head_view` | one of the card's local-pty heads, read-only: its journal's tail; a run id the card did not record is 404 |
| GET | `/sprints` | `sprint_reads.sprint_list` | active sprints or the searchable `?view=archive`, optionally filtered by `q` and `project` |
| GET | `/projects` | `reads.system_snapshot` | registered projects |
| GET | `/projects/{project}` | `reads.system_snapshot` (+ `sprint_reads.sprint_list`) | one project's registration details, a link to `/board?project=<id>` and collapsible sprint list |
| GET | `/sprints/new` | `sprint_reads.sprint_options` | the "new sprint" form, on this installation's own products, open issues, projects and head profiles |
| POST | `/sprints` | `sprint_ops.sprint_create` | open one sprint from that form; 303 to its page, or the form again with what was refused |
| GET | `/sprints/{ref}/heads/{run_id}` | `reads.sprint_head_view` | the sprint's observer head in the card head view's shape, read-only; a run id other than the one the dispatcher's observer record holds is 404 |
| GET | `/sprints/{ref}` | `sprint_reads.sprint_state` | one sprint: its current card, gate, heads and budget, **what it waits on** (`work.waiting_on`: a run, the owner or the PO, each linking its card; nothing when the list is empty), the observer's last decision, its cards, Definition of Done, resume and issues, its pins, whether its observer is up, and a link to `/board?sprint=<ref>` |
| GET | `/api/system` | `reads.system_snapshot` | the dashboard's document |
| GET | `/api/tasks/{ref}` | `reads.task_snapshot` | the card page's document; `?events=N` sets the tail length |
| GET | `/api/tasks/{ref}/events` | `reads.task_events` | one page of history; `?cursor=C&limit=N` |
| GET | `/api/tasks/{ref}/runs` | `ops.run_list` | every product run of one card |
| GET | `/api/tasks/{ref}/heads/{run_id}` | `reads.head_view` | the head view's document |
| GET | `/api/sprints/{ref}/heads/{run_id}` | `reads.sprint_head_view` | the observer head view's document |
| GET | `/api/runs/{run_id}` | `ops.run_state` | one run, and where its ending settles |
| POST | `/api/runs/start` | `ops.run_start` | raise a worker; body `{ref, request_id, profile, instruction?}` |
| POST | `/api/runs/review` | `ops.run_review` | raise a reviewer; body `{request_id, profile, worker_run_id?, ref?}` |
| GET | `/history` | `command_reads.command_history` | the whole command history as a page, newest first; `?cursor=C&limit=N` |
| GET | `/doctor` | `doctor.doctor_snapshot` | the problems behind the bottom bar's doctor lamp, each with its code, grouped by the severity that decides the colour; recorded state only, and health that could not be read is said as itself rather than as an empty list |
| GET | `/api/pause` | `pause_reads.pause_state` | whether the pipeline is paused, in what mode, since when, and the heads behind its cards |
| GET | `/api/pause/scope` | `pause_reads.pause_scope` | what a pause would reach: the open sprints, their cards, the running heads |
| POST | `/api/pause/drain` | `pause_ops.pause_drain` | drain the pipeline (no new claims; running heads finish); body `{reason}`, actor `web` |
| POST | `/api/pause/resume` | `pause_ops.pause_resume` | clear the pause and put back what a freeze stopped; body `{}` |
| GET | `/api/sprints` | `sprint_reads.sprint_list` | every sprint and what it is doing; `?status=open` (repeatable) filters |
| POST | `/api/sprints/{ref}/comment` | `sprint_ops.sprint_comment` | one comment on a sprint, under role `po` and actor `web`; body `{request_id, body}` |
| POST | `/api/sprints/{ref}/close` | `sprint_ops.sprint_close` | close a sprint; body `{request_id, reason, closeout, decisions?}` — `decisions` is the CLI's decisions file, as text or as its parsed object |
| GET | `/api/history` | `command_reads.command_history` | a page of the last commands across every entity; `?cursor=C&limit=N` |
| GET | `/api/history/{request_id}` | `command_reads.command_request` | what became of one request id |
| POST | `/api/tasks/{ref}/comment` | `card_ops.task_comment` | one comment on a card, under role `po` and actor `web`, or role and actor `owner` on a card carrying `waiting_owner` (the owner's answer, which the dispatcher forwards to the PO; a repeated request id keeps its first role); body `{request_id, body}` |
| POST | `/api/tasks/{ref}/move` | `card_ops.task_move` | move a card, the owner's intervention; body `{request_id, target, reason, sprint_override?, sprint_override_reason?}` |
| POST | `/api/providers/codex/reset-limit` | `provider_ops.codex_reset_limit` | spend one Codex rate-limit reset credit, under role `po` and actor `web`; body `{request_id}`, sent to the provider as `redeem_request_id`. A committed record for the id is returned as it stands (`replayed: true`) and nothing is sent; otherwise the Codex usage is re-read past the cache, and no available credit is `refused` without a consume (whether a reset applies is the provider's call: `applicable_available_count` follows an undocumented rule and the provider's own client offers the reset on any available credit, so the consume is sent and the answer recorded); otherwise consume is POSTed (30 s) and its `outcome` recorded: `reset`, `nothing_to_reset`, `no_credit`, `already_redeemed`, or `error` with its `reason`. Every answer is a `codex_reset_limit` record of the board audit, so `/history` lists it and `/api/history/{request_id}` answers for it; a `reset` clears the provider cache |
| GET | `/po` | `po.po_overview` | open PO sessions (with `?closed=1` the closed ones, with `closed_at` and a link back; the open list links to them with `closed_count`), newest `last_activity_at` first (latest of creation, turn start/finish, feed entry), each row linked by its `title` when set (then the start of its first message on a line of its own), else by the start of its `first_message` (earliest owner entry, 80 characters, `no message yet` without one), with last activity, CLI, model, state, running turn, short id and a `close` form; and the new-session form (CLI and model from `po.models`, effort from `po.efforts`) |
| POST | `/po/sessions` | `po.po_create_session` | open a PO session; form `request_id, cli, model, effort`; 303 to it, or the page with the refusal |
| GET | `/po/sessions/{session}` | `po.po_session` (+ `reads.po_delegated`) | one PO session: its title heading the page when set and a rename form beside the header, feed, turn states, message box, stop while a turn runs, close while none does; a closed one shows `closed_at`/`closed_by` and no message box or close; and the **Delegated cards** it delegated or inherited as a successor, each with its ref linked, title, kind, column and last return state, from one board listing (a board that refused is said as itself) |
| POST | `/po/sessions/{session}/messages` | `po.po_send` | queue one message with the PO service; form `request_id, text, attachment*` (each `attachment` a stored image name; the text the head reads ends with their absolute paths and the feed shows their thumbnails); 303 to the session once it is on disk, where it runs at once or waits for the running turn; a closed session is refused (409 `session_closed`) and a stopped service (503 `backend_unavailable`, `the PO service is not running`), nothing written |
| POST | `/po/sessions/{session}/attachments` | `po.po_attach` | store one image for an open session; the body is the raw bytes of a PNG, JPEG or WebP image (recognised by its signature), at most 10 MiB; answers `{kind: po_attachment, name, path}`, where `name` is `<sha256>.<ext>` and `path` its absolute place under `<data>/po/sessions/<session>/attachments`; other bytes 400 `validation`, a closed session 409 `session_closed`, nothing written |
| GET | `/po/sessions/{session}/attachments/{name}` | `po.po_attachment` | one stored image of the session with its media type; a name it does not hold 404 |
| POST | `/po/sessions/{session}/stop` | `po.po_stop` | stop turn `seq` if it is the running one; form `seq` |
| POST | `/po/sessions/{session}/close` | `po.po_close` | close the session as actor `owner`; empty form, no request id; 303 to `/po`, also when already closed (first `closed_at`/`closed_by` kept); a running turn or a queued message renders the session refused (409 `owner_conflict`), nothing written; unknown session 404 |
| POST | `/po/sessions/{session}/title` | `po.po_rename` | set the session's title, open or closed; form `title`, no request id (a repeat sets the same value); trimmed, one line, at most 120 characters, empty clears it; 303 to the session, or the session rendered with the refusal and the text kept (400 `validation`); unknown session 404 |
| GET | `/po/api/sessions/{session}` | `po.po_session` (+ `reads.po_delegated`) | the session page's document with `delegated`, the `po_delegated` read, and `queue_hold` while messages are queued and a PO service restart is pending (`reason: restart_pending`, the restart's `detail`, `since`, and the `running` turns of any session it waits for; the page shows it beside the queued chip) or PO recovery holds the service (`reason`, `detail`, `retryable`), else null; polled while a turn runs or a message is queued, the poll asking `?cards=0`, which reads no board and answers `delegated: null` |
| GET | `/owner-events` | `owner_events.owner_event_list` | the owner's bell: the unread owner events by default, `?all=1` every event (unread highlighted); open `needs_owner` events first, then newest first, with its class badge and subject link; `?unread=1` or any other value is the unread default; the board without `owner_events` reads as no events with the source `unavailable` ([Owner events](po.md#owner-events-and-the-bell)) |
| POST | `/owner-events/read-all` | `owner_events.mark_all_read` | mark every unread notice read; a `needs_owner` event is never touched; form `view?` (`all` returns to `?all=1`; missing or any other value to the unread default); 303 to the list |
| POST | `/owner-events/{event_id}/read` | `owner_events.mark_read` | mark one event read; a `needs_owner` event whose card carries `waiting_owner` is refused (409 `owner_conflict`); form `view?` (`all` returns to `?all=1`; missing or any other value to the unread default); 303 to the list |

A JSON answer validates against the packaged schema of its layer: `web-read` (system, task, events),
`web-run` (a run, its start or review, a card's runs), `web-sprint`, `web-pause`, `web-command`,
`web-card` (`card_commented`, `card_moved`), `web-provider` (`codex_reset_limit`), `web-head` (a card's
or a sprint's head view) and `web-po` (every document of the PO layer except an image's bytes, and the
session route's `delegated`). `web-head` and `web-po` name every field, so a new one changes the schema.

The dashboard (`GET /`) reads four documents — system snapshot, pause state, open sprints, running PO turns
— and a refusing one marks only its own section; only the snapshot's refusal fails the page. Card and
sprint pages carry the owner's actions as forms posting to the routes above: a comment, a move with its
reason, and on an open sprint a close. There is no `decide` route: `TaskWriter.decide` is observer-only,
so the owner's intervention on a parked card is a move.

A POST body is a JSON object with only the listed fields, except `/sprints`, which takes the submitted
form (`application/x-www-form-urlencoded`) with `request_id`, `product`, `goal`, `definition_of_done`,
`issues`, `projects`, `observer`, `worker`, `reviewer` and `local_run_exceptions`, and the `/po` and
`/owner-events` POSTs, which take forms too (the PO image route takes the image's raw bytes). An unknown
field is refused.

Instance checkpoints capture the complete PO SQL ledger and conversation, the PO queue and the
session images. Recovery imports PO SQL with restored contexts and publishes native attachment
bytes before admission finishes; the queue stays inert and historical absolute image paths are
not remapped. Coverage, fields and recovery limits are specified in [Recovery: PO SQL
capture](../RECOVERY.md#po-sql-capture).

A `/po` `request_id` belongs to one operation
and its inputs installation-wide (`po_requests`): repeated with the same inputs it answers the recorded
session, the turn, or the message still queued, and does nothing else; reused otherwise it is 409
`request_conflict`. Reads come from the board store and the queue directory; every write goes to the PO
service over its socket (`ummanu.po.client`), and with the service stopped it is refused as 503
`backend_unavailable` whose message starts `the PO service is not running`; the web never runs a turn. A
write that reached the service but lost its answer is 503 `backend_unavailable` with `data: {reason:
"outcome_unknown", action: "repeat_same_request"}` (`PoOutcomeUnknown`): it may have been done; a stop or
close may simply be repeated. A create or send that the service accepted (queue file written, session
committed) is answered as accepted even when a later lookup fails. A refused create or send form keeps its
request id, so a resend is a replay; it gets a fresh one only after a refusal whose `data` carries
`nothing_written: true` — service not reached, validation before the id was reserved, `request_conflict`,
unknown or closed session.

**PO documents.** `po.po_create_session(request_id, cli, model, effort)` answers `{kind:
"po_session_created", request_id, session_id, effort, repeated}`. `effort` is required and must be one of
the installation's offered efforts for that CLI (`po.efforts`, `default` never among them); an empty effort,
`default`, `none`, or one outside that list is refused (400 `validation`) and nothing is written. The effort
is one of the inputs the request id is bound to. `default` survives only as the stored value of sessions
opened before this rule: they resume with no effort flag, `effort` in their documents stays `default`, and
the pages say their effort is `not set`. `po_models()` (and `po_overview`) carry `models` and `efforts`,
each `{cli: [values]}`. Every session object (`po_overview.sessions[]`, `po_session.session`) carries
`effort` and `resolved_model` — the model the latest turn that reported one ran, `null` before any did — and
every turn object (`po_session.turns[]`, `last_turn`) its own `resolved_model`. `po_send(request_id,
session_id, text, attachments=())` answers `{kind, request_id, session_id, queued, seq, state, repeated}`:
`kind` is `po_turn_started` with the turn's `seq` and `state` when the message became a turn at once, or
`po_turn_queued` with `seq`/`state` null while it waits behind the running turn. `po_session` carries
`queued`: the session's messages not yet taken, oldest first, each `{request_id, text, source, queued_at,
metadata}`. [Operations](../operations/po-head.md#po-head-sessions-and-turns) says where each comes from.

### Opening a sprint from a browser

The sprint pages are a client of the contract above. Every form choice is an entry of `sprint_options`;
the observer and the two optional pins are selects over the registry's profiles showing label, model and
effort.

| field | what it carries |
| --- | --- |
| `request_id` | the id this form was served with, hidden in the form and submitted back unchanged |
| `product`, `goal`, `definition_of_done` | required; an empty one is refused by name before the layer is called |
| `issues`, `projects` | one value per checked box; at least one of each is required |
| `observer` | required, and always a profile the layer marked eligible: the `none` spelling `heads.observer.none` publishes is **not** offered on this route and a crafted one is refused before the layer |
| `worker`, `reviewer` | two independent optional selects whose default option is empty; an empty one reaches the layer as `None`, and never as the empty string |
| `local_run_exceptions` | optional; a JSON list of project, argv and rationale entries, empty for none; anything else is refused by name |

A field the form requires is refused by the transport, named field by field. What a sprint may be is
judged by `SprintWriter.create` through the layer, and the transport shows the refusal. Either way the
form returns with every submitted value, including a value the catalogue no longer offers (kept as a
marked choice).

The request id is minted when the form is served, so a double click, retried POST or reconnect reaches
the same sprint. Success is a **303** to `/sprints/{ref}`.

`sprint_create` claims the id with an input digest before the writer judges the inputs
([Idempotency](pipeline-reads.md#idempotency-1)), so a refusal spends the id:

| what the layer answered | what the form comes back with | why |
| --- | --- | --- |
| `OperationPending` | the same id and the same values, and the words "this sprint exists, submitting this form again is safe" | a sprint exists and only that id resumes it; a new form would open a second beside it |
| any other refusal | a **new** id, every submitted value, and the words "nothing was created" | the id was claimed and refused while nothing durable was created, so the corrected submission is a new request |

The browser form never offers `observer` `none`; use `ummanu sprint create --observer none`, and
such sprints render normally (`not_declared`). The sprint page renders `observer.launch.state` in words,
not colour alone.

### Who may make a mutation

Every POST is checked once, in `WebApp.handle`, before a handler is chosen, covering every POST route.
A POST whose `Origin` names an authority other than the `Host` it was addressed to is refused **403**
before any operation runs.

* No `Origin` header is not a browser and is allowed (`ummanu web-run`, `curl`, the diagnostics in
  [Operations](../operations/web-transport.md#the-local-web-transport)). `Origin: null` is refused.
* The comparison is authority, never scheme (the front terminates TLS and proxies plain HTTP to
  `127.0.0.1`).

GETs are not checked; the front's password decides read access. `Content-Security-Policy` carries
`form-action 'self'`.

### Protocol code to HTTP status

One table, in `ummanu.web.statuses`; no status number elsewhere in the transport.

| code | status | when |
| --- | --- | --- |
| `not_found` | 404 | the board or the run store answered and holds nothing under that name |
| `validation` | 400 | the request is wrong: a missing field, an unknown field, a bad page size, a cursor this layer did not issue |
| `owner_conflict` | 409 | the request is well formed and refused on the state of the world |
| `request_conflict` | 409 | a `/po` request id reused for another operation or other inputs |
| `session_closed` | 409 | a message into a PO session the owner closed; no turn, feed entry, request row or process. It never clears by waiting |
| `forbidden`, `role_masquerade`, `observer_identity_unbound`, `observer_sprint_mismatch` | 403 | a well-formed write refused on who is asking; nothing was written |
| `backend_unavailable` | 503 | a source this request needs could not be reached at all, the installation's own config among them: an instance config that does not validate is 503 on every route |
| anything else | 500 | a code this transport has never heard of — a defect of the transport, not of the client |

The transport's own refusals are 404 (unrouted path), 405 (unrouted method), 403 `cross_origin`
([above](#who-may-make-a-mutation)) and 503 `po_unavailable` (a process built without the PO layers). A
refusal on a page route is rendered as a page with the same status.

### Watching a card over HTTP

The server keeps no session state. A card page renders the snapshot's event tail and gives the browser
that page's `next_cursor`; the browser polls `/api/tasks/{ref}/events?cursor=...` from its own position,
so a reload, second tab or reconnect resumes without re-running anything or skipping events. A cursor
the installation will not honour is 400 (`validation`): watching stops with the reason, never reset.

The request id in a POST is the client's and kept across a reload. A comment, move or close form keeps it
together with the content it was sent with, so changed content gets a new id. `ops.run_start` / `ops.run_review`
answer a repeat with the existing run, so a repeated POST raises no second head.

### What a card page says about a product run

HTML `/tasks/{ref}` uses `ops.card_runs`: `RunStore.read_for_ref` reads only this card's canonical
records, and `_document` uses the existing `run_state.observe` evidence and framing. Deadline,
result and terminal evidence do not settle/save, start/stop a head, or look up/publish audit events
while rendering. A settled run retains its recorded ending and result. The API run/list routes and
`web-run state/list` retain their lifecycle and publication/republication behavior.

Before serving, `web-serve` calls `ops.prepare_card_runs` / `RunStore.prepare_ref_lookup` under
`.runs.lock`. This explicit, repeatable preparation scans released root run JSON, validates each
path/id/ref and rebuilds derived membership without rewriting canonical bytes or the request-id
index. A typed preparation failure is logged and serving continues with product runs unavailable,
preserving the other pages and canonical/history/request-index bytes. The lookup stays incomplete;
GET performs no repair. Dirty lookup after an interrupted write is recovered by explicit
preparation at restart; unrepaired canonical corruption keeps runs unavailable on that restart.
A never-created store stays absent, without writes;
its first writer initializes empty membership under the lock before claiming a canonical run.

The derived `runs/refs/complete.json` is a small versioned completeness token. For a card, SHA-256
of its ref names `refs/cards/<digest>.json` (ref and run IDs) and `refs/present/<digest>.json` (ref
and membership checksum). Both absent under a complete token mean no history for that ref; one
missing, a checksum/ref/id/path mismatch, an unavailable lookup directory, or a missing/dirty/corrupt
token is `backend_unavailable`. All canonical writers (`claim`, `save`, `settle`) enter
`RunStore._write` under the same lock: synced incomplete token, canonical record, affected card
membership/presence, synced complete token with a fresh identity. Ref reassignment updates both
memberships. Unprepared/dirty legacy stores can continue canonical lifecycle writes, leaving the
lookup incomplete until explicit recovery. Preparation discards stale derived membership only.

The HTML reader creates no lock or directories and never repairs. It checks the same complete
token before and after reading membership and canonical records; an overlapping writer refuses the
listing, including an absence proof, rather than returning a partial result. Each populated-card
read opens four lookup documents (two token reads and that card's pair) plus its canonical runs;
an absent-card read opens two tokens. Foreign history does not change those counts. Admission and
worker selection retain their canonical scan, so lookup incompleteness cannot admit a second head.

The supported restart/upgrade boundary stops released writers before preparation and serves only
writers participating in this protocol afterward. An old writer running concurrently does not
invalidate the token and is unsupported. Recovery is explicit preparation from canonical records,
never a GET. Filesystem edits outside RunStore, including deleting both halves of a card's
membership while retaining a complete token, do not participate in the completeness protocol.
Production activation is a separate operator action.

One row per run:

| column | what it is |
| --- | --- |
| `state` | what the run's *process* did: one of `running`, `finished`, `process_failed`, `source_unavailable`, `unknown`, with the reason the evidence gave and `(open)` or `(over)` beside it |
| `outcome` | what the run *produced*: the verdict when the result carries one (`state.result.verdict`), the head's own result summary, and the exit status or signal the supervisor recorded |

Both come straight from the read-only `product_run` document, with the same framing as the run API. A finished run
shows its result (a review its `green` or `red` verdict); a failed run shows `process_failed`, its exit
status and that no result was published; an open run says it has produced nothing yet.

## Publishing the pipeline: the guarded front

External access goes through Caddy (from the Ubuntu archive), which terminates TLS, checks a password and
proxies to `127.0.0.1`. The product implements no authentication: `basicauth` checks the owner's password
against a bcrypt hash taken from the installation's secret store at render time.

```bash
python3 -P -m ummanu web-front set-password --instance INSTANCE (--stdin | --generate)
python3 -P -m ummanu web-front render --instance INSTANCE --site https://HOST [--site ...] [--bind ADDR]
python3 -P -m ummanu web-front check --instance INSTANCE [--config FILE]
```

| verb | what it does |
| --- | --- |
| `set-password` | reads a password from stdin, or generates one from `secrets`; stores the value, its `caddy hash-password` bcrypt hash and a new browser-session secret as three catalog entries. A plaintext never travels through argv and nothing here prints one. |
| `render` | reads the *hash* and the browser-session secret from the store (creating that secret if an older installation has none) and writes the Caddyfile, mode 0600, under `<data-dir>/webfront/`. Refuses a non-https site address, a hash that is not bcrypt, an upstream that is not loopback, and any configuration it would then have to report as leaving a route unguarded. A file that already holds the same text at mode 0600 is not rewritten; the answer's `changed` says which. Install, recover and upgrade run this verb with the sites of `host.web_front.sites` ([Operations](../operations/web-front.md#web-front-sites)). |
| `check` | parses a rendered file and reports every published route it would answer without a password check, and every address it proxies to. Exit 3 when there is a finding. |

The front is the only listener on a public interface; the application refuses non-loopback addresses
before a socket exists. The rendered upstream is checked with the same loopback predicate as `--host`.
A request carrying the owner-session cookie (`__Host-ummanu_front`, 30 days, minted only after
`basicauth` admitted a request; its value derives from a secret rotated with the password) is proxied
directly; every other request on every path goes through `basicauth`. `ummanu.webfront.guard` parses the rendered file and asks, for every
entry of `ummanu.web.routes.ROUTES`, whether anything answers that path before a password check;
`tests/test_web_front.py` runs it over the shipped renderer and over counter-examples that must be
reported.

The renderer splits the sites into at most two blocks with the same body. DNS names get no `tls`
directive, so Caddy obtains and renews a publicly trusted ACME certificate (public DNS to this host and
inbound 80/443 required; state under the storage directory). IP literals, `localhost`, `*.localhost`,
single-label names, `*.local` and `*.internal` get `tls internal` (Caddy's own CA); trusting its root:
[Operations](../operations/web-front.md#the-published-web-front). Plain HTTP is only the redirect Caddy derives from
the `https://` sites; an `http://` block serving anything but a redirect is a `check` finding.
