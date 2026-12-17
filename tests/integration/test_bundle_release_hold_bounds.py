"""Bounds on the State write lock held by one bundle release.

The daily unattended release (``tools/release_bundle_store.py --apply``) holds
State's single SQLite write lock for the whole of ``release_bundles``: the
release rule's selection plus the DELETE and COMMIT of one batch. Two defects
made that hold scale with the database instead of the batch:

* c1 - SQLite builds compiled with ``SQLITE_SECURE_DELETE`` (the container
  python and the host ``/usr/bin/python3`` both default ``PRAGMA secure_delete``
  to 1) zero every freed payload page and write that zeroing to the WAL, so the
  transaction body grew with the bytes released.
* c2 - ``RELEASE_RULE_SQL`` correlated per-artifact lookups into the consumer
  tables had no usable index, so every artifact scanned ``state_acceptances``,
  ``state_history_links`` (twice) and both host worktree tables.

These tests witness both on a real shipped State schema: a hostile connection
with ``secure_delete=1`` must still leave freed payload bytes in place and
finish a 384 MiB release well inside 2.0 s, the deciding SQL must be planned
with index searches on every consumer table, and an existing database missing
the new indexes must gain them through normal schema initialization.
"""
from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.db_manager import DBManager
from core.state_database import StateDatabase
from core.state_git_artifacts import (
    BUNDLE_STORE, MAX_BUNDLE_BYTES, RELEASE_RULE_SQL, RELEASE_TABLE, release_bundles,
    release_plan)
from core.state_service import StateService

PROJECT = "hold-bounds"
NODE = "n"
FIXTURE_TABLES = ("state_acceptances", "state_history_links", "run_isolation",
                  "run_isolation_requests")
RELEASE_INDEXES = (
    "state_acceptances_artifact_ref",
    "state_attempts_artifact_ref",
    "state_history_links_artifact_ref",
    "idx_run_isolation_base_sha",
    "idx_run_isolation_project_base",
    "idx_run_isolation_requests_base",
)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home"))


@contextmanager
def raw(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def commit_sha(label: str) -> str:
    return hashlib.sha1(label.encode()).hexdigest()


def payload(seed: int, size: int) -> bytes:
    """Deterministic bytes carrying a marker in every block, so a retained
    freed page is distinguishable from a zeroed one."""
    marker = f"RETAINED-PAYLOAD-{seed:04d}".encode()
    return (marker * (size // len(marker) + 1))[:size]


def file_contains(path, needle: bytes, chunk: int = 8 * 1024 * 1024) -> bool:
    overlap = max(len(needle) - 1, 0)
    tail = b""
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                return False
            if needle in tail + block:
                return True
            tail = (tail + block)[-overlap:] if overlap else b""


def seed_store(conn, rows, *, synchronous=None):
    """Put raw keyframes directly into the shipped store and identity tables.

    The product writer is exercised elsewhere; these fixtures measure the
    transaction's deletion/selection cost, so rows are inserted as the product
    writer leaves them (store keyframe + identity row with empty inline bytes).
    """
    if synchronous is not None:
        conn.execute(f"PRAGMA synchronous={synchronous}")
    conn.execute("BEGIN")
    for seed, data in rows:
        digest = sha(data)
        commit = commit_sha(f"commit-{seed}")
        conn.execute(
            "INSERT INTO state_git_bundle_store(bundle_sha256,codec,base_sha256,raw_size,"
            "payload,created_at) VALUES(?,'raw',NULL,?,?,'2026-11-20T00:00:00+00:00')",
            (digest, len(data), data))
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,retained_ref,"
            "bundle_bytes,created_at) VALUES(?,?,?,?,x'','2026-11-20T00:00:00+00:00')",
            (commit, "e" * 40, digest, "state-db:git-bundle:sha256:" + digest))
    conn.execute("COMMIT")


def make_state_db(tmp_path, name="state.db"):
    path = tmp_path / name
    StateService(StateDatabase(str(path)), actor="fixture", project_read_trusted=True)
    return path


def release_result_checks(conn, result, expected_rows, expected_payload,
                          expected_raw_size):
    assert result["released_rows"] == expected_rows
    assert result["released_payload_bytes"] == expected_payload
    assert result["released_raw_size"] == expected_raw_size
    assert result["rows_after"] == result["rows_before"] - expected_rows
    assert result["payload_after"] == result["payload_before"] - expected_payload
    ledger = conn.execute(
        f"SELECT count(*),coalesce(sum(payload_bytes),0),coalesce(sum(raw_size),0) "
        f"FROM {RELEASE_TABLE}").fetchone()
    assert tuple(ledger) == (expected_rows, expected_payload, expected_raw_size)
    assert conn.execute(f"SELECT count(*) FROM {BUNDLE_STORE}").fetchone()[0] == result["rows_after"]


# --------------------------------------------------------------- c1: zeroing
def test_release_forces_secure_delete_off_and_retains_freed_payload(tmp_path):
    path = make_state_db(tmp_path)
    rows = [(index, payload(index, 512 * 1024)) for index in range(4)]
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        seed_store(conn, rows)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = Path(path).read_bytes()
        assert b"RETAINED-PAYLOAD-0000" in before, "fixture did not place the payload in the file"
        # The container's SQLite (and /usr/bin/python3's) defaults this to 1;
        # force it explicitly so the test also runs on a build whose default is 0.
        conn.execute("PRAGMA secure_delete=1")
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1

        result = release_bundles(conn, actor="fixture:release", admin=True)

        total = sum(len(data) for _seed, data in rows)
        release_result_checks(conn, result, len(rows), total, total)
        # The caller's connection setting is not a side effect of the release.
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # Freed pages are NOT zeroed: the released bytes still lie in the file
        # once the WAL is folded back, which is the documented contract and
        # what keeps the DELETE/COMMIT independent of payload size.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        after = Path(path).read_bytes()
        assert b"RETAINED-PAYLOAD-0000" in after, (
            "released payload was zeroed: the release did not force secure_delete=OFF")
    finally:
        conn.close()


def test_release_in_a_caller_owned_transaction_forces_secure_delete_off(tmp_path):
    path = make_state_db(tmp_path, "caller.db")
    rows = [(index, payload(index, 512 * 1024)) for index in range(2)]
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        seed_store(conn, rows)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA secure_delete=1")
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1

        conn.execute("BEGIN IMMEDIATE")
        result = release_bundles(conn, actor="fixture:release", admin=True)
        # The caller still owns the transaction and its pragma setting.
        assert conn.in_transaction
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        conn.execute("COMMIT")

        total = sum(len(data) for _seed, data in rows)
        release_result_checks(conn, result, len(rows), total, total)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert b"RETAINED-PAYLOAD-0000" in Path(path).read_bytes()
    finally:
        conn.close()


# ------------------------------------------------- c2: selection query shape
def build_fixture(tmp_path):
    """A host+State fixture with enough consumer rows to expose table scans.

    Artifacts 0..3599 are held by acceptance receipts, artifact 3999 by one
    live attempt, the protected history links are all retired and all requests
    are honoured, so artifacts 3600..3998 must be selected.
    """
    path = tmp_path / "hold.db"
    service = StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
    service.create_project(PROJECT, "Hold Bounds")
    service.store.add_nodes(PROJECT, [{
        "key": NODE, "goal": "Bound the release hold",
        "acceptance": [{"id": "a", "kind": "test", "description": "d"}]}])

    n_artifacts, n_acceptances = 4000, 3600
    n_history, n_isolation, n_requests = 1855, 1431, 684

    def commit(index):
        return f"{index:040x}"

    def digest(index):
        return sha(f"artifact-{index}".encode())

    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO state_attempts(attempt_id,project_id,node_key,node_revision,"
            "contract_hash,dependency_snapshot,context_json,request_key,request_hash,workflow,"
            "execution_project_id,status,artifact_ref,created_at,updated_at) "
            "VALUES('attempt-base',?,? ,1,'c','{}','{}','rk-base','h','dsh','sg-base','candidate',"
            "NULL,'2026-11-20T00:00:00+00:00','2026-11-20T00:00:00+00:00')",
            (PROJECT, NODE))
        conn.execute(
            "INSERT INTO state_attempts(attempt_id,project_id,node_key,node_revision,"
            "contract_hash,dependency_snapshot,context_json,request_key,request_hash,workflow,"
            "execution_project_id,status,artifact_ref,created_at,updated_at) "
            "VALUES('attempt-live',?,?,1,'c','{}','{}','rk-live','h','dsh','sg-live','running',?,"
            "'2026-11-20T00:00:00+00:00','2026-11-20T00:00:00+00:00')",
            (PROJECT, NODE, commit(3999)))
        conn.executemany(
            "INSERT INTO state_git_bundle_store(bundle_sha256,codec,base_sha256,raw_size,"
            "payload,created_at) VALUES(?,'raw',NULL,1,x'00','2026-11-20T00:00:00+00:00')",
            [(digest(index),) for index in range(n_artifacts)])
        conn.executemany(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,retained_ref,"
            "bundle_bytes,created_at) VALUES(?,?,?,?,x'','2026-11-20T00:00:00+00:00')",
            [(commit(index), "e" * 40, digest(index),
              "state-db:git-bundle:sha256:" + digest(index))
             for index in range(n_artifacts)])
        conn.executemany(
            "INSERT INTO state_acceptances(receipt_id,project_id,node_key,node_revision,"
            "attempt_id,artifact_ref,contract_hash,dependency_snapshot,evidence_ids,reviewer,"
            "created_at) VALUES(?,?,?,1,'attempt-base',?,'c','{}','[]','reviewer',"
            "'2026-11-20T00:00:00+00:00')",
            [(f"receipt-{index}", PROJECT, NODE, commit(index % n_artifacts))
             for index in range(n_acceptances)])
        hist_commits = [commit(3600 + index % 400) for index in range(n_history)]
        conn.executemany(
            "INSERT INTO state_history_links(project_id,reference_id,node_key,kind,ref,label,"
            "observed_status,artifact_ref,report_sha256,provenance_actor,recorded_by,"
            "node_revision,protection,payload_hash,created_at) "
            "VALUES(?,?,?,'commit',?,'label','completed',?,NULL,'producer','fixture',1,1,?,"
            "'2026-11-20T00:00:00+00:00')",
            [(PROJECT, f"ref-{index}", NODE, hist_commits[index], hist_commits[index],
              f"hash-{index}") for index in range(n_history)])
        conn.executemany(
            "INSERT INTO state_context_run_protection_retirements(project_id,reference_id,"
            "node_key,node_revision,original_payload_hash,run_id,foreign_project_id,"
            "foreign_attempt_id,foreign_execution_project_id,request_key,request_hash,actor,"
            "reason,created_at) VALUES(?,?,?,1,?,?,?,?,?,?,'rh','fixture','retired',"
            "'2026-11-20T00:00:00+00:00')",
            [(PROJECT, f"ref-{index}", NODE, f"hash-{index}", f"run-r{index}",
              f"other-{index}", f"att-{index}", f"sg-{index}", f"rk-r{index}")
             for index in range(n_history)])
        request_base = [commit(3600 + index % 300) for index in range(n_requests)]
        isolation_rows = [
            (f"honoured-{index}", f"req-p{index}", "dpe", "worktree", request_base[index],
             "2026-11-20T00:00:00+00:00") for index in range(n_requests)]
        isolation_rows += [
            (f"closed-{index}", PROJECT, "dpe", "worktree", commit(index % n_artifacts),
             "2026-11-20T00:00:00+00:00") for index in range(n_isolation - n_requests)]
        conn.executemany(
            "INSERT INTO run_isolation(run_id,project_id,config_name,mode,base_sha,released_at) "
            "VALUES(?,?,?,?,?,?)", isolation_rows)
        conn.executemany(
            "INSERT INTO run_isolation_requests(project_id,base_sha) VALUES(?,?)",
            [(f"req-p{index}", request_base[index]) for index in range(n_requests)])
        conn.execute("COMMIT")
    finally:
        conn.close()
    expected = sorted(digest(index) for index in range(3600, 3999))
    return path, expected


def test_release_rule_queries_every_consumer_by_index_and_plans_fast(tmp_path):
    path, expected = build_fixture(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        plan = [str(row[-1]) for row in conn.execute(
            "EXPLAIN QUERY PLAN " + RELEASE_RULE_SQL, (0, "-0 days", 0, "-0 days"))]
        # The deciding statement must SEARCH every consumer table per artifact,
        # never SCAN one. Aliases as written in RELEASE_RULE_SQL:
        # c=state_acceptances t=state_attempts h/h2=state_history_links
        # i=run_isolation q=run_isolation_requests.
        for alias in ("c", "t", "h", "i", "q", "h2"):
            assert not any(line.split()[:2] == ["SCAN", alias] for line in plan), (
                alias, plan)
            assert any(line.split()[:2] == ["SEARCH", alias] and "INDEX" in line
                       for line in plan), (alias, plan)
        counts = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("state_git_artifacts", *FIXTURE_TABLES)}
        assert counts["state_git_artifacts"] >= 4000
        assert counts["state_acceptances"] >= 3500
        assert counts["state_history_links"] >= 1800
        assert counts["run_isolation"] >= 1400
        assert counts["run_isolation_requests"] >= 680

        started = time.perf_counter()
        first = release_plan(conn)
        elapsed = time.perf_counter() - started
        second = release_plan(conn)
        assert elapsed < 1.0, f"release_plan took {elapsed:.3f}s on the fixture"
        for result in (first, second):
            assert result["digests"] == expected
            assert result["rows"] == 399
            assert result["eligible_rows"] == 399
            assert result["pinned"] == []
        assert first["digests"] != []
    finally:
        conn.close()


def test_normal_initialize_creates_missing_release_indexes_idempotently(tmp_path):
    path = tmp_path / "upgrade.db"
    first = StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
    first.create_project(PROJECT, "Upgrade")
    first.store.add_nodes(PROJECT, [{
        "key": NODE, "goal": "Keep", "acceptance": [{"id": "a", "kind": "test", "description": "d"}]}])
    with raw(path) as conn:
        present = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert set(RELEASE_INDEXES) <= present
        for name in RELEASE_INDEXES:
            conn.execute(f"DROP INDEX {name}")
        assert not (set(RELEASE_INDEXES) & {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")})
        counts_before = {
            "projects": conn.execute("SELECT count(*) FROM state_projects").fetchone()[0],
            "nodes": conn.execute("SELECT count(*) FROM state_nodes").fetchone()[0]}

    # Opening the existing database through normal initialization must create
    # the missing indexes without disturbing rows; opening it again is a no-op.
    for _attempt in range(2):
        StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
        with raw(path) as conn:
            names = {row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            assert set(RELEASE_INDEXES) <= names
            counts = {
                "projects": conn.execute("SELECT count(*) FROM state_projects").fetchone()[0],
                "nodes": conn.execute("SELECT count(*) FROM state_nodes").fetchone()[0]}
            assert counts == counts_before


# ------------------------------------------------------ c3: transaction wall
def test_large_release_transaction_stays_under_two_seconds_with_secure_delete_one(tmp_path):
    path = make_state_db(tmp_path, "large.db")
    row_count, row_size = 12, 32 * 1024 * 1024
    total = row_count * row_size
    assert total >= 256 * 1024 * 1024

    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        # Fast fixture build; the release transaction below runs synchronous=FULL
        # with another writer's WAL checkpointing left to the operator tool.
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        seed_store(conn, ((index, payload(index, row_size)) for index in range(row_count)))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=1")
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        started = time.perf_counter()
        result = release_bundles(conn, actor="fixture:release", admin=True,
                                 max_payload_bytes=MAX_BUNDLE_BYTES)
        elapsed = time.perf_counter() - started

        release_result_checks(conn, result, row_count, total, total)
        assert result["rows_after"] == 0 and result["payload_after"] == 0
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert elapsed < 2.0, (
            f"release transaction held the write lock for {elapsed:.3f}s "
            f"releasing {total} bytes with secure_delete=1")
    finally:
        conn.close()
