<div align="center">

# AItelier

**A personal AI agent in three levels — a steward for you, a director for each project, a worker for each task — where whoever does the work does not grade it.**

![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB)
[![npm: aitelier-dsh-director](https://img.shields.io/npm/v/aitelier-dsh-director?label=npm%20aitelier-dsh-director)](https://www.npmjs.com/package/aitelier-dsh-director)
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
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness). Directors dispatch DSH's
native subagents by default; when a task fits an existing deterministic pipeline, a director can
run one ([Deterministic pipelines (SkillFlow)](#deterministic-pipelines-skillflow)).

## Three levels: steward, director, worker

```mermaid
flowchart LR
    you(["You"]) <-->|"dashboard, Slack, WeChat"| S["<b>Steward</b><br/>one per person<br/>conversation, memory,<br/>reads every project"]
    S -->|"proposal / handoff"| D["<b>Director</b><br/>one per project or goal<br/>plans, dispatches, checks"]
    D -->|"one frozen plan"| W["<b>Worker</b><br/>one per task<br/>edits, tests, commits"]
    W -->|"commit + report"| D
```

| level | lives | it may | it may not |
|---|---|---|---|
| **Steward** | one per person, for good | talk with you, remember, read every project, propose actions for you to approve; with the backend, hand your words to a project's director and use the connections you add (an outward action waits for the person who asked to confirm it) | touch any project's files: no `bash`, `read`, `write`, `edit`, no workers, no plans |
| **Director** | one per project or goal | take work items, pick a reviewed template and freeze a plan, dispatch a worker, re-run the plan's checks, ask you, sleep when idle | — (by protocol it plans and checks rather than doing the task) |
| **Worker** | one per task, until its plan is finished | edit files in scope, run commands, commit, report each item | start workers, create or finish plans, ask you, go dormant |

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
- **Small blast radius.** The steward, which reads your messages and, through the connections you
  add in the backend, mail and the web, has no file or shell tools on any project: it reaches a
  project only through a proposal you approve or a handoff to its director, and any outward action
  through a connection waits for the person who asked to confirm it. A worker sees one plan and
  cannot start more workers.
- **The right model at each level.** Cheap, fast models can run the workers while a stronger one
  directs.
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
[The State DAG in detail](#the-state-dag-in-detail) and [docs/state-graph.md](docs/state-graph.md).

## Ways to use it

1. **The full agent, in AItelier** — ✅ *works today.* Run the backend, start a director for any
   State project from the dashboard, and create the steward (project `aitelier-home`). Bind Slack
   and/or WeChat to talk to the steward from your phone: it remembers across channels, hands your
   words to the right director, relays their questions, and waits for your approval on proposals
   (see [Resident DSH drivers](#resident-dsh-drivers-install-from-a-clean-checkout-linux) and
   [docs/dsh-driver.md](docs/dsh-driver.md)).
2. **A director or steward with no backend** — ✅ *works today.* One DSH process and a directory of
   plain files: drop a task in `inbox/`, the director plans, dispatches and checks; or set
   `rootRole: steward` for a long-running assistant with git-backed memory (see
   [Run a director or steward in DSH](#run-a-director-or-steward-in-dsh-no-backend)).
3. **Your own director over the State DAG** — ✅ *works today.* Any agent, CI or proof-checking
   harness can register external attempts, submit per-criterion evidence and verify nodes over
   HTTP or MCP, with or without the rest of AItelier (see
   [Use State DAG without workflows](#use-state-dag-without-workflows) and
   [Use AItelier from another agent](#use-aitelier-from-another-agent-mcp); to get a driver
   identity first, see [Connect an agent as a driver](#connect-an-agent-as-a-driver)).

Directors can also call **deterministic SkillFlow pipelines** — including the DPE
software-delivery pipeline and pipelines generated from a description — when a task needs one;
that capability has [its own section](#deterministic-pipelines-skillflow) below.

## Project status

Honest, current state — so nothing here reads as more finished than it is.

**Legend:** ✅ Available today (built & tested)  ·  🚧 Roadmap (designed, not built)  ·  🔭 Long-term vision

| Capability | Status |
| --- | --- |
| **Steward / director / worker agent** for DeepSeek Harness, no backend needed — a resident director that plans, dispatches and checks native DSH workers, or a steward with memory; npm [`aitelier-dsh-director`](#run-a-director-or-steward-in-dsh-no-backend) | ✅ Available today (0.1.8) |
| **Resident directors and steward in the backend** — one DSH director per State DAG, the steward as project `aitelier-home`, Slack and WeChat chat channels, proposals approved by the owner | ✅ Available today |
| Persistent **State DAG** — revisioned goals, dependencies, attempts, evidence, acceptance and driver/API access | ✅ Implemented and tested; private project DAG viewer, no automatic legacy migration |
| **MCP endpoint + DeepSeek Harness plugin** — State DAG and pipeline tools for any MCP-speaking agent | ✅ Available today |
| **Deterministic pipelines on [SkillFlow](https://github.com/linxuhao/SkillFlow)** — durable workflow-graph execution, tools, checkpoints, append-only trace; a tool directors can call | ✅ Available today |
| DPE **software-delivery pipeline** — research → architect → plan → implement → verify, with Green/Red review, approve/reject-with-feedback checkpoints and a goal-loop | ✅ Available today |
| **Generate a pipeline from a plain-language description** — grounded generator provisions missing tools, wires + gates the graph, registers it to run by name | ✅ Available today |
| Append-only trace + trace API · Git event-sourcing · Rich CLI/TUI | ✅ Available today |
| DPE final verifier **runs** the generated app (runtime smoke-test) | 🚧 Roadmap — *today it reviews code statically and can miss runtime bugs* |
| No-code visual workflow builder · managed multi-tenant SaaS · collaboration & compliance tooling | 🚧 Roadmap |
| Horizontal expansion beyond software delivery, on the same engine | 🔭 Vision |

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
cp .env.example .env                               # endpoints and options; keys prefer ~/.aitelier-secrets (see Docker section)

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

### Resident DSH drivers: install from a clean checkout (Linux)

(To run one director or steward with no backend at all - a single DSH process and plain files -
see [Run a director or steward in DSH](#run-a-director-or-steward-in-dsh-no-backend).)

The optional built-in director runs **one DSH driver per State DAG on the host**;
the AItelier backend stays in Docker. Drivers and native subagents have full
access as the installing Linux user, use independent worktrees, and can call
Git, Docker and installed agent CLIs. State, inboxes, model routing, live history
and driver controls remain in AItelier's dashboard. AItelier pytest still runs
only in disposable containers, not on the host or in the production backend.

Prerequisites: Python 3.12+ with `venv`/pip, Git, working Docker with Compose v2,
and a systemd user session (`systemctl --user`). Use the same user and `HOME` for
the backend and drivers. On Ubuntu/Debian, install `python3.12-venv` if
`python3.12 -m venv` reports missing `ensurepip`. Complete the model-key setup above.
Set `GITHUB_TOKEN` as a secret file if private GitHub clone/push is
needed. Provider keys are read by the backend model gateway. The shipped example
routes (`model_routes.example.json`) read these key files, tried in this order;
each of the three routes below ends with pay-as-you-go DeepSeek, so
`DEEPSEEK_API_KEY` alone serves them, and each other key only adds a cheaper plan
in front of it:

| Route | Used by | Key files, in order |
|---|---|---|
| `driver` | each project's director | `GO_API_KEY`, `DEEPSEEK_API_KEY` |
| `worker` | the directors' native subagents | `GO_API_KEY` / `OLLAMA_API_KEY` (rotated), then `DEEPSEEK_API_KEY` |
| `steward` | the steward (project `aitelier-home`) | `OLLAMA_API_KEY`, `GO_API_KEY`, `DEEPSEEK_API_KEY` |

From the repository root, **before the first backend start**:

```bash
# Creates .venv, installs Python deps (and the steward's PDF reader), builds the
# Dockerfile's dsh-runtime stage from the committed npm lockfile, and renders a
# service for this checkout. It also creates the directories docker-compose.yml
# bind-mounts (as you, not root), writes your uid/gid to .env as
# AITELIER_UID/AITELIER_GID, and reports a missing ffprobe. Safe to rerun.
# No preinstalled Node/DSH, production image or migration /tmp files needed.
python3.12 deploy/install_dsh_host.py --no-start

docker compose up -d --build aitelier
systemctl --user enable --now aitelier-dsh-host.service
loginctl enable-linger "$USER"     # start the user service at boot without login
```

**Before starting any driver, decide its mandate.** Directors run with full
access and no approval prompts, so their standing goal is an authorization you
grant. The repository ships a neutral default
(`integrations/dsh-driver/goal.md`) that asks the owner before any push,
publish, deploy or other outward or irreversible action. To grant more, write
your own mandate to `~/.AItelier/director-goal.md` (`chmod 600`); it replaces the
default for every backend-managed director on this host at its next start. A
standalone director (`integrations/dsh-director` with the local host) never reads
it: its standing goal is the host's `objective`. See
[Standing director goal](docs/dsh-driver.md#standing-director-goal-and-connection-recovery).

The installer creates the identity pepper secret if absent, enables driver
identity in `.env`, and selects host mode in `~/.AItelier/dsh-drivers/runtime.json`.
It preserves existing credentials, sessions and cursors. It does not create
projects or start their agents: open **Driver status** on the dashboard and
start the desired State DAG's driver. That driver's own token is provisioned
by AItelier. The checkout may live outside `~/AItelier`.

**The steward** (the owner's assistant, with Slack/WeChat channels) is the
driver of one reserved project, `aitelier-home`, and a fresh backend has none:
create that project and start its driver on the `steward` route once, as
[the driver guide](docs/dsh-driver.md#the-steward-project-aitelier-home) shows.

**Startup and shutdown:** the backend uses Docker's `unless-stopped` policy;
the separate DSH service is enabled at boot by the commands above. Restarting
the backend leaves DSH running and reconnecting. If you manually stop the DSH
service, `aitelier` / `aitelier server` starts only the backend; start DSH with
`systemctl --user start aitelier-dsh-host.service`. To stop both:

```bash
systemctl --user stop aitelier-dsh-host.service
docker compose stop aitelier
```

**Updates:** after updating the checkout, rerun
`python3.12 deploy/install_dsh_host.py`. It reuses a matching runtime, installs
changed runtime dependencies in a separate release directory, and leaves active
drivers running. Apply a changed service/runtime when their work is settled:
`systemctl --user restart aitelier-dsh-host.service`. Backend upgrades retain
their existing Docker deployment procedure. View service status/logs with
`systemctl --user status aitelier-dsh-host.service` and
`journalctl --user -u aitelier-dsh-host.service -f`.

See [the driver guide](docs/dsh-driver.md#install-and-update-the-host-service)
for options, existing container-driver migration and state paths.

### Run with Docker (+ Cloudflare)

The backend and web UI also ship as a container. The CLI starts it automatically if Docker is running (and reuses it if already up), or you can manage it directly:

```bash
docker compose up -d              # multi-stage build (Node.js → Svelte bundle + Python runtime); serves API + web UI on :4444
docker compose logs -f
```

API keys are **files in `~/.aitelier-secrets/`**, one per key name — the whole
dir is mounted read-only and resolved by name, so *whatever* key names your
provider tables declare just work; nothing in `docker-compose.yml` needs
editing when you add a provider. A missing file simply means "I don't use this
provider" (exception: a self-hosted endpoint with no auth still wants a
placeholder file with any content — the OpenAI client refuses to start with no
key at all).

Before the first `docker compose up -d`, create the host dirs it mounts **as your
user** — if a bind-source dir does not exist, the Docker daemon creates it as
`root:root`, and the container (which runs as your uid) crash-loops on
`sqlite3.OperationalError: unable to open database file` without ever
mentioning permissions:

```bash
mkdir -p ~/.AItelier/godot-control
mkdir -p ~/.aitelier-secrets && chmod 700 ~/.aitelier-secrets
printf '%s' "<your-key>" > ~/.aitelier-secrets/<KEY_NAME> && chmod 600 ~/.aitelier-secrets/<KEY_NAME>
# <KEY_NAME> comes from YOUR provider tables — the probe in Quick Start prints the list.
# The steward's media and connection secrets, also bind-mounted:
mkdir -p -m 700 ~/.local/share/dsh-director/media ~/.local/share/aitelier/media-staging \
  ~/.local/share/aitelier/steward-mcp-secrets
# The containers run as AITELIER_UID:AITELIER_GID, default 1000:1000; the CLI
# fills them in, a bare `docker compose` does not:
[ "$(id -u):$(id -g)" = 1000:1000 ] || printf 'AITELIER_UID=%s\nAITELIER_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
```

`deploy/install_dsh_host.py` (above) does all of this for you.

Keys in `.env` also work (`env_file:` passes them through, and the resolver
falls back to the environment) — but then they sit in the container's
environment where any subprocess that inherits it can see them. Files are the
recommended path; that is the whole reason they exist.

`docker compose up -d` also starts **aitelier-godot** — the compile/playtest
sidecar for the game pipeline. Harmless if unused; `docker compose up -d aitelier`
starts just the main service.
### The Godot builder harness (`docker/godot/godot_harness.py`)

It serves the game pipeline's HTTP routes over :8080:

* `POST /compile` — `godot --headless --import`, parse-checked.
* `POST /playtest` — copy the project, inject a probe, run N frames (optional
  `{"timeout": seconds}` bounds each engine run, default 120), return
  runtime errors, a scene-tree variable snapshot, and (on demand via
  `{"captures": N}`) base64 PNGs of real rendered frames.
Each authored-scenario assertion is a MEASURED value, not a bare truth. The
probe records `actual` (the value the expression produced) for every assertion,
and decides truth only for a Boolean, a non-empty String, a number or null — a
String observation is a value, never `bool(String)`, and any other type is an
incomplete measurement rather than a vacuous pass. The asserted attribute's
current value is read back into `observed` for BOTH passing and failing
assertions; a read that could not happen is reported as an `observed_error`,
never smuggled in as a null value. `_read_attr` is a TAGGED read — a legitimately
captured null and a FAILED read (parse/execute error, unsupported type) are
different facts — so a failed frame-0 read never becomes a delta baseline, and a
delta with no baseline is a HARD incomplete measurement, not a comparison
against a fabricated null. A scheduled assertion with no result row, a probe
that never reached its frame budget, an unsupported/parse/eval/truncated
observation, or a missing baseline makes the scenario an INCOMPLETE measurement:
`passed` is false and `spec_errors` says why, so it can never read as a shorter
successful (or advisory-green) run. A comparison that was measured and simply
came out FALSE keeps the ordinary advisory behaviour.

* `POST /script` — run each discovered `extends SceneTree` entry point under
  `tests/` with `-s`. **Headless by default**; add `{"render": true}` to run
  the same admitted entry points — the default discovery or an explicitly
  named selection — through `_run(render=True)` (Xvfb + software GL) so a
  suite can assert on real pixels. An explicitly named selection is validated
  against the project's real admitted SceneTree entries (type, relative path,
  existence, `extends SceneTree`) **before** render-owner admission, the
  project copy, the import pass or any engine/output work; a rendered request
  with no real project is refused — never answered with a green render — and
  a render failure is never retried into a headless green. The report always
  states `render_mode` (`render`/`headless`) and `render_requested`; an opt-in
  render with nothing admitted is a HARD failure. `scripts` must be a list or
  null; omitted/null/empty-list selects full discovery, while false, 0, an
  empty string or mapping is refused before effects. Discovery finding no
  admitted entry fails in both modes: zero suites ran. An explicit retention
  request still writes a bounded raw-only manifest; retention success does not
  make the script verdict pass. Omitted retention writes no evidence.


**Owned invocation evidence.** `/script` and `/playtest` accept
`"retain": {"files": ["reports/summary.json", "frames/f2.png"]}` — each a
literal relative `user://` path this invocation generated — plus an optional
`"patterns": ["monthly-journey-actual-*/runtime.json"]` selector for artifacts
whose directory or filename the invocation derives at run time (a ticks- or
timestamp-suffixed report/PNG). A pattern must begin with a literal first
directory prefix, keep a fixed component depth, may wildcard only within one
path component (`*`/`?`, never a recursive `**` or a root-wide `*`), and a
pattern that matches nothing is reported missing, exactly like a literal file; a
pattern that SELECTED a regular artifact that vanished (or whose name was
replaced by a different inode) before the pinned copy opened it is likewise a
hard failure naming the selected rel, never a silent "matched nothing" green
and never a copy of the replacement object: the copy consumes the exact object
held by the discovery descriptor through name validation and copying. Its live
`(st_dev, st_ino)` prevents inode reuse after unlink; a removed or replaced name
still fails rather than copying the orphaned pin. Every selected descriptor is
closed on success, duplicate selection, quota exit or exception, with no retry,
reopen or path fallback.

Neither selector may reach the `saves`/`saved_games`/`profile`/`profiles`
subtrees (matched case-insensitively at every traversal depth): a literal path
naming one of them is refused before any home is

touched, exactly like a pattern. A request that names
neither `files` nor `patterns` — including the explicit empty mapping
`"retain": {}` — is a **raw-only** request: it keeps the full
stdout/stderr streams and no artifacts, while an omitted `retain` key leaves the
historic no-retention behaviour unchanged.
Every pass (each script
entry, each scenario, the legacy smoke pass, the import pass, every control) runs in its own
throwaway `$HOME`, registered the moment it is created; retention resolves the
declared paths against the REAL Godot user-data roots inside that home
(`$HOME/.local/share/godot/app_userdata/<config/name>`, a custom user dir, or
an explicitly HOME-root generated file for older callers) — never the whole HOME — and
keeps EVERY pass that generated a match: the first keeps the declared
relative path, later passes are kept under distinct per-pass prefixes, each
manifest row carrying its pass identity (`script`/`scenario`/`control`/`import`). Before the
throwaway homes are deleted, the declared (literal or pattern-matched) JSON/PNG
artifacts are copied
**with the full untruncated stdout/stderr of every pass** (import included)
into a unique server-chosen directory under the durable `godot-control` state
root. Imports have isolated HOME and XDG data/config/cache roots on both routes
and transfer their HOME to invocation retention when artifacts are requested;
declared import-generated JSON/PNG files are retained before outer cleanup,
including failure/timeout/unexpected errors. Direct import helper calls and
requests without retention still clean the import HOME immediately. Full raw
streams survive within the same budget.
Godot boolean `config/use_custom_user_dir=true` uses
`config/custom_user_dir_name`; absolute or traversal metadata cannot select
a foreign root. The caller names *what* to keep, never *where*. A `manifest.json`
beside the files records each retained path, size, SHA256, its `user://`
source, and the server-resolved project/run/operation correlation, including
the acquired render owner id and generation. Absolute paths, `..` traversal,
symlink, hard link, FIFO or non-regular artifact is refused; a source swapped
between validation and copy stays bound to the validated inode (all ancestors
are opened without following aliases and source/destination descriptors stay
pinned); the raw streams count toward the
same declared budget (`GODOT_RETAIN_MAX_FILES`/`_BYTES`), checked before each
stream. The accepted pattern union uses one descriptor-based fixed-depth
enumeration per owned user root, charging each directory entry once across
overlapping selectors. Unique traversal work is still bounded by
`GODOT_RETAIN_MAX_SEARCH_ENTRIES` with at most `GODOT_RETAIN_MAX_PATTERNS`
selectors per request. A normal whole gate is sized for this explicitly: a
69-script gate emits >= 140 raw streams (69 entry points + the import pass, each
with stdout+stderr) and a 221-scenario playtest >= 442 raw streams before any
on-demand captures or input-dead controls, so `GODOT_RETAIN_MAX_FILES` must be
configured at least that high — the default `64` is a small-run default, and a
short quota is a truthful HARD failure, never a silent truncation. A missing declared
artifact or an exceeded limit makes the call's `passed` false and says so — a
partial retention is never a green. On success, failure, timeout OR an
unexpected error the owned homes are still cleaned, a truthful manifest is
still written, and the original error is preserved. The response keeps its
4000-char excerpts for compatibility; the raw logs do not truncate.


Publishing through an existing **cloudflared** connector is one line. The network
lives in `docker-compose.yml` itself and is selected BY NAME, with no
`external:` and no `-f` overlay — there used to be one, and forgetting it on a
rebuild took the public path down while every container stayed healthy.

```bash
echo 'AITELIER_EDGE_NETWORK=cloudflare_edge' >> .env   # docker network ls → your connector's
```

Confirm the name against `docker network ls` and against the network your
connector is actually on. A name that matches nothing is **created**, not
refused: the container comes up healthy, `127.0.0.1:4444` answers 200, and the
tunnel is dark with nothing logging an error. Leave the variable unset and
AItelier stays on loopback.

Other than that, a clean checkout starts with no pre-existing Docker resources.
The one exception is opt-in: the **zvec-grep** semantic-search sidecar runs from
a locally built image that is not published, so it sits behind the compose
profile `zvec-grep` and a default `docker compose up -d` neither needs nor starts
it (`semantic_search` then answers "unavailable"). A host that has the image
enables it with `COMPOSE_PROFILES=zvec-grep` and `AITELIER_ZVEC_LIFECYCLE=1` in
`.env` (see `.env.example`).
Every capability that needs something outside this repo — the LLM key, web
search, media generation, the Godot gates — is optional, refuses with a message
naming the config it wants, and is listed in
**[docs/external-dependencies.md](docs/external-dependencies.md)**. For the whole path from an empty machine to a finished pipeline — every step, what can go wrong at it, and what covers it — see **[docs/install-route.md](docs/install-route.md)**.

**If a run looks stuck**, read the scheduler tick log rather than the container
log. The scheduler advances one project per tick, so a project that cannot
advance blocks the others — and the tick log is where it says why:

```bash
grep 'outcome=claim_failed' ~/.AItelier/logs/scheduler_ticks.log
# project=my-project outcome=claim_failed run=2f6c30c4
#   error=Required context source resolved to no content: finalize.
```

It rotates (5MB × 3) and lives on the mounted volume, so it survives container
recreation. One line per tick; outcomes are `idle`, `locked`, `run_start_failed`,
`active_claim`, `terminal`, `claim_failed`, `no_claim`, `executed`.

State lives in host `~/.AItelier` (bind-mounted). The port is published on loopback only; expose it publicly via a **Cloudflare tunnel**. With Cloudflare Access in front, **reads are open to any logged-in user and writes are restricted to an allowlist** — set `AITELIER_CF_TEAM_DOMAIN`, `AITELIER_CF_AUD`, and `AITELIER_WRITERS` in `.env` (all listed in `.env.example`). The CLI authenticates to its own container with `AITELIER_ADMIN_TOKEN`.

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
verified status. See [architecture, usage, trust boundaries and rollout](docs/state-graph.md)
and the [offline real-engine demonstration](examples/state_graph_demo.py).
The authenticated `send_director_message`, `list_director_messages`,
`acknowledge_director_message`, and `resolve_director_message` State actions provide
project inboxes with durable delivery events; REST exposes the same closed v2
contract at `/api/state/director-messages/<action>`. The v2 lifecycle distinguishes
explicit-inbox `transient` deliveries from `standing` guidance that remains in a
bounded, redacted PostCompact recovery projection until resolved. Existing v1 rows
migrate as transient without losing their message, delivery, event or idempotency audit.
The [State Project frontend and migration preparation guide](docs/state-project-ui-migration.md)
covers project DAG browsing, exact-run graph versions, protected historical references
and held shadow migration rehearsal.
The [project-first dashboard guide](docs/project-dashboard-ux.md) covers the default State DAG workspace,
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
See the [agent driver guide](docs/state-agent-driver.md) for external evidence,
cursor scope, ownership and handoff rules.

The [2.0 release checklist](docs/release-2.0.md) separates implemented features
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
yet split into a separate minimal wheel. See [the integration/standalone guide](docs/state-external-harness.md)
and [the real own-harness example](examples/external_harness_demo.py).

Design authors can use [lightweight design search and impact](docs/design-search-impact.md)
to find exact-version candidates, record direct conflicts and inspect affected
bindings. These read-only helpers reuse State revisions/baselines; they do not
introduce a solver, vector database or automatic acceptance.

Callers of the native UI text observation option can follow the
[native UI text facts guide](docs/ui-text-facts.md) for a normal example and its
evidence limits.

## Run a director or steward in DSH (no backend)

The director that drives AItelier's projects also runs on its own, as a plugin for
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness): one DSH process, a directory
of plain files, no server or database. Drop a task into its `inbox/`; it records a work item,
freezes a plan from a reviewed template, hands it to a native DSH worker, checks what the worker
delivered (the plan's own commands, not the worker's word), and sleeps when nothing is left. Set
`rootRole: steward` and the same plugin is a long-running assistant you talk to, with a git-backed
memory of what you told it.

It runs the three levels described in
[Three levels: steward, director, worker](#three-levels-steward-director-worker), each a DSH
session with one job and only the tools that job needs.

The steward has **chat channels** on either host. Standalone, `rootRole: steward` with
`channels: true` lets it talk with you on Slack and WeChat as well as in its DSH
([Chat channels](integrations/dsh-director/README.md#chat-channels)). In AItelier itself the backend
is the host and adds more: once your Slack and/or WeChat account is bound on the dashboard (Steward card → **Channels**: Slack is a bot
you DM, WeChat logs in by a QR code shown only there; either binds by sending the bot a six-digit
code), you run most things from your phone:

- talk to the steward, which remembers across channels and the dashboard, and hands your words to
  the right project's director (one per State DAG), relaying what the directors report back;
- answer a director's question by its code (`Q12 ...`), and approve or decline a proposal with the
  exact line `同意 proposal <id>` / `拒绝 proposal <id>` (a few kinds, such as loosening a
  connection's egress guard, are approvable only on the dashboard);
- send photos, PDFs and office documents for it to read, set reminders and get a daily brief, and
  use its connections (web search, image generation, documents, a browser) - anything that acts on
  the outside asks you to confirm first;
- let it answer in bound family group chats, from public projects, family memory and shared
  shopping and to-do lists only, never from your private conversation.

What stays on the dashboard is setup and the sensitive switches: binding accounts, the WeChat QR,
connections and their per-tool permissions, and the capabilities panel. Standalone, without a
backend, you talk to the steward in DSH's web app (and, with `channels: true`, on Slack and
WeChat), and you are the bridge to the directors: there is no handoff, no connections and no
dashboard. The full rationale is in
[Three levels, and why](integrations/dsh-director/README.md#three-levels-and-why).

It is published on npm as [`aitelier-dsh-director`](https://www.npmjs.com/package/aitelier-dsh-director)
(MIT), as a DSH bundle:

```bash
npm install -g @deepseek-ai/dsh@0.3.0-rc.2 pnpm
dsh plugin --profile director add aitelier-dsh-director
```

Then write the profile's own patch (where it keeps its files, which model it and its workers use)
and start it with `dsh --profile director`. Any model behind an OpenAI-compatible endpoint works,
including one on your own machine; it must handle tool calls well. Linux only; it needs python3
with PyYAML and git. Everything - the profile patch, another model, talking to a steward, what to
check when nothing happens - is in
[integrations/dsh-director/README.md](integrations/dsh-director/README.md).

For DSH's plugin market (the optional *Custom plugin markets* bundle, *Discover* tab), add this
index: `https://raw.githubusercontent.com/linxuhao/AItelier/main/market/index.json`.

## Use AItelier from another agent (MCP)

The backend exposes the State DAG tools (`state_graph_help`, `state_graph_read`, `state_graph_write`; see [The State DAG in detail](#the-state-dag-in-detail)) and its pipeline surface as an **MCP endpoint** (`/mcp`, streamable HTTP) — so any MCP-speaking agent can act as a director over the State DAG, or hand a job to a pipeline as a *structured-but-dynamic subagent*: instead of improvising a long multi-step job in its own context (unreproducible, unauditable, at frontier-model prices), the agent delegates it to a deterministic pipeline and gets back a durable trace it can query. The surface is **46 tools** covering the four artefact kinds (pipeline graph, agent roles, prompt templates, custom tools) with list / get / edit on each, plus:

- **`run_pipeline` + `wait_for_run` + `answer_checkpoint`** — start a run (returns immediately; runs are long and may pause for approval) and block until it settles at a checkpoint, completion, *or failure* — push-based, no polling. Checkpoints stay first-class in this frame: the **calling agent** can approve or reject-with-feedback itself, or escalate the decision to its human.
- **the full generate → drive → observe → fix loop** — `generate_pipeline` writes a new pipeline ([how generation works](#generate-a-workflow-from-a-description)), `run_pipeline` + `wait_for_run` + `answer_checkpoint` drive it, `get_run_summary` and the `trace_*` tools say what broke, and the `edit_*` tools fix it. AItelier's scheduler runs the pipeline; the external agent only decides at checkpoints and between runs.
- **the model routing tables** — `get_available_models` says which models this deployment serves and whether each endpoint behind them can actually answer; `add_provider` / `map_model` / `unmap_model` / `delete_*` edit them. Which vendors you use is deployment config, so this is how an agent configures a machine it did not set up.
- **`export_pipeline` / `import_pipeline`** — carry a generated pipeline between machines as **one self-contained JSON bundle**: its graph, its roles *with* their prompts, and any custom tool it needs. Import validates everything before writing, renames safely, and refuses to silently overwrite a same-named tool that differs.

Authorization is **per tool**, not per route: ordinary workflow read tools are open; private State reads and write tools require the same authorization as the web UI (Cloudflare Access allowlist, or `AITELIER_ADMIN_TOKEN` off-tunnel). Without credentials you get a legitimate read-only installation — write tools answer `denied: …` and change nothing.

For **[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)** (`dsh`) there's a ready plugin bundle in [`integrations/dsh/`](integrations/dsh/) — one command installs it into a profile and registers the tools as `mcp__aitelier__*`:

```bash
dsh plugin --profile headless add <path-to>/AItelier/integrations/dsh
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

## Deterministic pipelines (SkillFlow)

When a task fits an existing pipeline, a director (or any MCP agent) can hand it to a
**deterministic, fully audited SkillFlow pipeline** instead of a native worker. Pipelines run on
[SkillFlow](https://github.com/linxuhao/SkillFlow) (MIT, on PyPI as `skillflow-py`, embeddable in
any agent system); a pipeline
run attached to a State node is just another attempt, so its result is a candidate like any
other.

- **Engine-traversed graphs** — during a run the graph is fixed and traversed by the engine, not
  improvised by an LLM. Conditional outcomes may differ and retry paths may contain cycles; loops,
  gates, retries and recovery are the engine's job.
- **Least privilege** — each agent sees only the context it declares, and SkillFlow generates a
  constrained **write tool per declared output** (and gates reads to declared context), so an agent
  cannot read or write a file outside its contract.
- **Fully traceable** — every run keeps an append-only audit trace that is never deleted: each
  step, prompt, model response and tool call.
- **Checkpoints and adversarial review** — approve/reject-with-feedback checkpoints between stages;
  in the DPE pipeline every step is produced by a Green (Maker) agent and reviewed by a Red
  (Checker) agent before it advances.
- **Config-agnostic** — a pipeline can be anything; nothing in the engine is hardcoded to one
  workflow.
- **Structured but dynamic** — *between* runs an agent can generate a new pipeline from a
  description, drive it, read the trace of what broke and edit it, all over MCP.

The bundled **DPE** pipeline delivers software (research → architect → plan → implement →
verify); [Generate a workflow from a description](#generate-a-workflow-from-a-description) builds
new ones.

### See it in action

**Browse a live deployment right now: [aitelier.linxuhao.app](https://aitelier.linxuhao.app)** (public read access). Open any run and watch the pipeline graph with the **current step highlighted and its trace streaming live beside it** — for example, [a real game-feature run](https://aitelier.linxuhao.app/#/projects/jinyong-hud). Reads are open to anyone; writes require the Cloudflare Access allowlist ([how that split works](#run-with-docker--cloudflare)).

A typical run with the DPE software-delivery pipeline:

1. **Describe what you want.** Start a run with your goal: from the CLI (`aitelier --oneshot "build me a todo app"`), or with `run_pipeline` over MCP from your own agent or a director.
2. **Watch it work, with checkpoints.** Research → Architect → PM → per-task Plan/Implement/Review → Final Verification. It **pauses at review checkpoints** so you can **approve** or **reject with feedback** (e.g. *"the design is missing input validation"*) and watch the agent revise.
3. **Inspect the trace.** Every prompt, response, and tool call is in an append-only audit log — answer "why did it do that?" for any step, after the fact.
4. **Run the result.** The generated project (code + tests + README) lands in your workspace, ready to run.

#### Recorded demo: the e-commerce run

The DPE pipeline planning, building, and reviewing a real e-commerce app — a customer storefront **and** an admin panel — end to end: **66 pipeline steps, 0 failures, entirely on cheap non-frontier models** (DeepSeek — no GPT/Claude/Gemini in the loop). *Separately*, when a bug report was later fed back in, AItelier diagnosed and fixed its own code (see below).

**The generated app — customer storefront & admin panel** (from a single goal, pure Python standard library)

**📂 Browse the full generated source: [linxuhao/aitelier-e-commerce-store-demo](https://github.com/linxuhao/aitelier-e-commerce-store-demo)** — every file was produced by the pipeline (the commit history *is* the build log); only its README is hand-written.

| Customer storefront | Admin panel |
| --- | --- |
| ![Client](docs/demo/aitelier_client_demo.gif) | ![Admin](docs/demo/aitelier_admin_demo.gif) |

> Browse → cart → checkout → order confirmed, and admin login → dashboard → add / edit / delete.

**Every decision is auditable — the trace API**

![Trace API](docs/demo/aitelier_trace_api_demo.gif)

> 1000+ durable records per run — every prompt, model response, tool call, and Green/Red review verdict — queryable by step or category.

**What this run demonstrates**
- The **goal-loop fired autonomously** (final verifier → back to planning → converged on the next pass) — not scripted.
- Re-pointed at the existing codebase with a bug report, AItelier **diagnosed the root cause and authored the fix itself**.
- The intelligence is in the **orchestration**, not the model bill — the whole pipeline runs on DeepSeek `v4-flash` / `v4-pro`.

> Honest caveat: the cart bug above slipped past the pipeline's verifier because it reviews code *statically* and doesn't yet run the app — see [Project status](#project-status) and [Roadmap](#roadmap). Finding it required running the app by hand; AItelier then fixed it.

### Generate a workflow from a description

**Don't want to hand-write a pipeline? Describe it.** ✅ *Works today.* From any external agent [over MCP](#use-aitelier-from-another-agent-mcp), the `generate_pipeline` tool turns a plain-language workflow into a real, runnable [SkillFlow](https://github.com/linxuhao/SkillFlow) pipeline — grounded in the live tool registry, self-provisioning any tools it needs, and gated before it ships. No YAML by hand, no server restart.

1. **Describe it.** *"Make a pipeline that researches a topic, drafts a summary, then fact-checks it."* The grounded `pipeline_forge` generator surveys the real tool registry → designs the graph → **builds and registers any missing tools** → emits the config → passes a 3-part gate (lint + registry check + dry-run smoke) → pauses at a review checkpoint.
2. **It's registered automatically.** On approval the graph lands under a namespaced name like `gen_research_draft_factcheck` (the `gen_` prefix can never clash with a built-in config).
3. **Run it by name.** *"Run it on 'CRISPR gene editing'."* → `run_pipeline` launches it, and it shows up in the dashboards — and the trace — like any other run.
4. **Iterate in place.** *"Add a citation step and run it again."* → re-describe it under the **same name** and it's **updated in place**; the next run uses the new version.

Every generated run gets the same deterministic execution, human checkpoints, and append-only trace as the DPE pipeline. Generated pipelines are stored as gitignored user data under `~/.AItelier/configs/`, so they survive a restart but never land in the repo. This is the working core of the [no-code workflow platform](#roadmap) — the visual builder on top of it is still to come.

## Configuration

To change which models or agents the pipeline uses, edit the config files directly:

- **`llm_providers.json` + `model_routes.json`** — providers, endpoints, and which endpoints serve each model name; the full story is [docs/models-and-providers.md](docs/models-and-providers.md).
- **`agent_configs/`** — per-role model, template, tools, and thinking settings. Every agent's model is just a YAML field here: the DPE pipeline roles live in `dpe_default.yaml`, and the requirements-conversation graph (`configs/meta_conversation.yaml`) takes its models from the `intent_detector` and `meta_conversation_agent` roles in `meta_conversation.yaml` — configurable exactly like the pipeline roles. (Its `meta_agent` and `compacter` sections configured the retired chat butler and are read by nothing now. The `/api/meta` Q&A routes' `MetaConversationAgent` does not read this file: it takes the `meta_conversation:` section of an optional `dpe_roles_config.yaml`, else built-in defaults.)
- **`templates/`** — the LLM prompt templates each step uses
- **`AITELIER_HOST_AGENT_MODEL`** (env, default `ark/deepseek-v4-flash`) — the model for skillflow *host-delegated* agents. A **generated** pipeline ships its agents as `model:"host"` with the prompt embedded; AItelier maps that single token to this one model, so you don't declare a per-role config for them (see [Generate a workflow from a description](#generate-a-workflow-from-a-description)).

## How it works

The steward, directors and workers are DeepSeek Harness sessions run by the plugin in
[`integrations/dsh-director/`](integrations/dsh-director/). In the backend, `core/dsh_driver.py`
keeps one resident director per State project (the reserved project `aitelier-home` gets the
steward role) and wakes it on State changes and inbox messages; State stays the authority for
goals, claims, attempts and acceptance ([docs/dsh-driver.md](docs/dsh-driver.md)).

Deterministic pipelines are **SkillFlow graphs** of stateless agent steps. The SkillFlow engine owns traversal, tool execution, checkpoints, and the durable trace; AItelier supplies the agents, templates, tools, and UI.

Agents never hold state in memory. Each step receives its context from the outputs of prior steps, writes its results into a per-step staging directory that the engine validates and then promotes, and every promoted change is committed to **Git (event sourcing)** — so any run can be replayed or inspected after the fact. A scheduler drives the loop one step at a time: `advance → claim → execute → confirm`. The default DPE pipeline applies this to software delivery, but because a pipeline is just config, the same engine runs any auditable multi-agent workflow.

As a codebase, AItelier is a **host application** on top of the SkillFlow framework:

- **Configs** (`configs/`, `agent_configs/`) — pipeline graph and LLM agent definitions
- **Templates** (`templates/`) — per-step LLM system prompts
- **Tools** (`aitelier/tools/`) — AItelier custom tools + SkillFlow native tools
- **Core** (`core/`) — agents, scheduler, AI router, DB, workspace
- **API** (`api/`, `web_api/`) — the CLI backend, plus an early multi-tenant Web backend. Includes admin endpoints (`/api/admin/`) for user tracking with per-user delete, writer-only access via Cloudflare Access, and the MCP endpoint (`api/mcp_router.py`, served at `/mcp`) that exposes the pipeline surface to external agents.
- **Web** (`web/`) — Svelte 5 + Vite SPA, compiled to `web/dist/` and served by FastAPI
- **CLI** (`cli/`) — Rich TUI dashboard

## Roadmap

Building on the foundation that works today ([Project status](#project-status) above), in priority order.

**🚧 Next (designed, not yet built)**
- **Runtime-verifying delivery** — the final verifier reasons about code *statically* today; next it boots the generated app and smoke-tests it, so the goal-loop triggers on real runtime failures, not just static review.
- **The managed platform** — multi-tenant workspaces, a no-code visual workflow builder, shareable/managed runs, and the audit & compliance tooling teams need to deploy agents in production.

**🔭 Longer-term (the bet, not a commitment)**
- **The open format as a standard** — if SkillFlow's YAML becomes a common way to *define* agentic workflows, every config in the ecosystem runs natively here.
- **Audit-first & EU-resident** — position the immutable, never-deleted trace as the compliance-grade record that environments like the EU AI Act's traceability requirements demand.

## Tests

```bash
pytest tests/unit/ -v          # 10,051 tests (default addopts selection)
pytest tests/integration/ -v   # 1,031 tests (default addopts selection)
pytest tests/ -v               # full suite: 11,529 tests (default addopts selection)
```

Counts are what `pytest --collect-only -q <path>` reports on this tree, measured 2026-11-09 at `f52d8747`; each number belongs to the path named on its own line, and they drift as tests are added. Run them only in a throwaway container (see `AGENTS.md`), never inside the production container.

Plain `pytest` selects every tier (it is the repository gate); for a fast local run add `-m "not network and not docker and not baked_toolchain and not slow"`. Tiers, parallel runs and duration-based sharding: [tests/README.md](tests/README.md).

## Web Frontend

A **Svelte 5 + Vite** SPA (`web/src/`); the compiled bundle (`web/dist/`) is served directly by the FastAPI backend. It ships in **8 languages** (en, zh-CN, zh-TW, ja, ko, fr, de, es) with live language switching.

```bash
cd web
npm install && npm run build    # compile to web/dist/
npm test                        # vitest (stores, lib, views)
npm run lint                    # ESLint + eslint-plugin-svelte
node audit-i18n.mjs             # verify every t() key exists in all 8 languages
```

The DPE pipeline's test step gates node projects automatically: it finds `package.json` (root or one level deep, e.g. `web/`) and runs `npm ci` + `npm run build` + `npm test`, folding failures into the goal-loop.

## License

AItelier is open source under the [MIT license](LICENSE), as is the pipeline engine it runs on, [SkillFlow](https://github.com/linxuhao/SkillFlow).


## Output destinations and this engine build

Code agents use `output.target: code` to write directly to their run worktree;
plans and reports retain `output.target: artifact` and artifact publication.
See [migration and restart guide](docs/output-target-migration.md). This checkout exact-pins the reviewed public engine release; install with
`pip install -e .`, or rebuild the Docker image.
