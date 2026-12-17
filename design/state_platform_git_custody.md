# Per-project platform Git custody for delivered candidates (design only)

Status: design proposal (revision 2, round-1 review findings incorporated), source
baseline `5b34e550b78cbdd1a21bb8e41bafe3df669964e3` (main after the interim 640 MiB
cap). This document changes no code and authorizes no migration, deletion, GC,
fsck enablement or offline compaction. Implementation starts only after reviewer
GO; migration, deletion and compaction each need separate owner approval.

## 1. Decision and scope

Replace the per-row SQLite payload store (`state_git_bundle_store`, raw keyframes
plus zstd-prefix deltas) with **one private bare Git repository per State
project**, owned by the State service. State keeps only identity, checksum,
custody and maintenance state in SQLite. A delivery may be a full bundle (still
accepted up to the current 640 MiB `MAX_BUNDLE_BYTES`) or a thin delta against an
authorized commit of the **same project** (delta file bounded to
`MAX_DELTA_BUNDLE_BYTES`); State stores only objects the project repository does
not already have. A delta is optional and becomes mandatory only when a full
bundle is too large or the producer chooses it.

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
2026-12-09) remains the release rule.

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

Measured state on 2026-12-17 (read-only queries on the live State DB):
`state_git_artifacts` has 4,143 rows = **1,389 present** + **2,754 released**
(matching the 2,754 release-ledger rows); 2,924 typed `state-db:` refs and 1,219
legacy absolute-path refs; every inline `bundle_bytes` length 0; 16 projects have
external `git-sha1` attempts; database file 133,067,546,624 B; `/home` free about
137 GiB after the interim measurement scratch was removed. The owner task brief
names 62 commits reported absent from one checked project repository; the
round-1 review did not prove no other copy exists anywhere, so they are the
first-priority export batch and every one is verified before its old row is
deleted. Migration and acceptance count **1,389 present** rows, not 4,143.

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
  `pack.threads=1`, `core.fsync=committed`;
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
  Only a project with a custody row for the commit may use it as a base or
  materialize it. `closure_sha256` is always the canonical closure digest (2.3);
  for a migrated old row `bundle_sha256` remains the historical recorded value and
  `closure_sha256` is computed once during export.
- Private `state_git_custody_intake(intake_id PK, project_id, commit_sha,
  base_commit_sha, kind, state, owner_pid, owner_pid_start, owner_boot_id,
  created_at, updated_at)`. `state` is
  `fetching`/`verified`/`promoting`/`committed`/`abandoned`. Process identity
  (`pid` + `/proc/<pid>/stat` starttime + kernel boot id) decides whether an intake
  is alive; `expires_at` alone is not used.
- Private `state_git_custody_pins(pin_id PK, project_id, base_commit_sha, ref_name,
  intake_id, created_at)`. Release planning excludes pinned commits; pins are also
  refs in the project repository so GC marks their closure.
- Private `state_git_custody_migration(project_id, commit_sha, phase, attempts,
  last_error, updated_at, PRIMARY KEY(project_id, commit_sha))` for resumable export.
- Private append-only ledger `state_git_custody_releases(bundle_sha256 PK,
  commit_sha, tree_sha, released_at, actor, rule)` with no-update/no-delete
  triggers, mirroring the old ledger's shape. Old `state_git_bundle_releases` is
  never modified. `bundle_release(conn, digest)` reads both ledgers (a digest lives
  in at most one because insert-once preserves an existing old row); public
  projection exposes only `bundle_sha256`, `commit_sha`, `released_at`, `rule`;
  `actor` and all new custody/intake/pin/maintenance tables are private and refused
  on untrusted connections.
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
platform custody row (or `released` from either ledger), with `legacy_cas_path:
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
  commits**; State stores only the objects the project repository lacks. A full
  bundle over 640 MiB is refused when a present base exists, with an error naming
  available bases and the delta requirement.
- Delta bundle: `path`, `sha256`, and declared `base_commit` — regular no-follow
  file bounded by `MAX_DELTA_BUNDLE_BYTES` (128 MiB initial value; freeze after
  implementation measurement). Delta is optional whenever a full bundle is within
  cap, and mandatory for a change whose full bundle exceeds cap.
- **Base discovery**: a project-scoped authenticated State read (for example
  `bundle_bases`; final action name in the implementation contract) returns the
  requesting project's present custody commits, newest first, bounded (the most
  recent 40 commits with `commit_sha`, `tree_sha`, `created_at` and parent edges;
  empty when none exist). It never lists another project's commits. The producer
  chooses a returned commit that is an ancestor of its candidate (or shares the
  most content, measured locally with a dry `pack-objects`) and declares it as
  `base_commit`; the driver guide tells producers to use this read. State validates
  the declared base is a present same-project custody commit. If the candidate's
  full bundle exceeds 640 MiB and all bases are released/absent (base listing
  empty), State accepts a **large bootstrap** through the same quarantine streaming
  path with no fixed bundle-size ceiling, bounded only by the configured disk-free
  floor and fixed Git timeout; it is stored as `intake_kind=bootstrap`. A project
  repository whose refs are all released is reclaimed by GC (section 5.2), so its
  disk footprint does not block the bootstrap. If a candidate is delivered again
  after its commit was released, see 3.2 (refused).

Bundle header validation before any promotion:

- Standard v2 bundle, exactly one head, which must be the candidate commit matching
  the reported artifact. No shallow/graft/alternates markers, no second head.
- One **or more** prerequisite lines (`-<oid>`). Every prerequisite must exist in
  the project repository and must be the declared base itself or an ancestor of
  the declared base (`git merge-base --is-ancestor <prereq> <base>`); merge commits
  with multiple prerequisites are therefore accepted, while any prerequisite
  outside the authorized base's ancestry is refused before promotion. No
  requirement that a delivered pack contain no object already reachable from the
  base: reverting a file legitimately resends an old blob; promotion removes
  duplicates by object id.
- For a delta, a prerequisite list may be empty only if the candidate closure is
  fully contained in the base closure except for new objects? (A thin bundle
  against an unrelated base may still carry all needed objects.) State never
  requires the producer to resend base objects; objects already in the project
  repository are skipped at promotion.
- Reconstructed snapshot size is not capped in SQLite or Python memory (cap on the
  delivered delta file only); verification streams through Git commands with the
  existing fixed timeouts, and a disk-free preflight checks the project custody
  filesystem has room for quarantine objects plus the configured free-space floor
  before fetching.

### 3.2 Quarantine intake, promotion and crash-safe ordering

Per-project lock: `<project-repo>/aitelier.lock`, an `fcntl.flock`. Read-only
verification holds a shared lock (so GC/repack cannot delete packs under it);
ref/promotion/repair/GC mutate under an exclusive lock. Lock ordering rule: repo
lock is acquired **before** any SQLite write transaction that inserts a present
row or deletes a ref; no path holds the SQLite write lock while acquiring the repo
lock, so the two cannot deadlock. SQLite write locks are never held across Git,
hashing, normalization or quarantine work.

1. **Admission (short DB tx, no Git)**: validate descriptor shape/digest/size;
   resolve declared base within the requester's project (uniform refusal for
   unknown/foreign/released/malformed base — no Git command, no side effect, same
   text and timing class as an absent id); insert `state_git_custody_intake`
   (`fetching`, owner pid+starttime+boot id, kind) and, if a base is used, a pin
   row; commit. If any pin cannot be inserted because the base is released,
   refuse. Release planning skips pinned commits, so the base cannot be released
   while the pin row exists.
2. **Pin ref**: under the project repo exclusive lock, create
   `refs/aitelier/pins/<pin_id>/<base>` (if absent) and release the lock; on any
   subsequent failure remove it in cleanup. This ref keeps base objects marked
   during GC.
3. **Quarantine (outside the project repo, shared project repo lock)**: create a
   temporary private bare quarantine directory
   `~/.AItelier/state-git-custody/quarantine/<intake_id>/` on the same filesystem,
   with the **own project repository's objects as a read-only alternate** (no other
   project is reachable). Fetch/index the bundle into quarantine with
   `transfer.fsckObjects=true` and `fetch.fsckObjects=true` (new objects are checked
   on entry); parse the bundle header and validate prerequisites (3.1). Verify:
   - `git rev-parse <commit>^{commit}` equals the reported artifact and
     `<commit>^{tree}` equals the verified tree;
   - `git rev-list --objects --missing=print <commit>` lists no missing object
     (closure complete through quarantine + own project alternate); only
     commit/tree/blob objects; submodule gitlinks are not fetched;
   - compute the canonical closure digest (2.3) and compare with the tree/closure
     of any existing artifact or custody row (conflict refuses and rolls back);
   - **no per-delivery full-repository `git fsck`**: `git fsck <commit>` scans
     unrelated objects and would make every delivery cost grow with repository
     size (an unrelated corrupt loose object makes it fail); incoming-object
     fsckObjects plus reachability/missing check is the delivery check. Full
     repository fsck is scheduled (section 5.2 / M9).
   Any failure deletes the quarantine directory, marks the intake failed, clears
   the pin, and leaves the project repository and its objects untouched.
4. **Promote only missing objects (exclusive project repo lock)**: re-check the
   intake row is still live/owned and the project/commit is not released. Compute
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
   if absent, verify an existing artifact's tree and closure digest and do not
   rewrite it, insert/verify `state_git_custody` (present) and `state_git_projects`,
   insert the external observation and event, mark intake `committed`; commit.
   Because every writer that creates a present row or deletes a ref does so under
   this same exclusive repo lock, a recovery sweep cannot delete a ref between
   another writer's ref acceptance and DB commit (M8 race). Release the repo lock,
   then delete the quarantine directory, pin ref and intake/pin rows in short
   operations. All payload work was outside the SQLite write lock, so its hold is
   a few small rows: must-fix acceptance for `iss-a1992687d3874b1e` is measured
   under 10 s with a near-real-size candidate (500–640 MiB fixture and production
   sample).

6. **Crash recovery and races**:
   - **Process liveness**: an intake is live only if its recorded
     `owner_pid`, `/proc/<pid>/stat` starttime and kernel boot id still match a
     running process (startup after a backend restart marks all old-process intakes
     dead immediately). A timeout/`expires_at` alone never declares an intake dead.
   - **Dead intake recovery** runs under the project repo exclusive lock. Fresh DB
     read: if a present custody row exists for (project, commit), keep the final
     ref and clean only quarantine/pin/intake rows. If another live intake (by
     process identity) exists for (project, commit), leave the final ref for it.
     Only if neither a present row nor another live intake exists, and after
     re-reading DB while holding the exclusive lock, delete the final ref (a tiny
     `update-ref`; the lock prevents a concurrent present-row commit), remove
     quarantine/pin, mark intake `abandoned`. If the process dies after final ref
     before DB commit, this removes the orphan ref; if it dies after DB commit
     before cleanup, the present row keeps the ref. Crash after ref deletion before
     marking abandoned repeats idempotently.
   - **Released commit re-delivery**: if the artifact has a release row in either
     ledger or a released custody row, intake refuses before any Git work with one
     explicit `commit_released` refusal and no side effects. Released bytes never
     silently reappear and the old row is never returned as if present; the
     producer must submit a new commit. A **present** artifact whose project repo
     lost/corrupted objects may be repaired by an exact re-delivery of the same
     commit (`intake_kind=repair`, verified tree/closure, objects promoted missing)
     because it is not released.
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
- Base resolution and materialization require a `state_git_custody` row for the
  requesting State `project_id`. A producer cannot name another project's commit
  as base: lookup is scoped by project id and unknown, foreign, released and
  malformed ids return one uniform refusal with no Git command, ref change or
  timing branch distinguishing "exists elsewhere" from "absent". Base listing
  (3.1) returns only the requester's project commits. Project authorization uses
  State project ids from attempts/custody; run-level `run_isolation` identifiers
  are never compared with or used as project ids.
- Prerequisites are validated against the declared same-project base's ancestry
  within the project repository; extra prerequisites, multiple heads, unrelated
  refs or objects missing from the project repository/base ancestry are refused
  before promotion. Duplicate objects already present (reverted file) are allowed
  and deduplicated on promotion.
- Materialization is incremental (M5): fetch the exact commit directly from the
  project's platform repository into the destination project repository through
  its ref (`git fetch --no-tags --no-recurse-submodules <project-platform-repo>
  refs/aitelier/custody/<commit>:refs/aitelier/artifacts/<commit>`), so Git sends
  only objects the destination lacks. Verify commit/tree and closure connectivity
  (`git rev-list --objects --missing=print <commit>` clean) in the destination,
  preserving the existing destination contract. Do not build a complete temporary
  bundle/repo or repack the whole closure per materialization (two full passes and
  a 120 s timeout problem for large repositories). Never mirror the platform
  repository or fetch all its refs, so no other commit/ref is exposed. A project
  cannot materialize a commit it has no custody row for (legacy rows keep today's
  behavior for backward compatibility; new custody rows enforce the row).
- Privacy: all new tables (`state_git_projects`, `state_git_custody`,
  `state_git_custody_intake`, `state_git_custody_pins`,
  `state_git_custody_migration`, `state_git_custody_releases`, `state_git_gc_runs`,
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
   released/missing refusals and refuse foreign/unassigned commits uniformly.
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
base, take-effect base request) plus the new pins class. In one DB write
transaction the release appends the new ledger row (`released_at`, `actor`, `rule`)
and marks the custody row(s) `released`; readers immediately refuse with the
released refusal. After commit, under each affected project's exclusive repo lock,
re-check no present custody row, no live intake and released state for that
(project, commit), then delete `refs/aitelier/custody/<commit>`. A crash between
ledger commit and ref deletion leaves a ref with no present custody row; the
maintenance step retries deletion under the same check; readers already refuse.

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
3. Run `git repack -Ad` (repack reachable objects into one pack and delete
   redundant packs; unreachable packed objects are dropped to loose) followed by
   `git prune --expire=now` (delete the loose unreachable objects). Verify with
   `git count-objects -v` (`count`, `in-pack`, `size-pack`), `du` and a read
   check of every present ref (`rev-list --objects --missing=print` clean). The
   round-1 measurement showed `repack -Ad` + `prune --expire=now` shrinks the
   repository to zero when no refs remain, while `git prune` alone does not.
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
   `state_git_gc_runs`.
5. Record before/after object counts and bytes, reclaimed bytes, peak RSS, time and
   result in `state_git_gc_runs`; log success/failure and alert on failure. The
   release ledger records logical release only; physical reclamation is reported
   by GC accounting, never claimed by an immutable release row.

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
promotes missing objects; (d) released artifacts stay released (re-delivery
refused; old ledger immutable). The old-store 30-day unit keeps running; its
release pass calls both old and new release paths until the old store is empty.

## 6. Migration (separate owner approval)

Source of truth is the State DB, never a project repository. Only **1,389
present** artifacts need export (the other 2,754 are released and need no bytes);
the 62 commits reported absent from one checked project repository are the
first-priority export batch and are verified individually (they are not assumed
to exist nowhere else). Project ownership is derived from State project ids on
attempts/evidence/receipts/history links; run_isolation run ids are never used. An
artifact with no owning State project is not exported to any project repository and
stays in the old store (not deleted at M5) until mapped.

- **M0 — inventory/dry-run (no writes)**: list each of the 1,389 present artifacts,
  its owning State projects, legacy vs typed ref shape, the 62 priority list, and
  a disk/time projection from a sampled export rehearsal. Verify
  `load_stored_bundle` succeeds and old digest matches for sampled rows; fail
  closed on any digest mismatch (list the row, do not export corrupt bytes). Measure
  the migration disk peak on a copy.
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
  `SIGKILL` at any point resumes pending rows; old store untouched. Pause
  old-store release while the migration marker is set. Exit criterion: every owned
  present row has verified per-project protected ref/closure/custody; previously
  released rows need no export; unowned rows are listed for manual mapping.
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
  new platform rows, both stores) before M5. Full bundles remain accepted, so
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
  platform repositories stay as verified copies.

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

Ordering rationale: a DB present row is committed only after its Git objects/ref
are durable, so DB snapshot first then repo snapshot guarantees every present row
in the DB snapshot has its ref and objects in the repo snapshot as long as release
and GC are paused. (A quiesced full-stop backup is also valid.) Restore
verification: open the restored DB, for every present custody row verify the
project repo/ref exists, commit/tree match, closure is complete (missing check;
full fsck on restore) and closure checksum matches; a missing/corrupt ref refuses
that commit by name and never silently falls back. Historical old rows remain
self-contained in the DB backup (inline bytes or old store). `core/state_schema_setup.py`
requires a backend restart after replacing a DB file in place; the restore runbook
says so. The retention reaper's delete patterns must exclude the custody root.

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
   by another present commit keeps it; (f) process death detected by pid/starttime/
   boot id (not expiry) cleans dead quarantine/final refs only when no present row
   and no live intake exists. After every restart: no reader-visible false custody,
   every present row materializes to its exact tree, released commits refuse with
   `released`, shared objects survive.
3. **Bundle contract and cap**: full bundle ≤640 MiB accepted even when the
   project has present commits and stores only missing objects; delta ≤128 MiB
   accepted; full bundle >640 MiB with a present base refused; merge commit with
   multiple prerequisites accepted; revert that resends an old blob accepted and
   deduplicated (blob stored once); extra prerequisite outside declared base's
   ancestry, second head, shallow/graft/alternates refused; real `pack-objects
   --thin` producer accepted; base from another project refused; large bootstrap
   (no present base) accepted through streaming quarantine; re-delivery same commit
   after a Git version change produces the same closure digest and is idempotent;
   re-delivery of a released commit refuses with `commit_released` and no bytes
   return.
4. **Per-project isolation (M1 overreach)**: project B's bundle naming a blob/tree
   that exists only in project A's repository is refused in B's quarantine
   (missing object); cross-project base refusal is text/timing/side-effect
   identical to a random 40-hex commit; project B cannot materialize A's commit;
   unowned migrated commit cannot be materialized; anonymous/unopened read
   refused; public projection returns no new private column; canary tests cover
   all new private tables; project authorization never uses `run_isolation` ids.
5. **GC/repack**: after release ref deletion plus `git repack -Ad` and `git prune
   --expire=now`, `count-objects -v` `size-pack`/`in-pack` and on-disk `du` actually
   shrink (a packed unreachable object disappears), while a shared object still
   reached by a present commit survives; pins keep their base closure; maintenance
   runs and completes while pins are non-empty and makes waiting promotions queue
   behind it; measure peak RSS, temp disk, wall time and longest delivery lock
   wait; record before/after bytes in GC accounting.
6. **Retention/release**: 30-day rule selects only rows with no live consumer;
   pinned/in-flight/receipt-covered rows excluded; release marks custody released
   and refuses materialization with the released message; ledger append is
   immutable and public projection hides actor; refs deleted after ledger; old and
   new ledgers both read; released re-delivery refused.
7. **Migration**: 1,389 present rows inventoried (4,143 total = 1,389 present +
   2,754 released); 62 priority commits exported and verified; oldest→newest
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
   it, records failure/alerts; materialization of the corrupt commit refuses by
   name; recovery from backup pair (or exact repair re-delivery while present)
   restores it; released commit remains refused.
9. **Backup/restore**: with release and GC paused (backend running, deliveries
   continuing), DB backup first then per-project repo snapshots; restore all
   present rows and materialize one; a DB backup missing the repo snapshot refuses
   affected commits by name; ordering rule tested; restore requires restart.

## 9. Staged rollout and reversibility

| step | change | rollback |
|---|---|---|
| 0 | this design only; reviewer GO first | none needed |
| 1 | additive schema + per-project repo module behind flag off | previous code ignores new objects |
| 2 | M2 export oldest→newest to per-project repos, old path authoritative, no old deletion | flag off; old store untouched; new rows/repos dormant |
| 3 | dual reads, writer still old | flag off |
| 4 | writer switch to per-project platform custody + M4 catch-up export + full re-verification of all present rows | flag off (new code reads both); old binary needs reverse export / zero new rows; full bundles stay accepted so producers need not change on switch day |
| 5 | old-store deletion + offline compaction (separate owner approval) | pre-migration DB backup + per-project repo snapshots |

Each step has its own acceptance measurement above before the next; migration,
deletion, GC enablement and offline compaction are not started under this design's
GO alone. Daily GC/repack and full fsck are enabled only after their measurements
in 8.5/8.8 are recorded.

## 10. Decisions recorded from review round 1

- **Delta cap**: 128 MiB initial `MAX_DELTA_BUNDLE_BYTES` (accepted by the
  reviewer). Full bundles remain accepted up to the current 640 MiB
  `MAX_BUNDLE_BYTES` even when a project has present commits; a full bundle over
  cap with a present base requires a delta. State exposes a project-scoped base
  list (most recent 40 present commits with metadata) so producers can choose a
  good base instead of guessing; with no present base a larger bootstrap is
  accepted through streaming quarantine bounded by the disk floor and Git timeout.
- **`bundle_sha256`**: new rows use the Git-version-independent closure manifest
  digest and `state-git:closure:sha256:` typed ref; `platform_git_repo` label
  agreed; old rows and ledgers preserved; legacy normalized-bundle digest verified
  once at migration, never recomputed.
- **Same-project base authorization**: confirmed; keyed on State `project_id`
  (attempts/custody), never on run-level `run_isolation` ids. Unowned migrated
  artifacts stay in the old store.
- **Release/GC/backup**: daily per-project release + GC/repack with pins included
  in the mark set and maintenance priority, periodic full fsck, backup with only
  release/GC paused (backend and deliveries may continue); M0/M5 measured numbers
  decide the compaction window. Implementation contract still fixes the exact
  delta JSON field name and base-discovery State read name during code review.
