# Built-in DSH driver MVP

Each State DAG can run one resident DSH process. Start/stop it from **Driver
status** on the dashboard or project catalog. Repeated starts reuse the same
process, driver token, private notebook and persisted session (a new session
segment once its log outgrows its limit, "Root session segments" below). In the production
host runtime, backend restarts leave drivers running; the independent host
service resumes enabled drivers after its own restart and retries failed
processes with a delay. Starting a driver authorizes work within that project's
existing State rules, so do not start one alongside another controller doing the
same work.

State remains the authority for goals, claims, attempts and acceptance. The
driver uses DSH's native subagents and AItelier's existing MCP pipeline tools.
Native local children support `send_message` and automatic completion notices;
external providers retain their own one-shot or continuable behavior.

The runtime subscribes to State changes and the private driver inbox together,
persists both cursors, and wakes the DSH inbox automatically. There is no driver
`wait` tool: a final reply leaves the agent idle and subscribed. State changes,
including newly reported project issues, inbox messages and native worker
messages/completion wake it while idle or queue input at the next active step.
Normal transport timeouts spend no model turn. An active director receives a
task review after 15 idle minutes; running work, shutdown and explicitly stopped
goal phases do not generate review ticks. While this
resident process supervises its project it renews its own claims and attempts
every 20–30 minutes. Stopping it stops that supervision and renewal. Pipeline
runs remain governed by their existing State lifecycle; stopping the driver
does not silently cancel a pipeline.

DSH's automatic compactor is enabled. Only on the first model request and once
after each successful compaction, the runtime injects:

- Node names and current statuses, without full acceptance/goal text.
- The project's current driver-note index and the driver's own private index.

The director mandate is a native persisted DSH goal. Goal visibility, the State
protocol index and runtime operating instructions are separate system sections;
they are not copied into these project snapshots.

Each injection is a durable `aitelier-driver-state` message keyed to the last
successful compaction event. Ordinary State changes, inbox messages and tool
steps do not append another full snapshot. Process resume reuses its committed
snapshot; failed compaction adds none. Pressure compaction and overflow recovery
both receive fresh State before the next model request, including overflow
retries that do not run another pre-step. Normal event notifications continue;
query live State explicitly when needed between snapshots.

Note bodies stay addressable through State reads. `grep_chat_history(pattern)`
searches this driver's complete native raw session logs, oldest first: every
earlier root session (see "Root session segments" below), then the live one,
including messages shadowed by compaction. It returns the searched `sessions`
and, per match, its `session_id`, event sequence number, event type, matching
lines and excerpts. Literal search is the default; `regex`, `ignore_case`,
`after_session` + `after_seq` (from `next_after_session` / `next_after_seq`;
`after_seq` counts within `after_session` and needs it once there are earlier
sessions) and `limit` support focused follow-up searches. An earlier session
whose log cannot be found is listed in `unreadable_sessions`. There is no second
chat-history store or search index: each search decompresses the earlier logs it
reaches from their start, about 7 s per 128 MiB segment.

### Root session segments

DSH loads the whole log of the session it resumes into memory, about 9-11x its
zstd size (measured 2026-12-21: a 638 MiB log no longer fit the ~4 GB heap and
the driver failed every start). A driver's root conversation is therefore a
chain of segments: `dsh_drivers.session_id` is the live one and
`previous_sessions` (JSON, oldest first) lists the retired ones. The host
supervisor restarts a `dormant` driver whose live log has reached
`SESSION_ROTATE_BYTES` (128 MiB) into a new session `aitelier-<driver_id>-<n>`:
a dormant driver has no turn and no live worker. DSH lets a worker be messaged
only by the root tree that created it, so a new session cannot resume a worker
of the old one. From `SESSION_ROTATE_BYTES` on (`AITELIER_DSH_ROTATE_BYTES`, the
director's `rotateBytes`) the root's `subagent` dispatches are therefore refused
with `session_rotation_pending`: the running workers finish or hand back their
plans, and the director calls `idle_dormant`, which then waits only for live
workers and unwatched background jobs. Its claims and undispatched plans are
the driver's, not the session's, and carry over; the host moves it at once. A start
(crash, deploy, fallback restart) moves to a new session only at
`SESSION_START_ROTATE_BYTES` (256 MiB), still within what one process loads.
When it strands a worker's plan, the new root's resume wake reports it as
`root_session_retired` with the worker's `worker_handoff` (its last summary and
newest conversation, bounded): the brief of a fresh worker for the plan, or what
the director reads when it takes the plan over itself with `todo_rebind`. Background jobs started under an earlier
session still count as the director's for `watch_process` and `idle_dormant`. Retired logs stay on disk
unchanged. The new session's first State snapshot names the earlier sessions and
adds the previous session's last compaction summary and its newest conversation
after that summary (up to 24,000 characters); the goal, State context and notes
are seeded as for any new session. Earlier logs are read frame by frame from disk
(`integrations/dsh-director/lib/session-log.mjs`): a full search of the 638 MiB
log took 36 s at 0.25 GB resident, and the handoff of its last summary 1.2 s.

`send_user_message(request_key, project_id, subject, body, segments?, refs?,
reply_to_message_id?)` stores one durable message from the driver to the project's
user instead of leaving the reply inside the session log. `segments` is an optional
list of tagged blocks, each `{kind: "info"|"question", text, id?}`; a `question`
block asks the user something, and its `id` (1 to 64 letters, digits, `.`, `_`, `:`
or `-`, assigned by the service when omitted) is the citation key. The user's
answer comes back as their message carrying `answers: [{message_id, segment_id}]`,
naming the question it answers. `refs` takes the optional `node_key`, `attempt_id`,
`issue_id`, `claim_id` and `subagent_id` context keys, and `reply_to_message_id`
links one of the user's messages. The dashboard keeps open questions in a permanent,
foldable box between the thread and the composer, so an info message cannot wash
them away. It is idempotent per (driver, request_key): the same payload
returns the same message id, and a different payload under the same key is
refused. The dashboard lists those messages newest first under **Driver status**
(`GET /api/dsh-drivers/<project>/messages`, reader permission), with the sending
driver and its time, and does not need that driver to be online or its run
records to exist. A message is presentation only: it never grants a permission,
answers a checkpoint, verifies a node or becomes State evidence.

The dashboard shows all non-retired registered drivers and their online count,
then the same counts per DAG, currently active DSH-native subagent activations
(including nested children), and running pipeline attempts bound to the DAG.
Stopped/failed managed processes count as offline immediately. Native subagent
counts come from paired runtime start/end events, not historical registration
rows. External agents' internal workers are not introspected by this MVP.
Runtime details use the existing private reader permission.

## Runtime and configuration

The production runtime is the user service `aitelier-dsh-host.service` (template
in `deploy/`). It runs `python -m core.dsh_host` on the host, using the same
`dsh_drivers` rows and per-driver state directories as the backend. The shared
`dsh-drivers/runtime.json` setting `{"mode":"host"}` disables backend process
launch/shutdown. Dashboard start/stop updates the existing enabled rows; the
host reconciles them every second. Atomic process markers expire after 15
seconds, so a dead host supervisor cannot leave workers counted online. An
exclusive flock prevents duplicate supervisors; systemd owns all child processes.
The backend retains its Docker deployment.

The host installation at `~/.local/share/aitelier-dsh/releases/<fingerprint>/`
uses Node 24 and the pinned DSH dependencies from the same Dockerfile stage as
the image. The service connects to the
backend via `http://127.0.0.1:$AITELIER_PORT` (4444 unless `.env` sets it; `--api-url`
overrides), retains per-driver tokens, and uses the host's
existing GitHub secret-file credential helper. Provider API keys remain in the
backend model gateway. No Docker socket is mounted into the backend.

The Docker image also installs `@deepseek-ai/dsh@0.3.0-rc.2` and its lockfile outside
the live source mount, together with Node 24. Rebuild the image to install this
runtime; restarting an old image does not install it. No production deployment
is performed by the implementation tests.

Driver state lives under the configured AItelier data directory's `dsh-drivers/`:
one private directory per generated driver identity. Tokens are mode 0600 and
never appear in dashboard responses. DSH sessions and the cursor file survive
backend restarts. Output/errors go to the driver's private `runtime.log`.

The initial route defaults to `aitelier / driver`. Root, native workers and
compaction use the host's existing `AIGateway`: one sticky gateway per native
session, with normal failover and secret-file resolution. The `driver` route
tries OpenCode Go DeepSeek V4.1 Flash → DeepSeek official. Go uses
`https://opencode.ai/zen/go/v1` with `GO_API_KEY`. Free candidates were removed
after direct calls and a client-compatible request probe both returned 429.
The existing `flash` rotate pool is unchanged. Provider keys stay in the host
gateway, outside DSH.
The bridge preserves text, reasoning and tool-call history. Image blocks are
forwarded as model vision input: each image attachment is read through DSH's
durable attachment service and sent as an OpenAI-style `image_url` data URL
(`integrations/dsh-driver/model.mjs`); an image that cannot be resolved fails the
request instead of being silently dropped.
An explicitly selected `deepseek-official` provider can still use the mounted
`DEEPSEEK_API_KEY` in DSH's private credential store. The route chosen at
creation is kept on subsequent starts.

## Install and update the host service

The repository installer is `deploy/install_dsh_host.py`; the `.service` beside
it is a template and must be rendered rather than copied directly (prerequisites
are listed in the steps below). It can
run before any AItelier container exists. No global Node, npm or DSH install is
required: `docker build --target dsh-runtime` installs the committed npm lockfile,
then a temporary, never-started container exports Node and its dependencies.
The temporary container is removed. Versioned installation directories avoid
overwriting modules used by active drivers.

### Resident DSH drivers: install from a clean checkout (Linux)

(To run one director or steward with no backend at all - a single DSH process and plain files -
see [Run a director or steward in DSH](steward-and-director-in-dsh.md).)

The optional built-in director runs **one DSH driver per State DAG on the host**;
the AItelier backend stays in Docker. Drivers and native subagents have full
access as the installing Linux user, use independent worktrees, and can call
Git, Docker and installed agent CLIs. State, inboxes, model routing, live history
and driver controls remain in AItelier's dashboard. AItelier pytest still runs
only in disposable containers, not on the host or in the production backend.

Prerequisites: Python 3.12+ with `venv`/pip, Git, working Docker with Compose v2,
and a systemd user session (`systemctl --user`). Use the same user and `HOME` for
the backend and drivers. On Ubuntu/Debian, install `python3.12-venv` if
`python3.12 -m venv` reports missing `ensurepip`. Complete the model-key setup in the README's [Quick Start](../README.md#quick-start).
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
[Standing director goal](#standing-director-goal-and-connection-recovery).

The installer creates the identity pepper secret if absent, enables driver
identity in `.env`, and selects host mode in `~/.AItelier/dsh-drivers/runtime.json`.
It preserves existing credentials, sessions and cursors. It does not create
projects or start their agents: open **Driver status** on the dashboard and
start the desired State DAG's driver. That driver's own token is provisioned
by AItelier. The checkout may live outside `~/AItelier`.

**The steward** (the owner's assistant, with Slack/WeChat channels) is the
driver of one reserved project, `aitelier-home`, and a fresh backend has none:
create that project and start its driver on the `steward` route once, as
[The steward](#the-steward-project-aitelier-home) shows.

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

See [Installer options, migration and driver API](#installer-options-migration-and-driver-api)
below for options, existing container-driver migration and state paths.

### Installer options, migration and driver API

`--no-start` prepares `.venv` (including `pip install -e .`), the runtime, shared
state, a new identity pepper if needed, `.env` and the generated user unit.
Start the backend with that `.env`, then enable/start the user unit. For a
backend that already uses driver identity, omit `--no-start` to enable/start
the service immediately. This does not restart an already-running service or
any Docker service; a modified unit takes effect on its next restart.

```bash
python3.12 deploy/install_dsh_host.py --help
```

Paths are resolved from the checkout and installing user's `HOME`; neither the
author's username nor `~/AItelier` is required. `--repo`, `--runtime-dir`,
`--api-url` and `--service-name` support explicit installation locations and
isolated rehearsals. `AITELIER_SECRETS_DIR` follows the invoking environment or
`.env`, defaulting to `~/.aitelier-secrets`; it must be a host path. The data
root follows the Compose contract, `$HOME/.AItelier`. Preserve the original
`AITELIER_DRIVER_TOKEN_PEPPER` when restoring an existing identity database:
the installer refuses to silently replace it. Model and GitHub keys are never
printed or embedded in the unit; Git uses the repository's secret-file helper.

For an existing container-mode installation, stop its managed drivers through
the dashboard before running the installer. It refuses to switch an enabled
container controller into host mode, preventing duplicate roots. Existing
driver tokens, sessions, notes and cursors stay in place and the same drivers
can then be started on the host. If driver identity was previously disabled,
recreate the backend with the updated `.env` before starting project drivers.

`loginctl enable-linger "$USER"` (in the steps above) may require administrator
authorization on your distribution. Stopping the user service preserves enabled
driver rows, so its next start resumes those sessions. To keep one driver off,
stop that project through the dashboard instead.

Existing authenticated writers can use:

```text
GET  /api/dsh-drivers
POST /api/dsh-drivers/{project_id}/start   {"provider":"...", "model":"..."}
POST /api/dsh-drivers/{project_id}/stop
```

The dashboard's Start button posts `{}` to the start endpoint. An ABSENT `model`
is not the same as naming `driver`: with no model named, the start takes the
project's role route — director -> `driver` for every ordinary project, and
steward -> `steward` for the reserved project `aitelier-home`. Naming a `model`
still overrides that project's row, so the previous workaround of sending a
hand-written request naming `steward` is no longer needed:

```bash
curl -X POST .../api/dsh-drivers/aitelier-home/start -H 'X-AItelier-Admin-Token: ...' -d '{}'
# provisions aitelier-home with model=steward (ordinary projects get driver)
curl -X POST .../api/dsh-drivers/aitelier-home/start -H 'X-AItelier-Admin-Token: ...' -d '{"provider":"aitelier","model":"my-route"}'
# an explicitly named model wins for that project's row
```

The runtime-only context/activity/heartbeat endpoints authenticate the exact
managed driver token. For a local development installation, `AITELIER_DSH_BIN`
can select an installed DSH executable and `AITELIER_DSH_API_URL` overrides the
default loopback backend URL. Use a complete `dsh` installation from this pinned
version, not an older globally installed command.

## The steward (project `aitelier-home`)

The steward is not a separate service: it is the driver of the one State project
whose id is exactly `aitelier-home` (`core/dsh_driver.py` `RESERVED_ROLES`). Any
other project's driver is a director. A fresh backend has no such project, so
there is no steward until you create it and start its driver, once:

1. In the dashboard's project list, **New project**: id `aitelier-home` (exactly),
   any title, and leave "start driver" **unticked**.
2. Start its driver on the `steward` route (the dashboard's start button, on a
   project that has no driver yet, picks the `driver` route instead):

   ```bash
   curl -fsS -X POST http://127.0.0.1:4444/api/dsh-drivers/aitelier-home/start \
     -H 'Content-Type: application/json' -H "X-AItelier-Admin-Token: $AITELIER_ADMIN_TOKEN" \
     -d '{"provider":"aitelier","model":"steward"}'
   ```

   The header carries the admin token your `.env` sets (`AITELIER_ADMIN_TOKEN`;
   export it in this shell first); without a write gate it is not checked. The
   route is kept on every later start.
3. The project list now shows the **Steward** card pinned first.

The `steward` route needs a vision-capable candidate (it reads photos and PDF
pages); the keys it uses are listed under [Resident DSH drivers](#resident-dsh-drivers-install-from-a-clean-checkout-linux). On the host, the steward
needs `pypdfium2` in the checkout's `.venv` to read PDFs and `ffprobe` on the
service's PATH for voice and video messages; `deploy/install_dsh_host.py`
installs the first and reports the second. Its memory dates things in the
host's own time zone unless the unit sets `AITELIER_DSH_MEMORY_TZ` to the
owner's IANA zone (template:
`integrations/embed-server/systemd/21-memory-tz.conf`).

The fixed words the steward's chat channels, question pushes and confirmations
show the owner, the lines code posts into a bound group (bind, quota and media
notices, the withheld sentence), and the reply phrases its prompt names, follow
one setting:
`AITELIER_OWNER_LANGUAGE` in the repository `.env`, `en` (the default) or `zh`
(`core/owner_text.py`, `integrations/dsh-director/lib/owner-text.mjs`). The
backend and the DSH host both read that line; a running steward takes it at its
next start. Either language's phrase decides: `approve proposal <id>` or
`同意 proposal <id>`, `decline proposal <id>` or `拒绝 proposal <id>`, and
`confirm <code>` / `cancel <code>` or `确认 <code>` / `取消 <code>` - always the
whole message, exactly, lower case.

**Restarting the steward** (after adding channel tokens, for example): its
profile is written at start, so stop and start the `aitelier-home` driver from
the dashboard's driver controls, or with the same API:

```bash
curl -fsS -X POST http://127.0.0.1:4444/api/dsh-drivers/aitelier-home/stop -H "X-AItelier-Admin-Token: $AITELIER_ADMIN_TOKEN"
curl -fsS -X POST http://127.0.0.1:4444/api/dsh-drivers/aitelier-home/start -H 'Content-Type: application/json' \
  -H "X-AItelier-Admin-Token: $AITELIER_ADMIN_TOKEN" -d '{}'
```

**Chat channels.** Slack: `integrations/dsh-channel-slack/README.md`. WeChat:
`integrations/dsh-channel-wechat/README.md`. A channel accepts messages only from
the one account bound to it: open the Steward card → **Channels** → **Bind**,
and send the six-digit code to the bot from that account within its lifetime.

## Standing director goal and connection recovery

The director mandate is a text file, read only for backend-managed directors
(the ones the backend starts through `integrations/dsh-driver`). A standalone
director on the local host never reads it; its standing goal is the host's
`objective` (see `integrations/dsh-director/README.md`). The runtime reads the deployment's own
mandate, `director-goal.md` in the AItelier data root (`$AITELIER_HOME`, else
`~/.AItelier/director-goal.md`), when that file exists, and otherwise the
repository's neutral default, `integrations/dsh-driver/goal.md`. The default
grants no standing authority: it tells the director to ask the owner before
anything that leaves the machine or cannot be undone (push, publish or release,
deploy, shared or production systems, spending, contacting anyone).

**The override is an authorization the operator grants.** Every backend-managed
director on the host runs with full access as the installing user and no approval prompts (see
below), so whatever `director-goal.md` says it may do, it will do without asking.
Read it before the first driver start, and write in it only what the owner
allows: the project's scope, which outward actions are allowed and within what
bounds (for example "may push to the project's own remote branches"), which
models or providers to prefer, and what to clean up. Keep it owner-readable only
(`chmod 600`). `{{project_id}}` is replaced by each project's id. A file that
exists but cannot be read (or is empty, or a link to a missing file) stops every
backend-managed director at start with `director goal override <path> ...` in the host journal
(standalone directors are unaffected);
it is never replaced by the default silently. The steward has no mandate and is
not affected.

The chosen text seeds each project's standing director mandate
as a native DSH goal when its session has no current goal, and re-seeds an ACTIVE
goal's objective from it on every start (see "Deploying a changed mandate"). The native goal starts
the first director round. When that round ends, the runtime disarms immediate
native continuation without changing the durable active phase, objective or
round counters. Automatic notifications and idle reviews resume work instead of
holding a wait tool open or generating an immediate loop. A stable root-only
system section reads the actual persisted objective, making it visible after
pressure/overflow compaction without duplicating it in State snapshots. Protocol
and runtime tool instructions have their own system sections; native children
keep their assigned task instead of inheriting the director's goal.
Retained project-inbox messages are delivered after the first native goal round
is admitted, so bootstrap messages cannot displace that round.

Session resume preserves goal identity, counters and the existing project
snapshot; an active goal's objective follows the mandate file. The enabled resident host explicitly re-arms an active goal
after restart, while paused, blocked, completed and explicitly cleared goals remain unchanged.
Native round limits remain in force; restart does not reset them or bypass a
blocker. No additional goal store or scheduler is introduced. The director
maintains State/note/inboxes, checks issues and unfinished delivery beyond the
frontier, prioritizes critical defects, and runs independent native subagents
in parallel when actionable work exists. The owner's push/publish scope,
model preferences and cleanup policy belong in the deployment's override, not in
the repository default. At each scheduling
round, new task or worker completion, the director checks ready work and free
workers, dispatches bounded implementation/investigation/verification by default,
and focuses on prioritization, acceptance and integration. An assignment is a
frozen todo plan expanded from a repository template (State attempt, source
base, owned checkout, goal and the template's params) plus a native child; see
“Todo plans”. `run_pipeline`
stays available but is no longer the default. The director continues
independent work and refills available slots after review.
Small fixes, urgent mitigation and work requiring the director's current context
can still be handled directly. Concurrency follows real independent work.

Host drivers use `danger-full-access` and `approval=never`. Startup explicitly
updates resumed sessions through DSH's permission preset API, replacing the old
workspace-write pin. Native children inherit full access and can work in their
own external worktrees with writable Git metadata. Use native file/bash tools
for development, fetch/merge/commit/push and Docker. Each writer still needs an
independent checkout, and AItelier pytest runs only in disposable offline
2-CPU/2-GiB containers, never directly on the host or in production. The backend
binding `/app` maps to the host deployment checkout; other source paths are
unchanged. This profile mounts native Spawn/Fork only. Claude Code and Codex external subagent providers
are not mounted by this MVP; naming a preferred model in the goal does not
install a provider or change the host adapter's default model.

Native Spawn and Fork subagents use the `worker` model route; the director keeps
its configured model (normally `driver`). The completion bridge also identifies
children by their native session id, so resumed children with an old inherited
model selection still use `worker`. Each child binds one gateway: successive
children round-robin over `worker.rotate`, while all tool turns in that child
stay on the same provider unless an endpoint fails. The example pool contains
OpenCodeGo and Ollama Cloud DeepSeek V4.1 Flash, using the existing `GO_API_KEY`
and `OLLAMA_API_KEY` secret files, and falls back to pay-as-you-go DeepSeek
(`DEEPSEEK_API_KEY`) when neither can serve, so an install holding only the
DeepSeek key can still dispatch workers. The keys each route needs are listed in
[the clean-checkout steps](#resident-dsh-drivers-install-from-a-clean-checkout-linux).

The State subscription requests a 240-second wait, below Node fetch's default
300-second response-header timeout. Ordinary timeouts stay inside the runtime
without model turns. Transport failures retry there too, include the underlying
error code/cause in the status, and clear the displayed error after a successful
subscription response, including an empty timeout response.

## Project coding for the driver and native workers

The former container runtime's `project_work` bridge is not mounted for host
drivers. Old history describing read-only Git, absent Docker or mandatory
`project_work` is superseded by the injected host execution context.

For container-mode installations, `project_work` is a host-scoped native tool, available to the root and every
native child. It sends the actual caller session id with the driver's own token.
The backend validates the assigned State attempt owner/fence and resolves Source
from the project's State binding. Each session/attempt gets a separate existing
Coding Mode workspace: `open`, `read`, `write`, `edit`, `bash`, `deliver`, `push`.
No planning run or additional approval is created. The existing Code Mode
controller still supplies write admissions, conflict-safe Source delivery and
path-scoped commits; its host launcher supplies isolated CPU shells/tests.

For concurrent DSH workers, unrelated Source HEAD movement is allowed during
commit only when every delivered path still matches its original HEAD/index
before-state. The commit CAS uses the current HEAD under the existing admission.
Interactive Coding Mode keeps its original default behavior.

`deliver` accepts `commit_message` and returns `source_head`; `push` requires that
exact `expected_head` and pushes normally to Source's configured origin/current
branch. No caller URL, force push, owner token or Docker socket is exposed.
State project ids also work as `run_pipeline.against_project`: a missing run id
resolves the authenticated State source binding. Exact retained reviews continue
to use their original execution project id.

## Tool discovery

The driver and native Spawn/Fork children keep native coding and coordination
tools directly available; there is no wait tool. MCP definitions stay in DSH's live registry but
are omitted from ordinary model requests. Two runtime tools provide access:

- `search_tools(query, limit=5)` searches tool names/descriptions and returns the
  matching full parameter schemas, up to 10 tools. Use an exact name to inspect
  one known tool. Newly connected, changed or removed MCP tools are reflected
  immediately in the caller's catalog.
- `call_tool(name, arguments)` invokes that exact tool through DSH's existing
  execution chain. For example, after searching for `list_pipelines`, call
  `call_tool(name="mcp__aitelier__list_pipelines", arguments={})`.

A director can also be given four optional local MCP services: AgentMCP (media,
OCR, PDF, web), devmcp (files, bash, subagent jobs), zvec (semantic code search)
and pwmcp (a Playwright browser). None is connected by default: each is
registered only when the host service's environment names its URL, so a fresh
install never probes ports another program may own. A service being down does
not block driver startup, and an empty value is the same as unset. For example,
a drop-in `~/.config/systemd/user/aitelier-dsh-host.service.d/12-local-mcp.conf`:

```ini
[Service]
Environment=AITELIER_DSH_MCP_AGENTMCP=http://127.0.0.1:9003/mcp
Environment=AITELIER_DSH_MCP_DEVMCP=http://127.0.0.1:7676/mcp
Environment=AITELIER_DSH_MCP_ZVEC=http://127.0.0.1:7999/mcp
Environment=AITELIER_DSH_MCP_PWMCP=http://127.0.0.1:8931/mcp
```

Then `systemctl --user daemon-reload` and restart the host supervisor, with
native workers settled. Upgrading an install that relied on the former built-in
ports (the four values above): create this drop-in and `daemon-reload` BEFORE the
checkout is updated. The unit runs the checkout with `Restart=always`, so any
restart after the update but before the drop-in is loaded provisions directors
without these services; the old code reads the same values, so placing it first
changes nothing. `AITELIER_DSH_MCP_PWMCP_DRIVER_PORTS` rewrites the
browser URL's port per driver and needs `AITELIER_DSH_MCP_PWMCP` set. The
steward is given none of the four. The driver never starts these external
services itself.

The standing instructions include an AgentMCP example: search for
`agentmcp image` (or OCR/PDF/audio/video), inspect the returned parameter schema,
then call the exact returned tool name with those fields. Media-tool definitions
remain deferred for both the driver and native children.

The caller's actual agent scope owns lookup, restrictions and execution; the
root's local registrations/restrictions are not substituted for a child. This
changes presentation, not permissions. Known names do not require a prior search.
The wrapper preserves tool validation, cancellation, rendered text/images,
errors and additional context. Its durable call records the target name and
arguments, and its result records the target's rendered output.

Search results enter history only when requested. Compaction needs no catalog
injection or persistent loaded-tool list: search again for a schema when needed.
The native tool prefix stays fixed across searches, which also works with the
host adapter's ordinary function calling and multi-provider failover. Merely
setting DSH's `deferLoading` flag or selecting PTC would not provide this: the
current host adapter does not support incremental tool declarations, and PTC's
generated SDK would still contain the complete visible tool catalog.

## Todo plans

Dispatch is a frozen todo plan plus a native child. A plan is never authored per
dispatch: it is expanded from a reviewed repository template. The plan store,
the templates and every predicate live in Python (the `dsh_todo` package in
`integrations/dsh-director/todo/`, which imports nothing from AItelier, and
`todo_templates/`); `runtime.mjs` only shells out to
`$AITELIER_TODO_PYTHON -m dsh_todo <command>` in `$AITELIER_TODO_CWD`, with
`DSH_TODO_STATE_DIR` set to the driver's state directory (the package reads only
its own `DSH_TODO_*` settings; through `DSH_TODO_HOOKS=core.dsh_todo_hooks` the
older `AITELIER_DSH_STATE_DIR`, `AITELIER_TODO_TEMPLATES` and
`AITELIER_TODO_CLOCK_OVERRIDE` are honoured after them), parses its stdout JSON
and returns it. Values are
passed as `--flag=value`, so a note or goal starting with `-` stays a value.
Exit 2 is returned as a refusal (`refused`), not thrown; any other non-zero
exit, or a call past its bound, is a tool error. `todo_done` and `todo_finish`
are bounded by the plan's own budget from `status` (`timeout_budget_seconds`
for the item, `finish_budget_seconds` for finish) plus 60 s; every other call,
and a plan without the key, gets 60 s. The CLI runs as the leader of its own
process group. On a timeout, or when the tool call is aborted, the group gets
SIGTERM, so the CLI stops the predicates it runs in their own sessions; after 5 s
it gets SIGKILL. No test run or docker client outlives the call. Every
plan result carries `brief`: the CLI's own, or the plan's `status` brief when the
command printed none (`null` only when the plan does not exist).

| Variable | Set by | Meaning |
|---|---|---|
| `AITELIER_TODO_PYTHON` | `core/dsh_driver.py`: `sys.executable` | interpreter that runs the CLI |
| `AITELIER_TODO_CWD` | `core/dsh_driver.py`: `integrations/dsh-director/todo/` | directory containing the `dsh_todo` package |
| `DSH_TODO_HOOKS`, `DSH_TODO_HOOKS_PATH` | `core/dsh_driver.py`: `core.dsh_todo_hooks` and the repository root | read by the CLI: the module supplying AItelier's absence ledger, report reader, candidate check and template directory (`todo_templates/`), and where to import it from |
| `AITELIER_DSH_STATE_DIR` | `core/dsh_driver.py`: the driver's private state directory | plan store `<state dir>/todo/<attempt_id>.json` |
| `AITELIER_TODO_TEMPLATES` | unset (tests only) | read by the CLI: overrides the template directory `todo_templates/` |
| `AITELIER_DSH_IDLE_REVIEW_MS` | unset (tests only) | overrides the 15-minute idle review interval |
| `AITELIER_DSH_MODEL_RETRY_SEC` | unset (host-service override) | seconds a completion call may spend retrying a connection-level failure; default 180, `0` disables the retry |

A completion is retried, inside that budget, only when the request failed at
the connection level (nothing answered) or was answered 502/503/504; the waits
start at 500 ms and double to at most 8 s. Every other answer, and any abort,
is returned at once. A retry is safe because the adapter buffers the whole
response before yielding the first block, so nothing has been delivered yet.

Templates. `todo_templates/<name>.yaml` declares `name`, `version`,
`description`, `params` (each with `type` in `str`, `int`, `list[str]`,
`required`, `default`) and `items`, whose predicate args reference a param by
whole value (`$param`) and whose titles may use `${param}`. The CLI validates the
params, expands the items, appends `deliver`, freezes the plan and records the
template's name, version and file sha256 with the params. A template changes only
through a reviewed code change, like the predicate library. When no template
fits a task, add one that way; never improvise items.

The plugin ships a default set in `integrations/dsh-director/todo/todo_templates/`,
used when the host names no directory: `change_files` (change named files inside
a scope), `docs_change`, `code_change`, `test_fix`, `investigate`, the batch
template `find_verify` and `cost_audit`. This repository's `todo_templates/`
links to the plugin's files except `find_verify`, whose prompts here carry this
deployment's attempt and test rules (the plugin's copy differs only in that
wording). `cost_audit` is the read-only audit director.md asks
for when the owner asks, a reported slowdown, or every 20 delivered work items:
the child times the project's check commands once (given as data in
`measure_commands`, any language or runner, or none), judges them against
`limits` (default: a single test under 10 s, the full check under 10 min) and
writes one JSON report (`report_path`, default `cost-audit.json`) with
`measured_commands`, `baseline`, `costliest`, `findings` and `recommendations`
(only these five keys are checked; the description asks each finding for a category,
where, cost, evidence, proposed change, what still guards it and risk). The child never sees the template's description, so the item
title carries the rules that matter and the director passes the description as
the plan's goal. It proposes; nothing waits on it. A host that names its own
template directory replaces the default set, so it copies or links
`cost_audit.yaml` into that directory; this repository's
`todo_templates/cost_audit.yaml` is a symlink to the plugin's file, so both sets
carry one source.

Director only, registered on the root agent's scope (children never see them):

- `todo_templates()` → `templates`: the templates with name, version,
  description and params.
- `todo_plan(template, params, goal, attempt_id, node_key, context_hash,
  base_sha, workspace)` → `create --template --params --attempt --node-key
  --context-hash --base-sha --workspace --goal`, with `context_hash` from
  `start_external_attempt`. Any other argument (for example `items`) is refused
  as `unknown_arguments` before the CLI runs; a missing, unknown or wrongly typed
  param is the CLI's refusal.
- `todo_finish(attempt_id)` → `finish --out <state dir>/todo/finish/<attempt_id>`:
  re-evaluates every item and, only if all pass, writes the git bundle, its
  sha256 and the candidate report for `report_external_attempt`. The bundle is
  a delta against the first host-supplied present base (`bundle_bases` hook,
  newest first from State, at most 40) that resolves in the workspace and is a
  strict ancestor of HEAD; a missing hook answers `no-host-base-hook`, a hook
  configuration/read failure answers `hook-failed: <exception>: <short reason>`
  (HTTP status or exception name, never URL/token), and no usable ancestor or
  delta creation/verification failure falls back to the unchanged full-bundle
  path. The answer's top-level `bundle_form` (`delta` or `full`), `bundle_bytes`
  and, for full, `bundle_fallback_reason` make the chosen form and any fallback
  visible; `git_bundle` itself is
  `{path, sha256}` for full and adds `base_commit` for delta. Once State
  commits the platform-custody candidate, it may remove the exact finish bundle
  `<home>/dsh-drivers/<driver>/todo/finish/<attempt_id>/<attempt_id>.bundle`
  after a fresh read proves candidate + matching git-sha1 artifact + present
  custody; `candidate.json` and every other file stay, and an identical
  `report_external_attempt` resend after that returns `idempotent=true` without
  reopening either path. The CLI runs fresh checkout code on every call; the
  tool description text is loaded when a resident driver boots, so a wording
  change appears after that driver's next restart. An attempt_id that is not a
  plain file name is refused before any path is built.

Root and every native child, registered host-wide like `project_work`; the
caller is the executing agent (`exec.agent.session.id`), never the root:

- `todo_status(attempt_id)` → `status`: brief, goal, next, done, remaining.
- `todo_begin(attempt_id, item_id)` → `begin --session <caller session>`: binds
  the plan to the calling child and captures the item's pre-state. The CLI
  refuses, under the plan lock, a plan bound to another session
  (`bound_to_other_session`, naming `bound_session`). The runtime retries with
  `--rebind` only when that session is verified dead (not the root, not a live
  child of this process); otherwise the refusal is the result.
- `todo_done(attempt_id, item_id)` → `done --session <caller session>`: the
  harness evaluates the item's predicates now (`pass|fail|absent`); a fail keeps
  the item open.
- `todo_report(attempt_id, item_id, note)` → `report --session <caller session>
  --note`: a free-text note.

`done` and `report` never rebind. When the plan is bound to another session, the
CLI refuses `bound_to_other_session`, and the tool returns that refusal (with
the brief) as its result rather than an error.

DSH's own `todo_write` (from `dsh-base`) stays visible to the root and children.
It is a private checklist with no harness behind it; the plan's `todo_*` tools are
the work contract and the only progress the director sees.

Workers do not judge their own work. In the real `aitelier` MCP server every
State write is an `action` value of one tool, `mcp__aitelier__state_graph_write`.
For every session other than the root, a tool guard installed by tool discovery
applies an allowlist. `state_graph_write` is allowed only with `action`
`report_issue`. Every other action is refused, as is a missing or non-string
`action`. Refused actions include:

- `record_evidence`, `verify_node`, `report_external_attempt`, `start_external_attempt`, `claim_node`;
- `take_over_claim`, `take_over_attempt`, `abandon_external_attempt`, `release_claim`, `heartbeat`;
- `revise_node`, `add_nodes`, `link_issue`, `resolve_issue`;
- any action added later.

Two writes are separate MCP tools, not `state_graph_write` actions, and are
refused for children by name:

- `mcp__aitelier__declare_driver_presence`: marking the director offline would
  let other drivers take over its claims.
- `mcp__aitelier__answer_checkpoint`: a checkpoint is a human decision.

The five judging writes are also refused as bare tool names
(`mcp__aitelier__record_evidence`, `verify_node`, `report_external_attempt`,
`start_external_attempt`, `claim_node`) in case a server ever exposes them. The
aitelier server registers no separate `take_over_*`, `abandon_*` or `release_*`
tool; those exist only as `state_graph_write` actions. The guard applies through
`call_tool` and to direct calls. Its message is “workers do not judge their own
work; the director records State evidence (a subagent may only state_graph_write
report_issue)”. The root is unchanged and keeps everything.

Deliberately left open to children:

- the pipeline tools (`run_pipeline`, `stop_pipeline`, `generate_pipeline`, …);
- the pipeline, role, template and tool edit tools (`edit_*`, `import_pipeline`, `archive_pipeline`);
- the provider and model tools;
- the read tools;
- every other MCP server, the driver inbox tools among them, since they are not `state_graph_write`.

This is a rule on the tool surface, not a security boundary. A child's bash
inherits the driver token (`AITELIER_DRIVER_TOKEN`, `AITELIER_DRIVER_TOKEN_FILE`),
so a direct HTTP call to the State API is not
covered. Per-child tokens are a separate owner decision (design D9).

Handback is produced by the runtime, not by the child's last message. When a
native child ends (`subagent/end`) and a plan whose bound `child_session` is that
exact child still has remaining items, the runtime asks the CLI (`handback`) and
steers the root with an `aitelier-runtime-event` message
`{reason: "todo_unfinished", attempt_id, done, next, remaining, last_observations}`.
`last_observations` is the CLI's object keyed by every item that has not passed,
each with its latest predicate results (`[]` for an item never observed). It is
an object, not the array named in the node goal. If the CLI refuses or fails, the
steer carries `todo_error` instead of empty fields. If the plans cannot be listed
at all, it is `{reason: "todo_handback_failed", child_session, todo_error}`. Only a
plan with items left is handed back: an all-passed plan is never work to run
again.

The idle review payload and the compaction snapshot described below are the
director's two views of the plans it still owns, and one rule shapes both:

- A plan whose items have all passed while nobody finished it is not history. No
  candidate report exists (the file `todo_finish` writes), the State attempt it is
  named after is still live, and the only work left is the director's own:
  `todo_finish`. Both views keep such a plan and mark it `ready_to_finish: true`,
  with no remaining items and no `next` item, so a child killed right after its
  last `todo_done` (a host restart) is still remembered - and never offered again
  as items to dispatch. That marker describes a plan whose work item was read:
  when the read failed the plan keeps its place but never carries
  `ready_to_finish: true` (see the last bullet here). `idle_dormant` refuses it as
  `unfinished_plans`, naming an unread plan beside it under `unverified`; its
  reminder is this marker, not a handback.
- A plan with items left is unfinished work for its child: it is reported with
  `ready_to_finish: false` and its remaining items.
- A plan stops counting once the State attempt it is named after has settled
  (`candidate`, `failed`, `superseded`, `abandoned`): whatever is still open in
  the plan is already accounted for by that terminal report, so nothing may run
  it again. An all-passed plan also stops counting once its candidate report
  exists, i.e. once `todo_finish` has run. A read that cannot prove either -
  State unreachable, an unknown attempt, a status neither list names - fails
  closed: the plan keeps counting, and both views report it with
  `state_unread: true` and never `ready_to_finish: true`, so `idle_dormant`
  refuses it as `unverified_plans` when it is the only kind left to name, or lists
  it under `unverified` beside the readable plans. Each view reads the work items
  again, so that failed read is retried rather than believed: retry it, never
  finish a plan nobody could read.

The idle review payload adds `todo_unfinished` - one entry per plan of those two
kinds that also has no live child: `{attempt_id, node_key, next, remaining,
ready_to_finish}`, plus `state_unread: true` on a row whose work item could not be
read (such a row never carries `ready_to_finish: true`) - or `todo_error` when the
plans cannot be read.

`idle_dormant` refuses while the director still has a live native child, and that
refusal names them instead of only counting them:
`{refused: "live_children", reason: "<n> native child(ren) still running",
live_children: [<child session id>, ...]}` with the ids sorted. They are the set
the runtime maintains from `subagent/start` and `subagent/end`, so a refusal can
be traced to one child rather than read as an anonymous number; a caller that
knows only a count still gets the same payload without the `live_children` key,
so nothing that cannot name ids changes shape. The set is not trusted blindly: before
refusing, the runtime asks its own agent registry (`ctx.agents.get`, `undefined` when
no live agent has that id) and drops every id it no longer answers for, so the
departed id stops refusing as a live child; an unfinished todo plan still bound to
that session then surfaces as `unfinished_plans`, unfinished work the director must
finish, and dormancy stays refused while that plan is unsettled.
Only an activation that owns a local Agent here can be pruned that way; a non-local
activation, or a runtime whose registry is unavailable, keeps being named until the
process starts again - the name is what makes such a lost end edge visible
(`iss-dc85aa2c80f2454d`).

For project directors (never the steward), `idle_dormant` also checks `remainingWork`:
unfinished State DAG nodes (anything other than `VERIFIED` or `SUPERSEDED`) and active
`issue_work` items from `/context`. While any remain unfinished, `idle_dormant` refuses
with `waiting_on_required` (returning the count by status and a bounded sample of up to
10 items) unless the director explicitly passes `waiting_on` naming what it is waiting
on; that statement is trusted without programmatic verification and echoed back on
`dormancy_timeout`. Once the entire State DAG is finished (`total: 0`), or while
draining for a root session rotation (`rotationPending`), `waiting_on` is not required.

Compaction. The root's `aitelier-driver-state` snapshot (bootstrap and after each
successful compaction) adds `todo: [{attempt_id, node_key, next, remaining_count,
ready_to_finish, child_alive}]` for the plans the director still owns, with
`remaining_count: 0` and `ready_to_finish: true` for the all-passed ones - except a
row whose work item could not be read: it also carries `state_unread: true` and
never `ready_to_finish: true`. When there are none the key is absent: a settled
attempt's plan and a plan whose candidate report exists drop out. A todo CLI
failure never fails the snapshot: it renders `todo_error` instead.

A host-scoped `agent/pre-step` hook does fire for native children:

- The pinned `compaction-basic` compacts children through the same host-level hook.
- `runtime.todo.test.mjs` observes a child's `compaction/end` followed by the brief in that child's next model request.

After each successful compaction of a child bound to a plan, the runtime appends
one user message `todo brief: …` (source kind `aitelier-todo-brief`, newlines
folded) to that child's next step. If the brief cannot be read, the step proceeds
without it. The brief in every todo result remains the primary recovery channel.

Director flow:

1. Claim the node, then `start_external_attempt`.
2. Pick a template with `todo_templates` and bind its params.
3. Call `todo_plan`.
4. Spawn the child with its attempt_id and the `todo_*` tools.
5. On completion or a `todo_unfinished` handback, re-dispatch or report failed.
6. When the plan is complete, call `todo_finish`, then `report_external_attempt` with its report.
7. Review the delivery and `record_evidence` a separate report.

Deploying a changed mandate. The mandate's source of truth is the deployment's
`director-goal.md` (see "Standing director goal"), else
`integrations/dsh-driver/goal.md` in the repository. Edit it and restart the host
service (`aitelier-dsh-host.service`): on every start `bindDriverGoal` renders the
file (`{{project_id}}` replaced) and, for each director whose native goal is
ACTIVE with a different objective, the runtime itself calls `goals.edit` with the
rendered text. The goal id, phase and round counters are kept, the round cap is
not touched, and the usual re-arm follows. Paused, blocked, completed and
explicitly cleared goals are preserved (a cleared goal is deliberately not
recreated); an objective that already matches is not edited again.

The mandate file is therefore a non-human authorization channel: whoever changes it
rewrites every active director's mandate at the next restart. Adding, removing or
changing `director-goal.md`, or updating a checkout whose default `goal.md`
changed while no override exists, is such a change. Every applied edit
appends one line to the append-only `goal-seed.jsonl` in the driver state
directory (`AITELIER_DSH_STATE_DIR`; the headless host shows no logger output, so
this file is the log): `at`, `goal_id`, `old_revision`, `new_revision`,
`old_objective_sha256`, `new_objective_sha256`, `goal_md_file` (the file loaded),
`goal_md_override` (true for the deployment's file), `goal_md_sha256` (of that
file's bytes) and `goal_md_commit` (the last commit touching the loaded file in
its own repository; for the default also in `AITELIER_TODO_CWD`; else `unknown`).
It answers "what was
this director told at the time": hash the objective text and match it against
`new_objective_sha256` of the latest record at or before that time (objectives are
hashed as DSH stores them, trimmed); the previous record's new digest equals the
next record's old digest. A restart that finds the objective already matching
appends nothing.

This has to be the runtime, not a message: the model-facing `update_goal` only
accepts a direct human turn, and an owner message delivered through the driver
inbox does not count. The converse also holds: an objective changed by hand with
`update_goal` or `/goal edit` on an active goal is overwritten at the next start if
it differs from the mandate file. To make a lasting change, edit the mandate
file; to keep a manual objective, pause the goal first.

## Checks

Run backend tests only in a throwaway container as required by AGENTS.md.
`integrations/dsh-driver` has `npm test` after `npm ci`: it includes a real pinned
DSH process, a local fake model/MCP/State server, native child execution,
automatic compaction, fresh private-state injection, precompact history grep,
and automatic idle/busy notifications, issue delivery and idle task reviews.
`runtime.todo.test.mjs` drives two `code_change` template plans through native
children against a fake `dsh_todo` CLI (set `AITELIER_TODO_TEST_PYTHON`/
`AITELIER_TODO_TEST_CWD` to use a real checkout). It covers:

- the template listing;
- the refusal of free items and of a wrongly typed param;
- a full walk and a runtime handback;
- the `state_graph_write` action refusal;
- the real idle review payload, using a short interval;
- briefs across child and root compaction;
- `todo_finish`;
- a broken CLI degrading the snapshot;
- a dead child's plan rebound by a re-dispatched child;
- budget-derived bounds, and a hung predicate's grandchild stopped with the CLI's process group (SIGTERM, then SIGKILL).

Tool-discovery checks cover parent/child MCP lookup and
dispatch, live registry updates, caller restrictions, errors, cancellation and
unchanged model tool prefixes. It makes no paid model calls and touches no live project.

## Dashboard records and messages

Driver rows are ordered running, waiting, starting, stopping, failed, stopped,
then projects without a managed driver. “Run history” opens the selected driver's
native root session: messages, tool calls/results and compaction events, including
precompact records. Pages hold up to 50 records, with older-page navigation that
continues into the earlier root sessions (`GET /api/dsh-drivers/<project>/history`
takes `session_id`; each page names its `previous_session_id`); individual event
excerpts are bounded and marked when truncated.

Enabled drivers publish new records through the existing authenticated private
SSE channel, each naming the driver's live `session_id`. The view merges sequence
numbers within one session to avoid duplicates, reloads the persisted tail after
reconnect, and starts over from the new session when the driver moves to one; a
session with no log yet is an empty page that still names the one before it.
Reading older pages pauses the live view; Refresh returns to the latest records. History reads use the pinned native persistence
backend with read access; they never start an agent or take its write lease.

The message box sends through the existing driver inbox. Authenticated browser
owners send as owners, without borrowing a registered driver's identity; the
inbox request audit retains that actor. “Sent to driver inbox” confirms delivery,
while the driver's response appears in the live records. The runtime's existing
combined State/inbox subscription steers each arriving message into the agent's
native DSH inbox; there is no native wait tool to wake.

An idle agent starts a turn on that input; a busy one receives it at its next
step, so a message arriving during a model call is not lost. Native child
completion uses DSH's own inbox delivery. Empty or resolved-only subscription
replies advance cursors without starting a model turn.
