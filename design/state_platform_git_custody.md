# Platform Git custody for delivered candidates (design only)

Status: design proposal, source baseline `37bd93e5b11ecc1da36bd649c14de6da586dffa7`
(main). This document changes no code and authorizes no migration, deletion, GC or
offline compaction. Implementation starts only after reviewer GO; migration,
deletion and compaction each need separate owner approval.

## 1. Decision and scope

Replace the per-row SQLite payload store (`state_git_bundle_store`, raw keyframes
plus zstd-prefix deltas) with one private **platform Git repository** owned by the
State service. State keeps only identity, checksum and custody state in SQLite.
Deliveries after a project's first retained candidate are Git **thin deltas against
an existing commit of the same project**, with a size bound on the delivered delta
only.

The owner-approved direction has four properties this design must preserve:

- Git's own object dedup: unchanged trees/blobs are written once and reused by
  every later commit, independent of project source repositories.
- Protected refs: every present delivery is reachable from an explicit ref that
  ordinary `gc`, cleanup tools and retention jobs cannot delete.
- The platform repository is independent of every project source repository; it
  is never cloned into, pushed to, or named by a project remote.
- The producer sends only the delta; State reconstructs and verifies the exact
  candidate closure in the platform repository.

Out of scope and unchanged: `artifact_ref` remains the 40-hex commit SHA;
`state_git_artifacts` rows remain immutable; historical release rows and evidence
remain valid; the 30-day acceptance-receipt retention rule (owner ruling
2026-12-09) remains the release rule.

Two inherited constraints this design must account for:

- **Must-fix write lock (issue `iss-a1992687d3874b1e`)**: today a large candidate
  holds the shared State write lock 12–16 s while its payload is committed; that
  issue is not fixed by the interim cap and is a must-fix requirement of this
  design. Moving all payload work (read, normalization, Git fetch/verification)
  outside the SQLite write transaction (section 3.2) and keeping the remaining
  write transaction to small rows is the mechanism; acceptance 8.1 measures the
  lock hold below the 10 s writer budget.
- **Interim 640 MiB cap trigger (issue `iss-c6bfa98bfc2a48bc`)**: main
  `5b34e550b7` temporarily raises `MAX_BUNDLE_BYTES` to 640 MiB before this design
  lands. Until platform Git custody is live, if any candidate bundle exceeds
  560 MiB or backend cgroup `memory.events` `max`/`oom` starts increasing above its
  0/0 baseline during candidate intake, the approved response is to serialize
  candidate normalization (not to lower the cap and not to add serialization to
  this design). This trigger belongs to the interim cap, not to the platform Git
  storage itself.

Measured state on 2026-12-17 (read-only queries on the live State DB): 4,143
`state_git_artifacts` rows (2,924 typed `state-db:` refs, 1,219 legacy absolute-path
refs), 2,754 release rows, every inline `bundle_bytes` length 0, 16 projects with
external `git-sha1` attempts, database file 133,067,546,624 B, `/home` free
109.7 GiB. The task brief identifies 62 commits whose only copy is in the State DB;
they are the first export batch and must be verified before any old row is deleted.

## 2. Storage and identity model

### 2.1 Platform repository

Path: a private directory beside the State DB, default
`~/.AItelier/state-git-custody.git` (bare), configurable only by an owner-controlled
setting; mode 0700 for the directory and the repository. It has no remotes, no
alternates, no shallow file, no grafts, no hooks (`core.hooksPath` points at an empty
directory), `gc.auto=0`, `receive.autogc=false`, and `core.logAllRefUpdates=false`.
It is never served over network or filesystem to any other process except the State
backend and the owner-run migration/release/maintenance tools (same host path under
the existing bind mount).

Refs, all under an `aitelier`-only namespace:

- `refs/aitelier/custody/<project-ref>/<commit_sha>` — one protected ref per
  (project, present commit). `<project-ref>` is the validated safe project id (or a
  deterministic encoding if a project id is not ref-safe; the DB row stores the
  exact ref name). A commit shared by two projects has one ref in each project;
  Git stores its objects once.
- `refs/aitelier/staging/<intake_id>` — transient target of one intake fetch, deleted
  after verification/move.
- `refs/aitelier/pins/<pin_id>/<base_commit_sha>` — transient base-object pin held by
  one intake (delta base) until that intake ends.
- `refs/aitelier/unassigned/<commit_sha>` — migration only, for a historical
  artifact row that has no project reference at all (see 5.2); never materializable.

Git cannot prune an object reachable from a ref, so protected custody refs are the
custody guarantee for `gc`, `prune`, reflog expiry and cleanup scripts. There is no
reliance on reflogs, packed-refs, mtimes or inode links. Release and maintenance are
the only code that deletes refs (section 6). File permissions keep the object store
private; no public read or HTTP route exposes the repository.

### 2.2 SQLite tables

Existing `state_git_artifacts` stays the one artifact-identity table:
`commit_sha`, `tree_sha`, `bundle_sha256`, `retained_ref`, empty `bundle_bytes`,
`created_at`, insert-once triggers untouched. New custody rows add:

- New typed `retained_ref` prefix: `state-git:commit:sha256:<bundle_sha256>`.
  `git_custody` classifies `state-git:` as reserved: a malformed value fails closed
  and is never reclassified as legacy; a valid value returns a new custody label
  `platform_git_repo` and embedded digest `bundle_sha256`. Old `state-db:` and
  absolute-path values keep their existing classification and labels.
- New private table `state_git_custody`: `commit_sha` (PK), `tree_sha`,
  `bundle_sha256` (UNIQUE), `intake_kind` (`bootstrap`/`delta`/`migrated`),
  `base_commit_sha` (nullable, must be a present same-project commit for a delta),
  `state` (`present`/`released`), `created_at`, `released_at` (nullable).
- New private table `state_git_custody_projects(project_id, commit_sha, ref_name,
  PRIMARY KEY(project_id, commit_sha))`. Only projects listed here may use the
  commit as a base or materialize it. Migration inserts every project that
  references the commit (attempt, evidence/receipt/history link); the unassigned
  case gets only the `unassigned` ref.
- New private table `state_git_custody_pins(pin_id PK, project_id, base_commit_sha,
  ref_name, staging_ref, created_at, expires_at)`. An intake inserts its pin row in
  a short transaction before any Git command; release planning excludes pinned
  commits and GC refuses while any pin/staging ref exists.
- New append-only ledger `state_git_custody_releases(bundle_sha256 PK, commit_sha,
  tree_sha, released_at, actor, rule, refs_deleted_at, object_count, object_bytes)`
  with no-update/no-delete triggers, mirroring the old ledger's shape. Old
  `state_git_bundle_releases` is never modified. `bundle_release(conn, digest)` reads
  both ledgers (a digest lives in at most one because insert-once preserves an
  existing old row); public projection exposes only `bundle_sha256`, `commit_sha`,
  `released_at`, `rule`, while `actor`, accounting and the new custody/pin tables
  are private and refused on untrusted connections.
- New private progress table `state_git_custody_migration(commit_sha PK, phase,
  attempts, last_error, updated_at)` for resumable export (section 5).

`state_git_artifacts_no_update` stays: migration never rewrites an artifact row.
For a migrated commit the historical `retained_ref`/`bundle_sha256` columns stay as
recorded; `state_git_custody` overrides the custody location/label. `get_attempt`
answers `custody: platform_git_repo` (or `released` from either ledger) with
`legacy_cas_path: null`, and the new typed `retained_ref` for new rows.

### 2.3 Meaning of `bundle_sha256`

For old rows, `bundle_sha256` remains the SHA-256 of the normalized candidate-only
v2 bundle bytes as recorded; it is never recomputed or rewritten. For new rows it
keeps the same meaning: the SHA-256 of the canonical candidate-only v2 bundle State
derives for that commit's exact closure with the existing pinned `pack-objects`
parameters (`--revs --no-reuse-delta --no-reuse-object --threads=1 --window=10
--depth=50 --compression=6 --delta-base-offset`, candidate ref header; deterministic
for one Git version, cross-version identity not promised). It is streamed to
SHA-256 at intake, not retained in SQLite; it is a custody checksum key (and the
release-ledger key), never the producer file digest (which stays in the report).
Materialization authenticates Git commit/tree object identity and exact closure;
the checksum is re-derivable by the verification/migration tool with the same Git
version and must match.

## 3. Intake and delivery protocol

### 3.1 Bootstrap and delta

A project's first retained delivery (no present commit for that project in
`state_git_custody_projects`) uses the existing full `git_bundle` descriptor
(`{"path","sha256"}`, bounded regular no-follow file, cap `MAX_BUNDLE_BYTES`
640 MiB) — a delta needs a base that does not yet exist. Every later delivery of
that project must be a delta against an existing commit of the **same project**:

- Report JSON carries a delta descriptor (exact field name to be fixed in the
  implementation contract): absolute local path + SHA-256 of a standard v2 Git
  bundle whose advertised payload is exactly the candidate commit and whose header
  lists exactly one prerequisite commit, the declared `base_commit`. The pack is
  thin against base objects (generated by `git pack-objects --thin --revs` or the
  equivalent bundle form; the implementation test must witness a real producer's
  output, not a hand-built header).
- Before reading the file, State validates: path shape and SHA-256; file is bounded
  regular/nofollow with size `<= MAX_DELTA_BUNDLE_BYTES` (proposed 128 MiB, value
  to be frozen after measuring real candidate deltas; this is a delta-file bound
  only); `base_commit` is a present `state_git_custody` commit with a
  `state_git_custody_projects` row for this project and not released. Unknown,
  foreign-project, released and malformed base ids all return the same refusal
  text and take the same path (no existence oracle).
- The bundle header is parsed and must list exactly one head (the candidate
  commit, matching the reported artifact) and exactly one prerequisite (the
  declared base). Extra refs/prerequisites, shallow/graft/alternates markers, or a
  bundle carrying objects already reachable from the base are refused before any
  ref move. The reconstructed snapshot has no size cap in SQLite or Python memory
  (owner direction: cap on the delivered delta only); verification streams through
  Git commands with the existing fixed timeouts, and a disk-free preflight checks
  the platform filesystem has room for the delta plus a configured free-space
  floor before fetching.

### 3.2 Ordered intake (crash-safe, lock-short)

1. **Short DB transaction (intake admission)**: insert the pin row(s) and an intake
   marker row (in `state_git_custody_pins` or a companion `state_git_intake` row
   keyed by `intake_id` with project, commit, base, state=`fetching`). This is a
   small row write; no payload work. If a pin cannot be inserted because the base
   row is already released, refuse before touching Git. A concurrent release
   either sees the pin and skips the commit, or committed first and this step
   refuses.
2. **Git work outside the SQLite write lock**, serialized by an exclusive
   `fcntl.flock` on `<custody-dir>/custody.lock` for each short git ref operation,
   not for the whole read:
   - Create the base pin ref(s) if not already present (so GC cannot prune them).
   - Parse/validate the bundle header, then `git fetch --no-tags --no-recurse-submodules
     --no-auto-gc` from the local bundle into `refs/aitelier/staging/<intake_id>`
     (a temporary quarantine ref in the platform repo; thin-pack completion uses
     existing base objects). For a bootstrap, fetch the full bundle the same way.
   - Verify in the platform repo: `git rev-parse FETCH_HEAD^{commit}` equals the
     reported commit; `git rev-parse commit^{tree}` gives `tree_sha`; `git fsck
     --strict --no-reflogs <commit>`; `git rev-list --objects <commit>` closure
     contains only allowed object types (commit/tree/blob; gitlinks stay entries,
     submodule data is never fetched); no object from the delivered pack is
     already in the base closure (thin-delta rule); `rev-list` matches the
     normalized closure. Compute `bundle_sha256` from the canonical candidate-only
     pack stream and compare `tree_sha` with the verified value.
   - Atomically (single `git update-ref --stdin` transaction under the repo lock)
     create `refs/aitelier/custody/<project-ref>/<commit>` with old value
     `0000...` (or accept an existing ref only if it already points at the exact
     same commit), and delete the staging ref. Git pack/ref writes are made
     durable (`core.fsync=committed`, fsync of pack/ref files or Git's own
     lockfile+rename) before the DB transaction.
3. **Final DB transaction**: re-check the observation preconditions (same checks
   as today's `report_external_attempt`), insert-once `state_git_artifacts` row
   (empty `bundle_bytes`, new typed `retained_ref`) and `state_git_custody` +
   project row if absent; if the commit already exists, verify exact tree and
   `bundle_sha256` (conflict refuses and rolls back), add the project mapping if
   missing, and do **not** rewrite the existing row; insert the external observation
   and event; mark the intake row `done`/delete pins. Commit. All payload work was
   outside this lock, so its hold is a few small row writes; this is the must-fix
   for `iss-a1992687d3874b1e` (acceptance measures it below the 10 s writer budget;
   contrast today's 16 s raw keyframe lock hold).
4. **Cleanup/recovery**: after commit, delete pin refs and pin rows in a short tx.
   Crash points:
   - crash after Git fetch/staging ref, before final ref or before DB commit: no
     custody DB row; the intake/pin rows remain (`fetching`), staging/final refs are
     unreferenced by any reader; startup or the next maintenance pass (under the
     repo lock) marks stale intake rows failed after the bounded Git timeout, deletes
     their staging/final refs and pins, and lets GC collect the unreachable objects.
     No reader can see them because materialization requires a present custody row.
   - crash after final ref, before DB commit: same as above; final ref exists but
     has no custody row and no matching active intake process; recovery removes it.
   - crash after DB commit, before pin cleanup: the custody row and ref both exist;
     recovery sees the intake marker with a matching present custody row and clears
     only the pin/staging rows/refs; data stays readable.
   - failed observation/version race after Git work: the final DB transaction rolls
     back, leaving refs as in the second case; recovery removes them.

Concurrency: Git fetch/ref operations are idempotent by object OID and
serialized by the repo lock; two intakes of one commit converge on one ref and one
insert-once DB row. A second project delivering the same commit adds its own ref
and project row only after verifying the existing row's tree/checksum. State write
locks are never held across Git, hashing or normalization.

## 4. Per-project isolation

Isolation is enforced in State, not by Git permissions (State is the only principal
that reads the repository):

- Base resolution and materialization require a `state_git_custody_projects` row
  for the requesting project. A producer cannot name another project's commit to
  use as a delta base: lookup is scoped by `project_id`, and unknown, foreign,
  released and malformed ids produce one uniform refusal with no Git command, ref
  change or timing branch that distinguishes "exists elsewhere" from "absent".
  Acceptance must include a cross-project probe that compares refusal text,
  side effects and a non-existence control.
- Bundle header prerequisites are checked against the resolved authorized base;
  extra prerequisites are refused before `bundle verify`/fetch. A thin delta can
  only reference objects reachable from a same-project base. Identical objects
  deduplicated across projects are content-identical bytes already delivered by
  each project; no other project's commit/tree/ref is transferred or named.
- Materialization imports only the exact candidate commit's closure into a fresh
  temporary candidate-only bundle/repo, validates commit/tree and exact closure in
  an empty repo, and only then imports `refs/aitelier/artifacts/<commit>` into the
  project destination using the existing destination contract. It never mirrors
  the platform repo or fetches all refs, so another project's refs/history are not
  visible. A project cannot materialize a commit it has no project row for (legacy
  rows keep today's behavior for backward compatibility; new custody rows enforce
  the project row).
- Privacy: `state_git_custody`, `state_git_custody_projects`,
  `state_git_custody_pins` and `state_git_custody_migration` are private tables
  (untrusted connections are refused); the public projection keeps exactly the
  existing artifact columns and public release columns (`bundle_sha256`,
  `commit_sha`, `released_at`, `rule`), filtered to opened projects. New private
  tables need a strict canary planting plan and its read-boundary consumer
  (`tests/unit/test_every_private_table_reader_is_judged_at_the_read.py` pattern)
  before implementation is accepted.

## 5. Readers, compatibility and release

### 5.1 Reader inventory (all changed in the implementation delivery)

1. `core/state_external.py:196-276` `report_external_attempt`: candidate intake —
   replace `retain_candidate`/`plan_candidate`/`store_candidate` on the new path
   with the section-3 protocol; old path stays only for rows/flag fallback during
   rollout.
2. `core/state_service.py:679-697` `_materialize_external_base` (called from
   `start_external_attempt` 594/618, `request_attempt_base` 710, SkillFlow
   `start_attempt` 835-843; exact-base dispatch and review bases): pass
   `project_id`; materialization resolves legacy store/DB rows or new platform
   custody, authorizes the project row, verifies ref/commit/tree/closure in Git,
   preserves released/missing refusals and refuses foreign/unassigned commits
   uniformly.
3. `core/state_service.py:1354-1374` `get_attempt.git_artifact`: `bundle_release`
   and `custody_metadata` read old + new ledgers/custody; new typed ref and
   `platform_git_repo` label; metadata only (no Git/bytes read); trusted vs public
   actor disclosure unchanged.
4. `core/state_attempts.py:188` `retained_producer` and review-input composition
   (`core/state_service.py:561`, `core/review_input_bundle.py`): reference
   integrity only, no bundle bytes; artifact identity remains commit SHA. A review
   attempt that names a base goes through reader 2.
5. `core/state_privacy.py:340-385`: add private-table entries for the new tables;
   keep artifact/release public projections column-for-column; new release ledger
   projection returns only the four public columns; artifact release lookup checks
   both ledgers in one function.
6. Release and maintenance: `core/state_git_artifacts.py` `release_plan`/
   `release_bundles`, `tools/release_bundle_store.py`,
   `deploy/aitelier-retention-reaper.service`. Add the new custody release rule
   (`no-live-consumer@3/retention=30d`, same five live-consumer classes evaluated
   against the new tables) that appends the new ledger row and marks custody
   released; ref deletion and object GC are separate steps under the repo lock.
   During migration the reaper skips old-store release while the migration marker
   is set. Old rule/tool remain for old rows until old store is empty.
7. Legacy tooling: `tools/migrate_bundle_store.py` stays for historical inline
   rows and verification; `state_git_bundle_custody` view gains a union that
   reports new custody (or a new view is added while old view semantics for old
   rows stay); backup documentation/runbooks must list the new directory.

`bundle_sha256`, commit/tree identities, receipts and evidence references do not
change meaning; old release ledger rows and evidence remain readable; old artifacts
keep their old custody label and inline/path semantics.

### 5.2 30-day retention, ref deletion and GC

Release selection re-uses the exact five classes (acceptance receipt younger than
30 days, non-terminal attempt, protected unretired history link, open worktree base,
take-effect base request) plus the new pins class. In one DB write transaction the
release appends the new ledger row (`released_at`, `actor`, `rule`) and marks the
custody row `released`; readers immediately refuse with the released refusal. After
commit, under the repo lock and only when no pin/staging ref exists:
delete all project refs for the released commit. A crash between ledger commit
and ref deletion leaves a ref with no present custody row; GC/reconciliation
removes it after verifying no present row references it; readers already refuse.

GC is an explicit maintenance step, never auto-gc and never inside a delivery:
under the repo lock, mark reachable objects from every present custody ref +
pins/staging refs (and never from released refs), then prune only unreachable
objects with a prune grace age. Shared objects survive as long as any present ref
reaches them; a released commit whose blobs are still used by another commit
frees no bytes, and the ledger says so honestly (logical release has
`released_at`/`rule`; physical reclamation is recorded separately by GC with
object count/bytes, never claimed by the release row). In-flight deliveries hold
pin refs so their base objects cannot be pruned under them; release skips pinned
commits; GC refuses while any pin/staging exists. The existing 30-day unit keeps
running; its release pass calls both old and new release paths until old store is
empty.

## 6. Migration (separate owner approval)

Source of truth is the State DB, never a project repository. The 62 commits that
exist only in the State DB are exported and verified in the first batch.

- **M0 — inventory/dry-run (no writes)**: list each present artifact (4,143 rows;
  present determined by old store join/view), its projects from attempts/evidence/
  receipts/history, the 62 DB-only list, legacy vs typed ref shape, and a disk/time
  projection from a sampled export rehearsal in scratch space. Verify `load_stored_bundle`
  succeeds and digest matches for sampled rows; fail closed on any digest mismatch
  (list the row, do not export corrupt bytes).
- **M1 — additive prep (reversible)**: deploy code with new tables/repo support
  behind a disabled flag; initialize new tables and an empty private repo; old
  reads/writes unchanged. Rollback: disable flag, previous code ignores the tables
  and repo; no old bytes touched.
- **M2 — resumable export (no deletion)**: a tool walks pending rows in
  `state_git_custody_migration`, DB-only 62 first, then remaining present rows,
  checkpointing each commit. For each: read verified stored bundle bytes (no
  inline rows exist today; legacy CAS path is never consulted as custody), import
  into a temporary/staging ref of the platform repo, verify commit/tree equals the
  `state_git_artifacts` row and bundle bytes hash to `bundle_sha256`, exact closure
  and `git fsck --strict`, create each project's protected custody ref (projects
  derived from attempts/receipts; no project owner -> `unassigned`), insert new
  custody/project rows in a short transaction, mark migration row done. Re-running
  skips verified rows and re-verifies existing refs; `SIGKILL` at any point resumes
  pending rows; the old store is untouched. Pause old-store release while the
  migration marker is set. Exit criterion: every present row has verified
  protected refs/closure and platform custody row; every row previously released
  stays in the old release ledger and needs no export.
- **M3 — read switch/verification (reversible)**: readers resolve platform custody
  first, old store second; run all present rows' materialization into empty repos
  and compare commit/tree/checksum; writer remains old behind flag. Rollback: flag
  off, old path serves everything unchanged.
- **M4 — writer switch**: new deliveries use platform repo (section 3); old path
  stays readable, and config can disable the new writer without reverting code.
  Rollback boundary: new code with writer flag off can still read all rows; old
  binary cannot read new `state-git:` rows until either zero new rows exist or a
  reverse-export tool (separate approval) copies them back into the old store.
- **M5 — old-data deletion and offline compaction (separate owner approval)**:
  after M2/M4 verified and a soak; stop backend and every DB opener; record DB and
  repo manifests; append per-digest migration retirement rows (new append-only
  ledger; old release ledger untouched) for old `state_git_bundle_store` rows now
  verified in the platform repo, then delete those old payload rows with the old
  trigger adjusted in the same approved schema step (or keep rows until the
  existing release path selects them, if the owner prefers); `PRAGMA
  wal_checkpoint(TRUNCATE)`; `VACUUM INTO` a fresh file; verify `integrity_check`,
  `foreign_key_check`, migration verify, and one materialization from platform repo
  plus one released-refusal; swap DB files and restart (schema setup caches mean an
  in-place restore requires restart). Keep the pre-migration DB file and platform
  repo snapshot until acceptance; deleting that backup is a separate owner action.
  Disk/time are not guessed here: M0 and a rehearsal on a copy measure repo export
  size, compacted DB size, `VACUUM` wall time, peak space and downtime; the owner
  approves the window from those numbers. Rollback boundary: old DB file plus old
  store (until deletion) restores the old binary; after swap, the pre-migration DB
  backup restores old custody, while platform repo stays as a verified copy.

Interruptible guarantees: every phase is idempotent by commit/digest identity,
checkpoints before/after each commit's Git work, never mutates old rows until M5,
and refuses to advance past a digest/tree/closure mismatch.

## 7. Backup consistency

A backup of the State DB alone is no longer complete once new custody rows exist:
the pair is (SQLite DB, platform Git repository). Supported backup shape:

1. Quiesce custody writers: stop the backend (or hold the maintenance gate that
   blocks intake/release/GC; the simplest owner-run shape is backend stopped).
2. Take a consistent SQLite backup with `sqlite3.Connection.backup` (WAL-safe;
   never a raw copy of a live DB with a non-empty WAL).
3. Snapshot the platform repository with `git bundle create --all` or a mirror
   clone into the backup set, plus its refs/manifest sha256.
4. Resume writers and record both snapshot times and digests in the backup
   manifest.

Ordering rationale: a DB row only exists after its Git objects/ref are durable, so
snapshotting DB and repo while custody writes are quiesced guarantees every present
custody row has its ref and objects in the repo snapshot, and no release can delete
a ref between the two copies. If a backup is taken online without the gate, the
only safe order is DB snapshot first then repo copy, because DB rows imply Git
state, but a release between them can remove a ref the DB snapshot still calls
present; therefore online pair backup is not supported without the gate. Restore
verification: open the restored DB, for every present custody row verify ref
exists, commit/tree match, closure is complete (`git fsck --strict`, rev-list) and
checksum matches; a missing/corrupt ref refuses that commit by name and never
silently falls back. Historical old rows remain self-contained in the DB backup
(as today: inline bytes or old store). `core/state_schema_setup.py` requires a
backend restart after replacing a DB file in place; the restore runbook says so.
The retention reaper's delete patterns must exclude the custody directory.

## 8. Measurable acceptance (implementation must witness, not claim)

All vectors through real entry points (`report_external_attempt`, `get_attempt`,
`start_external_attempt`/`_materialize_external_base`, release tool, backup pair),
in disposable containers; no performance number is frozen before measurement.

1. **Dedup across N consecutive deliveries**: a fixture repository with a large
   unchanged blob (e.g. 64–256 MiB) and a small change per commit, N=5 deliveries
   after a bootstrap: every later delivery carries a delta ≤ cap and stores zero
   new `state_git_bundle_store` rows and zero DB payload bytes; `git rev-list
   --objects --all` / `git count-objects -v` proves the unchanged blob OID is stored
   once and each delivery's repo growth is only new objects + small metadata
   (record measured bytes; assert growth is bounded by new-content bytes + a fixed
   overhead and far below N full snapshots of the same fixture). Report delta
   bytes, repo on-disk growth, DB file growth, intake wall/CPU/peak RSS and State
   write-lock hold (must remain under the 10 s writer budget before this design is
   accepted; this is the must-fix acceptance for `iss-a1992687d3874b1e`).
2. **Fault injection**: kill/fail at (a) after fetch/staging before final ref,
   (b) after final ref before DB commit, (c) after DB commit before cleanup,
   (d) release between ledger commit and ref deletion, (e) GC while a delta
   intake pin exists, (f) GC with a shared object still used by another present
   commit. After restart: no reader-visible false custody, orphan refs/objects
   cleaned only after grace, shared objects survive, released commits refuse with
   the released message, and every surviving present row materializes to its exact
   tree.
3. **Delta contract and cap**: delta > cap refused before any Git/ref/DB write;
   full bundle on a project with a present commit refused as non-delta (after
   M4); extra prerequisites/unrelated refs/objects already in base closure refused;
   bootstrap full path still bounded and verified; thin bundle from a real
   `pack-objects --thin` producer accepted.
4. **Per-project isolation**: base from another project refused identically to a
   random 40-hex commit (text, timing class, zero ref/object/DB side effects);
   project B cannot materialize A's commit; unassigned migrated commit cannot be
   materialized by any project; anonymous/unopened project read refused; public
   projection returns no private new-table column; canary tests cover all new
   private tables.
5. **Retention/release**: 30-day rule selects only rows with no live consumer;
   pinned/in-flight/receipt-covered rows are excluded; release marks custody
   released and refuses materialization with the released message; ledger append is
   immutable and public projection hides actor; refs deleted after ledger; GC
   accounts only physically reclaimed bytes and never loses a reachable object.
6. **Migration**: re-run M2 from start is idempotent; kill and resume at each batch
   leaves no duplicate refs/rows; the 62 DB-only commits are exported first and
   verified; every migrated commit's old row/ledger bytes are unchanged; every
   present row materializes from the platform repo; old-store release paused during
   migration; M5 rehearsal on a copy reports measured disk/time and rollback swap
   works.
7. **Backup/restore**: quiesced DB backup + repo mirror restores all present rows
   and materializes one; a DB backup missing the repo snapshot refuses the
   affected commits by name; ordering rule tested; restore requires restart.

## 9. Staged rollout and reversibility

| step | change | rollback |
|---|---|---|
| 0 | this design only; reviewer GO first | none needed |
| 1 | additive schema + repo module behind flag off | previous code ignores new objects |
| 2 | M2 export to platform repo, old path authoritative, no old deletion | flag off; old store untouched; new rows/repo dormant |
| 3 | dual reads, writer still old | flag off |
| 4 | writer switch to platform repo | flag off (new code reads both); old binary needs reverse export / zero new rows |
| 5 | old-store deletion + offline compaction (separate owner approval) | pre-migration DB backup + repo snapshot |

Each step has its own acceptance measurement above before the next; migration,
deletion and offline compaction are not started under this design's GO alone.

## 10. Open decisions for reviewer/owner

- Delta cap value (`MAX_DELTA_BUNDLE_BYTES`, proposed 128 MiB; bootstrap full bundle
  keeps 640 MiB and is allowed only when the project has no present commit). Freeze
  after measuring real candidate delta sizes.
- Confirm `bundle_sha256` keeps the canonical normalized-bundle meaning for new rows
  (2.3), and that `platform_git_repo` is the new `custody` label.
- Confirm same-project-only base authorization (no cross-project base read is
  needed by existing review/input contracts).
- Confirm release/GC is an attended or daily-unit step and the backup shape
  (quiesced pair) fits the owner's operations; M0/M5 measured numbers decide the
  compaction window.
