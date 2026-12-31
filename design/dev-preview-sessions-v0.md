# Dev-preview sessions V0 — resident Godot preview with bounded render slots

Status: design proposal (V0), no runtime code, no deployment, no restart.

This document specifies a small, additive dev-preview facility for Godot projects:
an owner-scoped resident session that synchronizes an authorized source worktree
into its own workspace, runs the project's own Godot process there, and returns
small machine-readable answers plus private screenshot and log paths.

The key property is that a preview is **not** a gate and **not** a second formal
render path. It uses the existing Godot image and harness implementation ideas,
but it never changes the formal engine gates, the formal render owner ledger, or
the deployment fence, and it is never allowed to make a formal gate slower or
less reliable. V0 is deliberately minimal: no new engine, no global hot-reload
framework, no editor, no public endpoint, and no arbitrary Godot hot reload.
Incremental source sync + import + restarting the session's own process is the
whole update mechanism.

## 1. Scope and non-negotiable contracts

V0 provides:

* one preview session per authorized owner/attempt/worktree selection;
* an incremental, validated source sync into a private session workspace;
* a resident Godot process (or a parked session with no process) with private
  `HOME`, XDG directories, temp, save/profile data, logs, and screenshots;
* a bounded preview render-slot pool, separate from the formal render path;
* explicit yielding to formal render/deployment demand;
* a small CLI/JSON surface: `start`, `check`, `reload`, `look`, `play`, `logs`,
  `stop`, `health`;
* opt-in local Web export only when a Web check is requested, never published.

V0 does **not** provide:

* arbitrary live GDScript/resource hot reload inside a running process;
* changes to `docker/godot/godot_harness.py` formal admission, locks, refusal
  contracts, or retained-evidence layout;
* a new engine, editor, remote execution service, public port, or new credential;
* Web publishing/Pages deployment, public sharing, or cross-owner sessions;
* killing, pausing, or reclaiming any process the preview facility did not start;
* a new gate verdict or acceptance evidence replacing the formal gates.

Two invariants run through every command:

1. **No runtime means no success/pass.** A preview observation that has no live,
   owned Godot process, no fresh frame, or a process/backend mismatch returns an
   explicit failure/refusal, never `ok: true` and never a stale screenshot
   presented as current.
2. **Formal capacity has priority.** The formal `render` owner row in
   `owners.sqlite3`, the deployment-admission fence, the render-effect lock, and
   the harness process render lock remain single and unchanged. Preview slots
   are an additive pool that parks when formal demand is present.

## 2. Existing building blocks and the formal boundary

The implementation reuses the documented behavior and helper shapes in:

* `docker/godot/godot_harness.py` — `compile_project`, `_compile_project`,
  `check_gdscript`, `playtest_project`, `_playtest_spec`, `run_script`,
  `x11_input_smoke`, `_copy_project`, `_excluded_roots`, `_inject_probe`,
  `_home_env`, `_import_resources`, `_run(render=True)`,
  `render_backend_health`, `health_snapshot`, the probe/capture/retention
  helpers, and the formal owner/refusal helpers listed in section 7.
* `Dockerfile.godot` and the `godot-builder` service in `docker-compose.yml` —
  the pinned Godot 4 binary, Xvfb/Mesa software GL, weston/Xwayland GPU path,
  `xdotool`, Web export templates, `no-new-privileges`, the render-node device
  cgroup rule, and the private compose network.
* `core/datadir.py:godot_control_dir()` and the deployment observation/quiescence
  contracts in `core/deployment_quiescence.py`, `docs/godot-builder-harness.md`,
  and `docs/host-live-deployment-observation.md`.
* `aitelier/gate_admission.py` and the Godot tool wrappers
  (`aitelier/tools/godot_compile`, `godot_playtest`,
  `godot_playtest_scenario`) for the established queue/refusal vocabulary and
  the rule that a runtime failure is never retried into a green.

What stays **unchanged**:

* the `render_owners` table in the formal `owners.sqlite3`, including its
  single `resource='render'` active/`owner_lost` semantics;
* `GODOT_DEPLOYMENT_LOCK` (`deployment-admission.lock`,
  `_operation_admission_fence`) and `GODOT_RENDER_EFFECT_LOCK`
  (`render-effect.lock`, `_acquire_render_effect_lock`);
* `_Handler._RENDER_LOCK` and the formal render routes `/playtest`, `/script`,
  `/x11_input_smoke`;
* formal refusal payloads (`RenderOwnerConflict`, `_render_owner_conflict`,
  `_wait_timed_out`, `_may_not_queue_refusal`,
  `_post_ownership_wait_refusal`) and formal retained invocation evidence;
* the existing `godot-builder` container, its read-only workspace mount, its
  `godot-control` volume, and its GPU device mapping.

The preview worker is a **separate process/service** using the same
`aitelier-godot:latest` image and scripts as its engine runtime. It never sends
a preview render to the formal render routes and never calls the formal
acquisition functions to take a `resource='render'` row. It imports or invokes
the engine-level helpers (copy/import/probe/render/input/retention validation)
inside its own process, with preview-private directories and its own slot ledger.
Observing formal demand is read-only and fail-closed.

## 3. CLI and machine-readable result envelope

The commands are exposed through a local CLI and the same operations may be
wrapped as an AItelier tool. Every command returns one JSON object on stdout;
diagnostic text goes to stderr and never becomes the result.

Conceptual command surface:

```text
dev-preview start  --project <project_id> --attempt <attempt_id> \
                   --worktree <authorized-path> \
                   [--untracked include-nonignored|refuse] \
                   [--runtime windowed|headless]
dev-preview check  <session_id> [--web]
dev-preview reload <session_id>
dev-preview look   <session_id> [--timeout <sec>]
dev-preview play   <session_id> --actions <bounded JSON> [--timeout <sec>]
dev-preview logs   <session_id> [--stream stdout|stderr|all] [--tail <bytes>]
dev-preview stop   <session_id>
dev-preview health [--session <session_id>]
```

`start` returns the server-minted `session_id`. Subsequent commands address that
id; the worker verifies that the caller's authenticated owner/attempt identity
matches the session record. No command takes a destination path, a command
string, a shell snippet, or an arbitrary output directory from the caller.

There is **no separate cancel command or remote cancel endpoint in V0**. A
caller cancels a queued or running `look`/`play` by closing the request/its
client connection or by sending `SIGINT` to the local CLI process. The worker
observes client disconnect (or the local CLI's cancel indication) as the cancel
request and applies the queue/own-process cancellation semantics in section 5:
a queued request leaves no preview slot row and claims no render; a running
action stops only its own session's process group, releases its slot with
reason `cancelled/not rendered`, and returns no rendered result.

### Result envelope (schema `dev-preview-session/v0`)

```json
{
  "schema": "dev-preview-session/v0",
  "command": "look",
  "ok": true,
  "status": "ok",
  "timestamp_utc": "2026-12-31T00:00:00.000Z",
  "identity": {
    "session_id": "dp_0123456789abcdef",
    "worker_id": "worker-1",
    "attempt_id": "attempt-...",
    "project_id": "project-...",
    "owner": "verified-local-owner",
    "operation_id": "preview-op-..."
  },
  "source": {
    "commit": "40-hex-git-commit",
    "tree": "40-hex-git-tree",
    "dirty": false,
    "untracked_policy": "include-nonignored",
    "sync_manifest_sha256": "sha256-of-synced-path-manifest",
    "path_count": 42,
    "generation": 3
  },
  "slot": {
    "slot_id": 1,
    "slot_capacity": 1,
    "backend": "cpu",
    "lease_expires_utc": "2026-12-31T00:00:30.000Z",
    "queue_position": null
  },
  "runtime": {
    "state": "running",
    "verified": true,
    "pid": 12345,
    "started_utc": "2026-12-31T00:00:01.000Z",
    "render_backend": "cpu",
    "render_gl_device": "llvmpipe"
  },
  "result": {},
  "evidence": {
    "screenshots": [
      {
        "path": "<session-evidence>/shot-0003.png",
        "sha256": "sha256-of-png",
        "bytes": 123456,
        "width": 1280,
        "height": 720,
        "generation": 3,
        "fresh": true
      }
    ],
    "logs": [
      {
        "stream": "stderr",
        "path": "<session-evidence>/stderr.log",
        "bytes": 4096,
        "tail": "bounded tail, at most log_tail_bytes"
      }
    ],
    "state_snapshot": {}
  },
  "refusal": null,
  "limits": {
    "response_bytes": 12288,
    "log_tail_bytes": 4096,
    "screenshot_base64": false
  }
}
```

Field rules:

* **Identity is actual, not echoed from a request body.** `session_id`,
  `worker_id`, `attempt_id`, `project_id`, `owner`, and `generation` come from
  the worker's verified session record. An unknown session, wrong owner/attempt,
  or wrong worker returns a refusal with no session-side effect.
* **Source is exact.** `commit` and `tree` are the real Git HEAD commit and tree
  object of the authorized worktree. `sync_manifest_sha256` is the SHA-256 of
  the canonical sorted manifest of every synced path (path, kind, mode, size,
  content SHA-256). `dirty` and `untracked_policy` make the selection explicit.
* **Generation is monotonic.** `generation` increments only when a complete
  source sync and its import/restart commit succeed. `look`/`play` refuse a
  request whose observed source digest/generation is stale rather than silently
  mixing generations.
* **UTC timestamps.** Every timestamp is RFC 3339 UTC with an explicit `Z`.
* **Paths are server-chosen evidence paths.** Screenshots and logs are files in
  the session's own evidence directory; the default reply carries paths, sizes,
  and hashes, never inline base64 image bodies. `look` may write a local file
  from the returned path, but the JSON transport stays small.
* **Bounded output.** Results are capped (initial candidate 16 KiB envelope,
  4 KiB log tail per stream, bounded state snapshot, bounded error detail).
  An oversized answer is truncated only with an explicit `truncated`/limit
  marker; evidence already written to disk keeps its exact path and hash.
* **Status vocabulary.** `ok`, `queued`, `running`, `parked`, `failed`,
  `refused`, `stopped`. `ok: true` is allowed only when the named command
  completed its own stated observation. For `look`/`play` that requires a live
  owned process and a fresh frame; for `check` it means the compile/syntax pass
  completed, and the reply also states `runtime_verified: false` and
  `compile_ok: <bool>`; it never implies the game runs.
* **Refusal shape.** A refusal is structured and mirrors the existing formal
  vocabulary where useful, under preview-owned names:

```json
{
  "refusal": {
    "error": "preview slot exists",
    "code": "slot_busy",
    "owner_kind": "active",
    "owner_id": "<preview-slot-owner-id>",
    "blocking_owner_ids": ["<preview-slot-owner-id>"],
    "queue_allowed": true,
    "queued_for_owner_ids": [],
    "waited_sec": 0.0,
    "wait_timeout_sec": 10.0,
    "needs_reconciliation": false,
    "blocked_by": "preview_render_slot",
    "detail": "bounded human-readable why; no secrets or foreign paths"
  }
}
```

  Formal blockers are named explicitly and never confused with preview slots:
  `blocked_by` may be `formal_render_owner`, `deployment_fence`,
  `preview_render_slot`, `preview_queue_full`, `preview_queue_timeout`,
  `source_boundary`, `symlink_refused`, `secret_path_refused`,
  `other_project_refused`, `cache_identity_mismatch`, `runtime_absent`,
  `stale_generation`, `owner_lost_requires_reconciliation`, or
  `not_authorized`. A holder needing reconciliation is refused immediately with
  `needs_reconciliation: true` rather than queued or killed.

### Commands

* `start` — validate authorization and source boundary, create the session
  record/workspace, perform the first sync, import with a private HOME/XDG, and
  start the session's own runtime if `--runtime` requests it. It returns the
  source identity, generation, session path, and slot/runtime state. `start`
  does not claim a frame; a failed runtime start leaves a clearly failed/stopped
  session, never `ok` with a hidden process.
* `check` — run the headless compile/syntax path on a private staged copy of the
  current generation (`compile_project`-equivalent: cold import, authoritative
  warm import, explicit parse of parent scripts, plus `check_gdscript`-style
  single-file checks where requested). No render slot is taken and no GPU is
  required. With `--web`, the only Web export path runs (section 5); without it,
  no Web export happens.
* `reload` — compute the new source manifest, refuse invalid/symlinked/secret/
  other-project changes, incrementally apply add/update/delete into the session
  workspace, resolve the `.godot` cache identity, import if needed, restart the
  session's own process, and return the new generation and source digest. It is
  V0's only update mechanism; it never claims hot code replacement inside a
  running process.
* `look` — verify the live own runtime is at the requested generation, acquire
  a preview render slot (queuing/refusing explicitly), capture one fresh frame
  from the session's own display/runtime, write it under the session evidence
  directory, release the slot, and return its path/hash/dimensions. If the
  process is stopped, crashed, parked, or timed out, the answer is failed with
  no fresh screenshot.
* `play` — accept a bounded declarative action list (for example `mouse_move`,
  `mouse_click`, `key`, `touch`, `wait_frames`, `look`), validate its fixed
  schema before touching the runtime, apply it only to the session's own window
  and display, and return the resulting state/screenshot/log metadata. It is
  not a script or code execution endpoint. Inputs are bounded by count, duration,
  and coordinate range; there is no arbitrary expression/GDScript evaluation.
* `logs` — return a bounded tail from the session's own runtime stdout/stderr
  log files plus their paths/sizes; it never reads another session's or a host
  log.
* `stop` — terminate only the session's own process group and private display
  helper process, wait for them to exit, release the session's slot/lease, and
  report whether all owned processes are gone. It is idempotent for an already
  stopped session and preserves the session's own workspace/saves/evidence for
  a later `start`/restart (removing a session is a separate explicit cleanup
  that deletes only that session's own root). A stop that cannot confirm its
  own children exited is failed, not a silent success.
* `health` — report worker liveness/source identity, configured and used preview
  slots, queue counts, formal-demand observation (`formal_render_owner_active`,
  `deployment_fence_held`), backend mode/GPU availability, and the caller's own
  session states. It does not expose other owners' paths or process details.

## 4. Per-session isolation, sync and cache

### Authorized source and path policy

The authorized source is a server-side record tied to the verified owner/attempt
(or an explicit local owner cap grant). The caller cannot nominate an arbitrary
directory. Before any read, the worker canonicalizes the worktree root and
rejects a root that is not the recorded path, is a symlink, escapes its allowed
root, or is not a Git worktree with a readable `HEAD` commit/tree. A source
change while a manifest is being computed (stat/hash disagreement) aborts that
generation rather than producing a mixed snapshot.

`start --untracked refuse` permits only clean tracked HEAD content and refuses
dirty or untracked files with `source_boundary`. The default dev-preview policy
`include-nonignored` includes tracked modifications/deletions plus non-ignored
untracked files, records them distinctly in the manifest, and sets
`dirty: true`. `.git`, `.godot`, and session/evidence directories are never
synced. Every candidate path is checked before reading:

* relative, normalized, no `..`, `realpath` inside the authorized worktree;
* regular file or directory only — symlinks in any component, hard-linked
  special cases we cannot vouch for (V0 refuses non-regular files), FIFOs,
  sockets, and devices are refused (`symlink_refused`);
* a local, server-side secret-path deny-list (for example environment/credential
  and private-key file patterns) is matched before content is copied and the
  path is never echoed with its contents; refusal is `secret_path_refused`;
* any nested project boundary (`project.godot` below the selected root) or path
  resolving outside the selected project is refused as `other_project_refused`
  rather than silently swallowing another project into `res://`.

A refused sync changes nothing in the previous session generation and reports
the first bounded refusal reason.

### Private session layout

Each session gets a private root under the preview state root (not the formal
`godot-control` evidence root, and not the source worktree). Inside it:

* `source/` — the synchronized project copy (the only project tree Godot sees);
* `home/` — private `HOME`; Godot's `user://`, saves, profile and settings
  derive from it;
* `xdg/data`, `xdg/config`, `xdg/cache` — private `XDG_DATA_HOME`,
  `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` (reusing the `_home_env` shape);
* `tmp/` — private `TMPDIR` and `XDG_RUNTIME_DIR` (0700), including the
  session's own display/socket paths;
* `logs/` and `evidence/` — per-session bounded logs and screenshots;
* `state.json` — session record, generation, source manifest digest, slot and
  process identity/boot/start-time for liveness checks;
* `cache/` — session-local `.godot` cache only.

Directories are created with owner-only permissions. No session writes to: the
source worktree, the master workspace, the user's own save/profile directories,
another session's root, formal `godot-control` files/evidence, or the formal
`owners.sqlite3`/locks. Cleanup removes only paths recorded under the session's
own root. Session evidence is separate from formal gate evidence paths.

### Incremental add/update/delete and generation commit

`reload` builds the target manifest from the authorized source and diffs it
against the session's committed manifest:

1. validate every added/changed/deleted path against the source policy;
2. stage changed/add bytes under the session's private staging directory and
   compute their hashes;
3. apply updates/adds to `source/` with previous bytes saved for rollback, then
   apply deletes only for files that were in the previous session manifest and
   whose resolved path is inside the session `source/` root;
4. commit the new manifest and generation only after all paths are applied; on
   any failure restore the previous files and keep the old generation/process;
5. restart the session's own process (or mark it stopped if restart fails) and
   report the new generation.

A file deleted in the source disappears from the session copy; a stale copy is
never left behind to load implicitly. Every result reports which policy applied
and the exact manifest digest, so a screenshot/state answer can be tied to the
exact source commit/tree/dirty/untracked manifest and generation.

### `.godot` cache identity

The source worktree's `.godot` is never read or modified. A warm import cache is
reusable **only** under an exact identity key:

```
cache_key = hash(
  engine_identity = (godot version string, SHA-256 of the engine binary or pinned image digest),
  project_config_identity = SHA-256 of canonical project.godot bytes,
  cache_format_version = V0 format constant
)
```

A cache entry under the preview cache root is populated from a completed import
with the same key, sealed read-only, and copied into the session workspace; it
is never written back in place. If the engine version/binary, project config, or
cache format differs, the session discards/replaces its own `.godot` and does a
fresh import in its private workspace/HOME. A mismatch is reported as
`cache_identity_mismatch` when a caller explicitly requested cache reuse; it
never silently reuses an unverified cache. Session-local imports may still write
their own `source/.godot` and private `home/.cache` as normal.

## 5. Resource arbitration: separate bounded preview slots

### Formal path remains single and unchanged

The formal render path keeps one `resource='render'` row in `owners.sqlite3`,
the one deployment-admission fence, the one process render lock
(`_Handler._RENDER_LOCK`), and the one cross-process render-effect lock. Preview
never inserts, updates, releases, or reconciles a formal row and never takes a
formal process/effect lock for preview work. Preview render actions are not sent
through `/playtest`, `/script`, `/x11_input_smoke`, so a formal render never
queues behind a preview. The formal gate relay (`aitelier/gate_admission.py`)
and its refusal/queue behavior are untouched.

### Preview pool

Preview has its own, separate, bounded pool:

* `AITELIER_PREVIEW_SLOTS` — configured capacity. Initial V0 candidate is at
  most **2**; the pilot measures **one slot first**, and capacity is fixed only
  from that measurement. If two slots hurt frame stability or formal gate
  reliability, capacity is 1. V0 never silently grows beyond 2.
* Slot ledger: a preview-owned SQLite database plus its own exclusive fence lock
  (for example `preview-slots.sqlite3` and `preview-slots.lock` under the
  preview state root). Admission/lease/release/reclaim happen atomically under
  that fence. This is a separate owner/fence, not a second row in the formal
  ledger.
* Slot row identifies: `slot_id`, `status` (`active`/`released`/`owner_lost`),
  `owner_id`, `worker_id`, `session_id`, `pid`, `boot_id`,
  `process_start_ticks`, `lease_expires_at`, `heartbeat_at`, `generation`,
  `reason`. Heartbeats refresh the row while an active render action runs;
  leases are short and renewed only for bounded active work. A resident idle
  session does not hold a render lease indefinitely.
* Queue: bounded by both a maximum queue length and a caller-supplied or
  default `queue_wait_timeout_sec` (`<= 0` means no queuing at all, matching the
  formal semantics). A queued request waits for a free slot, polls its own
  cancel condition and client disconnection, and returns a structured refusal
  (`preview slot wait timed out` / `preview queue full`) when its bound or queue
  limit is reached. V0 has no separate cancel command: the cancel surface is the
  caller closing the request/client connection or sending `SIGINT` to the local
  CLI (section 3). The worker observes that disconnect/SIGINT as its cancel
  condition. Cancel of a queued request creates no owner row; cancel of a
  running action sets that action's cancel marker, stops only the session's own
  process group, releases the slot with reason `cancelled/not rendered`, and
  never reports a rendered result.
* Lease timeout and reclamation: an expired lease is not automatically assumed
  dead. Reclamation is **own-process-only** and requires proof: same boot ID,
  recorded PID/process start identity, and absence of that process (or a dead
  own child process already waited on by the worker). If the recorded process is
  still alive or its identity is unknown, the slot remains blocked and requires
  explicit reconciliation (`needs_reconciliation: true`), never a foreign kill.
  Killing is only ever `SIGTERM`/`SIGKILL` of a process group the preview worker
  itself created for that session, recorded with its start identity; no
  name-based or host-wide process scanning/killing is permitted.

### Formal priority: yield, park, restore

Before admitting or continuing any preview render action (capture, input
playback, Web/browser check), the worker checks formal demand fail-closed:

1. read the formal `/lifecycle` owner snapshot / `render_owner_snapshot()`
   read-only: any `resource='render'` row that is `active` or `owner_lost`
   means formal demand (or unresolved formal state) is present;
2. probe the existing deployment-admission fence (`deployment-admission.lock`)
   with a nonblocking shared lock attempt opened without modifying the file and
   release it immediately; if the fence is held (or the fence/ledger cannot be
   read), the worker treats formal demand as present and never assumes quiet.

If formal demand is present, preview yields: it refuses or parks new preview
render work, stops its own preview engine process and private display helper
(own process group only), releases any preview slot, and keeps its session
workspace/cache/manifest intact. A small preview worker remains to observe
formal state; it uses no GPU/render slot and does not hold the formal fence open.
When formal demand clears, a later `look`/`play`/`reload` restores the session
from its own workspace and generation (re-importing if the cache key changed).
A preview never waits for, blocks, or manipulates the formal owner, and formal
gates never see a preview lock.

While a preview action is running, it checks formal demand at short bounded
intervals (candidate poll 250 ms, measured in the pilot) and stops at the next
checkpoint; V0 does not claim zero-overlap atomicity because the formal path is
not changed to wait on preview. The pilot measures formal gate reliability
under this coexistence, and the implementation must reduce/stop preview actions
if overlap is observed to affect formal results.

### Capacity decision inputs

Before fixing slot count or lease/queue values, the pilot measures CPU, RAM,
GPU/VRAM availability and use, disk, and real process counts (worker, Godot,
Xvfb/weston/Xwayland, helpers) for: one idle resident session, one active
observation, slot 1 alone, and two concurrent slots. CPU fallback
(`GODOT_RENDER_BACKEND=cpu`, Xvfb + llvmpipe) is the guaranteed path and must
work with no render node. GPU use is optional and uses the existing render-node
device-cgroup arrangement only if the measured pilot shows it is needed and the
required resource access is separately approved. No GPU is assumed present.

### Web export boundary

A Web export happens **only** when a Web check is explicitly requested
(`check --web`; any local browser play is separately opt-in). It uses the
existing `web_*` export templates already in the Godot image, writes output
inside the session workspace/evidence directory, and is served only to a local
isolated browser context on loopback/container network for inspection. It is
never committed to the source worktree, never written to formal evidence, and
never published to Pages or any public host. A Web check uses the same preview
CPU/work bounds and formal-yield check; it is not a publication path.

## 6. Security boundaries

* **Private local endpoints only.** The preview worker listens only on a
  loopback socket or the existing private container network (no published
  `ports:`, no edge network, no public route). A local CLI or the existing
  authenticated backend is the only caller.
* **Verified owner/attempt/session path only.** Authorization is established by
  the existing local owner/admin or per-driver credential path; the worker
  resolves the authorized worktree and session from the server-side record.
  Request bodies cannot name arbitrary host paths, arbitrary project roots, or
  another owner's session. Token files/secret values are never read into
  preview results, logs, or env dumps.
* **No public ports, new credentials, or arbitrary remote execution.** There is
  no generic shell/file-write/eval endpoint. `play` accepts only validated
  bounded declarative input actions; it cannot upload scripts or execute
  arbitrary commands. `reload` operates only on the authorized source worktree
  copy. No new secret, token, certificate, or public listener is introduced.
* **No killing user or other processes.** Process control is limited to
  process groups created by the preview worker for the named session, tracked
  by boot ID + PID + start identity. There is no `pkill`, name matching,
  killing by client-supplied PID, or reclamation of a live/unknown process.
* **No bypassing resource guards.** Preview never takes or bypasses the formal
  deploy/render locks, the formal owner ledger, the formal gate queue, or
  existing container/device restrictions. Running with no GPU must fall back to
  CPU explicitly and truthfully; an explicit GPU request that has no render
  node fails with a reason, never a silent CPU pass.
* **Evidence and data isolation.** Screenshot/log/state paths are confined to
  the session root; cross-session path construction is refused; retained
  artifacts use the same relative-path/no-symlink/saves-subtree exclusion ideas
  as the harness retention contract, under a preview-only evidence root.
  Formal gate/State/audit evidence is never written by preview commands.

## 7. Reuse map: what is reused vs built thin

| Concern | Existing file/API to reuse or mirror | V0 work |
|---|---|---|
| Engine runtime/image | `Dockerfile.godot`, `aitelier-godot:latest`, `godot-builder` compose settings, `xdotool`, Xvfb, Mesa, weston/Xwayland | Same image and binary in a separate preview service/process; do not change the existing sidecar. |
| Compile/syntax check | `godot_harness.py:compile_project`, `_compile_project`, `_parse_every_script`, `check_gdscript`, `_copy_project`, `_excluded_roots`, `_parse_errors` | Call/mirror on the session's private copy for `check`; no formal render route. |
| Project copy/import/home | `_copy_project`, `_import_resources`, `_home_env`, `_project_user_dir_name`, `_user_data_roots` | Per-session private `HOME`/XDG and cache; reuse import-cache identity rule. |
| Runtime observation | `_inject_probe`, `playtest_project`, `_playtest_spec`, `_capture_frames`, `_probe_once` state snapshot, report timing fields | Thin resident runtime wrapper and `look`/`play` observation; no full gate verdict. |
| Render backend/GPU | `_run(render=True)`, `render_backend_health`, `render_backend_fields`, `_gpu_render_node`, `_weston_session` | Reuse backend selection/reporting; preview slot controls when it may run. |
| Input/camera checks | `x11_input_smoke` (windowed X11 + `xdotool`), `_free_display`, `_xvfb_up`; existing game-side read-only probe scripts and browser-audit Playwright pattern | Small bounded `play` action runner on the session's own display; do not edit game-side probes/audits. |
| Formal lifecycle/fence | `owners.sqlite3` `render_owners` schema, `render_owner_snapshot`, `_render_owner_conflict`, `_wait_timed_out`, `_may_not_queue_refusal`, `_post_ownership_wait_refusal`, `_operation_admission_fence`, `_acquire_render_effect_lock`; `core/deployment_quiescence.py`, `docs/host-live-deployment-observation.md` | Read-only observation of formal demand; preview gets a separate slot ledger/fence/lease/heartbeat/refusal shape modeled on these contracts. |
| Gate relay/refusals | `aitelier/gate_admission.py`, `aitelier/tools/godot_compile`, `godot_playtest` | Unchanged; preview is not a gate and never goes through the relay. |
| Evidence/cleanup shapes | `_retain_declared`, `_retain_relpaths`, `_retain_patterns`, `_retain_copy`, `_retain_new_invocation_dir`, `_kill_own_session`, `_spawn` owned-session behavior | Thin preview evidence directory and own-process cleanup; do not touch formal `godot-control` evidence. |
| Browser/Web audit | Existing game repository's browser-audit Playwright script and in-engine read-only probe hooks (do not modify them); `Dockerfile.godot` Web export templates | Opt-in local `check --web` export/browser inspection only; never Pages/publish. |

Thin new code (to be built in a later implementation item, not in this
document): `dev-preview` CLI/tool adapter and JSON envelope, preview session
manager (authorization/workspace/sync/generation/cache identity), resident
runtime process-group manager, preview slot ledger/fence/lease/queue/cancel and
formal-demand parking watcher, private evidence/log writer, and the opt-in Web
check wrapper. No new engine, no global reload framework, and no edits to the
formal harness lock/admission/retention logic are needed.

## 8. Minimal deployment shape (for the later implementation item)

The preview worker is a small service/process started separately from
`godot-builder`, from the same pinned image, on the private compose network with
no published ports. It receives only:

* read-only visibility of the authorized worktree root(s) and the formal
  read-only observation paths it needs (formal owner ledger and deployment fence
  path);
* a private, writable preview state root for session workspaces, per-session
  HOME/XDG, cache and evidence;
* engine/display environment equivalent to the sidecar, with explicit CPU
  default and optional render-node access only if separately approved;
* bounded CPU/memory/disk limits and the existing `no-new-privileges` posture.

It must never mount a path that lets a session write into the source worktree,
the master workspace, the user's saves, or the formal `godot-control` evidence
root. Changing compose files, creating this service, or granting GPU/device or
writable-mount access is a deployment action requiring the normal separate
coordination/authorization; this design does not perform it.

## 9. Pilot plan and measurement protocol

All pilot work is on isolated small worktrees/branches of the target game,
created through the normal workspace mechanism, with **no business-rule
changes**. Do not modify existing game-side browser-audit or probe scripts.
Start with the first target game; proceed to the second target only after the
first target's checks pass.

### 9.1 First target, single-slot baseline

Use a small worktree with a visual-only test edit (for example a label, color,
or position change that does not alter rules). Run:

1. **Cold start:** `start` from a fresh session root; record sync, import,
   process boot and first valid frame wall time.
2. **Hot preview:** apply a benign visible edit in the source worktree,
   `reload`, `look`; record sync diff, import/cache behavior, restart and
   first-frame wall time. Confirm the screenshot differs according to the edit
   and that the source worktree itself was not modified.
3. **Baseline comparison:** run the existing formal sidecar's focused check for
   the same revision (one focused compile/syntax/playtest/script path, not the
   full suite) and collect its existing report timing fields (`copy_sec`,
   `import_sec`, engine/proc timing) so cold/hot preview numbers are compared
   component-by-component, not only as totals.
4. **CPU fallback:** run with no render node / `GODOT_RENDER_BACKEND=cpu` and
   confirm `look` produces a real screenshot with `render_backend: cpu`; repeat
   with GPU only where a render node exists, reporting backend/GL device.
5. **Camera/mouse/touch:** verify the captured viewport reflects the game
   camera, drive mouse clicks and keyboard events through the session's own
   window/display, and exercise the `touch` action path (for a platform without
   physical touch hardware, explicitly state that only the engine's touch/input
   event path is verified; do not claim a physical touchscreen). Record every
   input as a visible/state change or as unverified, never as an assumed pass.

### 9.2 Isolation and failure checks (two concurrent sessions)

Create two sessions from the same small base with **different visible
modifications** (different source worktrees or independently synced edits):

* `look` in each session shows only its own edit; neither screenshot/state/log
  shows the other's edit.
* Logs are in separate files and contain no other session's output.
* Each session writes a save/profile marker under its own `HOME`/user dir; after
  `reload`, `stop`, and `start`, each session sees only its own marker and the
  user's own save directory is unchanged.
* `add` a new source file → appears in the session; `delete` it → disappears
  from the session after reload; no stale file loads.
* Inject a GDScript syntax error → `check`/`reload` fails with `res://`
  file+line and no false runtime success; fix it → reload succeeds and a fresh
  screenshot is produced.
* Kill a session's runtime externally or expire its slot lease → `look` fails
  with `runtime_absent`/stale or the slot reports reconciliation rather than a
  pass; restart/reload confirms recovery only for the session's own process.
* Cancel a queued request and a running action; verify queue entry disappears
  or own process group stops, slot releases, no render result is claimed.
* `stop` normal exit: verify the session's Godot/display/helper processes are
  gone, no residual process exists, no unrelated process was touched, and only
  owned temp/session paths were cleaned.

### 9.3 Explicit out-of-bounds refusals

Verify refusal produces **zero effect** (no copy, no import, no process, no
evidence write) for:

* path outside the authorized worktree, `..`, absolute path, or wrong owner/
  attempt/session/worker identity;
* symlink in file or ancestor, FIFO/device, and (where testable) hard-link
  edge cases;
* a configured secret-path match;
* a nested/other project boundary;
* `.godot` cache key mismatch (engine version/binary or `project.godot` change)
  when cache reuse is requested.

Also verify the complete source identity: commit, tree, dirty flag, untracked
selection policy, per-path manifest digest, generation, and that modifying the
source after a `look` requires a new `reload` generation (the old generation is
reported stale if observed again).

### 9.4 Resource and formal contention measurement

Measure one slot first, then two concurrent sessions under the same protocol.
Record per slot/session:

* first-frame/hot-reload latency, frame time/FPS over observed frames;
* CPU %, resident memory (RSS), disk bytes, and real process counts (Godot,
  Xvfb/weston/Xwayland, worker);
* render backend, GL device, and GPU/VRAM visibility if the platform exposes
  it; otherwise record `not_observable` explicitly rather than inventing a
  number.

GPU/VRAM profiling samples are taken only with the real render device exclusive
to that preview slot: no other preview slot and no formal render is active
during the measurement window. Record the exact observation window and
conditions (slot, backend/device, whether any other slot or formal render was
active). If exclusivity cannot be obtained, label the sample `contended` and do
not use it to fix slot capacity or an SLA.

Formal reliability under contention: pick one focused formal gate operation for
the same small project (single compile/checkgd or one focused playtest
scenario — **not** an unrelated full suite). Run it alone as baseline, then with
one preview session active/observing, then with two. Record verdict, error
count, wall time, formal owner/queue wait, and confirm preview never adds a
formal owner row or causes a formal red/refusal; preview must park when the
formal owner/fence is active. If any formal result or timing is hurt by
preview, or if two preview slots hurt frame stability, set capacity to 1 (or
park preview more aggressively). If one slot is sufficient, keep 1.

### 9.5 Sampling and SLA rule

* Every latency/time metric is wall-clock seconds with its breakdown, measured
  from real timestamps in the tool report (not estimated).
* Collect **at least 3 valid samples** per scenario (prefer more when cheap),
  report raw samples and **P50** plus min/max, and keep failed/refused samples
  visible in a separate count — never silently discard failures to improve an
  average.
* No SLA/threshold is fixed in this design. Publish an SLA only from the pilot
  measurements and only after the formal-contention and isolation checks pass.
* If fewer than 3 valid samples exist, report the gap and no SLA.

### 9.6 Second target

Only after the first target completes 9.1–9.5 with no cross-session
contamination, no out-of-bounds effect, CPU fallback verified, formal gate
reliability preserved, and measured capacity chosen, repeat the reduced pilot
(isolation, add/delete, syntax error→fix, formal contention, optional Web check
if requested) on the second target game. Differences in project size/assets
must be recorded as measurements, not assumed.

## 10. Non-goals and exact boundaries

* **No new engine, no editor, no global hot-reload framework.** V0 does not
  claim arbitrary live GDScript/scene hot reload, editor protocol integration,
  or stateful hot patching. `reload` is incremental sync + import + restart of
  the session's own process.
* **No change to formal gates or locks.** The formal `render` owner row,
  deployment-admission fence, render-effect lock, process render lock, gate
  admission relay, refusal shapes, and formal evidence layout remain as they
  are. Preview must not bypass or weaken them.
* **No public surface.** No published port, public URL, Pages publish, public
  Web artifact, or new credential. Web export is only an explicit local Web
  check.
* **No cross-owner or foreign-process operation.** No sharing a session
  between owners/attempts, no arbitrary host path, no killing user or other
  project processes, no automatic reconciliation of unknown/live slot owners.
* **No game business-rule changes or edits to existing game-side probes.**
  Pilots use isolated small worktrees and read-only reuse of existing
  browser-audit/probe patterns.
* **Separately coordinated actions still required.** Nothing in this document
  authorizes or performs: creating/starting/restarting the preview service or
  any compose change; recreating `godot-builder` or the backend; any deployment
  or restart (use the existing deployment observation/quiescence, release
  checks, and owner authorization); granting GPU/render-node device cgroup
  access or writable mounts; creating real game-repo worktrees/branches;
  changing resource limits; publishing an SLA or capacity beyond the measured
  V0 pilot. Those remain separate operational decisions under the existing
  authorization process.

## 11. References

* `docker/godot/godot_harness.py` — engine helpers, formal owner/locks, refusal
  and retention contracts, backend health, input smoke.
* `Dockerfile.godot`, `docker-compose.yml` (`godot-builder`) — image, engine,
  GPU/device policy, private network, read-only workspace mount.
* `docs/godot-builder-harness.md` — formal HTTP routes, refusal/retention
  contracts and gate semantics.
* `docs/host-live-deployment-observation.md`, `core/deployment_quiescence.py`,
  `core/datadir.py` — deployment fence, owner observation and restart
  coordination.
* `aitelier/gate_admission.py`, `aitelier/tools/godot_compile`,
  `aitelier/tools/godot_playtest` — formal gate relay and tool verdict rules.
