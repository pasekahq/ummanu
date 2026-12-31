# Owner event operations

Part of the operator runbooks: [Operations](../OPERATIONS.md).

## Owner events

The bell in the dashboard's header counts the owner events nobody has read; `/owner-events` lists them
([Protocols](../protocols/po.md#owner-events-and-the-bell) has the entity, the producers and the rules). The
same list from a terminal, read-only through the board store's read role (it marks nothing read):

```bash
python3 -P -m ummanu owner-events list --instance INSTANCE            # open needs-the-owner first, then newest first
python3 -P -m ummanu owner-events list --instance INSTANCE --unread   # only what nobody read
python3 -P -m ummanu owner-events list --instance INSTANCE --json     # {unread, events: [...]}
```

Each line is `*` for unread, `#id`, the moment, the class, the kind and the subject, then the text.
Exit status `1` means the board store did not answer or owes a migration of this build (`the board
store is at schema revision ... it owes N migration(s), in order: ...`).

What each kind means:

| kind | class | means | what to do |
| --- | --- | --- | --- |
| `card_handed_to_owner` | needs the owner | the PO handed a `decision`/`operation` card to you with a reason | answer on the card page (the comment form posts as the owner) or in the sprint's PO session; it clears when the PO completes the card |
| `po_card_escalated` | needs the owner | the dispatcher escalated a PO episode on a card that timed out or failed unresolved; the text is the reason | read the card and its PO session; it clears when the episode is replaced or ended |
| `po_question_waiting` | notice | with `po.executor: external`, a `decision`/`operation` card waits for the client, after its claim or a recorded owner answer; the text gives its kind, title, sprint and production | the client answers it with the MCP tools `answer_decision`, `complete_operation` or `hand_to_owner` ([External PO clients](external-po.md#tools)), or answer it with `task complete` or `task handover`; it is marked read on the tick after either, or after the card leaves In progress another way |
| `steward_needs_human` | needs the owner | the steward's report card went Blocked with a "Needs a human" section | read the report card; mark the event read once handled |
| `sprint_closed` | notice | a sprint was closed | read its closeout on the sprint page |
| `sprint_stopped` | notice | a sprint's budget reached the hard limit and it was stopped | decide whether to reopen it |
| `sprint_stalled` | stalled | an open sprint's cards and decisions have not moved for 30 minutes; the text names its open cards and their states, Blocked cards, ready-skip reasons and the observer's record | look at the sprint and its observer; it is marked read when the sprint moves again or leaves open |
| `po_session_moved_account` | needs the owner | a PO turn left an account: it moved to another account of its CLI (the text names both resources, the hold's end and whether the conversation continued), or to the other CLI after an auth, plan or quota refusal (the text names the picked and running heads); or a refused turn failed because no PO account is ready (the text names every account and its reset time, and the card when the turn carried a card's result) | fix the login or the subscription; a session moved to the other CLI stays there; for a named card, ask the session to read it once an account is ready, because its result is not sent again |
| `po_session_moved` | notice | a PO session moved to the other CLI after any other provider refusal | read the session on `/po` |
| `provider_red` | notice | a provider's key expired or its login is missing, found by doctor, a probe, a head stuck on its login screen or a refused turn; one per resource and UTC day | renew the login or the plan |

Rows of kinds earlier releases wrote (`card_waits_for_person`, `e2e_budget_spent`, `e2e_after_merge`,
`budget_signal`, `observer_dead`, `head_dead`, `po_turn_failed`, `delegated_card_settled`) stay listed
by `owner-events list` and under `?all=1`; nothing writes them.

A notice or a stall is marked read by its button or by "Mark all notices read"; an event that needs the owner is
read by a click only when its card does not wait for the owner, and otherwise stays unread until the
card leaves `waiting_owner`. Advisory notice producers log a failed event write and go on.
Authoritative card waits require the event store: creation, replacement or settlement failure
refuses the enclosing mutation with a typed backend cause. PostgreSQL rolls back the card,
metadata, comments and occurrence together; restore the store and retry the same request ID.

The dashboard's sprint attention chip takes scoped open `needs_owner` event IDs from the same
SQL statement snapshot as the bell count and list. A card subject is joined through its sprint
foreign key; a superseded or archived card cannot fabricate a human wait. Page responses pin this
reading, so a settlement during rendering cannot split the chip from the bell. GETs write no events.
Routine observer, CI and wait-card waits are neutral. An unavailable event/card source and an
unknown sprint state do not mean attention.

PO handover inserts the established `card_handed_to_owner` event, settles the PO escalation,
and writes the mark/comment in one transaction with its handover occurrence;
completion clears the handover mark and settles its events in the transition transaction. Other
open needs_owner events retain their existing click/settlement behavior. Bell count includes genuine
unread notices, but notices cannot cause a sprint chip.

### The owner inbox relay on the secretary's host

`packaging/owner-inbox-relay/ummanu-inbox-relay` publishes one event into the secretary's owner inbox
(C1 `publish` on its unix socket), signing it with the producer key on the inbox host itself. The ummanu
host reaches it over ssh through a forced command, so the producer key never leaves the inbox host. It
is one stdlib-only `python3` file and needs no ummanu install.

It reads one JSON object `{"kind", "id", "payload", "source_ts"}` on stdin and prints one JSON line:

| `status` | exit | means | caller |
| --- | --- | --- | --- |
| `published` | 0 | the inbox holds the event; also on a repeat of the same event | done |
| `conflict` | 3 | the inbox holds other content under this `id` | do not retry; the event needs a new id |
| `refused` | 4 | any other C1 Error, with its `code` and `message` | do not retry; fix the event, the key or the inbox |
| `invalid` | 65 | the input breaks a C1 rule; `reason` names it. Key and socket were not touched | do not retry; fix the producer |
| `unavailable` | 75 | the socket is missing or refuses, no answer within the timeout, or an answer outside C1 | retry later with the same event |
| `config` | 78 | bad arguments, or a key file that is unreadable, open to group or others, or not 32 bytes | do not retry; fix the inbox host |

Over ssh, exit 255 is ssh's own failure to connect and means the same as `unavailable`.

Install it on the inbox host, as the user that owns the inbox socket and the producer key:

```bash
install -D -m 0755 packaging/owner-inbox-relay/ummanu-inbox-relay ~/.local/bin/ummanu-inbox-relay
```

On the ummanu host, a dedicated ssh key serves only this command (`ssh-keygen -t ed25519 -N '' -f
~/.ssh/ummanu-owner-inbox -C ummanu-owner-inbox`). Its public half goes into the inbox user's
`~/.ssh/authorized_keys` on the inbox host as one line, with the socket and key paths of that host
(the socket is `[inbox] socket` in that host's `~/.config/paseka/paseka.toml`; for the secretary profile,
`/run/user/UID/paseka/inbox.sock` and `~/.hermes/profiles/secretary/owner-inbox/producer.key`, with `~` written out):

```text
restrict,command="python3 /home/USER/.local/bin/ummanu-inbox-relay --socket /run/user/UID/paseka/inbox.sock --key-file /home/USER/.hermes/profiles/secretary/owner-inbox/producer.key" ssh-ed25519 AAAA... ummanu-owner-inbox
```

`restrict` turns off the pty and every forwarding; `command=` runs the relay whatever command the
client asks for, so the ssh client sends only stdin. `--timeout SECONDS` (default 5, per socket
operation) may be added to the command.

Check it by hand with one test event from the ummanu host. The event is real: the secretary delivers it
into the owner's session, so its text says what it is:

```bash
printf '{"kind":"task_result","id":"ummanu:relay-check:%s","payload":"ummanu inbox relay check","source_ts":%s}' \
  "$(date +%s)" "$(date +%s)" > /tmp/relay-check.json
ssh -i ~/.ssh/ummanu-owner-inbox USER@INBOX_HOST < /tmp/relay-check.json; echo "exit $?"
ssh -i ~/.ssh/ummanu-owner-inbox USER@INBOX_HOST < /tmp/relay-check.json; echo "exit $?"
```

Both runs print `{"id":"ummanu:relay-check:...","status":"published"}` and `exit 0`; the second proves a
repeat is harmless. `config` names the key file problem, `unavailable` the socket one.

### Pushing owner events to the inbox

With `owner_inbox` in `instance.yaml`, every dispatcher tick sends the new owner events through the
relay. Without the key the step does nothing and status says `not configured`.

```yaml
owner_inbox:
  transport: ["ssh", "-i", "/home/USER/.ssh/ummanu-owner-inbox", "-o", "BatchMode=yes", "USER@INBOX_HOST"]
  kinds: [sprint_closed, sprint_stopped]   # optional
```

`transport` is the argv the dispatcher runs with one event on stdin; the relay is that key's forced
command. `kinds` lists the owner event kinds sent and defaults to `sprint_closed`, `sprint_stopped`,
`sprint_stalled`, `card_handed_to_owner`, `po_card_escalated`, `po_question_waiting`,
`po_session_moved_account`, `steward_needs_human` and `provider_red`. A malformed section fails instance validation.

The dispatcher keeps a cursor over `owner_events` in its production state (`owner_inbox`). The first
configured tick sets it to the newest event and sends no backlog. Each later tick, a frozen one
included, after every other step, reads the events past the cursor in id order: an event of another kind only moves the cursor,
and an event of a sent kind goes to the relay, at most 10 sends per tick and 20 s each. An event
written before the step runs leaves in that tick; the timer starts a tick 60 s after the last one
ended. Each event is sent as:

| field | value |
| --- | --- |
| `kind` | `task_result` for `sprint_closed`, `task_blocked` for every other kind |
| `id` | `ummanu:` and the event's dedup key, each character outside `[a-zA-Z0-9:_-]` written as `_`; a result over 96 characters keeps its first 63 and ends in `:` and 32 hex digits of the key's SHA-256 |
| `payload` | `ummanu KIND SUBJECT`, a newline and the event text, cut at 65536 UTF-8 bytes |
| `source_ts` | the event's `created_at`, in Unix seconds |

What the relay's answer does to the cursor:

| answer | cursor | next |
| --- | --- | --- |
| `published` | moves past the event | the next event; this one is never sent again |
| `unavailable` (exit 75), ssh exit 255, no answer within 20 s, `refused` with code `internal`, an exit code the relay does not use, a transport that cannot start | stays | the tick stops; the next tick resends the same id and the same bytes |
| `conflict`, `refused` with any other code, `invalid`, `config` | moves past the event | the event is recorded as held with its outcome and message, and the next event is sent in the same tick |

`ummanu status` prints one `owner inbox:` line, and `status --json` carries `dispatcher.owner_inbox`:
`configured`, `state` (`not configured`, `not started`, `ok`, `retrying`), `cursor`, `pending` (events
of a sent kind past the cursor at the last tick), `checked_at`, `last_success_at`, `last_failure`,
`retry` (the event waiting, its outcome, `since` and `attempts`) and `held` (the last 20 held events).
Doctor reads the same section:

| finding | when | fix |
| --- | --- | --- |
| `owner_inbox_retry_pending` | one event has waited for a retry for more than 10 minutes; the message names the event, its inbox id and the last outcome | make the relay reachable: the inbox host, the ssh key, the socket |
| `owner_inbox_held` | one per held event, naming it and its outcome | repair the cause; the held event is not resent. Accept the finding under `doctor.accepted_findings` once it is handled |

A failure of the step itself, such as a board store that does not answer, is a degraded tick action
with step `owner-inbox`; the cursor keeps what was sent before it.

Check the whole path with one test event:

```bash
python3 -P -m ummanu owner-inbox test --instance INSTANCE
```

It sends one `task_result` event with id `ummanu:test:UNIX_SECONDS` through `owner_inbox.transport`, the
way a tick sends one, and prints the relay's line. Exit status is 0 for `published`, 1 for any other
answer (named on stderr), 2 when the instance is invalid or has no `owner_inbox`.
