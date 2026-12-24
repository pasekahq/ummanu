# Protocols

`--instance` accepts either an instance directory or a direct path to `instance.yaml`. The instance
holds installation configuration and the portable checkpoint in `state/`; the data directory holds
local mutable and derived runtime state. Live-root commands resolve an omitted `--instance` from
`UMMANU_INSTANCE`, otherwise existing `~/ummanu-data/instance`; an absent default is refused without
creating it. An explicit flag wins. Installation/recovery host provisioning still requires its
explicit `--instance-dir` destination. Host bootstrap without `--empty` does not consume a live root.

Task commands `decide`, `move` and `archive` accept a single source: literal `--reason TEXT`, UTF-8
`--reason-file PATH`, or the supported `--body-file PATH` reason input. A literal that names a file
stays literal. Conflicting sources and abbreviated flags are refused before writes. Existing lifecycle
rules decide when a non-empty reason is required. `task repair-references-apply`, `task handover` and
`task cancel` require either `--reason` or `--reason-file`; `pause` accepts those same exclusive sources.
Ordinary body-file commands and `--sprint-override-reason-file` retain their separate meanings.

`task list --sprint sprint:ID` includes archived cards of that sprint, even after it closes, with normal
normalized fields and optional state/project filters. It reads all rows and batched metadata without
reopening the sprint. The CLI opts into `TaskReader.list(include_archived=True)` for `--sprint`.
Ordinary reader calls, including internal sprint-scoped reads, sprint event links and close targets,
remain active-only; closure and recovery keep their existing frozen target set.

## Files

| File | Sections |
| --- | --- |
| [Installation](protocols/installation.md) | [Checks and host ownership](protocols/installation.md#checks-and-host-ownership), [Connecting a project](protocols/installation.md#connecting-a-project), [Secrets](protocols/installation.md#secrets) |
| [Tasks](protocols/tasks.md) | [Tasks](protocols/tasks.md#tasks), [Products and issues](protocols/tasks.md#products-and-issues), [Card protocol address](protocols/tasks.md#card-protocol-address) |
| [PO](protocols/po.md) | [PO delegation](protocols/po.md#po-delegation), [Owner events and the bell](protocols/po.md#owner-events-and-the-bell), [The sprint's PO session](protocols/po.md#the-sprints-po-session-and-productions), [Standing owner decisions](protocols/po.md#standing-owner-decisions-on-a-sprint) |
| [Delivery](protocols/delivery.md) | [Receipt names](protocols/delivery.md#receipt-names), [Seed and integration base](protocols/delivery.md#seed-and-integration-base), pull requests, publishing, [Candidate history](protocols/delivery.md#candidate-history) with retries, provider failures and parked decisions |
| [E2E](protocols/e2e.md) | [The e2e stage](protocols/e2e.md#the-e2e-stage), its run budget and the stage after merge |
| [Sprints](protocols/sprints.md) | Creating, running and closing a sprint, post-merge CI, the observer fence, [the sprint guard](protocols/sprints.md#the-sprint-guard), task writes and the audit |
| [Attempts](protocols/attempts.md) | Rejected SHAs, blockers, routing telemetry, outcome ledger, phase cost, worker feedback, [code style in packets](protocols/attempts.md#code-style-in-the-worker-and-review-packets), worker retention |
| [Dispatcher](protocols/dispatcher.md) | [Codex fan-out policy](protocols/dispatcher.md#codex-provider-internal-fan-out-policy), [Production dispatcher](protocols/dispatcher.md#production-dispatcher), [Pause](protocols/dispatcher.md#pause) |
| [Memory](protocols/memory.md) | [Memory](protocols/memory.md#memory), [Knowledge](protocols/memory.md#knowledge) |
| [Pipeline reads and runs](protocols/pipeline-reads.md) | [Reading](protocols/pipeline-reads.md#reading-the-pipeline), [Running](protocols/pipeline-reads.md#running-the-pipeline), [Opening and watching a sprint](protocols/pipeline-reads.md#opening-and-watching-a-sprint), what became of a request |
| [Web](protocols/web.md) | [Serving locally](protocols/web.md#serving-the-pipeline-locally), [The guarded front](protocols/web.md#publishing-the-pipeline-the-guarded-front) |
