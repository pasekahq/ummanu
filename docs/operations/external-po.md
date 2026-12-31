# External PO clients

Part of the operator runbooks: [Operations](../OPERATIONS.md).

An external PO client is a program outside this host that holds a bearer token of the installation. A
token identifies one client and one actor, the name the client acts under. The client reads the board,
settles its questions, comments, files issues and opens sprints through the [MCP server](#mcp-server).

## Issue, list and revoke tokens

```bash
python3 -P -m ummanu po-client add --instance INSTANCE --actor NAME [--json]
python3 -P -m ummanu po-client list --instance INSTANCE [--json]
python3 -P -m ummanu po-client revoke --instance INSTANCE --client ID
```

`add` prints the client id, the actor and the token. The token is shown only then: copy it into the
client at once. If it is lost, revoke the client and add it again. With `--json` the document is
`{actor, client_id, created_at, token}` and the reminder goes to stderr.

`NAME` is lowercase ASCII letters, digits and hyphens. `owner`, `ummanu`, `po-service` and the board
roles (`po`, `dispatcher`, `worker`, `reviewer`, `observer`, `steward`, `retro`) are refused, so a
client's words never read as the owner's or a pipeline role's. Two live clients cannot share an actor.

`list` prints one line per live client, oldest first: client id, actor, creation time in UTC. With
`--json` it is `{"clients": [{actor, client_id, created_at}]}`. It never prints a token or a digest.

`revoke` takes the client id from `list`. The token is refused from the next request on, with no restart,
and the actor name is free again. An unknown client id is an error.

A refused command prints its reason on stderr and exits `1`. If `add` or `list` names a malformed client
record, revoke that client by the id in the file name.

## MCP server

```bash
python3 -P -m ummanu po-mcp-serve [--instance INSTANCE] [--port N]
```

The command serves MCP over streamable HTTP at `http://127.0.0.1:8078/mcp` in the foreground until it is
stopped. `--port` takes 1 to 65535 and changes the port; the address is always `127.0.0.1`.
It needs the `memory` extra, which installs the MCP SDK.

### The service

An installation whose PO is external runs the command as `ummanu-po-mcp.service`. To switch it on, set the
executor in `instance.yaml` and upgrade:

```yaml
po:
  executor: external
```

```bash
ummanu upgrade --instance INSTANCE
```

The upgrade installs the `memory` extra and the unit, starts it and checks that it refuses a request without
a token. Every later upgrade restarts it; a call in progress at that moment fails.

To switch it off, set `executor: builtin` or remove the key, and upgrade again: the unit is stopped and
removed. The client tokens stay until they are revoked. To keep the external executor without this service,
set `host.components.po-mcp.enabled: false`.

```bash
systemctl status ummanu-po-mcp.service
journalctl -u ummanu-po-mcp.service -f
```

### Authentication

Every request carries `Authorization: Bearer <client token>`. The server keeps no session and reads the
client store on each request, so a revoked client is refused at its next request, also when it is already
connected. A missing, malformed, unknown or revoked token gets `401` before any tool runs. A client record
that cannot be read gets `401` too, and the log names the record.

The client id and actor of a call come only from its token. The log goes to stderr: one line per call with
the client id, actor, tool and result, and one per refused token with the reason. It never holds a token.

### Tools

Five tools read the board:

| Tool | Arguments | Answer |
| --- | --- | --- |
| `open_questions` | none | The In progress `decision` and `operation` cards, longest current wait first: `ref`, `kind`, `title`, `sprint`, `touches_production`, `waiting_since`, `waits_for`, `owner_answer_recorded` |
| `read_card` | `ref` | One card: `body`, `state`, `blocked_by`, `handover` (`since`, `reason`, `by`, `event_id`), `owner_answer` (`text`, `at`, `relayed_by`, `message_ref`), `comments` and its place in the sprint |
| `read_sprint` | `ref` | One sprint: `goal`, `definition_of_done`, `progress`, `status`, `budget`, `allowed_productions`, `owner_decisions`, `current_cards`, `resume`, `cards`, `comments` |
| `list_sprints` | `status` (`open` by default, `closed`, `stopped`, `all`), `limit` (50 by default, at most 200) | `ref`, `goal`, `status`, `opened_at` and `progress` of each sprint, newest first; `left_out` counts those past `limit` |
| `list_products` | `limit` (issues per product, 50 by default, at most 200) | The active products: `ref`, `title`, `projects` and `issues`, the open ones by priority, each with `ref`, `title`, `kind` and `priority`; `issues_left_out` counts those of the product past `limit` |

`waits_for` is `owner` after a handover and `client` otherwise. Once the owner's answer is recorded the card
waits for the client again and `owner_answer_recorded` is true. `waiting_since` is the claim of the card, the
handover or the owner's answer, whichever began the current wait. It is null, and the card comes last, when
the board holds no claim of the card.

`comments.items` holds the newest comments first, up to 30,000 characters of text; `comments.left_out` counts
the older ones that do not fit. A newest comment longer than that is cut and has `cut: true`.

`relayed_by` is the actor who passed the owner's answer on and `message_ref` names the owner's message. Both
are null when the record does not say that the answer was relayed, as with the owner's own comment.
`handover.event_id` is null when the audit holds no handover for the mark.

Seven tools write, as role `po` under the actor of the token:

| Tool | Arguments besides `request_id` | Effect |
| --- | --- | --- |
| `answer_decision` | `ref`, `decision`, `how_to_verify` | The `decision` card moves to Done with its completion record |
| `complete_operation` | `ref`, `what_was_done`, `how_to_verify` | The `operation` card moves to Done with its completion record |
| `hand_to_owner` | `ref`, `reason` | The card waits for the owner, who is notified ([Handover to the owner](../protocols/tasks.md#handover-to-the-owner)) |
| `record_owner_answer` | `ref`, `handover_event`, `quotation`, `message_ref` | The owner's words are stored as the answer to that handover; the card stays In progress and waits for the client |
| `comment` | `ref`, `text` | A comment on the card or the sprint `ref` names. It settles nothing: a card that waits for the owner keeps waiting |
| `file_issue` | `product`, `kind` (`bug`, `feature`, `question`, `improvement`), `priority` (`P0` to `P3`), `title`, `description` | A new open issue of an active product |
| `open_sprint` | `goal`, `definition_of_done` (a list of items), `product`, `issues`, `projects` | A new open sprint, which the dispatcher gives an observer |

Every argument is required and none may be empty; a list needs at least one item. The answer is
`{ref, action, event_id}`. Its `ref` names the new issue or sprint after `file_issue` and `open_sprint`, and the
`event_id` of `hand_to_owner` is the `handover_event` of `record_owner_answer`. A text that holds a heading of level 1 or 2
or an unclosed code fence is refused in a completion, because it would change the sections of the record.

`request_id` is the client's own id of the write, at most 200 characters. A repeat with the same arguments
answers the first result and writes nothing; with other arguments it is a `conflict`. The ids of different
clients are separate, also when one client replaces another under the same actor.

`open_sprint` takes its references from `list_products`: open issues of the product and registered projects.
The observer is the head registry's `role_defaults.observer`, no worker or reviewer is pinned, and the e2e
budget is the default of a new sprint. The sprint allows no production. Allowed productions, standing owner
decisions, another e2e budget and local run exceptions are the owner's to grant, so the tool has no argument
for them. The rules on what an open sprint holds, and on how many may be open, are in
[The open-sprint limit](../protocols/sprints.md#the-open-sprint-limit).

The server refuses a write before anything is recorded:

- every writing tool while `po.executor` is not `external`; the setting is read at each call;
- a completion of a card that waits for the owner, until the owner's answer is recorded;
- a completion of an operation on a production its sprint does not allow, or on any production when the card
  has no sprint, unless an owner's answer is recorded on the card. `allowed_productions` of `read_sprint`
  already includes the standing owner decisions. An operation that names no production counts as not allowed;
  `none` is always allowed.

`record_owner_answer` is the only way a client's call becomes an owner's answer. The board stores the
quotation, `message_ref` and the client's actor as `relayed_by`, and shows the answer as relayed. The server
cannot check that the owner wrote it. No tool changes allowed productions or standing owner decisions.

A failed call is an MCP tool error with `{code, message}`:

| Code | Meaning |
| --- | --- |
| `not_found` | the board holds no such card, sprint, product or issue |
| `validation` | an unknown tool, a missing, unknown or invalid argument, a card of another kind or not In progress, an archived product, a closed issue or one of another product, or an unregistered project |
| `conflict` | the card is already settled or already handed to the owner, `handover_event` is not the current unanswered handover, another open sprint holds a project or an issue or takes the last place under the limit, or `request_id` already recorded another write |
| `forbidden` | one of the refusals listed above |
| `backend_unavailable` | the board or the installation config cannot be read or written, or the head registry names no default observer; repeat a write with the same `request_id` |
| `internal_error` | a defect of the server; the traceback is in its log |

## Store and recovery

The clients live in `<data_dir>/po-clients/`, mode `0700`, one `0600` file per client with the SHA-256
digest of its token, never the token.

The directory is in neither the checkpoint nor a [cold archive](../RECOVERY.md#backend-aware-cold-archives).
A recovered installation has no clients and refuses every earlier token: run `add` again for each client
and give it the new token.
