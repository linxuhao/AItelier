"""Backup pair, restore verification and maintenance gate for platform Git custody.

Covers the frozen acceptance contract b1/b2/b4 of
``state.platform-git-custody.backup-restore-20261218``
(design/state_platform_git_custody.md sections 5.2, 7, 8.9):

- b1: the durable maintenance/backup gate pauses release and GC (not intake or
  materialization); the pair tool takes a WAL-safe SQLite snapshot with
  ``sqlite3.Connection.backup`` before snapshotting every per-project platform
  repository, records DB/per-repo times, refs and digests in the manifest,
  releases the gate, keeps the old bundle store bytes unchanged, and a delivery
  during the snapshot remains safe and restorable.
- b2: restore verification opens the restored DB and verifies every present
  custody row's repository/ref/commit/tree/closure/digest; a missing or corrupt
  ref refuses that commit by name (never silently falling back); a DB backup
  without the matching repository snapshot refuses affected commits by name;
  restoring the full pair materializes a present commit to its exact tree; the
  restart requirement after in-place DB replacement is documented.
- b4: custody feature flag stays default-off; tests run through real entry
  points.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess

import pytest

from core import state_git_artifacts as artifacts
from core import state_git_custody as custody
from core import state_git_custody_backup as backup
from core import state_git_custody_intake as intake
from core import state_git_custody_reads as reads
from core.state_database import StateDatabase
from core.state_graph import StateConflict
from core.state_service import StateService

ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-18T00:00:00+00:00"
LATER = "2026-12-19T00:00:00+00:00"


# ------------------------------------------------------------------ helpers
def _git_env():
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-backup-home",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    return env


_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "Custody Backup Test",
    "GIT_AUTHOR_EMAIL": "custody-backup@example.invalid",
    "GIT_COMMITTER_NAME": "Custody Backup Test",
    "GIT_COMMITTER_EMAIL": "custody-backup@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def _git(repo, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        env={**_git_env(), **_COMMIT_ENV}, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr[-500:]}")
    return result


def _init_repo(path: Path, *, name: str = "base.txt", payload: str = "base\n") -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Custody Backup Test")
    _git(path, "config", "user.email", "custody-backup@example.invalid")
    if name is not None:
        (path / name).write_text(payload, encoding="utf-8")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "base")
    return path


def _commit_file(repo: Path, name: str, payload: str, message: str) -> str:
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _bundle(repo: Path, path: Path, commit: str) -> dict:
    path = Path(path)
    ref = f"refs/test-bundle/{commit}"
    _git(repo, "update-ref", ref, commit)
    try:
        _git(repo, "bundle", "create", str(path), ref)
    finally:
        _git(repo, "update-ref", "-d", ref, check=False)
    raw = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def _tree(repo, commit: str) -> str:
    return _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()


def _node(key):
    return {"key": key, "goal": "Goal " + key,
            "acceptance": [{"id": "review", "kind": "review",
                            "description": "Reviewed"}]}


def _state(tmp_path, monkeypatch, *, projects=("project-a", "project-b")):
    home = tmp_path / "aitelier-home"
    monkeypatch.setenv("AITELIER_HOME", str(home))
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    service = StateService(
        StateDatabase(str(tmp_path / "state.sqlite")),
        actor="test", project_read_trusted=True)
    for project_id in projects:
        service.create_project(project_id, project_id)
        service.store.add_nodes(project_id, [_node("review")])
    return service, home


def _deliver(service, project_id: str, commit: str, bundle: dict):
    return intake.deliver_intake(
        service.store, project_id=project_id, commit_sha=commit,
        descriptor={"path": bundle["path"], "sha256": bundle["sha256"]},
        free_floor=0)


def _store_old_bundle(service, seed: int = 7):
    data = random.Random(seed).randbytes(8192)
    digest = hashlib.sha256(data).hexdigest()
    commit = hashlib.sha1(data).hexdigest()
    with service.store.transaction(write=True) as conn:
        artifacts.store_candidate(conn, {
            "commit_sha": commit, "tree_sha": "e" * 40,
            "bundle_sha256": digest,
            "retained_ref": artifacts.typed_ref(digest),
            "bundle_bytes": data,
        })
    return data, commit, digest


def _old_store_rows(conn):
    rows = conn.execute(
        "SELECT bundle_sha256,codec,base_sha256,raw_size,payload,created_at "
        "FROM state_git_bundle_store ORDER BY bundle_sha256").fetchall()
    return [tuple(row) for row in rows]


def _artifact_row(conn, commit):
    row = conn.execute(
        "SELECT commit_sha,tree_sha,bundle_sha256,retained_ref,bundle_bytes,created_at "
        "FROM state_git_artifacts WHERE commit_sha=?", (commit,)).fetchone()
    return None if row is None else tuple(row)


def _connect(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _tool():
    spec = importlib.util.spec_from_file_location(
        "backup_platform_custody_cli",
        ROOT / "tools" / "backup_platform_custody.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- gate (b1)
def test_durable_maintenance_gate_pauses_release_and_gc_not_intake_or_materialization(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    old_data, old_commit, old_digest = _store_old_bundle(service)
    producer = _init_repo(tmp_path / "producer")
    c1 = _commit_file(producer, "one.txt", "one\n", "one")
    _deliver(service, "project-a", c1, _bundle(producer, tmp_path / "c1.bundle", c1))

    db_path = service.db.db_path
    writer_conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    writer_conn.row_factory = sqlite3.Row
    writer_conn.execute("PRAGMA busy_timeout=60000")
    try:
        baseline = artifacts.release_plan(writer_conn)
        assert old_digest in baseline["digests"]
        assert baseline["paused_by_maintenance_gate"] is False
        assert baseline["maintenance_gate"] is None

        # Gate acquired in the DB, committed; visible through a fresh connection.
        writer_conn.execute("BEGIN IMMEDIATE")
        acquired = backup.set_maintenance_gate(
            writer_conn, actor="backup-operator", reason="nightly backup", now=NOW)
        writer_conn.commit()
        assert acquired["changed"] is True and acquired["gate"]["active"] is True
        reader = _connect(db_path)
        try:
            gate = backup.maintenance_gate(reader)
            assert gate["active"] is True
            assert gate["set_by"] == "backup-operator"
            assert gate["set_reason"] == "nightly backup"
            pause = backup.release_gc_pause(reader)
            assert pause["paused"] is True
            assert pause["paused_by_maintenance_gate"] is True
            assert pause["paused_by_migration"] is False
            # A second holder cannot steal the durable gate.
            with pytest.raises(StateConflict, match="already held"):
                writer_conn.execute("BEGIN IMMEDIATE")
                try:
                    backup.set_maintenance_gate(writer_conn, actor="other", reason="x")
                finally:
                    writer_conn.rollback()
        finally:
            reader.close()

        # Release plane observes the gate: plan empty, no ledger/store writes.
        plan = artifacts.release_plan(writer_conn, window_days=7, retention_days=30,
                                      limit=5, max_payload_bytes=1024)
        assert plan["paused_by_maintenance_gate"] is True
        assert plan["paused_by_migration"] is False
        assert plan["migration_marker"] is None
        assert plan["maintenance_gate"]["active"] is True
        assert plan["rows"] == plan["payload_bytes"] == plan["raw_size"] == 0
        assert plan["digests"] == [] and plan["selected"] == [] and plan["pinned"] == []
        assert plan["eligible_rows"] == plan["eligible_payload_bytes"] == 0
        dry = artifacts.release_bundles(
            writer_conn, actor="backup-test", admin=True, dry_run=True)
        applied = artifacts.release_bundles(
            writer_conn, actor="backup-test", admin=True)
        for result in (dry, applied):
            assert result["paused_by_maintenance_gate"] is True
            assert result["released_rows"] == 0 and result["digests"] == []
        assert writer_conn.execute(
            "SELECT count(*) FROM state_git_bundle_releases").fetchone()[0] == 0
        assert writer_conn.execute(
            "SELECT count(*) FROM state_git_bundle_store").fetchone()[0] == 1
        assert bytes(writer_conn.execute(
            "SELECT payload FROM state_git_bundle_store WHERE bundle_sha256=?",
            (old_digest,)).fetchone()[0]) == old_data
        # The operator release tool observes the same pause and writes nothing.
        spec = importlib.util.spec_from_file_location(
            "release_bundle_store_gate", ROOT / "tools" / "release_bundle_store.py")
        release_tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release_tool)
        projected = release_tool.release(db_path, apply=False)
        applied_cli = release_tool.release(db_path, apply=True, actor="backup-test")
        assert projected["rows"] == 0 and projected["digests"] == []
        assert applied_cli["released_rows"] == 0 and applied_cli["digests"] == []
        assert writer_conn.execute(
            "SELECT count(*) FROM state_git_bundle_releases").fetchone()[0] == 0
        # GC maintenance is paused as well.
        with pytest.raises(StateConflict, match="maintenance/backup gate"):
            backup.require_gc_maintenance_allowed(writer_conn)

        # Intake is NOT blocked: deliver a new commit while the gate is held.
        c2 = _commit_file(producer, "two.txt", "two\n", "two")
        delivered = _deliver(
            service, "project-a", c2, _bundle(producer, tmp_path / "c2.bundle", c2))
        assert delivered["commit_sha"] == c2
        with _connect(db_path) as check:
            assert check.execute(
                "SELECT state FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (c2,)).fetchone()[0] == "present"
        # Materialization is NOT blocked either.
        destination = _init_repo(tmp_path / "destination")
        materialized = reads.materialize_project_base(
            service.store, "project-a", c2, str(destination))
        assert materialized["commit_sha"] == c2
        assert materialized["tree_sha"] == _tree(producer, c2)
        assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + c2).stdout.strip() == c2
        assert _git(destination, "show", c2 + ":two.txt").stdout == "two\n"

        # Release resumes after clearing the gate.
        writer_conn.execute("BEGIN IMMEDIATE")
        cleared = backup.clear_maintenance_gate(
            writer_conn, actor="backup-operator", now=LATER)
        writer_conn.commit()
        assert cleared["changed"] is True
        assert cleared["gate"]["active"] is False
        resumed = artifacts.release_plan(writer_conn)
        assert resumed["paused_by_maintenance_gate"] is False
        assert old_digest in resumed["digests"]
        assert backup.maintenance_gate(writer_conn)["active"] is False
        backup.require_gc_maintenance_allowed(writer_conn)
        released = artifacts.release_bundles(
            writer_conn, actor="backup-test", admin=True)
        assert released["released_rows"] == 1
        assert released["digests"] == [old_digest]
        assert writer_conn.execute(
            "SELECT count(*) FROM state_git_bundle_store").fetchone()[0] == 0
    finally:
        writer_conn.close()


def test_gate_table_missing_fails_closed_on_acquire_and_old_db_still_releases(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    _data, _commit, digest = _store_old_bundle(service)
    conn = sqlite3.connect(service.db.db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"DROP TABLE {backup.MAINTENANCE_GATE_TABLE}")
        assert backup.maintenance_gate(conn) is None
        assert backup.release_gc_pause(conn)["paused"] is False
        with pytest.raises(StateConflict, match="missing"):
            conn.execute("BEGIN IMMEDIATE")
            try:
                backup.set_maintenance_gate(conn, actor="a", reason="r")
            finally:
                conn.rollback()
        with pytest.raises(StateConflict, match="missing"):
            backup.clear_maintenance_gate(conn, actor="a")
        plan = artifacts.release_plan(conn)
        assert plan["paused_by_maintenance_gate"] is False
        assert digest in plan["digests"]
    finally:
        conn.close()


# --------------------------------------------------------- backup pair (b1)
def test_backup_pair_orders_db_before_repos_records_manifest_and_delivery_is_safe(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    old_data, old_commit, old_digest = _store_old_bundle(service, seed=11)
    producer = _init_repo(tmp_path / "producer")
    c1 = _commit_file(producer, "one.txt", "one\n", "one")
    _deliver(service, "project-a", c1, _bundle(producer, tmp_path / "c1.bundle", c1))
    db_path = service.db.db_path
    with service.store.transaction() as conn:
        old_store_before = _old_store_rows(conn)
        old_artifact_before = _artifact_row(conn, old_commit)

    delivered_during_snapshot = {}
    real_backup_db = backup.backup_state_database

    def _backup_then_deliver(source, destination, **kwargs):
        result = real_backup_db(source, destination, **kwargs)
        # This runs AFTER the DB snapshot and BEFORE repository snapshots.
        with _connect(db_path) as check:
            gate = backup.maintenance_gate(check)
            assert gate["active"] is True
            pause = backup.release_gc_pause(check)
            assert pause["paused_by_maintenance_gate"] is True
            assert pause["paused"] is True
        c2 = _commit_file(producer, "two.txt", "two\n", "two")
        delivered = _deliver(
            service, "project-a", c2, _bundle(producer, tmp_path / "c2.bundle", c2))
        assert delivered["commit_sha"] == c2
        delivered_during_snapshot["commit"] = c2
        return result

    monkeypatch.setattr(backup, "backup_state_database", _backup_then_deliver)
    backup_dir = tmp_path / "backup-set"
    manifest = backup.create_backup_pair(
        db_path, backup_dir, actor="backup-operator", reason="nightly backup")

    assert delivered_during_snapshot["commit"]
    c2 = delivered_during_snapshot["commit"]
    # The gate is released after the pair completes.
    with _connect(db_path) as check:
        gate = backup.maintenance_gate(check)
        assert gate["active"] is False and gate["cleared_by"] == "backup-operator"
        assert backup.release_gc_pause(check)["paused_by_maintenance_gate"] is False
        assert _old_store_rows(check) == old_store_before
        assert _artifact_row(check, old_commit) == old_artifact_before
        assert bytes(check.execute(
            "SELECT payload FROM state_git_bundle_store WHERE bundle_sha256=?",
            (old_digest,)).fetchone()[0]) == old_data

    # Manifest records format, DB snapshot time/digest, repo snapshot time/refs/digest.
    assert json.loads((backup_dir / backup.MANIFEST_FILENAME).read_text())["format"] == \
        backup.BACKUP_FORMAT
    db_entry = manifest["database"]
    assert db_entry["file"] == backup.DATABASE_FILENAME
    assert db_entry["method"] == "sqlite3.Connection.backup"
    db_file = backup_dir / backup.DATABASE_FILENAME
    assert hashlib.sha256(db_file.read_bytes()).hexdigest() == db_entry["sha256"]
    assert db_file.stat().st_size == db_entry["size"]
    assert db_entry["snapshot_started_at"] <= db_entry["snapshot_completed_at"]
    assert manifest["ordering"] == "database-snapshot-before-repository-snapshots"
    assert manifest["gate"]["actor"] == "backup-operator"
    assert manifest["gate"]["acquired_at"] and manifest["gate"]["released_at"]
    assert "restart" in manifest["restore_note"].lower()
    assert "state_schema_setup" in manifest["restore_note"]

    repos = manifest["repositories"]
    assert len(repos) == 1
    repo_entry = repos[0]
    assert repo_entry["project_id"] == "project-a"
    assert repo_entry["repo_key"] == custody.repo_key("project-a")
    assert repo_entry["format"] == "git-bundle"
    assert repo_entry["snapshot_file"] == (
        f"{backup.REPOS_DIRNAME}/{custody.repo_key('project-a')}.bundle")
    bundle_file = backup_dir / repo_entry["snapshot_file"]
    assert hashlib.sha256(bundle_file.read_bytes()).hexdigest() == repo_entry["sha256"]
    assert bundle_file.stat().st_size == repo_entry["size"]
    # Strict ordering: DB snapshot completed before repository snapshot started.
    assert db_entry["snapshot_completed_at"] < repo_entry["snapshot_started_at"]
    assert repo_entry["snapshot_started_at"] <= repo_entry["snapshot_completed_at"]
    # Every ref present before the repository snapshot (including the delivery
    # made during the backup) is recorded and inside the bundle.
    assert repo_entry["refs"][custody.custody_ref(c1)] == c1
    assert repo_entry["refs"][custody.custody_ref(c2)] == c2

    # The DB backup snapshot has c1's present row (committed before it) and NOT
    # c2's (delivered after the DB snapshot); the extra c2 ref in the repo
    # snapshot is harmless.
    restored_home = tmp_path / "restored-home"
    report = backup.restore_backup_pair(
        backup_dir, restored_home / "state.sqlite",
        restored_home / custody.ROOT_DIRNAME)
    assert report["ok"] is True, report
    assert report["checked"] == 1 and report["verified_count"] == 1
    assert report["verified"][0]["commit_sha"] == c1
    assert report["cleared_backup_gate"] is True
    with _connect(restored_home / "state.sqlite") as check:
        assert check.execute(
            "SELECT state FROM state_git_custody WHERE commit_sha=?", (c1,)).fetchone()[0] \
            == "present"
        assert check.execute(
            "SELECT count(*) FROM state_git_custody WHERE commit_sha=?", (c2,)).fetchone()[0] == 0
        # Old bundle store bytes in the backup snapshot are unchanged.
        assert _old_store_rows(check) == old_store_before
        assert _artifact_row(check, old_commit) == old_artifact_before
        assert bytes(check.execute(
            "SELECT payload FROM state_git_bundle_store WHERE bundle_sha256=?",
            (old_digest,)).fetchone()[0]) == old_data
        assert backup.maintenance_gate(check)["active"] is False

    # The live delivery c2 is still safely present and materializable.
    destination = _init_repo(tmp_path / "live-destination")
    live_mat = reads.materialize_project_base(
        service.store, "project-a", c2, str(destination))
    assert live_mat["commit_sha"] == c2 == \
        _git(destination, "rev-parse", "refs/aitelier/artifacts/" + c2).stdout.strip()


def test_backup_state_database_uses_sqlite_backup_not_raw_copy_on_live_wal(
        tmp_path, monkeypatch):
    db_path = tmp_path / "live.sqlite"
    live = sqlite3.connect(str(db_path))
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE items(value TEXT)")
    live.execute("INSERT INTO items VALUES ('committed-in-wal')")
    live.commit()
    # Keep a connection open with an uncheckpointed WAL containing the row.
    assert (tmp_path / "live.sqlite-wal").exists()

    def _forbidden(*args, **kwargs):
        raise AssertionError("backup must not raw-copy the live database")

    monkeypatch.setattr(shutil, "copyfile", _forbidden)
    monkeypatch.setattr(shutil, "copy", _forbidden)
    monkeypatch.setattr(shutil, "copy2", _forbidden)
    monkeypatch.setattr(shutil, "copytree", _forbidden)

    result = backup.backup_state_database(db_path, tmp_path / "snapshot.sqlite")
    live.close()
    try:
        assert result["method"] == "sqlite3.Connection.backup"
        assert result["size"] > 0
        snapshot = sqlite3.connect(str(tmp_path / "snapshot.sqlite"))
        try:
            assert snapshot.execute("SELECT value FROM items").fetchall() == \
                [("committed-in-wal",)]
            assert snapshot.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        finally:
            snapshot.close()
        assert hashlib.sha256((tmp_path / "snapshot.sqlite").read_bytes()).hexdigest() == \
            result["sha256"]
    finally:
        live.close()


# -------------------------------------------------------- restore verify (b2)
def test_restore_full_pair_verifies_and_materializes_present_commits_to_exact_tree(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    old_data, _old_commit, old_digest = _store_old_bundle(service, seed=13)
    producer_a = _init_repo(tmp_path / "producer-a")
    c1 = _commit_file(producer_a, "one.txt", "alpha\n", "one")
    _deliver(service, "project-a", c1, _bundle(producer_a, tmp_path / "a1.bundle", c1))
    tree1 = _tree(producer_a, c1)
    producer_b = _init_repo(tmp_path / "producer-b")
    c2 = _commit_file(producer_b, "two.txt", "beta\n", "two")
    _deliver(service, "project-b", c2, _bundle(producer_b, tmp_path / "b1.bundle", c2))
    tree2 = _tree(producer_b, c2)

    backup_dir = tmp_path / "backup-set"
    manifest = backup.create_backup_pair(
        service.db.db_path, backup_dir, actor="backup-operator")
    assert len(manifest["repositories"]) == 2
    backup_dir_manifest = manifest

    restored_home = tmp_path / "restored-home"
    restored_db = restored_home / "state.sqlite"
    restored_root = restored_home / custody.ROOT_DIRNAME
    report = backup.restore_backup_pair(backup_dir, restored_db, restored_root)
    assert report["ok"] is True, report
    assert report["checked"] == 2 and report["verified_count"] == 2
    assert report["refused"] == []
    assert report["restart_required_after_in_place_database_replace"] is True
    assert "restart" in report["restore_note"].lower()
    assert "state_schema_setup" in report["restore_note"]
    for repo_report in report["repositories"].values():
        assert repo_report["fsck_ok"] is True
        assert repo_report["ok"] is True
    # Manifest repo snapshot files and restored refs agree.
    for entry in backup_dir_manifest["repositories"]:
        restored_repo = restored_root / (entry["repo_key"] + ".git")
        for ref, target in entry["refs"].items():
            assert custody.ref_value(restored_repo, ref) == target

    # Read-only verify of the already restored pair agrees.
    verify = backup.verify_restored_pair(backup_dir, restored_db, restored_root)
    assert verify["ok"] is True and verify["verified_count"] == 2

    # Old bundle store bytes in restored DB are unchanged.
    with _connect(restored_db) as check:
        assert bytes(check.execute(
            "SELECT payload FROM state_git_bundle_store WHERE bundle_sha256=?",
            (old_digest,)).fetchone()[0]) == old_data
        assert bytes(check.execute(
            "SELECT bundle_bytes FROM state_git_artifacts").fetchone()[0]) == b""

    # Restored DB's maintenance gate row was cleared so release/GC is not stuck.
    with _connect(restored_db) as check:
        assert backup.maintenance_gate(check)["active"] is False
        assert backup.release_gc_pause(check)["paused"] is False

    # Materialize both present commits from the restored pair to their exact trees.
    monkeypatch.setenv("AITELIER_HOME", str(restored_home))
    restored_service = StateService(
        StateDatabase(str(restored_db)), actor="restored", project_read_trusted=True)
    destination = _init_repo(tmp_path / "materialize-destination")
    for project_id, commit, tree, filename, content in (
            ("project-a", c1, tree1, "one.txt", "alpha\n"),
            ("project-b", c2, tree2, "two.txt", "beta\n")):
        result = reads.materialize_project_base(
            restored_service.store, project_id, commit, str(destination))
        assert result is not None
        assert result["commit_sha"] == commit
        assert result["tree_sha"] == tree
        assert result["custody"] == reads.PLATFORM_CUSTODY_LABEL
        assert _tree(destination, commit) == tree
        assert _git(destination, "show", f"{commit}:{filename}").stdout == content


def test_restore_refuses_missing_and_corrupt_refs_by_commit_name_never_falls_back(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    producer = _init_repo(tmp_path / "producer")
    commit = _commit_file(producer, "one.txt", "one\n", "one")
    _deliver(service, "project-a", commit,
             _bundle(producer, tmp_path / "c1.bundle", commit))
    backup_dir = tmp_path / "backup-set"
    backup.create_backup_pair(service.db.db_path, backup_dir, actor="backup-operator")
    ref = custody.custody_ref(commit)

    def _fresh_restore(name):
        home = tmp_path / name
        db = home / "state.sqlite"
        root = home / custody.ROOT_DIRNAME
        report = backup.restore_backup_pair(backup_dir, db, root)
        assert report["ok"] is True
        return db, root

    # 1. Missing ref refuses that commit by name and never falls back.
    db, root = _fresh_restore("restore-missing-ref")
    repo = custody.project_repo_path("project-a", root)
    _git(repo, "update-ref", "-d", ref)
    verify = backup.verify_restored_pair(backup_dir, db, root)
    assert verify["ok"] is False
    assert verify["checked"] == 1 and verify["verified_count"] == 0
    assert [entry["commit_sha"] for entry in verify["refused"]] == [commit]
    assert commit in verify["refused"][0]["reason"]
    assert verify["refused"][0]["kind"] == "missing_ref"

    # The reader refuses the commit by name instead of silently falling back.
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "restore-missing-ref"))
    restored_service = StateService(
        StateDatabase(str(db)), actor="restored", project_read_trusted=True)
    destination = _init_repo(tmp_path / "missing-ref-destination")
    with pytest.raises(StateConflict) as raised:
        reads.materialize_project_base(
            restored_service.store, "project-a", commit, str(destination))
    assert commit in str(raised.value)
    assert "missing" in str(raised.value)
    assert "refs/aitelier/artifacts/" not in _git(destination, "for-each-ref").stdout

    # 2. Corrupt ref (points elsewhere) refuses that commit by name.
    db2, root2 = _fresh_restore("restore-corrupt-ref")
    repo2 = custody.project_repo_path("project-a", root2)
    ref_file = repo2 / Path(ref)
    ref_file.parent.mkdir(parents=True, exist_ok=True)
    ref_file.write_text("f" * 40 + "\n", encoding="utf-8")
    verify2 = backup.verify_restored_pair(backup_dir, db2, root2)
    assert verify2["ok"] is False
    assert verify2["verified_count"] == 0
    assert [entry["commit_sha"] for entry in verify2["refused"]] == [commit]
    assert commit in verify2["refused"][0]["reason"]
    assert verify2["refused"][0]["kind"] in ("corrupt_ref", "fsck")

    # 3. Missing object / corrupt pack refuses that commit by name (full fsck/closure).
    db3, root3 = _fresh_restore("restore-corrupt-object")
    repo3 = custody.project_repo_path("project-a", root3)
    packs = sorted((repo3 / "objects" / "pack").glob("*.pack"))
    assert packs, "restored repository should hold a pack"
    for pack in packs:
        pack.unlink()
    verify3 = backup.verify_restored_pair(backup_dir, db3, root3)
    assert verify3["ok"] is False
    assert verify3["verified_count"] == 0
    assert [entry["commit_sha"] for entry in verify3["refused"]] == [commit]
    assert commit in verify3["refused"][0]["reason"]


def test_db_backup_without_repository_snapshot_refuses_affected_commits_by_name(
        tmp_path, monkeypatch):
    service, _home = _state(tmp_path, monkeypatch)
    producer = _init_repo(tmp_path / "producer")
    c1 = _commit_file(producer, "one.txt", "one\n", "one")
    _deliver(service, "project-a", c1, _bundle(producer, tmp_path / "c1.bundle", c1))
    c2 = _commit_file(producer, "two.txt", "two\n", "two")
    _deliver(service, "project-b", c2, _bundle(producer, tmp_path / "c2.bundle", c2))

    # A DB-only backup: the custody root handed to the backup tool has no repos.
    empty_root = tmp_path / "empty-custody-root"
    empty_root.mkdir()
    backup_dir = tmp_path / "db-only-backup"
    manifest = backup.create_backup_pair(
        service.db.db_path, backup_dir, custody_root=empty_root,
        actor="backup-operator")
    assert manifest["repositories"] == []

    restored_home = tmp_path / "restored-db-only"
    restored_db = restored_home / "state.sqlite"
    restored_root = restored_home / custody.ROOT_DIRNAME
    report = backup.restore_backup_pair(backup_dir, restored_db, restored_root)
    assert report["ok"] is False
    assert report["checked"] == 2 and report["verified_count"] == 0
    refused_commits = {entry["commit_sha"] for entry in report["refused"]}
    assert refused_commits == {c1, c2}
    for entry in report["refused"]:
        assert entry["kind"] == "missing_repo_snapshot"
        assert entry["commit_sha"] in entry["reason"]
        assert "no repository snapshot" in entry["reason"]
    # A DB-only restoration cannot materialize the present commit either; the
    # reader names the commit rather than silently falling back to old store bytes.
    monkeypatch.setenv("AITELIER_HOME", str(restored_home))
    restored_service = StateService(
        StateDatabase(str(restored_db)), actor="restored", project_read_trusted=True)
    destination = _init_repo(tmp_path / "db-only-destination")
    with pytest.raises(StateConflict) as raised:
        reads.materialize_project_base(
            restored_service.store, "project-a", c1, str(destination))
    assert c1 in str(raised.value)


# ------------------------------------------------------------------ CLI (b1/b2)
def test_backup_cli_backup_gate_status_restore_and_verify_modes(tmp_path, monkeypatch, capsys):
    service, _home = _state(tmp_path, monkeypatch)
    producer = _init_repo(tmp_path / "producer")
    commit = _commit_file(producer, "one.txt", "one\n", "one")
    _deliver(service, "project-a", commit,
             _bundle(producer, tmp_path / "c1.bundle", commit))
    tool = _tool()
    backup_dir = tmp_path / "cli-backup"

    assert tool.main([service.db.db_path, "--backup-dir", str(backup_dir),
                      "--actor", "cli-operator", "--reason", "cli backup"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["format"] == backup.BACKUP_FORMAT
    assert (backup_dir / backup.MANIFEST_FILENAME).exists()

    assert tool.main([service.db.db_path, "--gate-status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["paused"] is False
    assert status["paused_by_maintenance_gate"] is False

    restored_home = tmp_path / "cli-restored"
    restored_db = restored_home / "state.sqlite"
    restored_root = restored_home / custody.ROOT_DIRNAME
    assert tool.main(["--restore", str(backup_dir), "--restore-db", str(restored_db),
                      "--restore-custody-root", str(restored_root)]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["ok"] is True and restored["verified_count"] == 1

    assert tool.main(["--verify-restore", str(backup_dir), "--restore-db", str(restored_db),
                      "--restore-custody-root", str(restored_root)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] is True and verified["verified_count"] == 1

    # Crash recovery: an active gate is visible and can be cleared explicitly.
    conn = sqlite3.connect(service.db.db_path, timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        backup.set_maintenance_gate(conn, actor="crashed-backup", reason="crashed",
                                    now=NOW)
        conn.commit()
    finally:
        conn.close()
    assert tool.main([service.db.db_path, "--gate-status"]) == 0
    paused_status = json.loads(capsys.readouterr().out)
    assert paused_status["paused_by_maintenance_gate"] is True
    assert tool.main([service.db.db_path, "--clear-gate", "--actor", "operator"]) == 0
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["changed"] is True and cleared["gate"]["active"] is False


def test_feature_flag_stays_default_off_and_restart_runbook_is_documented(monkeypatch):
    monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    assert custody.enabled() is False
    # The backup module never enables the custody feature flag by importing/using it.
    assert custody.enabled() is False
    design = (ROOT / "design" / "state_platform_git_custody.md").read_text(encoding="utf-8")
    assert "backend restart" in design
    assert "state_schema_setup" in design
    assert "state_git_custody_maintenance_gate" in design
