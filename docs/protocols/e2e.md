# E2E protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## The e2e stage

A project may declare one end-to-end check: a GitHub Actions workflow the dispatcher dispatches on a
`code` card's candidate and waits for through a [wait card](tasks.md#wait-cards). The stage
is `dispatch/e2e_stage.py`; the declaration and the GitHub calls are `dispatch/e2e.py`.

**Declaration.** In the adapter, beside the gate:

```yaml
validation:
  ci: github              # required: only the github gate publishes the candidate branch
  e2e:
    workflow: e2e.yml     # the workflow file name, or its numeric id
    inputs: {suite: mega} # optional static workflow_dispatch inputs (string, number or boolean)
    deadline: 6h          # optional duration, default 6h: the wait card's deadline
    candidate_input: sha  # optional: the input that receives the candidate SHA
    dispatch_id_input: sid # optional: the input that receives the dispatch id (see below)
    placement: before_merge # optional: before_merge (default) or after_merge (see [After merge](#after-merge))
```

It is read with the adapter (`InstanceCatalog.adapter`), and a malformed one fails that read with
`AdapterE2eDeclarationError`, a typed adapter error naming the adapter and the problem: an unknown key,
no or a bad `workflow`, `inputs` that is not a mapping of input names to scalars, a bad `deadline`, a bad
`candidate_input` or `dispatch_id_input`, a static input or `candidate_input` sharing the
`dispatch_id_input` name, a `placement` other than `before_merge` or `after_merge`, or `ci` other than
`github`. The card's gate
then fails with that reason, and nothing is skipped silently. The adapter schema says the same. A
project with no `e2e` key behaves exactly as before.

The workflow needs no input of the dispatcher's: it is dispatched with exactly its declared `inputs`,
plus `candidate_input` when declared, plus `dispatch_id_input` when declared (GitHub refuses an input the
workflow does not declare, HTTP 422).

**Placement.** For a `code` card of a project declaring the default `placement: before_merge`, the stage
runs in `park_green_verdict`: after a
green review verdict, or right after green CI when the card's review is `skipped`, and before the park in
Assessment or the no-observer release. A red review never reaches the stage, so rework rounds spend
no runs. The release audit (`release_parked`) runs the same stage: a card parked without a green run
(a red review released by the observer) dispatches it there, waits, and merges only after it is green.

**One SHA, from the gate.** The stage never reads HEAD itself. Each tick it first deals with a run
still underway or a result not yet acted on, without reading the gate. Then it reads the merge gate,
without accepting it (`read_merge_gate`, `read_release_gate`); that read may refresh-merge a newer base
(`_recover_base`). The SHA the green receipt validated (`validated_sha`) is the one the stage
dispatches on, records, identifies against and judges. The caller accepts that same gate result once,
after the stage is green, and attests it on the card. So a review-required card parks in Assessment
with the e2e result on it, and a red e2e never parks.

The stage proceeds only on a SHA with a green run of its own, or one reconciled to a green run:
- the validated SHA has a green run: proceed;
- otherwise, the newest green run's SHA reconciles to it through `reconcile_reviewed_base_move`: proceed.
  This is the reconciliation the [post-review outcomes](delivery.md#dispatcher-owned-exact-sha-gate-receipt)
  read: nothing between the two SHAs but base history and clean merges, and the card's own changed
  paths byte-identical. The
  reconciliation is recorded on the green entry (`reconciled`, shown in `task show` as
  `reconciled_to`) and in the attestation of the park or the release audit
  (`E2E/base reconciliation: ...`);
- otherwise, on the refusal `git_error:<step>`: nothing is dispatched and no run is charged; the tick
  outcome (`e2e-reconciliation-retry`) names the step and the stage asks again on the next tick;
- otherwise, on any other refusal, the green run does not authorize this SHA: the stage runs again
  for it, which counts against the e2e run budget ([below](#the-e2e-run-budget)).

A base-only move does not invalidate an e2e result for the card's own change, as it does not invalidate
a review; CI still gates the new SHA. This avoids re-paying a long run for every base move on an active
main.

**Dispatch identity.** The card's `e2e` field (`extensions.extra.e2e`, JSON, written only by the
dispatcher through `TaskWriter.record_e2e_state`; no column, no migration) is the stage's record: one
entry per dispatch. The entry is written as an intent (card, SHA, dispatch id
`<card>-e2e-<n>-<random>`, repository, branch, workflow, deadline) before `POST
repos/<repo>/actions/workflows/<workflow>/dispatches` on `pipeline/<card>` with `return_run_details:
true`. The run is identified by GitHub's own answer: the 200 response carries `workflow_run_id` (GitHub
changelog 2026-02-19, "Workflow dispatch API now returns run IDs"). The parameter is sent explicitly
through `gh api`, so it does not depend on the host's `gh` version. The run id is recorded right after
the call, and the run's `head_sha` (`GET repos/<repo>/actions/runs/<id>`) is checked against the
candidate.

An entry is continued and never dispatched again.

**Recovery.** Recovery runs only when GitHub's answer naming the run was lost: the dispatcher died after
the POST and before recording it, the POST got no answer or was rate limited, or the answer carried no
details. The run is looked up among the workflow's runs by all of:
- `event == workflow_dispatch`;
- branch `pipeline/<card>`;
- `head_sha ==` the candidate;
- `created_at` no earlier than the intent less a 120-second clock margin (GitHub's clock against the
  dispatcher's).

The lookup waits until that window has settled: until the intent + the margin + a settle period of 3
minutes (`UMMANU_E2E_RECOVERY_SETTLE_SECONDS`). Before then even a single visible match is not
attached. After it:
- exactly one match is attached as `recovered`: the entry records `identified_by: recovery` and the
  rule it matched, and a dispatcher comment says the run was identified by recovery, not by GitHub's
  answer (so does the green comment);
- two or more matches are ambiguous and never guessed: the card is Blocked with every candidate listed;
- no match within 15 minutes of the intent (`UMMANU_E2E_IDENTIFY_SECONDS`) Blocks the card.

With `dispatch_id_input` declared, the dispatch id is sent in that input, and recovery requires it in
the run's title as well. That is exact for a workflow that puts the input in its `run-name`, and a run
without it is never attached.

The residual case is a POST that GitHub never executed, together with a foreign dispatch of the same
workflow on `pipeline/<card>` at the same SHA inside the window. Recovery would then attach the foreign
run. The branch is the dispatcher's own and a foreign dispatch on it is unsupported; an adapter that
needs exactness declares `dispatch_id_input`.

A run whose SHA could not be read within the same 15 minutes, a run on another SHA, and a dispatch
GitHub refused (no workflow, no `workflow_dispatch` trigger, an input the workflow does not take, no
access) Block the card with the reason, not rework.

**Wait.** Once the run is identified, the dispatcher creates a `wait` card for it: target the run,
the adapter's deadline, the code card's sprint (none if it has none), return address
`card:<code card>`, request id `dispatcher-e2e-wait-<dispatch id>`, so a repeat after a crash is the
same card. The entry records its ref. The wait card is on the board and in the code card's `task show`.
No other poller exists: the wait card reads the run, and the stage reads only the wait's frozen result,
copying it into the entry. A store that does not take the wait card (`backend_unavailable`,
`backend_error`, `po_store_unavailable`, `audit_pending`) leaves the run open, and the next tick creates
the card under the same request id, until the adapter's deadline, counted from the dispatch, has passed;
any other refusal closes the run and Blocks the card. A store that does not take the decision card of a
spent budget is asked again on the next tick too.

**Outcomes.**

- conclusion `success`: a `## E2E — green` dispatcher comment (run, SHA, dispatch id, wait card, runs
  dispatched and the budget they were charged to), and the card proceeds: Assessment for a card that parks, the release otherwise;
- conclusion `failure`: rework, as a red gate (`gate_red_to_worker`, phase `e2e-gate`, so the red CI
  is charged as one): the worker's TASK.md carries, under "Mechanical gate failure to address", the
  run URL, the conclusion, each failed job with its failed steps, and the gate's bounded
  `gh run view --log-failed` fragment of the first failed job. In the release audit, where no rework
  round is open, the same evidence Blocks the card instead (`blocked_reason: gate`);
- a conclusion `failure` whose every failed job the gate's log classification reads as `infrastructure`
  (at most 10 jobs are read; an unreadable log or job list counts as the candidate's): Blocked with the
  same evidence, `blocked_reason: infrastructure`, in the release audit too. No worker round is opened or
  charged;
- any other conclusion (`cancelled`, `timed_out`, `action_required`, ...) and every other wait outcome
  (`deadline_passed`, `source_unreachable`, `cancelled`): Blocked with the outcome, the run link and
  the wait card, `blocked_reason: infrastructure`. No worker round is opened or charged.

Every Blocked the stage causes records its request id (`dispatcher-e2e-blocked-<dispatch id>`) and
reason on the entry before the move, so a repeat moves once. Every result is marked `acted` on the
entry when the stage acts on it, so a later round never acts on it again. Once a Blocked move is
committed, the run's pass is over: a card brought back on the same SHA (unblocked, re-claimed and
reported again) may dispatch a new run. A `success` stands for its SHA (and for a SHA reconciled to it),
and so does a `failure` that sent the card to rework.

A declaration the stage cannot read Blocks the card as `gate`.

### The e2e run budget

Every e2e run pays for stands (BitLaunch machines), `mega-noop` included, so runs are budgeted
(`board/e2e_budget.py`). The budget replaces the interim per-card cap of 3 for every
card of a sprint.

**The budget.** A sprint carries `e2e_budget`, the runs it may dispatch (`sprint create --e2e-budget N`,
an integer 0 or more, default 3), and `e2e_used`, the runs it dispatched: two columns of `sprints`
(revision `0023_sprint_e2e_budget`, which gave every existing sprint, open ones included, 3 and 0). Each
charged run is one row of `sprint_e2e_charges` (dispatch id, the key; card; sprint; when). `sprint
show` and `sprint status` carry `e2e`: `budget`, `used`, `summary` (`e2e: <used> of <budget>`), `cards`
(the cards that spent runs, first charge first) and `charges` (`card`, `dispatch_id`, `at`).

**Counting.** Every run the stage dispatches counts, at any level. A run is charged when its dispatch
intent is written, before the POST: a dispatch whose outcome is unknown has been paid for, and so has
one GitHub refused. The check and the increment are one statement on the sprint row, in the transaction
that writes the intent on the card (`TaskWriter.record_e2e_intent`): `UPDATE sprints SET e2e_used =
e2e_used + 1 WHERE ref = <sprint> AND e2e_used < e2e_budget ...`, then the charge row. Two cards of one
sprint can never together exceed the budget: PostgreSQL serializes the two UPDATEs, and the second finds
nothing left. An intent that is not charged is not written, and nothing is dispatched. A recovered run
(after a crash between the intent and the POST, or a lost answer) continues its entry and writes no
second intent, so it is never charged twice; a dispatch id is charged at most once.

A card outside every sprint keeps its own cap of 3 runs across its SHAs (`run_cap`), plus every raise
recorded on it. Its runs are counted the same way: every entry whose intent was persisted counts,
whatever GitHub answered, a refused dispatch included (`E2eState.dispatched`, which `task show` shows as
`runs_dispatched`).

**Budget spent, a card of a sprint.** The stage does not start and nothing is dispatched. The dispatcher
cuts one `decision` card on the sprint, in the waiting card's project, under request id
`dispatcher-e2e-budget-<sprint>-<budget>`: one card per (sprint, budget generation), the generation
being the budget the runs were spent against. Its body carries the card waiting for e2e and its SHA,
every run spent (card, SHA, run link, state and result summary, when), the question ("raise the e2e
budget of <sprint> by N runs, or no?") and the supported grant commands. It is executed like
every decision card ([Decision and operation cards](tasks.md#decision-and-operation-cards)): the sprint's PO
session resolves it under effective standing authority, declining further runs when appropriate.
Only a new uncovered owner decision requires explicit `task handover --to owner`. The question
itself grants no money; released exact owner-comment answer lines below remain compatible.

The waiting card is not Blocked. It stays in its column (CI or Review, or Assessment in the release audit)
and its entry records `budget_wait` (`decision`, `generation`, `scope`, `since`); `task show` carries
`e2e.mark`: `e2e: budget spent, waiting on <decision>`, and the tick outcome is `e2e-budget-waiting`
with `decision` and `mark`. A card that reaches the stage while the budget is still spent joins the
same decision with one dispatcher comment on it
(`dispatcher-e2e-budget-join-<decision>-<card>-<digest of the comment>`, so a card that comes back with
another commit joins again); no second decision is cut. Each tick the stage re-checks a waiting card first, without reading the gate:

- a run is available again (the budget was raised): the mark is cleared, and the stage reads the gate
  and charges the next run as usual. When a raise was spent by other cards first, the card's next
  attempt finds the budget spent again and waits on the decision of the new generation;
- the decision is Done and the budget was not raised: the mark is cleared and the
  card is Blocked with the decision's completion text (`blocked_reason: other`, request id
  `dispatcher-e2e-budget-declined-<card>-<decision>-<start of the wait>`): the exhausted budget and completed-without-grant
  disposition prevent another run, so no worker round is charged. This does not infer an owner answer;
- otherwise it keeps waiting.

**The released owner-comment answer.** A sprint also accepts a quoted answer from the PO
conversation through [Standing owner decisions on a sprint](po.md#standing-owner-decisions-on-a-sprint),
without a card comment. The released comment adapter works as follows: the owner answers on the decision card with a comment (`task comment --role
owner --actor owner`) holding exactly one answer line, parsed in one place (`e2e_budget.owner_answer`):

```text
e2e budget: raise <N>
e2e budget: no
```

`<N>` is a positive integer. Matching is case-insensitive and ignores the whitespace around the line;
the rest of the comment is free prose. A comment with neither line, with both, or with two raise lines
answers nothing. An `e2e budget: no` comment moves nothing by itself: the PO completes the decision card.

**The released owner-comment grant adapter.** Only on the owner's recorded word, and by the owner's recorded number:

```bash
python3 -P -m ummanu sprint e2e-budget --ref <sprint> --role po --authorized-by <event id> [--add <N>]
```

`--role po` only (every other role is refused, `role_forbidden`), and `--authorized-by` the event id of
an owner-role comment on one of this sprint's e2e budget decision cards, made after that card was
handed to the owner, whose answer line is `e2e budget: raise <N>`. The raise is that N: `--add` is
optional, and when given it has to equal N. The owner's answer input the dispatcher sends the PO names
that event id. A missing, unknown or non-comment event, a comment that is not the owner's, a comment on
any other card (another sprint's decision included), one made before the handover, an `e2e budget: no`
comment, a comment with no single answer line, and an `--add` other than the owner's N are refused
(`authorization_refused`, exit status 3), and nothing is written. One owner comment raises once: the default request id is `e2e-budget-raise-<event id>`, a
repeat of it is the same raise, and another request id naming the same event is refused. The raise adds
`N` to `e2e_budget` in place, in the transaction of one `e2e_budget_raised` sprint audit record whose
payload names `add` (the owner's N), `authorized_by` (the comment's event id) and `decision`; a closed
or stopped sprint refuses it. The waiting
cards dispatch on the next tick, and the PO completes the decision card as usual.

A manually started e2e run spends the sprint's existing budget through `sprint e2e-charge`.
For a physical stand, precharge its intent before provisioning:

```bash
python3 -P -m ummanu sprint e2e-charge --ref <sprint> --role po --stand-intent memory-restore-r1 --card <card> --request-id memory-restore-r1-precharge
```

`--stand-intent` is a case-sensitive token of 1-128 ASCII letters, digits, dots, underscores or
hyphens, starting with a letter or digit. The charge uses dispatch id `stand-intent-<intent>` and one
`e2e_charged` audit event with `stand_intent`, `card`, and `dispatch_id`. Its default request id is
`e2e-charge-stand-intent-<intent>`. The receipt records paid intent only; it proves no VM allocation
or execution. The infrastructure card adds the real VM identity and execution evidence afterwards.

For a GitHub Actions workflow run, use the mutually exclusive `--run` form:

```bash
python3 -P -m ummanu sprint e2e-charge --ref <sprint> --role po --run <run URL or id> --card <card> [--request-id ID]
```

`--run` accepts a GitHub Actions run URL or its numeric id. Its dispatch id is `manual-run-<run id>`,
its audit payload is `run`, `card`, `dispatch_id`, and its default request id is `e2e-charge-<run id>`.
A numeric stand intent has a separate identity from the same numeric GitHub run.

Both forms require `--role po` and a `--card` belonging to the named open sprint. They use the
dispatcher's conditional charge without increasing grants. A repeat with the same request id
returns its audit receipt; an already charged identity with a new request id answers
`already_charged` without another charge or audit event. A stand intent stays bound to its original
sprint/card: a different binding fails with `stand_intent_conflict` (exit status 2); a conflicting
request id fails validation. A spent budget or a standing `e2e_refusal` refuses a new charge
(`e2e_budget_spent`, exit status 3) without a write; a sprint that is not open is refused (`closed`).
Sprint show and snapshot export/restore retain the dispatch identity and charge linkage.

**Budget spent, a card outside every sprint.** At its cap the stage dispatches nothing:

- a card with a PO origin ([PO delegation](po.md#po-delegation)) gets the same decision card, cut with that
  origin (the dispatcher carries the card's `po_origin` onto it; no other role but the PO records an
  origin) and no sprint, under `dispatcher-e2e-cap-<card>-<cap>`, so it goes to the card's origin line.
  The raise is `task e2e-budget --ref <card> --role po --authorized-by <event id> [--add <N>]`, authorized
  the same way, by the same answer line and to the same N, by an owner comment on that card's decision (or
  on an after-merge batch decision naming the card spent, [After merge](#after-merge)) after its handover; it is recorded on the
  card (bag field `e2e_cap`, `{raises: [{add, authorized_by, decision, at}]}`, one `e2e_cap_raised`
  audit record each) and raises that card's cap. The wait, the re-check and the decline are as above;
- a card with no origin gets the same decision card, executed in a PO session of its own
  ([Standalone pipeline PO execution](po.md#standalone-pipeline-po-execution)).

**`task show`.** A card that reached the stage carries `e2e`: `runs_dispatched`; `run_cap` (a card
outside every sprint: 3 plus its raises; null for a card of a sprint) and `budget` (the sprint whose
budget the card spends, or null); `mark` and `waiting_on` while it waits on a budget decision; and per
run `sha`, `dispatch_id`, `workflow`, `state` (`dispatching`, `identifying`, `wait_card_pending`,
`waiting`, the conclusion, the wait outcome, or `dispatch_refused`), `run`, `identified_by` (`answer` or
`recovery`, with `recovery_rule`), `reconciled_to`, `wait_card`, `dispatched_at`, `result`.

### After merge

Some e2e workflows can only run on a commit whose releases the post-merge CI of `main` published: the
Codegen mega's `stand-e2e.yml` waits for the worker and service releases of its exact SHA, and codegen
publishes them only on a push to `main`. Its candidate branch never has them. A project declares that with
`placement: after_merge` (`dispatch/e2e_after_merge.py`).

**No stage before the merge.** A card of such a project never runs the stage above: it goes through
review, Assessment and release as a card of a project with no e2e.

**Queueing.** When the [post-merge watch](sprints.md#post-merge-ci) records a card's merge commit `green`, the
card joins its project's pending set with its merge SHA (`e2e_after_merge.enqueue`); `red`, `absent` and
`timeout` queue nothing (red is handled as before). A green watch is dropped only once the card is
queued, or its project is established not to be `after_merge`: the queued card is saved first, then the
drop. While the adapter or its `validation.e2e` cannot be read (unavailable, or malformed) the watch is
kept, marked `published` so its fact is not published again, the tick reports a degraded
`e2e-after-merge-not-queued` outcome, and each pass retries the enqueue alone; no new timer bounds it. The
enqueue is idempotent per card and merge SHA (a card already pending, covered by the run in flight, or
marked on the board for that merge SHA is not queued again), so a replay after a save lost between the
two queues the card once. The
pending sets live in the dispatcher's production state (`e2e_after_merge`, one queue per project:
`pending`, the `run` in flight, `budget_waits`, `cleanup`), beside the post-merge watches; `production
observe` lists them. Each new pending mark commits against the latest native green post-merge CI fact before its queue projection; released unmarked queues use the same admission below.

**One run in flight per project, coalesced.** Each tick, after the post-merge watches, every project's
queue advances on its own (`reconcile_after_merge`); one project never waits on another. While a project
has a run in flight its pending cards wait. When it has none and the set is not empty:

- the target is the newest merge SHA in the set (by merge time, then by GitHub's ancestry: a pending
  descendant of it is taken instead); every card in the set has green
  post-merge CI, or it would not be there;
- the run covers every pending card whose merge SHA is the target or an ancestor of it (GitHub's
  compare, `ahead` or `identical`); a card off that line stays pending, and so does every card merged
  later;
- the covered cards and the SHA are recorded before the dispatch, in the intent: the run record (dispatch
  id `<carrier>-e2e-am-<n>-<random>`) lives on the newest covered card, the *carrier*, in its `e2e` field
  under `after_merge_runs`, with `covered` (`{ref, merge_sha}` each), the branch, and what paid for it;
  every covered card's mark says `covered` with that dispatch id. All of it is one write,
  `TaskWriter.record_after_merge_intent`, in the transaction that charges the run. It rereads the
  actual pending marks and supersession under sorted SQL source row locks, preserves
  existing run/charge records, and refuses stale snapshots without a charge. The production state
  names the run in flight after that write. If its projection save is lost, recovery discovers the
  carrier's committed intent without another charge or POST; an unconfirmed prior effect uses the
  ordinary PO disposition. Released queue-only runs with no intent still return their cards to pending,
  with nothing charged or dispatched.

**Exact SHA, on a branch the dispatcher owns.** `workflow_dispatch` takes a branch or a tag, not a SHA,
and `main` may have moved past the target. The dispatcher creates the branch `pipeline-e2e/<dispatch
id>` at the target (`POST repos/{repo}/git/refs`; a branch that already exists is accepted only at that
SHA) and dispatches on it. The name is unique per run, and codegen's `ci.yml` runs on a push to `main`
only, so the branch triggers nothing. `candidate_input`, when declared, receives the target SHA. The run
is identified as in the stage above (GitHub's dispatch answer, else the recovery rule on that branch, with
the settle and the ambiguity rules), and its `head_sha` must equal the target: a run on anything else is
never attached to the covered cards. The branch is recorded in the intent. Once the run's result was
acted on the dispatcher deletes it (`DELETE .../git/refs/heads/<branch>`). The branch counts as gone
only when GitHub answers the delete with success, or answers it 422 or 404 and a follow-up `GET
git/ref/heads/<branch>` answers 404: GitHub also answers 422 for a delete it refused (validation, a
protected branch, spam limiting). Any other answer, a 422 whose read still finds the branch or whose read
fails included, keeps it in the queue's `cleanup` list, asked again each pass until it is gone.

The dispatch is sent only in the tick that wrote the intent, with one exception. A branch create that
got no answer or was rate limited is recorded as `ref_state: unanswered`: nothing was dispatched, so each
pass repeats the create (`e2e-after-merge-ref-retry`) and dispatches once it succeeds, on the same intent
and charge. The retries end 75 minutes after the intent, on a refusal by GitHub, on the sprint's standing
e2e refusal, or when the adapter no longer declares that workflow; the run is then `blocked` (below).
Otherwise a dispatcher that died after the intent, the branch or the POST looks the run up and never
dispatches it again; none found within the identification window is an outcome like any other non-verdict
(below).

**Budget.** The run is charged at the intent, atomically, exactly as a run of the stage above:

- the newest covered card's sprint is open: to that sprint (`sprint_e2e_charges`, the carrier as `card`);
- otherwise: to every covered card's own cap, all charged together or none. Each covered card records the
  dispatch id in its mark's `charged`, and those count in its `runs_dispatched` against its cap
  (3 plus its raises).

`sprint show` and `sprint status` count after-merge runs with the rest (`used`), and name them:
`after_merge`, the charged runs whose dispatch id is an after-merge one, and the summary `e2e: <used> of
<budget> (<n> after merge)`. When nothing is left nothing is dispatched: no intent, no branch. The batch
of covered cards is the unit, and one decision card owns all of it:

- in an open sprint, the sprint's budget decision of the stage above is cut (or joined) with every covered
  card named under "Waiting for e2e";
- outside one, the dispatcher cuts one decision for the batch, under `dispatcher-e2e-caps-<generation>-<the
  spent cards, joined by .>` (the generation is the sum of their caps), with no sprint and the PO origin of
  the newest spent card that has one, else of the newest covered card that has one. It names every covered
  card with its cap (`cap spent, 3 of 3 runs: needs a raise` or `cap 1 of 3 runs, not spent`) and gives the
  `task e2e-budget` command for each spent card. That decision authorizes a raise of each card it names
  spent (`e2e_budget.authorized_raise`), exactly as a card's own decision does; `task e2e-budget` also
  takes a card whose sprint is closed, since such a card spends its own cap here. With no origin anywhere
  in the batch the decision is executed in a PO session of its own
  ([Standalone pipeline PO execution](po.md#standalone-pipeline-po-execution)).

Every covered card's mark says `e2e: budget spent, waiting on <decision>`, and cards queued while it is open
join it with one comment each and are marked the same. Each tick the budget is re-checked first: a raise
(the sprint's budget, or every spent card's cap) lets the next pass attempt one run over everything
pending; the decision completed without it declines every card waiting on it (a comment, mark `declined`
with the decision, out of the pending set). None is released silently.

**Waiting.** A wait card on the run ([Wait cards](tasks.md#wait-cards)), with the adapter's deadline, in the
charged sprint while it is open (else in none), returning to `card:<carrier>`, created once under
`dispatcher-e2e-wait-<dispatch id>`. Its frozen result is read each tick; there is no other poller.

**Outcomes.**

- Conclusion `success`: one comment `## E2E after merge — green` on every covered card, with the run
  link, the SHA and the list of covered cards with their merge SHAs; each mark says `green`.
- Conclusion `failure`: exactly one `code` hotfix card, cut by the dispatcher under
  `dispatcher-e2e-am-hotfix-<dispatch id>` (so a replay after a crash creates nothing new; this request id
  is the only way the dispatcher creates a code card). Its description carries the run URL, the
  conclusion, the failed jobs and steps, the bounded `--log-failed` fragment, the SHA, and every covered
  card with its merge SHA, frozen on the run before the create. It goes to, in this order:
  - the newest covered card's sprint while it is open, with a `hotfix` budget event; the sprint's
    observer wakes on its create as on a Blocked card of the sprint (`tasks.is_dispatcher_hotfix`);
  - otherwise outside every sprint with the newest covered card's PO origin, so its Done or Blocked
    returns to that session ([PO delegation](po.md#po-delegation));
  - otherwise it is created and Blocked at once, reason `after-merge e2e red, no sprint or origin owns
    it` (`blocked_reason: other`), and one PO operation per run assigns its return route.

  Every covered card gets one `## E2E after merge — red` comment naming the hotfix, and its mark says
  `red -> <hotfix card>`. The cards do not go back to the pending set: the hotfix, once merged, is covered
  by the next run.
- Conclusion `failure` classified as `infrastructure`, as in the stage above: the run is `requeued` with no
  hotfix, and one PO operation holding the evidence decides on any further paid run; the covered cards are
  marked `blocked` on it.
- Anything else: another conclusion (`cancelled`, `timed_out`, ...), a wait outcome other than
  `target_reached` (`deadline_passed`, `source_unreachable`, `cancelled`), a refused dispatch or branch,
  a run never identified, several candidates, or a run on another SHA (the run's state is `blocked`: it
  is never attached). No hotfix. One `## E2E after merge — <requeued|blocked>` comment on every covered
  card with the outcome. After a `cancelled`, `timed_out` or `skipped` conclusion, or a wait that ended
  `deadline_passed` or `cancelled`, the covered cards go back
  to the pending set; the next run covers them and is charged as usual. After anything else one PO
  operation decides on any further paid run, and the covered cards are marked `blocked` on it.

The resolution (`green`, `red`, `requeued`, `blocked`) is written on the run before any of its effects,
each effect is idempotent (comments and the hotfix under request ids derived from the dispatch id), and
the run is marked acted on only after all of them.

**`task show`.** A covered card's `e2e` block carries `placement: after_merge`, `state` (`pending`, `covered
by <run>`, `green`, `red -> <hotfix card>`, `e2e: budget spent, waiting on <decision>`, `declined`,
`blocked`), `merge_sha`, `run` (the link), `covered_by` (the dispatch id), `carrier`, `hotfix`, `decision`
and `note` (the last outcome that sent it back or blocked it, or why it was declined), and `mark` with
`waiting_on` while it waits on a budget decision or a PO operation. The carrier also lists
`after_merge_runs`: per run the dispatch id, SHA, workflow, `ref` (the branch) and `ref_state`
(`unanswered`, `created`, `deleted`), `covered`, `charged_to` (the sprint, or `cards`), `state` (the
resolution once acted on), `run`, `wait_card`, `hotfix`, `reason` and `result`.
