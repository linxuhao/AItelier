"""Durable private migration marker pauses old-store release and has a set/clear lifecycle.

design/state_platform_git_custody.md sections 2.2, 5.2 and 6:
- the additive single-row private table exists after State initialization and
  enforces its marker_id/active/cleared CHECK pairing (initialization idempotent);
- it is classified private with no projection and an untrusted connection is refused;
- the canary plan plants its canary row and the canary presence check sees it;
- ``migration_marker``/``set_migration_marker``/``clear_migration_marker`` expose the
  durable lifecycle and refuse a missing table without committing the caller's txn;
- while active, ``release_plan``/``release_bundles`` select, insert and delete
  nothing (both projection and apply); after clear the same rows release;
- the C1 present-custody skip still works beside a cleared marker and an old DB
  without the marker table behaves exactly as before;
- the release tool CLI sets/clears the marker and reports the pause in projection
  and apply without mutating store or ledger bytes.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import sqlite3
from pathlib import Path

import pytest

from core import state_git_artifacts, state_git_custody as custody
from core.db_manager import DBManager
from core.state_database import StateDatabase
from core.state_graph import StateConflict, StateGraphStore
from core.state_privacy import PRIVATE_STATE_TABLES, PROJECTIONS, PUBLIC_STATE_TABLES
from core.state_service import StateService

ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-18T00:00:00+00:00"
LATER = "2026-12-19T00:00:00+00:00"
MARKER_TABLE = "state_git_custody_migration_marker"


def _state(tmp_path, name="state.sqlite"):
    service = StateService(StateDatabase(str(tmp_path / name)),
                           actor="test", project_read_trusted=True)
    return service, service.db.db_path


def _connect(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _artifact(conn, seed, size=8192):
    data = random.Random(seed).randbytes(size)
    digest = hashlib.sha256(data).hexdigest()
    commit = hashlib.sha1(data).hexdigest()
    state_git_artifacts.store_candidate(conn, {
        "commit_sha": commit, "tree_sha": "e" * 40, "bundle_sha256": digest,
        "retained_ref": state_git_artifacts.typed_ref(digest),
        "bundle_bytes": data,
    })
    return data, commit, digest


def _set_marker(conn, *, actor="owner", reason="M2 export"):
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = custody.set_migration_marker(conn, actor=actor, reason=reason, now=NOW)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


def _clear_marker(conn, *, actor="owner"):
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = custody.clear_migration_marker(conn, actor=actor, now=LATER)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


class _Recorder:
    """A connection proxy that records every statement executed."""

    def __init__(self, conn):
        self.conn = conn
        self.calls = []

    def execute(self, sql, parameters=()):
        self.calls.append(sql)
        return self.conn.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self.conn, name)


def _tool():
    spec = importlib.util.spec_from_file_location(
        "release_bundle_store_marker", ROOT / "tools" / "release_bundle_store.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _host_fixture(tmp_path):
    path = tmp_path / "host-state.db"
    service = StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
    service.create_project("marker-project", "Marker")
    return service, path


# ------------------------------------------------------------------- schema
def test_marker_schema_checks_and_idempotent_initialization(tmp_path):
    service, path = _state(tmp_path)
    raw = sqlite3.connect(path)
    try:
        columns = [row[1] for row in raw.execute(f"PRAGMA table_info({MARKER_TABLE})")]
        assert columns == ["marker_id", "active", "set_at", "set_by", "set_reason",
                           "cleared_at", "cleared_by"]
        before = [tuple(row) for row in raw.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]
    finally:
        raw.close()

    from core.state_attempt_schema import initialize
    from core.state_attempts import SCHEMA
    initialize(service.db, SCHEMA)
    initialize(service.db, SCHEMA)
    with sqlite3.connect(path) as raw:
        after = [tuple(row) for row in raw.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]
        assert after == before

    conn = _connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {MARKER_TABLE}(marker_id,active,set_at,set_by,set_reason,"
                "cleared_at,cleared_by) VALUES(2,1,?,?,?,NULL,NULL)", (NOW, "a", "r"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {MARKER_TABLE}(marker_id,active,set_at,set_by,set_reason,"
                "cleared_at,cleared_by) VALUES(1,2,?,?,?,NULL,NULL)", (NOW, "a", "r"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {MARKER_TABLE}(marker_id,active,set_at,set_by,set_reason,"
                "cleared_at,cleared_by) VALUES(1,1,?,?,?,?,NULL)", (NOW, "a", "r", NOW))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {MARKER_TABLE}(marker_id,active,set_at,set_by,set_reason,"
                "cleared_at,cleared_by) VALUES(1,0,?,?,?,NULL,?)", (NOW, "a", "r", "b"))
        conn.execute(
            f"INSERT INTO {MARKER_TABLE}(marker_id,active,set_at,set_by,set_reason,"
            "cleared_at,cleared_by) VALUES(1,0,?,?,?,?,?)", (NOW, "a", "r", NOW, "b"))
        assert conn.execute(f"SELECT count(*) FROM {MARKER_TABLE}").fetchone()[0] == 1
    finally:
        conn.close()


# ------------------------------------------------------------------ privacy
def test_marker_is_private_unprojected_and_refused_on_untrusted(tmp_path):
    assert MARKER_TABLE in PRIVATE_STATE_TABLES
    assert MARKER_TABLE not in PUBLIC_STATE_TABLES
    assert MARKER_TABLE not in PROJECTIONS
    from tests.support import state_canaries as canaries
    db = canaries.new_database(tmp_path, "canary-marker.sqlite")
    present = canaries.canary_presence(db.db_path)
    assert present[MARKER_TABLE] is True

    from core.state_commands import ProjectPrivate
    untrusted = StateGraphStore(db, project_read_trusted=False)
    for sql in (f"SELECT * FROM {MARKER_TABLE}",
                f"SELECT count(*) FROM main.{MARKER_TABLE}"):
        with pytest.raises(ProjectPrivate):
            with untrusted.transaction() as conn:
                conn.execute(sql).fetchall()


# -------------------------------------------------------------- lifecycle API
def test_set_and_clear_lifecycle_validation_and_idempotence(tmp_path):
    service, path = _state(tmp_path)
    conn = _connect(path)
    try:
        assert custody.migration_marker(conn) is None
        for kwargs in ({"actor": "", "reason": "r"}, {"actor": "a", "reason": "  "},
                       {"actor": None, "reason": "r"}, {"actor": "a", "reason": None},
                       {"actor": "a" * 201, "reason": "r"},
                       {"actor": "a", "reason": "r" * 201}):
            with pytest.raises(StateConflict):
                custody.set_migration_marker(conn, now=NOW, **kwargs)
        with pytest.raises(StateConflict):
            custody.clear_migration_marker(conn, actor="", now=NOW)
        with pytest.raises(StateConflict):
            custody.clear_migration_marker(conn, actor="a" * 201, now=NOW)
        assert custody.clear_migration_marker(conn, actor="owner", now=NOW) == {
            "changed": False, "marker": None}

        # The API never commits: the caller owns the transaction.
        conn.execute("BEGIN IMMEDIATE")
        custody.set_migration_marker(conn, actor="owner", reason="M2 export", now=NOW)
        conn.rollback()
        assert custody.migration_marker(conn) is None

        first = _set_marker(conn)
        assert first["changed"] is True
        expected = {"active": True, "set_at": NOW, "set_by": "owner",
                    "set_reason": "M2 export", "cleared_at": None, "cleared_by": None}
        assert first["marker"] == expected
        assert custody.migration_marker(conn) == expected

        # Already active: idempotent no-op preserving the original audit fields.
        again = _set_marker(conn, actor="someone-else", reason="different")
        assert again["changed"] is False and again["marker"] == expected

        cleared = _clear_marker(conn, actor="owner-two")
        assert cleared["changed"] is True
        assert cleared["marker"]["active"] is False
        assert cleared["marker"]["cleared_at"] == LATER
        assert cleared["marker"]["cleared_by"] == "owner-two"
        assert cleared["marker"]["set_by"] == "owner"
        assert cleared["marker"]["set_reason"] == "M2 export"

        # Already cleared: idempotent no-op preserving the original audit fields.
        cleared_again = _clear_marker(conn, actor="owner-three")
        assert cleared_again["changed"] is False
        assert cleared_again["marker"] == cleared["marker"]

        # Re-set after clear records the new set fields and clears cleared_*.
        reset = _set_marker(conn, actor="owner-four", reason="M5 abort re-pause")
        assert reset["changed"] is True
        assert reset["marker"] == {
            "active": True, "set_at": NOW, "set_by": "owner-four",
            "set_reason": "M5 abort re-pause", "cleared_at": None, "cleared_by": None}
    finally:
        conn.close()


def test_missing_marker_table_reads_none_and_refuses_set_and_clear(tmp_path):
    _service, path = _state(tmp_path)
    conn = _connect(path)
    try:
        conn.execute(f"DROP TABLE {MARKER_TABLE}")
        assert custody.migration_marker(conn) is None
        with pytest.raises(StateConflict, match="missing"):
            custody.set_migration_marker(conn, actor="owner", reason="r", now=NOW)
        with pytest.raises(StateConflict, match="missing"):
            custody.clear_migration_marker(conn, actor="owner", now=NOW)
    finally:
        conn.close()


# --------------------------------------------------------- release pause path
def test_marker_pauses_release_plan_and_regimes_after_clear(tmp_path):
    _service, path = _state(tmp_path)
    conn = _connect(path)
    try:
        _data1, _commit1, digest1 = _artifact(conn, 101)
        _data2, _commit2, digest2 = _artifact(conn, 102)
        baseline = state_git_artifacts.release_plan(conn)
        assert set(baseline["digests"]) == {digest1, digest2}
        assert baseline["paused_by_migration"] is False
        assert baseline["migration_marker"] is None

        _set_marker(conn)
        plan = state_git_artifacts.release_plan(
            conn, window_days=7, retention_days=30, limit=5, max_payload_bytes=1024)
        assert plan["rule"] == "no-live-consumer@2/retention=30d"
        assert plan["window_days"] == 7 and plan["retention_days"] == 30
        assert plan["limit"] == 5 and plan["max_payload_bytes"] == 1024
        assert plan["rows"] == plan["payload_bytes"] == plan["raw_size"] == 0
        assert plan["deltas"] == plan["keyframes"] == 0
        assert plan["digests"] == [] and plan["selected"] == [] and plan["pinned"] == []
        assert plan["eligible_rows"] == plan["eligible_payload_bytes"] == 0
        assert plan["truncated"] is False
        assert plan["paused_by_migration"] is True
        assert plan["migration_marker"]["active"] is True
        assert plan["migration_marker"]["set_by"] == "owner"

        # release_bundles dry_run and apply both observe the pause and write nothing.
        recorder = _Recorder(conn)
        dry = state_git_artifacts.release_bundles(
            recorder, actor="fixture:release", admin=True, dry_run=True)
        applied = state_git_artifacts.release_bundles(
            recorder, actor="fixture:release", admin=True)
        for result in (dry, applied):
            assert result["paused_by_migration"] is True
            assert result["migration_marker"]["active"] is True
            assert result["rows"] == result["released_rows"] == 0
            assert result["digests"] == [] and result["selected"] == []
        for sql in recorder.calls:
            upper = sql.lstrip().upper()
            assert not upper.startswith(("INSERT", "UPDATE", "DELETE")), sql
            assert f"FROM {state_git_artifacts.BUNDLE_STORE}" not in sql, sql
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.BUNDLE_STORE}").fetchone()[0] == 2
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.RELEASE_TABLE}").fetchone()[0] == 0

        _clear_marker(conn, actor="owner")
        resumed = state_git_artifacts.release_plan(conn)
        assert resumed["paused_by_migration"] is False
        assert resumed["migration_marker"]["active"] is False
        assert set(resumed["digests"]) == {digest1, digest2}
        released = state_git_artifacts.release_bundles(
            conn, actor="fixture:release", admin=True)
        assert released["paused_by_migration"] is False
        assert released["released_rows"] == 2
        assert set(released["digests"]) == {digest1, digest2}
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.BUNDLE_STORE}").fetchone()[0] == 0
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.RELEASE_TABLE}").fetchone()[0] == 2
    finally:
        conn.close()


def test_c1_present_custody_skip_still_applies_with_cleared_marker(tmp_path):
    _service, path = _state(tmp_path)
    conn = _connect(path)
    try:
        skipped_data, skipped_commit, _skipped_digest = _artifact(conn, 201)
        _control_data, _control_commit, control_digest = _artifact(conn, 202)
        _set_marker(conn)
        _clear_marker(conn)
        conn.execute(
            "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
            ("other-project",
             "p-" + hashlib.sha256(b"other-project").hexdigest(), NOW))
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
            ("other-project", skipped_commit, "e" * 40,
             hashlib.sha256(skipped_data).hexdigest(), "d" * 64,
             custody.custody_ref(skipped_commit), NOW))
        plan = state_git_artifacts.release_plan(conn)
        assert plan["paused_by_migration"] is False
        assert plan["digests"] == [control_digest]
        released = state_git_artifacts.release_bundles(
            conn, actor="fixture:release", admin=True)
        assert released["released_rows"] == 1 and released["digests"] == [control_digest]
        assert state_git_artifacts.load_stored_bundle(
            conn, hashlib.sha256(skipped_data).hexdigest()) == skipped_data
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.BUNDLE_STORE}").fetchone()[0] == 1
    finally:
        conn.close()


def test_old_database_without_marker_table_behaves_as_before(tmp_path):
    _service, path = _state(tmp_path)
    conn = _connect(path)
    try:
        conn.execute(f"DROP TABLE {MARKER_TABLE}")
        _data, _commit, digest = _artifact(conn, 301)
        plan = state_git_artifacts.release_plan(conn)
        assert plan["paused_by_migration"] is False
        assert plan["migration_marker"] is None
        assert plan["digests"] == [digest]
        released = state_git_artifacts.release_bundles(
            conn, actor="fixture:release", admin=True)
        assert released["released_rows"] == 1 and released["digests"] == [digest]
        assert conn.execute(
            f"SELECT count(*) FROM {state_git_artifacts.BUNDLE_STORE}").fetchone()[0] == 0
    finally:
        conn.close()


# ----------------------------------------------------------------------- CLI
def test_cli_set_clear_marker_and_argument_refusals(tmp_path, capsys):
    _service, path = _host_fixture(tmp_path)
    tool = _tool()
    assert tool.main([str(path), "--set-migration-marker", "--actor", "owner",
                      "--reason", "M2 export"]) == 0
    set_summary = json.loads(capsys.readouterr().out)
    assert set_summary["database"] == str(path)
    assert set_summary["action"] == "set" and set_summary["changed"] is True
    assert set_summary["marker"]["active"] is True
    assert set_summary["marker"]["set_by"] == "owner"
    assert set_summary["marker"]["set_reason"] == "M2 export"

    conn = _connect(path)
    try:
        marker = custody.migration_marker(conn)
    finally:
        conn.close()
    assert marker == set_summary["marker"]

    assert tool.main([str(path), "--set-migration-marker", "--actor", "second",
                      "--reason", "another"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["changed"] is False and again["marker"] == marker

    assert tool.main([str(path), "--clear-migration-marker", "--actor", "owner"]) == 0
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["action"] == "clear" and cleared["changed"] is True
    assert cleared["marker"]["active"] is False
    assert cleared["marker"]["cleared_by"] == "owner"

    for argv in (
        [str(path), "--set-migration-marker", "--reason", "r"],
        [str(path), "--set-migration-marker", "--actor", "owner"],
        [str(path), "--set-migration-marker", "--actor", "  ", "--reason", "r"],
        [str(path), "--clear-migration-marker"],
        [str(path), "--clear-migration-marker", "--actor", ""],
        [str(path), "--set-migration-marker", "--clear-migration-marker",
         "--actor", "owner", "--reason", "r"],
        [str(path), "--set-migration-marker", "--apply",
         "--actor", "owner", "--reason", "r"],
    ):
        with pytest.raises(SystemExit) as refused:
            tool.main(argv)
        assert refused.value.code != 0
        capsys.readouterr()


def test_cli_refuses_missing_marker_table_with_clear_upgrade_error(tmp_path, capsys):
    _service, path = _host_fixture(tmp_path)
    conn = _connect(path)
    try:
        conn.execute(f"DROP TABLE {MARKER_TABLE}")
    finally:
        conn.close()
    tool = _tool()
    for argv in (
        [str(path), "--set-migration-marker", "--actor", "owner", "--reason", "r"],
        [str(path), "--clear-migration-marker", "--actor", "owner"],
    ):
        with pytest.raises(SystemExit) as refused:
            tool.main(argv)
        assert refused.value.code != 0
        message = str(refused.value)
        assert "start the server once" in message or "start the server once" in capsys.readouterr().err
        capsys.readouterr()


def test_cli_projection_and_apply_report_pause_without_mutation(tmp_path, capsys):
    _service, path = _host_fixture(tmp_path)
    conn = _connect(path)
    try:
        _data1, _commit1, digest1 = _artifact(conn, 401)
        _data2, _commit2, digest2 = _artifact(conn, 402)
    finally:
        conn.close()
    tool = _tool()
    assert tool.main([str(path), "--set-migration-marker", "--actor", "owner",
                      "--reason", "M2 export"]) == 0
    capsys.readouterr()

    def rows():
        raw = _connect(path)
        try:
            store = [(row["bundle_sha256"], bytes(row["payload"])) for row in raw.execute(
                f"SELECT bundle_sha256,payload FROM {state_git_artifacts.BUNDLE_STORE} "
                "ORDER BY bundle_sha256")]
            releases = raw.execute(
                f"SELECT count(*) FROM {state_git_artifacts.RELEASE_TABLE}").fetchone()[0]
            return store, releases
        finally:
            raw.close()

    before_rows = rows()
    assert {digest for digest, _bytes in before_rows[0]} == {digest1, digest2}
    assert before_rows[1] == 0
    before_hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()

    assert tool.main([str(path)]) == 0
    captured = capsys.readouterr()
    projection = json.loads(captured.out)
    assert projection["dry_run"] is True
    assert projection["paused_by_migration"] is True
    assert projection["migration_marker"]["active"] is True
    assert projection["rows"] == projection["payload_bytes"] == projection["raw_size"] == 0
    assert projection["digests"] == [] and projection["batches"] == 0
    assert projection["eligible_rows"] == 0
    assert "paused by the migration marker" in captured.err
    assert rows() == before_rows
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == before_hash

    assert tool.main([str(path), "--apply", "--actor", "fixture:release"]) == 0
    captured = capsys.readouterr()
    applied = json.loads(captured.out)
    assert applied["dry_run"] is False
    assert applied["paused_by_migration"] is True
    assert applied["migration_marker"]["active"] is True
    assert applied["rows"] == applied["released_rows"] == 0
    assert applied["digests"] == [] and applied["batches"] == 0
    assert "paused by the migration marker" in captured.err
    assert rows() == before_rows
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == before_hash

    assert tool.main([str(path), "--clear-migration-marker", "--actor", "owner"]) == 0
    capsys.readouterr()
    assert tool.main([str(path)]) == 0
    captured = capsys.readouterr()
    projection = json.loads(captured.out)
    assert projection["paused_by_migration"] is False
    assert set(projection["digests"]) == {digest1, digest2}
    assert rows() == before_rows

    assert tool.main([str(path), "--apply", "--actor", "fixture:release"]) == 0
    captured = capsys.readouterr()
    applied = json.loads(captured.out)
    assert applied["paused_by_migration"] is False
    assert applied["released_rows"] == 2 and set(applied["digests"]) == {digest1, digest2}
    assert rows() == ([], 2)
