"""Atomic, preserving upgrades of the attempt tables.

Two upgrades need a SQLite table REBUILD (a CHECK constraint cannot be altered
in place): the original NOT NULL workflow/execution-project columns
(executor-neutral attempts), and the multi-driver P3 terminal status
``abandoned`` on ``state_attempts`` and ``state_external_owners``
(design/multi-driver-coop.md §4.4, §9.2). A rebuild copies every existing row
column-for-column, keeps the autoincrement high-water mark, recreates every
index and trigger that hung off the table, verifies counts and foreign keys,
and runs inside one write transaction; corrupt or partial input fails without
touching the original rows. Referenced evidence and immutable receipts stay
byte-for-byte intact. No production path is resolved.

The upgrade gate runs once per process per database file
(``core.state_schema_setup``); after that every StateService - one per MCP/REST
request, reads included - asks ``initialize(..., references_only=True)`` only
for the foreign-key verdict below. The full gate's ``_current`` answers from one
read transaction. One upgrade is neither additive
nor a rebuild: the bundle store's DELETE guard was unconditional and is now
narrowed to "refuse unless a release row names this digest"
(``_store_delete_guard_stale``/``_replace_store_delete_guard``), which
``CREATE TRIGGER IF NOT EXISTS`` cannot do - and a database that kept the old
body would refuse every release while the code believed the ledger was the
door. Everything in that answer is a handful of catalog reads except the
attempt foreign-key pass, so that pass -
and only that pass - may be reused for a bounded window (iss-5de9f15b64f54027);
``_ForeignKeyScanMemo`` below says what identifies the file, what ends the
window early, and within what bound corruption still reaches the loud path.
"""
from __future__ import annotations
import os
import re
import sqlite3
import threading
import time
from core.off_loop_sqlite import close_connection
from core.state_bundle_limits import MAX_BUNDLE_BYTES
from core.state_schema_migration import add_column_if_missing

ATTEMPT_TABLE = """
CREATE TABLE {name} (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL, node_key TEXT NOT NULL, node_revision INTEGER NOT NULL,
    contract_hash TEXT NOT NULL, dependency_snapshot TEXT NOT NULL, context_json TEXT NOT NULL,
    request_key TEXT NOT NULL, request_hash TEXT NOT NULL, workflow TEXT,
    execution_project_id TEXT UNIQUE, run_id TEXT UNIQUE,
    graph_version INTEGER, graph_digest TEXT,
    status TEXT NOT NULL CHECK(status IN ('reserved','launching','running','paused','unknown','candidate','failed','superseded','abandoned')),
    artifact_ref TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    execution_kind TEXT NOT NULL DEFAULT 'skillflow' CHECK(execution_kind IN ('skillflow','external')),
    harness TEXT, external_id TEXT, reporting_actor TEXT,
    observation_version INTEGER NOT NULL DEFAULT 0 CHECK(observation_version >= 0),
    artifact_kind TEXT CHECK(artifact_kind IN ('git-sha1','sha256')),
    terminal_observation_id TEXT,
    abandon_kind TEXT CHECK(abandon_kind IN ('confirmed_stopped','unknown')),
    owner_driver_id TEXT,
    owner_fence INTEGER NOT NULL DEFAULT 0,
    lease_expires_at TEXT,
    last_heartbeat_at TEXT,
    UNIQUE(project_id,node_key,request_key),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key),
    CHECK ((execution_kind='skillflow' AND workflow IS NOT NULL AND execution_project_id IS NOT NULL
            AND harness IS NULL AND external_id IS NULL AND reporting_actor IS NULL)
        OR (execution_kind='external' AND workflow IS NULL AND execution_project_id IS NULL
            AND run_id IS NULL AND graph_version IS NULL AND graph_digest IS NULL
            AND harness IS NOT NULL AND external_id IS NOT NULL AND reporting_actor IS NOT NULL))
)
"""

LEASE_COLUMNS = (
    ('owner_driver_id', 'TEXT'),
    ('owner_fence', 'INTEGER NOT NULL DEFAULT 0'),
    ('lease_expires_at', 'TEXT'),
    ('last_heartbeat_at', 'TEXT'),
)

OWNERS_TABLE = """
CREATE TABLE {name} (
    attempt_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, node_key TEXT NOT NULL,
    harness TEXT NOT NULL, external_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','paused','unknown','settled','abandoned')),
    admitted_at TEXT NOT NULL, updated_at TEXT NOT NULL, settled_at TEXT,
    FOREIGN KEY(attempt_id) REFERENCES state_attempts(attempt_id)
)
"""

# Additive schema for the default-off per-project platform Git custody store
# (design/state_platform_git_custody.md section 2.2). The tables are created by
# State initialization so the privacy classification and canary tests can see
# them; nothing creates a custody repository or writes a custody row while the
# feature flag in core.state_git_custody is unset/disabled, and old readers
# ignore these tables. Every object is IF NOT EXISTS, so re-running
# initialization is idempotent and leaves the existing artifact/release tables
# and their triggers untouched.
GIT_CUSTODY_SCHEMA = """
CREATE TABLE IF NOT EXISTS state_git_projects (
    project_id TEXT PRIMARY KEY
        CHECK(typeof(project_id)='text' AND length(project_id)>0),
    repo_key TEXT NOT NULL UNIQUE
        CHECK(typeof(repo_key)='text' AND length(repo_key) BETWEEN 1 AND 128
              AND repo_key GLOB '[A-Za-z0-9]*'
              AND repo_key NOT GLOB '*[^A-Za-z0-9_-]*'),
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS state_git_projects_immutable
BEFORE UPDATE ON state_git_projects
WHEN NEW.project_id IS NOT OLD.project_id
  OR NEW.repo_key IS NOT OLD.repo_key
  OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT,'project custody mappings are immutable'); END;
CREATE TRIGGER IF NOT EXISTS state_git_projects_insert_once
BEFORE INSERT ON state_git_projects
WHEN EXISTS (
    SELECT 1 FROM state_git_projects p
    WHERE (p.project_id IS NEW.project_id
           AND (p.repo_key IS NOT NEW.repo_key OR p.created_at IS NOT NEW.created_at))
       OR (p.repo_key IS NEW.repo_key AND p.project_id IS NOT NEW.project_id))
BEGIN SELECT RAISE(ABORT,'project custody mappings are insert-once'); END;
CREATE TRIGGER IF NOT EXISTS state_git_projects_no_delete
BEFORE DELETE ON state_git_projects
BEGIN SELECT RAISE(ABORT,'project custody mappings are never deleted'); END;
CREATE TABLE IF NOT EXISTS state_git_custody (
    project_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL
        CHECK(length(commit_sha)=40 AND commit_sha NOT GLOB '*[^0-9a-f]*'),
    tree_sha TEXT NOT NULL
        CHECK(length(tree_sha)=40 AND tree_sha NOT GLOB '*[^0-9a-f]*'),
    bundle_sha256 TEXT NOT NULL
        CHECK(length(bundle_sha256)=64 AND bundle_sha256 NOT GLOB '*[^0-9a-f]*'),
    closure_sha256 TEXT NOT NULL
        CHECK(length(closure_sha256)=64 AND closure_sha256 NOT GLOB '*[^0-9a-f]*'),
    intake_kind TEXT NOT NULL
        CHECK(intake_kind IN ('bootstrap','delta','migrated','repair')),
    base_commit_sha TEXT
        CHECK(base_commit_sha IS NULL OR (length(base_commit_sha)=40
              AND base_commit_sha NOT GLOB '*[^0-9a-f]*')),
    ref_name TEXT NOT NULL CHECK(ref_name='refs/aitelier/custody/' || commit_sha),
    state TEXT NOT NULL CHECK(state IN ('present','released')),
    created_at TEXT NOT NULL,
    released_at TEXT,
    PRIMARY KEY(project_id, commit_sha),
    CHECK((state='present' AND released_at IS NULL)
          OR (state='released' AND released_at IS NOT NULL)),
    CHECK(intake_kind<>'delta'
          OR (base_commit_sha IS NOT NULL AND base_commit_sha<>commit_sha))
);
CREATE INDEX IF NOT EXISTS state_git_custody_project_state
ON state_git_custody(project_id, state, created_at);
CREATE INDEX IF NOT EXISTS state_git_custody_commit ON state_git_custody(commit_sha);
CREATE TRIGGER IF NOT EXISTS state_git_custody_delta_base_present
BEFORE INSERT ON state_git_custody
WHEN NEW.intake_kind='delta' AND NOT EXISTS (
    SELECT 1 FROM state_git_custody b
    WHERE b.project_id=NEW.project_id AND b.commit_sha=NEW.base_commit_sha
      AND b.state='present')
BEGIN SELECT RAISE(ABORT,'a delta base must be a present same-project custody commit'); END;
CREATE TRIGGER IF NOT EXISTS state_git_custody_delta_base_update
BEFORE UPDATE OF intake_kind, base_commit_sha, project_id ON state_git_custody
WHEN NEW.intake_kind='delta' AND NOT EXISTS (
    SELECT 1 FROM state_git_custody b
    WHERE b.project_id=NEW.project_id AND b.commit_sha=NEW.base_commit_sha
      AND b.state='present')
BEGIN SELECT RAISE(ABORT,'a delta base must be a present same-project custody commit'); END;
CREATE TRIGGER IF NOT EXISTS state_git_custody_immutable_update
BEFORE UPDATE ON state_git_custody
WHEN NEW.project_id IS NOT OLD.project_id
  OR NEW.commit_sha IS NOT OLD.commit_sha
  OR NEW.tree_sha IS NOT OLD.tree_sha
  OR NEW.bundle_sha256 IS NOT OLD.bundle_sha256
  OR NEW.closure_sha256 IS NOT OLD.closure_sha256
  OR NEW.intake_kind IS NOT OLD.intake_kind
  OR NEW.base_commit_sha IS NOT OLD.base_commit_sha
  OR NEW.ref_name IS NOT OLD.ref_name
  OR NEW.created_at IS NOT OLD.created_at
  OR NOT (OLD.state='present' AND NEW.state='released'
          AND OLD.released_at IS NULL AND NEW.released_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'custody rows are immutable except present-to-released'); END;
CREATE TRIGGER IF NOT EXISTS state_git_custody_insert_once
BEFORE INSERT ON state_git_custody
WHEN EXISTS (
    SELECT 1 FROM state_git_custody c
    WHERE c.project_id IS NEW.project_id AND c.commit_sha IS NEW.commit_sha
      AND (c.tree_sha IS NOT NEW.tree_sha
           OR c.bundle_sha256 IS NOT NEW.bundle_sha256
           OR c.closure_sha256 IS NOT NEW.closure_sha256
           OR c.intake_kind IS NOT NEW.intake_kind
           OR c.base_commit_sha IS NOT NEW.base_commit_sha
           OR c.ref_name IS NOT NEW.ref_name
           OR c.state IS NOT NEW.state
           OR c.created_at IS NOT NEW.created_at
           OR c.released_at IS NOT NEW.released_at))
BEGIN SELECT RAISE(ABORT,'custody rows are insert-once and immutable'); END;
CREATE TRIGGER IF NOT EXISTS state_git_custody_no_delete
BEFORE DELETE ON state_git_custody
BEGIN SELECT RAISE(ABORT,'custody rows are never deleted'); END;
CREATE TABLE IF NOT EXISTS state_git_custody_intake (
    intake_id TEXT PRIMARY KEY
        CHECK(typeof(intake_id)='text' AND length(intake_id)>0),
    project_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL
        CHECK(length(commit_sha)=40 AND commit_sha NOT GLOB '*[^0-9a-f]*'),
    base_commit_sha TEXT
        CHECK(base_commit_sha IS NULL OR (length(base_commit_sha)=40
              AND base_commit_sha NOT GLOB '*[^0-9a-f]*')),
    kind TEXT NOT NULL CHECK(kind IN ('bootstrap','delta','migrated','repair')),
    state TEXT NOT NULL
        CHECK(state IN ('fetching','verified','promoting','committed','abandoned')),
    quarantine_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK(kind<>'delta'
          OR (base_commit_sha IS NOT NULL AND base_commit_sha<>commit_sha))
);
CREATE INDEX IF NOT EXISTS state_git_custody_intake_lookup
ON state_git_custody_intake(project_id, commit_sha, state);
CREATE TABLE IF NOT EXISTS state_git_custody_pins (
    pin_id TEXT PRIMARY KEY
        CHECK(typeof(pin_id)='text' AND length(pin_id) BETWEEN 1 AND 128
              AND pin_id GLOB '[A-Za-z0-9]*'
              AND pin_id NOT GLOB '*[^A-Za-z0-9._-]*'
              AND pin_id NOT LIKE '%..%'),
    project_id TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL
        CHECK(length(base_commit_sha)=40 AND base_commit_sha NOT GLOB '*[^0-9a-f]*'),
    ref_name TEXT NOT NULL
        CHECK(ref_name='refs/aitelier/pins/' || pin_id || '/' || base_commit_sha),
    intake_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS state_git_custody_pins_project
ON state_git_custody_pins(project_id, base_commit_sha);
CREATE TABLE IF NOT EXISTS state_git_custody_migration (
    project_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL
        CHECK(length(commit_sha)=40 AND commit_sha NOT GLOB '*[^0-9a-f]*'),
    phase TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(attempts)='integer' AND attempts >= 0),
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id, commit_sha)
);
CREATE TABLE IF NOT EXISTS state_git_custody_migration_marker (
    marker_id INTEGER PRIMARY KEY CHECK(marker_id = 1),
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    set_at TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_reason TEXT NOT NULL,
    cleared_at TEXT,
    cleared_by TEXT,
    CHECK((active=1 AND cleared_at IS NULL AND cleared_by IS NULL)
          OR (active=0 AND cleared_at IS NOT NULL AND cleared_by IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS state_git_custody_maintenance_gate (
    gate_id INTEGER PRIMARY KEY CHECK(gate_id = 1),
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    set_at TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_reason TEXT NOT NULL,
    cleared_at TEXT,
    cleared_by TEXT,
    CHECK((active=1 AND cleared_at IS NULL AND cleared_by IS NULL)
          OR (active=0 AND cleared_at IS NOT NULL AND cleared_by IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS state_git_custody_releases (
    bundle_sha256 TEXT PRIMARY KEY
        CHECK(length(bundle_sha256)=64 AND bundle_sha256 NOT GLOB '*[^0-9a-f]*'),
    commit_sha TEXT NOT NULL
        CHECK(length(commit_sha)=40 AND commit_sha NOT GLOB '*[^0-9a-f]*'),
    tree_sha TEXT NOT NULL
        CHECK(length(tree_sha)=40 AND tree_sha NOT GLOB '*[^0-9a-f]*'),
    released_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    rule TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS state_git_custody_releases_commit
ON state_git_custody_releases(commit_sha);
CREATE TRIGGER IF NOT EXISTS state_git_custody_releases_no_update
BEFORE UPDATE ON state_git_custody_releases
BEGIN SELECT RAISE(ABORT,'release records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_git_custody_releases_no_delete
BEFORE DELETE ON state_git_custody_releases
BEGIN SELECT RAISE(ABORT,'release records are append-only'); END;
CREATE TABLE IF NOT EXISTS state_git_gc_runs (
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    packs_before INTEGER CHECK(packs_before IS NULL OR packs_before >= 0),
    packs_after INTEGER CHECK(packs_after IS NULL OR packs_after >= 0),
    object_count_before INTEGER CHECK(object_count_before IS NULL OR object_count_before >= 0),
    object_count_after INTEGER CHECK(object_count_after IS NULL OR object_count_after >= 0),
    object_bytes_before INTEGER CHECK(object_bytes_before IS NULL OR object_bytes_before >= 0),
    object_bytes_after INTEGER CHECK(object_bytes_after IS NULL OR object_bytes_after >= 0),
    reclaimed_bytes INTEGER CHECK(reclaimed_bytes IS NULL OR reclaimed_bytes >= 0),
    peak_rss_bytes INTEGER CHECK(peak_rss_bytes IS NULL OR peak_rss_bytes >= 0),
    result TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY(project_id, run_id)
);
CREATE INDEX IF NOT EXISTS state_git_gc_runs_started
ON state_git_gc_runs(project_id, started_at);
CREATE TABLE IF NOT EXISTS state_git_fsck_runs (
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    ok INTEGER NOT NULL CHECK(ok IN (0,1)),
    errors INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(errors)='integer' AND errors >= 0),
    object_count INTEGER NOT NULL
        CHECK(typeof(object_count)='integer' AND object_count >= 0),
    object_bytes INTEGER NOT NULL
        CHECK(typeof(object_bytes)='integer' AND object_bytes >= 0),
    PRIMARY KEY(project_id, run_id)
);
CREATE INDEX IF NOT EXISTS state_git_fsck_runs_checked
ON state_git_fsck_runs(project_id, checked_at);
"""

EXTRA_SCHEMA = f"""
CREATE INDEX IF NOT EXISTS state_attempts_executor_key ON state_attempts(execution_kind,attempt_id);
CREATE INDEX IF NOT EXISTS state_acceptances_attempt_key ON state_acceptances(attempt_id);
CREATE INDEX IF NOT EXISTS state_acceptances_artifact_ref ON state_acceptances(artifact_ref,created_at);
CREATE INDEX IF NOT EXISTS state_attempts_artifact_ref ON state_attempts(artifact_ref,status);
CREATE TABLE IF NOT EXISTS state_git_artifacts (
    commit_sha TEXT PRIMARY KEY, tree_sha TEXT NOT NULL,
    bundle_sha256 TEXT NOT NULL, retained_ref TEXT NOT NULL,
    bundle_bytes BLOB NOT NULL, created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS state_git_artifacts_no_update
BEFORE UPDATE ON state_git_artifacts
BEGIN SELECT RAISE(ABORT,'recoverable Git artifacts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS state_git_artifacts_no_delete
BEFORE DELETE ON state_git_artifacts
BEGIN SELECT RAISE(ABORT,'recoverable Git artifacts are retained'); END;
CREATE TABLE IF NOT EXISTS state_git_bundle_store (
    bundle_sha256 TEXT PRIMARY KEY
        CHECK(length(bundle_sha256)=64 AND bundle_sha256 NOT GLOB '*[^0-9a-f]*'),
    codec TEXT NOT NULL CHECK(codec IN ('raw','zstd-prefix')),
    base_sha256 TEXT REFERENCES state_git_bundle_store(bundle_sha256),
    raw_size INTEGER NOT NULL
        CHECK(typeof(raw_size)='integer' AND raw_size > 0 AND raw_size <= {MAX_BUNDLE_BYTES}),
    payload BLOB NOT NULL CHECK(typeof(payload)='blob'), created_at TEXT NOT NULL,
    CHECK ((codec='raw' AND base_sha256 IS NULL)
        OR (codec='zstd-prefix' AND base_sha256 IS NOT NULL AND base_sha256 <> bundle_sha256))
);
CREATE INDEX IF NOT EXISTS state_git_bundle_store_base ON state_git_bundle_store(base_sha256);
CREATE TRIGGER IF NOT EXISTS state_git_bundle_store_depth_one
BEFORE INSERT ON state_git_bundle_store
WHEN NEW.codec<>'raw' AND NOT EXISTS (SELECT 1 FROM state_git_bundle_store
    WHERE bundle_sha256=NEW.base_sha256 AND codec='raw')
BEGIN SELECT RAISE(ABORT,'a Git bundle delta base must be a stored raw keyframe'); END;
CREATE TRIGGER IF NOT EXISTS state_git_bundle_store_no_update
BEFORE UPDATE ON state_git_bundle_store
BEGIN SELECT RAISE(ABORT,'retained Git bundle bytes are immutable'); END;
CREATE TABLE IF NOT EXISTS state_git_bundle_releases (
    bundle_sha256 TEXT PRIMARY KEY
        CHECK(length(bundle_sha256)=64 AND bundle_sha256 NOT GLOB '*[^0-9a-f]*'),
    commit_sha TEXT NOT NULL,
    codec TEXT NOT NULL CHECK(codec IN ('raw','zstd-prefix')),
    base_sha256 TEXT,
    raw_size INTEGER NOT NULL CHECK(raw_size > 0),
    payload_bytes INTEGER NOT NULL CHECK(payload_bytes > 0),
    released_at TEXT NOT NULL, actor TEXT NOT NULL, rule TEXT NOT NULL,
    rows_before INTEGER NOT NULL, payload_before INTEGER NOT NULL,
    rows_after INTEGER NOT NULL, payload_after INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS state_git_bundle_releases_commit
ON state_git_bundle_releases(commit_sha);
CREATE TRIGGER IF NOT EXISTS state_git_bundle_releases_no_update
BEFORE UPDATE ON state_git_bundle_releases
BEGIN SELECT RAISE(ABORT,'release records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_git_bundle_releases_no_delete
BEFORE DELETE ON state_git_bundle_releases
BEGIN SELECT RAISE(ABORT,'release records are append-only'); END;
CREATE TABLE IF NOT EXISTS state_git_bundle_retirements (
    bundle_sha256 TEXT PRIMARY KEY
        CHECK(length(bundle_sha256)=64 AND bundle_sha256 NOT GLOB '*[^0-9a-f]*'),
    commit_sha TEXT NOT NULL,
    custody_projects TEXT NOT NULL CHECK(length(custody_projects) > 0),
    codec TEXT NOT NULL CHECK(codec IN ('raw','zstd-prefix')),
    base_sha256 TEXT,
    raw_size INTEGER NOT NULL CHECK(raw_size > 0),
    payload_bytes INTEGER NOT NULL CHECK(payload_bytes > 0),
    retired_at TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS state_git_bundle_retirements_no_update
BEFORE UPDATE ON state_git_bundle_retirements
BEGIN SELECT RAISE(ABORT,'retirement records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_git_bundle_retirements_no_delete
BEFORE DELETE ON state_git_bundle_retirements
BEGIN SELECT RAISE(ABORT,'retirement records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_git_bundle_store_no_delete
BEFORE DELETE ON state_git_bundle_store
WHEN NOT EXISTS (SELECT 1 FROM state_git_bundle_releases r WHERE r.bundle_sha256=OLD.bundle_sha256)
BEGIN SELECT RAISE(ABORT,'retained Git bundle bytes are retained until released'); END;
CREATE VIEW IF NOT EXISTS state_git_bundle_custody AS
SELECT a.commit_sha, a.bundle_sha256, a.tree_sha,
    CASE WHEN s.bundle_sha256 IS NOT NULL THEN 'present'
         WHEN r.bundle_sha256 IS NOT NULL THEN 'released' ELSE 'missing' END AS custody,
    coalesce(s.raw_size, r.raw_size) AS raw_size,
    coalesce(length(s.payload), 0) AS payload_bytes,
    r.released_at, r.actor, r.rule
FROM state_git_artifacts a
LEFT JOIN state_git_bundle_store s ON s.bundle_sha256=a.bundle_sha256
LEFT JOIN state_git_bundle_releases r ON r.bundle_sha256=a.bundle_sha256;
CREATE UNIQUE INDEX IF NOT EXISTS state_attempt_external_identity
ON state_attempts(project_id,node_key,harness,external_id) WHERE execution_kind='external';
CREATE TRIGGER IF NOT EXISTS state_attempt_executor_immutable
BEFORE UPDATE OF execution_kind,harness,external_id,reporting_actor,workflow,execution_project_id ON state_attempts
WHEN NEW.execution_kind IS NOT OLD.execution_kind OR NEW.harness IS NOT OLD.harness
  OR NEW.external_id IS NOT OLD.external_id OR NEW.reporting_actor IS NOT OLD.reporting_actor
  OR NEW.workflow IS NOT OLD.workflow OR NEW.execution_project_id IS NOT OLD.execution_project_id
BEGIN SELECT RAISE(ABORT,'attempt execution identity is immutable'); END;
CREATE TABLE IF NOT EXISTS state_external_observations (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL,
    observation_id TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','paused','unknown','candidate','failed')),
    resulting_status TEXT NOT NULL,
    quiescent INTEGER NOT NULL CHECK(quiescent IN (0,1)),
    artifact_ref TEXT, artifact_kind TEXT,
    report_ref TEXT NOT NULL, report_sha256 TEXT NOT NULL,
    actor TEXT NOT NULL, detail TEXT NOT NULL, payload_hash TEXT NOT NULL,
    context_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    late_after_abandon INTEGER NOT NULL DEFAULT 0 CHECK(late_after_abandon IN (0,1)),
    fence INTEGER,
    UNIQUE(attempt_id,observation_id), UNIQUE(attempt_id,version),
    FOREIGN KEY(attempt_id) REFERENCES state_attempts(attempt_id)
);
CREATE TRIGGER IF NOT EXISTS state_external_observations_no_update BEFORE UPDATE ON state_external_observations
BEGIN SELECT RAISE(ABORT,'external observations are append-only'); END;
CREATE TABLE IF NOT EXISTS state_external_report_blobs (
    report_sha256 TEXT PRIMARY KEY, report_bytes BLOB NOT NULL,
    retained_ref TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS state_external_report_blobs_no_update
BEFORE UPDATE ON state_external_report_blobs
BEGIN SELECT RAISE(ABORT,'external report bytes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS state_external_report_blobs_no_delete
BEFORE DELETE ON state_external_report_blobs
BEGIN SELECT RAISE(ABORT,'external report bytes are immutable'); END;
CREATE TABLE IF NOT EXISTS state_external_owners (
    attempt_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, node_key TEXT NOT NULL,
    harness TEXT NOT NULL, external_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','paused','unknown','settled','abandoned')),
    admitted_at TEXT NOT NULL, updated_at TEXT NOT NULL, settled_at TEXT,
    FOREIGN KEY(attempt_id) REFERENCES state_attempts(attempt_id)
);
CREATE INDEX IF NOT EXISTS state_external_owners_status
ON state_external_owners(status, project_id, node_key);
CREATE TRIGGER IF NOT EXISTS state_external_owners_no_delete
BEFORE DELETE ON state_external_owners
BEGIN SELECT RAISE(ABORT,'external owner lifecycle is append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_external_observations_no_delete BEFORE DELETE ON state_external_observations
BEGIN SELECT RAISE(ABORT,'external observations are append-only'); END;
{GIT_CUSTODY_SCHEMA}
"""


def _statements(script):
    """Execute DDL without executescript's implicit transaction commit."""
    pending = ''
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ''
    if pending.strip():
        raise ValueError('Incomplete internal schema statement')


def _rebuild(conn, table: str, ddl: str, fk_tables: tuple) -> None:
    """Replace ``table`` by ``ddl`` (a ``{name}`` template), keeping every row.

    Every column of the old table must exist in the new one; rows are copied by
    name, the autoincrement high-water mark (if any) is carried over, and every
    index/trigger that hung off the old table is recreated verbatim. Counts are
    compared and the named tables are foreign-key checked before the caller
    commits. Runs with ``PRAGMA foreign_keys=OFF`` inside the caller's
    transaction, like the executor-neutral upgrade always did.
    """
    scratch = table + '_rebuild'
    for name in (table, *fk_tables):
        if conn.execute(f"SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() \
                and conn.execute(f'PRAGMA foreign_key_check({name})').fetchone():
            raise sqlite3.IntegrityError('Existing state foreign-key violations; inspect before migration')
    before = [r['name'] for r in conn.execute(f'PRAGMA table_info({table})')]
    sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
    previous_watermark = sequence[0] if sequence else None
    custom = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name=? "
                          "AND sql IS NOT NULL AND type IN ('index','trigger')", (table,)).fetchall()
    conn.execute(ddl.format(name=scratch))
    new_columns = {r['name'] for r in conn.execute(f'PRAGMA table_info({scratch})')}
    missing = [c for c in before if c not in new_columns]
    if missing:
        raise sqlite3.IntegrityError(f'{table} rebuild would drop columns {missing}; refusing')
    columns = ','.join('"' + name + '"' for name in before)
    conn.execute(f'INSERT INTO {scratch}({columns}) SELECT {columns} FROM {table}')
    old_count = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    new_count = conn.execute(f'SELECT COUNT(*) FROM {scratch}').fetchone()[0]
    if old_count != new_count:
        raise sqlite3.IntegrityError(f'{table} migration count mismatch')
    conn.execute(f'DROP TABLE {table}')
    conn.execute(f'ALTER TABLE {scratch} RENAME TO {table}')
    if previous_watermark is not None:
        conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (previous_watermark, table))
    for row in custom:
        conn.execute(row['sql'])


def _table_sql(conn, table: str) -> str | None:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row[0] if row else None


_RAW_CAP = re.compile(r'raw_size\s*<=\s*(\d+)')


def _store_cap_stale(conn) -> bool:
    """Whether the bundle store was created with a smaller raw_size cap than EXTRA_SCHEMA declares.

    Only ever widens: a store that already admits more (the code was rolled
    back) is left alone, and an unrecognized table definition is not touched."""
    found = _RAW_CAP.search(_table_sql(conn, 'state_git_bundle_store') or '')
    return found is not None and int(found.group(1)) < int(_RAW_CAP.search(EXTRA_SCHEMA).group(1))


# The ledger a DELETE has to name first. A NAME, not a boolean: the guard's
# staleness is decided from the deployed trigger text, which has to mention it.
RELEASE_TABLE = 'state_git_bundle_releases'
_RELEASE_GUARD_CREATE = re.compile(
    r'CREATE\s+TRIGGER\s+IF\s+NOT\s+EXISTS\s+state_git_bundle_store_no_delete\b', re.I)


def _store_delete_guard_stale(conn) -> bool:
    """Whether the deployed bundle-store DELETE guard is not the narrowed one.

    ``state_git_bundle_store_no_delete`` used to refuse EVERY delete. The
    release path narrows it to "refuse unless a release row names this digest",
    and ``CREATE TRIGGER IF NOT EXISTS`` cannot change an existing trigger's
    body - ``_current`` only asks whether an object of that NAME exists, so a
    deployed database would keep the unconditional guard while every caller
    believed the ledger was the door. A missing trigger is stale too: the
    ``initialize`` path then creates it from ``EXTRA_SCHEMA``, exactly as the
    other objects are created.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                       "AND name='state_git_bundle_store_no_delete'").fetchone()
    return row is None or row[0] is None or RELEASE_TABLE not in row[0]


def _replace_store_delete_guard(conn) -> None:
    """Replace the deployed DELETE guard by the narrowed one, in the caller's transaction.

    Mirrors ``_widen_store_cap``: no row is read or copied, the new body comes
    from ``EXTRA_SCHEMA`` (so the trigger text and the tests that pin it are the
    same text), and the whole replacement is invisible to any other connection
    until the caller commits. Every existing row already satisfies the narrowed
    predicate (a store with no release rows keeps refusing every delete), so the
    upgrade cannot make a previously-refused delete succeed.
    """
    statement = next(s for s in _statements(EXTRA_SCHEMA) if _RELEASE_GUARD_CREATE.match(s.lstrip()))
    conn.execute('DROP TRIGGER IF EXISTS state_git_bundle_store_no_delete')
    conn.execute(statement)
    if _store_delete_guard_stale(conn):
        raise sqlite3.IntegrityError('bundle store release guard upgrade did not apply; refusing')


def _widen_store_cap(conn) -> None:
    """Raise the stored-bundle size CHECK in place, in the caller's transaction.

    A CHECK that every existing row already satisfies may be loosened by editing
    the stored CREATE text and bumping the schema cookie (SQLite's documented
    procedure for this). No row is read or copied: the preserving rebuild above
    would rewrite every retained bundle (several GiB) under the write lock."""
    cap = _RAW_CAP.search(EXTRA_SCHEMA).group(1)
    sql = _table_sql(conn, 'state_git_bundle_store')
    version = conn.execute('PRAGMA schema_version').fetchone()[0]
    conn.execute('PRAGMA writable_schema=ON')
    conn.execute("UPDATE sqlite_schema SET sql=? WHERE type='table' AND name='state_git_bundle_store'",
                 (_RAW_CAP.sub('raw_size <= ' + cap, sql, count=1),))
    conn.execute(f'PRAGMA schema_version={version + 1}')
    conn.execute('PRAGMA writable_schema=OFF')
    if _store_cap_stale(conn) or ('raw_size <= ' + cap) not in _table_sql(conn, 'state_git_bundle_store'):
        raise sqlite3.IntegrityError('bundle store size cap upgrade did not apply; refusing')


# Tables whose rows reference state_attempts; checked after any rebuild.
_ATTEMPT_DEPENDENTS = ('state_evidence', 'state_acceptances', 'state_external_observations',
                       'state_external_owners', 'driver_subagents', 'state_handoffs')
_EXECUTOR_NEUTRAL = {'execution_kind', 'harness', 'external_id', 'reporting_actor', 'observation_version',
                     'artifact_kind', 'terminal_observation_id'}
_LEASE_INDEX = ('CREATE INDEX IF NOT EXISTS state_attempts_lease ON state_attempts(project_id,lease_expires_at) '
                'WHERE lease_expires_at IS NOT NULL')
_CREATE = re.compile(r'\s*CREATE\s+(?:UNIQUE\s+)?(TABLE|INDEX|TRIGGER|VIEW)\s+IF\s+NOT\s+EXISTS\s+(\w+)\s', re.I)


def _foreign_key_violation(conn, table: str) -> bool:
    """Check the same references as SQLite, scanning covering keys, not payloads.

    Initialization runs for each control request. foreign_key_check walks the
    child table even when an index covers its references; retained context and
    report rows made that a repeated large read. Keep SQLite's constraint
    validation at preparation, then ask only for the reference keys. Migration
    still uses the original full foreign_key_check before committing.
    """
    def quote(name):
        return '"' + name.replace('"', '""') + '"'

    child = quote(table)
    # Preparation detects malformed/mismatched references without executing
    # the table walk, including the parent's required unique-key/collation.
    conn.execute(f'EXPLAIN PRAGMA foreign_key_check({child})').fetchone()
    groups = {}
    for row in conn.execute(f'PRAGMA foreign_key_list({child})'):
        groups.setdefault(row['id'], []).append(row)
    for rows in groups.values():
        rows.sort(key=lambda row: row['seq'])
        parent = quote(rows[0]['table'])
        targets = [row['to'] for row in rows]
        if targets[0] is None:
            targets = [row['name'] for row in sorted(
                (r for r in conn.execute(f'PRAGMA table_info({parent})') if r['pk']),
                key=lambda row: row['pk'])]
        present = ' AND '.join('c.' + quote(row['from']) + ' IS NOT NULL' for row in rows)
        # Parent affinity and collation govern SQLite FK equality. Unary +
        # removes the child's affinity so it cannot override the parent's.
        equal = ' AND '.join('p.' + quote(target) + '=+c.' + quote(row['from'])
                             for row, target in zip(rows, targets, strict=True))
        if conn.execute(f'SELECT 1 FROM {child} c WHERE {present} AND NOT EXISTS '
                        f'(SELECT 1 FROM {parent} p WHERE {equal}) LIMIT 1').fetchone():
            return True
    return False


# --- the one pass a request may reuse (iss-5de9f15b64f54027) ----------------
#
# WHY: ``_current`` runs for every State request, so what it costs is paid per
# request. All of it but one step is a few catalog reads; that step is the seven
# anti-joins above, over state_attempts and its dependents, measured at 20.2 ms
# of a 19.7 ms median call. Under a burst - this project's own driver runtimes
# polling /api/state/query/get_attempt 58 times in ten seconds - every request
# re-ran it, 40 threads were caught inside it at once, they filled every anyio
# worker slot, and a sync endpoint queued behind them measured 1927.6 ms while
# the event loop itself was provably healthy.
#
# WHAT may be reused is that ONE answer, at most once per bounded window per
# database file per process. Nothing cheap is covered by THIS memo. (The cheap
# structural checks - a dropped column, a missing CREATE, a widened CHECK, a
# stale store cap, an external attempt without its owner - now run once per
# process per file with the rest of the schema setup, core.state_schema_setup;
# the foreign-key pass below is the one part that stays on every request.)
#
# WHY the reuse is still honest:
#  * The answer is filed under the FILE - its st_dev/st_ino, not the path
#    string - so a database replaced or recreated at that path cannot inherit
#    the previous file's answer.
#  * It carries the ``PRAGMA data_version`` of one sentinel reader this module
#    keeps open on that file, and SQLite advances that number whenever ANY other
#    connection commits. An FK-OFF insert, a dropped table or a repair therefore
#    ends the window at the next gate call, well inside it: corruption still
#    reaches the loud not-current path on the next call. The window is only the
#    outer bound, for a database nobody else is writing - which is exactly the
#    burst this fixes.
#  * The one writer the sentinel cannot see is the gate ITSELF: initialize's
#    locked path writes through its own connection, so that path forgets the
#    answer instead of re-deriving it.
#  * Cost: one connection per database file, bounded by _MEMO_FILES (oldest
#    dropped first, so a long-lived process cannot accumulate handles), and one
#    stat per gate call. The sentinel never starts a transaction, so it holds no
#    lock and blocks no checkpoint; being open, it does keep SQLite from
#    deleting the -wal file between requests.
#
# A window of zero (AITELIER_STATE_ATTEMPT_FK_SCAN_WINDOW) turns the reuse off
# entirely - no sentinel is opened and every call runs the pass - which is the
# behaviour a test asks for when it plants corruption.
_WINDOW_ENV = 'AITELIER_STATE_ATTEMPT_FK_SCAN_WINDOW'
_WINDOW_SECONDS = 1.0
_MEMO_FILES = 4

# A test counts the one expensive pass through here; production leaves it None.
_FOREIGN_KEY_SCAN_HOOK = None


def _attempt_foreign_key_violation(conn, objects) -> bool:
    """The expensive half of ``_current``: every anti-join over the attempt tables.

    Split out so exactly this - and nothing cheap around it - is what the memo
    reuses, and so a test can count the passes through ``_FOREIGN_KEY_SCAN_HOOK``.
    """
    if _FOREIGN_KEY_SCAN_HOOK is not None:
        _FOREIGN_KEY_SCAN_HOOK()
    return any((('table', table) in objects) and _foreign_key_violation(conn, table)
               for table in ('state_attempts', *_ATTEMPT_DEPENDENTS))


class _ForeignKeyScanMemo:
    """One reused verdict per database file, and what invalidates it.

    An entry holds the sentinel reader whose ``data_version`` says the file has
    not moved on, the baseline that verdict was taken at, and a per-file gate so
    N simultaneous callers run the pass once rather than N times: the first runs
    it, the rest wait for it and read its answer. The answer is only ever a
    CURRENT schema - a violation is never kept, because the locked path below is
    what reports it.
    """

    def __init__(self):
        # Re-entrant, and it is also the sentinel's THREAD rule: a sqlite3
        # connection may not be used by two threads at once, so every read of a
        # sentinel happens under this lock and the helpers below may re-enter it.
        self._state = threading.RLock()
        self._entries = {}
        self._gates = {}

    # -- reading -----------------------------------------------------------
    def verdict(self, path, identity):
        """The kept answer for the file at ``path``, or None to run the pass."""
        with self._state:
            entry = self._entries.get(path)
            if entry is None or entry['identity'] != identity:
                return None
            if entry['expires'] <= time.monotonic() or _meanwhile_committed(entry['baseline'],
                                                                           entry['sentinel']):
                return None
            return entry['verdict']

    def scan(self, path, identity, window, run):
        """Run ``run()`` at most once for this file and window."""
        with self._state:
            gate = self._gates.setdefault(path, threading.Lock())
        with gate:
            kept = self.verdict(path, identity)
            if kept is not None:
                return kept
            entry = self._entry(path, identity)
            if entry is None:
                return run()
            with self._state:
                baseline = _data_version(entry['sentinel'])
            verdict = run()
            with self._state:
                # Only a CURRENT answer is filed, and only if the pass answered
                # about THIS file and nothing else committed while it read: a
                # violation is the locked path's to report, not a verdict to
                # hand to the next call.
                if verdict is False or entry['identity'] != _file_identity(path) \
                        or _meanwhile_committed(baseline, entry['sentinel']):
                    self._drop_locked(path)
                else:
                    entry.update(baseline=baseline, verdict=verdict,
                                 expires=time.monotonic() + window)
                    self._trim()
            return verdict

    def forget(self, path=None):
        """Drop a kept answer, e.g. before the gate writes through its own handle."""
        with self._state:
            for key in list(self._entries) if path is None else [path]:
                self._drop_locked(key)

    # -- internals ---------------------------------------------------------
    def _entry(self, path, identity):
        """The entry for ``path``, opening its sentinel reader when needed."""
        with self._state:
            entry = self._entries.get(path)
            if entry is not None:
                if entry['identity'] == identity:
                    return entry
                self._drop_locked(path)   # a different file lives at this path now
        # Stat either side of the open: a verdict is filed under a FILE identity,
        # so the sentinel must be reading that file. If the name moved, this pass
        # is simply not kept rather than filed under the wrong inode.
        if _file_identity(path) != identity:
            return None
        try:
            sentinel = sqlite3.connect(path, timeout=10, check_same_thread=False)
            sentinel.row_factory = sqlite3.Row
        except sqlite3.Error:
            return None
        if _file_identity(path) != identity:
            close_connection(sentinel)
            return None
        entry = {'identity': identity, 'sentinel': sentinel, 'baseline': None,
                 'verdict': None, 'expires': 0.0}
        with self._state:
            self._entries[path] = entry
            self._trim()
        return entry

    def _trim(self):
        while len(self._entries) > _MEMO_FILES:
            self._drop_locked(next(iter(self._entries)))

    def _drop_locked(self, path):
        entry = self._entries.pop(path, None)
        if entry is not None:
            close_connection(entry['sentinel'])


_SCAN_MEMO = _ForeignKeyScanMemo()


def _window_seconds() -> float:
    """How long one pass may be reused (0 disables the reuse); read per call.

    Read per call rather than at import so a test or an operator can set it
    without a restart, and an unparseable value keeps the default instead of
    silently turning the reuse (or the check) off.
    """
    raw = os.environ.get(_WINDOW_ENV)
    if raw is None:
        return _WINDOW_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _WINDOW_SECONDS


def _database_path(db):
    """The plain file ``db`` reads, or None when its name is not one.

    ``:memory:`` and URI names have no file identity to file a verdict under, so
    they keep the plain per-call pass.
    """
    path = getattr(db, 'db_path', None)
    if not isinstance(path, str) or not path or path == ':memory:' or path.startswith('file:'):
        return None
    return path


def _file_identity(path):
    """What identifies the FILE behind ``path``: the device and inode, not the name."""
    try:
        found = os.stat(path) if path else None
    except OSError:
        return None
    return None if found is None else (found.st_dev, found.st_ino)


def _data_version(conn):
    """SQLite's change count for this file, or None when it cannot be asked."""
    if conn is None:
        return None
    try:
        return conn.execute('PRAGMA data_version').fetchone()[0]
    except sqlite3.Error:
        return None


def _meanwhile_committed(baseline, sentinel) -> bool:
    """Whether any other connection committed since ``baseline`` was read."""
    version = _data_version(sentinel)
    return version is None or version != baseline


def _current(conn, existing_schema: str, db_path=None, identity=None) -> bool:
    """Whether ``initialize`` would change nothing, judged in one READ transaction.

    Every StateService - one per MCP/REST request, reads included - builds the
    attempt store. Taking BEGIN IMMEDIATE for a no-op made every request queue
    on SQLite's single write lock, behind each other and behind a legitimately
    long write such as a candidate's Git-bundle BLOB, until a plain read failed
    with "database is locked" after this function's 10 s busy timeout. Any
    doubt answers False, and the locked path below re-checks everything itself.

    ``db_path``/``identity`` are how ``initialize`` lets the foreign-key pass be
    reused for a bounded window; without them (a caller passing a bare
    connection) every call runs it, exactly as before.
    """
    conn.execute('BEGIN')
    try:
        columns = {r['name'] for r in conn.execute('PRAGMA table_info(state_attempts)')}
        if not (_EXECUTOR_NEUTRAL | {c for c, _ in LEASE_COLUMNS} | {'abandon_kind'}) <= columns \
                or "'abandoned'" not in (_table_sql(conn, 'state_attempts') or ''):
            return False
        objects = {(r['type'], r['name']) for r in conn.execute('SELECT type,name FROM sqlite_master')}
        for statement in (_LEASE_INDEX, *_statements(existing_schema), *_statements(EXTRA_SCHEMA)):
            found = _CREATE.match(statement)
            if found is None or (found.group(1).lower(), found.group(2)) not in objects:
                return False
        if 'director_identity' not in {r['name'] for r in conn.execute('PRAGMA table_info(state_evidence)')} \
                or 'provenance_json' not in {r['name'] for r in conn.execute('PRAGMA table_info(state_acceptances)')} \
                or not {'late_after_abandon', 'fence'} <= {
                    r['name'] for r in conn.execute('PRAGMA table_info(state_external_observations)')} \
                or "'abandoned'" not in (_table_sql(conn, 'state_external_owners') or '') \
                or _store_cap_stale(conn) or _store_delete_guard_stale(conn):
            return False
        if conn.execute("SELECT 1 FROM state_attempts a WHERE execution_kind='external' AND NOT EXISTS "
                        "(SELECT 1 FROM state_external_owners o WHERE o.attempt_id=a.attempt_id) LIMIT 1").fetchone():
            return False
        # A violation is reported by the locked path, exactly as before. The
        # answer may be one this process already found, for at most one window
        # (_ForeignKeyScanMemo): the structural checks above are never reused.
        return _references_intact(conn, objects, db_path, identity)
    finally:
        conn.rollback()


def _references_intact(conn, objects, db_path, identity) -> bool:
    """The foreign-key half of ``_current``, on the caller's read transaction."""
    window = _window_seconds()
    if window <= 0 or db_path is None or identity is None:
        return not _attempt_foreign_key_violation(conn, objects)
    kept = _SCAN_MEMO.verdict(db_path, identity)
    if kept is not None:
        return kept
    return _SCAN_MEMO.scan(db_path, identity, window,
                           lambda: not _attempt_foreign_key_violation(conn, objects))


def _references_current(conn, db_path, identity) -> bool:
    """Only the foreign-key verdict, in one READ transaction of its own."""
    conn.execute('BEGIN')
    try:
        objects = {(r['type'], r['name']) for r in conn.execute('SELECT type,name FROM sqlite_master')}
        return _references_intact(conn, objects, db_path, identity)
    finally:
        conn.rollback()


def initialize(db, existing_schema: str, references_only: bool = False) -> None:
    """Create or migrate the attempt tables, or with ``references_only`` only
    verify the attempt foreign keys.

    ``references_only`` is the per-request call once this process has set the
    file up (core.state_schema_setup): the structural checks of ``_current`` are
    skipped, the foreign-key verdict is exactly ``_current``'s (same pass, same
    memo and window), and a violation takes the same locked path, which reports
    it loudly. A kept verdict is read without opening a connection.
    """
    path = _database_path(db)
    # Measured BEFORE the handle is opened, so a kept verdict can only ever be
    # filed under the file this pass could have read.
    identity = _file_identity(path)
    if references_only and path is not None and identity is not None and _window_seconds() > 0 \
            and _SCAN_MEMO.verdict(path, identity):
        return
    with db.get_connection() as conn:
        conn.execute('PRAGMA busy_timeout=10000')
        if (_references_current(conn, path, identity) if references_only
                else _current(conn, existing_schema, path, identity)):
            return
        # Everything below writes through THIS connection, and a kept verdict's
        # baseline follows OTHER connections - so it is dropped here rather than
        # re-derived, and the next call runs the pass again.
        _SCAN_MEMO.forget(path)
        conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute('BEGIN IMMEDIATE')
        try:
            before = {r['name']: dict(r) for r in conn.execute('PRAGMA table_info(state_attempts)')}
            if before and 'execution_kind' not in before:
                # Reject existing corruption rather than accidentally normalizing it.
                _rebuild(conn, 'state_attempts', ATTEMPT_TABLE, ('state_evidence', 'state_acceptances'))
            elif not before:
                conn.execute(ATTEMPT_TABLE.format(name='state_attempts'))
            elif "'abandoned'" not in (_table_sql(conn, 'state_attempts') or ''):
                # Multi-driver P3: the terminal status `abandoned` (design §4.4)
                # widens the CHECK, which SQLite cannot alter in place. Same
                # preserving rebuild; every historical row, the seq high-water
                # mark, indexes and triggers survive, and a damaged table fails
                # the copy instead of being normalized.
                _rebuild(conn, 'state_attempts', ATTEMPT_TABLE, _ATTEMPT_DEPENDENTS)
            columns_now = {r['name'] for r in conn.execute('PRAGMA table_info(state_attempts)')}
            if not _EXECUTOR_NEUTRAL <= columns_now:
                raise sqlite3.IntegrityError('Incomplete executor-neutral attempt schema; refusing partial upgrade')
            # Multi-driver leases (design/multi-driver-coop.md §4.2, P1): additive
            # columns only. Existing rows keep NULL owner/lease = legacy_unleased,
            # which never expires; nothing is backfilled or guessed. (A table the
            # P3 rebuild produced already has them.)
            for column, ddl in LEASE_COLUMNS:
                if column not in columns_now:
                    add_column_if_missing(conn, 'state_attempts', column, ddl)
            add_column_if_missing(conn, 'state_attempts', 'abandon_kind', "TEXT "
                                  "CHECK(abandon_kind IN ('confirmed_stopped','unknown'))")
            if "'abandoned'" not in (_table_sql(conn, 'state_attempts') or ''):
                raise sqlite3.IntegrityError('state_attempts lacks the abandoned status after migration; refusing')
            conn.execute(_LEASE_INDEX)
            # Existing table creation is IF NOT EXISTS; keep its evidence/receipt
            # schema and triggers, indexes and explicit legacy compatibility.
            for statement in _statements(existing_schema):
                conn.execute(statement)
            add_column_if_missing(conn, 'state_evidence', 'director_identity', 'TEXT')
            add_column_if_missing(conn, 'state_acceptances', 'provenance_json', "TEXT NOT NULL DEFAULT '{}'")
            observation_cols = {r['name'] for r in conn.execute('PRAGMA table_info(state_external_observations)')}
            if observation_cols:
                # P3 (design §9.1): a report filed after its attempt was abandoned
                # is kept and marked; the fence it presented is recorded.
                add_column_if_missing(conn, 'state_external_observations', 'late_after_abandon',
                                      "INTEGER NOT NULL DEFAULT 0 CHECK(late_after_abandon IN (0,1))")
                add_column_if_missing(conn, 'state_external_observations', 'fence', 'INTEGER')
            owners_sql = _table_sql(conn, 'state_external_owners')
            if owners_sql is not None and "'abandoned'" not in owners_sql:
                # P3: the owner lifecycle gains `abandoned` too (design §9.1).
                _rebuild(conn, 'state_external_owners', OWNERS_TABLE, ())
            if _store_cap_stale(conn):
                # A store created under a smaller MAX_BUNDLE_BYTES would refuse a larger bundle's row.
                _widen_store_cap(conn)
            for statement in _statements(EXTRA_SCHEMA):
                conn.execute(statement)
            if _store_delete_guard_stale(conn):
                # A database that predates the release ledger carries the OLD
                # unconditional guard, and CREATE TRIGGER IF NOT EXISTS above
                # cannot replace it. Done AFTER the ledger's CREATE statements,
                # so the guard never exists without the table it reads.
                _replace_store_delete_guard(conn)
            conn.execute(
                "INSERT OR IGNORE INTO state_external_owners("
                "attempt_id,project_id,node_key,harness,external_id,status,admitted_at,updated_at,settled_at) "
                "SELECT attempt_id,project_id,node_key,harness,external_id,"
                "CASE WHEN status IN ('candidate','failed','superseded') THEN 'settled' "
                "WHEN status='abandoned' THEN 'abandoned' "
                "WHEN status='paused' THEN 'paused' WHEN status='unknown' THEN 'unknown' ELSE 'active' END,"
                "created_at,updated_at,CASE WHEN status IN ('candidate','failed','superseded','abandoned') THEN updated_at END "
                "FROM state_attempts WHERE execution_kind='external'")
            for table in ('state_attempts', *_ATTEMPT_DEPENDENTS):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() \
                        and conn.execute(f'PRAGMA foreign_key_check({table})').fetchone():
                    raise sqlite3.IntegrityError('State migration failed foreign-key validation')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute('PRAGMA foreign_keys=ON')
