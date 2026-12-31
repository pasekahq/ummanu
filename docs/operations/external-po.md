# External PO clients

Part of the operator runbooks: [Operations](../OPERATIONS.md).

An external PO client is a program outside this host that holds a bearer token of the installation. A
token identifies one client and one actor, the name the client acts under. The client reads the board
through the [MCP server](#mcp-server).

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

All four tools are read-only.

| Tool | Arguments | Answer |
| --- | --- | --- |
| `open_questions` | none | The In progress `decision` and `operation` cards, longest current wait first: `ref`, `kind`, `title`, `sprint`, `touches_production`, `waiting_since`, `waits_for`, `owner_answer_recorded` |
| `read_card` | `ref` | One card: `body`, `state`, `blocked_by`, `handover`, `owner_answer`, `comments` and its place in the sprint |
| `read_sprint` | `ref` | One sprint: `goal`, `definition_of_done`, `progress`, `status`, `budget`, `allowed_productions`, `owner_decisions`, `current_cards`, `resume`, `cards`, `comments` |
| `list_sprints` | `status` (`open` by default, `closed`, `stopped`, `all`), `limit` (50 by default, at most 200) | `ref`, `goal`, `status`, `opened_at` and `progress` of each sprint, newest first; `left_out` counts those past `limit` |

`waits_for` is `owner` after a handover and `client` otherwise. Once the owner's answer is recorded the card
waits for the client again and `owner_answer_recorded` is true. `waiting_since` is the claim of the card, the
handover or the owner's answer, whichever began the current wait. It is null, and the card comes last, when
the board holds no claim of the card.

`comments.items` holds the newest comments first, up to 30,000 characters of text; `comments.left_out` counts
the older ones that do not fit. A newest comment longer than that is cut and has `cut: true`.

A failed call is an MCP tool error with `{code, message}`:

| Code | Meaning |
| --- | --- |
| `not_found` | the board holds no such card or sprint |
| `validation` | an unknown tool, or a missing, unknown or invalid argument |
| `backend_unavailable` | the board or the installation config cannot be read |
| `internal_error` | a defect of the server; the traceback is in its log |

## Store and recovery

The clients live in `<data_dir>/po-clients/`, mode `0700`, one `0600` file per client with the SHA-256
digest of its token, never the token.

The directory is in neither the checkpoint nor a [cold archive](../RECOVERY.md#backend-aware-cold-archives).
A recovered installation has no clients and refuses every earlier token: run `add` again for each client
and give it the new token.
