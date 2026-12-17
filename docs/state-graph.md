# Persistent State DAG and workflow execution

## The State DAG in detail

AItelier provides a **State DAG** for long-lived goals, revisioned acceptance
contracts, dependencies and evidence. The driver (director) chooses a ready goal and
dispatches a native worker or, when one fits, a SkillFlow workflow, which still owns its own
steps, loops, retries and checkpoints.
**A completed worker or workflow attempt produces a candidate, not a verified product capability.**

The MCP/internal-driver tools `state_graph_help`, `state_graph_read` and
`state_graph_write` expose the same typed contracts as `/api/state`. State data
reads require writer authorization. Existing DPE pipelines and task/project UI
remain compatible; legacy tasks are imported only explicitly and never inherit
verified status. See [architecture, usage, trust boundaries and rollout](state-graph.md)
and the [offline real-engine demonstration](../examples/state_graph_demo.py).
The authenticated `send_director_message`, `list_director_messages`,
`acknowledge_director_message`, and `resolve_director_message` State actions provide
project inboxes with durable delivery events; REST exposes the same closed v2
contract at `/api/state/director-messages/<action>`. The v2 lifecycle distinguishes
explicit-inbox `transient` deliveries from `standing` guidance that remains in a
bounded, redacted PostCompact recovery projection until resolved. Existing v1 rows
migrate as transient without losing their message, delivery, event or idempotency audit.
The [State Project frontend and migration preparation guide](state-project-ui-migration.md)
covers project DAG browsing, exact-run graph versions, protected historical references
and held shadow migration rehearsal.
The [project-first dashboard guide](project-dashboard-ux.md) covers the default State DAG workspace,
separate Runs/Pipelines navigation, readable node badges and actual run history.

### Wait for state changes and onboard another agent

Use `state_graph_read(action="wait_for_state_change", arguments={"project_id":
"my-project", "after": 0, "timeout_seconds": 30})` and persist the returned
`next_after` cursor. Matching durable events return immediately; unchanged state
waits without repeated model-driven queries. Workflow stops and pauses are
reconciled into State observations, with bounded recovery for missed notifications.
A timeout does not stop a worker, and completion never verifies a goal.

Agents can load the MCP prompt `state_graph_driver`, the resource
`aitelier://state/driver-guide`, or `driver_guide` from `state_graph_help`.
Each State project also has a driver notebook made only of entries:
`write_driver_note_entry` / `supersede_driver_note_entry` /
`delist_driver_note_entry` write it (every entry is a rule; in-flight state goes
to the State DAG - attempts, node holds, issues, node priority - and
`force="informational"` is refused), `get_driver_note` returns the index of
current entries (`include_superseded=true` adds retired ones),
`search_driver_note_entries` searches entry assertions and bodies, and
bounded/redacted `search_driver_note_history` plus
`driver_note_history` keep the retired free-text sections readable, so different
directors manage projects in parallel without sharing notes or event cursors. `wait_for_state_change` keeps its
single-project compatibility defaults and adds `filter_mode="any"` for OR-style
waits; `note_after_revision` is retired and refused, because the notebook
revision no longer advances.
See the [agent driver guide](state-agent-driver.md) for external evidence,
cursor scope, ownership and handoff rules.

The [2.0 release checklist](release-2.0.md) separates implemented features
from distribution checks still required before a public release.

### Use State DAG without workflows

Your own director, subagents, CI or proof-checking harness can register an
external attempt, submit a scoped artifact/report and per-criterion evidence,
and verify a node without creating a SkillFlow Run. Workflow and external
attempts share the same acceptance and invalidation rules. External completion
is still only a candidate.

A dedicated authenticated, headless State HTTP/MCP server starts with
`python -m api.state_only --db /absolute/private/state.sqlite` and a configured
`AITELIER_STATE_TOKEN`; it does not import or start SkillFlow, a scheduler,
workspace manager or model registry. The package's install dependencies are not
yet split into a separate minimal wheel. See [the integration/standalone guide](state-external-harness.md)
and [the real own-harness example](../examples/external_harness_demo.py).

Design authors can use [lightweight design search and impact](design-search-impact.md)
to find exact-version candidates, record direct conflicts and inspect affected
bindings. These read-only helpers reuse State revisions/baselines; they do not
introduce a solver, vector database or automatic acceptance.

Callers of the native UI text observation option can follow the
[native UI text facts guide](ui-text-facts.md) for a normal example and its
evidence limits.

## Project UI and migration preparation

The project DAG viewer (an opened project's graph and working notes read publicly, per the owner's ruling of 2026-09-22, note://aitelier/546f3b521eca), exact-run historical graphs, stable source binding,
project/node dispatch holds and reference-only migration support are described in
[state-project-ui-migration.md](state-project-ui-migration.md). The new source
binding can supersede the legacy source_project_id dependency before attempts
exist; historical execution IDs remain intact. The viewer is not a graph editor
and does not automatically migrate or approve existing work.

## External harness / State-only mode

State attempts now support either SkillFlow or your own director/subagent/CI
harness. External attempts have no dummy workflow, execution project or Run.
They use the same versioned contracts and evidence/acceptance rules. See
[external harness integration and the standalone State-only server](state-external-harness.md).
The workflow examples below describe the SkillFlow adapter, not a requirement
for every State DAG user.

## What owns what

AItelier now has an additive, long-lived State DAG layer. It does **not** replace
SkillFlow, the existing DPE configs, legacy task rows, or their UI.

| Layer | Responsibility | Not its responsibility |
|---|---|---|
| State project / node | Goal identity, requirement revision, acceptance contract, dependencies, evidence and acceptance receipts | Workflow step order or retries |
| State attempt | One attempt to satisfy one node revision, with an exact SkillFlow run OR external harness execution identity | A second execution engine |
| SkillFlow | Versioned workflow graphs, claims, steps, retries, loops, checkpoint decisions, cancellation and output production | Declaring a product goal permanently verified |
| Driver agent | Read the frontier, choose a goal and a workflow or external harness, inspect evidence and request verification | Keeping authoritative project state in conversation memory |

SkillFlow's graph can contain cycles. Only the **state dependency graph** is
required to be acyclic. The existing SkillFlow `capability` field is a tool grant;
it is not a verified product capability.

The legacy AItelier `runs.project_id` remains the execution-project key. A new
`state_projects.project_id` is a separate long-lived identity. `source_project_id`
on a state project points to an existing legacy project that owns its canonical
source repository. Each **workflow-backed** attempt receives a separate
`sg-<uuid>` execution project and exact SkillFlow run ID. An external attempt
has neither; it pins its harness/job identity and context instead. No legacy
project/task is automatically converted.

## Issues: observations beside the DAG

A node is an acceptance-bearing goal. A found defect, coverage gap, cross-project
hand-off or open question is an **issue** (`report_issue`, kind
`defect|gap|handoff|question`, optional linked `node_keys`, `source` provenance).
Reporting and `link_issue` never change a node's status, revision, readiness or
the frontier, and issues are never dispatched. `link_issue` ADDS the requested
`node_keys` to the issue's current links (an empty list keeps them all; at most 20
effective links). Only an explicit strict boolean `replace_existing=true` (default
false) makes `node_keys` the exact new set, removing every other link (an empty
list then clears all); the response and `issue_linked` event carry the effective
set and the intent. `expected_version` and OPEN-issue checks apply in both modes.
Investigation narrative lives in the issue body, not in a node goal (revising a
goal invalidates dependents).

`resolve_issue` is terminal and must name what absorbed the issue:
`absorbed` (a node revision created after the report), `promoted` (a node created
after the report), `duplicate` (another issue, or an existing node), `fixed` (an
existing verified acceptance receipt in this project, named with its exact
artifact) or `rejected`.
`start_issue_work` gives an OPEN issue a work item (`issue.<issue_id>`, column
`state_nodes.issue_id`): a node outside the DAG with no dependencies that nothing
may depend on, listed under `issue_work` by `get_graph` and `project_overview`
instead of under `nodes`, and never on the `frontier`. It is claimed, attempted, evidenced
and verified like any node; `verify_node` on it resolves the issue as `fixed`
with that receipt in the same transaction. While it is live, `resolve_issue`
refuses; supersede it first.
`get_node` returns the node's `open_issues`; `project_overview` returns
`issue_counts` and per-node `open_issue_count`. An open defect linked to a VERIFIED
or CANDIDATE node is reported in `contradicts_acceptance`. Storage:
`state_issues` + `state_issue_nodes` (`core/state_issues.py`).

## Facets

Nodes carry a `facet` (design / contract / test / content / integration) and the
engine refuses a dependency edge that points at an implementation instead of a
contract or design fact — a `content` node is VERIFIED against its dependencies'
contracts, and real implementations compose only in `integration` nodes. Unfaceted
nodes are legacy and exempt, so a graph migrates one chain at a time; `facet_lint`
lists every violation with the fix. Rules, rationale and the migration recipe:
[design/state_facets.md](../design/state_facets.md).

## State and validity

Persistent node statuses are `OPEN`, `CANDIDATE`, `VERIFIED`, `STALE`, and
`SUPERSEDED`. `ready`, `blocked`, `in_progress`, and `closed` are **derived
readiness**, not workflow steps stored on a node.

A node is ready when its dependencies have current acceptance receipts and it
has no active attempt. Frontier responses are bounded, ranked summaries. Pull
`get_node` for the chosen goal's full contract, dependency receipts and recent
attempts; do not load every report into each agent context.

Each requirement change creates an immutable revision. Changing the goal,
contract or dependency list invalidates the node and all transitive dependents.
New evidence that corrects an accepted observation also invalidates those facts.
Historical evidence and receipts remain available. A superseded node is not
silently reopened; create a replacement and explicitly revise dependent edges.

A parent does not become verified just because its children are verified. Its own
integration/acceptance checks still apply. An acceptance is scoped to:

- exact node revision and contract hash;
- exact dependency acceptance-receipt snapshot;
- exact attempt and execution provenance (SkillFlow run/graph pin, or external harness identity/final observation);
- exact candidate Git commit or output-bundle digest;
- the latest passing evidence for every contract criterion.

This is version-scoped engineering assurance, **not a mathematical proof** and
not a permanent claim about every later source commit. Arbitrary Git edits do
not automatically revise a State DAG node. A driver must record changed
requirements/dependencies and obtain fresh validation for changed artifacts.

## Workflow-backed attempts: completion is only a candidate

The supported lifecycle is:

```text
ready goal → reserved intent → launching → bound SkillFlow run
                                   │             │
                        unknown outcome     running / paused
                                                 │
                                  completed and operations quiet
                                                 │
                                              candidate
                                                 │
                         all required scoped evidence passes
                                                 │
                                              VERIFIED
```

A failed workflow keeps its history and allows a new attempt. A paused workflow
stays active. A workflow that died on its turn or output budget also keeps its
run branch and its staged, unpromoted draft; `reconcile_attempt` and
`get_attempt` report both as `relay_inventory`: every staged regular file
with its sha256 (symlinks are neither listed nor copied) and a `digest` over
branch head + manifest. `start_attempt` with `continue_from=<failed attempt
id>` **relays** that attempt: the new run's worktree is based on the failed
branch head (`run_isolation_requests`), exactly the listed files are copied by
manifest — re-hashed, refused if any changed — and seeded into the new run's
staging on the step's first execution, and the seed carries a `relay` section so the agent finishes instead
of re-grounding. A relay is refused unless the failed attempt targeted the same
node revision, contract hash, dependency snapshot and workflow, and unless its
branch head still exists; `relay_digest=<the digest read>` is required and the
relay is refused — its reservation retired — if the branch or draft moved since
the director read it. It is an
explicit, recorded decision
(`attempt_relay_prepared`) taken after inspecting the draft — not a retry. Unknown engine state, missing graph history, or admitted operations
never count as completion. An old attempt that completes after its inputs changed
is superseded, not applied to the new goal revision.

`request_key` is an idempotency key **within a node**. Reusing the same request and
payload returns the same attempt; reusing it with different arguments is an
error. A new request key means a genuinely new attempt, not a network retry.
Only one active attempt per node is supported in this version.

A launch intent is saved before calling the existing `start_config_run` path.
The exact execution-project key permits recovery when the run was created but
its response was lost. A launch with no observable result is held as `unknown`;
recovery does not blindly dispatch another worker. `retire_reservation` only
retires a still-undispatched `reserved` intent. It cannot pretend a launching,
unknown, running or paused worker has stopped. An uncertain launch without a
recoverable run needs operator investigation; there is deliberately no
force-reset command that assumes effects have ended.

The source/seed/output/driver contract is pinned before dispatch. Later edits to
a current config manifest cannot redirect an old attempt's artifact lookup.
For a code-backed dependency, its accepted commit must be present in the source
ancestry before launching, and in the actual candidate ancestry before acceptance.
A separately validated feature branch may therefore need integration before a
code-dependent goal can use it. Squash/cherry-pick equivalence is not guessed.

## Trust boundary for evidence

`record_evidence` is an **authorized verifier attestation**. The verifier supplies
a report reference, a SHA-256 of the report, an exact artifact identity and a
`pass`, `fail`, or `skip` verdict. The service validates the scope, contract,
latest-attempt identity and completeness. It does not execute an arbitrary
command contained in the report or infer a pass from model prose.

Evidence records retain the authenticated service actor as `reviewer`; new
`evidence_recorded` events also expose the same value as `actor`. The optional
`director_identity` command field identifies a self-declared recording director
when several directors share credentials. It is stored separately and never
changes authorization, reviewer provenance, report bytes, or review independence.
It must be nonempty text of at most 320 characters without control characters;
malformed values refuse before reconciliation or report retention. Omission or
null preserves legacy evidence hashes and duplicate behavior. Historical events
are unchanged: use their `reviewer` when `actor` is absent and treat an absent
identity as unknown. Consumers can compare an explicitly supplied identity for
own-versus-other views, while retaining other directors' events in the result.


This version does not cryptographically establish that a remote verifier told
the truth, fetch arbitrary report URLs, or run every test from an uploaded JSON
file. Keep verifier credentials controlled, use real test/review reports, and
retain their immutable bytes in an evidence store. A false attestation from an
authorized writer is outside this trust boundary. Do not treat an agent's
`done` message, a passing process exit alone, or `skip` as a passing criterion.
The offline demo below really runs its tests, including an intentional failure.

The transport derives reviewer identity from the authenticated request or the
internal driver's owner. A body cannot override `reviewer`. A state project's
graph and its working notes become readable by anyone once the project is opened
(the owner's ruling of 2026-09-22, `note://aitelier/546f3b521eca`); every other
state project stays private to authorized writers, and an unopened project is
refused exactly like an absent one. There is not yet a separate per-state-project
ACL or a distinct cryptographic verifier role. Normal host writer authority is
therefore administrative authority over this state graph.

## Driver interfaces

External MCP and the internal MetaAgent expose the same three tools:

1. `state_graph_help()` returns the exact argument schemas and trust boundary.
2. `state_graph_read(action, arguments)` performs a finite typed query.
3. `state_graph_write(action, arguments)` performs a finite typed command.

These are explicit allowlists, not reflection, SQL, filesystem or shell RPC.
Unknown actions, extra fields and incorrect argument types are rejected.
MCP domain errors use `isError: true`. State-data MCP reads require writer
authorization even though other legacy metadata reads may be public.

Read actions include `get_driver_note`, `driver_note_index`,
`search_driver_note_entries`, `get_driver_note_entry`, `check_driver_note_index`, `get_driver_guide_section`,
`driver_note_history`, `search_driver_note_history`, `list_director_messages`,
`list_projects`,
`get_graph`, `get_node`, `frontier`, `events`, `wait_for_state_change`,
`get_attempt`, `list_attempts`, and `evidence`.

Over MCP the whole `state_graph_read` tool demands the writer verdict, so an
anonymous MCP caller gets none of these; the REST table
(`core.state_commands.PUBLIC_READS`, below) is what decides which of them an
anonymous REST visitor may read.

Write actions: `create_project`, `add_nodes`, `revise_node`, `split_node`,
`supersede_node`, `start_attempt`, `start_external_attempt`, `report_external_attempt`,
`recover_attempt`, `reconcile_attempt`,
`retire_reservation`, `record_evidence`, `verify_node`, `import_tasks`, and
`write_driver_note_entry`, `supersede_driver_note_entry`, and
`delist_driver_note_entry`. `update_driver_note` is retired: it is refused on
every transport with an error that names `write_driver_note_entry`.

The MCP prompt `state_graph_driver` describes the intended loop. Workflow
completion is observed by the driver using `reconcile_attempt`; this version
does not add an autonomous project-planning scheduler or auto-acceptance hook.
State inspection/planning remains available without composing a working
SkillFlow executor; only execution and acceptance operations require it.

### Project-scoped driver notes

Each State project owns one notebook made only of entries (owner ruling
2026-10-06). The two free-text sections it used to have, `permanent` and
`temporary`, are closed: `update_driver_note` is refused with an error that names
`write_driver_note_entry`, and `get_driver_note` returns no section text. The
text they held is not deleted: `driver_note_history` and
`search_driver_note_history` still read every committed section revision.

Every entry is a rule (owner ruling 2026-10-06). In-flight state does not go
into the notebook: `write_driver_note_entry` and `supersede_driver_note_entry`
refuse `force="informational"` (HTTP 422 on REST, an MCP error) with a message
that points at the State DAG, and nothing is coerced to `in_force`. Record
in-flight state where State already owns it: run IDs, worker/worktree ownership
and status on the attempt (`start_external_attempt` / `report_external_attempt`,
or `start_attempt`); a node that must not be dispatched with `set_node_hold`;
hand-offs, blockers and questions with `report_issue`; queue order with
`set_node_priority`. Informational rows written before the ruling stay in the
database and stay readable, and may be superseded by an `in_force` successor or
delisted. Every entry write records the authenticated actor plus a
caller-supplied director identity.

#### Index mode: the notebook lists assertions and stores bodies by address

A notebook that can only grow is a cliff, not a brake. One project's former `permanent`
section reached 99,730 of its 100,000-character limit because the only described
way for a ruling to expire was "replaced in place by a newer one" and nothing
executed that sentence; the next write would simply have failed.

`write_driver_note_entry` therefore takes a SHORT assertion plus a body and
returns an address (`note://<project_id>/<12 hex>`). The assertion is capped at
200 characters and over-cap writes are REFUSED - never truncated, never accepted
and failed later on read. `get_driver_note` returns the index (one line and one
address per current, listed entry) plus `entry_count`, `listed_count`,
`delisted_count`, `superseded_count` and `revision`; bodies are never part of that
payload and are fetched with `get_driver_note_entry`.

`get_driver_note` and `driver_note_index` hide superseded entries by default.
`include_superseded=true` adds them (each carries `superseded_by`);
`include_delisted=true` adds delisted ones. The counts are project-wide and do not
depend on the flags: `superseded_count` is the number of superseded entries the
default hides, `delisted_count` the number evicted from the index.
`driver_note_index` applies `limit` after the filter, so `truncated` means more
entries match the same filter.
Both responses put the counts and `index_count` (lines in this list) BEFORE the
list, and every line carries its position `i` (0-based), so a reader holding a
truncated copy can see how many lines it did not get.

`search_driver_note_entries` searches entries rather than retired section text.
Arguments: `project_id`, `query` (Unicode case-insensitive literal, at most 500
characters, matched against the assertion AND the body; empty lists every entry
the filters admit), `limit` (1-100, default 20), `after` (the `next_after` entry
id of the previous page), `excerpt_chars` (64-1000, default 320),
`include_superseded` and `include_delisted` (both default false). Each hit
returns `address`, `entry_id`, `force`, `lifecycle`, `superseded_by`, `listing`,
`assertion`, `matched_in` (`assertion` and/or `body`) and a bounded, redacted
`excerpt` of the body when the body matched, otherwise of the assertion. Hits are
ordered by `(created_at, entry_id)`; creation time is immutable, so `after` is a
stable cursor. The page carries `truncated` and `next_after` (null on the last page). It has the same
visibility as `driver_note_index`.

An index line carries the assertion AND its status, not a topic: `[in force]` or
`[superseded -> <address>]`, plus an optional `[landed: ...]` marker. Landed and
in force are separate fields on purpose - a rule that has been implemented in
three places is still a rule.

Two retirement channels, and neither deletes a body:

* `supersede_driver_note_entry` - a successor exists. The old address keeps a
  tombstone naming the successor and its body stays readable.
* `delist_driver_note_entry` - no successor. The entry leaves the index because
  reading it can no longer change a decision. The reason is stored with the
  entry, the body still resolves at its address, and `delisted_count` reports how
  many entries left, so a short index cannot hide how much was evicted. Use it
  for an obsolete rule (its mechanism is gone, or it was merged into another
  entry - name that address in the reason) and for superseded tombstones.

Database triggers block deleting an entry and block changing a stored assertion,
body or creation time, so retiring is provably not rewriting.

Every `note://` address in an entry (and in retired section text) must resolve.
`check_driver_note_index` reports dangling addresses, entry writes citing one
are refused, and `scripts/check_driver_note_index.py <state.sqlite> [project...]`
exits 1 when any address dangles, 0 when none do and 2 when the check itself
could not run.

The note is context, not another source of goal truth. State nodes, attempts,
evidence and acceptance remain authoritative. Project IDs isolate note contents,
revisions and wait events, so separate directors may manage separate projects.
`filter_mode="any"` wakes a wait when any selected node or attempt changes.
`note_after_revision` is retired: entry writes emit `driver_note_updated` events
and do not advance the note revision, so a wait given it is refused with an
explicit error instead of hanging. The default
`filter_mode="all"` preserves the earlier combined-filter behavior.

### Example: create and decompose a project

First use the existing project-list interface to identify the canonical source
project. Replace `existing-source-project` below with its exact legacy ID.

```json
{"action":"create_project","arguments":{
  "project_id":"shrimp-state",
  "title":"Shrimp game",
  "source_project_id":"existing-source-project"
}}
```

Create dependencies in one transaction, including forward references:

```json
{"action":"add_nodes","arguments":{
  "project_id":"shrimp-state",
  "nodes":[
    {"key":"monthly-actions","goal":"Each player can plan two bounded monthly actions",
     "dependencies":["proficiency"],
     "acceptance":[
       {"id":"budget","kind":"test","description":"Reject a third action without double charging"},
       {"id":"coop-month","kind":"integration","description":"All same-month encounters finish before advancing"}
     ]},
    {"key":"proficiency","goal":"Progress is saved independently per player and training target",
     "dependencies":[],
     "acceptance":[
       {"id":"persistence","kind":"test","description":"Save/load preserves exact progress and overflow"},
       {"id":"review","kind":"review","description":"Source, failure cases and report are reviewed"}
     ]}
  ]
}}
```

Query the compact selection surface:

```json
{"action":"frontier","arguments":{"project_id":"shrimp-state","limit":10}}
```

Then pull `get_node` with `project_id` and `node_key` for full context. Unknown,
self-referential, duplicate, cross-project or cyclic dependencies roll back the
entire command. `split_node` adds children and revises the parent's dependency
list atomically while retaining the parent's acceptance contract.

### Launch, reconnect and observe

Use `list_pipelines` to select an appropriate existing, **seeded** workflow.
For example, `coding_impl` accepts an approved plan and has its existing code and
test execution; a self-contained generated workflow can also be selected.

```json
{"action":"start_attempt","arguments":{
  "project_id":"shrimp-state","node_key":"proficiency",
  "expected_revision":1,"workflow":"coding_impl",
  "request_key":"proficiency-attempt-1",
  "instruction":"Implement the goal and its explicit acceptance cases. Do not change unrelated gameplay."
}}
```

Keep the returned `attempt_id` and `run_id`. Use existing `wait_for_run`, trace,
output and checkpoint tools for the workflow. The state launch bridge always
attaches the existing driver with `auto_approve=False`; it never answers a human
checkpoint. SkillFlow still determines graph/checkpoint semantics: review gates
must be declared on actual workflow transitions, not assumed from a final step's
name.

After context loss or a lost response, use `get_node`/`list_attempts` and then
`recover_attempt` with the exact attempt ID. Do not invent another request key.
`reconcile_attempt` observes the current run and derives an artifact for a
completed, quiet candidate. For code, the run-owned tree must be committed and
clean. This version supports 40-hex SHA-1 Git commits; SHA-256-format Git repositories
are retained with an explicit unsupported-format message, not misread as output bundles. For output-only work, the declared output step must contain a nonempty,
bounded set of regular files; symlinks and missing artifacts are refused.

Some existing DPE graphs require finalized meta-conversation outputs in the
execution project's workspace. A fresh node attempt does not fabricate those
outputs or mark them approved. Such a workflow is refused with a prerequisite
message. Use a self-contained seeded workflow for node delivery, or prepare its
real producer artifacts through the existing supported pipeline path. The
legacy DPE entry flow remains available unchanged.

### Record real evidence and accept

Replace placeholders with the exact candidate artifact and actual report digest:

```json
{"action":"record_evidence","arguments":{
  "attempt_id":"attempt-REPLACE",
  "evidence_id":"proficiency-persistence-check-1",
  "criterion_id":"persistence","verdict":"pass",
  "artifact":"EXACT_CANDIDATE_GIT_SHA_OR_BUNDLE_DIGEST",
  "report_ref":"immutable-evidence/proficiency/persistence.json",
  "report_sha256":"EXACT_64_HEX_SHA256_OF_REPORT",
  "detail":"Real persistence test report; no skipped cases."
}}
```

Record the required review separately. Then:

```json
{"action":"verify_node","arguments":{
  "project_id":"shrimp-state","node_key":"proficiency",
  "expected_revision":1,"attempt_id":"attempt-REPLACE"
}}
```

Missing/failed/skipped criteria, a wrong artifact, a stale requirement or
dependency receipt, or a superseded attempt prevents acceptance. A newer
attempt supersedes old candidates for acceptance purposes. Verification retries
with the same evidence are idempotent. A new correcting evidence record is
append-only and invalidates previous acceptance; it does not erase the first
failure.

### Change requirements

```json
{"action":"revise_node","arguments":{
  "project_id":"shrimp-state","node_key":"proficiency",
  "expected_revision":1,"reason":"Owner changed the growth rule",
  "goal":"Updated progression rule with explicit revised scope"
}}
```

This creates revision 2 and marks dependent facts stale. A late completion from
revision 1 cannot certify revision 2. Use `events` with `after` and `limit` for an
incremental audit view, not a full transcript dump.

## REST and SDK

Reads of the State DAG are PUBLIC: an anonymous visitor may read the graph, the
nodes, the acceptance criteria, attempts, evidence, issues, design records, the
frontier, and — since the owner's ruling of 2026-09-22 ("let's open up the
working note for public projects too") — the driver's working notes
(`get_driver_note`, `driver_note_history`, `search_driver_note_history`,
`get_driver_note_entry`, `check_driver_note_index`, `driver_note_index`,
`search_driver_note_entries`). The
director mailbox (`list_director_messages`), the driver guide and the
event/long-poll plumbing stay writer-only.

Public is ANDed with project privacy: every note read names a `project_id`, and
`core.state_commands.execute` refuses an anonymous read of a project nobody
opened — with a refusal byte-identical to a project that does not exist, so a
refusal is never an existence oracle.

The classification is ONE table, `core.state_commands.PUBLIC_READS`, and the
default is DENY: a read action that is not listed is private, INCLUDING one added
later. `api/state_http` declares, ON EACH ROUTE, the action that route serves, and
ONE router-wide guard derives the class from that table (a read of a private
action is refused with a read-worded 403 before its body is parsed). There is no
per-route dependency to attach and none to forget: a route that declares nothing
— including one added later — is REFUSED. Writes still require the writer verdict
on `/commands/{action}`. MCP's external token is not automatically a REST admin
token; use the host's supported authenticated channel for each transport.

```text
GET  /api/state/schema                                                 writer-only
GET  /api/state/projects                                               public
GET  /api/state/projects/{project_id}                                  public
GET  /api/state/projects/{project_id}/frontier?limit=30                public
GET  /api/state/projects/{project_id}/overview                         public
GET  /api/state/projects/{project_id}/run-summary                      public
GET  /api/state/projects/{project_id}/nodes/{node_key}                 public
GET  /api/state/projects/{project_id}/attempts                         public
GET  /api/state/projects/{project_id}/references                       public
GET  /api/state/projects/{project_id}/issues                           public
GET  /api/state/projects/{project_id}/issues/{issue_id}                 public
GET  /api/state/attempts/{attempt_id}                                  public
GET  /api/state/attempts/{attempt_id}/detail                           public
GET  /api/state/runs/{run_id}/owners                                   public
GET  /api/state/projects/{project_id}/driver-note                      public
GET  /api/state/projects/{project_id}/driver-note/history              public
GET  /api/state/projects/{project_id}/driver-note/history/search       public
POST /api/state/query/{read_action}       JSON body = arguments only
POST /api/state/commands/{write_action}   JSON body = arguments only
```

Seventeen GET routes and thirty-six POST read actions carry the same secret, so
the anonymous verdict has to be enumerated over BOTH shapes. The enumeration is
`tests/unit/test_state_read_visibility.py::TestExhaustiveDoors`, which probes
every action and every GET route read from the mounted app's own OpenAPI
document. It judges by 403 / non-403 rather than 200: a 403 is the door
refusing, and any other code (404, 409, 422) means the request reached the
handler. A route added later is probed by the same loop, so an unclassified
private door surfaces as an unexpected 403 rather than passing unnoticed.


The shared Python implementation is `StateGraphStore`, `StateAttempts`, and
`StateService` in `core/state_*.py`. Libraries require explicit DB objects;
there is no production-default path in these modules. `StateService` adds
standard launch composition and real artifact derivation. Low-level
`StateAttempts.record_evidence` is a trusted integration API, not an untrusted
report verifier.

`import_tasks(project_id, source_project_id)` is an explicit one-time snapshot of
legacy tasks. Original tasks are not deleted or modified. Old completed tasks
become unverified candidates, superseded tasks stay superseded, and dependency
errors roll back the import. Replace imported placeholder criteria with concrete
acceptance requirements and revalidate; old task completion is not evidence.

## Offline demonstration and tests

```sh
python examples/state_graph_demo.py --report /tmp/state-demo.json
pytest tests/unit/test_state_graph.py tests/unit/test_state_attempts.py \
       tests/integration/test_state_graph_entrypoints.py
```

The demo uses temporary SQLite databases, real SkillFlow claims, real Git
commits, and Python subprocess tests. Its first implementation deliberately
fails a test while the workflow completes. The goal remains unverified. A
corrected attempt passes and unlocks the dependent goal. A new driver object
reopens the same state, completes the dependent goal, and an upstream requirement
revision subsequently invalidates its historical acceptance. It makes no LLM,
network, production database or deployment calls.

## Storage, rollout and recovery

The new `state_*` tables are additive and initialized on first state-service
construction. Existing `runs`, `tasks`, SkillFlow tables, task-loop behavior and
public UI are not migrated. This release adds API/MCP/driver access, not a visual
graph editor. State event/revision/evidence/receipt tables reject UPDATE/DELETE
through SQLite triggers; this is integrity protection, not protection from a
privileged operator replacing the entire database.

Keep report bytes outside disposable worktrees. Worktree deletion and branch
integration are separate from goal verification; this feature does not change
the existing reaper or turn a PR creation into a goal acceptance.

Deploy only a reviewed code revision and restart/reload the backend through the
normal deployment procedure. A commit on disk does not prove a running worker
loaded it. Back up the database before deployment; rollback can return to older
code while leaving the additive `state_*` tables intact. Do not drop evidence
history during rollback. Work already running remains governed by its SkillFlow
run identity and pinned graph; do not resume a vanished worktree against a
shared source checkout.

Current boundaries: one active attempt per goal; dependencies stay inside one
state project; no automatic Git-change impact analysis, PR status monitoring,
remote evidence signature verification, arbitrary cross-config seed copying,
visual editor, or automatic whole-game state import. These are explicit future
extensions, not hidden promises of this implementation.
