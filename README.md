<div align="center">

# AItelier

**A personal AI agent in three levels — a steward for you, a director for each project, a worker for each task — where whoever does the work does not grade it.**

![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB)
[![npm: aitelier-dsh-director](https://img.shields.io/npm/v/aitelier-dsh-director?label=npm%20aitelier-dsh-director)](https://www.npmjs.com/package/aitelier-dsh-director)
[![npm: dsh-plugin-aitelier](https://img.shields.io/npm/v/dsh-plugin-aitelier?label=npm%20dsh-plugin-aitelier)](https://www.npmjs.com/package/dsh-plugin-aitelier)
[![Pipelines: SkillFlow](https://img.shields.io/badge/pipelines-SkillFlow%20(MIT)-F59E0B)](https://github.com/linxuhao/SkillFlow)

</div>

AItelier is a personal AI agent split into three kinds of session, each with one job and only the
tools that job needs. A **steward** (one per person, long-lived) talks with you, keeps your memory,
reads every project and reaches you on the dashboard (backend) or in DSH, and over Slack or WeChat. A **director**
(one per project or goal) takes work items, freezes a plan with the commands that decide it,
dispatches a **worker** (one per task) to do it, and re-runs those checks itself before anything
counts. In the backend, goals, versioned acceptance criteria, attempts and per-criterion evidence
live in the **State DAG**, and a finished run is only a *candidate* until the evidence says
otherwise.

It runs inside the AItelier backend (one director per State DAG, the steward as project
`aitelier-home`, chat channels on the dashboard), or with no backend at all as the
[`aitelier-dsh-director`](https://www.npmjs.com/package/aitelier-dsh-director) plugin for
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness). (That plugin runs the steward,
director and worker sessions; a second one, [`dsh-plugin-aitelier`](https://www.npmjs.com/package/dsh-plugin-aitelier), only gives any DSH profile the
AItelier MCP tools, `mcp__aitelier__*`.) Directors dispatch DSH's
native subagents by default; when a task fits an existing deterministic pipeline, a director can
run one ([Deterministic pipelines (SkillFlow)](docs/pipelines.md)).

## Three levels: steward, director, worker

```mermaid
flowchart TB
    you(["You"]) <-->|"dashboard, Slack, WeChat"| S
    S["<b>Steward</b><br/>conversation, reads every project"]
    D["<b>Director</b><br/>plans, dispatches, checks"]
    W["<b>Worker</b><br/>edits, tests, commits"]
    S -->|"proposal / handoff"| D
    D -->|"one frozen plan"| W
    W -->|"commit + report"| D

    S -.- S1("<b>memory</b><br/>git repo per owner,<br/>found by memory_search")
    S -.- S2("<b>profile</b><br/>in every snapshot")
    S -.- S3("<b>context</b><br/>compacts at 0.5, 12k tail")
    D -.- D1("<b>State DAG</b><br/>re-sent after every compaction")
    D -.- D2("<b>notes</b><br/>re-sent after every compaction")
    D -.- D3("<b>context</b><br/>compacts at 0.25, last step only")
    W -.- W1("<b>plan brief</b><br/>re-sent after compaction")
    W -.- W2("<b>context</b><br/>fresh session (spawned, not forked),<br/>compacts at 0.5, default tail")

    classDef feature stroke-dasharray: 4 3
    class S1,S2,S3,D1,D2,D3,W1,W2 feature
```

Compaction points are shares of the 1M-token window the backend gives each session
([`roles.json`](integrations/dsh-director/roles.json)); standalone, the DSH profile and model set
them, the steward keeps memory only with `memory:` set, and the State DAG is the backend's: a
standalone director keeps work items and a `notes` file instead. Steward and director can also grep
their log from before compaction (`grep_chat_history`). Details: *Memory and context per level*, below.

| level | lives | it may | it may not |
|---|---|---|---|
| **Steward** | one per person, for good | talk with you, remember, read every project, propose actions for you to approve; with the backend, hand your words to a project's director and use the connections you add (a connection tool marked outward - every new tool is, unless its server declares it read-only - runs only after the person who asked confirms it) | touch any project's files: no `bash`, `read`, `write`, `edit`, no workers, no plans |
| **Director** | one per project or goal | take work items, pick a reviewed template and freeze a plan, dispatch a worker, re-run the plan's checks, ask you, sleep when idle | — (by protocol it plans and checks rather than doing the task) |
| **Worker** | one per task, until its plan is finished | edit files in scope, run commands, commit, report each item | start DSH subagents (`subagent`), create or finish plans, ask you, go dormant |

The limits are enforced by the role's tool set (`roles.json`), not by asking nicely. The full
diagram, with several projects and the plan's checks, is in
[Three levels, and why](integrations/dsh-director/README.md#three-levels-and-why).

## Why it is split this way

- **Whoever does the work does not grade it.** A worker's plan, with the commands that decide it,
  is frozen before it starts. The worker cannot finish its own plan; the director re-runs the
  checks itself, and it can review a commit by fanning it out to fresh workers that did not write
  it (the `find_verify` template).
  "Done" is a command's exit code, not a sentence.
- **Separate contexts.** Your conversation, a project's state and one task's details never compete
  for the same context window; each level compacts only what it needs.
- **Memory and context per level.**
  - *Steward:* its memory outlives its sessions: your turns and its replies go into a git
    repository per owner, found again with `memory_search` (BM25, plus a local embedding index if
    one is set), and a profile of at most 4,000 characters rides in every snapshot
    ([store](integrations/dsh-director/lib/memory/store.mjs); standalone, only with `memory:` set).
  - *Director:* what it must not lose lives outside its context, in the State DAG and its notes
    (standalone: the work items and `notes` file), re-sent after every compaction; with the
    backend it therefore compacts earlier and keeps less than the others.
  - *Both:* they can grep their raw log from before compaction (`grep_chat_history`) and compact
    once on going dormant above 32k tokens (default).
  - *Worker:* spawned, not forked: it starts without its director's history, and after a
    compaction is handed its plan's brief again.
  - *Numbers, with the backend:* the `aitelier` provider tells DSH each session it serves has a
    1M-token window (a fixed number in the adapter, not the routed model's own limit) and 32,768
    output tokens per call by default, so compaction starts at a share of that 1M set in
    [`roles.json`](integrations/dsh-director/roles.json): the director at 0.25, keeping only its
    last step; the steward at 0.5, keeping a 12,000-token tail; a worker at 0.5 with DSH's default
    tail (`AITELIER_DSH_COMPACT_RATIO` overrides the director's or steward's, within 0.2-0.8).
    Standalone does not apply these: the DSH profile and the model set them.
- **Small blast radius.** The steward, which reads your messages and, through the connections you
  add in the backend, mail and the web, has no file or shell tools on any project: it reaches a
  project only through a proposal you approve or a handoff to its director, and a connection tool
  marked outward (every new tool is, unless its server declares it read-only; the owner can untick
  it) runs only after the person who asked confirms it. A worker sees one plan and
  is refused DSH's `subagent`.
- **Each level gets the tools its job needs, and is refused the rest.** A guard on every call
  refuses what the role's entry in `roles.json` (with the backend, plus AItelier's State rules in
  `integrations/dsh-driver/aitelier-roles.mjs`) does not allow, whether called directly or through
  `call_tool`: a worker has the shell and files but not `subagent`, `todo_plan`, `todo_finish`,
  `ask_owner` or `idle_dormant`; the steward has only its listed tools (e.g. memory, portfolio
  reads, proposals, `handoff`, messages and questions to you, lists and reminders, documents and
  media, its connections). With the
  backend, only the steward reaches the connection gateway (`api/steward_gateway.py`, which admits
  only a steward driver's token). The deployment's shared MCP servers (devmcp, zvec, agentmcp, the
  browser) are registered only in directors' processes, where their workers can call them too; the
  steward's process gets none.
- **Each level runs where it fits.** With the backend, the steward and each director are resident
  DSH processes on the host, under the `aitelier-dsh-host` user service, while the backend stays in
  Docker; workers are native DSH subagents of their director, which gives each writer its own
  checkout ([Runtime and configuration](docs/dsh-driver.md#runtime-and-configuration)).
  [Standalone](docs/steward-and-director-in-dsh.md), one DSH process holds a director and its
  workers, or a steward, on plain files.
- **The right model at each level.** Each level has its own model route (`driver`, `worker`,
  `steward`) and reasoning effort (the director `max`, the others `high`), so workers can run a
  cheaper, faster model, or rotate over several providers' subscription keys, while the director
  keeps its own.
- **Idle costs nothing, failures stay small.** A director with nothing to do sleeps until a task or
  an answer arrives; a crashed worker leaves its plan and the project's state behind, and a
  restarted director or steward resumes its session and memory.

## The State DAG: goals, acceptance criteria and evidence

Each project is a **State DAG** of long-lived goals with dependencies and revisioned acceptance
contracts. Every attempt at a goal — a director's worker, an external harness, CI, or a pipeline
run — is registered against it and leaves per-criterion evidence. **A completed attempt is a
candidate, not a verified capability**; verifying a node is a separate, explicit step over the
evidence recorded for each criterion, and a failure stays on the record. Directors wait on State changes instead of polling,
and keep a per-project notebook of rules. Details, API and MCP tools:
[The State DAG in detail](docs/state-graph.md#the-state-dag-in-detail).

## Ways to use it

1. **The full agent, in AItelier** — ✅ *works today.* Run the backend, start a director for any
   State project from the dashboard, and create the steward (project `aitelier-home`). Bind Slack
   and/or WeChat to talk to the steward from your phone: it remembers across channels, hands your
   words to the right director, relays their questions, and waits for your approval on proposals
   (see [Resident DSH drivers](docs/dsh-driver.md#resident-dsh-drivers-install-from-a-clean-checkout-linux)).
2. **A director or steward with no backend** — ✅ *works today.* One DSH process and a directory of
   plain files: drop a task in `inbox/`, the director plans, dispatches and checks; or set
   `rootRole: steward` for a long-running assistant with git-backed memory (see
   [Run a director or steward in DSH](docs/steward-and-director-in-dsh.md)).
3. **Your own director over the State DAG** — ✅ *works today.* Any agent, CI or proof-checking
   harness can register external attempts, submit per-criterion evidence and verify nodes over
   HTTP or MCP, with or without the rest of AItelier (see
   [Use State DAG without workflows](docs/state-graph.md#use-state-dag-without-workflows) and
   [Use AItelier from another agent](#use-aitelier-from-another-agent-mcp); to get a driver
   identity first, see [Connect an agent as a driver](#connect-an-agent-as-a-driver)).

Directors can also call **deterministic SkillFlow pipelines** — including the DPE
software-delivery pipeline and pipelines generated from a description — when a task needs one;
that capability has [its own guide](docs/pipelines.md).

## Project status

Honest, current state — so nothing here reads as more finished than it is.

**Legend:** ✅ Available today (built & tested)  ·  📝 Planned (not built)  ·  🔭 Long-term vision

| Capability | Status |
| --- | --- |
| **Steward / director / worker agent** for DeepSeek Harness, no backend needed — a resident director that plans, dispatches and checks native DSH workers, or a steward with memory; npm [`aitelier-dsh-director`](docs/steward-and-director-in-dsh.md) | ✅ Available today (0.1.8) |
| **Resident directors and steward in the backend** — one DSH director per State DAG, the steward as project `aitelier-home`, Slack and WeChat chat channels, proposals approved by the owner | ✅ Available today |
| **Family care** — family group chats (replies checked by code for live binding codes, private project names and host paths), family memory and lists, reminders, connections whose tools marked outward wait for confirmation | ✅ Available today (backend steward) |
| Persistent **State DAG** — revisioned goals, dependencies, attempts, evidence, acceptance and driver/API access | ✅ Implemented and tested; private project DAG viewer, no automatic legacy migration |
| **MCP endpoint + DeepSeek Harness plugin** — State DAG and pipeline tools for any MCP-speaking agent; npm [`dsh-plugin-aitelier`](https://www.npmjs.com/package/dsh-plugin-aitelier) gives a DSH profile those tools as `mcp__aitelier__*` | ✅ Available today (0.1.9) |
| **Deterministic pipelines on [SkillFlow](https://github.com/linxuhao/SkillFlow)** — durable workflow-graph execution, tools, checkpoints, append-only trace; a tool directors can call | ✅ Available today |
| DPE **software-delivery pipeline** — research → architect → plan → implement → verify, with Green/Red review, approve/reject-with-feedback checkpoints and a goal-loop | ✅ Available today |
| **Generate a pipeline from a plain-language description** — grounded generator provisions missing tools, wires + gates the graph, registers it to run by name | ✅ Available today |
| Append-only trace + trace API · Git event-sourcing · Rich CLI/TUI | ✅ Available today |
| DPE final verifier **runs** the generated app (runtime smoke-test) | 📝 Planned — *today it reviews code statically and can miss runtime bugs* |
| No-code visual workflow builder · managed multi-tenant SaaS · collaboration & compliance tooling | 📝 Planned |
| A steward that looks after a whole family day to day, with a director for every project they run (see [Roadmap](#roadmap)) | 🔭 Vision |

**Where the company is:** the steward / director / worker agent, the State DAG and the pipeline engine are built and tested; there are **no users, revenue, or managed platform yet.** This is a working foundation, not a finished product.

## Install

**Requires Python 3.12+** (check with `python3 --version`; on macOS the system `python3` is often older — use a 3.12 venv).

```bash
python3.12 -m venv .venv && source .venv/bin/activate
# Install AItelier with the reviewed exact skillflow-py==1.5.100 PyPI pin
pip install -e .
```

## Quick Start

```bash
cp llm_providers.example.json llm_providers.json   # providers: URL + key NAME
cp model_routes.example.json  model_routes.json    # models: which endpoints serve each
cp .env.example .env                               # endpoints and options; keys prefer ~/.aitelier-secrets (docs/deploy-docker-cloudflare.md)

# Which key files do YOUR tables need? The key name is the provider table's, not this page's
# (imports core.*, so run it inside the venv the Install step created):
python -c "from core.external_deps import required_llm_keys, failover_llm_keys; \
           print('required:', required_llm_keys()); print('failover:', failover_llm_keys())"

mkdir -p ~/.aitelier-secrets && chmod 700 ~/.aitelier-secrets
printf '%s' "<your-key>" > ~/.aitelier-secrets/<KEY_NAME> && chmod 600 ~/.aitelier-secrets/<KEY_NAME>
```

Three things worth knowing before you customize — the full routing story (provider/endpoint/model levels, the failover policy, what each model must be) is in **[docs/models-and-providers.md](docs/models-and-providers.md)**:

- The **model names are the contract**: `agent_configs/*.yaml` reference `flash` / `pro` / `glm` / `smart` / `vision`; what sits behind each is yours to choose. Skip the `cp` entirely and the examples serve as fallback, so a fresh clone still runs.
- Keys are **secret FILES, not environment variables** — so the test/build subprocesses a pipeline runs cannot inherit them. Which files exist is *derived from your provider tables* (that's the probe above); with the shipped examples it prints `ARK_API_KEY` required, DeepSeek and Qwen as failover.
- A missing key fails **loudly**, naming the provider, the key, the file to create, and the model that sent it there.

> **The backend runs in Docker** — a host process would make the pipeline's git commits carry your own `~/.gitconfig` identity, so the CLI never silently falls back to one. `aitelier` starts the container for you (and creates the secret files it mounts). The one escape hatch is explicit: `aitelier server --no-docker` runs uvicorn in-process, for debugging outside a container or a deployment that supplies its own git identity.

```bash
aitelier                                    # Interactive CLI dashboard
aitelier --oneshot "build me a todo app"    # One-shot pipeline
aitelier server                             # Backend container (start/reuse)
```

## Use AItelier from another agent (MCP)

The backend exposes the State DAG tools (`state_graph_help`, `state_graph_read`, `state_graph_write`; see [The State DAG in detail](docs/state-graph.md#the-state-dag-in-detail)) and its pipeline surface as an **MCP endpoint** (`/mcp`, streamable HTTP) — so any MCP-speaking agent can act as a director over the State DAG, or hand a job to a pipeline as a *structured-but-dynamic subagent*: instead of improvising a long multi-step job in its own context (unreproducible, unauditable, at frontier-model prices), the agent delegates it to a deterministic pipeline and gets back a durable trace it can query. The surface is **46 tools** covering the four artefact kinds (pipeline graph, agent roles, prompt templates, custom tools) with list / get / edit on each, plus run / wait / checkpoint, generate, trace, model-routing and export / import tools ([the pipeline tools over MCP](docs/pipelines.md#the-pipeline-tools-over-mcp)).

Authorization is **per tool**, not per route: ordinary workflow read tools are open; private State reads and write tools require the same authorization as the web UI (Cloudflare Access allowlist, or `AITELIER_ADMIN_TOKEN` off-tunnel). Without credentials you get a legitimate read-only installation — write tools answer `denied: …` and change nothing.

For **[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)** (`dsh`) there's a ready plugin bundle, published on npm as [`dsh-plugin-aitelier`](https://www.npmjs.com/package/dsh-plugin-aitelier) (source: [`integrations/dsh/`](integrations/dsh/)) — one command installs it into a profile and registers the tools as `mcp__aitelier__*`:

```bash
corepack enable pnpm     # `dsh plugin` drives pnpm; on a node-only box it refuses
dsh plugin --profile headless add dsh-plugin-aitelier
# or from a checkout: dsh plugin --profile headless add <path-to>/AItelier/integrations/dsh
echo 'AITELIER_MCP_URL=http://127.0.0.1:4444/mcp' >> ~/.dsh/.env   # where your AItelier runs
```

Any other MCP host configures the same endpoint URL directly (streamable HTTP transport). It needs a running backend — [Install](#install) above, or `docker compose up -d`.

## Connect an agent as a driver

An agent that writes to the State DAG needs its own driver identity (`driver:<id>`), not the owner's admin token. Details: [docs/driver-identity.md](docs/driver-identity.md) ("New driver? Start here"); the working loop: [docs/state-agent-driver.md](docs/state-agent-driver.md).

1. On the server, from the repo root, run once: `python3 scripts/driver_token.py self-register <id> --display-name "<name>"`. It writes `~/.aitelier-drivers/<id>.token` (0600), never prints the token and never creates an admin driver. Re-running it is safe; if <id> already exists and your token file is missing, it refuses (exit 3) unless you pass --rotate, which invalidates the old token.
2. Run your agent with `AITELIER_DRIVER_ID=<id>`.
3. Verify with `GET /api/drivers/me` or MCP `driver_whoami`; it must answer `driver:<id>`.
4. Membership: to take over another driver's claim or attempt, or to receive messages sent to a project's members, ask the owner (or an admin driver) to run `python3 scripts/driver_token.py member <id> <project_id> --reason "<why>"` (admin only, idempotent; prints the membership revision; `--status removed` removes it, `--expected-revision N` is a CAS check). It calls `PUT /api/drivers/<id>/projects/<project_id>`; see [docs/driver-identity.md](docs/driver-identity.md).

Then follow the driver loop (whoami → claim → dispatch → heartbeat) in [docs/state-agent-driver.md](docs/state-agent-driver.md).

## Configuration

- **`llm_providers.json` + `model_routes.json`** — providers, endpoints, and which endpoints serve each model name; the full story is [docs/models-and-providers.md](docs/models-and-providers.md).
- **`agent_configs/`** and **`templates/`** — per-role model, template, tools and thinking settings, and the prompt templates; details in [docs/pipelines.md](docs/pipelines.md#pipeline-configuration).
- **`AITELIER_HOST_AGENT_MODEL`** (env, default `ark/deepseek-v4-flash`) — the model for skillflow *host-delegated* agents. A **generated** pipeline ships its agents as `model:"host"` with the prompt embedded; AItelier maps that single token to this one model, so you don't declare a per-role config for them (see [Generate a workflow from a description](docs/pipelines.md#generate-a-workflow-from-a-description)).

## How it works

The steward, directors and workers are DeepSeek Harness sessions run by the plugin in
[`integrations/dsh-director/`](integrations/dsh-director/). In the backend, `core/dsh_driver.py`
keeps one resident director per State project (the reserved project `aitelier-home` gets the
steward role) and wakes it on State changes and inbox messages; State stays the authority for
goals, claims, attempts and acceptance ([docs/dsh-driver.md](docs/dsh-driver.md)).

Deterministic pipelines are **SkillFlow graphs** of stateless agent steps. The SkillFlow engine owns traversal, tool execution, checkpoints, and the durable trace; AItelier supplies the agents, templates, tools, and UI ([docs/pipelines.md](docs/pipelines.md#how-a-pipeline-runs)).

## Where to go next

- **Operators** (running the backend, the resident directors and the steward):
  [Resident DSH drivers: install from a clean checkout](docs/dsh-driver.md#resident-dsh-drivers-install-from-a-clean-checkout-linux),
  [the steward project `aitelier-home`](docs/dsh-driver.md#the-steward-project-aitelier-home),
  [Run with Docker (+ Cloudflare)](docs/deploy-docker-cloudflare.md) (secrets, bind mounts, the tunnel, a stuck run),
  [docs/install-route.md](docs/install-route.md) and [docs/external-dependencies.md](docs/external-dependencies.md).
- **No backend** (one DSH process and plain files):
  [Run a director or steward in DSH](docs/steward-and-director-in-dsh.md) and
  [integrations/dsh-director/README.md](integrations/dsh-director/README.md).
- **Drivers and agents** (your own director over the State DAG):
  [Connect an agent as a driver](#connect-an-agent-as-a-driver),
  [The State DAG in detail](docs/state-graph.md#the-state-dag-in-detail),
  [the director protocol](docs/state-agent-driver.md) and
  [Use State DAG without workflows](docs/state-graph.md#use-state-dag-without-workflows).
- **Pipeline users**: [Deterministic pipelines (SkillFlow)](docs/pipelines.md) — the DPE pipeline,
  the recorded demo, generating a pipeline from a description, and the MCP pipeline tools;
  the game pipeline's Godot sidecar is [docs/godot-builder-harness.md](docs/godot-builder-harness.md).
- **Contributors**: [docs/development.md](docs/development.md) — codebase layout, tests (only in
  throwaway containers), the web frontend and output destinations.

## Roadmap

AItelier's direction is a **project-scoped personal agent with family care**: a steward (管家)
that looks after a person and their family — conversation, memory, family group chats,
connections, scheduled and confirmed actions — and a director that runs each of their projects.
Each item says where it stands: ✅ on `main` today (with its code or doc), 📝 planned or not finished, 🔭 a long-term bet; unmarked bullets are open questions or known gaps.

**The steward and family care**
- ✅ **Conversation and memory** on the dashboard, Slack and WeChat, one memory across channels
  ([the steward](docs/dsh-driver.md#the-steward-project-aitelier-home),
  `integrations/dsh-director/lib/memory/`).
- ✅ **Family group chats** — bound WeChat groups and Slack private channels, where the steward
  is told to answer only from what that group may know (public projects, family memory, that
  group's lists; `integrations/dsh-director/steward.md`), and code checks every reply for live binding codes,
  private project names and host paths before it is posted (`exit_check` in `core/state_groups.py`).
- ✅ **Family memory and lists** — per-group family memory (`note_family_memory` /
  `list_family_memory` in `core/state_groups.py`) and each group's shopping and to-do lists
  (`core/state_lists.py`).
- ✅ **Scheduled actions** — reminders for the owner (a daily brief is one), reminders posted to a
  family group, and a one-time reminder a member asks for in the group (`core/state_steward.py`).
- ✅ **Connections and confirmed actions** — MCP connections the owner registers on the dashboard,
  private or public to the family, each tool off until allowed, OAuth authorized by the owner
  (`core/state_steward_connections.py`, `core/steward_oauth.py`); a tool marked outward (every new
  tool is, unless its server declares it read-only; the owner can untick it) runs only after the
  person who asked confirms it (`request_confirmation` → `run_confirmed`,
  `core/state_steward_confirmations.py`). A capabilities panel sets which tool does each basic
  job (`core/state_steward_capabilities.py`).
- ✅ **Group media kept without a mention** — behind a per-group switch, off by default, kept one
  day ([design/steward-group-media.md](design/steward-group-media.md), `set_group_media_keep` in
  `core/state_groups.py`).
- **Open questions from that design** (not being built) — whether kept group media should be protected from the
  media library's eviction (an owner decision), and whether its per-group hourly bound suits a
  busy group (unmeasured) ([design/steward-group-media.md](design/steward-group-media.md#open-questions-this-delta-leaves-to-measurement)).
- Known gaps today, with no design on `main`: a standalone steward (no backend) has chat channels
  but no family groups, handoff, connections or confirmations, no reminders or daily brief, no
  dashboard, and receives a chat attachment only as a placeholder
  ([integrations/dsh-director/README.md](integrations/dsh-director/README.md#a-steward-instead-of-a-director));
  a Slack group has no media switch.

**Directors and projects**
- ✅ One resident director per State DAG, frozen plans from reviewed templates, checks re-run by
  the director ([docs/dsh-driver.md](docs/dsh-driver.md#todo-plans)); several drivers on one
  project with claims and leases ([docs/driver-claims.md](docs/driver-claims.md)); external
  drivers with their own identity ([docs/driver-identity.md](docs/driver-identity.md)).
- 📝 **The 2.0 release** — not released; its checklist (full-suite run on one frozen commit,
  upgrade rehearsal, image and package checks) is still open
  ([docs/release-2.0.md](docs/release-2.0.md), 2026-09-08).

**Pipelines**
- ✅ SkillFlow engine, the DPE software-delivery pipeline, and pipelines generated from a
  description ([docs/pipelines.md](docs/pipelines.md)).
- 📝 **Runtime-verifying delivery** — planned: the DPE final verifier reviews code *statically*
  today; it should boot the generated app and smoke-test it.
- 📝 **Declarable capabilities** — design for review, no code
  ([design/declarable_capabilities.md](design/declarable_capabilities.md)).
- 📝 **A managed platform** — planned: multi-tenant workspaces, a no-code visual workflow builder
  on top of the generator, shareable/managed runs, audit and compliance tooling.
- 🔭 The bet, not a commitment: SkillFlow's YAML as a common way to define agentic workflows, and
  the never-deleted trace as a compliance-grade record (for example the EU AI Act's traceability
  requirements).

## License

AItelier is open source under the [MIT license](LICENSE), as is the pipeline engine it runs on, [SkillFlow](https://github.com/linxuhao/SkillFlow).
