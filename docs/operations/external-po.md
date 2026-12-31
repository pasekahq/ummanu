# External PO clients

Part of the operator runbooks: [Operations](../OPERATIONS.md).

An external PO client is a program outside this host that holds a bearer token of the installation. A
token identifies one client and one actor, the name the client acts under. No service of the
installation accepts these tokens.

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

## Store and recovery

The clients live in `<data_dir>/po-clients/`, mode `0700`, one `0600` file per client with the SHA-256
digest of its token, never the token.

The directory is in neither the checkpoint nor a [cold archive](../RECOVERY.md#backend-aware-cold-archives).
A recovered installation has no clients and refuses every earlier token: run `add` again for each client
and give it the new token.
