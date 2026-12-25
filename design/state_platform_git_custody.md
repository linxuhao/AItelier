# Per-project platform Git custody for delivered candidates (design only)

Status: design proposal (revision 4, round-1/2 review findings and round-3 GO constraints C1-C3 incorporated), source
baseline `5b34e550b78cbdd1a21bb8e41bafe3df669964e3` (main after the interim 640 MiB
cap). This document changes no code and authorizes no migration, deletion, GC,
fsck enablement or offline compaction. Implementation starts only after reviewer
GO; migration, deletion and compaction each need separate owner approval.

## 1. Decision and scope

Replace the per-row SQLite payload store (`state_git_bundle_store`, raw keyframes
plus zstd-prefix deltas) with **one private bare Git repository per State
project**, owned by the State service. State keeps only identity, checksum,
custody and maintenance state in SQLite. A delivery may be a full bundle or a
thin delta against an authorized commit of the **same project**. Both descriptors
are bounded by the same file-size limit, the current 640 MiB `MAX_BUNDLE_BYTES`,
because both take the same quarantine intake path. State stores only objects the
project repository does not already have. A delta is optional and becomes
mandatory only when a full bundle is too large or the producer chooses it; if a
single change's bundle exceeds the cap, the refusal tells the producer to split
it into several commits delivered in sequence.

The owner-approved direction has four properties this design preserves:

- Git object dedup inside each project: unchanged trees/blobs are written once
  and reused by later commits of that project; project repositories never share
  objects, packs, alternates, locks or GC.
- Protected refs: every present delivery is reachable from an explicit ref that
  ordinary `gc`, cleanup tools and retention jobs cannot delete.
- Independence: every project repository is independent of every project source
  repository and of every other project repository; it is never cloned into,
  pushed to, or named by a project remote.
- Producer sends a bounded delta or full bundle; State verifies in quarantine and
  promotes only missing objects into the exact project repository.

Out of scope and unchanged: `artifact_ref` remains the 40-hex commit SHA;
`state_git_artifacts` rows remain immutable; historical release rows and evidence
remain valid; the 30-day acceptance-receipt retention rule (owner ruling
2026-12-09) remains the release rule for the old store. The owner ruled on
2026-12-17 (S6 adopted) that the new store's first launch does not delete old
versions: no new-store 30-day release, ref deletion or prune (section 5.2).

Two inherited constraints this design must account for:

- **Must-fix write lock (issue `iss-a1992687d3874b1e`)**: today a large candidate
  holds the shared State write lock 12–16 s while its payload is committed; that
  issue is not fixed by the interim cap and is a must-fix requirement of this
  design. All payload work (read, Git fetch/verification, quarantine, promotion)
  stays outside the SQLite write transaction; the remaining write transaction is
  a few small rows. Acceptance 8.1 measures the lock hold below the 10 s writer
  budget with a near-real-size candidate, not with a tiny fixture.
- **Interim 640 MiB cap trigger (issue `iss-c6bfa98bfc2a48bc`)**: main
  `5b34e550b7` temporarily raises `MAX_BUNDLE_BYTES` to 640 MiB before this design
  lands. Until per-project platform Git custody is live, if any candidate bundle
  exceeds 560 MiB or backend cgroup `memory.events` `max`/`oom` starts increasing
  above its 0/0 baseline during candidate intake, the approved response is to
  serialize candidate normalization (not to lower the cap and not to add
  serialization to this design). This trigger belongs to the interim cap, not to
  platform Git storage itself.

Measured state on 2026-12-17 (read-only queries on the live State DB; a point in
time, not a constant): `state_git_artifacts` had 4,143 rows = 1,389 present +
2,754 released (matching the 2,754 release-ledger rows); the reviewer read 1,390
present later the same day as deliveries arrived. Present rows change daily, so
migration and acceptance use **the actual present-row count read at migration
start**, not a fixed number; released artifacts need no bytes. At that baseline:
2,924 typed `state-db:` refs and 1,219 legacy absolute-path refs; every inline
`bundle_bytes` length 0; 16 projects have external `git-sha1` attempts; database
file 133,067,546,624 B; host filesystem free about 137 GiB after the interim
measurement scratch was removed. The owner task brief names 62 commits reported absent from
one checked project repository; the round-1 review did not prove no other copy
exists anywhere, so they are the first-priority export batch and every one is
verified before its old row is deleted.

## 2. Storage and identity model

### 2.1 Per-project platform repositories

Root: a private directory beside the State DB, default
`~/.AItelier/state-git-custody/`, mode 0700. Inside it, one bare repository per
State project: `<repo_key>.git`, where `repo_key` is a collision-free safe encoding
of the exact State `project_id` (or a sha256-derived key); the mapping lives in the
private `state_git_projects` table and paths are never built from untrusted text.
Each repository has mode 0700 and:

- no remotes, no `objects/info/alternates` pointing at another project repository,
  no shared object store or hardlinked packs across projects (the only alternates
  use is a short-lived quarantine directory reading **its own project's**
  repository read-only, section 3.2);
- no shallow file, no grafts, no hooks (`core.hooksPath` points at an empty
  directory), `gc.auto=0`, `receive.autogc=false`, `core.logAllRefUpdates=false`,
  `transfer.fsckObjects=true`, `fetch.fsckObjects=true`,
  `pack.threads=1`, `core.fsync=all` (`committed` covers objects but not refs; a
  power loss must not leave a committed DB row without its ref);
- never served over network or filesystem to any process except the State backend
  and the owner-run migration/release/maintenance/backup tools (same host path
  under the existing bind mount).

Refs, per project repository:

- `refs/aitelier/custody/<commit_sha>` — one protected ref per present (project,
  commit). A commit delivered by two projects has one ref in each project's
  repository; each repository stores its own copy of the commit's objects.
- `refs/aitelier/pins/<pin_id>/<base_commit_sha>` — transient base-object pin held
  by one intake (delta base or full-bundle promotion base) until that intake ends.

Quarantine and staging refs live in separate temporary quarantine repositories
(section 3.2), never in a project repository. Migration never creates a shared
"unassigned" repository: an artifact with no owning State project stays in the old
store until mapped (section 6).

Git cannot prune an object reachable from a ref, so protected custody refs are the
custody guarantee for `gc`, `prune`, reflog expiry and cleanup scripts. There is no
reliance on reflogs, packed-refs, mtimes or inode links. Release and maintenance are
the only code that deletes refs. File permissions keep every object store private;
no public read or HTTP route exposes a repository.

### 2.2 SQLite tables

Existing `state_git_artifacts` stays the one global artifact-identity table:
`commit_sha`, `tree_sha`, `bundle_sha256`, `retained_ref`, empty `bundle_bytes`,
`created_at`, insert-once triggers untouched. New custody and maintenance rows
add:

- New typed `retained_ref` prefix for new rows: `state-git:closure:sha256:<digest>`
  (closure digest, section 2.3). `git_custody` classifies `state-git:` as reserved:
  a malformed value fails closed and is never reclassified as legacy; a valid
  `state-git:closure:` value returns custody label `platform_git_repo`. Old
  `state-db:git-bundle:sha256:` and absolute-path values keep their existing
  classification and labels.
- Private `state_git_projects(project_id PK, repo_key UNIQUE, created_at)`: the
  State project id to repository-directory mapping. Authorization always uses the
  State `project_id` carried by `state_attempts`/custody rows; `run_isolation` run
  identifiers (run-level ids such as `sg-…`/`coop-…`) are never compared with or
  substituted for this value.
- Private `state_git_custody(project_id, commit_sha, tree_sha, bundle_sha256,
  closure_sha256, intake_kind, base_commit_sha, ref_name, state, created_at,
  released_at, PRIMARY KEY(project_id, commit_sha))`. `intake_kind` is
  `bootstrap`/`delta`/`migrated`/`repair`; `base_commit_sha` is nullable and, for a
  delta, must be a present same-project commit; `state` is `present`/`released`.
  Only a project with a present custody row for the commit may use its platform
  repository copy as a base or materialize it from that platform repository; a
  commit with no same-project custody row falls back to bound source-repository
  rev-parse validation like a no-custody project (section 4). `closure_sha256` is
  always the canonical closure digest (2.3);
  for a migrated old row `bundle_sha256` remains the historical recorded value and
  `closure_sha256` is computed once during export. When a pre-custody
  `state_git_artifacts` row already exists for a newly promoted commit, the
  `state_git_custody` row preserves that artifact's historical `bundle_sha256` in
  its own `bundle_sha256` column while storing the computed closure digest in
  `closure_sha256`; the artifact row itself stays unchanged.
- Private `state_git_custody_intake(intake_id PK, project_id, commit_sha,
  base_commit_sha, kind, state, quarantine_path, created_at, updated_at)`.
  `state` is `fetching`/`verified`/`promoting`/`committed`/`abandoned`. Liveness
  is a kernel `flock` on the intake's own lock file inside its quarantine
  directory (`quarantine/<intake_id>/intake.lock`), held exclusively by the
  intake process from before its row is inserted until cleanup. The kernel
  releases it on process exit; any other process that can acquire it
  (non-blocking) knows the intake is dead. This works across containers/PID
  namespaces and host maintenance tasks because it is the same host kernel and
  filesystem. No pid, starttime, boot id or `expires_at` is used for liveness.
- Private `state_git_custody_pins(pin_id PK, project_id, base_commit_sha, ref_name,
  intake_id, created_at)`. Release planning excludes pinned commits; pins are also
  refs in the project repository so GC marks their closure.
- Private `state_git_custody_migration(project_id, commit_sha, phase, attempts,
  last_error, updated_at, PRIMARY KEY(project_id, commit_sha))` for resumable export.
- Private single-row `state_git_custody_migration_marker(marker_id INTEGER PRIMARY
  KEY CHECK(marker_id = 1), active INTEGER NOT NULL CHECK(active IN (0,1)), set_at
  TEXT NOT NULL, set_by TEXT NOT NULL, set_reason TEXT NOT NULL, cleared_at TEXT,
  cleared_by TEXT)` with a CHECK pairing `active = 1` with `cleared_at`/`cleared_by`
  NULL and `active = 0` with both cleared columns NOT NULL. The audit text is
  private (no public projection). It is the durable migration safety brake: while
  active, old-store release selection is paused (section 5.2). `core.state_git_custody`
  exposes `migration_marker`, `set_migration_marker` and `clear_migration_marker`;
  `tools/release_bundle_store.py` sets and clears it explicitly. The marker
  table is created only when `StateService` initializes the State schema, not
  by a bare `StateDatabase()` connection; on switch day the backend must be
  restarted once (or `StateService` initialized once) before the marker CLI can
  be used (section 6).
- Private single-row `state_git_custody_maintenance_gate(gate_id INTEGER PRIMARY
  KEY CHECK(gate_id = 1), active INTEGER NOT NULL CHECK(active IN (0,1)), set_at
  TEXT NOT NULL, set_by TEXT NOT NULL, set_reason TEXT NOT NULL, cleared_at TEXT,
  cleared_by TEXT)` with the same active/cleared audit CHECK pairing as the
  migration marker (and no public projection). It is the durable release/GC pause
  gate used by the backup pair (section 7): while active, old-store release
  (`release_plan`/`release_bundles`) and per-project GC/repack maintenance
  (`core.state_git_custody_backup.require_gc_maintenance_allowed`) are paused,
  while custody intake and materialization continue. `core.state_git_custody_backup`
  exposes the read/set/clear lifecycle and `tools/backup_platform_custody.py`
  acquires and releases it around a backup; a crash leaves it active fail-closed
  and `--clear-gate` clears it explicitly. Like the marker table, it is created
  only when `StateService` initializes the State schema, not by a bare
  `StateDatabase()` opener.
- Private append-only ledger `state_git_custody_releases(bundle_sha256 PK,
  commit_sha, tree_sha, released_at, actor, rule)` with no-update/no-delete
  triggers, mirroring the old ledger's shape. Old `state_git_bundle_releases` is
  never modified. `bundle_release(conn, digest)` reads both ledgers (a digest lives
  in at most one because insert-once preserves an existing old row); public
  projection exposes only `bundle_sha256`, `commit_sha`, `released_at`, `rule`;
  `actor` and all new custody/intake/pin/maintenance tables are private and refused
  on untrusted connections. **Coexistence precedence (C1)**: while both stores
  coexist (migration start through M5), a present `state_git_custody` row wins over
  any release ledger row; readers first check for a present custody row and answer
  present/`platform_git_repo`, and only with no present custody row does a release
  row in either ledger answer `released`. Old-store release selection skips every
  commit that has a present custody row (section 5.2).
- Private maintenance accounting: `state_git_gc_runs(project_id, run_id,
  started_at, finished_at, packs_before, packs_after, object_count_before,
  object_count_after, object_bytes_before, object_bytes_after, reclaimed_bytes,
  peak_rss_bytes, result, detail)` and `state_git_fsck_runs(project_id, run_id,
  checked_at, ok, errors, object_count, object_bytes)`. Release-ledger `object_*`
  accounting moves here, because the release row is immutable and logical release
  is not physical reclamation.

`state_git_artifacts_no_update` stays: migration never rewrites an artifact row.
For a migrated commit the historical `retained_ref`/`bundle_sha256` columns stay as
recorded; `state_git_custody` supplies the project repository, present ref and
closure digest. `get_attempt` answers `custody: platform_git_repo` for a present
platform custody row (which wins over any release ledger row, C1), or `released`
from either ledger only when no present custody row exists, with `legacy_cas_path:
null`, and the new typed `retained_ref` for new rows.

### 2.3 Meaning of `bundle_sha256` and the closure digest

For old rows, `bundle_sha256` remains the SHA-256 of the normalized candidate-only
v2 bundle bytes as recorded; it is never recomputed or rewritten after migration
verification. For new rows it means a **Git-version-independent closure manifest
digest** (the round-1 review rejected the normalized-whole-bundle digest because it
requires repacking the whole repository on every delivery and changes with the Git
version):

- Manifest bytes: the fixed ASCII prefix `aitelier-closure-v1\n`, followed by one
  line per object reachable from the commit (commit, tree and blob objects; submodule
  gitlinks are tree entries and are not fetched as objects), sorted
  lexicographically by object id, each line `{oid} {type} {size}\n` with lowercase
  hex oid, Git object type and decimal object size from
  `git rev-list --objects <commit>` + `git cat-file --batch-check` (streamed).
- `closure_sha256 = SHA-256(manifest bytes)`; computed in quarantine at intake or
  once during migration, never by re-packing the repository. It is independent of
  Git version, pack layout, delta/compression choice and delivery order.
- New rows store `closure_sha256` in both `state_git_custody.closure_sha256` and
  the artifact `bundle_sha256` column, and their typed ref is
  `state-git:closure:sha256:<closure_sha256>`. The typed prefix states that the
  digest is the closure manifest digest, not the old normalized-bundle digest.
  Migrated old rows keep `bundle_sha256` as recorded (old bytes verified once during
  export) and store the computed `closure_sha256` separately; they are never
  re-hashed with the new meaning. Re-delivering the same commit after a Git upgrade
  recomputes the same closure digest, so it is idempotent rather than a conflict.
- Release-ledger key for a new row is its artifact `bundle_sha256` (the closure
  digest); for a migrated old row it is the historical recorded `bundle_sha256`.
  The producer file digest stays only in the terminal report.

## 3. Intake and delivery protocol

### 3.1 Bundles, delta and base discovery

Descriptors (exact JSON field names fixed in the implementation contract):

- Full bundle: existing `git_bundle: {"path", "sha256"}` — absolute State-host
  path + SHA-256, regular no-follow file, bounded by `MAX_BUNDLE_BYTES` (640 MiB
  now). Accepted for any project, **also when the project already has present
  commits**; State stores only the objects the project repository lacks.
- Delta bundle: `path`, `sha256`, and declared `base_commit` — regular no-follow
  file bounded by the **same `MAX_BUNDLE_BYTES` (640 MiB)** as a full bundle; a
  delta bundle must carry at least one prerequisite line (a bundle with none is
  treated as a full bundle). Delta is optional whenever a full bundle is within
  cap, and mandatory for a change whose full bundle exceeds cap. If a single
  change's bundle still exceeds `MAX_BUNDLE_BYTES`, State refuses before Git with
  an error telling the producer to split the change into several commits and
  deliver them in sequence (each within the cap). There is no separate delta cap
  or two-cap gap.
- **Base discovery**: a project-scoped authenticated State read (for example
  `bundle_bases`; final action name in the implementation contract) returns the
  requesting project's present custody commits, newest first, bounded (the most
  recent 40 commits with `commit_sha`, `tree_sha`, `created_at` and parent edges;
  empty when none exist). It never lists another project's commits. The producer
  chooses a returned commit that is an ancestor of its candidate (or shares the
  most content, measured locally with a dry `pack-objects`) and declares it as
  `base_commit`; the driver guide tells producers to use this read. State validates
  the declared base is a present same-project custody commit. A project repository
  whose refs are all released is reclaimed by GC (section 5.2). If no present base
  exists, the only entry is a full bootstrap bundle, which must itself fit
  `MAX_BUNDLE_BYTES`; if its full history exceeds the cap, State refuses before
  Git with an explicit error naming the cap, the absence of a present base, and
  the workable remedy (C3): first deliver an earlier ancestor commit whose full
  bundle fits `MAX_BUNDLE_BYTES` through the bootstrap path (it becomes a present
  base), then deliver the target commit as a delta against that ancestor. Splitting
  a change into commits works once such a base exists; the owner may instead
  approve a cap change. If a candidate is delivered again after its commit was
  released, see 3.2 (refused).

Bundle header validation before any promotion:

- Standard v2 bundle, exactly one head, which must be the candidate commit matching
  the reported artifact. No shallow/graft/alternates markers, no second head.
- A delta bundle has **one or more** prerequisite lines (`-<oid>`). Every
  prerequisite must exist in the project repository and must be the declared base
  itself or an ancestor of the declared base (`git merge-base --is-ancestor
  <prereq> <base>`); merge commits with multiple prerequisites are therefore
  accepted, while any prerequisite outside the authorized base's ancestry is
  refused before promotion. No
  requirement that a delivered pack contain no object already reachable from the
  base: reverting a file legitimately resends an old blob; promotion removes
  duplicates by object id.
- A bundle with no prerequisite lines is always handled as a **full bundle**
  (bootstrap rules), never as a delta; a bundle delivered with a delta descriptor
  must carry at least one prerequisite line. State never requires the producer to
  resend base objects; objects already in the project repository are skipped at
  promotion.
- Reconstructed snapshot size is not capped in SQLite or Python memory (the cap is
  on the delivered bundle file, shared by both descriptors); verification streams through Git commands with the
  existing fixed timeouts. Before copying into quarantine, admission checks that
  the project custody filesystem has room for three times the delivered bundle
  size (quarantine copy plus quarantine pack plus project pack peak) plus the
  configured free-space floor; the default floor is 5 GiB, and the floor is also
  checked before and during the promotion pack write.

### 3.2 Quarantine intake, promotion and crash-safe ordering

Per-project lock: `<project-repo>/aitelier.lock`, an `fcntl.flock`. Read-only
verification **and materialization** hold a shared lock (so GC/repack cannot
replace packs under a running fetch or check); ref/promotion/repair/GC mutate
under an exclusive lock. Lock ordering rule: repo
lock is acquired **before** any SQLite write transaction that inserts a present
row or deletes a ref; no path holds the SQLite write lock while acquiring the repo
lock, so the two cannot deadlock. SQLite write locks are never held across Git,
hashing, normalization or quarantine work.

1. **Admission (short DB tx, no Git)**: validate descriptor shape and stat size
   against `MAX_BUNDLE_BYTES` (regular no-follow); create the private quarantine
   directory and its lock file and acquire the exclusive `flock` (held until
   cleanup); resolve declared base within the requester's project (uniform refusal
   for unknown/foreign/released/malformed base — no Git command, no side effect,
   same text and timing class as an absent id); insert `state_git_custody_intake`
   (`fetching`, quarantine path, kind) and, if a base is used, a pin row; commit.
   If admission fails or the DB transaction rolls back, release the lock and
   remove the quarantine directory. If any pin cannot be inserted because the
   base is released, refuse. Release planning skips pinned commits, so the base
   cannot be released while the pin row exists.
2. **Pin ref**: under the project repo exclusive lock, create
   `refs/aitelier/pins/<pin_id>/<base>` (if absent) and release the lock; on any
   subsequent failure delete the pin ref before deleting its pin/intake rows, and
   if ref deletion cannot complete keep the pin row plus an abandoned
   recovery-visible intake row for sweep so no pin ref is orphaned. This ref keeps
   base objects marked during GC.
3. **Quarantine (outside the project repo, shared project repo lock)**: use the
   private bare quarantine directory
   `~/.AItelier/state-git-custody/quarantine/<intake_id>/` on the same filesystem,
   with the **own project repository's objects as a read-only alternate** (no other
   project is reachable). **Stream-copy the source file once** into a private file
   inside quarantine (bounded chunks, bounded memory, never read the whole file),
   computing SHA-256 while copying; compare the completed SHA-256 and copied size
   to the descriptor and refuse on mismatch. Fetch/index **only that copied file**
   (never the original path, so a file swapped after admission cannot be read) into
   quarantine with `transfer.fsckObjects=true` and `fetch.fsckObjects=true` (new
   objects are checked on entry); parse the bundle header and validate prerequisites
   (3.1). Verify:
   - `git rev-parse <commit>^{commit}` equals the reported artifact and
     `<commit>^{tree}` equals the verified tree;
   - `git rev-list --objects --missing=print <commit>` lists no missing object
     (closure complete through quarantine + own project alternate); only
     commit/tree/blob objects; submodule gitlinks are not fetched;
   - compute the canonical closure digest (2.3). If a `state_git_custody` row
     exists, compare against its `closure_sha256` (mismatch refuses and rolls
     back). **Never compare the new closure digest to an artifact row's
     `bundle_sha256` when that row predates custody/migration** (old meaning). If
     no custody row exists, compare the verified tree against the existing artifact
     row (if any) and add the custody row after promotion with the computed closure
     digest, leaving the artifact `bundle_sha256` untouched;
   - when a present `state_git_custody` row already exists for the commit
     (repair re-delivery), verify the delivered bundle's own verified closure
     bytes independently of the project repository (for a full bundle, a
     standalone quarantine repository with no project alternate) and read every
     closure object stored in the project repository to recompute its Git object
     hash (streaming `cat-file --batch`). Missing objects are promoted; corrupt
     or hash-mismatched pack/object content is never reported as a successful
     repair: under the exclusive project repository lock the damaged pack(s)/
     loose objects are replaced atomically from the verified bundle bytes (see
     5.2 recovery (c)). A re-delivery whose descriptor digest or closure digest
     conflicts with the custody row refuses explicitly and leaves the project
     repository unchanged. Replacement is a maintenance-candidate capability of
     the repair re-delivery path, not a per-delivery full-repository `git fsck`;
   - **no per-delivery full-repository `git fsck`**: `git fsck <commit>` scans
     unrelated objects and would make every delivery cost grow with repository
     size (an unrelated corrupt loose object makes it fail); incoming-object
     fsckObjects plus reachability/missing check is the delivery check. Full
     repository fsck is scheduled (section 5.2 / M9).
   Any failure marks the intake abandoned, deletes the pin ref before the pin row
   (keeping the pin row and an abandoned recovery-visible intake row when the ref
   cannot be removed), deletes the quarantine directory, and leaves the project
   repository and its objects untouched.
4. **Promote only missing objects (exclusive project repo lock)**: re-check the
   intake row is still active and owned by this live process (the quarantine lock
   is still held) and the project/commit is not released. Compute
   the closure's objects not already present in the project repository (object-id
   set difference against the project repository's object store); pack and index
   **only those missing objects** from quarantine into the project repository
   (e.g. `git pack-objects` over the missing closure with existing project tips
   excluded, streamed into `git index-pack --stdin --fix-thin`; thin completion may
   reference existing project objects). Never ingest the delivered bundle pack
   verbatim and never copy objects already present: full-bundle fetch into the
   destination stores the whole pack and measured two bundles sharing a 20 MB blob
   as 39 MB; promotion must store the shared blob once. Verify in the project
   repository that `<commit>`, its tree and closure are present and complete
   (`rev-list --objects --missing=print` clean). Check the disk floor before and
   during pack write.
5. **Final ref + final DB transaction under the same exclusive repo lock**:
   create `refs/aitelier/custody/<commit>` with old value `0000…` (or accept an
   existing ref only if it already points at the exact same commit; a different
   target is a conflict). While still holding the exclusive lock, run the final
   short SQLite write transaction: re-check observation preconditions (same as
   today's `report_external_attempt`), reject if the artifact/custody row is
   released (`commit_released`, below), insert-once the `state_git_artifacts` row
   (empty `bundle_bytes`, new typed closure ref, closure digest in `bundle_sha256`)
   if absent; verify an existing artifact's tree and, when `state_git_custody`
   already has a row, its `closure_sha256`; never compare the new closure digest
   with an old artifact row's historical `bundle_sha256`. If the artifact predates
   custody (migrated/old row), add the custody row with the computed closure digest
   in `closure_sha256` and the artifact's historical `bundle_sha256` in
   `state_git_custody.bundle_sha256`, and leave the artifact row untouched.
   Insert/verify `state_git_custody` (present) and `state_git_projects`, insert the
   external observation and event, mark intake `committed`; commit.
   Because every writer that creates a present row or deletes a ref does so under
   this same exclusive repo lock, a recovery sweep cannot delete a ref between
   another writer's ref acceptance and DB commit (M8 race). Release the repo lock,
   then delete the quarantine directory, pin ref and intake/pin rows in short
   operations. Quarantine removal renames the directory to a private tombstone
   while still holding its intake lock and removes the lock file last, so a
   concurrent sweeper cannot recreate a lock file in a directory being removed;
   errors in this post-commit cleanup never fail the already-committed delivery,
   are returned as `cleanup_pending`, and the remaining cleanup is finished by
   sweep. All payload work was outside the SQLite write lock, so its hold is
   a few small rows: must-fix acceptance for `iss-a1992687d3874b1e` is measured
   under 10 s with a near-real-size candidate (500–640 MiB fixture and production
   sample).

6. **Crash recovery and races**:
   - **Process liveness = quarantine flock**: an intake is live while its
     exclusive `flock` on `quarantine/<intake_id>/intake.lock` is held. A sweeper
     (backend or host maintenance task) tries a non-blocking exclusive lock on that
     file: `EWOULDBLOCK`/`EAGAIN` means live, leave it alone; success means the
     owner process has exited and the kernel released the lock, so the sweeper now
     owns recovery of that intake. This is identical across container PID
     namespaces and host systemd tasks (same kernel/filesystem). Pid, starttime,
     boot id and timeouts never declare an intake dead, and the sweeper must not
     clean quarantine or pin refs of a live intake. A missing lock file or
     quarantine directory is treated as a dead intake whose cleanup is retried
     idempotently.
   - **Dead intake recovery** runs under the project repo exclusive lock and only
     after acquiring the dead intake's quarantine flock. Fresh DB read: if a
     present custody row exists for (project, commit), keep the final ref and clean
     only quarantine/pin/intake rows. If another live intake (its lock is held)
     exists for (project, commit), leave the final ref for it. Only if neither a
     present row nor another live intake exists, and after re-reading DB while
     holding the exclusive lock, delete the final ref (a tiny
     `update-ref`; the lock prevents a concurrent present-row commit), remove
     quarantine/pin, mark intake `abandoned`. If the process dies after final ref
     before DB commit, this removes the orphan ref; if it dies after DB commit
     before cleanup, the present row keeps the ref. Crash after ref deletion before
     marking abandoned repeats idempotently. Pin refs are always deleted before
     their pin/intake rows; if a ref cannot be deleted, the pin row and abandoned
     intake row remain recovery-visible, and sweep derives any missing pin row's
     ref from `intake_id` + `base_commit_sha`. Completed dead-intake rows
     (committed or abandoned) are deleted after cleanup when no other live intake
     remains, and retained for a later sweep while another live intake exists.
     Sweep isolates and records errors per intake so one broken project repository
     cannot block recovery of other projects.
   - **Released commit re-delivery**: if the artifact has a release row in either
     ledger or a released custody row, intake refuses before any Git work with one
     explicit `commit_released` refusal and no side effects. Released bytes never
     silently reappear and the old row is never returned as if present; the
     producer must submit a new commit. A **present** artifact whose project repo
     lost objects or has corrupt pack/object content may be repaired by an exact
     re-delivery of the same commit (`intake_kind=repair`, verified tree/closure
     from the admitted bundle bytes, missing objects promoted) because it is not
     released. Before a repair of an existing present custody row is reported
     successful, verification reads and content-hash verifies closure contents
     already in the project repository. Corrupted pack/object content is
     replaced atomically under the exclusive project repository lock from the
     verified bundle bytes (first-launch maintenance-candidate pack replacement,
     section 5.2 recovery (c)); mismatched content digest/closure refuses
     explicitly and leaves the repository unchanged.
   - **Released ref deletion** uses the same exclusive lock ordering: re-check
     under the lock that the custody row is released, no present row exists and no
     live intake exists for (project, commit), then delete the custody ref; a
     crash between ledger commit and ref deletion is retried by maintenance under
     the same check. Since re-delivery of a released commit is refused, no new
     intake can race a release deletion.
   - **Concurrency**: Git operations are idempotent by object id. Same-project
     intakes verify concurrently under shared locks and serialize only promotion;
     two projects delivering the same commit use separate repositories and each
     stores its own copy; global artifact insert-once verifies consistent
     tree/closure digest. Lock waits are bounded by small promotions/repacks, not
     by reads or normalization.

## 4. Per-project isolation

Isolation is structural (separate object stores per State project) and enforced
again in State:

- Each project has its own bare repository (2.1). No alternates, hardlinks or
  shared packs connect two project repositories. Quarantine may alternate only its
  own project's repository read-only. A bundle that names a blob or tree delivered
  only by another project cannot resolve it during fetch/connectivity check in
  this project's quarantine and is refused; transferring the same commit under two
  projects stores it in both repositories independently.
- Base resolution and materialization use the requesting State `project_id`. A
  present same-project `state_git_custody` row resolves via that project's
  platform repository; released/malformed same-project rows and unassigned legacy
  artifacts with no custody row anywhere are refused (released/malformed without
  Git, ref change or request write, and uniformly for unassigned artifacts). A
  commit with no same-project custody row and no locally owned legacy artifact —
  unknown and foreign-project custody commits alike, even one with an owning
  attempt or bundle in another project — falls back to the bound source
  repository's `git rev-parse` validation exactly as in a no-custody project, so
  unknown and foreign remain indistinguishable (no State existence oracle: same
  refusal text, events, Git commands and side effects, no foreign bundle digest)
  and plain commits present in the bound source repository can serve as bases; a
  legacy artifact owned by an attempt in the requesting project (with or without
  a legacy artifact row) keeps the old-store path even when another project has
  a custody row for the same commit; project B still cannot materialize project
  A's custody commit from A's platform repository. A producer
  cannot name another project's custody-only commit as base except through that
  bound source validation. Base listing (3.1) returns only the requester's
  project commits. Project authorization uses State project ids from
  attempts/custody; run-level `run_isolation` identifiers are never compared with
  or used as project ids.
- Prerequisites are validated against the declared same-project base's ancestry
  within the project repository; extra prerequisites, multiple heads, unrelated
  refs or objects missing from the project repository/base ancestry are refused
  before promotion. Duplicate objects already present (reverted file) are allowed
  and deduplicated on promotion.
- Materialization is incremental (M5): fetch the exact commit directly from the
  project's platform repository into the destination project repository through
  its ref (`git fetch --no-tags --no-recurse-submodules <project-platform-repo>
  refs/aitelier/custody/<commit>:refs/aitelier/artifacts/<commit>`), so Git sends
  only objects the destination lacks. Materialization holds the project
  repository shared lock for the whole fetch and verification, so GC/repack cannot
  replace packs under it; other shared readers and intakes still run concurrently.
  Verify commit/tree and closure connectivity
  (`git rev-list --objects --missing=print <commit>` clean) in the destination,
  preserving the existing destination contract. Do not build a complete temporary
  bundle/repo or repack the whole closure per materialization (two full passes and
  a 120 s timeout problem for large repositories). Never mirror the platform
  repository or fetch all its refs, so no other commit/ref is exposed. A project
  cannot materialize a commit from a platform repository it has no same-project
  custody row for (legacy rows and commits validated against the bound source
  repository keep today's behavior for backward compatibility; new custody rows
  enforce platform-repository access).
- Privacy: all new tables (`state_git_projects`, `state_git_custody`,
  `state_git_custody_intake`, `state_git_custody_pins`,
  `state_git_custody_migration`, `state_git_custody_migration_marker`,
  `state_git_custody_releases`, `state_git_gc_runs`,
  `state_git_fsck_runs`) are private and refused on untrusted connections. The
  public projection keeps exactly the existing artifact columns and public release
  columns (`bundle_sha256`, `commit_sha`, `released_at`, `rule`), filtered to
  opened projects. New private tables need a strict canary planting plan and its
  read-boundary consumer (`tests/unit/test_every_private_table_reader_is_judged_at_the_read.py`
  pattern) before implementation is accepted.

## 5. Readers, compatibility, maintenance

### 5.1 Reader inventory (all changed in the implementation delivery)

1. `core/state_external.py:196-276` `report_external_attempt`: candidate intake —
   replace `retain_candidate`/`plan_candidate`/`store_candidate` on the new path
   with sections 3.1/3.2; old path stays for old rows/flag fallback during rollout.
   Full bundle remains accepted on the new path (with present commits too); delta
   is an additional descriptor.
2. `core/state_service.py:679-697` `_materialize_external_base` (called from
   `start_external_attempt` 594/618, `request_attempt_base` 710, SkillFlow
   `start_attempt` 835-843; exact-base dispatch and review bases): pass
   `project_id`; resolve legacy store/DB rows or new project platform custody,
   authorize the project custody row, fetch incrementally from that project's
   platform repo into the destination, verify commit/tree/connectivity, preserve
   released/missing refusals and the unassigned legacy artifact refusal; commits
   with no same-project custody row and no locally owned legacy artifact
   (unknown and foreign-project custody commits/attempts alike) fall back to bound
   source rev-parse validation like a no-custody project, while a legacy artifact
   owned by an attempt in the requesting project keeps the old-store path even
   when another project has a custody row for the same commit.
3. `core/state_service.py:1354-1374` `get_attempt.git_artifact`: `bundle_release`
   and `custody_metadata` read old + new ledgers/custody; new typed closure ref and
   `platform_git_repo` label; metadata only (no Git/bytes read); trusted vs public
   actor disclosure unchanged.
4. `core/state_attempts.py:188` `retained_producer` and review-input composition
   (`core/state_service.py:561`, `core/review_input_bundle.py`): reference
   integrity only, no bundle bytes; artifact identity remains commit SHA. A review
   attempt that names a base goes through reader 2.
5. `state_read` base discovery (new project-scoped read, 3.1) and
   `core/state_driver_guide.py`: return only the requester's present custody
   commits; document full-bundle acceptance, optional delta and base selection.
6. `core/state_privacy.py:340-385`: add private-table entries for all new tables;
   keep artifact/release public projections column-for-column; new release ledger
   projection returns only the four public columns; artifact release lookup checks
   both ledgers in one function.
7. Release and maintenance: `core/state_git_artifacts.py` `release_plan`/
   `release_bundles`, `tools/release_bundle_store.py`,
   `deploy/aitelier-retention-reaper.service`. Add the new custody release rule
   (`no-live-consumer@3/retention=30d`, same five live-consumer classes evaluated
   against the new tables plus pins) that appends the new ledger row and marks all
   project custody rows for the commit released; ref deletion, GC/repack and fsck
   are separate per-project maintenance steps under the repo lock. During migration
   the reaper skips old-store release while the migration marker is set. Old
   rule/tool remain for old rows until old store is empty.
8. Legacy tooling: `tools/migrate_bundle_store.py` stays for historical inline
   rows and verification; `state_git_bundle_custody` view gains a union reporting
   new custody (or a new view is added while old view semantics for old rows stay);
   backup documentation/runbooks list the custody root and per-project repositories.

Commit/tree identities, receipts and evidence references do not change meaning;
old release ledger rows and evidence remain readable; old artifacts keep their old
custody label and inline/path semantics.

### 5.2 30-day retention, ref deletion, GC/repack and periodic fsck

**Release selection** re-uses the exact five classes (acceptance receipt younger
than 30 days, non-terminal attempt, protected unretired history link, open worktree
base, take-effect base request) plus the new pins class. When the new-store
release/GC path (step 4b) is enabled it also applies mandatory retention of the
**newest present commit per project** (C2): release planning never releases a
project's newest present custody commit; once a newer present commit exists, the
older commit becomes eligible under the normal rules. This keeps at least one
present base so a large or long-idle project is never left unable to deliver.
In one DB write
transaction the release appends the new ledger row (`released_at`, `actor`, `rule`)
and marks the custody row(s) `released`; readers immediately refuse with the
released refusal. After commit, under each affected project's exclusive repo lock,
re-check no present custody row, no live intake and released state for that
(project, commit), then delete `refs/aitelier/custody/<commit>`. A crash between
ledger commit and ref deletion leaves a ref with no present custody row; the
maintenance step retries deletion under the same check; readers already refuse.

**Migration marker pause**: while the single-row
`state_git_custody_migration_marker` is active, old-store release selection is
paused: `release_plan` returns an explicit empty plan (`paused_by_migration=True`
with the marker details and 0 rows/digests/pinned), selects nothing and reads no
store row; `release_bundles` and `tools/release_bundle_store.py` perform no
ledger insert, no delete and no store write/delete, and both projection and
apply report the pause (exit 0). A database without the marker table keeps the
existing behavior. The marker is set with
`tools/release_bundle_store.py --set-migration-marker --actor NAME --reason TEXT`
before M2 export starts, remains active through M2, M4 catch-up and
re-verification, and is cleared explicitly only at M5 after old-store
retirement (or on an owner-authorized abort) with `--clear-migration-marker
--actor NAME`. When the marker is not active the C1 present-custody skip below
remains in force unchanged.

**GC/repack** is an explicit per-project maintenance step, never auto-gc and never
inside a delivery. `git prune` alone only removes loose objects and leaves packed
unreachable objects (measured: pack size unchanged after ref delete + `git prune`);
GC must repack and then prune:

1. Acquire the project repo exclusive lock with maintenance priority: a
   maintenance-pending flag makes new promotions queue behind a waiting GC/repack
   so constant intake/pins cannot starve it; promotions are short and release the
   lock between steps. Pins do **not** block GC: every pin ref is part of the mark
   set, so GC can run while pins are non-empty. If the lock cannot be acquired
   within its bound, skip and retry on the next maintenance pass; record the skip.
2. Mark reachable closure from all present custody refs and all pin refs; released
   refs are not marked (they were deleted). Shared objects survive while any
   present ref or pin reaches them.
3. Run `git repack -a -d` (repack reachable objects into one pack and remove
   redundant packs; no `-A` loose-object staging of unreachable objects, which
   would duplicate temporary disk under the exclusive lock) followed by
   `git prune --expire=now` (delete loose unreachable objects). Verify with
   `git count-objects -v` (`count`, `in-pack`, `size-pack`), `du` and a read
   check of every present ref (`rev-list --objects --missing=print` clean).
   Round-1 measured `repack -Ad` + `prune --expire=now` shrinking the repository
   to zero when no refs remain while `git prune` alone does not; per review S3
   the design uses `repack -a -d` + `prune --expire=now`, whose shrink is
   re-measured in acceptance 8.5 before enabling.
4. Schedule: daily per-project maintenance (same retention unit or a separate
   daily unit), running only for projects with deleted refs/since last repack;
   repack is serialized per project and never across projects. Before enabling,
   measure and record per-project peak memory (`pack.threads=1`,
   `--window`/`--depth` bounded), temporary disk (old packs + new pack + safety
   equals roughly twice the live closure before old packs are removed), wall time,
   reclaimed bytes and the longest delivery lock wait on a 4x-size fixture; enforce
   the configured disk-free floor and abort cleanly if it would be crossed. Run
   with `GIT_COMMITTER_DATE`/prune grace no longer than needed for the repo lock
   (only reachable refs exist under the lock).
   Provisional bounds to freeze before enabling (confirmed on the 4x fixture,
   then recorded with the measured fixture numbers): single-threaded pack
   (`pack.threads=1`, bounded window/depth); peak RSS <= 512 MiB; temporary disk
   <= 2x live closure + 256 MiB; longest delivery lock wait <= max(60 s, measured
   repack wall time). Before writing a new pack, preflight projected memory,
   temporary disk against the free-space floor and lock duration; if any bound
   would be crossed, skip this run (retry next scheduled pass). These are design
   bounds to validate, not measured claims; each run records actuals in
   `state_git_gc_runs`. Record `result=skipped` on a bound/lock skip; three
   consecutive skipped GC runs for a project raise an alert (S4), so a bound set
   too tight cannot silently stop reclamation forever.
5. Record before/after object counts and bytes, reclaimed bytes, peak RSS, time and
   result in `state_git_gc_runs`; log success/failure and alert on failure. The
   release ledger records logical release only; physical reclamation is reported
   by GC accounting, never claimed by an immutable release row.

**First-launch staging (review S6, owner ruled 2026-12-17: S6 adopted)**:
the owner decided that the new store first launch does not delete old versions.
The first launch enables intake, readers, backup, periodic fsck and pack
consolidation (`git repack -a -d` only, no ref deletion, no `git prune`). The
new-store 30-day release, ref deletion and GC path is not enabled at first
launch and its code is not part of the initial implementation candidates; it may
only be enabled later after the owner explicitly approves it again. Repository
size is recorded as usual and notable growth is reported to the owner; crossing
any size threshold never enables release/GC automatically. The old-store 30-day
release continues unchanged, including the C1 skip rule for commits with a
present custody row. Acceptance 8.6 and the destructive half of 8.5 gate any
later enablement, not the first launch. C2 (keep each project's newest present
commit when new-store release is enabled) stays in this design for that future
enablement. Per-project maintenance (periodic `git fsck --strict --no-reflogs`
recorded in `state_git_fsck_runs`, and first-launch pack consolidation recorded
in `state_git_gc_runs`) is driven by `tools/maintain_platform_custody.py`: its
default/no-action mode is a read-only inventory/plan that writes nothing and
runs no Git command; explicit `--fsck`/`--repack` actions only write accounting
records when combined with `--apply` and the feature flag is explicitly
enabled. Consolidation verifies that every ref and every present custody closure
survives before recording `result=ok`; fsck failure records `ok=0`/`errors>0`
and logs/alerts naming the project.

**Periodic full fsck (M9)**: because dedup leaves one stored object shared by many
versions, one corrupt object can affect many commits. Run `git fsck --strict
--no-reflogs` per project daily (or weekly for unchanged projects), under the
project repo lock (or a read-safe snapshot if measured safe), never per delivery.
Record `checked_at`, `ok`, errors, object count/bytes in `state_git_fsck_runs`; a
failure is logged and alerted and names the affected project. Corruption recovery:
readers verify ref/commit/tree/connectivity on materialization and refuse a
corrupt/missing commit by name, never silently falling back. Recovery paths:
(a) restore the consistent DB + project repository backup pair (section 7);
(b) during the pre-M5 window, re-export the verified old stored bundle; (c) for a
present (not released) artifact, an exact repair re-delivery of the same commit
promotes missing objects and atomically replaces corrupted pack/object content
under the exclusive project repository lock from the verified bundle bytes
(replacement packs are built/indexed in a private staging repository, corrupt
packs and corrupt loose objects are moved aside while verified replacements are
installed, healthy objects in a corrupted pack are salvaged, a corrupt object
outside the repaired closure refuses explicitly, and closure content/closure
digest/refs/full `git fsck --strict --no-reflogs` must pass or everything is
rolled back); a re-delivery whose content digest/closure mismatches the custody
row refuses explicitly and leaves the repository unchanged; (d) released
artifacts stay released (re-delivery refused; old ledger immutable). The
old-store 30-day unit keeps running; its release pass calls both old and new
release paths until the old store is empty.

## 6. Migration (separate owner approval)

Source of truth is the State DB, never a project repository. Exactly the
artifacts read as present at migration start need export (1,389 at the
2026-12-17 baseline; the reviewer read 1,390 later that day -- the count is
measured, not fixed); released artifacts need no bytes. The 62 commits reported
absent from one checked project repository are the first-priority export batch
and are verified individually (they are not assumed to exist nowhere else).
Project ownership is derived from State project ids on
attempts/evidence/receipts/history links; run_isolation run ids are never used. An
artifact with no owning State project is not exported to any project repository and
stays in the old store (not deleted at M5) until mapped.

- **M0 — inventory/dry-run (no writes)**: read and record the actual present-row
  count and watermark (point-in-time 2026-12-17 baseline: 4,143 total = 1,389
  present + 2,754 released; 1,390 present was read later that day), and list each
  present artifact, its owning State projects, legacy vs typed ref shape, the 62
  priority list, and
  a disk/time projection from a sampled export rehearsal. Verify
  `load_stored_bundle` succeeds and old digest matches for sampled rows; fail
  closed on any digest mismatch (list the row, do not export corrupt bytes).
  Inspect every verified bundle header against the migration exportability rule
  so malformed/non-exportable bundles surface in inventory (failure with nonzero
  exit, zero writes) instead of first appearing in `--apply`; valid multi-head
  legacy snapshots satisfying the rule are exportable. The projection imports
  each project's sampled bundles sequentially into one throwaway bare
  repository and reports the measured incremental unique bytes (so cross-version
  object dedup within a project is reflected rather than linear single-sample
  extrapolation), and caps projected unique bytes by a bound State source
  repository's object-store size when a source binding exists. Measure the
  migration disk peak on a copy.
- **M1 — additive prep (reversible)**: deploy code with new tables/per-project
  repository support behind a disabled flag; initialize new tables and lazily
  create per-project repositories; old reads/writes unchanged. Rollback: disable
  flag; previous code ignores new tables/repositories; no old bytes touched.
- **M2 — resumable export (no deletion)**: per project, process owned present rows
  **oldest to newest** (so earlier objects are already present and only missing
  objects are promoted; dedup across versions), checkpointing each (project,
  commit) in `state_git_custody_migration`. For each: read verified stored bundle
  bytes (no inline rows exist today; legacy CAS path is never consulted as
  custody), verify old digest once, unpack in a per-project quarantine with that
  project repository as read-only alternate, verify commit/tree equals the
  artifact row, compute the closure digest, and promote **only missing objects**
  into the project repository (never fetch the full bundle into the repository;
  full-bundle fetch duplicates shared objects and bloats migration beyond disk
  capacity). Create the protected custody ref and custody/migration rows in a
  short transaction under the repo lock, then delete the quarantine immediately. A
  disk-free hard floor is checked before each step; below it migration stops and
  resumes later. Re-running skips verified rows and re-verifies existing refs;
  `SIGKILL` at any point resumes pending rows; old store untouched. Before M2
  export starts the owner sets the durable private migration marker with
  `tools/release_bundle_store.py --set-migration-marker --actor NAME --reason TEXT`;
  it pauses old-store release (section 5.2) and stays active through M2, M4
  catch-up and re-verification. Exit criterion: every owned
  present row has verified per-project protected ref/closure/custody; previously
  released rows need no export; unowned rows are listed for manual mapping.
- **Migration-only legacy multi-head snapshot rule**: the October legacy bundles
  are whole-repository snapshots whose v2 bundle header lists multiple heads
  (for example `refs/retained/heads/main` plus dozens of
  `refs/retained/remotes/origin/*`), carries no prerequisites, and whose
  candidate commit is not necessarily one of the heads. Migration accepts these
  bundles (and only migration; new custody intake keeps the strict
  single-head-matching-candidate rule of section 3.1): in the per-project
  quarantine the bundle is unbundled with no refs created for the other heads,
  and the target is accepted only when the candidate commit exists, its tree
  matches the recorded artifact tree, and the candidate commit's closure is
  complete. Promotion copies only the missing objects reachable from the
  candidate commit's closure; objects reachable only from other heads are never
  copied into the project repository. One failed target is recorded `failed` and
  the pass continues with the remaining targets, returning overall nonzero at
  the end (never aborting the whole pass on one target).
- **Switch-day runbook note**: the migration marker table
  `state_git_custody_migration_marker` is only created when `StateService`
  initializes the State schema, not by a bare `StateDatabase()` opener. Before
  setting the marker on switch day, restart the backend once (or initialize
  `StateService` once against the database) so the schema upgrade creates the
  marker table; only then can
  `tools/release_bundle_store.py --set-migration-marker --actor NAME --reason
  TEXT` be used. A bare `StateDatabase()` process reports the marker table
  missing until that initialization has run.
- **M3 — read switch/verification (reversible)**: readers resolve per-project
  platform custody first, old store second; verify every present row by
  incremental materialization into an empty destination repo and compare
  commit/tree/closure digest; writer remains old behind flag. Rollback: flag off,
  old path serves everything unchanged.
- **M4 — writer switch and catch-up**: new deliveries use per-project platform
  custody (section 3); old writer disabled for new deliveries by the flag, while
  old path stays readable. Because old writers may have added old-store rows
  between M2 and the switch, run a **second export/catch-up pass** for rows created
  or changed after the M2 watermark, then **re-verify every present row** (old and
  new platform rows, both stores) before M5; the migration marker remains active
  through this catch-up and re-verification. Full bundles remain accepted, so
  producers do not change protocol on one day. Rollback boundary: new code with
  writer flag off reads both; old binary cannot read new `state-git:` rows until
  either zero new rows exist or a reverse-export tool (separate approval) copies
  them into the old store.
- **M5 — old-data deletion and offline compaction (separate owner approval)**:
  only after M4, catch-up and full re-verification plus a soak; stop backend and
  every DB opener; record DB and per-project repo manifests; append per-digest
  migration retirement rows (new append-only ledger; old release ledger untouched)
  for old `state_git_bundle_store` rows verified in the owning platform
  repository(ies), then delete those old payload rows with the old trigger adjusted
  in the same approved schema step (unowned rows stay); `PRAGMA
  wal_checkpoint(TRUNCATE)`; `VACUUM INTO` a fresh file; verify
  `integrity_check`, `foreign_key_check`, migration verify, one materialization
  from platform repo and one released-refusal; swap DB files and restart (schema
  setup caches mean an in-place restore requires restart). Keep the pre-migration
  DB file and per-project repo snapshots until acceptance; deleting that backup is
  a separate owner action. Disk/time are not guessed: M0 and a rehearsal on a copy
  measure per-project repo export size, compacted DB size, `VACUUM` wall time, peak
  space and downtime, and the owner approves the window from those numbers.
  Rollback boundary: old DB file plus old store (until deletion) restores the old
  binary; after swap the pre-migration DB backup restores old custody while the
  platform repositories stay as verified copies. The migration marker is cleared
  explicitly with `tools/release_bundle_store.py --clear-migration-marker --actor
  NAME` only at M5 after old-store retirement completes (or on an owner-authorized
  abort); it is never cleared implicitly by a restart or by a release attempt.
  **As implemented** (`tools/retire_old_bundle_store.py`): the rows are not
  deleted in place. With the backend and every opener stopped, the tool reads the
  old file read-only and writes a new one that has every row, index, trigger and
  view except the retired payload rows, plus one `state_git_bundle_retirements`
  row per retired digest; no trigger is dropped, and the old file stays as it
  was. This replaces the `DELETE` + `VACUUM INTO` pair, because freeing a payload
  in place reads every one of its overflow pages. The switch is one atomic rename.

Interruptible guarantees: every phase is idempotent by commit/closure identity,
checkpoints before/after each commit's Git work, never mutates old rows until M5,
removes quarantine immediately after each object, enforces the disk floor, and
refuses to advance past a digest/tree/closure mismatch.

## 7. Backup consistency

A backup of the State DB alone is no longer complete once new custody rows exist:
the pair is (SQLite DB, every per-project platform Git repository). The round-1
review confirmed the backend does not need to stop; only release and GC must be
paused, while deliveries may continue:

1. Acquire the maintenance/backup gate that pauses **release and GC** (not intake
   or materialization); this gate is durable/observed by both maintenance jobs.
2. Take a consistent SQLite backup with `sqlite3.Connection.backup` (WAL-safe;
   never raw-copy a live DB with a non-empty WAL). This snapshot contains every
   present custody row committed before this point.
3. Snapshot each per-project platform repository (`git bundle create --all` or a
   mirror clone) into the backup set plus its refs/manifest sha256. A project
   repository snapshot sees every ref that existed before the snapshot because
   release/GC are paused; deliveries that happen during the repo copy may add
   extra refs/objects, which are harmless (extra unreferenced objects can be GCed
   on restore).
4. Resume release/GC; record DB snapshot time, per-repo snapshot times, refs and
   digests in the backup manifest.

Implementation (`core/state_git_custody_backup.py`, CLI
`tools/backup_platform_custody.py`): the gate is the single-row private table
`state_git_custody_maintenance_gate`; `state_git_artifacts.release_plan`/
`release_bundles` return an explicit empty plan while it is active (carrying
`paused_by_maintenance_gate` and the gate row) and the GC guard helper refuses
maintenance while paused. The database snapshot uses
`sqlite3.Connection.backup` to a standalone DELETE-journal file verified with
`PRAGMA integrity_check` (never a raw copy of the live DB). Each per-project
repository snapshot is `git bundle create --all` into the backup set,
recording its refs (from the bundle header), SHA-256, size and start/end
timestamps; the manifest also records the DB snapshot digest/times, the gate
audit fields and the restore restart requirement. The gate is released in a
`finally` block (a crash leaves the durable row active for explicit clearing).
`tools/backup_platform_custody.py --restore` verifies the backup set digests,
copies the static DB snapshot, clears the backup's own active gate row inside
that snapshot, restores each project repository from its bundle and runs restore
verification; `--verify-restore` runs the read-only verification alone.

Ordering rationale: a DB present row is committed only after its Git objects/ref
are durable, so DB snapshot first then repo snapshot guarantees every present row
in the DB snapshot has its ref and objects in the repo snapshot as long as release
and GC are paused. (A quiesced full-stop backup is also valid.) Restore
verification: open the restored DB, for every present custody row verify the
project repo/ref exists, commit/tree match, closure is complete (missing check;
full fsck on restore) and closure checksum matches; a missing/corrupt ref refuses
that commit by name and never silently falls back. A DB backup without the
matching repository snapshot in the manifest refuses the affected commits by
name (never falls back to the old store or a bound source repository). Historical
old rows remain self-contained in the DB backup (inline bytes or old store) and
their store bytes are never modified by backup. `core/state_schema_setup.py`
caches schema setup per file identity, so replacing a DB file in place
(`cp`/`sqlite3 .restore` over the live path) requires a backend restart; restore
to a fresh path and point the backend at it, or replace the file and restart the
backend. The restore runbook states this on the manifest, module/CLI help and
here. The retention reaper's `IMMUNE_PATTERNS` names `state-git-custody` and
`state-git-custody/*` so no managed class or delete branch can touch the custody
root.

## 8. Measurable acceptance (implementation must witness, not claim)

All vectors through real entry points (`report_external_attempt`, `get_attempt`,
`start_external_attempt`/`_materialize_external_base`, base discovery, release
tool, GC/repack tool, fsck tool, backup pair), in disposable containers; no
performance number is frozen before measurement.

1. **Dedup across N consecutive deliveries**: a fixture project with a large
   unchanged blob (64–256 MiB) and a small change per commit, N=5 deliveries after
   a bootstrap: unchanged blob OID stored once in that project's repo; each
   delivery's repo growth is only new objects + small metadata; zero new
   `state_git_bundle_store` rows and zero DB payload bytes; report delta/full
   bundle bytes, repo on-disk growth, DB file growth, intake wall/CPU/peak RSS and
   State write-lock hold. Run the lock-hold arm with a **near-real-size candidate
   (500–640 MiB)**: it must stay under the 10 s writer budget before acceptance
   (must-fix for `iss-a1992687d3874b1e`). Also measure the same-size change in a
   1x and a 4x larger repository: delivery time and memory must stay roughly flat
   (no whole-repo repack/full scan per delivery).
2. **Fault injection and races**: (a) A creates final ref, its DB commit fails;
   B delivers the same commit and commits its present row; A's recovery must keep
   the ref (no DB-present/ref-missing state); (b) crash after fetch/quarantine,
   after final ref before DB, after DB before cleanup, after release ledger before
   ref delete; (c) release vs ref deletion with concurrent intake; (d) GC with a
   live pin keeps pinned base objects; (e) GC with a shared object still reached
   by another present commit keeps it; (f) lock-file liveness: a host maintenance
   task attempting recovery while an intake inside the container still holds its
   quarantine `flock` cannot acquire it and must not clean quarantine, final ref or
   pin; after the owner exits or is killed (kernel releases flock), recovery
   acquires the lock and cleans dead quarantine/final refs only when no present row
   and no live intake exists; (g) missing quarantine path/lock is retried
   idempotently. After every restart: no reader-visible false custody,
   every present row materializes to its exact tree, released commits refuse with
   `released`, shared objects survive.
3. **Bundle contract and cap**: full bundle ≤640 MiB accepted even when the
   project has present commits and stores only missing objects; delta uses the
   same 640 MiB `MAX_BUNDLE_BYTES` and a delta ≤640 MiB accepted; full or delta
   bundle >640 MiB refused before Git (with a present base the error tells the
   producer to split the change into several commits delivered in sequence; with
   no present base the error names the cap and absence of a base); a bundle with no
   prerequisite lines is processed as a full bundle; merge commit with multiple
   prerequisites accepted; revert that resends an old blob accepted and
   deduplicated (blob stored once); extra prerequisite outside declared base's
   ancestry, second head, shallow/graft/alternates refused; real `pack-objects
   --thin` producer accepted; base from another project refused; streaming copy
   computes sha256 while copying and fetches the quarantine copy, and swapping the
   source path after admission has no effect; large bundle peak memory stays
   bounded (never read whole file); re-delivery same commit after a Git version
   change produces the same closure digest and is idempotent; re-delivery of a
   migrated old commit compares closure only against
   `state_git_custody.closure_sha256` (when that row is absent, verifies tree and
   adds the custody row without rewriting historical `bundle_sha256`);
   re-delivery of a released commit refuses with `commit_released` and no bytes
   return. C3: with no present base and an over-cap full history, the refusal
   names the ancestor-bootstrap remedy; delivering an earlier ancestor whose full
   bundle fits the cap succeeds through bootstrap, and delivering the target as a
   delta against that ancestor then succeeds.
4. **Per-project isolation (M1 overreach)**: project B's bundle naming a blob/tree
   that exists only in project A's repository is refused in B's quarantine
   (missing object); a foreign-project custody commit — including one with an
   owning attempt/bundle in project A — and a random absent 40-hex commit take
   the same fallback (bound source-repo rev-parse) with identical refusal
   text/timing/side-effect and no foreign bundle digest, while a legacy artifact
   owned by an attempt in B still resolves as legacy even when A has a custody
   row for the same commit; project B cannot materialize A's commit from
   A's platform repository (it only accepts it via bound source rev-parse if the
   commit is actually present in B's bound source repo); unowned migrated commit
   cannot be materialized; anonymous/unopened read refused; public projection
   returns no new private column; canary tests cover all new private tables;
   project authorization never uses `run_isolation` ids.
5. **GC/repack**: after release ref deletion plus `git repack -a -d` and `git prune
   --expire=now` (no `-A` loose-object staging), `count-objects -v`
   `size-pack`/`in-pack` and on-disk `du` actually shrink (a packed unreachable
   object disappears), while a shared object still reached by a present commit
   survives; pins keep their base closure; maintenance runs and completes while
   pins are non-empty and makes waiting promotions queue behind it; materialization
   in flight holds the shared repo lock and GC/repack waits for it before replacing
   packs; measure peak RSS, temp disk, wall time and longest delivery lock wait;
   record before/after bytes in GC accounting; three consecutive skipped GC runs
   alert.
6. **Retention/release**: 30-day rule selects only rows with no live consumer;
   pinned/in-flight/receipt-covered rows excluded; release marks custody released
   and refuses materialization with the released message; ledger append is
   immutable and public projection hides actor; refs deleted after ledger; old and
   new ledgers both read; released re-delivery refused. C1: while both stores
   coexist, old-store release skips a commit with a present custody row even when
   older than 30 days; all readers (materialization, get_attempt, re-delivery)
   return present/platform_git_repo when a present custody row exists, even if a
   release ledger row exists, and answer released only when no present custody row
   exists. C2: when new-store release is enabled, release planning never releases
   a project's newest present custody commit; with one present commit it stays,
   and only after a newer present commit exists does the older one become
   eligible under the normal rules.
7. **Migration**: the actual present-row count read at migration start is
   inventoried and recorded (point-in-time 2026-12-17 baseline: 4,143 total =
   1,389 present + 2,754 released; reviewer read 1,390 present later that day);
   62 priority commits exported and verified; oldest→newest
   export reuses existing objects and promotes only missing objects; quarantine
   deleted per commit; per-batch quarantine space and whole-migration disk
   high-water measured and checked against the premeasured projection; disk hard
   floor stops and resumes; raw delivered bundle size is never stored wholesale;
   kill/resume at each batch is idempotent; M4 catch-up pass exports rows created
   after M2 and re-verifies every present row before M5; old row/ledger bytes
   unchanged until M5; M5 rehearsal measures compacted DB size, time, whole-run
   peak disk and rollback swap.
8. **Periodic fsck and corruption**: inject corruption into an unrelated object:
   normal delivery and materialization of a healthy commit still succeed (no
   per-delivery full-repo fsck); scheduled `git fsck --strict --no-reflogs` detects
   it, records failure (`ok=0`, `errors>0`)/logs/alerts naming the project;
   materialization of the corrupt commit refuses by name; recovery from the
   backup pair restores it; an exact repair re-delivery while present restores
   missing objects and atomically replaces corrupted pack/objects from the
   verified bundle bytes (after repair materialization returns the exact tree
   and `git fsck --strict --no-reflogs` is clean), while a re-delivery with
   mismatched content digest/closure refuses explicitly with the repository
   unchanged; released commit remains refused; first-launch pack consolidation
   (`git repack -a -d` only) preserves every ref and present closure and records
   before/after accounting in `state_git_gc_runs`.
9. **Backup/restore**: with release and GC paused (backend running, deliveries
   continuing), DB backup first then per-project repo snapshots; restore all
   present rows and materialize one; a DB backup missing the repo snapshot refuses
   affected commits by name; ordering rule tested; restore requires restart
   (in-place DB file replacement is not re-initialized while the backend runs
   because `core/state_schema_setup` caches schema setup per file identity).

## 9. Staged rollout and reversibility

| step | change | rollback |
|---|---|---|
| 0 | this design only; reviewer GO first | none needed |
| 1 | additive schema + per-project repo module behind flag off | previous code ignores new objects |
| 2 | M2 export oldest→newest to per-project repos, old path authoritative, no old deletion | flag off; old store untouched; new rows/repos dormant |
| 3 | dual reads, writer still old | flag off |
| 4 | writer switch to per-project platform custody + M4 catch-up export + full re-verification of all present rows | flag off (new code reads both); old binary needs reverse export / zero new rows; full bundles stay accepted so producers need not change on switch day |
| 4b | deferred by owner ruling 2026-12-17: new-store 30-day release/ref deletion/GC require a new explicit owner approval (never auto-enabled by repo size); release/GC code is not written in the initial candidates; C2 stays reserved for that step | disable flag; remaining refs untouched |
| 5 | old-store deletion + offline compaction (separate owner approval) | pre-migration DB backup + per-project repo snapshots |

Each step has its own acceptance measurement above before the next; migration,
deletion, GC enablement and offline compaction are not started under this design's
GO alone. Periodic full fsck is enabled after 8.8; destructive release/ref deletion/
GC is deferred under the owner's 2026-12-17 S6 ruling and is enabled only after a
new explicit owner approval plus 8.5/8.6. First launch's pack consolidation
(`git repack -a -d`) records repository sizes without deleting refs or pruning.

## 10. Decisions recorded from review rounds 1 and 2

- **Bundle caps (round 2 R3/R7)**: full and delta descriptors share the same
  `MAX_BUNDLE_BYTES` (640 MiB) and quarantine path; the 128 MiB separate delta
  cap is withdrawn. A single change still over the cap is refused with an error
  telling the producer to split it into several commits delivered in sequence. A
  bundle with no prerequisite line is always processed as a full bundle; a delta
  descriptor requires at least one prerequisite. With no present base, an
  over-cap bootstrap is explicitly refused (no unbounded bootstrap route).
- **Liveness and durability (round 2 R1/R2/R4)**: intake liveness is a kernel
  `flock` on the quarantine lock file held across containers/host tasks, never
  pid/starttime/boot id/expiry; host maintenance must not clean a live intake;
  repository config uses `core.fsync=all`; materialization holds the project
  repository shared lock so GC/repack cannot replace packs under it.
- **Closure digest and re-delivery (round 2 R5)**: new rows use the
  Git-version-independent closure manifest digest and
  `state-git:closure:sha256:` typed ref; `platform_git_repo` label agreed; old
  rows and ledgers preserved; legacy normalized-bundle digest verified once at
  migration, never recomputed. Re-delivery of a migrated old commit compares only
  against `state_git_custody.closure_sha256`; if absent, verify tree and add the
  custody row without comparing/rewriting historical `bundle_sha256`.
- **Source copy (round 2 R6)**: stream-copy the bundle once into quarantine while
  computing SHA-256, bounded memory; fetch only the quarantine copy, never re-read
  the original path.
- **GC/repack and launch staging (round 2 S3/S4/S5/S6)**: `git repack -a -d`
  followed by `git prune --expire=now`; three consecutive skipped GC runs alert;
  released-commit re-delivery stays refused (S5). **Owner ruling 2026-12-17
  (S6 adopted)**: the new store first launch keeps old versions — it enables
  delivery/readers/backup/fsck and pack consolidation (`git repack -a -d` only,
  no ref deletion or prune), while new-store 30-day release, ref deletion and GC
  are disabled and their code is deferred to a later explicit owner approval
  (never auto-enabled by repo size; sizes are still recorded and large growth
  reported). The old-store 30-day release and C1 skip rule continue unchanged;
  C2 remains reserved for the later enablement.
- **Same-project base authorization**: confirmed; keyed on State `project_id`
  (attempts/custody), never on run-level `run_isolation` ids. Unowned migrated
  artifacts stay in the old store. State exposes a project-scoped base list (most
  recent 40 present commits with metadata) so producers choose a base instead of
  guessing.
- **Release/GC/backup**: daily per-project release + GC/repack with pins included
  in the mark set and maintenance priority, periodic full fsck, backup with only
  release/GC paused (backend and deliveries may continue); M0/M5 measured numbers
  decide the compaction window. Present-row counts are measured at migration time
  (1,389 and 1,390 were both observed on 2026-12-17), never frozen. Implementation
  contract still fixes the exact delta JSON field name and base-discovery State
  read name during code review.
- **Round-3 GO constraints (C1-C3)**: C1 present custody row wins over release
  ledgers during coexistence and old-store release skips commits with present
  custody rows; C2 new-store release retains each project's newest present commit
  as a permanent base; C3 no-base over-cap error names the ancestor-bootstrap then
  delta remedy. Each has a test in acceptance 8.3 and 8.6.
