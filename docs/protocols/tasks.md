# Task protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Tasks

The public path to the board is `ummanu task`. A card carries a `ref`, project, type, state,
dependency, claim, routing, workspace, retry and audit metadata:

```text
Code: Ready → In progress → CI → Review → Assessment → Post-merge CI → Done
                            └─────────→ Assessment (review skipped)
Research/infra: Ready → In progress → Validate → Assessment → Done
```

Board columns, in order: `Issues, Ready, In progress, Validate, CI, Review, Assessment, Post-merge CI,
Blocked, Done`.

`post_merge_ci` (Post-merge CI) is a persisted Card state for a merged card waiting on its exact
merge commit's CI. The board store, `task show`, `task list --state` and the board and read views
carry it. A real code merge enters it through the release writer, with no claim or worker round.
Only the [post-merge watch](sprints.md#post-merge-ci) can finish it on committed exact green CI evidence; a
committed non-green result ends only by an explicit [manual disposition](sprints.md#manual-disposition).
Releases that merge nothing retain their supported Done path.

A code report:done enters CI before the mechanical gate runs. Pending checks and transport retries
remain in CI. An accepted green gate for the current SHA permits Review when review is required,
or Assessment when review is skipped. Review includes reviewer launch recovery and provider holds.
A red gate returns the card to its worker through the existing bounded recovery path. Neither CI
nor Review has a direct Done or Issues edge; withdrawal goes through Blocked. Research and infra
keep Validate and their explicit review choice, without a candidate or mechanical gate.

Production reconciliation migrates live code Validate checkpoints before their next stage. A
pending or unaccepted gate moves to CI; a requested or running review with an accepted gate moves
to Review. A green skipped-review round continues through Assessment. The dispatcher audits the
migration and retains the claim, workspace, report generation, review baseline, gate receipt,
head identities, launch intents and verdict cursor. Board moves use a stable round request id;
reconciliation repairs a checkpoint left behind by an interrupted move. A lost record follows the
existing adoption path, including its durable review launch request. An inconsistent review/gate
checkpoint refuses migration while retaining the round. Historical Validate and terminal rows stay
unchanged. This uses the existing round store and reconciliation boundary.

For an open sprint with an observer head, a substantive reviewer verdict, green or red, parks in
Assessment: the reviewer stops and the round's worker remains suspended with its workspace until a
real observer decision. A worker's partial report parks from In progress without review. Green code
without an observer passes through an audited Assessment transition and automatically continues
the existing release on the same tick. Its saved park reason and committed typed Assessment entry
identify that automatic visit. Replay and lost-record adoption read this same entry; only the latest
visit can authorize automatic continuation. A managed or unproven park still waits for a decision
after its sprint stops or closes. Current routing cannot change the origin of an existing visit. The writer
checks the actual code card, accepted report, green verdict or skipped review, accepted gate policy,
and current sprint/observer context before merge or teardown and again at the terminal move.
No sprint, a closed or stopped sprint, an absent observer declaration or explicit `observer none`
are supported automatic contexts; an unreadable sprint or malformed declaration authorizes no
release. No observer decision is synthesized. Mechanical failures resolve through worker recovery
or Blocked. Assessment's stale threshold still reports a card waiting there.

### Roles and transitions

Which role may move a card along which edge is one registry, `CARD_TRANSITIONS` in
`board/card_transitions.py`, with the conditions some edges carry declared beside it. `task move`
admits a move through its one entry point, `admit_card_move`.

- Only the dispatcher moves a card into In progress, Validate, CI, Review or Assessment: a claim, a report,
  a verdict, a gate outcome or a decision it performs. Its other edges are Blocked moves out of its stages,
  the live Validate migration to CI/Review, Validate or Assessment to Done, In progress, CI or Review to
  Ready, Assessment to Review for a [targeted review round](delivery.md#targeted-review-round), and the two
  [wait card](#wait-cards) edges. A code merge releases Assessment to Post-merge CI; the watch alone
  completes Post-merge CI to Done or resumes a confirmed live Done+watch obligation in Post-merge CI.
- The PO moves a card along declared lifecycle edges to Issues, Ready, Blocked or Done;
  CI and Review allow Ready or Blocked.
- The observer has the PO's edges except any out of Assessment. A move out of Blocked needs a reason.
- The PO and the observer hold Post-merge CI → Done only for `task dispose-post-merge`
  ([manual disposition](sprints.md#manual-disposition)); `task move` refuses every exit from Post-merge CI.
- The steward moves a card from Ready, In progress, Validate, CI, Review or Assessment to Blocked and from Blocked
  to Done, each with a reason, from Blocked to Ready, and its own report card from In progress to Done.
- Workers, reviewers and retro move nothing.

Blocked is the emergency stop for the PO, the observer and the steward from every round column but
Post-merge CI and Done, for the observer also not from Assessment. A
refused move names the role, the edge and the handle to use instead: `task decide` for a parked card;
for a Blocked card, a return to Ready, which continues the round at the stage it stopped
([Return from Blocked](attempts.md#return-from-blocked)), or `task decide --kind rework`; `task cancel` or
`task supersede` to withdraw a card.

### Card kinds, live impact and the review choice

`task create --type` takes one of six kinds:

- `code`: a change to a repository, delivered as a candidate branch.
- `research`: an investigation or experiment; hypotheses and budget live in the description.
- `infra`: work on hosts or services rather than a repository.
- `decision` and `operation`: a question or a short action for the PO, executed in a turn of its
  sprint's PO session or by an external client, not by a head; see
  [Decision and operation cards](#decision-and-operation-cards).
- `wait`: a wait for one external or board fact, advanced by the dispatcher with no head; see
  [Wait cards](#wait-cards).

Kind, live-impact flag and review choice are set at create and shown by `task show` and `task list`
as `type`, `live_impact` and `review`. None of them is editable afterwards.

**Live impact** (`--live-impact`, research only; refused for `code` and `infra`) marks a research
card that touches live systems. Such a card is refused at create unless its description declares
bounds, and `task edit` cannot replace the description with one that lacks them:

```markdown
## Impact bounds

### Allowed
What may be touched.

### Forbidden
What must not be touched.

### Cleanup
How to undo what the card changed.
```

All three subsections must be present and non-empty inside the `## Impact bounds` section; the
refusal names what is missing or empty.

**Review choice** is stored on the card as `review: required|skipped`. The default is `required`
for `code` and `skipped` for every other kind; `--review required|skipped` overrides it in
either direction (a `decision` or `operation` card refuses `required`), and a reviewer head never changes it. The review choice decides whether review
runs; the reviewer head decides who reviews, and a sprint's reviewer pin sets that head exactly as
for any card, whatever the review choice. A caller-supplied reviewer head with `skipped` is refused,
at create and at `task edit --review-head`, unless it is the head the sprint pins. A card written
before the choice was stored reads as `required`. The store keeps the value in `tasks.review` and
`tasks.live_impact`, and export/restore carries both.

**Estimate** (`--estimate-minutes N`, `code`, `research` and `infra` only) is the observer's expected
worker time for the card in minutes, a positive integer. Zero, a negative or non-integer value, or the
flag on a `decision`, `operation` or `wait` card is refused (`validation`) with nothing written. The
value is one typed field of the card's extension bag (`extensions.extra.estimate_minutes`; no column,
no migration), written only at create, part of the create's request identity, and carried by
export/restore with the bag. `task show` and `task list` carry `estimate: {minutes, source}` on a
worker card: `source` is `card` for a stored value and `default` otherwise, where the default is 120
minutes. It is a reference point, not a ceiling or a budget: nothing stops,
parks, blocks or charges a card by it.

**Lifecycle by kind.** A `code` card delivers a candidate: after `report:done` the dispatcher runs
the mechanical gate (branch, pull request, CI), then review if required, and Done means the candidate
was merged. A `research` or `infra` card has no candidate. The worker's checkout need not be committed
or clean, no branch is published, no pull request is opened, no CI gate or workflow runs, and an
unchanged HEAD is never rejected as a stale result: every done report of a new round (for example
after an observer `rework`) is a fresh one. Its path is:

```text
report:done → Validate → reviewer, only if review: required
  → Assessment and an observer accept/rework/reslice decision, if the sprint parks for decisions;
    otherwise release at once
  → completion evidence check → teardown of the workspace and heads → Done
```

`report:blocked` behaves as for any card.

**Review choice.** `review: skipped` launches no reviewer for any kind, and `review: required` launches
one for any kind. A `code` card with `skipped` still runs the full mechanical gate and merges on
release; it only has no reviewer step. A release without a reviewer records the verdict as `missing`.

**Completion evidence.** Every way a card reaches Done (an automatic release outside a parking
sprint, an observer accept from Assessment, and a release replayed after a lost tick) passes one
dispatcher check. For `code` the evidence is the merge the release performs. For `research` and
`infra` it is a marked comment on the card written by the dispatcher; a comment from any other role
that carries the marker is not evidence. Without it the card goes to Blocked, not Done, with the
reason `completion evidence missing` naming the absent marker, and its workspace is kept.

- `infra`: the worker's done report body must carry two non-empty sections, `## What was done` and
  `## How to verify` (a command or an observation). `task report --kind done` refuses a body that
  lacks either. When it accepts the report, the dispatcher writes the completion record, one comment
  per report round, visible in `task show` and carried by export/restore:

  ```markdown
  [completion:infra]

  ## What was done

  ...

  ## How to verify

  ...
  ```

- `research`: a completion link naming the card's report directory:

  ```markdown
  [completion:research]

  state/knowledge/reports/<card ref>/
  ```

  The worker puts its report and every artifact (markdown, scripts, data, subdirectories) in one
  declared directory of its workspace, `.ummanu-report/`, with the report itself in a non-empty
  `.ummanu-report/report.md`. The directory is never committed to the project repository; bring-up
  adds `/.ummanu-report/` to the checkout's Git exclude. `task report --kind done` on a research
  card refuses, with a `validation` error, a workspace without that file.

  After the report is accepted and the review, if required, is done, and before the card parks in
  Assessment or is released outside a parking sprint, the dispatcher copies `report.md` and the small
  text attachments of `.ummanu-report/` (`.md`, `.txt` and `.csv` files of at most 256 KiB each, 2 MiB
  in all) to `state/knowledge/reports/<card ref>/` through the knowledge directory writer (`knowledge
  write --dir`, actor `dispatcher`; files only, no Git). Every other file stays in the workspace and
  is listed, with that path, under `## Not transferred` at the end of the copied `report.md`; a file
  left behind never Blocks the card. It then writes one `[completion:research]` comment
  whose request id is keyed on the report generation. The observer therefore decides with the report
  already in knowledge, and a replayed tick writes and comments nothing new. An observer accept
  repeats the transfer, a no-op for a card parked green and the transfer itself for a card parked by
  a red verdict. A rework round's next report replaces the directory's whole contents and writes a
  fresh link; the checkpoint history keeps the earlier rounds.

  If the transfer is refused or fails, the card goes to Blocked with the reason `research report
  transfer refused (<cause>)`, where the cause is `report_missing`, `path`, `secret` (in a copied
  text file), `size_cap` (a `report.md` over the 20 MiB knowledge cap) or `write_failed` (a filesystem
  or git error). No link is written, nothing is committed under
  `reports/<card ref>/`, and the workspace is kept. The completion evidence check is unchanged and
  still the only check before Done.

### Decision and operation cards

A `decision` card asks the PO a question; an `operation` card asks it to do something short. Both are
no-candidate kinds, never executed by a head: no workspace, branch, pull request, CI or reviewer.
`po.executor` in `instance.yaml` says who executes them:

- `builtin`, also when the key or the `po` section is absent: the PO service, in a turn of the sprint's PO
  session, as described from Submit on;
- `external`: a client outside the dispatcher, as described in [The external executor](#the-external-executor).

Any other value fails instance validation.

**Create.** The observer or the PO creates one (`task create --type decision|operation`, no other role). The
exceptions are the dispatcher's own cards: the `decision` for a spent e2e budget ([The e2e run
budget](e2e.md#the-e2e-run-budget)), and the `operation` for a refused production activation or for an
after-merge e2e run without a confirmed result or with a red hotfix no sprint or origin owns ([After
merge](e2e.md#after-merge)). A decision or operation card must carry `--sprint`, except when the PO cuts it
inside a PO turn: such a card carries its [origin](po.md#po-delegation) and may name no sprint, and the
session of that turn executes it (below). The dispatcher's budget decision for a card outside every sprint
carries that card's origin the same way. With no sprint and no origin it is refused (`validation`), except
the dispatcher's e2e cards with a `po_execution` assignment ([Standalone pipeline PO
execution](po.md#standalone-pipeline-po-execution)). It refuses, each with its reason, `--head`,
`--review-head`, `--review required`, `--live-impact`, `--seed-ref` and `--base-branch`. Its review is
`skipped`, and a sprint's executor pins do not apply to it. The PO needs no `--sprint-override` to create
one in its sprint.

An `operation` card names the production it touches: `--touches-production <project>|none` is
required on it, where `<project>` is a project of the instance registry (the check `sprint create
--allow-production` makes) and `none` means it touches no production. The flag is refused on every other
kind, and a missing flag or an unknown project is refused (`validation`) with nothing written. The value
is one typed field of the card's extension bag (`extensions.extra.touches_production`; no column, no
migration), written only at create and part of the create's request identity. `task show` and `task
list` carry it as a top-level `touches_production`, and the card page shows it. See
[Production rights](#production-rights).

**Submit.** When the dispatcher claims a Ready one it launches no head and cuts no workspace. The
claim moves the card In progress; such a card neither takes nor counts against the claim capacity,
which counts heads. The dispatcher then:

1. resolves the sprint's PO session, `sprint_session(sprint_ref, request_id)` (see
   [The sprint's PO session and productions](po.md#the-sprints-po-session-and-productions)). A card with no
   sprint goes instead to its origin session, or to the session that succeeded it in the card's origin
   line (`session_outcome: origin`; no sprint is resolved and no session opened). When that session is
   closed or missing at the submit, the dispatcher opens its successor the way a result return does
   ([PO delegation](po.md#po-delegation)), records it on the card and submits there under the same submit id;
   a successor that cannot be opened yet postpones the submit to the next tick (`po-service-unanswered`).
   Such a card's input says it belongs to no sprint and carries no sprint comments;
2. submits one input to that session, `source: dispatcher`, carrying the card ref, kind and title, the
   card body (cut at 1500 characters; the input names the command that shows all of it) and the exact
   completion command, and beside the text the card's structured facts (`card`, below). For a sprint's
   card the PO service adds the sprint's comments the session has not had yet, in board order:

   ```text
   python3 -P -m ummanu task complete --ref <card> --role po --kind <kind> --body-file <file> --request-id <id>
   ```

The input also quotes the handover command, for a card only the owner can answer (see
[Handover to the owner](#handover-to-the-owner)):

```text
python3 -P -m ummanu task handover --ref <card> --role po --to owner --reason-file <file> --request-id <id>
```

The facts are `{card_ref, kind, touches_production, sprint_ref, input, display_summary}`, with
`deliver_sprint_comments: true` for a sprint's card: `touches_production` is the
operation card's value (`null` on a decision card), `sprint_ref` is empty for a card with no sprint,
and `input` is `card` for this submit and `owner_answer` for a follow-up carrying the owner's answer
(below). A card with an origin records the session it is submitted to on itself (`po_return.executor`),
before the submit, for its reader; it is no proof of who completed the card. They are part of the submit's
fingerprint (`send_fingerprint(session, text, card)`, in `po_requests` and on the queued input), so a
replay is the same session, text and facts, and anything else under the same id is `request_conflict`
as before. A web input carries none, and a send without facts binds exactly what it bound before them.

The four request ids (resolve, submit, completion, handover) are `dispatcher-<claim attempt>-po-session-<card>`,
`...-po-submit-<card>`, `...-po-complete-<card>` and `...-po-handover-<card>`, derived at claim and kept on
the card's dispatcher record with the resolve's answer (the session, `created` or `recorded`), the frozen
input text and facts, and the submit's answer. A resolve or submit the service did not answer (`outcome_unknown`, the service not
running, or a refusal coded `unavailable`) is repeated on the next tick under the same id, never a
fresh one, since a fresh id could open a second PO session. The card stays In progress and the tick
reports `po-service-unanswered` (degraded); a service that stays down is not a failure of the card. A
refusal that is an answer (the sprint closed or missing, the session closed, the id bound to something
else) Blocks the card with `the PO service refused the <resolve|submit> of this card: <reason>`. A
dispatcher record lost with its state file is rebuilt from the dispatcher's own claim event, whose
request id carries the claim attempt, so the same requests are repeated. The frozen input text is lost
with the record, so the rebuilt record composes the input again from the card and the sprint as they
are now, and the service may answer its submit with `request_conflict` when the text changed. That
conflict is taken as submitted, not as a refusal, when the submit id is already the service's: a turn in
`po_requests`, or an input still pending in `po-queue/` for the same session. Any other conflict Blocks
the card.

**Complete.** The PO answers the card in that turn and completes it:

```text
task complete --ref <card> --role po --kind decision|operation --body-file <file> [--request-id <id>]
```

The body must carry two non-empty level-2 sections: `## Decision` and `## How to verify` for a
decision, `## What was done` and `## How to verify` for an operation. Otherwise it is refused and
nothing is written. It is allowed only on an In progress card of that kind and only for role `po`.
It is one Card transition In progress → Done whose reason is the rendered completion record, written
as the PO's comment in the same transaction:

```markdown
[completion:decision]

## Decision

...

## How to verify

...
```

(`[completion:operation]` with `## What was done` for an operation.) The record is read back only from
a comment the PO wrote, the way the infra record is read only from the dispatcher's. The same request
id repeated with the same body is a replay that writes nothing; with another body it is
`request_conflict`. `task complete` does not pass the sprint guard: it is the PO executing its
sprint's card, not an override move. Run inside a PO turn it records that turn's session
(`UMMANU_PO_SESSION`) in the transition's data as `po_session`; a repeat keeps the recorded one. It
permits nothing; a delegated card's result return reads it ([PO delegation](po.md#po-delegation)).

**Waiting.** After the submit the dispatcher checks the card once per tick, from the PO store and the
service's queue directory, not the service: `po_requests` names the turn the input became once the
service claimed it. The outcomes:

- the card left In progress (Done with its completion record): the dispatcher record is closed;
- the card carries the handover mark: it waits for the owner (below), whatever its turn did;
- the turn that took the input settled `completed` or `interrupted` and the card is still In
  progress without the mark: the card goes to Blocked with `PO turn <session>/<seq> ended <state> without
  completing the card`; a `failed` turn escalates to the owner instead and leaves the card In progress;
- the input is in no turn and the service set it aside in `po-queue/refused/` (its session closed or
  gone, its id bound to something else): it will never run, so the card goes to Blocked with `the PO
  service set the card's input aside and will not run it: <the service's reason>` (`find_refused` of
  the submit id);
- otherwise it waits: the input may still be queued behind a seed or another turn (`po-card-queued`),
  or its turn is running (`po-card-turn-running`).

The PO's Done and the dispatcher's Blocked are card transitions of a card linked to the sprint, so each
wakes the observer ([Resume and observer wakes](sprints.md#resume-and-observer-wakes)); the claim and the submit
do not.

#### The external executor

With `po.executor: external` the dispatcher claims a Ready decision or operation card as above (In
progress, a dispatcher record, no head, no workspace, no claim capacity) and leaves it there. It resolves
and opens no PO session and submits nothing, for a sprint's card, a card with an origin, a dispatcher e2e
card with a `po_execution` assignment and a card with none of them alike. Each tick reports
`po-card-waiting-client` for it. The start of each wait, at the claim or a recorded owner answer, raises
one `po_question_waiting` notice, which the owner inbox pushes ([Owner events and the
bell](po.md#owner-events-and-the-bell)).

The client answers with the same commands: `task complete` moves the card to Done and the next tick closes
the dispatcher record; `task handover` leaves it waiting for the owner ([Handover to the
owner](#handover-to-the-owner)). A recorded owner answer stays on the card, which then waits for the client
again. A disposition of an after-merge run is accepted only from a completion that a turn of the operation's
PO session recorded ([Native after-merge PO dispositions](po.md#native-after-merge-po-dispositions)), so one
completed outside a PO turn reads neutral.

Nothing completes or answers the card by default. After 30 minutes from the claim, or from the recorded
owner answer, the episode escalates once (`po_card_escalated`) and the card keeps waiting. A lost dispatcher
record is rebuilt from the claim.

The dispatcher still reads the PO store and the service's queue, because the setting applies per card:

- a card with an input the PO service took keeps the built-in path to its end, including the delivery of an
  owner's answer and the successor of a closed session;
- any other card follows the current setting on the next tick. One that waited for the client is submitted
  under `builtin`, or its recorded owner answer is; one whose submit the service never took waits for the
  client under `external`.

Results sent to a PO session (a delegated card's return, a wait card's `po-session:` address) go only to a
session that is open. For a closed or missing one no successor is opened: the delivery stays postponed with
that reason (`origin-return-postponed`, `wait-delivery-postponed`) and is repeated each tick.

#### Production rights

By default an operation touches no production; a sprint allows its operations the productions it names
at create ([`allowed_productions`](po.md#the-sprints-po-session-and-productions)), and the ones its PO allows
later with `sprint allow-production` (below). The rule is evaluated in one place: the PO service's
handling of a dispatcher submit (`PoService.submit`), after the request id is reserved and the session
found open. Neither the dispatcher nor the web evaluates it. It refuses nothing and hands nothing over: every operation card becomes a normal PO turn, and the rule only decides what that
turn's input says. On a submit whose facts say `kind: operation`, `input: card`, the service queues the
input with a **rights section** (`## Production rights (the PO service)`) that the turn's prompt, and
the session's feed, carry after the dispatcher's text:

- `touches_production` is `none`: the section says `touches production none: the sprint allows it. Touch
  no production in this turn.`;
- the sprint records a standing owner decision for that production: the section quotes it and says to
  run the operation without further confirmation, or not to touch that production;
- `touches_production` is in the sprint's `allowed_productions` (read through the
  service's sprint port): the section gives the rights line `touches production <p>; sprint <ref> allows
  [<list>]` and says the sprint allows it. The PO runs the operation with no confirmation;
- otherwise the section gives the same rights line (the list comma-separated, `[]` when empty) and the
  instruction to decide under the owner's standing rule: production of ummanu is allowed by default,
  because it is the development server; any other production only as agreed at sprint planning. If the
  PO may allow it, it records the allowance with `python3 -P -m ummanu sprint allow-production --ref
  <sprint> --role po --project <p> --reason <text> --request-id <submit id>:allow-production` and runs
  the operation in the same turn. If it may not, it hands the card to the owner with `task handover
  --to owner` ([below](#handover-to-the-owner)), as for any card. The service journal says `<card>
  queued for the PO to decide: <rights line>`;
- facts that are missing or malformed (an operation with no `touches_production`, a dispatcher input
  with no facts at all) and a sprint that cannot be read are refused as `unavailable`, with nothing
  queued. The input is never executed; the dispatcher repeats it each tick (`po-service-unanswered`)
  and the card stays In progress.

The rights section is the service's, not the submitter's: the request id binds the dispatcher's text
and card facts only, so a repeat of the same submit id answers the input already queued (or its turn)
whatever the sprint allows by then. A sprint opened before `allowed_productions` existed reads `[]`, so
each of its operations goes to the PO turn above, never straight to the owner.

An operation cut outside every sprint (`sprint_ref` empty, [PO delegation](po.md#po-delegation)) has no
sprint allowance to read or to record. Its rights section says so, `touches production <p>; no sprint`,
and tells the PO to decide it under the same standing rule: production of ummanu is allowed by
default; any other production only when the owner agreed to it, in the session or on the card; if not,
the PO hands the card to the owner. There is nothing for `sprint allow-production` to record, and the
service journal says `<card> queued for the PO to decide: touches production <p>; no sprint`. Its
`none` reads `touches production none: nothing to allow`.

A decision card gets no rights section. Neither does the owner's answer on a handed-over card (`input:
owner_answer`): the owner decided, so the follow-up is queued as today, its production line says to
follow the quoted owner answer, and the PO executes the card within it. Inside a turn the PO touches
only the production the card names.

**`sprint allow-production`.**

```text
sprint allow-production --ref <sprint> --role po --project <p> --reason <text> [--request-id <id>]
```

Role `po` only; the actor is `--actor`, default `$BOARD_ACTOR` (`po` in a PO turn). Another role is
refused with `role_forbidden`, and `--role po` with actor `observer` with `role_masquerade` (the one
check every sprint write makes). `--project` must be a project of the instance registry and `--reason`
non-empty (`validation`); the sprint must be `open` (`closed`, exit status `3`, otherwise). It appends the
project to `allowed_productions` and writes one audit event `production_allowed` (payload `project` and
`reason`; the actor in the event), so `sprint show` and `status` carry it at once. It only adds: a
project already allowed is a no-op that writes nothing and answers `already_allowed`. The request id
makes a repeat the same write, and binds the sprint and project; the same id for another project is
`validation`. No other field of the sprint's contract is editable this way, and nothing removes a
production.

#### Handover to the owner

The PO hands a card to the owner when a person is needed: money, a key or access only the owner holds,
or a product decision that is the owner's. An architecture fork is the PO's own to decide.

```text
task handover --ref <card> --to owner (--reason <text> | --reason-file <file>) [--request-id <id>]
```

Role `po` only, on an In progress `decision` or `operation` card that carries no mark yet; any other
card, column or role is refused, as is an empty reason, and a card already handed over is refused with
`already_handed_over` and its mark. One write, in one transaction:

- **the mark**, three fields of the card's extension bag (`extensions.extra`; no column, no
  migration): `waiting_owner` (the moment, RFC 3339 UTC), `waiting_owner_reason` and `waiting_owner_by`
  (the PO actor). Only `task handover` writes them; a mark missing one of them, or with a moment that
  does not parse, reads as no mark;
- **a PO comment** `[handover:owner]` with the reason;
- **the audit record** of kind `handed_to_owner` (payload: `to`, `reason_sha256`, the card's `kind` and
  `sprint`, and the mark's moment).

In that same transaction the call writes the owner event `card_handed_to_owner` (class
`needs_owner`, subject the card; [Owner events](po.md#owner-events-and-the-bell)) under the dedup key
`card_handed_to_owner:<card>:<event id of the handover>`, so a repeat writes nothing new.

The card stays In progress. The request id makes it idempotent: a repeat answers the recorded handover
and writes nothing, and the same id with another card or reason is refused. `task show` and `task list`
carry the mark as a top-level `waiting_owner: {since, reason, by}`, and the card page shows a
`waiting for the owner` chip and the reason.

**The owner's answer.** The owner's own card comment after the current handover atomically records
its quotation, clears `waiting_owner` and settles the matching unread owner event:

```text
task comment --ref <card> --role owner --actor owner --body-file <answer-file>
```

Role `owner` admits only the actor `owner`, which the CLI never fills in from the role. Any other or
missing actor is refused with `role_forbidden` (exit status 3) before anything is written, except that a
repeat of an already committed request ID replays its record. The PO passes on what the owner said
elsewhere without writing as owner:

```text
task record-owner-answer --ref <card> --role po --handover-event <handover event_id> --body-file <quotation-file> [--message-ref <reference>] --request-id <new-id>
```

The quotation must be non-empty and name this card's current unanswered handover. `--message-ref` names
the owner's message, such as its link: one line, not empty when given (`validation`). Both channels store
`owner_answer` in the extension bag: the handover and answer audit IDs, exact quotation, original mark,
PO session and answer time. A relayed answer also stores `relayed_by`, the recording actor, and
`message_ref` when it was given. The board comment, the card page, `task show`
(`relayed_owner_answer: {relayed_by, message_ref, at}`) and the input to the built-in PO then say that
the answer was relayed, by whom and from which message. The owner's own comment and an answer stored
without `relayed_by` show none of this.

The card remains In progress. A repeated request replays its recorded
answer without satisfying a later handover. Earlier comments and another card's answer grant nothing.
A new unresolved question requires an explicit new handover and a new request ID.

The dispatcher delivers the recorded answer to the handover's PO session under
`dispatcher-po-owner-answer-<card>-<answer event_id>`, with frozen text and `input: owner_answer`.
The durable answer keeps this path active after the mark clears, so an ended initial turn cannot
accidentally Block the unfinished card. A lost submission or dispatcher record recovers the same
ID and text. Existing released owner-comment follow-ups are accepted only through their genuine
owner audit marker, current handover order and exact quotation digest. The view never settles them.
A refused/set-aside delivery retains its real PO return failure; failed execution escalates, while
intentional owner interruption is distinct. A completed follow-up turn without `task complete` or a
new unanswered handover immediately returns the unfinished card to the observer through Blocked,
with its recorded answer still settled. Initial and answer follow-ups use one current-episode outcome
rule: closed/superseded cards and new handovers win over turn outcomes; failed execution escalates
immediately, and queued/running or not-yet-submitted work escalates at 30 minutes from the durable
claim or answer time. Retries preserve that clock and submission ID. An unavailable PO read is degraded
evidence. A follow-up stopped by the owner waits without escalation. Any other interruption of the
follow-up triggers one immediate escalation for the answer episode. An interrupted initial turn goes
to Blocked. Another owner turn requires another explicit handover.

Recording an answer, relayed or the owner's own, applies no standing grant. The PO may quote/reference
an already recorded standing decision as its basis. New sprint authority goes through
`sprint record-owner-decisions`
with stable decision IDs, so grants are not spent twice.

The dashboard's card comment form answers too: on a card carrying the mark it posts with role and actor
`owner` (the web front is behind the owner's password), so the dispatcher forwards it like a CLI owner
comment; on any other card it posts as `po`.

**How the owner is identified.** Each path rests on a different fact:

- the web page: the owner's front password;
- `task comment --role owner --actor owner`: the actor name the host account states;
- `task record-owner-answer`: the quotation and the message reference, under the name of the actor that
  recorded them.

Every process under the host account can state any actor name, so the CLI form is a rule for honest
agents and not an authentication.

**The sprint reads `waiting`.** While the sprint's current card is an In progress `decision` or
`operation` card, `sprint status` (`work.waiting`) and the dashboard's sprint row read `state:
waiting`, with `card` pointing at it and the reason `<card> (<kind>) is handed to the owner: <reason>`
when it carries the mark, or `<card> (<kind>) is with the PO` otherwise. The Pipeline listing decides
it, before the dispatcher's record, since no head runs such a card; every other answer of the section
carries `card` as well (the sprint's current card, or null).
Every card of the sprint that waits on the PO, the owner or a run, current or not, is listed in
`work.waiting_on` ([What a sprint is doing](pipeline-reads.md#what-a-sprint-is-doing)).

### Wait cards

A `wait` card waits for one external or board fact with no head and delivers its
outcome to the return addresses its creator named, exactly once. The dispatcher advances it once per
tick; there is no watcher process, background job or queue, and everything the wait knows is on the
card, so a restarted dispatcher (or PO service) continues where the last one stopped. It is a
no-candidate kind: no workspace, branch, pull request, CI, reviewer or broad check.

**Create.** The PO, or the observer for its own sprint (`--sprint` required for the observer), runs
`task create --type wait` with exactly one target, a deadline and at least one return address (none,
for the PO inside a PO turn). The dispatcher is the one other creator, of one wait only: the wait of a
code card's [e2e run](e2e.md#the-e2e-stage), returning to `card:<that card>`. No other role
may name a `card:<ref>` address (`validation`); every other role
still cannot create a wait card:

| Flag | Meaning |
| --- | --- |
| `--wait-run <owner/repo> --wait-run-id <id>` or `--wait-run <run URL>` | a GitHub Actions run concluding (`https://github.com/<owner>/<repo>/actions/runs/<id>`) |
| `--wait-card <ref> --wait-states <state>[,<state>]` | another card reaching one of the named states |
| `--wait-until <UTC>` | a point in time, ISO-8601 with its zone; not after the deadline |
| `--wait-deadline <UTC>\|<duration>` | required: an absolute time with its zone, or a duration from creation (`90m`, `2h`, `1d12h`); it must lie in the future |
| `--wait-return <address>` | required (inside a PO turn, optional: see below), repeatable: `observer` (a card with `--sprint` only), `po-session:<id>` (a session the PO store holds and that is open), `dependents` |
| `--wait-transient-window <duration>` | how long consecutive transient source errors may last before `source_unreachable`; default `30m` |

The form, as the PO instructions quote it:

```text
python3 -P -m ummanu task create --role po --project <project> --type wait --title <title> --wait-run <run URL>|--wait-card <ref> --wait-states <state>[,<state>]|--wait-until <UTC> --wait-deadline <UTC>|<duration> [--wait-return observer|po-session:<id>|dependents]... [--wait-transient-window <duration>] [--sprint <sprint>]
```

`--wait-return` is required everywhere except inside a PO turn with `--role po`: there, a wait with no
`--wait-return` returns to the session of that turn (`po-session:<its origin session>`, which is not
looked up in the PO store: it is the session creating the card). The create's request identity keeps
the flags as given, so no address is recorded there. A wait card delivers only through its return
addresses: its origin never gets a second delivery ([PO delegation](po.md#po-delegation)).

A wait created without `--description` or `--body-file` gets one written from its spec: the target,
the sprint and DoD item it belongs to, the deadline and what happens at it, and the return
addresses. An explicit description is kept as given, and the request identity binds the caller's
description, not the generated one.

A missing or malformed target, two targets, a missing deadline or one already past, an unknown or
closed PO session and `observer` without a sprint are refused as `validation` (a PO store that cannot
answer the session question as `po_store_unavailable`) with nothing written. As for decision and
operation cards, a wait card refuses `--head`, `--review-head`, `--review required`, `--live-impact`,
`--seed-ref` and `--base-branch`; its review is `skipped`, a sprint's executor pins do not apply, and
every other kind refuses the `--wait-*` flags. It touches no repository, so no project reservation
admits or refuses it, at create or at claim, and it takes no claim capacity. The create's request id
binds the flags as given (`wait_request`), so a retry is a replay whatever the clock says.

The spec is one typed field of the card's extension bag, `extensions.extra.wait` (JSON text: target,
deadline, return addresses, `created_at`, `transient_window_seconds`), written once at create. Two more
fields sit beside it: `wait_state`, written only by the dispatcher, and `wait_cancel`, written only by
`task cancel`. No column; migration `0020_wait_card_kind` admits the kind in `task_type`'s CHECK.

**Run.** Claiming a Ready wait card creates no workspace, launches no head and runs no broad check or
Git preflight; the card moves to In progress, and every tick after that observes the target once. The
dispatcher keeps no record for it. A GitHub run is only read, `GET repos/<repo>/actions/runs/<id>`
through the gate's `gh api` (the CI gate's one read per tick); the wait never starts, reruns or
dispatches a workflow, recovery included. `wait_state` holds when the wait started (`since`), the last
observation and when it was first seen, the last error with the start of its run of consecutive
failures (`error_since`), the frozen result, and one delivery record per address. It is rewritten only
when one of those changes.

**Result.** The first terminal fact observed is frozen into `wait_state.result`, with its key (a digest
of the outcome and the fact), before anything is delivered, and it is never overwritten:

- `target_reached`: the run completed, whatever its conclusion; a run concluding `failure` is still
  `target_reached`, and the result carries the conclusion, `html_url` and timestamps. For a card, the
  first of the target states it entered since the wait was created, by the card's audit, also when it has
  left that state again, else the target state it stands in; for a time, the time;
- `cancelled`: the card carries a cancel (below);
- `source_unreachable`: GitHub answered 404, 410, or 403 that is not a rate limit (no access); or the
  named card does not exist. Transient errors (no answer, 5xx, 429, a 403 rate limit, a card read that
  failed) do not end the wait: each is recorded as the last error and retried next tick, and once
  consecutive errors have lasted the transient window, the wait ends `source_unreachable`;
- `deadline_passed`: the deadline passed with no result.

The deadline is the cutoff, enforced in one place, the function that freezes a result
(`_settle` in `dispatch/wait_cards.py`); every observation (the cancel, the run, the card, the time,
a definitive answer and an expired transient window) reaches it as a candidate. Before the deadline the
first candidate is frozen as it is. At or past the deadline the only outcome frozen is
`deadline_passed`, with one exception: a `target_reached` whose own source time puts it at or before
the deadline. That time is the completed run's `updated_at` (a completed run is not updated again
unless it is rerun, which makes it not completed), the `occurred_at` of the card's first audited
transition into a target state since the wait was created (its latest one into the state it stands in,
when there is none), or the target time itself. A cancel, a 404/410/403 or a transient
window that ran out, observed after the deadline, is `deadline_passed`, never its own outcome; so is a
run that completed after the deadline however long the dispatcher was away. The result then records
what was seen after the deadline (`seen_after_deadline`).

**Delivery.** Every delivery is keyed by (card, address, frozen result key) and recorded in
`wait_state.deliveries` only after the receiving side accepted it. A crash in between repeats it under
the same key, and the receiving side makes the repeat a no-op:

- `po-session:<id>`: one input to that session through `PoService.submit`, `source: dispatcher`, request
  id `dispatcher-wait-po-<card>-po-session-<id>-<key>`, carrying the card ref, the target, the outcome,
  the result and the evidence link, with the facts `{card_ref, kind: wait, touches_production: null,
  sprint_ref, input: wait_outcome}` (a wait may belong to no sprint, and it gets no rights section). A
  service that does not answer, or refuses, postpones the delivery to the next tick
  (`wait-delivery-postponed`, degraded); it is never lost or duplicated, and the only delivery status is
  `accepted`. A session that is **closed or missing** never swallows the result: the dispatcher opens one
  successor and delivers there, under the same delivery request id (a submit to a closed session
  reserves nothing). The sprint's own session (the wait card is in a sprint whose recorded, open
  `po_session` is the one addressed) is succeeded through `sprint_session`, which opens the successor,
  seeds it and records it on the sprint. Any other session is succeeded through `create_session` with
  the closed session's CLI, model and effort; a model no longer offered (`po.models`) gives way to the
  first one offered for that CLI, or to the new-session form's defaults when the CLI offers none, an
  effort no longer offered gives way to the first one offered for that CLI, and a missing session
  takes the new-session form's defaults, the rule
  `sprint_session` applies (`po.models.successor_choice`). The route is written to
  `wait_state.successors` before the call and the successor's id right after it, and the call's request
  id is `dispatcher-wait-po-successor-<card>-<closed session>-<key>`, so a repeat after a crash takes the
  same route and opens no second successor. A successor that is itself closed before it takes the
  input gets its own successor the same way. With `po.executor: external` no successor is opened and the
  delivery stays postponed ([The external executor](#the-external-executor)). The delivery record names the
  session that took the result (`session`), and the completion comment says `taken by PO session <id>`;
- `dependents`: every card whose `blocked_by` names the wait card gets one dispatcher comment
  `[wait:<outcome>] <wait card>` with the result (request id `dispatcher-wait-dependent-comment-<wait
  card>-<card>-<key>`). On `target_reached` that is all: the card becomes claimable. On any other
  outcome a Ready dependent is also moved to Blocked with the outcome as its reason. Until the wait
  delivers, the claim pass leaves a Ready card whose `blocked_by` names a Ready or In progress wait card
  in Ready (`blocked by pending wait <ref>`). Blockers of any other kind behave as before: the claim's
  own predecessor rule;
- `card:<ref>` (the dispatcher's e2e wait only): one dispatcher comment `[wait:<outcome>] <wait card>`
  on that card (request id `dispatcher-wait-card-comment-<wait card>-card-<ref>-<key>`). The card's own
  e2e stage reads the frozen result off the wait card and acts on it; the comment is what the card's
  history shows. A card that no longer exists takes nothing and the delivery is given up; any other
  board error postpones it. `dependents` would not reach that card: it is in CI, Review, Validate or Assessment,
  not Ready, and names no `blocked_by`;
- `observer`: the wait card's terminal move, last, after every other address: Done for
  `target_reached` and `cancelled`, Blocked for every other outcome, with the result as the move's comment
  (`[wait:<outcome>]`, the target, result, evidence and each address's delivery). The observer's wake on
  a sprint card's Done or Blocked is the delivery. No outcome leaves the card In progress with nothing
  happening, and only `target_reached` and `cancelled` reach Done.

The dispatcher takes two edges for these cards, and `task move` refuses them anywhere else: In progress →
Done for a wait card whose frozen result is `target_reached` or `cancelled`, and Ready → Blocked for a card
whose `blocked_by` names a wait card, or for its own hotfix card of a red [after-merge
run](e2e.md#after-merge) that no sprint or origin owns. The wait card's and the dependent's moves, like a
wait card's Blocked, carry `wait_outcome` in their transition data (the hotfix's does not): the outcome of a
wait, not a pipeline restart, so the sprint budget does not charge them, and they do not close the sprint or
the project to claims for the tick.

**Cancel.** `task cancel` (see `cancel` under the task commands) of a wait card that still waits, in
Ready or In progress with no frozen result, records the cancel instead of archiving the card: the
`wait_cancel` field (when, who, the role, the reason) and a `[wait:cancel]` comment, in the transaction
of one `wait_cancelled` audit record; idempotent under the request id. The card does not move there: the
dispatcher's next tick freezes `cancelled`, delivers it to every return address like any other outcome
and closes the card Done. A second cancel is `already_cancelled`, a cancel of a wait with a frozen
result `already_settled` (that result stands); both name the deliveries still pending.

**`task show`.** A wait card carries one block, `wait`, in `task show` and `task list`: `state`, the
`target` (with `link` for a run), `waiting_since`, `deadline`, `return_to`, `last_observation` (`at`,
`text`), `last_error` (`at`, `since`, `text`), the `result`, `delivery` (`pending`/`complete`), per-address
`deliveries`, `po_sessions` (per PO address: the `addressed` session and the one that took the result,
`received_by`, which is a successor when the addressed one was closed or missing, or `null` until
taken) and `cancel`. `state` is `waiting` (nothing frozen), `result_ready` (`target_reached`
frozen, delivery not complete), `delivered` (every address accepted), or the outcome itself:
`cancelled`, `deadline_passed`, `source_unreachable`.

Moving a wait card back to Ready by hand gives it a new claim. The terminal move uses the attempt ID
of that claim, even when a later tick finishes the move. The frozen result and delivery records stay
on the card, so no recipient gets a second copy. To start a fresh wait, create a new card.

### Cards outside a sprint

The PO may create a card of kind `code`, `research` or `infra` with no `--sprint`, in Ready, on
any project, including one an open sprint reserves, and may move and edit it without
`--sprint-override` (see [The sprint guard](sprints.md#the-sprint-guard)). Other roles keep their rules: the
observer creates only cards of its own sprint, the steward creates its report card In progress, and
worker, reviewer, retro and steward otherwise create only proposals.

Whether such a card runs is decided once, at admission, before the claim. The dispatcher asks the same
reserved-project index the write guard reads (seeded from the sprints board when it was never written,
each sprint it names re-read live):

- a card linked to a sprint is that sprint's work and is not asked about;
- `research` and `infra` are admitted on any project, reserved or not;
- `code` on a project no open sprint reserves is admitted;
- `code` on a project an open sprint reserves is refused. It is blocked through the pre-claim refusal
  of [Bring-up outcomes](dispatcher.md#bring-up-outcomes), like `contract-preflight-blocked`: no workspace, head or
  round exists, the transition carries action token `sprint-reservation-blocked` (class
  `infrastructure`, so no budget is charged), and the tick outcome has step `sprint-reservation-refused`
  and a `sprint_reservation` object (`refusal`, `project`, `sprints`, `detail`). The Blocked reason
  shown by `task show` names `refusal=sprint_reserved`, the project and the reserving sprint, and says
  the card may run inside that sprint or after it closes. The refusal is not retried; a card the PO
  moves back to Ready is asked again under a fresh attempt, and after the sprint closes it is admitted;
- `code` whose project's reservations cannot be verified (the index cannot be seeded or a sprint it
  names cannot be read) is refused as the claim-skip `sprint-reservation-unverifiable`, refusal
  `sprint_reservation_unverifiable`. Nothing is written: the Blocked move would meet the same unverifiable
  index at the write guard. The card stays in Ready and is asked again on the next tick. An unverifiable
  index never refuses `research` or `infra`.

A card already in progress when a sprint opens is not moved or blocked by this rule.

## Products and issues

`ummanu product` and `ummanu issue` use typed records in the existing Pipeline backend, so
board export, checkpoint and restore carry their metadata and comments.

```bash
python3 -P -m ummanu product create --role po --id ummanu --project ummanu --title Ummanu
python3 -P -m ummanu product edit --role po --id ummanu --add-project PROJECT --remove-project PROJECT --reason REASON
python3 -P -m ummanu product edit --role po --id ummanu --title TITLE --description-file DESCRIPTION.md --reason REASON
python3 -P -m ummanu product archive --role po --id ummanu --reason REASON
python3 -P -m ummanu issue create --role po --product ummanu --kind feature --priority P2 --title TITLE --github-issue OWNER/REPO#N
python3 -P -m ummanu issue create --role observer --kind improvement --priority P3 --title TITLE
python3 -P -m ummanu issue list --product ummanu
python3 -P -m ummanu issue list --product ummanu --closed
python3 -P -m ummanu issue list --product ummanu --all
python3 -P -m ummanu issue show --ref issue:123
python3 -P -m ummanu issue update-priority --role po --ref issue:123 --priority P1 --reason REASON
python3 -P -m ummanu issue append --role po --ref issue:123 --reason REASON --body-file BLOCK.md
python3 -P -m ummanu issue edit --role po --actor ACTOR --ref issue:123 --reason REASON --body-file DESCRIPTION.md
python3 -P -m ummanu issue edit --role po --ref issue:123 --reason REASON --title TITLE --kind bug
python3 -P -m ummanu issue edit --role po --ref issue:123 --reason REASON --github-issue OWNER/REPO#N
python3 -P -m ummanu issue edit --role po --ref issue:123 --reason REASON --clear-github-issue
python3 -P -m ummanu issue close --role po --ref issue:123 --reason resolved
python3 -P -m ummanu issue reopen --role po --ref issue:123 --reason REASON
```

Who writes what:

| Verb | `po` | `observer` |
| --- | --- | --- |
| `product create`, `product edit`, `product archive` | yes | not offered |
| `issue create` | yes, any product (`--product` required) | yes, under the [identity guard](sprints.md#the-sprint-guard), for its sprint's product |
| `issue update-priority`, `issue append`, `issue edit` | yes | not offered |
| `issue close` | yes | not offered (an observer's `sprint close` closes its sprint's declared issues on its verdicts, in its name) |
| `issue reopen` | yes | not offered |
| `task move` of a Product or Issue | `transition_forbidden` | `role_forbidden` |
| `task edit` of a Product or Issue | `edit_forbidden` | `role_forbidden` |
| `task cancel` of a Product or Issue | `transition_forbidden` | `role_forbidden` |
| `task supersede` of a Product or Issue | `transition_forbidden`, as the successor `validation` | `role_forbidden` |

An observer's `issue create` needs a head bound to a sprint: an unbound head is refused as
`observer_identity_unbound`, audited as `sprint_guard_denied`, and nothing is written. The issue takes
the product of that sprint (`--product` may be left out; another product is `validation`), and its
`entity.created` event carries `actor: {role: observer, id: <actor>}` and the sprint ref in
`related_refs` beside the product. Every write records the role and actor it was made with.

`--actor` defaults to `$BOARD_ACTOR` and never to the role. Every role head's environment names it:
`role_env` exports `BOARD_ACTOR` for each board role (the observer, steward and retro heads are their
role, a worker or reviewer head the profile the dispatcher launched), and a PO service turn writes as
`po`. A Product or Issue write with neither `--actor` nor `BOARD_ACTOR` is refused as `actor_required`,
exit 2, before anything is read.

A Product id is stable and unique; its non-empty project set may contain only ids registered under
the instance `projects/` directory. `product edit` adds and removes projects of that set (each option
repeatable, an added one must be registered, the set never becomes empty) with a non-empty reason, as
one `entity.updated` audit event; a repeat of the request id replays, the same request id with another
change is `validation`, and a change that leaves the set as it is writes nothing. An archived Product
refuses it as `validation` naming "product is closed", before any write. `product edit --title` and
`--description` (or `--description-file`) rename the Product and replace its description under the
same one `entity.updated` event, alone or together with a project change; an empty title is
`validation`. `product archive` moves an active Product along the declared active -> archived edge:
PO-only, a non-empty literal reason, a `[product:archived]` board comment and one `product.archived`
audit event. Nothing is deleted: the archived Product keeps its title, description, projects and
history, `product list` shows it with `closed: true`, and it takes no new or reopened issue, no sprint
and no edit. A Product
with an open issue, or with an open or stopped sprint, is refused as `validation` before any write, so
its issues are closed or moved to another Product first; archiving an archived Product is `closed`,
and a repeat of the request id replays. Every new issue requires its Product, one kind (`bug`, `feature`,
`question`, `improvement`) and one priority (`P0`–`P3`). A priority change requires a non-empty
reason, adds an `[issue:priority]` board comment and a durable audit event. Only the PO closes an
issue with `issue close`, with exactly one of `resolved`, `invalid`, `duplicate` or `wont_do`; closure
archives the backend record and keeps comments and audit available through `issue show --ref` and
checkpoint recovery. `issue reopen` returns a closed issue to open along the declared closed -> open
edge: PO-only, a non-empty literal reason, an `[issue:reopened]` board comment and one `issue.reopened`
audit event; the close reason is cleared, and the issue is listed by `issue list` again. Reopening an
open issue is `validation` and writes nothing; a repeat of the request id replays. `sprint close` closes an issue through this same lifecycle when its decisions file gives
one of those verdicts; it never closes an issue merely because a sprint that declared it ended, and
never records somebody else's close as its own verdict. `issue list` lists open issues,
`issue list --closed` lists only closed issues, and `issue list --all` lists both. `--closed` and
`--all` are mutually exclusive; `--product` filters every mode. The internal store
`list_issues(include_closed=True)` remains inclusive.

`issue append` adds to an issue description: the
`--body-file` block goes after the unchanged current text, under a `---` rule and an
`[issue:appended <UTC time> by <actor>]` line. PO-only, non-empty reason and block; a closed issue
refuses it. It writes one `entity.updated` event carrying `data.append` with `body_sha256` (the block
as given), `description_sha256_was` and `description_sha256`. A repeat of the same `--request-id` with
the same ref, reason and block (matched by `body_sha256`) is answered without a second block or event;
the same id with anything else is `validation`.

An Issue may carry the GitHub issue it mirrors: `issue create --github-issue owner/repo#N` (PO or
observer) stores it, and `issue show` and `issue list` print it as `"github_issue": {"repository":
"owner/repo", "number": N}`, or `"github_issue": null` without one. The repository is exactly
`owner/repo` of `[A-Za-z0-9_.-]` and `N` a positive integer; any other form is `validation`, exit 2,
and nothing is written. The `entity.created` event carries the link.

`issue edit --ref issue:123 --role po --actor ACTOR --reason "correct the description"
(--description "full text" | --body-file DESCRIPTION.md | [--title TITLE] [--kind KIND]
[--github-issue owner/repo#N | --clear-github-issue])` edits an
open issue in one of two forms, never both in one request: it replaces exactly the description,
including an explicitly empty one, or it replaces any of the title, the kind (`bug`, `feature`,
`question`, `improvement`) and the GitHub issue, which `--clear-github-issue` removes. It accepts the ordinary instance, data-dir and request-id options, and a
non-empty literal reason is required. Only the PO may edit; every field the request does not name,
closure, comments and prior audit stay intact. The native Replace mutation writes one
`entity.updated` event: a description edit carries `data.edit` with the exact before/after SHA-256
description digests, a field edit carries `data.fields` naming the fields it changed (`github_issue`, `issue_kind`,
`title`), one naming `github_issue` also `data.github_issue`, the link after the edit or `null` once
cleared, and a value equal to the current one writes nothing. Same request/payload replays once and
returns current readback, without overwriting later edits; changed payload or a request id of
another operation is refused. Missing files, an empty title, an unknown kind, invalid input, closed
issues and role refusals write no effect/event. The edit and canonical event commit or roll back in
the existing native SQL transaction. Append's `data.append` evidence and replay/recovery contract
remain supported.

Products and Issues never enter the execution columns: `move` and `claim` reject one before any write.
Work on an issue is a separate card the PO creates in Ready.

Every Product and Issue row is created in its product's lane: the active swimlane named exactly after
the product id, created on demand. An Issue uses `issue_product`, a Product its own id. Board lane
order, first lane, `Default swimlane` and the product's project bindings take no part. Execution cards
stay in their project's lane.

The lane is derived from the product, so no row can be placed otherwise. The repair command of the
earlier board store remains and finds nothing to move:

```bash
python3 -P -m ummanu product reconcile-lanes
python3 -P -m ummanu product reconcile-lanes --apply
```

Both forms report the records, their products and the totals; `moves` is empty and `--apply` moves nothing.

Every Product and Issue write is one PostgreSQL transaction: its claim, effect and event commit together
or roll back together, so a failed write leaves nothing to repair. A store failure is `backend_error`, or
`backend_unavailable` when the store cannot be reached; a refusal keeps its own code (`validation`, `closed`).

A transaction document an earlier release left in the journal stays under its request id. Repair:

```bash
python3 -P -m ummanu product transaction list
python3 -P -m ummanu product transaction retry --request-id REQUEST_ID
python3 -P -m ummanu product transaction discard --request-id REQUEST_ID
python3 -P -m ummanu product transaction adopt --path FILE
```

`list` includes typed Product/Issue pending events (read-only: request id, event kind, subject ref) and
released transaction documents. `retry` finishes the staged operation where it stopped and commits its one
audit event; an already committed request is answered with its record. `discard` drops a released
transaction only after reading the board: a create whose row exists, or a priority/close change whose board
comment exists, is refused as `live_write` and must be retried. A typed pending event is never discarded
(`live_write`; repaired by retry). `adopt` files a released transaction document from outside the journal
back under its request id. Released Product and Issue documents share one journal; no current write adds to
it. Runbook: [Operations](../OPERATIONS.md#a-checkpoint-blocked-by-a-productissue-transaction).

## Card protocol address

A Card row's integer protocol address is its database-backed `board_key`, not the numeric
suffix of its public reference. Public refs and `(project_id, task_number)` stay stable and
project-local. Card keys occupy `[1,2000000000)`; Sprint, Product and Issue dispatch keep the disjoint
ranges above it. Reference updates preserve the Card key.
