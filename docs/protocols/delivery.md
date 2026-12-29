# Delivery protocols

Index of all protocol files: [Protocols](../PROTOCOLS.md).

## Receipt names

The protocol names exactly two receipts:

- A **worker-local broad receipt**, owned by the worker. It attests one local broad suite's result for
  the current content. Its artifact stays in the workspace; its admitted snapshot and SHA/tree binding
  are retained in the immutable report event and reviewer packet as worker evidence.
- A **dispatcher-owned exact-SHA gate receipt**, owned by the dispatcher. It attests completed
  terminal gate checks for one exact SHA and lifecycle stage, and travels with the active card to
  review, Assessment and the release audit.

### Dispatcher-owned exact-SHA gate receipt

Every real mechanical gate result produces a receipt bound to one checkout with `validated_sha`,
`base_sha`, `gate_mode`, terminal `required_checks` (name, conclusion, URL), `completed_at` and
`command_or_check_set_digest` (local gate: the configured command's digest; GitHub: a stable
required-check-set identity, not a workflow or run digest). Both object IDs are full 40-character
SHA-1 or 64-character SHA-256; abbreviations are not evidence. A local gate captures HEAD before and
after its command and fails closed if the command moves it. The gate replaces undecodable bytes in
the command's log so they cannot mask an exit code or a timeout. Unreadable Git data raises a host
error. A green gate's evidence is exactly one of three classes (`dispatch/gate_receipt.py`):
an AttestedReceipt, which only `local` and `github` carry; PolicyReceiptless, for `none` and noop without
a receipt and only at the reviewed SHA; and InvalidAttestation for anything else, including an unknown
mode. InvalidAttestation is never a pass.

The dispatcher persists the receipt with the active card, renders it into the reviewer's task
document, replaces it with the fresh post-review receipt in the Assessment delivery, and writes the
fresh final receipt into the release audit after the mandatory exact-SHA pre-merge re-check.

After review, `release_lifecycle.review_outcome` reads the reviewed SHA, HEAD and `origin/<base>`
again before every Assessment park, release attestation and merge, and ends in one of four
outcomes; a saved earlier outcome authorises nothing, and no outcome reuses a verdict across a moved
HEAD:

- `unchanged`: HEAD is the reviewed SHA.
- `targeted_review`: HEAD carries an AttestedReceipt and the history since the reviewed SHA has no
  non-merge commit outside the base: `reconcile_reviewed_base_move` accepts the move, or refuses it
  with `paths_changed:<n>` or `merge_not_clean:<M>`. A targeted review round follows.
- `rework`: InvalidAttestation, or the refusal `foreign_commits:<n>` or `not_ancestor`. The outcome,
  the three SHAs and the refusal code go into the reason: at Validate the card returns to the
  worker, at the release it is Blocked, and either way the next verdict comes from a fresh review.
  The worker's own commits after a review take this path.
- `unanswered`: the refusal `git_error:<step>`. Git did not answer, which says nothing about the
  commits, so nothing moves: no rework, no Blocked move, the verdict and the park stay, the tick
  outcome (`review-reconciliation-retry`) names the step, and the next tick asks again, as a gate
  transport failure does.

`reconcile_reviewed_base_move` (`dispatch/host.py`) reads only local objects the gate fetched and
runs these checks in order; the first that fails decides its one refusal:

1. The base: `origin/<base>` resolves to an exact commit.
2. Ancestry: the reviewed SHA is an ancestor of HEAD, else `not_ancestor`.
3. Foreign commits: no non-merge commit in `reviewed..HEAD` is outside `origin/<base>`, else
   `foreign_commits:<count>`.
4. Clean merges: every merge commit M in `reviewed..HEAD` outside `origin/<base>` has the tree
   `git merge-tree --write-tree M^1 M^2` produces without conflicts, else `merge_not_clean:<M>`. An
   evil merge (an automatic merge plus any further edit) and a hand-resolved conflict both fail it.
5. Paths: every path changed from `merge-base(reviewed SHA, origin/<base>)` to the reviewed SHA is
   byte-for-byte unchanged at HEAD, else `paths_changed:<count>` with the count of changed paths.

A step whose git command fails to run, exits outside its defined answers or prints an unreadable
answer gives `git_error:<step>` with the step's label (for example `git_error:review reconciliation
path contents`) instead of a verdict about the commits.

The existing instance publication recovery remains a separate exception.

The reviewer document is written outside the checkout, under the installation-private run artifacts; the
head receives only a bounded pointer. `TASK.md` is a generated, git-ignored workspace handoff packet.
Neither is repository documentation or a candidate change. A receipt does not permit skipping the
pre-merge check or independent review.

#### Targeted review round

The round (`dispatch/targeted_review.py`) has a reviewer and no worker round: the retained worker
stays held, the green verdict's reviewer is stopped, and one card comment per round names the
outcome and the refusal code, if any (`targeted review: paths_changed:2`, or `targeted review` for
an accepted move). The record keeps the reviewed SHA of the earlier green and that label until a
verdict of the round is read, and its reviewed commit stays empty until the round's reviewer
launches, which pins the HEAD it judges, whether its launch completes in the tick or is adopted
later. The review baseline moves past the comment, so the earlier green is not read again, and the
next tick gates HEAD and launches the reviewer. A green verdict of the round is bound to the HEAD
that reviewer judged: it parks the card as any green does, with post-review outcome `unchanged` while
HEAD stays there, so the next accept merges it and no further round opens. A red one takes the red
path as any red does, and a further base move after that green is judged from the SHA the round
reviewed.

A record whose open round names an empty or non-exact reviewed SHA has no targeted packet to give.
The reviewer bring-up closes that round and launches an ordinary full review of the current HEAD,
whose green verdict parks the card as any green does: the fail-safe gives more review, never less.

- At Validate (the park after a green verdict) the round opens in place.
- At the release (an accept decision, or the automatic code release, after the park) the card is
  not Blocked: the dispatcher leaves the park, keeps the held worker, and moves the card
  `assessment -> review` with no decision; the move's reason points at the round's comment and does
  not repeat it. A green verdict parks it again for a new decision; the earlier accept belongs to the
  earlier Assessment visit. A restart between leaving the park and that move finishes the move on the
  next tick, and a replayed opening writes neither the comment nor the move again.

The round's reviewer document replaces the re-review packet with a targeted packet:

- (a) main's diff, `git diff <reviewed SHA> <HEAD>`;
- (b) the card's diff on the new base, `git diff $(git merge-base HEAD origin/<base>) HEAD`;
- (c) for each merge M since the reviewed SHA outside the base that is not a plain automerge,
  `git diff <merge-tree --write-tree M^1 M^2> M`, its resolution diff.

It tells the reviewer to judge only how (a) interacts with (b), and with (c) when present: APIs,
contracts, configs and invariants one side relies on and the other changes. Each diff comes with its
stat. When the document with the diffs inline exceeds `REVIEW_PROMPT_LINE_BUDGET`, the diffs go to
the `.evidence.md` file beside the review document and the document keeps each stat and the file's
path. A packet git cannot read is a review launch failure, never a packet without its diffs.

## Seed and integration base

A card names at most two git refs:

- **seed** — `workspace.seed_ref`, a ref name or exact object id: where its checkout starts;
- **integration base** — `workspace.base_branch`: the PR base, the range candidate history is read
  over, the receipt's `base_sha`, and the branch the merge writes to.

A card with no seed starts from its integration base; a card with neither starts from and lands on
the project's default branch.

A worker brought up again in its retained checkout (rework, respawn, provider fallback, pause resume,
or a claim that reuses the checkout) requires a registered project worktree on `pipeline/<ref>`.
A detached HEAD, a different branch or an unfinished rebase blocks launch with `workspace_contract`.
The checkout is left intact for recovery.

The dispatcher fetches `origin/<integration base>` and counts the commits of it that HEAD lacks.
At zero the checkout is not touched. Otherwise a clean worktree is rebased onto
`origin/<integration base>`, keeping every worker commit, before `TASK.md` is written. The relaunch's
tick outcome carries `base_sync: {behind: N, action: unchanged|rebased}`. A rebase conflict, or a
tracked change not committed, aborts the update with HEAD and branch as they were, and no head
launches: the bring-up fails with cause `workspace_contract`, its reason names the lag and the paths,
and the outcome carries `base_sync` with `action: refused`, `reason: conflict|dirty` and `paths`.

Cleanup removes a clean, published checkout but keeps its unmerged `pipeline/<ref>` branch. The next
claim checks that branch out at the card's workspace path and treats it as a reused checkout, base
update included; its commits take precedence over the card's seed. A branch another worktree
registration still names is not attached, and the bring-up fails.

A successor inherits its predecessor's content, never its branch as a target:

    ummanu task create --project <p> --type code --title '<t>' \
      --seed-ref <predecessor candidate sha> --supersedes <predecessor card ref>

A seed without `--supersedes` is refused, and `--supersedes` without a seed is refused. A seed may be
a branch or an exact object id; an object id is fetched with the whole remote and must then be
present.

An integration base override must be a branch the project declares it integrates into: its binding's
`default_branch` or one of the optional `integration_bases`. It is refused, never normalised, in two
places:

- **at admission**, by the board: a per-card `pipeline/*` branch (refused by name), an object id
  (refused as "that is a seed"), or a value that is not a well-formed git ref;
- **at run time**, by the dispatcher: a well-formed branch outside the declared set, refused with the
  set listed (the board does not read bindings).

Cards already carrying an invalid base (admitted earlier or reproduced by restore) are refused the
first time a tick reads them, as a task-class bring-up outcome with cause `base_branch_contract` —
once, and never as a retried infrastructure failure.

## The pull request a GitHub gate opens

A `github` gate opens the pull request the `pull_request` workflow needs. Title and body are built
deterministically from the board; no model is involved. The title is `<ref>: <card title>` (it lands
in the merge commit). The body is a fixed English template: `## What` (the first prose paragraph of the
worker's `report:done`, or the card title before a report exists), `## Why` (the first prose paragraph
of the card statement), `## How verified` (the required checks CI runs on the candidate's exact SHA)
and a final `Card: <ref>` line. Each paragraph is bounded by `UMMANU_PR_BODY_SECTION_CHARS` (800),
redacted like other board excerpts, and stripped of board references (`issue:`, `sprint:`, `task:`,
`research:`) and host paths. The paragraphs keep the language they were written in. Every later gate
run, and the one before merge, brings an already-open PR up to the latest `report:done` and the SHA it
checks. A text GitHub does not serve or accept leaves the verdict alone and is named in a card comment,
once per distinct failure.

Between `## How verified` and `Card:` the body carries one `Fixes` line per distinct GitHub issue
linked by an Issue the card closes (`task create --closes-issue`), ordered by repository and number:
`Fixes #N` when the link's `owner/repo` is the pull request's repository (compared
case-insensitively), `Fixes owner/repo#N` otherwise, so GitHub closes the issue when the pull request
merges. The gate reads those Issues on every run that writes the body, and a
failed read fails the tick.

The section limit does not drop a closing reference of the worker's own: a `Closes #N` (or another
GitHub closing keyword) that the limit cuts from the `## What` paragraph gets a `Fixes #N` line there
too, unless the line is already present. Only a sentence made of nothing but such references counts.
Quoted or code text, a keyword inside other prose, `owner/repo#N`, the card statement and later
paragraphs of the report add no line.

On every tick an open PR is checked against the card's integration base and retargeted when it
points elsewhere. The candidate, card state and worker are untouched. Because `pull_request`
workflows subscribe to `opened`, `synchronize` and `reopened` and a base change is none of those, the
PR is closed and reopened on the same head commit. A backend that refuses either half is a
determinate gate failure naming that half. The repair is recorded on the card before it starts, so when it
is cut off between the base change and the close, the next tick closes and reopens the PR. When GitHub
refuses the close, the old base is put back, so the next attempt of the card repairs it again; if that is
refused too, the Blocked reason says that CI has not run for the base. Retargeting is not bounded by the authorship record below;
its scope is: only the base, only for a head in the dispatcher's `pipeline/<ref>` namespace, only
when the base is not the card's integration base, and the PR is left open. Title and body are never
rewritten by this path.

Rewriting a description is bounded by the dispatcher's own record, never by PR text. When the gate
opens or edits a PR and the backend accepts, it records on the card's dispatcher record which PR it
wrote and a digest of the exact title and body sent. A later tick may rewrite that PR only while that
record exists, names that PR, and still matches what GitHub returns. Everything else is left alone:
a PR a person opened (including one with an empty body), one edited after the gate wrote it, one
opened before the record existed, and any PR whose card lost its record to a restore, reinstallation
or re-adoption. Text that already matches the record is not re-sent. Anyone who can edit the
dispatcher's production state can claim any PR; repository write access does not confer that.

The one edit allowed in a PR the gate does not own removes AI attribution: a line crediting an agent
(a generated-by footer such as a harness writes, or an agent `Co-Authored-By:`) is deleted from the
body, the rest of the text and the title are kept, and the PR stays unowned.

The description is not a condition on the code: a refused update leaves the PR and the gate verdict
unchanged. A PR that cannot be opened at all is a gate failure, because the project's CI never runs.

## Publishing the candidate branch

The gate publishes the worker's branch itself. A worker held between rounds rebases, so its branch is
routinely not a fast-forward of the remote.

The push carries a lease on the object id this dispatcher last published to that branch, recorded on
the card's dispatcher record when a publication succeeds (not a read taken just before the push). The
record of a new attempt starts without one and seeds the lease from a read of the remote, but only
when the branch is absent, the candidate contains its commit, or an earlier attempt published that
commit (the cleanup journal keeps each attempt's last publication). Any other commit is refused, and
the push still fences the read: a remote that moves in between is refused too. This push alone sets
the host pre-push hook's opt-out (`UMMANU_ALLOW_REMOTE_REWRITE`, see
[Operations](../OPERATIONS.md#host-pre-push-hook)); the lease is its fence.

A lease refusal is its own red gate class, `publication`, on the gate result and the record. Nothing
was published, no check ran, and the card carries the observed object id and the expected one, if any.
It is not `infrastructure` and is not rerun by the dispatcher. A lease refusal is git's push report from the
server, so it is never mistaken for a silent backend, and a transport failure is never mistaken for a
refusal.

A remote already contained in the candidate's history is re-leased once instead of refused (a lost
record write, or a human force-push of this head). The re-lease is fenced on the value just observed
and happens at most once per gate run.

Repeated refusals are ended by the ordinary stale-done bound: the refusal returns the card to its
worker, an unchanged done report on the same rejected SHA is bounced once, and the next one moves the
card to Blocked. The gate never force-pushes past a refusal, in this attempt or a later one.

The card's pull request is the open one whose head is `pipeline/<ref>` of the project's own repository.
GitHub lists a fork's pull request under the same branch name; the gate passes over it.

## A rollup nothing can fill

When the check rollup is empty, the gate reads the candidate's `.github/workflows` and asks whether
any declares a pull-request trigger admitting this base, honouring `branches`, `branches-ignore` and
GitHub's glob: `*` (stops at `/`), `**`, `?` and `+` after a character or a `[...]` set, and `\` before a
literal. A pattern the gate cannot read counts as admitting. Only a definite negative changes the verdict: workflow files exist,
every one parses, and none admits the base. Then the verdict is red, class `topology`, reason
`ci-trigger-impossible`, naming the base and the files read. A missing directory, an unparsable file,
or any admitting workflow leaves the verdict ordinary pending.

A `topology` red does not go back to the worker: the card goes to Blocked with the cause, for a
person to repair the integration base or the project's triggers. It is distinct from `publication`
and from `infrastructure` (the only class the dispatcher reruns itself).

## Candidate history

Before a gate publishes or validates anything, the dispatcher reads the candidate's commit messages
over `base..HEAD` and rejects forbidden AI attribution: a `Co-Authored-By:` trailer belonging to a
coding agent. The check is deterministic, covers the common agents whatever runtime wrote the commit,
and leaves human co-authorship alone. It runs in every validation mode, `none` included. A violation
is a red gate naming the commits, with the local repair (`git commit --amend` or `git rebase -i` in
the worker's checkout, then report done again). Nothing is rewritten or force-pushed for the worker.
Every worker launch packet carries the same instruction, and the reviewer re-reads commit messages.

Commit messages are untrusted input. Object ids are listed first from `%H`; a listing that is not
object ids is refused; each message is then read on its own. An addressed co-author is rejected only
when its complete normalized name/address pair is in the registered-agent list; a vendor domain or
ambiguous local part alone is not evidence. A trailer with no address is compared against the
agents' exact full names. Anything unreadable — missing workspace, unresolvable base, unreadable
message — fails closed and stops the card.

### Cancelled runs of the same SHA

A cancelled check is red, except where a cancelled run left it behind and a later run of the same
workflow, event and branch covers it (`github_ci.without_superseded`; the gate and the post-merge watch
share it). While a later run is unfinished the check is pending; once they have completed it is dropped
if one of them posted a success under the same name, and stays red otherwise. A check that failed by
itself before the cancel is never dropped. The aggregate `test`, which runs and fails even in a cancelled
run, counts as cancelled only over cancelled suites and with no other failure in its run. A cancelled
`workflow_dispatch` run is auxiliary and needs no later run.

### Gate transport failures

A gate that could not reach its backend gave no verdict. A timeout, TLS or DNS failure, dropped
connection or backend-served 5xx leaves the card where it is — no board move, no head stopped, no
verdict or decision spent — and the question is asked again next tick. Each retry is one
`gate-transport-retry` action carrying the attempt number and error. Retries are bounded by
`UMMANU_GATE_TRANSPORT_MAX_ATTEMPTS` (default 5) and count consecutive silence only; any answer
(green, red, pending) resets the budget. When spent, the card moves to Blocked with a reason naming
the transport and last error. A GitHub rate limit (429, a 403 or a GraphQL error naming it) is also no
answer, but is bounded by time: each tick reports `gate-rate-limited` with the time waited, the attempt
count is not spent, and after `UMMANU_GATE_RATE_LIMIT_CEILING_SECONDS` (default 7200) without any answer
the card moves to Blocked naming the rate limit. This applies to the pre-review gate, the pre-merge
re-check and the release re-check of a parked decision. An answer that did arrive decides as usual.

"No answer" is decided where the question is asked. Every remote gate call — base fetch, remote
branch read, branch publish, open-PR probe, PR create and retarget, repository name, check rollup,
failed-job log — goes through one helper, and only that helper raises the transport failure. A local
validation command that hangs past its ceiling is a determinate answer and blocks the card
immediately. A probe never turns silence into a fact (an unanswered open-PR probe is not "no PR").
Inside the helper, an answer is recognised positively: an HTTP status the tool quotes (except a 5xx
or a rate limit), a GraphQL error or parsed response body, git's push report from the remote, or `gh pr`
saying that the branch has no pull request or that the pull request is not mergeable. Anything else is
silence and the card waits. The merge steps of a release use the same rule.

### Review infrastructure retries

A reviewer that cannot be started (its head will not come up, reviewer resource unavailable, launch
intent unwritable) is a review-stage failure, not a verdict. The card keeps its green gate receipt,
candidate SHA, report round, request ids and suspended worker session, and the next tick relaunches
the reviewer against the same evidence: no move through Ready, no worker launch, no gate or broad
re-run, no regenerated candidate, no budget event. Each attempt is one `review-infrastructure-retry`
action naming the held candidate. Retries are bounded by `UMMANU_REVIEW_INFRA_RETRY_ATTEMPTS`
(default 10), consecutive failures only. At the ceiling the card moves to Blocked with a reason naming
the infrastructure, the untouched receipt and the candidate SHA. An inventory that will not answer
cannot prove whether a reviewer is live, so it keeps launch ambiguity and retries the inventory
without launching another head or consuming the headless-failure ceiling. Those retries and the
resulting block use the [bring-up](dispatcher.md#bring-up-outcomes) vocabulary: the ceiling is spent before the
outcome is written and yields an infrastructure outcome over the held candidate.

When a reviewer head and heartbeat exist but the document nudge gets typed `busy` evidence before any
send, delivery is pending, not started. The launch intent keeps the exact reviewer HeadRun,
handle/leaf binding and workspace with a capped durable retry schedule. Until a later nudge confirms
delivery, recovery does not freeze or signal the worker, write reviewer routing or lifecycle
attribution, clear the intent, or replace the head. Confirmation crosses the ordinary launch adoption
boundary once; `unavailable`, malformed and stale-handle evidence keep their own conservative paths.

### Provider failure of a head's turn

Every role keeps working when one subscription is down: a role's default profile is only the first one to
try. A worker, reviewer, observer, standing automation or PO turn that ends on a provider error has failed
on its provider. That is a provider verdict, not a stall (`src/ummanu/dispatch/provider_failure.py`). The
provider errors in scope are a spent subscription (Codex `codex_error_info: usage_limit_exceeded`, "You've
hit your usage limit ... try again at Oct 9th, 2026 9:11 PM"; Claude "You've hit your weekly limit · resets
1am (UTC)", "5-hour limit reached"), an HTTP 401/403, a 429, any 5xx (529 included), a connection the client
gave up on after its own retries ("Reconnecting... 5/5", "exceeded retry limit", "stream disconnected before
completion"), and a model the subscription's plan does not carry (kind `plan`, Codex "... is not supported
when using Codex with a ChatGPT account"). A turn that ends on anything else (a context window, a tool
failure, a refusal) keeps its old path. Classification is `ummanu.runtime.provider_errors`; a spent quota is
kind `quota` and carries the reset time the provider named (`reset_time`), in the zone it named or this
host's, counted from the moment of the refusal: the record's timestamp, or for a screen the end of the turn
in the supervisor journal, never the moment it is read. A date without a year is the nearest one.

Sources, read from the role's exact HeadRun, never from the workspace at large:

- Codex: the run's bound rollout journal. A turn runs from `task_started` to `task_complete`; the
  failure is a `task_complete` whose `error.message` (or typed `codex_error_info`) is a provider error,
  or an in-turn `error` event closed by a `task_complete` with no agent message. A head with no bound
  rollout (a standing automation) is read from its screen, as below.
- Claude: the run's bound session transcript. The failure is an `isApiErrorMessage` record
  (`apiErrorStatus`, typed `error`) that is the transcript's last user/assistant record. When no
  transcript can be bound, the bottom of the head's PTY screen is read instead, only while the
  supervisor journal says the head is idle, and only a line in the CLI's own refusal shape counts:
  anchored at the line start after the CLI's error glyph, an `API Error`, an auth marker ("Login
  expired", "Please run /login", "OAuth token has expired", "Invalid API key"), or a spent
  quota in the refusal wording with its reset ("try again at/in", "resets"). A warning ("Approaching
  your 5-hour usage limit", "Heads up, you have less than 10% of your weekly limit left"), agent prose or
  tool output that mentions a limit is never a refusal. A head held on its login screen since launch
  has no turn in its journal: its screen counts on an auth marker alone, once the supervisor's status
  reports no open turn and no output for its own quiet window (`quiet_seconds`). A message wrapped over
  several rows is read as one.
- PO turns: the CLI's own output (`po.runner.po_provider_error`): Claude's `is_error` result object,
  Codex's `error`/`turn.failed` events, then the stderr tail.

Any turn, not only the first: the last completed turn ended on a provider error. A later clean turn, a
report or a verdict ends it.

**Precedence.** `wait_vitality.wait_watchdog` asks this before the vitality verdict, on every wait tick:
the tick that first observes the turn's end acts on it, without waiting for any stall timer, and no
`{kind}-stall-suspected`, `{kind}-respawned`, report nudge or stall escalation is produced for that head.
From the error to the relaunch takes one tick. An observer is asked in its wake path, before any nudge
or ceiling, and on every tick its live head has nothing pending, so one refused from launch is replaced
with no batch; a standing automation at the start of its next tick.

**On detection, in this order:**

1. The head's resource is recorded red in `<data>/dispatcher/resource_health.json` (`HeadHealth.record`):
   `exhausted` for a spent quota, `unauthenticated` for a 401/403, `unavailable` otherwise, with `until` =
   the reset the provider named, else a bounded backoff (`QUOTA_BACKOFF_SECONDS`, 1 h;
   `PROVIDER_FAILURE_BACKOFF_SECONDS`, 15 min). A refusal read after its reset came holds only those 15 min,
   and a standing automation then records nothing and lets the probe decide; one whose moment is unknown
   holds at most 1 h. Writers lock the cache for the write alone, and a probe does not replace a verdict
   recorded while it ran. Until then a readiness check probes the resource again once the verdict is an hour
   old (`HELD_VERDICT_REPROBE_SECONDS`): a `ready` probe ends it early, any other answer keeps it. Past it,
   a fresh probe decides. The `openai-sub` and `claude-sub` probes read a spent quota as `status=exhausted`
   with its reset, too. A limit of one model family ("You've hit your Opus limit") is also kept under the
   entry's `model_limits` until its reset, because the probe asks Haiku: a `ready` probe then frees the
   account's other models, while heads and PO turns on that family, or on a profile that names no model,
   stay held. `ummanu dispatcher resource-reprobe` ends such a limit early when its probe is `ready`.
   An `unauthenticated` record raises the owner's `provider_red` notice ([Owner
   events](po.md#owner-events-and-the-bell)).
2. The head is stopped (reviewer: initiator `provider-failure`; worker: the confirmed replacement stop).
3. The same role is relaunched at once on the next launchable head of its chain: `resolve_head_chain`
   from the card's head override (`head_override` / `review_head_override`), else the role default, with
   the same inputs. A reviewer reviews the same candidate; a worker continues the same card in the same
   workspace with the same TASK.md and report generation; an observer gets the same pending batch
   (`fallback_head` on its record names the profile running in place of the declared one); a standing
   automation resumes from its watermark. A PO turn is given again, in a new conversation with the
   session's recent feed, on the next ready account of its own CLI when the refusal is the account's
   (auth, plan, quota) or its resource was already held red, else on the other CLI's first model in
   `po.models` (same effort when offered). The new conversation receives the most recent 24 messages
   in chronological order within 24,000 UTF-8 bytes, including labels and separators. If needed, the
   runner shortens longer messages oldest first and marks each excerpt `[message truncated]`.
   A PO turn launches on the first account of its CLI not held red and keeps its conversation.
   The resource recorded red is the account the turn ran on.
   The summary is the CLI's final error, not a retry notice before it.
   Stopping a PO turn leaves account readiness unchanged, even if the CLI reported a retry earlier.
4. One card comment and the tick outcome (`worker-provider-fallback` / `review-provider-fallback`) name
   the head, the resource, the error summary (secrets and request identifiers removed), when the resource
   comes back and the head switched to (`switched_to`). A fallback that puts the reviewer in the worker's
   own family says so on the card: allowed, recorded, not a defect. A PO turn moved to the other CLI
   writes one owner event on `po-session:<id>` naming the picked head, the running head, the turn and the
   error class (`po_session_moved_account` for auth, plan or quota, else `po_session_moved`); a move to
   another account of the same CLI writes one `po_session_moved_account` per left resource and hold.

None of this charges a round, a respawn, the red-review counter or the sprint budget. New launches walk
from the preferred head, so they return to the primary once its resource is green again
(`review.start_review` re-walks a substituted or red reviewer at every launch); a running head is not
switched back.

**Empty chain** means every provider of the chain is down. The card is Blocked once, for the operator
(`worker-provider-blocked` / `review-provider-blocked`, blocked reason `operator`), with every resource,
its status and its reset time in the reason; the candidate, gate receipt and workspace are kept. A PO
turn with no ready account left settles `failed`; when every account it could use is held red, the owner
gets one `po_session_moved_account` naming each resource and its reset time, and again only when that set
or a reset time changes. A turn that carried a card's result or a wait's outcome gets its own, naming the
card, because the dispatcher does not send that input again. An observer's refused head stays up, and every
tick reads its refusal again. The refusal is recorded once (`recorded_refusal` on the observer record), so
`until` does not move, and the observer is relaunched on the first tick that finds a launchable head.

**Configuration.** `ummanu config check` and `ummanu doctor` fail, naming the profile, when a `claude` or
`codex` profile's chain reaches no profile of the other family on another resource at the same effort
(`runtime.heads.cross_family_gaps`), or when `po.models` offers a model on one CLI only.

### Resource probe statuses

`ummanu.head_health` owns the verdict on a head resource. A claim, a reviewer, observer or background
agent launch and a fallback walk launch only on `ready`; every other status walks the fallback chain. A
verdict without `until` is probed again after the 300 s TTL.

| Status | Meaning | Launch |
|---|---|---|
| `ready` | the probe succeeded | yes |
| `unknown` | the probe answered with something nobody could classify, or has no probe command | no |
| `timed_out` | the provider gave the probe no answer in time (outer command killed, or the inner probe's own `status=timeout`) | no |
| `unavailable` | the provider failed: 5xx, reconnect exhaustion, a 429 rate limit, or another provider error of a head's turn (held to its `until`) | no |
| `unauthenticated` | the account was refused: a missing login, an expired key, a 401/403 for the account, or a 401/403 of a head's turn (held to its `until`) | no |
| `exhausted` | the quota is spent; held to the reset the provider named (`until`) | no |
| `probe_broken` | the probe command could not be launched | no |
| `missing` | a chain entry the registry does not describe | no |

A 401 "Incorrect API key provided" from the ChatGPT/Codex backend while `CODEX_HOME/auth.json` is a
ChatGPT-mode login is the provider's fault, not the account's: the inner `openai-sub` probe reports it as
`status=provider-unavailable` and it reads `unavailable`. A 401 with an API-key login, or no login at all,
stays `unauthenticated`. Reasons carry no secret.

Timeouts are per resource. The inner probe (`ummanu.runtime.resource_probe.probe_timeout_s`) waits 75 s
for `openai-sub`, whose client reconnects about ten times before it prints a refusal, and 20 s for the
others. `UMMANU_PROBE_TIMEOUT_S` moves the default and `UMMANU_PROBE_TIMEOUT_S_<RESOURCE>` (id upper-cased, `-`
as `_`, e.g. `UMMANU_PROBE_TIMEOUT_S_OPENAI_SUB`) sets one resource. The outer timeout around the probe
command (`head_health.probe_timeout_seconds`) is the inner one plus 10 s, so the inner classifier always
answers first. `ummanu doctor` shows `timed_out` like the other non-ready statuses: a
`resource_readiness` finding.

### A settled head is not a delivered prompt

The `local-pty` supervisor waits for the head to settle, types the line, waits for the turn over that
line to close, then sends Enter alone and watches the head answer. Only output that shows a turn
started sets `turn_confirmed`; a line typed and not taken is `payload_left_in_composer`, never `ok`.
Codex's `Update available!` modal is prevented before the head starts, best effort: preflight sets
`dismissed_version` in the runtime `CODEX_HOME`'s `version.json` to the version found, the same thing
"Skip until next version" writes. No delivery ever upgrades.

The pre-delivery states (`update-modal`, `starting`, `unknown-dialog`) and `sendability`
(`unestablished`, `dialog-refused`) are delivery-record vocabulary from before A20, when heads ran as
Orca panes: a pane's readiness answer held for a TUI quiescent in a dialog, so that delivery
classified the live screen before writing. Records written then carry those fields and read back
unchanged (`runtime/tui_delivery.py`).

The evidence keeps apart **modal resolution** (`modal_resolution`, `modal_answers`,
`pre_delivery_*`, empty on a `local-pty` delivery), **delivery receipt** (`delivery_receipt`, from
`payload_left_in_composer` and `turn_confirmed`) and **provider binding** (`provider_bound`, the
caller's criterion), with `sendability` beside them.

### A live head is not a delivered pointer

`delivery_receipt` is the one predicate launch, recovery and adoption all ask. It reads only the
delivery boundary's evidence; a live pid and a transport's write acceptance (`send_accepted` /
`bytes_written`, which pane-era records carry as Orca's answer) are never consulted. Positive
`payload_left_in_composer` evidence is a determinate `refused` and outranks a provider turn.

A bring-up that aborted with its head still running carries that receipt onto its launch intent. Adoption
refuses an undelivered launch: no claim, no routing event, no `review_starting`, no `reviewing`, no
`waiting-review-verdict`, no worker freeze, and the intent is **not spent**. The refusal is bounded by
`UMMANU_LAUNCH_DELIVERY_MAX_ATTEMPTS` (default 5). Inside it, a reviewer re-delivers the *same*
immutable pointer at the same path over the exact recorded run (the document body never enters the
terminal), so an interrupted tick resumes one delivery transaction. Past the ceiling the head is
stopped through its own intent. Only confirmed stops count toward the
[launch limit](../OPERATIONS.md#worker-and-reviewer-launch-intent),
including a reviewer handoff that exhausted its progress checks. An unconfirmed stop keeps the intent.

This covers delivery and adoption only; it does not change watchdog rungs or the `healthy_quiet`
ceiling. Ordering with the headless recovery below: the delivery-evidence refusal runs first inside
`_adopt_launch_intent` and returns before any identity question. The missing-identity path is
`_adopt`, which has no launch intent or delivery evidence to consult.

### A card in an active state with no worker

A card can be in an active column with nothing running: a lost dispatcher record, or a bring-up whose
tick died before binding anything. `_adopt` rebuilds a record from the
board; unless the worker's own pid heartbeat can be bound, that record names no head.

The tick settles it before any wait, establishing exactly one of:

- **a verified live worker identity** — `_adopt` binds the worker heartbeat only after its run, role
  and card binding are promoted into a HeadRun and re-checked;
- **a replacement launch** — the launch intent is written first, bound to the retained checkout and
  its exact candidate (path, branch, clean/dirty tree, exact SHA), and the head is brought up under
  it. Nothing is recreated from base, re-seeded or reset, and no other workspace is substituted;
- **a refusal** — the card goes back to Blocked with a named recovery error: `workspace_missing`,
  `workspace_unbindable`, `workspace_unreadable`, `candidate_unknown` or `round_already_answered`.

`round_already_answered`: the retained checkout holds the document of a round the board has already
consumed a worker report for (evidence: the card's consumed report markers and the checkout's TASK.md
round record). No worker round is invented and no receipt is invented.

A live heartbeat at the card's worker pid path that cannot be bound is reported
`orphan-worker-heartbeat-unbound`; nothing is launched beside it and nothing is signalled.

A card with no dispatcher record is ticked under the constant `production_adopt_attempt_id(ref)`, so
the refusal and relaunch comment are keyed on the episode too: the stamp written when the episode was
first observed plus the card's comment count at that moment. Within one episode a retried tick
replays onto the same id; a second episode on the same card gets a second refusal.

While unresolved, `ummanu status` shows the card as degraded. The attempt row carries `headless`
(record state, that no handle and heartbeat are known, since when, retained workspace, branch, dirty
flag, candidate SHA), and the sprint summary lists it under `degraded_cards`.

### Broad-check handling

Workers use focused checks while developing and run at most one local broad suite per report
generation/unchanged SHA unless they state why it was rerun. The broad run goes through
`ummanu check` for an adapter with `broad_check.local`, or the compatible full-profile
`ummanu check broad`, which streams output, returns the check's exit status and writes a
worker-local broad receipt under the ignored `state/checks/` path (in a dispatcher workspace, under the
dispatcher-owned `.ummanu-task-env/checks/`): command and check-set digest, cwd
and imported project provenance, start/end/duration, exit code, parsed verdict and counts (scanned off
the stream), and a bounded diagnostic tail. The receipt records content as one git tree object id —
the tree this worktree, with tracked edits and untracked files, would commit to — so
`ummanu check show` answers whether it still describes the code, and committing that content
unchanged keeps it usable. While a usable receipt exists, rerunning the broad suite only because
output scrolled away is prohibited; an edited worktree or a concrete red result being fixed justifies
a new run, named in the report.

A local module or node-id selector is checked against declared CI membership before runner startup.
It always executes, leaves the full-profile receipt untouched and claims no full round. The legacy
`--module` must match the registered profile; a single `--module-arg` selector needs `broad_check.local`.
Without that setting, only the declared legacy full argv remains usable. Details and installable
adapter examples are in [Testing](../TESTING.md#control-host-local-profile).

A receipt only claims an import it observed from the process that ran the check. The `--module` shape
runs the suite itself and records what that process imported. An unregistered manual checkout's `--command` shell may
change directory or import environment before any interpreter starts, so it attests no import and is
never reused in place of a run. Reuse also requires the import to have
resolved inside the candidate workspace; an import resolving to another checkout is recorded and
refused. One predicate answers
this for every route, and a check is keyed by its structured check set (shape, module, exact argument
vector). A truncated or edited artifact, a result no run could have written, a killed or timed-out
run, a run whose content at the end differs from its start, or a checkout with no resolvable identity
attests nothing.

Fresh code `report:done` for every registered project declaring `broad_check` requires an intact complete
green receipt for the exact full declaration, interpreter, imports and committed HEAD tree. Admission
never runs tests and refuses before the accepted marker when evidence is missing or mismatched.
The report event keeps a canonical admission snapshot of at most 16 KiB with its own digest,
candidate SHA/tree, exact check set, provenance, green status and bounded counts/summary. The original
full receipt digest and artifact path bind the snapshot to the workspace artifact; timing and output
remain there. Handoff, recovery and packets use the same snapshot verifier. Same-request replay
uses that immutable event without rereading changed card or checkout state. Blocked and non-candidate
completion contracts are unchanged. See [Testing](../TESTING.md) for recovery ordering and activation drain.

The worker-local artifact never leaves the workspace and is never committed. Its admitted snapshot
is read-only review evidence. Only an executed
local/GitHub gate with a valid dispatcher-owned exact-SHA gate receipt is reusable evidence
downstream as a mechanical gate attestation. A none/noop gate or missing receipt attests no broad suite.
Reviewers inspect changed code, commits, invariants and worker/CI evidence without running tests or
any `ummanu check` form, including show and reuse. They name missing evidence in the verdict and
request necessary validation from the worker or CI. Every review document opens, after the check
header, with `## Submit your verdict`: the verdict body file and the green and red `task verdict`
commands, before the card and all evidence; its last line points back there. Re-review
packets carry the previous reviewed SHA, previous blocker text/IDs, current SHA and changed-path
delta. A review document over `REVIEW_PROMPT_LINE_BUDGET` (240 lines) writes the full prior-round
material to `<prompt>.evidence.md` beside it and keeps a bounded excerpt of each prior finding,
observer decision and worker report body with a pointer to that file.

Worker and reviewer shells run with `workspace/.ummanu-task-env/venv/bin` first. When an adapter
declares `broad_check` without `broad_check.interpreter`, its candidate `.[dev,typecheck]` install supplies the
project runtime there. Adapter setup runs outside both virtualenvs, and an explicit relative
broad-check interpreter may select the adapter's own `.venv`. The role environment removes the
launcher's production `PYTHONPATH` and binds only the workspace-owned test-guard startup directory
for external candidate interpreters. Reviewer refusal precedes wrapper authorization. The module receipt records the actual interpreter, environment
prefix and import origin; an origin outside the candidate is a refusal. One control-plane renderer
makes every head-visible Ummanu protocol, report, verdict, `check broad` and `check show` command
name the absolute production interpreter, `-P`, and registered production `src`. A fit broad contract
may select an explicit candidate interpreter for its inner suite; missing, refused and module-less
contracts keep the production wrapper reachable but infer no inner runtime from `PATH`.

Observer, steward, retro and curator shells run the product's own CLI, so they run with the product's
managed `<product root>/.venv/bin` first, where the product root is the checkout the role imports
from (`UMMANU_RUNTIME_PYTHONPATH`, else `UMMANU_REPO`). `role_env exec` refuses to start one of
those heads when that `python3` is missing or not executable, naming the path and
`ummanu upgrade --no-pull --product-root <root>` as the repair, as the agent gate does.

One production-runtime provenance probe fences workspace prepare, worker/reviewer launch, both sides
of a gate query, both sides of release, and worktree removal. It runs the fixed production
interpreter in isolated mode and classifies `interpreter_unavailable`, `missing_import`, `wrong_root`
and `workspace_targeted_editable` (plain editable paths, executable editable finder modules named by
`.pth`, and `direct_url.json`, including vanished paths under either workspaces root: the Orca
workspaces root of A20 steps 8 and 11, `~/orca/workspaces`, and `<data_dir>/workspaces`). A
preflight child cut short by its deadline is `preflight_timeout` and one that prints no provenance
object is `preflight_invalid_payload`, so neither reads as a missing interpreter. Any
refusal becomes durable blocked evidence and keeps the checkout; installation metadata is never
repaired implicitly.

Before a card is given to a worker, the dispatcher asks whether the project's broad-check contract
can attest the project, through the same implementation `ummanu check broad --module` uses. It
reads only the project binding and adapter. The answer is one of three named states, and no caller
treats an unrecognised answer as permission:

- `fit` — the card is issued;
- `refused(shape)` — one of `adapter_unavailable`, `adapter_invalid`, `broad_check_incomplete`,
  `broad_check_not_declared`, `interpreter_unavailable`. Always before the
  card is put in work (no workspace, head or round). The card is blocked through the
  [bring-up](dispatcher.md#bring-up-outcomes) vocabulary as infrastructure, with action token
  `contract-preflight-blocked` and the refusal shape as evidence;
- `undecidable(question)` — one of `relative_interpreter`, `no_registered_project`,
  `project_unavailable`. The card goes to work.

The preflight answers for the declared contract only. A relative interpreter resolves against the
candidate workspace, which does not exist at preflight, so it is `relative_interpreter`, not answered
against the registered checkout. A declared contract is executed as declared: the preflight checks
only that it is complete and that the named interpreter starts; what a run actually imported is
caught by the receipt's provenance.

Declaring `broad_check` is mandatory for every project that gets cards. An adapter without one is
refused as `broad_check_not_declared` and its cards block at preflight.

Observers consume the worker report, reviewer verdict and gate receipt before code/CI exploration. A
valid executed gate receipt suppresses a routine broad rerun; none/noop or missing evidence does not.
Contradictory evidence, RED/Blocked classification, a real Definition-of-Done gap, or a
security/data-loss concern requires research. The role that owns a further broad rerun records its
reason in the report; a worker-local receipt never transfers ownership of an unexplained rerun or
suppresses a targeted reproduction of a new concrete risk.

### Decisions on a parked card

A substantive verdict waits for a decision when its sprint is open and declares a concrete observer
head. Green code without an observer passes through Assessment and releases automatically on its
verdict tick; skipped code does so after its green gate. Non-code retains its immediate completion
policy when no observer owns the decision. Unreadable routing context refuses release.

The observer records the decision; the dispatcher performs it: merge and `assessment -> done` for an
accept, a new worker round and `assessment -> in_progress` for a rework, `assessment -> blocked` for
a reslice.

```bash
python3 -P -m ummanu task decide --role observer --ref PROJECT-N \
  --kind accept --reason-file REASON.md --request-id REQUEST_ID
```

`--kind` is `accept`, `rework` or `reslice`; the reason is required. Only the observer decides, and
only about a card whose project an open sprint reserves; otherwise it is refused.

A Blocked card takes a `rework` decision too, under the same reason, redaction, request-id replay and
repeated-blocker rules. It is bound to the card's last move into Blocked (`blocked_visit`), and the same
write moves the card Blocked -> Ready as the observer; the next claim opens a worker round on it (see
[Return from Blocked](attempts.md#return-from-blocked)). `accept` and `reslice` on a Blocked card, and any decision
on a card in neither Assessment nor Blocked, are refused with `transition_forbidden`.

A move out of Assessment carries the decision it performs: `accept` releases a merged code card to
Post-merge CI, or finishes a release without a merge in Done; `rework` → In progress;
`reslice` → Blocked. A `--decision` the card's audit does not hold since
it entered the column, or paired with the wrong destination, is refused whoever passes it. The
dispatcher must carry a decision: its ordinary release or move to In progress without `--decision` is refused.
The finite automatic code release described above supplies accepted gate policy and rechecks actual
no-observer routing, report and verdict facts; a general move without a decision gains no exception.
Also refused are `assessment -> ready`, `-> validate` and `-> issues`. The PO is not bound by this: its escape hatch
is `assessment -> done`, `-> ready`, `-> issues` or `-> blocked`, and on a card of a sprint that holds
its project it carries `--sprint-override` and a reason.
`assessment -> blocked` takes no decision from anyone (steward escalation and dispatcher failures).
`assessment -> review` takes none either: the dispatcher's [targeted review round](#targeted-review-round)
after a base-only move.
The observer takes no exit out of Assessment at all, even with a matching decision; its authority is
`task decide`.

A release lands one exact commit: the reviewed SHA, or the SHA the gate attested when no reviewer
ran. A pull request is merged with `--match-head-commit`, so a commit pushed to its branch after the
last gate read makes GitHub refuse the merge. A project without GitHub CI has that SHA itself pushed
to the integration base, whatever branch the worker left checked out.

A merge survives a crash or a lost answer. The dispatcher records the SHA it is about to land
(`release_merge_intent`) before it asks the remote. A merge command that failed, and every later release
tick of that SHA, on either path, first asks whether it landed: on GitHub, whether a pull request of the
card branch merged exactly that SHA into the integration base; for a push, whether `origin/<base>`
contains it. If so the release goes on to its post-merge watch without a new gate run or a second merge.
While the remote does not say, or a GitHub merge step fails without an answer (a network error, a rate
limit, a 5xx), the card stays in Assessment and the release is repeated on the next tick;
`UMMANU_GATE_TRANSPORT_MAX_ATTEMPTS` unanswered attempts move it to Blocked.

A `gh pr merge` that succeeds is not a merge yet: with a merge queue it only queues the pull request.
The watch opens once GitHub reports the pull request merged. Until then the card stays in Assessment,
without a new gate run or merge command, for at most `UMMANU_POST_MERGE_CI_CEILING_SECONDS`; then it goes
to Blocked with `merge not landed`, although a queue may still merge it.

A production runtime refused once the merge has landed, or a failed refresh of the production checkout after
a push, keeps the watch: that tick is degraded and names the failure, and the release goes on with the
next tick. That release does not refresh the checkout again, nor at all when the runtime was refused
before a landed merge was replayed; the next release or `ummanu upgrade` moves the checkout.

A release the dispatcher cannot carry out (merge rejected, or pre-merge re-check red while parked)
takes the card to Blocked with the failure; an infrastructure red of that re-check is
[rerun](attempts.md#rejected-shas-and-gate-infrastructure-reruns) first. Deciding again on a partly failed release is a separate
card.

`ummanu task move` is the one transition writer. Steward report cards, steward signals and retro
Done retention go through Ummanu's TaskReader/TaskWriter adapters with the same audit and sprint
guards. `--target` is an alias of `--to`.

```bash
python3 -P -m ummanu task list --project PROJECT
python3 -P -m ummanu task show --ref PROJECT-N
python3 -P -m ummanu task list --sprint sprint:ID
python3 -P -m ummanu task create --role po --project PROJECT --type code \
  --title TITLE --state ready --head codex-sol-high --sprint sprint:ID
python3 -P -m ummanu task archive --role po --ref PROJECT-N \
  --reason-file REASON.md --request-id REQUEST_ID
python3 -P -m ummanu task edit --role po --ref PROJECT-N \
  --body-file SPEC.md --head codex-terra-high --review-head claude-opus-high
python3 -P -m ummanu task create --role po --project PROJECT --type code --title HOTFIX \
  --sprint sprint:ID --sprint-override --sprint-override-reason-file REASON.md
```

`create` accepts `--description` or `--body-file`, plus dependency, workspace and routing fields.
With `--sprint`, the sprint must be open and the project one of its reservations (a closed sprint and
an unreserved project are separate errors, both before any backend write). Without it, only the PO
creates an execution task (see [Cards outside a sprint](tasks.md#cards-outside-a-sprint)); for other roles it
requires `--sprint`. `--priority` is rejected. Execution tasks are created in Ready; worker, reviewer, retro
and steward roles create only proposals in Issues, which a PO triages to Ready. The steward's one other
create is its report card In progress (research, a slug, no sprint); a steward proposal is refused in
any other column (`role_forbidden`) or with a sprint on a reserved project (`sprint_write_forbidden`),
as a retro proposal is, and its audit names the steward as the creator.

Without `--ref`, `task create` allocates `PROJECT-N` from the project's board-wide high-water mark
over open and closed cards. Any reference, allocated or given, is checked as unclaimed before it is
written; an archived card holds its reference for good. Allocation, staging and the backend create
are one locally serialized operation. The pending audit records the chosen reference and, once
returned, the backend task id; a recovered pending create verifies and repairs only that recorded
backend id. A pending create without a recorded id is not adopted or repaired automatically.

`--codex-mode` is valid only for a worker profile on a `codex` adapter, and its only value is `tui`:
every Codex head is one interactive session. `exec` is rejected before the board is touched, a head
profile naming it fails registry validation, and a card read or restored with it carries no launch
mode.

`archive` closes an execution task and removes it from active listings without deleting board
history. PO-only, non-empty reason, append-only audit, idempotent through `--request-id`. Cards in
In progress, CI, Review, Validate or Assessment, with an active claim, or with live dispatcher work are rejected
(`live_work`), and the refusal names `task cancel`. A card archived from Done stays a satisfied
dependency; from any other column it is not Done and unblocks nothing. An archived card takes no
`task complete`, `task handover` or `task move` (`transition_forbidden`) and no `task claim`
(`claim_conflict`); a repeat of one committed before the archive still replays. `archive` cannot close a Product or
Issue (use `ummanu issue close`).

```bash
python3 -P -m ummanu task cancel --role po --ref PROJECT-N --reason-file REASON.md --request-id REQUEST_ID
```

`cancel` ends a card that is not Done, of any type, in Issues, Ready, In progress, CI, Review, Validate,
Assessment or Blocked. The PO cancels any card; the observer only a card of its own sprint, under the
[identity guard](sprints.md#the-sprint-guard); every other role is `role_forbidden`. A Done or archived card, a
Product and an Issue are `transition_forbidden`. The reason must be non-empty. One operation,
`cancel_card` (`dispatch/card_cancel.py`), runs in the command under one 20 s allowance that bounds
every lock wait, board statement and journal write:

1. it takes the dispatcher tick lock, then the card's effect lock;
2. it records the heads the card's dispatcher record names in the card's cleanup intent, then stops the
   worker, the reviewer and any unresolved launch through the stop reconciliation uses, saving each
   stop receipt on the record as it lands; CI/Review withdrawal then audits a move to Blocked,
   with operator-stop taxonomy and no restart charge;
3. it archives the card in one transaction: the claim settled, a `[cancel]` comment with the reason, and
   one `cancelled` audit event carrying the actor, the role, the reason, the column the card left, the
   claim and the runs stopped;
4. it requests workspace disposal through the cleanup journal's `archive` intent, as `archive` does;
5. it removes the card's dispatcher record;
6. with both locks released and outside the allowance, it closes the card's own pull request.

Step 6 closes, unmerged and with a comment naming the cancel or the successor and the reason, each pull
request the gate recorded as its own for this card (`dispatch/card_pull_request.py`), after checking that
its head is still `pipeline/<ref>` of the same repository. The branch is kept. The result lists each one
under `pull_requests` with its `number`, `branch` and `state`: `closed`, `merged`, or `not_closed` with a
`reason`. Step 6 never fails the cancel: GitHub that does not answer within 20 s a command or refuses
gives `not_closed`, and so does an open pull request of the branch the gate has no record of opening; a
null `number` means the branch could not be checked. A repeat of the request id tries again and leaves a
closed pull request as it is.

An archived card is never claimed or adopted again. A refusal before step 3 archives nothing. An
allowance spent on a held lock, in any step, is `card_busy` and names the lock file and the processes
`/proc/locks` lists as holding it; before step 3 it also says whether heads were asked to stop. A head
stop the runtime does not confirm is `head_stop_unconfirmed` and names the run and the runtime's
reason; the record and the cleanup intent keep the heads. After step 3 has committed, a held lock or a
failure answers that the card is archived and that steps 4 to 6 are still pending (`card_busy` with
the holder, `cancel_pending` with the failure). An allowance spent while step 3's transaction is being
written is `card_busy` saying that the outcome is unknown, since its commit may have landed. A repeat of
the request id replays the committed cancel and finishes steps 4 to 6, or settles an unknown outcome.
A wait card that still waits keeps its
`cancelled` delivery instead ([Wait cards](tasks.md#wait-cards)).

```bash
python3 -P -m ummanu task supersede --role po --ref OLD --by NEW --reason-file REASON.md --request-id REQUEST_ID
```

`supersede` replaces OLD with its successor NEW. The PO supersedes any card; the observer only when
OLD and NEW are both cards of its own sprint (OLD under the identity guard, a NEW of another sprint or
of none `role_forbidden`). It is `cancel` of OLD through the same `cancel_card` steps, with three more
effects in step 3's transaction: every open dependent of OLD (a card not Done whose `blocked_by` names
it) has OLD replaced by NEW in its `blocked_by`, NEW records that it supersedes OLD, and the audit event
on OLD is `superseded`, naming NEW and each dependent's new `blocked_by`; the comment's marker line is
`[superseded by NEW]`. Before anything is stopped or written, and again inside that transaction, it
refuses a NEW that is missing (`not_found`), equal to OLD, a Product or Issue, archived, Done or
already the successor of another card (`validation`), a repoint that would make NEW wait for itself
directly or through a `blocked_by` chain (`dependency_cycle`, naming the chain), an OLD that is Done,
archived, a Product or an Issue (`transition_forbidden`), and an OLD wait card that still waits, which
`cancel` ends instead (`transition_forbidden`). Every refusal and lock refusal of `cancel` applies;
the repoint is in the archive transaction, so "nothing was archived" means nothing was repointed. A
repeat of the request id replays.

`edit` replaces a card's spec in place: `--title`, `--description`/`--body-file` (full new text),
`--head`, `--review-head`. PO, dispatcher and observer may edit; an ordinary card is editable only in
Issues, Ready or Blocked (an active card goes through preempt and requeue), and every other column is
`edit_forbidden`. A Product or Issue is edited with `product edit` or `issue edit`, never with `task
edit` (`edit_forbidden`, `role_forbidden` for the observer). The `edited` audit event records
old and new digests; past text is recoverable from the checkpoint's board export history. Comments
are the dialogue of an attempt; the spec lives only in the description.
