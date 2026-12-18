# Switch-day runbook: platform Git custody migration and writer switch

Design authority: `design/state_platform_git_custody.md` sections 6 (M0–M5),
7 (backup consistency), 8.7–8.9, 9 (staged rollout and reversibility) and 10
(including the 2026-12-17 owner ruling S6 and round-3 constraints C1–C3).
This is an operator checklist for the `state.platform-git-custody` switch-day
work: deploy the reviewed code, create the marker table, set the migration
marker, run M0 inventory, M2 export, M3/M4 read verification, enable the
writer flag, run M4 catch-up and verification. It does **not** authorize M5
old-store deletion or offline compaction, and it does not enable new-store
30-day release, ref deletion or GC.

The commands below were checked against the repository at
`ca4a4c225f00cc5f134d829b029f6df576a3fe2d`:

- `tools/migrate_platform_custody.py` (`argparse` flags, exit status, modes,
  disk floor)
- `core/state_git_custody_migration.py` (summary JSON fields, verification,
  export, migration marker precondition)
- `tools/release_bundle_store.py` (marker CLI, marker pause summary, release
  projection/apply fields)
- `core/state_git_custody.py` (`FEATURE_ENV`, `ROOT_DIRNAME`,
  `MIGRATION_MARKER_TABLE`, marker APIs)
- `core/state_schema_setup.py` (schema setup cache and restart requirement)
- `core/source_identity.py` / `deploy/loaded_source.py` (running-source sha
  verification)

`tools/backup_platform_custody.py` is the designated backup candidate under
independent review/implementation; it is **not** present at the base commit of
this runbook. Its exact flags and any restore mode must come from its merged,
reviewed `--help` (see "Backup and restore" and "Open alignment notes").

## 0. Roles, variables, timing and preconditions

### Roles

| Role | Responsibility |
|---|---|
| Owner / approver | Approves the M2 migration window, the M4 writer switch, and any abort. Only the owner authorizes clearing the migration marker (abort or M5). Records the decision. |
| Operator / migration runner | Runs the commands in order, records each summary JSON and SQL readback, and stops at the first failed check. `--actor` identifies this role in audit fields; use a stable operator identifier, not a secret. |
| Backup executor | Runs the reviewed backup tool and records the backup manifest (DB snapshot time, per-repo snapshot times, refs and sha256 digests). |
| Verifier / reviewer | Reviews the dry-run/apply/catch-up/verify outputs and SQL readbacks; confirms the post-switch acceptance checklist. May be the operator plus an independent reviewer. |
| Other project directors | Coordinating owners of other projects on the same host. They must be notified of the two backend restarts and the migration window; confirm no conflicting release/GC/backup or backend restart is scheduled in the same window. |

### Shell variables

Run every command from one shell with these variables set. `REPO` is the
deployment checkout; `STATE_DB` and `CUSTODY_ROOT` are resolved from the
running backend in the pre-checks, not guessed if the deployment overrides
paths.

```bash
export REPO="${REPO:-$HOME/AItelier}"
export STATE_DB="${STATE_DB:-$HOME/.AItelier/aitelier.db}"
export CUSTODY_ROOT="${CUSTODY_ROOT:-$HOME/.AItelier/state-git-custody}"
export AITELIER_PORT="${AITELIER_PORT:-4444}"
export OPERATOR="<operator-identifier>"        # e.g. owner-oncall; <=200 chars
export MARKER_REASON="<switch-day M2-M4 reason>" # <=200 chars, never a secret
export REVIEWED_COMMIT="<reviewed 40-hex commit>"
export BACKUP_PARENT="<directory that will contain BACKUP_SET>" # from reviewed backup tool / owner
export DRY_RUN_JSON="${DRY_RUN_JSON:-$HOME/.AItelier/custody-dry-run.json}"
```

`core/datadir.py` resolves the default DB as `DPE_DB_PATH` or
`<AITELIER_HOME>/aitelier.db`, with `AITELIER_HOME` defaulting to
`$HOME/.AItelier`. The custody root is
`<AITELIER_HOME>/state-git-custody` (`core.state_git_custody.ROOT_DIRNAME`).
The compose service sets `AITELIER_HOME="${HOME}/.AItelier"`, and the host
and container share the same absolute data path. If the deployment overrides
`AITELIER_HOME` or `DPE_DB_PATH`, export the same values for host-side tools
before running anything.

### Timing and restart coordination

- **Measured migration window** (fixed migration tool at commit
  `479d644a09b04415af96ba5701d970679fa975bf`, on the v3 database copy):
  **102/102 targets exported in 298 s; verify took 179 s**. The 2026-12-17
  baseline was 4,143 artifacts total = 1,389 present + 2,754 released (1,390
  present was read later that day). Extrapolating the measured fixed-tool run
  to roughly 1,430 present rows gives an estimate of **1–2 hours for M2
  export plus ~1 hour for the two verify passes** (Step 7 and Step 10),
  before backup and restart overhead. The actual present-row count is measured
  at run time; never treat 1,389, 1,390 or 4,143 as a fixed target.
- **Two backend restarts** are required: Step 2 restarts the backend so the
  new code is loaded and `StateService` initializes the State schema (creating
  `state_git_custody_migration_marker`); Step 8 recreates the backend so the
  container environment gets `AITELIER_STATE_GIT_CUSTODY=true`. A backend
  restart is a short request outage and cancels in-flight HTTP work; it is not
  a long stop, but schedule it with other project directors.
- Notify other project directors before Step 2 and before Step 8, and record
  their acknowledgement. Do not overlap the switch with a scheduled release
  reaper pass (`deploy/aitelier-retention-reaper.service` on installations that
  use it), a manual `release_bundle_store.py --apply`, or any backup/GC/VACUUM
  operation. The migration marker itself pauses old-store release selection
  once Step 4 runs; the backup tool's maintenance/backup gate pauses release
  and GC during Step 3.
- **Stop rule**: any non-zero exit, any summary field that does not match the
  expected value below, any `failures` entry, or any unexplained difference in
  the counts is a stop. Do not "continue because it says success". Never
  improvise deletion, `VACUUM`, manual table creation, or an implicit marker
  clear.

## 1. Pre-switch checklist (before Step 1)

Each line must be true before starting the ordered steps:

- [ ] The reviewed switch change (including the migration tool, marker, reader
      and writer code) is approved and ready to merge; the reviewed commit SHA
      is recorded in `REVIEWED_COMMIT`.
- [ ] `tools/backup_platform_custody.py` has completed independent review and
      was merged into the switch commit; its `--help` output is saved with the
      switch record. If it is not merged yet, **stop and complete its review
      and merge first**; do not substitute an invented command line.
- [ ] Owner approvals for M2 migration and M4 writer switch are recorded;
      separate owner approval for M5 old-store deletion/offline compaction is
      **not** part of this runbook.
- [ ] Other project directors have been notified and acknowledged the two
      restart windows (Step 2 and Step 8) and the migration window (Section 0:
      ~1–2 h M2 export plus ~1 h for the two verify passes, before backup and
      restart overhead).
- [ ] No manual release, GC/repack, backup or `VACUUM` is running; the
      scheduled daily release/reaper unit is not due during the switch window
      (or its run has completed and is recorded).
- [ ] Deployment checkout is clean and on the intended branch:
      ```bash
      cd "$REPO"
      git status --porcelain
      test -z "$(git status --porcelain)"
      git rev-parse --abbrev-ref HEAD
      ```
      Expected: empty first/`test` exits 0; branch is the deployment branch
      (normally `main`). If the tree is dirty, stop and resolve before merging.
- [ ] Record the current running backend's source identity and health:
      ```bash
      curl -fsS "http://127.0.0.1:${AITELIER_PORT}/health" \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], d["source_identity"]["vcs"]["commit"], d["source_identity"]["vcs"]["dirty"], d["process"]["started_at"])'
      ```
      Expected: exit 0, first token `ok`, `False` for dirty, and a recorded
      commit/start time. Save these values as the before-switch baseline.
- [ ] Resolve the real DB path and custody root from the backend process, and
      record them:
      ```bash
      cd "$REPO"
      docker compose exec -T aitelier python3 -c \
        'from core import datadir, state_git_custody as c; print(datadir.db_path()); print(c.custody_root())'
      ```
      Expected: two absolute paths printed, exit 0. Use these exact paths for
      `STATE_DB`/`CUSTODY_ROOT` if they differ from the defaults above (they
      must be visible on the host too, because the data directory is
      bind-mounted at the same absolute path).
- [ ] Record old-store baseline counts (tables exist before the schema upgrade;
      no new custody rows exist yet):
      ```bash
      sqlite3 "$STATE_DB" "SELECT
        (SELECT count(*) FROM state_git_artifacts),
        (SELECT count(*) FROM state_git_bundle_store),
        (SELECT coalesce(sum(length(payload)),0) FROM state_git_bundle_store),
        (SELECT count(*) FROM state_git_bundle_releases);"
      ```
      Expected: one row of four integers; save it (old-store row count, payload
      bytes and old release-ledger row count must remain unchanged through the
      switch). Also record `state_git_custody` present-row count as `0` if the
      table exists, or `n/a` before Step 2 creates it.
- [ ] Confirm the feature flag is currently absent or disabled in the backend:
      ```bash
      cd "$REPO"
      docker compose exec -T aitelier printenv AITELIER_STATE_GIT_CUSTODY || true
      ```
      Expected: empty output (or a non-truthy value such as `0`/`false`). The
      flag is enabled only at Step 8.
- [ ] **Blocking disk budget gate** (DB/backup filesystem, before Step 3).
      Step 3 takes a full `sqlite3.Connection.backup` snapshot of the ~134 GB
      State DB; by default `BACKUP_SET`, `STATE_DB` and `$CUSTODY_ROOT` share
      the `/home` filesystem. Free space on the DB/backup filesystem must be
      at least:
      `DB_BYTES + projected unique_object_bytes + 2 x disk floor (5 GiB floor
      -> 10 GiB) + 30 GiB margin`. `unique_object_bytes` comes from the
      read-only Step 5 dry-run (`projection.projected.unique_object_bytes`);
      run that dry-run once now if needed (writes nothing; needs neither marker
      nor flag), save its JSON to `$DRY_RUN_JSON`, and re-run it at Step 5 as
      the recorded M0 readback. The migration floor remains 5,120 MiB
      (`--free-floor-mib` cannot be set below 5,120) and the tool needs
      `floor + 3 * bundle_size` free for the largest bundle during
      admission/quarantine/pack (`projection.projected.disk_floor_may_stop`
      must be `false` at Step 5).
      ```bash
      cd "$REPO"
      python3 tools/migrate_platform_custody.py "$STATE_DB" --dry-run --rehearsal-sample 5 > "$DRY_RUN_JSON"
      stat -c 'dev=%d %n' "$(dirname "$STATE_DB")" "$BACKUP_PARENT" "$(dirname "$CUSTODY_ROOT")"
      df -PB1 "$(dirname "$STATE_DB")" "$BACKUP_PARENT"
      DB_BYTES=$(( $(stat -c %s "$STATE_DB") + $(stat -c %s "${STATE_DB}-wal" 2>/dev/null || echo 0) ))
      UNIQUE_OBJECT_BYTES=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["projection"]["projected"]["unique_object_bytes"]))' "$DRY_RUN_JSON")
      FLOOR_BYTES=$((5120 * 1024 * 1024))
      MARGIN_BYTES=$((30 * 1024 * 1024 * 1024))
      NEED_BYTES=$((DB_BYTES + UNIQUE_OBJECT_BYTES + 2 * FLOOR_BYTES + MARGIN_BYTES))
      FREE_BYTES=$(df -PB1 "$(dirname "$STATE_DB")" | awk 'NR==2 {print $4}')
      echo "db=$DB_BYTES unique_objects=$UNIQUE_OBJECT_BYTES floor_x2=$((2 * FLOOR_BYTES)) margin=$MARGIN_BYTES need=$NEED_BYTES free=$FREE_BYTES"
      test "$FREE_BYTES" -ge "$NEED_BYTES"
      ```
      Expected: dry-run exits 0 with `status == "ok"`; `unique_object_bytes`
      is present and numeric; `dev=` matches for DB, `BACKUP_PARENT` and
      custody root; both `df` rows show available bytes; `echo` shows
      `free >= need`; `test` exits 0. **Stop
      condition**: any non-zero exit, missing/non-numeric
      `unique_object_bytes`, differing filesystem devices without an explicit
      owner decision (option (a) below), or `free < need` -> **stop before
      Step 3 and ask the owner**. Do not fill the disk down to the 5 GiB floor
      and do not choose a mitigation yourself. Owner options (operator must
      not choose autonomously):
      - **(a)** place `BACKUP_SET` on another filesystem with enough free
        space for the DB snapshot; verify that filesystem separately and
        record the owner decision; or
      - **(b)** do not take a full DB snapshot on switch day and use "M2 only
        writes new additive tables, old tables immutable" as the rollback
        basis. This deviates from design §7 (consistent DB + repo backup
        pair) and requires explicit owner approval recorded in the switch
        log.

## 2. Ordered switch-day steps (summary)

| Step | Design phase | Change | Owner/executor | Rollback / boundary (short form) |
|---|---|---|---|---|
| 1 | M1 deploy | Merge reviewed change to `main`, push, verify sha | Operator | Redeploy previous commit; flag off; old store unchanged; before restart running backend is unaffected |
| 2 | M1 schema prep | Restart backend once; load new code and create marker table via `StateService` schema init | Operator, coordinated | Restart again/previous binary; additive tables ignored by old code; no custody rows/repos yet |
| 3 | §7 backup | Capture consistent DB + per-project repo snapshot pair and manifest | Backup executor | Backup is the restore anchor; DB-only is incomplete once new rows exist |
| 4 | before M2 | Set durable migration marker; confirm release pause | Owner/operator | Explicit clear only on owner-authorized abort/M5; setting marker changes no data |
| 5 | M0 | Read-only inventory/dry-run with digest/bundle-header checks and projection | Operator | Read-only, nothing written; rerun safe |
| 6 | M2 | Apply oldest→newest export into per-project custody repos (tool env flag only; backend writer still old) | Operator, owner-approved | Flag off (already off); old store untouched; explicit clear on abort; resumable, no deletion |
| 7 | M3/M4 | Read-only verify every present row in both stores before writer switch | Verifier/operator | Read-only; failure blocks Step 8 |
| 8 | M4 | Put `AITELIER_STATE_GIT_CUSTODY=true` in `.env`, recreate backend (writer switch) | Operator, coordinated | Remove/disable flag and recreate backend; old read/write still usable, old store unchanged; old binary needs zero new rows or reverse-export approval |
| 9 | M4 | Catch-up export + re-verification with flag on | Operator | Same as Step 8 rollback; resumable; no deletion |
| 10 | M4 | Final read-only verify, both stores, all present rows | Verifier/operator | Read-only; failure blocks marker clear/acceptance |
| 11 | M5/abort only | Clear migration marker **only** on owner-authorized abort or after M5 retirement | Owner | Re-set marker with owner decision; clear never happens implicitly by restart/release |

## Step 1 — Merge to `main`, push, verify sha (M1 deploy)

**Owner/executor**: Operator / release engineer (no owner approval needed beyond the reviewed merge itself).
**Preconditions**: Pre-switch checklist complete; deployed main branch can be fast-forwarded/merged according to the repository workflow; no uncommitted changes in `$REPO`.

Commands:

```bash
cd "$REPO"
git fetch origin main
git checkout main
git pull --ff-only origin main
# Merge the reviewed change using the repository's normal (non-force) workflow:
# fast-forward if possible; otherwise the reviewed merge result is the switch commit.
git merge --ff-only "$REVIEWED_COMMIT"
git push origin main
export SWITCH_SHA="$(git rev-parse HEAD)"
test "$SWITCH_SHA" = "$(git ls-remote origin refs/heads/main | awk '{print $1}')"
git merge-base --is-ancestor "$REVIEWED_COMMIT" "$SWITCH_SHA"
git status --porcelain
```

If the reviewed change cannot fast-forward, use the repository's normal merge
policy (record the resulting merge commit as `SWITCH_SHA`) and never force-push.

Expected readback:

- `git merge --ff-only` and `git push origin main` exit 0; no force push.
- `git rev-parse HEAD` prints a 40-hex SHA and equals the first field of
  `git ls-remote origin refs/heads/main`; the equality `test` exits 0.
- `git merge-base --is-ancestor "$REVIEWED_COMMIT" "$SWITCH_SHA"` exits 0.
- `git status --porcelain` is empty (working tree clean).
- The remote `main` now names `SWITCH_SHA`; record it in the switch log. The
  backend process is still running the previous loaded source until Step 2.

Rollback and boundary:

- If the merge/push is wrong, do not proceed; correct the merge normally (no
  force push) or deploy the previous commit. The new tables/code are additive
  and default-off; old code ignores them and the old store is unchanged.
- A merge changes files on disk in the live source mount; the running process
  continues serving previously imported modules until restarted. Verify with
  `deploy.loaded_source` after Step 2, not here.
- Once Step 8 and later have created new `state-git:` platform rows, an old
  binary cannot read them until either zero new rows exist or a reverse-export
  tool is separately approved (design §6 M4); a flag-off new binary still reads
  both stores.

## Step 2 — Restart backend once to create the marker table (M1 schema prep)

**Owner/executor**: Operator; restart window coordinated with other project directors.
**Preconditions**: Step 1 complete; `git status --porcelain` empty; no in-flight
critical request expected during the short restart window.

Why this step exists: `state_git_custody_migration_marker` is created by
`StateService`/State schema initialization (`core/state_attempt_schema.py`
`GIT_CUSTODY_SCHEMA` executed by `StateAttempts` / State schema setup), not
by a bare `StateDatabase()` opener. Restarting the backend once both loads the
merged code and lets startup's `StateService` construction run the schema
upgrade. The marker CLI will otherwise fail with:
`no state_git_custody_migration_marker table; start the server once so the
State schema upgrade creates it, then retry`.

Commands:

```bash
cd "$REPO"
docker compose restart --no-deps aitelier
python3 -m deploy.loaded_source \
  --url "http://127.0.0.1:${AITELIER_PORT}/health" --tree "$REPO"
sqlite3 "$STATE_DB" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='state_git_custody_migration_marker';"
sqlite3 "$STATE_DB" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('state_git_projects','state_git_custody','state_git_custody_migration','state_git_custody_migration_marker');"
docker compose exec -T aitelier printenv AITELIER_STATE_GIT_CUSTODY || true
```

Wait for `/health` to answer before running `deploy.loaded_source`; the
`loaded_source` command itself fetches `/health`.

Expected readback:

- `docker compose restart --no-deps aitelier` exits 0; the backend answers
  `/health` HTTP 200 with JSON `status == "ok"`.
- `python3 -m deploy.loaded_source ...` exits **0**: the running process's
  `source_identity.digest` matches the checked tree and its reported
  `source_identity.vcs.commit == SWITCH_SHA` (the covered files and whole-tree
  commit both match; `vcs.dirty == false`). Exit 1 is a mismatch; exit 2 is
  unverifiable — stop and investigate either way.
- Marker-table query prints `1`; the additive-tables query prints `4` (or at
  least 4 if later tables exist). If the marker table query prints `0`, stop:
  the schema upgrade did not run on startup; inspect backend startup logs and
  restart again rather than creating the table by hand.
- `printenv AITELIER_STATE_GIT_CUSTODY` prints nothing or a non-truthy value
  (flag remains off at this stage; enabling it is Step 8 only).
- Old-store baseline counts (from the pre-checks) are unchanged: schema
  initialization is additive/idempotent and writes no custody repos/rows.

Rollback and boundary:

- If startup fails or `loaded_source` is non-zero, restart/redeploy the
  previous known-good commit and re-verify `/health`. Additive tables created
  by this step are harmless to older code while the flag is off; they are
  `IF NOT EXISTS` and old readers/writers ignore them.
- No custody root, project repository, custody row or migration row is created
  by this step. Backend restart interrupts in-flight HTTP requests; coordinate
  with other project directors as noted in Section 0.

## Step 3 — Capture pre-migration consistent backup pair (design §7)

**Owner/executor**: Backup executor, coordinated with operator; release/GC
must be paused by the backup gate.
**Preconditions**: Step 2 complete; `tools/backup_platform_custody.py` reviewed
and merged; owner switch window approved; the blocking disk budget gate below
passed (if not, stop and ask the owner; do not choose a mitigation yourself).
**Command source**: `tools/backup_platform_custody.py` is merged and reviewed;
its `--help` remains the authority for flags. Save its `--help` output with the
switch record before running. Do not invent flags.

The tool holds the durable maintenance/backup gate (pausing release and GC,
not intake/materialization) throughout acquisition, including the
`sqlite3.Connection.backup` snapshot and its `PRAGMA integrity_check` on the
snapshot copy (~134 GB live). Allow time for the full run, record the start/end
timestamps and actual duration in the switch log, and do not interrupt it
mid-run. A crash leaves the durable gate active (fail-closed) until inspected
with `--gate-status` and explicitly cleared with `--clear-gate --actor NAME`.

**Blocking disk budget gate (must pass immediately before taking BACKUP_SET)**:

The full `sqlite3.Connection.backup` snapshot of the ~134 GB State DB,
the Step 5 dry-run's projected `unique_object_bytes`, twice the 5 GiB disk
floor (10 GiB) and a 30 GiB margin must fit in free space on the DB/backup
filesystem. By default `BACKUP_PARENT`, `STATE_DB` and `$CUSTODY_ROOT` share
the `/home` filesystem. Re-run this gate from the same shell immediately before
backing up (free space can change):

```bash
cd "$REPO"
stat -c 'dev=%d %n' "$(dirname "$STATE_DB")" "$BACKUP_PARENT" "$(dirname "$CUSTODY_ROOT")"
df -PB1 "$(dirname "$STATE_DB")" "$BACKUP_PARENT"
DB_BYTES=$(( $(stat -c %s "$STATE_DB") + $(stat -c %s "${STATE_DB}-wal" 2>/dev/null || echo 0) ))
UNIQUE_OBJECT_BYTES=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["projection"]["projected"]["unique_object_bytes"]))' "$DRY_RUN_JSON")
FLOOR_BYTES=$((5120 * 1024 * 1024))
MARGIN_BYTES=$((30 * 1024 * 1024 * 1024))
NEED_BYTES=$((DB_BYTES + UNIQUE_OBJECT_BYTES + 2 * FLOOR_BYTES + MARGIN_BYTES))
FREE_BYTES=$(df -PB1 "$(dirname "$STATE_DB")" | awk 'NR==2 {print $4}')
echo "db=$DB_BYTES unique_objects=$UNIQUE_OBJECT_BYTES floor_x2=$((2 * FLOOR_BYTES)) margin=$MARGIN_BYTES need=$NEED_BYTES free=$FREE_BYTES"
test "$FREE_BYTES" -ge "$NEED_BYTES"
```

Expected readback: `dev=` matches for DB, `BACKUP_PARENT` and custody root;
both `df` rows show the checked filesystems' available bytes; the `echo` line
shows `free >= need`; `test` exits 0. **Stop condition**: if
`test` exits non-zero (`free < need`), any path is missing,
`unique_object_bytes` is null/non-numeric, or the filesystem devices differ
without an explicit owner decision (option (a) below) — **stop before running
the backup tool and ask the owner**. Do not fill the disk down to the 5 GiB
floor and do not choose a mitigation yourself. Owner options (operator must
not choose autonomously):
- **(a)** place `BACKUP_SET` on another filesystem with enough room for the DB
  snapshot; verify that filesystem's free space separately and record the
  owner decision; or
- **(b)** do not take a full DB snapshot on switch day and use "M2 only writes
  new additive tables, old tables immutable" as the rollback basis. This
  deviates from design §7's consistent DB + repo backup pair and requires
  explicit owner approval recorded in the switch log.

Commands:

```bash
cd "$REPO"
python3 tools/backup_platform_custody.py --help
export BACKUP_SET="${BACKUP_PARENT}/custody-backup-$(date -u +%Y%m%dT%H%M%SZ)"
START_TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
python3 tools/backup_platform_custody.py "$STATE_DB" \
  --backup-dir "$BACKUP_SET" \
  --custody-root "$CUSTODY_ROOT" \
  --actor "$OPERATOR" \
  --reason "$MARKER_REASON"
END_TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "backup_start=$START_TS backup_end=$END_TS backup_set=$BACKUP_SET"
# Record BACKUP_SET, the printed manifest path/value, and the manifest sha256
# (sha256sum "$BACKUP_SET/manifest.json") in the switch log.
```

The tool creates `$BACKUP_SET` if absent and writes `manifest.json` there;
choose a fresh timestamped path (it refuses an existing manifest). It
acquires the durable backup gate, takes the SQLite snapshot with
`sqlite3.Connection.backup`, snapshots every per-project custody repository
with `git bundle create --all` (an empty repository gets a zero-byte `empty`
snapshot), releases the gate, and writes the manifest atomically.

Required properties and readback (design §7; verify from the tool's output and
manifest):

- Blocking disk budget gate exited 0 immediately before the backup; record
  `DB_BYTES`, `UNIQUE_OBJECT_BYTES`, `FLOOR_BYTES`, `MARGIN_BYTES`,
  `NEED_BYTES`, `FREE_BYTES`, filesystem `dev=` values and any owner decision
  (option (a) other filesystem, or option (b) no full DB snapshot) in the
  switch log.
- Tool exits **0**; `$BACKUP_SET/manifest.json` exists with
  `format = "aitelier-platform-custody-backup-v1"` and records: `created_at`;
  `ordering = "database-snapshot-before-repository-snapshots"`; `database`
  (`file`, `size`, `sha256`, `snapshot_started_at`, `snapshot_completed_at`);
  `repositories` (per-repo `project_id`, `repo_key`, `format`
  `git-bundle`/`empty`, `snapshot_file`, `size`, `sha256`, `refs`,
  `snapshot_started_at`, `snapshot_completed_at`); and `gate` (`actor`,
  `reason`, `acquired_at`, `released_at`, `released_by`). Save the manifest and
  its sha256 with the switch record. (If the owner explicitly approved option
  (b), the switch log records that design §7 deviation, the approval, and the
  additive-M2/immutable-old-tables rollback basis; there is no full DB
  snapshot in `BACKUP_SET`.)
- The backup gate pauses **release and GC** during acquisition (not intake or
  materialization); the backend need not stop and deliveries may continue. The
  gate is released after the snapshots complete; record that release/GC were
  paused, not merely assumed paused.
- DB snapshot is taken with `sqlite3.Connection.backup` (WAL-safe), **before**
  the per-project repo snapshots, so every present custody row committed before
  the DB snapshot has its ref/objects in the repo snapshot as long as release
  and GC were paused. Never substitute a raw copy of a live DB with a
  non-empty WAL.
- At this pre-M2 point there are normally zero per-project platform repos
  (pre-existing ones, if any, must all be in the snapshot); the manifest still
  lists that fact. The DB snapshot contains all historical old-store rows
  (inline or old `state_git_bundle_store` payloads) so it is self-contained for
  those rows.
- If the tool exits non-zero, the manifest is missing a DB/repo digest or
  timestamp, or release/GC could not be shown paused during acquisition, stop
  and fix before continuing. A DB-only backup is **not** complete once new
  custody rows exist; keep this pre-migration pair as the rollback anchor and
  take pair backups (not DB-only) for any later restore point. If the budget
  gate fails, do not start the backup and do not fill the disk to the floor:
  stop and ask the owner to choose option (a) or (b); the operator must not
  choose autonomously.

Rollback and boundary:

- The backup pair is not modified by later steps and is the restore anchor for
  Step 6/8/9 rollback and M5. If the owner approved option (b), the rollback
  basis is additive-M2/immutable-old-tables rather than a full DB snapshot;
  record that design §7 deviation and do not claim a full backup pair. Do not
  delete the pre-migration DB file or per-project repo snapshots until
  acceptance; deleting that backup is a separate owner action (design §6 M5
  and §10).
- Restoring this pair is described in Section 3 below; replacing a DB file in
  place requires a backend restart (`core/state_schema_setup.py` caches schema
  setup per DB file/inode, so an in-place replacement does not rerun structural
  setup until restart).

## Step 4 — Set the durable migration marker (before M2 export)

**Owner/executor**: Owner acts/authorizes; operator runs the CLI. Marker changes
do not require the feature flag (`tools/release_bundle_store.py` docstring).
**Preconditions**: Step 2 created `state_git_custody_migration_marker`; Step 3
backup pair is complete; owner approved M2; record marker state before change.

Commands:

```bash
cd "$REPO"
python3 tools/release_bundle_store.py "$STATE_DB" \
  --set-migration-marker --actor "$OPERATOR" --reason "$MARKER_REASON"
python3 tools/release_bundle_store.py "$STATE_DB" --dry-run
sqlite3 "$STATE_DB" "SELECT marker_id,active,set_at,set_by,set_reason,cleared_at,cleared_by FROM state_git_custody_migration_marker WHERE marker_id=1;"
```

Verified CLI semantics: `--set-migration-marker` is mutually exclusive with
`--dry-run`/`--apply`/`--clear-migration-marker`; it requires non-empty
`--actor` and `--reason` (each at most 200 characters). The command prints a
JSON summary with `database`, `action`, `changed`, `marker`.

Expected readback:

- Set command exits 0; JSON:
  `action == "set"`, `changed == true` on first set (a rerun while already
  active is idempotent: `changed == false` and the original `set_at`/`set_by`/
  `set_reason` are preserved), `marker.active == true`, `marker.set_by ==
  "$OPERATOR"`, `marker.set_reason == "$MARKER_REASON"`,
  `marker.cleared_at == null`, `marker.cleared_by == null`, all audit fields
  present.
- Release projection `--dry-run` exits 0 and reports the pause:
  `paused_by_migration == true`, `migration_marker.active == true`,
  `migration_marker.set_by == "$OPERATOR"`, `rows == 0`,
  `payload_bytes == 0`, `raw_size == 0`, `digests == []`,
  `eligible_rows == 0`, `eligible_payload_bytes == 0`, `batches == 0`.
  (While active, both projection and `--apply` select/write/delete nothing;
  exit is 0.)
- SQL readback returns exactly one row `marker_id=1`, `active=1`, operator
  actor and reason; cleared columns NULL.
- If the CLI says `no state_git_custody_migration_marker table; start the
  server once ...`, go back to Step 2; do not create the table manually.

Rollback and boundary:

- The marker only pauses old-store release selection; it does not block
  reads, writes, intake or materialization and does not change data. Rollback
  is only an **explicit owner-authorized abort**:
  `python3 tools/release_bundle_store.py "$STATE_DB" --clear-migration-marker --actor "$OPERATOR"`
  (see Step 11). Never rely on a restart or a release attempt to clear it;
  the code never clears it implicitly.
- The marker stays active through M2, M4 catch-up and re-verification, and
  beyond until M5 old-store retirement or owner-authorized abort.

## Step 5 — M0 inventory / dry-run (no writes)

**Owner/executor**: Operator.
**Preconditions**: Marker active (Step 4); backup pair recorded; disk check
below will be computed by the tool; no writes occur in this step.

Commands:

```bash
cd "$REPO"
python3 tools/migrate_platform_custody.py "$STATE_DB" --dry-run --rehearsal-sample 5
```

`--dry-run` is the default mode when no mode flag is given; it writes nothing
to the State DB or custody filesystem and never creates the custody root or a
project repository. `--sample N` optionally verifies only the first N present
rows in oldest-to-newest order; omitting it verifies all present rows (the
recommended M0 readback). `--rehearsal-sample N` defaults to 1 and `0` disables
the sampled import rehearsal; the command above uses 5 for a more stable disk/
time projection. `--sample`/`--rehearsal-sample` are inventory-only and cannot
be combined with `--apply`/`--verify`.

Expected readback (stdout is JSON; exit 0 only when `status == "ok"`):

- Exit **0**; `mode == "inventory"`, `status == "ok"`, `failures == []`,
  `watermark` and `finished_at` present, `flag_enabled` reflects the tool
  process (false here; the inventory does not require the flag).
- `counts`: `total_artifacts` equals the row count from pre-checks;
  `failed == 0`; `present` is the owned old-store present-row count;
  `released` is the released-row count; `unowned` is the unowned present
  count; `already_migrated` is 0 on a first run (or the existing platform
  count); `legacy_inline` is reported. Record the actual numbers; they are
  measured at run time, not hard-coded.
- `verification`: with no `--sample`, `sampled == false`,
  `sample_size_requested == null`, `candidates == verified`, and
  `unverified_sampled_out == 0`. Every verified row passed stored-bundle digest
  verification and the migration exportability header rule. If `failures` has
  any entry (`verification`, `bundle_header`, `reference`, `missing_store`,
  `legacy_inline`, `inline_digest`, `custody_conflict`, ...), stop **before**
  any write: the tool fails closed and writes nothing.
- `priority` and `priority_source == "validation_failures (the external
  62-commit list is not fabricated)"`: `priority` is the validation-failure
  list, not the externally tracked 62-commit list; if the owner requires
  individual checks of that external list, do it separately from the owner's
  list (see Open alignment notes).
- `ownership.owned_commits`, `unowned` list, `ref_shapes`, `per_project` and
  `items` are present; record `unowned` (these stay in the old store and are
  not exported to any project repository).
- `projection.projected`: `export_rows == counts.present`;
  `required_free_for_largest_admission == free_floor_bytes + 3 * max_bundle`
  (from `projection.from_db_metadata.max_bundle_bytes` and
  `free_floor_bytes`, default 5,120 MiB floor); `free_margin_after_largest_admission
  > 0`; `disk_floor_may_stop == false`. Record `unique_object_bytes` (dedup-aware
  measure), `wall_seconds`, `from_db_metadata.raw_bundle_bytes_total` and
  `max_bundle_bytes`. If `disk_floor_may_stop == true` or margin is not positive,
  stop and free space before Step 6. `--free-floor-mib` may not be set below
  5,120.

Rollback and boundary:

- Read-only: no State writes, no custody root/repo creation, no rollback
  needed; rerun is safe. Rehearsal imports happen only in throwaway temporary
  directories, never in the custody root.

## Step 6 — M2 export (`--apply`; backend writer still off)

**Owner/executor**: Owner-run migration / operator, with owner approval for M2.
**Preconditions**: Step 5 `status == "ok"` with empty `failures` and positive
disk margin; marker active; backup pair recorded; disk free above floor; owner
approval recorded. The backend flag is **still off**: the tool process gets
`AITELIER_STATE_GIT_CUSTODY=true` for this command only, so old-backend writes
continue on the old path and will be collected by M4 catch-up in Step 9.

Commands:

      ```bash
      cd "$REPO"
      AITELIER_STATE_GIT_CUSTODY=true python3 tools/migrate_platform_custody.py "$STATE_DB" --apply
      ```

Flag semantics verified in `core/state_git_custody.py`: only explicit
affirmative values (`1`, `true`, `yes`, `on`, case-insensitive, trimmed) enable
the feature; unset/empty/`0`/`false`/`off`/other refuses before any write.
`--apply` (alias `--export`) requires the flag explicitly enabled; it takes
`--catch-up`, `--project PROJECT_ID`, `--limit N`, and `--free-floor-mib N`
(default 5,120; below 5,120 is a parser error) as needed; `--project`/`--limit`
are not valid without `--apply`. Do not put the flag in `.env` yet.
`--project PROJECT_ID` restricts an `--apply` pass to one State project and
can be used to batch the M2 export into smaller runs: process small projects
first and run the largest project (`wuxia-myth`) last, saving each pass's JSON
summary. Batching does not relax the final readback: the per-project passes
must together cover every owned present target from Step 5 (a final
unrestricted `--apply` is idempotent and re-verifies existing targets).

Expected readback (JSON stdout; exit 0 only when `status == "ok"`):

- Exit **0**; `mode == "export"`, `status == "ok"`, `apply == true`,
  `catch_up == false`, `flag_enabled == true`, `failures == []`,
  `stopped == null`, `limit_reached == false`, `cleanup_pending == false`,
  `watermark` and `finished_at` present.
- `exported` counts this pass's exports (including `recovered`, which is also
  counted in `exported`); `already_migrated` is 0 on the first pass (or the
  pre-existing verified count); `skipped_released` is recorded; `recovered == 0`
  normally (if >0 inspect each `recovered` target); `exported` should cover all
  owned present targets from Step 5. Every entry in `targets` has
  `status` in `exported`, `recovered`, `already_migrated`, `skipped_released`
  (no `failed` or `stopped_disk_floor`); exported targets carry
  `project_id`, `commit_sha`, 64-hex `closure_sha256`, `ref_name` equal to
  `refs/aitelier/custody/<commit_sha>`, non-negative `missing_objects_packed`,
  and positive `attempts`.
- `counts_before` and `counts_after` present; `counts_after.present_custody_rows`
  equals the pre-pass present custody baseline plus this pass's `exported`
  (with no unexpected pre-existing/released rows); `counts_after.migration_done_rows`
  covers all migrated targets (`phase='done'`); `per_project` buckets record
  exported/already_migrated/skipped_released/failed counts.
- `stale_quarantine_removed` records any dead quarantine directories swept
  before the pass (normally `[]`); quarantine for each committed target was
  deleted; `cleanup_pending == false` (if true, inspect target
  `cleanup_errors`/quarantine and do not proceed to writer switch).
- Old rows untouched: re-run the pre-check SQL for `state_git_artifacts`,
  `state_git_bundle_store` rows/bytes and `state_git_bundle_releases` rows; all
  must equal the pre-switch baseline (M2 never mutates old artifact/store rows
  or either release ledger). `state_git_custody` now has present rows; each
  project's repository exists under `$CUSTODY_ROOT/<p-...>.git` with
  `refs/aitelier/custody/<commit>`.
- Failure handling: exit 1 with `status == "failed"` or
  `{"status":"error","error":"..."}` → stop; inspect `failures` (`project_id`,
  `commit_sha`, `reason`), `targets` failed entries and the affected target;
  do not proceed to writer switch. One failed target is recorded `failed` and
  the pass continues with remaining targets, returning overall nonzero — never
  treat partial success as success. Fix the cause and rerun the identical
  command (idempotent, skips verified targets and re-verifies existing refs),
  or execute the owner-authorized abort.
- Disk floor: exit **2** with JSON `status == "stopped_disk_floor"`,
  `stopped` naming `project_id`, `commit_sha`, `reason`, and the target
  `status == "stopped_disk_floor"`; the pending checkpoint's `last_error` starts
  with `stopped_disk_floor`. Restore free space above the floor and rerun the
  same command; it resumes. (Python `argparse` usage errors also exit 2 without
  a JSON summary — check stderr rather than treating that as a disk stop.)

Rollback and boundary:

- Backend writer is already off; old reads/writes remain available and the old
  store is unchanged (verified above). New custody rows/repos are additive and
  resumable. On an owner-authorized abort: do not delete new tables, rows or
  repos (deletion is M5, separately approved); clear the marker explicitly with
  Step 11's clear command and leave old path authoritative for old data.
- Rollback nuance verified in code: the new reader code deployed at Step 2 is
  not gated by the feature flag (`core/state_git_custody_reads.py`
  `resolve_base_plan` prefers a present same-project custody row over the old
  store). With M2 rows now present, flag off alone does not make new-code reads
  ignore them; the old store remains intact and readable, but returning readers
  to old-only behavior requires the previous binary/commit (which ignores
  platform rows) or restoring the pre-migration DB pair. An old binary cannot
  read new `state-git:` rows until zero new rows exist or a reverse-export tool
  is separately approved (design §6 M4/§9).
- Never run `release_bundle_store.py --apply`, GC/repack or `VACUUM` here;
  the marker keeps old-store release paused.

## Step 7 — Pre-writer-switch verification (`--verify`, read-only)

**Owner/executor**: Verifier/operator, independent review recommended.
**Preconditions**: Step 6 exited 0 with `status == "ok"` and `failures == []`;
marker active; backend writer flag still off.

Commands:

```bash
cd "$REPO"
python3 tools/migrate_platform_custody.py "$STATE_DB" --verify
```

`--verify` is read-only: it re-verifies every present row in both stores
without writing State or old rows, checks old stored bytes/digests for
unreleased present old rows, ownership coverage, and materializes every present
`state_git_custody` row through the reader (`materialize_platform_plan`) into a
fresh temporary empty destination repository, comparing commit/tree and closure
digest. `--catch-up` cannot be combined with `--verify` (parser error).

Expected readback (exit 0 only when healthy):

- Exit **0**; `mode == "verify"`, `status == "ok"`, `healthy == true`,
  `failures == []`, `flag_enabled == false` (tool process has no flag at this
  step), `watermark` and `finished_at` present.
- `counts.present_custody_rows == counts.platform_verified` and matches the
  M2 exported present rows (plus any pre-existing present rows);
  `counts.present_artifacts`/`total_artifacts`/`released` match the Step 5
  inventory counts plus any new rows committed meanwhile (record both);
  `counts.old_verified` covers unreleased old-store rows and matches the old
  store count (old bytes still readable); `counts.unowned == len(unowned)`;
  `counts.c1_release_overridden` is recorded.
- `unowned` is a list of commits with no owning State project; record it for
  manual mapping. It stays in the old store and is not exported; unowned rows
  are **not** a verify failure by themselves (verify fails owned present
  artifacts with missing custody or any digest/tree/closure/ref failure, with
  `failures[].kind` such as `old_store`, `missing_store`, `missing_custody`,
  `platform_custody`, `reference`, `custody_conflict`).
- Any non-zero exit, `healthy == false`, or non-empty `failures` is a stop:
  failures name the commit and project where applicable; do not enable the
  writer flag; preserve the summary; repair/re-run M2 or abort per owner.

Rollback and boundary:

- Read-only; no rollback needed. A failure blocks Step 8. Old store is still
  untouched; no deletion/VACUUM/release/GC has run.

## Step 8 — Enable the feature flag and recreate backend (M4 writer switch)

**Owner/executor**: Operator; restart coordinated with other project directors.
**Preconditions**: Step 7 exit 0 with `healthy == true`; owner approved M4;
backup pair recorded; no concurrent release/GC/backup/VACUUM; know the `.env`
location (repo root `.env`, gitignored; never commit it); running container
image ID equals the current `aitelier:latest` image ID (checked before
force-recreate below; if different, stop and confirm with the owner first).

Why recreate, not just restart: `.env.example` and `core/dotenv_boot.py` show
that compose reads `.env` when it **creates** the container (`env_file`).
Editing `.env` does not reconfigure a running container; `docker compose
restart` reuses it with the old environment. Use `docker compose up -d
--no-deps --force-recreate aitelier` so the container environment is re-read
and `AITELIER_STATE_GIT_CUSTODY` is present in the backend process. The code
reads `core.state_git_custody.enabled()` at call time from that process
environment.

Commands:

```bash
cd "$REPO"
# Stop here if the running container image differs from the current aitelier:latest image:
# force-recreate would silently switch the container to a different image.
RUNNING_IMAGE_ID=$(docker inspect --format '{{.Image}}' aitelier)
LATEST_IMAGE_ID=$(docker image inspect --format '{{.Id}}' aitelier:latest)
echo "running=$RUNNING_IMAGE_ID latest=$LATEST_IMAGE_ID"
test "$RUNNING_IMAGE_ID" = "$LATEST_IMAGE_ID"
grep -n '^AITELIER_STATE_GIT_CUSTODY=' .env || true
# Edit .env so there is exactly one line: AITELIER_STATE_GIT_CUSTODY=true
# (remove any conflicting/duplicate line). Do not commit .env.
docker compose up -d --no-deps --force-recreate aitelier
docker compose exec -T aitelier printenv AITELIER_STATE_GIT_CUSTODY
python3 -m deploy.loaded_source \
  --url "http://127.0.0.1:${AITELIER_PORT}/health" --tree "$REPO"
sqlite3 "$STATE_DB" "SELECT marker_id,active,set_by,set_reason FROM state_git_custody_migration_marker WHERE marker_id=1;"
```

Expected readback:

- `RUNNING_IMAGE_ID` equals `LATEST_IMAGE_ID`: the running container's image ID
  matches `docker image inspect aitelier:latest`. Re-read and record the full
  current IDs on switch day (at runbook authoring time both resolved to
  `sha256:b50720a8...`; do not hardcode that stale full ID). The equality
  `test` exits 0. **If they differ, stop before editing `.env` or running
  `--force-recreate` and confirm with the owner first**, because
  `docker compose up -d --no-deps --force-recreate aitelier` would silently
  switch the running container to a different `aitelier:latest` image; record
  the owner's decision before proceeding.
- `.env` contains exactly one `AITELIER_STATE_GIT_CUSTODY=true` line (accepted
  truthy values are `1`, `true`, `yes`, `on`; use `true`).
- `docker compose up -d --no-deps --force-recreate aitelier` exits 0; service
  running; `/health` HTTP 200 with `status == "ok"`.
- `docker compose exec -T aitelier printenv AITELIER_STATE_GIT_CUSTODY` exits
  0 and prints exactly `true`. Empty/non-zero means the container was not
  recreated with the new environment: stop and fix before any new delivery.
- `python3 -m deploy.loaded_source ...` exits **0**; `/health`
  `source_identity.vcs.commit == SWITCH_SHA`, `vcs.dirty == false`, and
  `process.started_at` is newer than Step 7 (uptime resets); backend restart
  did not load an older/newer unplanned tree.
- Marker still active: SQL returns `active=1` with the original actor/reason;
  `python3 tools/release_bundle_store.py "$STATE_DB" --dry-run` still reports
  `paused_by_migration == true`. If the marker became inactive, stop —
  restarts never clear it; investigate before proceeding.

Rollback and boundary:

- Rollback = disable the flag in `.env` (remove the line or set
  `AITELIER_STATE_GIT_CUSTODY=0`/unset; ensure exactly one non-truthy/absent
  state), then recreate the backend again:
  `docker compose up -d --no-deps --force-recreate aitelier`, verify
  `printenv` is empty/non-truthy and `deploy.loaded_source` exits 0. The old
  writer path resumes writing the old store; old store bytes are unchanged;
  old reads remain available. New code with flag off still reads both stores
  (platform present rows remain authoritative for existing commits); old
  binary cannot read newly created `state-git:` rows until zero new rows exist
  or a separately approved reverse-export copies them back (design §6 M4).
- Do not clear the marker implicitly on rollback; clear only via Step 11 under
  the owner-authorized abort rule. New platform rows/repos created while the
  flag was on remain in place (no deletion authorized); a later retry can
  resume with catch-up, or restore the DB+repo pair if rolling back fully.

## Step 9 — M4 catch-up export (`--apply --catch-up`)

**Owner/executor**: Operator, owner-approved M4 window.
**Preconditions**: Step 8 flag on and backend running; marker active; Step 7
verify healthy; sufficient disk margin; deliveries during the window may have
added old-store rows between M2 and the switch — this pass exports those and
re-verifies existing platform rows.

Commands:

```bash
cd "$REPO"
AITELIER_STATE_GIT_CUSTODY=true python3 tools/migrate_platform_custody.py "$STATE_DB" --apply --catch-up
```

Expected readback (JSON stdout; exit 0 only when `status == "ok"`):

- Exit **0**; `mode == "export"`, `catch_up == true`, `status == "ok"`,
  `apply == true`, `flag_enabled == true`, `failures == []`, `stopped == null`,
  `limit_reached == false`, `cleanup_pending == false`, `watermark` and
  `finished_at` present.
- `exported` counts targets created/changed since M2 (may legitimately be `0`
  if no new old-store rows exist); `already_migrated` re-verifies and counts
  previously present platform rows; `recovered` is crash recovery (inspect if
  >0); `skipped_released` recorded; every `targets[].status` is allowed (no
  `failed`/`stopped_disk_floor`); `counts_after.present_custody_rows` covers
  prior present rows plus newly exported targets; `counts_after.migration_done_rows`
  is consistent; `stale_quarantine_removed` / `per_project` recorded.
- This pass re-verifies every existing present custody row through
  `_verify_existing_custody_row` (ref/commit/tree/closure digest) and exports
  missing targets; old artifact/store rows and both release ledgers remain
  untouched (re-check old-store SQL baseline). If exit non-zero or any
  failure, stop: do not clear marker, do not start soak/acceptance; fix and
  rerun (idempotent) or rollback via Step 8.
- `--catch-up` without `--apply` only marks the dry-run summary
  (`catch_up_requested: true`), not an export; `--catch-up` cannot combine
  with `--verify`.

Rollback and boundary:

- Same as Step 8: disable flag + recreate backend; old store untouched; new
  rows/repos remain dormant/resumable; explicit marker clear only on abort/M5;
  no deletion/GC/VACUUM. Old binary remains unable to read new `state-git:`
  rows until zero new rows or reverse-export approval.

## Step 10 — Final post-catch-up verification (`--verify`)

**Owner/executor**: Verifier/operator.
**Preconditions**: Step 9 exit 0; backend flag on; marker active.

Commands:

```bash
cd "$REPO"
AITELIER_STATE_GIT_CUSTODY=true python3 tools/migrate_platform_custody.py "$STATE_DB" --verify
```

Expected readback:

- Exit **0**; `mode == "verify"`, `status == "ok"`, `healthy == true`,
  `failures == []`, `flag_enabled == true`, `watermark` and `finished_at`
  present.
- `counts.present_custody_rows == counts.platform_verified`; `counts` match
  the post-catch-up counts and Step 5 inventory plus newly created rows;
  `counts.old_verified` verifies all unreleased old-store rows; `counts.unowned`
  equals `unowned` length; `counts.c1_release_overridden` recorded.
- Every present row in both stores (old and new platform rows) is verified by
  materialization into a fresh destination with closure digest comparison; the
  verify report proves each present platform row has repo/ref/commit/tree/
  closure; failures name affected project/commit and exit non-zero. Any
  failure stops acceptance; do not clear the marker.

Rollback and boundary:

- Read-only; on failure, apply Step 8/9 rollback or owner abort path. Do not
  clear the marker as part of a failed/partial acceptance.

## Step 11 — Clear migration marker (conditional gate: abort or M5 only)

**Owner/executor**: Owner only (owner-authorized abort or after M5 old-store
retirement/offline compaction completes under separate owner approval).
**Preconditions**: one of:
1. Owner has explicitly authorized an **abort** of the migration/switch; or
2. M5 old-store deletion and offline compaction completed under its separate
   owner approval (outside the scope of this switch-day runbook).

On a normal switch-day stop after Step 10 with the old store still retained,
**do not clear the marker**: leave it active (`active=1`) and record that clear
is deferred to M5/abort. The marker is never cleared implicitly by a restart,
a release attempt or a successful verify.

Commands (only when the gate above is satisfied):

```bash
cd "$REPO"
python3 tools/release_bundle_store.py "$STATE_DB" --clear-migration-marker --actor "$OPERATOR"
sqlite3 "$STATE_DB" "SELECT marker_id,active,set_at,set_by,set_reason,cleared_at,cleared_by FROM state_git_custody_migration_marker WHERE marker_id=1;"
python3 tools/release_bundle_store.py "$STATE_DB" --dry-run
```

Expected readback:

- Clear command exits 0; JSON `action == "clear"`, `changed == true` on the
  first clear (`changed == false`, marker unchanged if already cleared or no
  row; `marker == null` if no row exists), `marker.active == false`,
  `marker.cleared_at` and `marker.cleared_by == "$OPERATOR"` populated, and the
  original `set_at`/`set_by`/`set_reason` preserved. `--clear-migration-marker`
  requires non-empty `--actor` (<=200 chars); no feature flag needed.
- SQL shows one row with `active=0`, cleared fields set; release projection
  no longer paused (`paused_by_migration == false`, `migration_marker.active ==
  false`). The projection may now select rows under the existing old-store rule
  (including the C1 present-custody skip); do **not** run `--apply` unless
  separately authorized.
- Missing table error (`no state_git_custody_migration_marker table ...`)
  means go back to Step 2; stop and fix.

Rollback and boundary:

- If release must be paused again after an owner decision, re-set the marker
  explicitly:
  `python3 tools/release_bundle_store.py "$STATE_DB" --set-migration-marker --actor "$OPERATOR" --reason "re-pause ..."`
  (records new set fields and clears cleared fields; idempotent while active).
- Clearing the marker does **not** delete old data, run `VACUUM`, enable
  new-store release/GC, or change any custody row; it only resumes old-store
  release selection.

## 3. Backup, restore and restart requirements

### Backup pair (design §7)

- A backup of the State DB alone is incomplete once new custody rows exist;
  the complete pair is **(SQLite State DB, every per-project platform Git
  repository under `$CUSTODY_ROOT`)**. Before M2 the DB snapshot is
  self-contained for old rows; after M2/Step 8/Step 9 any backup used as a
  restore point must include both DB and all per-project repos.
- Acquisition order and gate: (1) acquire the maintenance/backup gate that
  pauses **release and GC** (not intake/materialization/backend); (2) take a
  consistent SQLite backup with `sqlite3.Connection.backup` (WAL-safe; never
  raw-copy a live DB with a non-empty WAL); (3) snapshot every per-project
  platform repo (`git bundle create --all` or mirror clone) plus refs and
  manifest sha256; (4) resume release/GC; record DB snapshot time, per-repo
  snapshot times, refs and digests in the manifest.
- `tools/backup_platform_custody.py` (backed by
  `core/state_git_custody_backup.py`) implements this contract and is merged
  and reviewed; its `--help` is the authority for flags and modes. Save the
  `--help` output with the switch record. Do not fabricate flags or substitute
  a DB-only backup.
- **Never hand-copy or rsync the custody root as a backup.** Every per-project
  repository records `core.hooksPath` as an exact absolute path inside
  `$CUSTODY_ROOT`; a copied repository tree at another path fails closed as
  invalid (`core.hooksPath` is not exact), and fsck, repack, materialization
  and repair all refuse it. Backups must snapshot repositories with
  `tools/backup_platform_custody.py` (git bundle snapshots + manifest), and
  restores must re-create repositories at the destination through the tool
  (which re-initializes each repository and fetches its bundle); do not copy
  live repository directories to another path.

### Restore procedure and verification (design §7 and §9)

1. Freeze writers and openers: pause/stop release and GC, stop the backend
   (`cd "$REPO" && docker compose stop aitelier`) and ensure no migration tool,
   DB opener or maintenance task is running. Do not raw-replace the live DB
   under a running backend.
2. Preserve the current DB (`$STATE_DB` and any `-wal`/`-shm`) and custody root
   aside; restore the pair to fresh paths with the merged tool (it verifies
   the manifest and snapshot digests before writing, re-initializes each
   project repository at the destination and fetches its bundle, clears the
   backup's own active maintenance gate row in the restored DB, and runs
   `verify_restored_pair`):
   ```bash
   cd "$REPO"
   python3 tools/backup_platform_custody.py --restore "$BACKUP_SET" \
     --restore-db "$RESTORED_DB" \
     --restore-custody-root "$RESTORED_CUSTODY_ROOT"
   ```
   Use `--overwrite` only when intentionally replacing an existing destination
   DB file after preserving it; never raw-copy live repository directories (see
   the `core.hooksPath` warning above). Keep historical old rows self-contained
   in the DB backup.
3. Verify the restored pair:
   - Optionally re-run read-only verification:
     `python3 tools/backup_platform_custody.py --verify-restore "$BACKUP_SET" --restore-db "$RESTORED_DB" --restore-custody-root "$RESTORED_CUSTODY_ROOT"`
     → exit 0 and no failures.
   - `sqlite3 "$RESTORED_DB" "PRAGMA integrity_check; PRAGMA foreign_key_check;"`
     → `ok` and no foreign-key rows.
   - Run `AITELIER_STATE_GIT_CUSTODY=true python3 tools/migrate_platform_custody.py "$RESTORED_DB" --verify`
     (or without the flag for reporting) → exit 0, `status == "ok"`,
     `healthy == true`, `failures == []`.
   - For every present custody row, its project repo/ref exists, commit/tree
     match the row, closure is complete (missing check; full fsck on restore:
     `git -C "$RESTORED_CUSTODY_ROOT/<repo_key>.git" fsck --strict --no-reflogs`),
     and closure checksum matches the row. A missing/corrupt ref refuses that
     commit by name and never silently falls back (design §7).
4. **Restart backend after replacing the DB file in place**:
   `cd "$REPO" && docker compose up -d --no-deps aitelier` (or restart if the
   container is still running without a stop). `core/state_schema_setup.py`
   caches schema setup per database handle/file identity; content replaced in
   place under a running process does not rerun structural setup until the
   backend restarts. Then re-run the `/health` + `deploy.loaded_source` checks
   and confirm the restored state.
5. Keep the pre-migration DB file and per-project repo snapshots until
   acceptance; deleting that backup is a separate owner action.

## 4. Stop conditions and handling

| Stop condition | Detection / exact readback | Handling |
|---|---|---|
| Any command exits non-zero | Check `[exit code: N]`; inspect stderr and JSON summary; never chain with "continue if success" | Stop before the next step; fix the cause or take the owner-authorized rollback path; never force/continue |
| `--apply` validation/export failure | Exit 1, `status == "failed"` or `{"status":"error",...}`, non-empty `failures`/failed `targets` | Stop before writer switch; marker stays active; inspect failed project/commit/reason; fix and rerun identical command (idempotent) or abort; old bytes untouched |
| Disk floor crossed | Exit 2 with `status == "stopped_disk_floor"`, `stopped` naming project/commit/reason; pending checkpoint `last_error` starts `stopped_disk_floor` | Free space on the custody filesystem; rerun identical command to resume. Floor cannot be below 5,120 MiB. (Argparse usage errors also exit 2 without JSON — read stderr.) |
| Disk budget gate fails (pre-switch or Step 3) | `test "$FREE_BYTES" -ge "$NEED_BYTES"` exits non-zero (`free < need`), `unique_object_bytes` missing/non-numeric, or DB/`BACKUP_PARENT`/custody root on different filesystems without owner decision | **Stop before Step 3 (or before invoking the backup tool) and ask the owner**; do not fill the disk to the 5 GiB floor and do not choose autonomously. Owner options: (a) place backup on another filesystem; (b) skip full DB snapshot, using "M2 only writes new additive tables, old tables immutable" as rollback basis (design §7 deviation, explicit owner approval required) |
| Running container image differs from `aitelier:latest` before Step 8 recreate | `docker inspect --format '{{.Image}}' aitelier` != `docker image inspect --format '{{.Id}}' aitelier:latest` | Stop before editing `.env`/`--force-recreate` and confirm with the owner first: force-recreate would silently switch the running container to the different image; record the owner decision before proceeding |
| Verify failure / digest, tree or closure mismatch | `--verify` exit non-zero, `healthy == false`, non-empty `failures` (`old_store`, `missing_store`, `missing_custody`, `platform_custody`, `reference`, `custody_conflict`, etc.) | Stop; preserve summary naming project/commit; do not enable flag or clear marker; repair via re-export/restore pair; never silently fall back |
| Dry-run validation/digest/header failure | `--dry-run` exit 1, `status == "failed"`, non-empty `failures`/`priority`, or `disk_floor_may_stop == true` | Stop before any write; inspect listed rows/bundles; free space if projection says so; no old bytes mutated |
| Marker table missing | `--set-migration-marker`/`--clear-migration-marker` exits non-zero with `no state_git_custody_migration_marker table; start the server once ...`; SQL count `0`; `StateConflict` text `state_git_custody_migration_marker is missing` | Restart backend once / initialize `StateService` (Step 2) so State schema upgrade runs; retry. Never create/drop the table by hand |
| Feature disabled on apply | Exit 1; JSON `status=="error"` text `platform Git custody is disabled (AITELIER_STATE_GIT_CUSTODY unset or disabled)` | Prefix the tool command with `AITELIER_STATE_GIT_CUSTODY=true` for that process; keep backend flag off until Step 8 |
| Backend flag not visible | `printenv AITELIER_STATE_GIT_CUSTODY` empty/non-truthy after Step 8 | Fix `.env` to exactly one `AITELIER_STATE_GIT_CUSTODY=true`, then recreate with `docker compose up -d --no-deps --force-recreate aitelier`; plain `restart` does not re-read `.env` |
| Running source mismatch | `deploy.loaded_source` exit 1 or 2; `source_identity.vcs.commit != SWITCH_SHA`; `vcs.dirty == true`; health not 200 | Stop; fix checkout/commit/dirty tree or restart properly; do not run marker/migration against an unverified running tree |
| `cleanup_pending` / leftover quarantine | Apply summary `cleanup_pending == true` or target `cleanup_errors`; quarantine dirs remain | Inspect cleanup errors/quarantine; do not proceed to writer switch until clean or known recoverable; rerun/sweep as documented |
| Corrupt pack/object repair (exact re-delivery of a present commit) | Repair summary `kind == "repair"` / `pack_replaced`; fsck reports `ok == 0` before repair and `ok == 1` after; materialization of the corrupt commit refuses by name until repaired | Replacement holds the exclusive per-project repository lock while it installs packs and verifies closure/fsck, blocking that project's readers and materialization; other projects continue. Record total repair duration and exclusive-lock hold in the operational/switch log (rehearsal measured 187 s total for a migrated ~495 MiB HEAD repository; measure lock hold per event). Let it finish; never kill mid-replacement or hand-move packs. A failure rolls the repository back unchanged and is a stop |
| Old store changed unexpectedly | Pre-check baseline SQL row/byte counts differ after M2/M4; old release ledger changed | Stop immediately; capture SQL/summaries; rollback flag off/marker abort; never delete/VACUUM to "fix" counts |
| Unowned rows present | `unowned` array non-empty in inventory/verify | Record and leave in old store (never exported to a project repo); do not treat as a failure by itself, do not map/delete without owner instruction |
| Unexpected marker clear/release activity | `marker.active` becomes 0 without Step 11 command; release projection `paused_by_migration == false` while marker expected active | Stop; investigate concurrency/commands; restart does not clear the marker; re-set only with owner authorization and record the incident |
| Concurrent release/GC/backup | Another release/reaper/GC/backup running; gate not acquired | Stop and coordinate with other directors; never run `release_bundle_store.py --apply` or `VACUUM` on switch day |

## 5. Post-switch acceptance checklist

Complete only after Step 10 (and Step 11 only under its gate):

- [ ] `main` pushed and remote sha == `SWITCH_SHA`; checkout clean; Step 2
      and Step 8 `deploy.loaded_source` each exited 0; `/health` is HTTP 200,
      `status == "ok"`, `source_identity.vcs.commit == SWITCH_SHA`,
      `vcs.dirty == false`; backend `process.started_at` is after the Step 8
      recreation.
- [ ] `docker compose exec -T aitelier printenv AITELIER_STATE_GIT_CUSTODY`
      prints exactly `true` (flag on), and the backend was recreated (not just
      restarted) after editing `.env`.
- [ ] Marker is still active with the correct operator/reason audit fields and
      `release_bundle_store.py --dry-run` reports `paused_by_migration: true`
      — unless Step 11's gate (owner-authorized abort or M5 completion) was
      satisfied and the clear summary was recorded. Marker was never cleared
      by restart/release.
- [ ] Step 3 backup pair manifest is saved and complete (DB snapshot time,
      every per-repo snapshot time, refs, sha256 digests; release/GC paused;
      DB taken with `sqlite3.Connection.backup` before repo snapshots). The
      pair is retained; no backup was deleted. Exception only with explicit
      owner approval of option (b): the switch log records the design §7
      deviation, the additive-M2/immutable-old-tables rollback basis, and the
      Step 3 disk budget gate readback (`free`, `need`, owner decision).
- [ ] Step 8 pre-recreate image-id check matched and was recorded (running
      container image ID == current `aitelier:latest` image ID); any mismatch
      stopped and was confirmed with the owner before force-recreate.
- [ ] Step 5 dry-run, Step 6 M2 apply, Step 9 catch-up and Step 7/Step 10
      verify summaries are saved; every exit was 0; `status == "ok"`,
      `failures == []`, `healthy == true` where applicable; no failed or
      stopped targets; `cleanup_pending == false`; `limit_reached == false`.
- [ ] Final verify (`flag_enabled == true`) has `failures == []`,
      `healthy == true`, `counts.present_custody_rows == counts.platform_verified`,
      and all old unreleased present rows verified (`counts.old_verified`);
      `unowned` list recorded for manual mapping and left in old store.
- [ ] SQL readback matches baseline and verify summary:
      ```bash
      sqlite3 "$STATE_DB" "SELECT
        'old_store', count(*), coalesce(sum(length(payload)),0) FROM state_git_bundle_store
        UNION ALL SELECT 'old_releases', count(*), 0 FROM state_git_bundle_releases
        UNION ALL SELECT 'custody_present', count(*), 0 FROM state_git_custody WHERE state='present'
        UNION ALL SELECT 'custody_released', count(*), 0 FROM state_git_custody WHERE state='released'
        UNION ALL SELECT 'new_releases', count(*), 0 FROM state_git_custody_releases
        UNION ALL SELECT 'migration_failed', count(*), 0 FROM state_git_custody_migration WHERE phase='failed'
        UNION ALL SELECT 'migration_pending', count(*), 0 FROM state_git_custody_migration WHERE phase='pending'
        UNION ALL SELECT 'projects', count(*), 0 FROM state_git_projects
        UNION ALL SELECT 'marker_active', count(*), 0 FROM state_git_custody_migration_marker WHERE marker_id=1 AND active=1;"
      ```
      Expected: `old_store` row count and payload bytes equal the pre-switch
      baseline; `old_releases` equals baseline; `custody_present` equals
      `counts.present_custody_rows` (and `platform_verified`);
      `custody_released` 0 unless already present before; `new_releases` 0
      (new-store release disabled under S6); `migration_failed` 0;
      `migration_pending` 0; `projects` equals the number of per-project repo
      directories under `$CUSTODY_ROOT` (`find "$CUSTODY_ROOT" -mindepth 1
      -maxdepth 1 -type d -name 'p-*.git' | wc -l`); `marker_active` 1 unless
      Step 11's gate was executed.
- [ ] Other project directors were notified of both restarts and the window;
      no concurrent release/GC/VACUUM/backup ran during the switch; switch log
      records backup set path, timestamps, operator/owner/verifier names,
      `SWITCH_SHA`, and all command summaries.
- [ ] First natural candidate delivery after the switch (observation only, not
      an extra test candidate): verify new custody row appears with
      `intake_kind` in `bootstrap`/`delta`/`migrated`/`repair`,
      and the old `state_git_bundle_store` is not extended by it; if a delivery
      fails, use Step 8 rollback (flag off + recreate) rather than silently
      retrying with an invented path.

## 6. Explicitly out of scope / boundaries

- **No old-data deletion (M5)**: do not delete `state_git_bundle_store`
  payload rows, old ledgers, old artifacts, or old custody/backup files. M5
  old-store deletion and offline compaction require separate explicit owner
  approval after soak and acceptance; they are not authorized here.
- **No `VACUUM` / offline compaction**: do not run `VACUUM`, `VACUUM INTO`,
  `PRAGMA wal_checkpoint(TRUNCATE)` compaction or DB file swaps as part of
  this switch day. The release tool's offline procedure is for a separately
  attended compaction, not this runbook.
- **No new-store 30-day release, ref deletion or GC/repack/prune**: under the
  owner's 2026-12-17 S6 ruling, first launch does not enable new-store release
  (step 4b), ref deletion, `git repack -a -d` + `git prune --expire=now`, or
  new-store GC; C2 (newest present commit retained) stays reserved for that
  later explicit approval. First-launch pack consolidation is implemented in
  `tools/maintain_platform_custody.py` (`--repack --apply`, under the exclusive
  project repository lock, `git repack -a -d` only, no ref deletion/prune,
  recording `state_git_gc_runs`); it is not performed by this runbook and must
  not be run on switch day. `state_git_custody_releases` must stay untouched/0
  here.
- **Old-store 30-day release is paused during migration**: while the marker is
  active, old-store release projection/apply selects/writes/deletes nothing
  and reports `paused_by_migration: true`. It resumes only after the marker is
  explicitly cleared at M5 or owner-authorized abort. The C1 present-custody
  skip remains in force whenever the marker is inactive/absent.
- **Marker clearing**: only explicit `tools/release_bundle_store.py
  --clear-migration-marker --actor NAME` at M5 completion or owner-authorized
  abort; never implicit on restart, release attempt, verify success or backend
  restart.
- **Backup deletion**: keep the pre-migration DB and per-project repo snapshots
  until acceptance; deleting that backup is a separate owner action.
- **No reverse-export tool**: an old binary cannot read new `state-git:` rows
  after writer switch; either ensure zero new rows exist or obtain separate
  approval for a reverse-export tool before rolling back to the old binary.
- **No feature flag in the migration tool's absence**: `--apply`/`--catch-up`
  require the flag in the tool's own environment; backend flag is enabled only
  at Step 8. Do not edit `.env` early.
- **Unrelated projects/worktrees**: do not run these commands from a worker
  worktree or modify the shared design/source tree during execution. Only this
  runbook document is the change authored here; operational commands run on
  the deployment checkout named by `REPO`.

## 7. Open alignment notes (source-verified caveats)

- **Backup tool merged**: `tools/backup_platform_custody.py` (backed by
  `core/state_git_custody_backup.py`) is merged and reviewed on `main`; its
  `--help` remains the authority for flags and modes. Step 3 uses the exact
  `--backup-dir`/`--custody-root`/`--actor`/`--reason` flags, and Section 3
  uses `--restore`/`--verify-restore` with
  `--restore-db`/`--restore-custody-root`. Save the `--help` output with the
  switch record; if flags ever differ, stop and update the runbook before
  proceeding. The maintenance/backup gate pauses release and GC (not intake or
  materialization) and is held through the SQLite snapshot and its
  `PRAGMA integrity_check` on the ~134 GB snapshot copy, so allow time and
  record the actual duration. Never hand-copy or rsync the custody root: exact
  `core.hooksPath` validation makes copied repositories invalid.
- **62-commit priority list**: `tools/migrate_platform_custody.py --dry-run`
  reports `priority_source = "validation_failures (the external 62-commit list
  is not fabricated)"`; its `priority` array is validation failures, not the
  external 62-commit list from design §6. If the owner/verifier requires
  individual verification of those 62 commits, maintain that external list
  separately and check their rows in `items`/`targets`; do not assume the tool
  prints them as `priority`.
- **Present-row counts and timing are measured**: 1,389/1,390 present and
  4,143 total were point-in-time 2026-12-17 observations; the dry-run
  `watermark` and `counts` are the authority on switch day. The 1–2 h M2
  export / ~1 h two-verify estimate comes from the fixed-tool `479d644a09`
  v3 copy rehearsal (102/102 exported in 298 s, verify 179 s; see Section 0);
  re-measure from the actual dry-run projection and M2 elapsed time.
- **Reader path detail**: with the new code deployed at Step 2, readers resolve
  a present same-project `state_git_custody` row first and old store second
  (`core/state_git_custody_reads.py`); this is not flag-gated, while the
  writer switch (`core/state_external.py` -> `state_git_custody_writer.py`) is
  gated by `AITELIER_STATE_GIT_CUSTODY`. Rollback guidance above states both
  facts so an operator does not expect flag off alone to hide M2/M4 platform
  rows from new-code readers.
- **`--free-floor-mib` default and argparse exit 2**: the migration floor
  defaults to 5,120 MiB and values below 5,120 are a parser error. The tool's
  documented exit 2 is `stopped_disk_floor` with JSON summary; Python argparse
  also uses exit 2 for usage errors without JSON. Always inspect stderr/JSON.
