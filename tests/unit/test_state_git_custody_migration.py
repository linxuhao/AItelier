"""Owner-run migration tool for per-project platform Git custody (design 6/8.7).

Hermetic tests: real temporary Git repositories, real bundle bytes, a real
State database initialized through StateService/StateDatabase, and in-process
calls to the migration module and the CLI entry point. The disk-free probe is
patched through ``shutil.disk_usage`` so no test depends on the container's
actual free space.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from core import state_git_artifacts as artifacts
from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core import state_git_custody_migration as migration
from core.state_database import StateDatabase
from core.state_graph import StateConflict
from core.state_service import StateService

NOW1 = "2026-12-17T00:00:00+00:00"
NOW2 = "2026-12-17T00:00:02+00:00"
NOW3 = "2026-12-17T00:00:04+00:00"
DIGEST_RE = "0123456789abcdef"


# ------------------------------------------------------------------ git helpers
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-migration-home",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    if extra:
        env.update(extra)
    return env


def _commit_env(offset=0):
    date = f"2026-01-01T00:00:{offset:02d}Z"
    return {
        "GIT_AUTHOR_NAME": "Custody Migration Test",
        "GIT_AUTHOR_EMAIL": "custody-migration@example.invalid",
        "GIT_COMMITTER_NAME": "Custody Migration Test",
        "GIT_COMMITTER_EMAIL": "custody-migration@example.invalid",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }


def _git(repo, *args, input=None, check=True, env_extra=None):
    env = _git_env()
    if env_extra:
        env.update(env_extra)
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, text=True,
        env=env, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr[-500:]}")
    return result


def _commit_file(repo, name, data, message, offset=0):
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env_extra=_commit_env(offset))
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _tree_of(repo, commit):
    return _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()


def _bundle_bytes(repo, path, *revs):
    path = Path(path)
    temp_refs = []
    args = []
    for rev in revs:
        if isinstance(rev, str) and len(rev) == 40 \
                and all(char in DIGEST_RE for char in rev):
            ref = f"refs/test-bundle/{rev}"
            _git(repo, "update-ref", ref, rev)
            temp_refs.append(ref)
            args.append(ref)
        else:
            args.append(rev)
    try:
        _git(repo, "bundle", "create", str(path), *args)
    finally:
        for ref in temp_refs:
            _git(repo, "update-ref", "-d", ref, check=False)
    raw = path.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def _make_two_commit_repo(tmp_path, name="src", shared_size=128 * 1024):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Migration Test")
    _git(repo, "config", "user.email", "custody-migration@example.invalid")
    shared = b"".join(
        hashlib.sha512(f"blob-block-{i}".encode()).digest()
        for i in range((shared_size // 64) + 1))[:shared_size]
    commit1 = _commit_file(repo, "shared.bin", shared, "first", offset=0)
    tree1 = _tree_of(repo, commit1)
    commit2 = _commit_file(repo, "second.txt", "second change\n", "second", offset=1)
    tree2 = _tree_of(repo, commit2)
    raw1, digest1 = _bundle_bytes(repo, tmp_path / f"{name}-1.bundle", commit1)
    raw2, digest2 = _bundle_bytes(repo, tmp_path / f"{name}-2.bundle", commit2)
    return {
        "repo": repo, "shared": shared,
        "commit1": commit1, "tree1": tree1, "raw1": raw1, "digest1": digest1,
        "commit2": commit2, "tree2": tree2, "raw2": raw2, "digest2": digest2,
    }


def _make_single_commit_repo(tmp_path, name="single", payload=None):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Migration Test")
    _git(repo, "config", "user.email", "custody-migration@example.invalid")
    if payload is None:
        payload = f"payload for {name}\n".encode()
    commit = _commit_file(repo, "only.txt", payload, "only " + name, offset=0)
    tree = _tree_of(repo, commit)
    raw, digest = _bundle_bytes(repo, tmp_path / f"{name}.bundle", commit)
    return {"repo": repo, "commit": commit, "tree": tree, "raw": raw, "digest": digest}


def _make_legacy_multi_head_bundle(tmp_path, name="legacy-src"):
    """October-shaped snapshot: many heads, no prereqs, candidate not a head."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Migration Test")
    _git(repo, "config", "user.email", "custody-migration@example.invalid")
    base = _commit_file(repo, "base.txt", b"base-content\n" * 32, "base", offset=0)
    _git(repo, "checkout", "-q", "-b", "other", base)
    other_head = _commit_file(
        repo, "other-only.bin", b"other-branch-only-blob\n" * 128, "other", offset=1)
    other_blob_oid = _git(repo, "rev-parse", other_head + ":other-only.bin").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    candidate = _commit_file(repo, "candidate.txt", "candidate-content\n", "candidate",
                             offset=2)
    tree = _tree_of(repo, candidate)
    main_head = _commit_file(repo, "head-only.txt", "head-only-content\n", "head",
                             offset=3)
    main_head_only_blob = _git(
        repo, "rev-parse", main_head + ":head-only.txt").stdout.strip()
    _git(repo, "update-ref", "refs/retained/heads/main", main_head)
    _git(repo, "update-ref", "refs/retained/remotes/origin/main", main_head)
    _git(repo, "update-ref", "refs/retained/remotes/origin/other", other_head)
    raw, digest = _bundle_bytes(
        repo, tmp_path / f"{name}.bundle",
        "refs/retained/heads/main",
        "refs/retained/remotes/origin/main",
        "refs/retained/remotes/origin/other")
    return {
        "repo": repo, "candidate": candidate, "tree": tree,
        "main_head": main_head, "other_head": other_head,
        "main_head_only_blob": main_head_only_blob,
        "other_blob_oid": other_blob_oid,
        "raw": raw, "digest": digest,
    }


def _all_objects(repo):
    result = _git(repo, "cat-file", "--batch-all-objects",
                  "--batch-check=%(objectname)", check=True)
    return {line.split()[0] for line in result.stdout.splitlines() if line.strip()}


def _closure_oids(repo, commit):
    result = _git(repo, "rev-list", "--objects", "--no-object-names", commit, check=True)
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


# --------------------------------------------------------------- db helpers
def _node(key):
    return {"key": key, "goal": "Goal " + key,
            "acceptance": [{"id": "review", "kind": "review",
                            "description": "Reviewed"}]}


@pytest.fixture
def disk(monkeypatch):
    class _Disk:
        free = 100 * 1024 ** 3

    state = _Disk()
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda _path: SimpleNamespace(total=200 * 1024 ** 3, used=0, free=state.free))
    return state


@pytest.fixture
def env(tmp_path, monkeypatch, disk):
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "aitelier-home"))
    return tmp_path


@pytest.fixture
def service(env):
    svc = StateService(
        StateDatabase(str(env / "state.sqlite")),
        actor="test", project_read_trusted=True)
    for project_id in ("project-a", "project-b", "project-c"):
        svc.create_project(project_id, project_id)
        svc.store.add_nodes(project_id, [
            _node("review"), _node("review2"), _node("review3")])
    return svc


_TOOL = None


def _tool():
    global _TOOL
    if _TOOL is None:
        path = Path(__file__).resolve().parents[2] / "tools" / "migrate_platform_custody.py"
        spec = importlib.util.spec_from_file_location("migrate_platform_custody_tool", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TOOL = module
    return _TOOL


def _add_old_artifact(service, commit, tree, raw, *, digest=None, retained_ref=None,
                      created_at=NOW1, inline=False, store=True):
    digest = digest or hashlib.sha256(raw).hexdigest()
    with service.store.transaction(write=True) as conn:
        if store:
            artifacts.store_bundle(conn, digest, raw)
        ref = retained_ref if retained_ref is not None else artifacts.typed_ref(digest)
        body = raw if inline else b""
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit, tree, digest, ref, body, created_at))
    return digest


def _add_released_artifact(service, commit, tree, raw):
    digest = hashlib.sha256(raw).hexdigest()
    with service.store.transaction(write=True) as conn:
        artifacts.store_bundle(conn, digest, raw)
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit, tree, digest, artifacts.typed_ref(digest), b"", NOW1))
        result = artifacts.release_bundles(
            conn, actor="test", admin=True, retention_days=0, window_days=0, limit=10)
        assert result["released_rows"] == 1
    return digest


def _add_attempt(service, project_id, attempt_id, *, commit=None, node_key="review"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_attempts(attempt_id,project_id,node_key,node_revision,"
            "contract_hash,dependency_snapshot,context_json,request_key,request_hash,"
            "workflow,execution_project_id,status,artifact_ref,artifact_kind,created_at,"
            "updated_at,execution_kind,harness,external_id,reporting_actor,observation_version) "
            "VALUES(?,?,?,1,?,?,?,?,?,NULL,NULL,'candidate',?,?,?,?,'external',?,?,?,1)",
            (attempt_id, project_id, node_key, "c" * 64, "{}", "{}",
             "req-" + attempt_id, "hash-" + attempt_id,
             commit, "git-sha1" if commit else None, NOW1, NOW1,
             "harness", "ext-" + attempt_id, "test-actor"))
    return attempt_id


def _add_evidence_ownership(service, project_id, attempt_id, commit, evidence_id):
    _add_attempt(service, project_id, attempt_id, commit=None)
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_evidence(evidence_id,attempt_id,criterion_id,kind,verdict,"
            "artifact_ref,report_ref,report_sha256,reviewer,detail,payload_hash,created_at) "
            "VALUES(?,?,?,'review','pass',?,?,?,?,?,?,?)",
            (evidence_id, attempt_id, "review", commit, "report-" + evidence_id,
             "0" * 64, "reviewer", "detail", "payload-" + evidence_id, NOW1))


def _add_acceptance_ownership(service, project_id, attempt_id, commit, receipt_id):
    _add_attempt(service, project_id, attempt_id, commit=None)
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_acceptances(receipt_id,project_id,node_key,node_revision,"
            "attempt_id,artifact_ref,contract_hash,dependency_snapshot,evidence_ids,reviewer,"
            "created_at,provenance_json) VALUES(?,?,?,1,?,?,?,?,?,?,?, '{}')", (
                receipt_id, project_id, "review", attempt_id, commit,
                "c" * 64, "{}", "[]", "reviewer", NOW1))


def _add_history_link(service, project_id, reference_id, *, kind, ref, artifact_ref=None,
                      node_key="review"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_history_links(project_id,reference_id,node_key,kind,ref,"
            "label,observed_status,artifact_ref,report_sha256,provenance_actor,recorded_by,"
            "node_revision,protection,payload_hash,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,NULL,?,?,1,0,?,?)",
            (project_id, reference_id, node_key, kind, ref, "label", "observed",
             artifact_ref, "test-actor", "test-actor", "hash-" + reference_id, NOW1))


def _insert_pending_migration(service, project_id, commit, attempts=0, last_error="prior"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,attempts,"
            "last_error,updated_at) VALUES(?,?,'pending',?,?,?)",
            (project_id, commit, attempts, last_error, NOW1))


def _query_rows(service, sql, params=()):
    with sqlite3.connect(service.db.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params)]


def _tables_snapshot(db_path, tables):
    with sqlite3.connect(db_path) as conn:
        out = {}
        for table in tables:
            rows = [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            out[table] = sorted(rows, key=repr)
        return out


def _database_snapshot(db_path):
    """Logical whole-database snapshot: schema, every table's rows, pragmas.

    Raw bytes of the SQLite main file are deliberately not compared for a
    zero-write check: closing another connection to a WAL database runs a
    checkpoint that rewrites main-file pages without changing any database
    content. Comparing the complete logical content proves the same property
    while remaining independent of those physical checkpoint bytes.
    """
    conn = sqlite3.connect(db_path)
    try:
        schema = [
            tuple(row) for row in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name")
        ]
        rows = {}
        table_names = [
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")
        ]
        for table in table_names:
            quoted = table.replace('"', '""')
            rows[table] = sorted(
                (tuple(row) for row in conn.execute(f'SELECT * FROM "{quoted}"')),
                key=repr)
        pragmas = {
            name: conn.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("user_version", "application_id")
        }
        return {"schema": schema, "rows": rows, "pragmas": pragmas}
    finally:
        conn.close()


def _old_store_snapshot(service):
    return _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store",
        "state_git_bundle_releases", "state_git_custody_releases"))


def _tree_snapshot(root, *, ignore_shm: bool = True):
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        if ignore_shm and path.name.endswith(".sqlite-shm"):
            continue
        out[str(path.relative_to(root))] = path.read_bytes()
    return out


def _readonly_snapshot(env, db_path):
    custody_root = env / "aitelier-home" / "state-git-custody"
    return {
        "db": Path(db_path).read_bytes() if Path(db_path).exists() else None,
        "wal": (Path(str(db_path) + "-wal").read_bytes()
                if Path(str(db_path) + "-wal").exists() else None),
        "custody": _tree_snapshot(custody_root) if custody_root.exists() else {},
        "tables": _tables_snapshot(db_path, (
            "state_git_artifacts", "state_git_bundle_store",
            "state_git_bundle_releases", "state_git_custody_releases",
            "state_git_custody", "state_git_projects",
            "state_git_custody_migration")),
    }


def _quarantine_entries(env):
    qroot = env / "aitelier-home" / "state-git-custody" / "quarantine"
    if not qroot.exists():
        return []
    return sorted(entry.name for entry in qroot.iterdir())


def _custody_row(service, project_id, commit):
    rows = _query_rows(
        service, "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
        (project_id, commit))
    return rows[0] if rows else None


def _run_tool(argv, capsys):
    code = _tool().main(argv)
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    return code, summary


# ------------------------------------------------------------------ inventory
def test_inventory_is_read_only_reports_ownership_shapes_and_projection(
        service, env, disk, monkeypatch, capsys):
    main = _make_two_commit_repo(env, "main-src", shared_size=4096)
    released = _make_single_commit_repo(env, "released-src")
    _add_released_artifact(
        service, released["commit"], released["tree"], released["raw"])
    # commit1: owned by project-a (attempt) and project-b (evidence through its attempt)
    _add_old_artifact(service, main["commit1"], main["tree1"], main["raw1"],
                      created_at=NOW1)
    _add_attempt(service, "project-a", "att-a-commit1", commit=main["commit1"])
    _add_evidence_ownership(
        service, "project-b", "att-b-evidence", main["commit1"], "ev-1")
    # commit2: owned by project-b (acceptance), legacy CAS-path reference shape
    _add_old_artifact(
        service, main["commit2"], main["tree2"], main["raw2"],
        retained_ref="/nonexistent/legacy-store/commit2.bundle", created_at=NOW2)
    _add_acceptance_ownership(
        service, "project-b", "att-b-accept", main["commit2"], "receipt-1")
    _add_history_link(
        service, "project-c", "link-c-c2", kind="run", ref="run-1",
        artifact_ref=main["commit2"])
    # commit3: unowned; a run_isolation row naming project-a must never confer ownership
    unowned = _make_single_commit_repo(env, "unowned-src", payload=b"unowned\n")
    _add_old_artifact(service, unowned["commit"], unowned["tree"], unowned["raw"],
                      created_at=NOW3)
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation (run_id TEXT PRIMARY KEY, "
            "project_id TEXT, base_sha TEXT, released_at TEXT)")
        raw.execute(
            "INSERT INTO run_isolation(run_id,project_id,base_sha,released_at) "
            "VALUES('sg-run-1','project-a',?,NULL)", (unowned["commit"],))
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation_requests (project_id TEXT, "
            "base_sha TEXT, PRIMARY KEY(project_id,base_sha))")
        raw.execute(
            "INSERT INTO run_isolation_requests(project_id,base_sha) VALUES('project-a',?)",
            (unowned["commit"],))
    # Inventory must work even with the feature flag disabled (read-only).
    monkeypatch.setenv(custody.FEATURE_ENV, "0")
    before_tree = _tree_snapshot(env)
    before_tables = _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store",
        "state_git_bundle_releases", "state_git_custody_releases",
        "state_git_custody", "state_git_projects", "state_git_custody_migration"))
    code, summary = _run_tool([str(service.db.db_path), "--rehearsal-sample", "2"],
                              capsys)
    assert code == 0
    assert summary["status"] == "ok"
    assert summary["mode"] == "inventory"
    assert summary["watermark"]
    assert summary["flag_enabled"] is False
    counts = summary["counts"]
    assert counts["total_artifacts"] == 4
    assert counts["present"] == 2
    assert counts["released"] == 1
    assert counts["already_migrated"] == 0
    assert counts["unowned"] == 1
    assert counts["failed"] == 0
    assert counts["legacy_inline"] == 0
    assert summary["ref_shapes"]["state_db_fullpack"] == 3
    assert summary["ref_shapes"]["legacy_db_plus_cas_path"] == 1
    items = {item["commit_sha"]: item for item in summary["items"]}
    assert items[main["commit1"]]["owning_projects"] == ["project-a", "project-b"]
    assert items[main["commit1"]]["status"] == "present"
    assert items[main["commit1"]]["ref_shape"] == "state_db_fullpack"
    assert items[main["commit2"]]["owning_projects"] == ["project-b", "project-c"]
    assert items[main["commit2"]]["status"] == "present"
    assert items[main["commit2"]]["ref_shape"] == "legacy_db_plus_cas_path"
    assert "project-a" not in items[unowned["commit"]]["owning_projects"]
    assert [entry["commit_sha"] for entry in summary["unowned"]] == [unowned["commit"]]
    assert summary["ownership"]["two_or_more_projects"] == 2
    assert summary["per_project"]["project-a"]["present"] == 1
    assert summary["per_project"]["project-b"]["present"] == 2
    assert summary["per_project"]["project-c"]["present"] == 1
    assert summary["failures"] == [] and summary["priority"] == []
    assert summary["verification"] == {
        "sampled": False, "sample_size_requested": None, "candidates": 3,
        "verified": 3, "unverified_sampled_out": 0}
    projection = summary["projection"]
    assert projection["measured"]["sample_row_count"] == 2
    assert projection["from_db_metadata"]["present_export_rows"] == 2
    assert projection["from_db_metadata"]["raw_bundle_bytes_total"] == (
        len(main["raw1"]) + len(main["raw2"]))
    assert projection["measured"]["sample_raw_bundle_bytes"] == (
        len(main["raw1"]) + len(main["raw2"]))
    assert projection["projected"]["closure_logical_bytes"] is not None
    assert projection["projected"]["disk_floor_may_stop"] is False
    assert projection["measured"]["free_floor_bytes"] == migration.DEFAULT_FREE_FLOOR_BYTES
    # Explicit verification sampling verifies only the sample and reports the rest.
    sampled = migration.inventory(service.db.db_path, sample=1, rehearsal_sample=0)
    assert sampled["status"] == "ok"
    assert sampled["verification"]["sampled"] is True
    assert sampled["verification"]["verified"] == 1
    assert sampled["verification"]["unverified_sampled_out"] == 2
    assert sampled["projection"]["measured"]["sample_row_count"] == 0
    # Read-only: no DB row/file changed and no custody root created.
    assert _tree_snapshot(env) == before_tree
    assert _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store",
        "state_git_bundle_releases", "state_git_custody_releases",
        "state_git_custody", "state_git_projects", "state_git_custody_migration")) \
        == before_tables
    assert not (env / "aitelier-home" / "state-git-custody").exists()


def test_inventory_digest_mismatch_and_malformed_ref_fail_closed(
        service, env, disk, capsys):
    good = _make_single_commit_repo(env, "good-src")
    _add_old_artifact(service, good["commit"], good["tree"], good["raw"])
    malformed = _make_single_commit_repo(env, "bad-src")
    _add_old_artifact(service, malformed["commit"], malformed["tree"], malformed["raw"],
                      retained_ref="state-db:not-a-valid-digest", created_at=NOW2)
    inline = _make_single_commit_repo(env, "inline-src")
    _add_old_artifact(service, inline["commit"], inline["tree"], inline["raw"],
                      inline=True, store=False, created_at="2026-12-17T00:00:03+00:00")
    # Corrupt the stored payload of the first artifact while keeping the digest key.
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute("DROP TRIGGER state_git_bundle_store_no_update")
        raw.execute(
            "UPDATE state_git_bundle_store SET payload=? WHERE bundle_sha256=?",
            (b"corrupt-bytes", good["digest"]))
    before_tree = _tree_snapshot(env)
    code, summary = _run_tool([str(service.db.db_path)], capsys)
    assert code == 1
    assert summary["status"] == "failed"
    failed_commits = {entry["commit_sha"] for entry in summary["failures"]}
    assert good["commit"] in failed_commits
    assert malformed["commit"] in failed_commits
    assert inline["commit"] in failed_commits
    kinds = {entry["commit_sha"]: entry["kind"] for entry in summary["failures"]}
    assert kinds[malformed["commit"]] == "reference"
    assert kinds[good["commit"]] == "verification"
    assert kinds[inline["commit"]] == "legacy_inline"
    assert summary["counts"]["legacy_inline"] == 1
    assert {entry["commit_sha"] for entry in summary["priority"]} == failed_commits
    assert _tree_snapshot(env) == before_tree
    assert not (env / "aitelier-home" / "state-git-custody").exists()
    assert _query_rows(service, "SELECT * FROM state_git_custody") == []
    assert _query_rows(service, "SELECT * FROM state_git_custody_migration") == []


# --------------------------------------------------------------------- export
def test_export_creates_repo_mapping_ref_custody_and_preserves_old_rows(
        service, env, disk, capsys):
    src = _make_single_commit_repo(env, "export-src")
    digest = _add_old_artifact(
        service, src["commit"], src["tree"], src["raw"],
        retained_ref="/nonexistent/legacy-store/export.bundle")
    _add_attempt(service, "project-a", "att-export", commit=src["commit"])
    before_old = _old_store_snapshot(service)
    summary = migration.export(service.db.db_path, apply=True)
    assert summary["status"] == "ok"
    assert summary["exported"] == 1 and summary["recovered"] == 0
    assert summary["already_migrated"] == 0
    assert summary["failures"] == []
    assert summary["targets"][0]["status"] == "exported"
    assert summary["targets"][0]["bundle_sha256"] == digest
    # Custody row: historical digest preserved, closure digest computed separately.
    row = _custody_row(service, "project-a", src["commit"])
    assert row is not None
    repo = custody.project_repo_path("project-a")
    assert repo.is_dir()
    closure_digest = custody.closure_digest(repo, src["commit"])
    assert closure_digest != digest
    assert row["tree_sha"] == src["tree"]
    assert row["bundle_sha256"] == digest
    assert row["closure_sha256"] == closure_digest
    assert row["intake_kind"] == "migrated"
    assert row["base_commit_sha"] is None
    assert row["ref_name"] == custody.custody_ref(src["commit"])
    assert row["state"] == "present" and row["released_at"] is None
    assert row["created_at"]
    # Project mapping and migration checkpoint.
    projects = _query_rows(service, "SELECT * FROM state_git_projects")
    assert len(projects) == 1
    assert projects[0]["project_id"] == "project-a"
    assert projects[0]["repo_key"] == custody.repo_key("project-a")
    mig = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert len(mig) == 1
    assert mig[0]["phase"] == "done" and mig[0]["attempts"] >= 1
    assert mig[0]["last_error"] is None
    # Repository shape and protected ref.
    custody._verify_project_repo(repo)
    assert not (repo / "objects" / "info" / "alternates").exists()
    assert custody.ref_value(repo, custody.custody_ref(src["commit"])) == src["commit"]
    assert _closure_oids(repo, src["commit"]) == _closure_oids(src["repo"], src["commit"])
    assert _all_objects(repo) == _closure_oids(src["repo"], src["commit"])
    # Old rows/bytes and release ledgers byte-for-byte unchanged; quarantine clean.
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []
    # Idempotent rerun verifies and skips existing custody without rewriting it.
    rerun = migration.export(service.db.db_path, apply=True)
    assert rerun["status"] == "ok"
    assert rerun["exported"] == 0
    assert rerun["already_migrated"] == 1
    assert rerun["failures"] == []
    assert _custody_row(service, "project-a", src["commit"]) == row
    mig_after = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert mig_after == mig
    assert _quarantine_entries(env) == []


def test_export_promotes_only_missing_objects_and_keeps_projects_independent(
        service, env, disk):
    src = _make_two_commit_repo(env, "dedup-src", shared_size=128 * 1024)
    _add_old_artifact(service, src["commit1"], src["tree1"], src["raw1"], created_at=NOW1)
    _add_old_artifact(service, src["commit2"], src["tree2"], src["raw2"], created_at=NOW2)
    _add_attempt(service, "project-a", "att-a-c1", commit=src["commit1"])
    _add_history_link(
        service, "project-b", "link-b-c1", kind="commit", ref=src["commit1"])
    # Ownership of commit2 only needs project-a; history link above gives project-b
    # commit1 by (kind='commit', ref=commit) shape.
    _add_attempt(service, "project-a", "att-a-c2", commit=src["commit2"])
    before_old = _old_store_snapshot(service)

    first = migration.export(service.db.db_path, apply=True, project="project-a",
                             limit=1)
    assert first["status"] == "ok"
    assert first["exported"] == 1
    assert first["limit_reached"] is True
    assert _custody_row(service, "project-a", src["commit1"]) is not None
    assert _custody_row(service, "project-a", src["commit2"]) is None
    repo_a = custody.project_repo_path("project-a")
    objects_after_first = _all_objects(repo_a)
    closure1 = _closure_oids(src["repo"], src["commit1"])
    closure2 = _closure_oids(src["repo"], src["commit2"])
    assert objects_after_first == closure1
    packs_before = {p.name: p.stat().st_size
                    for p in (repo_a / "objects" / "pack").glob("*.pack")}

    second = migration.export(service.db.db_path, apply=True, project="project-a")
    assert second["status"] == "ok"
    assert second["exported"] == 1
    assert second["already_migrated"] == 1
    exported_target = next(
        target for target in second["targets"] if target["status"] == "exported")
    expected_missing = closure2 - closure1
    assert exported_target["commit_sha"] == src["commit2"]
    assert exported_target["missing_objects_packed"] == len(expected_missing)
    assert exported_target["missing_objects_packed"] < len(closure2)
    assert _all_objects(repo_a) == closure1 | closure2
    packs_after = {p.name: p.stat().st_size
                   for p in (repo_a / "objects" / "pack").glob("*.pack")}
    new_pack_bytes = sum(
        size for name, size in packs_after.items() if name not in packs_before)
    assert new_pack_bytes < len(src["shared"]) // 4
    # Full bundle duplication would have added about the shared blob size again.
    assert new_pack_bytes < len(src["raw2"]) // 4

    # project-b gets its own independent copy of commit1; not project-a's commit2.
    third = migration.export(service.db.db_path, apply=True, project="project-b")
    assert third["status"] == "ok"
    assert third["exported"] == 1
    repo_b = custody.project_repo_path("project-b")
    assert repo_b.is_dir()
    assert not (repo_b / "objects" / "info" / "alternates").exists()
    assert custody.ref_value(
        repo_b, custody.custody_ref(src["commit1"])) == src["commit1"]
    assert _all_objects(repo_b) == closure1
    missing_commit2 = _git(repo_b, "cat-file", "-e", src["commit2"] + "^{commit}",
                           check=False)
    assert missing_commit2.returncode != 0
    assert _custody_row(service, "project-b", src["commit2"]) is None
    # Old store untouched; quarantine clean.
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []


def test_export_crash_after_ref_before_db_commit_recovers_and_retries_pending(
        service, env, disk, monkeypatch):
    src = _make_single_commit_repo(env, "crash-src")
    _add_old_artifact(service, src["commit"], src["tree"], src["raw"])
    _add_attempt(service, "project-a", "att-crash", commit=src["commit"])
    _insert_pending_migration(service, "project-a", src["commit"], attempts=3,
                              last_error="prior stop")
    original_commit = migration._commit_db_rows_locked

    def fail_before_db_commit(*args, **kwargs):
        raise RuntimeError("simulated crash after ref before DB commit")

    monkeypatch.setattr(migration, "_commit_db_rows_locked", fail_before_db_commit)
    failed = migration.export(service.db.db_path, apply=True)
    assert failed["status"] == "failed"
    assert failed["failures"] and failed["failures"][0]["commit_sha"] == src["commit"]
    repo = custody.project_repo_path("project-a")
    assert custody.ref_value(repo, custody.custody_ref(src["commit"])) == src["commit"]
    assert _custody_row(service, "project-a", src["commit"]) is None
    assert _query_rows(service, "SELECT * FROM state_git_projects") == []
    mig_failed = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert len(mig_failed) == 1
    assert mig_failed[0]["phase"] == "failed" and mig_failed[0]["attempts"] == 4
    assert "simulated crash" in mig_failed[0]["last_error"]
    assert _quarantine_entries(env) == []

    monkeypatch.setattr(migration, "_commit_db_rows_locked", original_commit)
    recovered = migration.export(service.db.db_path, apply=True)
    assert recovered["status"] == "ok"
    assert recovered["exported"] == 1 and recovered["recovered"] == 1
    assert recovered["targets"][0]["status"] == "recovered"
    assert recovered["targets"][0]["recovered"] is True
    row = _custody_row(service, "project-a", src["commit"])
    assert row is not None and row["state"] == "present"
    assert row["closure_sha256"] == custody.closure_digest(repo, src["commit"])
    assert row["bundle_sha256"] == src["digest"]
    assert _query_rows(service, "SELECT * FROM state_git_projects")
    mig_done = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert mig_done[0]["phase"] == "done" and mig_done[0]["attempts"] == 5
    assert mig_done[0]["last_error"] is None
    assert custody.ref_value(repo, custody.custody_ref(src["commit"])) == src["commit"]
    assert _quarantine_entries(env) == []


def test_export_disk_floor_stops_and_resumes(service, env, disk, capsys):
    src = _make_single_commit_repo(env, "floor-src")
    _add_old_artifact(service, src["commit"], src["tree"], src["raw"])
    _add_attempt(service, "project-a", "att-floor", commit=src["commit"])
    before_old = _old_store_snapshot(service)
    disk.free = 0
    code, summary = _run_tool([str(service.db.db_path), "--apply"], capsys)
    assert code == 2
    assert summary["status"] == "stopped_disk_floor"
    assert summary["stopped"]["commit_sha"] == src["commit"]
    assert summary["stopped"]["project_id"] == "project-a"
    assert "insufficient free space" in summary["stopped"]["reason"]
    assert not custody.project_repo_path("project-a").exists()
    assert _custody_row(service, "project-a", src["commit"]) is None
    assert _query_rows(service, "SELECT * FROM state_git_projects") == []
    mig = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert len(mig) == 1 and mig[0]["phase"] == "pending"
    assert mig[0]["attempts"] == 1
    assert mig[0]["last_error"].startswith("stopped_disk_floor")
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []

    disk.free = 100 * 1024 ** 3
    code, resumed = _run_tool([str(service.db.db_path), "--apply"], capsys)
    assert code == 0
    assert resumed["status"] == "ok"
    assert resumed["exported"] == 1
    row = _custody_row(service, "project-a", src["commit"])
    assert row is not None and row["state"] == "present"
    mig_done = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert mig_done[0]["phase"] == "done" and mig_done[0]["attempts"] == 2
    assert mig_done[0]["last_error"] is None
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []


def test_export_requires_enabled_flag_and_writes_nothing_when_disabled(
        service, env, disk, monkeypatch, capsys):
    src = _make_single_commit_repo(env, "flag-src")
    _add_old_artifact(service, src["commit"], src["tree"], src["raw"])
    before_tree = _tree_snapshot(env)
    monkeypatch.setenv(custody.FEATURE_ENV, "0")
    code, summary = _run_tool([str(service.db.db_path), "--apply"], capsys)
    assert code == 1
    assert summary["status"] == "error"
    assert "disabled" in summary["error"]
    assert _tree_snapshot(env) == before_tree
    assert not (env / "aitelier-home" / "state-git-custody").exists()
    assert _query_rows(service, "SELECT * FROM state_git_custody") == []
    assert _query_rows(service, "SELECT * FROM state_git_custody_migration") == []


def test_export_fails_closed_on_corrupt_stored_bundle_without_custody_rows(
        service, env, disk):
    good = _make_single_commit_repo(env, "corrupt-src")
    _add_old_artifact(service, good["commit"], good["tree"], good["raw"])
    _add_attempt(service, "project-a", "att-corrupt", commit=good["commit"])
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute("DROP TRIGGER state_git_bundle_store_no_update")
        raw.execute(
            "UPDATE state_git_bundle_store SET payload=? WHERE bundle_sha256=?",
            (b"corrupt-bytes", good["digest"]))
    summary = migration.export(service.db.db_path, apply=True)
    assert summary["status"] == "failed"
    assert summary["failures"]
    assert summary["failures"][0]["commit_sha"] == good["commit"]
    assert summary["exported"] == 0
    assert _custody_row(service, "project-a", good["commit"]) is None
    assert _query_rows(service, "SELECT * FROM state_git_projects") == []
    assert not custody.project_repo_path("project-a").exists()
    mig = _query_rows(service, "SELECT * FROM state_git_custody_migration")
    assert len(mig) == 1 and mig[0]["phase"] == "failed" and mig[0]["attempts"] == 1
    assert mig[0]["last_error"]
    assert _quarantine_entries(env) == []


# ------------------------------------------------------- catch-up and verify
def test_catch_up_exports_new_rows_and_new_owners_then_verify_healthy(
        service, env, disk, capsys):
    src = _make_two_commit_repo(env, "catchup-src", shared_size=32 * 1024)
    _add_old_artifact(service, src["commit1"], src["tree1"], src["raw1"], created_at=NOW1)
    _add_attempt(service, "project-a", "att-a-c1", commit=src["commit1"])
    first = migration.export(service.db.db_path, apply=True)
    assert first["status"] == "ok" and first["exported"] == 1
    verified0 = migration.verify(service.db.db_path)
    assert verified0["status"] == "ok" and verified0["healthy"] is True
    assert verified0["failures"] == []
    assert verified0["counts"]["old_verified"] == 1
    assert verified0["counts"]["platform_verified"] == 1

    # M4 catch-up: new old-store row for commit2 owned by project-a, and commit1
    # becomes owned by project-b too through a history link added after M2.
    _add_old_artifact(service, src["commit2"], src["tree2"], src["raw2"], created_at=NOW2)
    _add_attempt(service, "project-a", "att-a-c2", commit=src["commit2"])
    _add_history_link(
        service, "project-b", "link-b-c1", kind="commit", ref=src["commit1"])
    catch_up = migration.export(service.db.db_path, apply=True, catch_up=True)
    assert catch_up["status"] == "ok"
    assert catch_up["catch_up"] is True
    assert catch_up["exported"] == 2
    assert catch_up["already_migrated"] == 1
    assert catch_up["failures"] == []
    assert _custody_row(service, "project-a", src["commit2"]) is not None
    assert _custody_row(service, "project-b", src["commit1"]) is not None
    repo_b = custody.project_repo_path("project-b")
    assert custody.ref_value(
        repo_b, custody.custody_ref(src["commit1"])) == src["commit1"]
    mig_a_c1 = _query_rows(
        service, "SELECT * FROM state_git_custody_migration "
                 "WHERE project_id='project-a' AND commit_sha=?", (src["commit1"],))
    assert mig_a_c1[0]["attempts"] == 1
    assert _quarantine_entries(env) == []

    before_verify = _readonly_snapshot(env, service.db.db_path)
    code, verify_summary = _run_tool([str(service.db.db_path), "--verify"], capsys)
    assert code == 0
    assert verify_summary["status"] == "ok"
    assert verify_summary["healthy"] is True
    assert verify_summary["failures"] == []
    assert verify_summary["counts"]["old_verified"] == 2
    assert verify_summary["counts"]["platform_verified"] == 3
    assert verify_summary["counts"]["present_custody_rows"] == 3
    assert _readonly_snapshot(env, service.db.db_path) == before_verify


def test_verify_reports_missing_ref_and_object_by_commit_name(
        service, env, disk, capsys):
    src = _make_two_commit_repo(env, "verify-fail-src", shared_size=16 * 1024)
    _add_old_artifact(service, src["commit1"], src["tree1"], src["raw1"], created_at=NOW1)
    _add_old_artifact(service, src["commit2"], src["tree2"], src["raw2"], created_at=NOW2)
    _add_attempt(service, "project-a", "att-a-c1", commit=src["commit1"])
    _add_attempt(service, "project-a", "att-a-c2", commit=src["commit2"])
    exported = migration.export(service.db.db_path, apply=True)
    assert exported["status"] == "ok" and exported["exported"] == 2
    repo = custody.project_repo_path("project-a")
    custody_state = _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store", "state_git_custody",
        "state_git_projects", "state_git_custody_migration"))
    # Missing protected ref for commit1 -> failure named by commit.
    assert custody.delete_ref_if_present(
        repo, custody.custody_ref(src["commit1"]), expected_target=src["commit1"])
    code, summary = _run_tool([str(service.db.db_path), "--verify"], capsys)
    assert code == 1
    assert summary["status"] == "failed" and summary["healthy"] is False
    assert any(failure.get("commit_sha") == src["commit1"]
               for failure in summary["failures"])
    assert _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store", "state_git_custody",
        "state_git_projects", "state_git_custody_migration")) == custody_state
    # Missing object pack -> failures name both commits (no silent fallback).
    for pack in (repo / "objects" / "pack").iterdir():
        if pack.suffix in (".pack", ".idx"):
            pack.unlink()
    code, summary2 = _run_tool([str(service.db.db_path), "--verify"], capsys)
    assert code == 1
    assert summary2["status"] == "failed" and summary2["healthy"] is False
    failed_commits = {failure.get("commit_sha") for failure in summary2["failures"]}
    assert src["commit1"] in failed_commits
    assert src["commit2"] in failed_commits
    assert _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store", "state_git_custody",
        "state_git_projects", "state_git_custody_migration")) == custody_state


def test_verify_reports_corrupt_old_store_bytes_by_commit_name(service, env, disk):
    src = _make_single_commit_repo(env, "verify-old-src")
    _add_old_artifact(service, src["commit"], src["tree"], src["raw"])
    assert migration.export(service.db.db_path, apply=True)["status"] == "ok"
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute("DROP TRIGGER state_git_bundle_store_no_update")
        raw.execute(
            "UPDATE state_git_bundle_store SET payload=? WHERE bundle_sha256=?",
            (b"corrupt-old-bytes", src["digest"]))
    summary = migration.verify(service.db.db_path)
    assert summary["status"] == "failed" and summary["healthy"] is False
    old_failures = [failure for failure in summary["failures"]
                    if failure.get("commit_sha") == src["commit"]
                    and failure.get("kind") == "old_store"]
    assert old_failures and old_failures[0]["reason"]

# ---------------------------------------- legacy multi-head and isolation fixes
def test_export_legacy_multi_head_bundle_candidate_not_head_excludes_other_branches(
        service, env, disk):
    legacy = _make_legacy_multi_head_bundle(env)
    header_path = env / "legacy-header-check.bundle"
    header_path.write_bytes(legacy["raw"])
    header = intake.parse_bundle_header(header_path)
    assert len(header["heads"]) >= 3
    assert all(oid != legacy["candidate"] for oid, _ref in header["heads"])
    assert header["prereqs"] == ()
    _add_old_artifact(service, legacy["candidate"], legacy["tree"], legacy["raw"])
    _add_attempt(
        service, "project-a", "att-legacy-multi", commit=legacy["candidate"])
    before_old = _old_store_snapshot(service)
    summary = migration.export(service.db.db_path, apply=True)
    assert summary["status"] == "ok"
    assert summary["exported"] == 1
    assert summary["failures"] == []
    row = _custody_row(service, "project-a", legacy["candidate"])
    assert row is not None and row["state"] == "present"
    repo = custody.project_repo_path("project-a")
    expected_ref = custody.custody_ref(legacy["candidate"])
    assert custody.ref_value(repo, expected_ref) == legacy["candidate"]
    assert _git(repo, "show-ref").stdout.splitlines() == [
        f"{legacy['candidate']} {expected_ref}"]
    candidate_closure = _closure_oids(legacy["repo"], legacy["candidate"])
    assert _all_objects(repo) == candidate_closure
    repo_objects = _all_objects(repo)
    assert legacy["other_blob_oid"] not in repo_objects
    assert legacy["main_head_only_blob"] not in repo_objects
    assert legacy["other_head"] not in repo_objects
    assert legacy["main_head"] not in repo_objects
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []


def test_dry_run_accepts_valid_legacy_multi_head_and_flags_bad_header_with_zero_writes(
        service, env, disk, capsys):
    legacy = _make_legacy_multi_head_bundle(env)
    _add_old_artifact(service, legacy["candidate"], legacy["tree"], legacy["raw"])
    _add_attempt(
        service, "project-a", "att-legacy-dry", commit=legacy["candidate"])
    def _snapshot_without_sqlite_files():
        return {
            name: data for name, data in _tree_snapshot(env).items()
            if name not in (
                "state.sqlite", "state.sqlite-wal", "state.sqlite-shm")
        }

    def _checkpoint_from_other_connection():
        conn = sqlite3.connect(service.db.db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    before_tree = _snapshot_without_sqlite_files()
    before_db = _database_snapshot(service.db.db_path)
    _checkpoint_from_other_connection()
    assert _snapshot_without_sqlite_files() == before_tree
    assert _database_snapshot(service.db.db_path) == before_db
    before_tables = _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store", "state_git_custody",
        "state_git_projects", "state_git_custody_migration"))
    code, summary = _run_tool([str(service.db.db_path), "--dry-run"], capsys)
    assert code == 0
    assert summary["status"] == "ok"
    assert summary["failures"] == []
    assert summary["counts"]["present"] == 1
    assert summary["projection"]["measured"]["sample_row_count"] == 1
    assert _snapshot_without_sqlite_files() == before_tree
    assert _database_snapshot(service.db.db_path) == before_db
    assert _tables_snapshot(service.db.db_path, (
        "state_git_artifacts", "state_git_bundle_store", "state_git_custody",
        "state_git_projects", "state_git_custody_migration")) == before_tables
    assert not (env / "aitelier-home" / "state-git-custody").exists()

    bad = _make_single_commit_repo(env, "bad-header-src")
    _add_old_artifact(
        service, bad["commit"], bad["tree"], b"# v0 malformed bundle header\n\n",
        created_at=NOW2)
    _add_attempt(service, "project-b", "att-bad-header", commit=bad["commit"])
    before_tree2 = _snapshot_without_sqlite_files()
    before_db2 = _database_snapshot(service.db.db_path)
    _checkpoint_from_other_connection()
    assert _snapshot_without_sqlite_files() == before_tree2
    assert _database_snapshot(service.db.db_path) == before_db2
    code2, summary2 = _run_tool([str(service.db.db_path), "--dry-run"], capsys)
    assert code2 == 1
    assert summary2["status"] == "failed"
    bad_failures = [
        entry for entry in summary2["failures"]
        if entry.get("commit_sha") == bad["commit"]]
    assert bad_failures and bad_failures[0]["kind"] == "bundle_header"
    assert legacy["candidate"] not in {
        entry.get("commit_sha") for entry in summary2["failures"]}
    assert _snapshot_without_sqlite_files() == before_tree2
    assert _database_snapshot(service.db.db_path) == before_db2
    assert not (env / "aitelier-home" / "state-git-custody").exists()
    assert _query_rows(service, "SELECT * FROM state_git_custody") == []
    assert _query_rows(service, "SELECT * FROM state_git_custody_migration") == []


def test_export_isolates_bad_target_and_continues_good_targets_overall_nonzero(
        service, env, disk, capsys):
    legacy = _make_legacy_multi_head_bundle(env)
    absent = _make_single_commit_repo(env, "absent-candidate-src")
    good = _make_single_commit_repo(env, "good-mixed-src")
    # Bad target first (oldest): valid multi-head bundle, candidate absent.
    _add_old_artifact(
        service, absent["commit"], absent["tree"], legacy["raw"], created_at=NOW1)
    _add_attempt(service, "project-a", "att-bad-missing", commit=absent["commit"])
    _add_old_artifact(
        service, good["commit"], good["tree"], good["raw"], created_at=NOW2)
    _add_attempt(service, "project-a", "att-good-mixed", commit=good["commit"])
    before_old = _old_store_snapshot(service)
    code, summary = _run_tool([str(service.db.db_path), "--apply"], capsys)
    assert code == 1
    assert summary["status"] == "failed"
    assert summary["exported"] == 1
    assert any(
        entry.get("commit_sha") == absent["commit"] for entry in summary["failures"])
    failed_targets = [
        target for target in summary["targets"] if target["status"] == "failed"]
    assert failed_targets and failed_targets[0]["commit_sha"] == absent["commit"]
    assert any(
        target["status"] == "exported" and target["commit_sha"] == good["commit"]
        for target in summary["targets"])
    assert _custody_row(service, "project-a", absent["commit"]) is None
    assert _custody_row(service, "project-a", good["commit"]) is not None
    repo = custody.project_repo_path("project-a")
    assert custody.ref_value(repo, custody.custody_ref(good["commit"])) == good["commit"]
    assert _all_objects(repo) == _closure_oids(good["repo"], good["commit"])
    assert _git(repo, "cat-file", "-e", absent["commit"], check=False).returncode != 0
    mig = {
        row["commit_sha"]: row for row in _query_rows(
            service,
            "SELECT * FROM state_git_custody_migration WHERE project_id='project-a'")}
    assert mig[absent["commit"]]["phase"] == "failed"
    assert mig[absent["commit"]]["attempts"] == 1
    assert mig[absent["commit"]]["last_error"]
    assert mig[good["commit"]]["phase"] == "done"
    assert _old_store_snapshot(service) == before_old
    assert _quarantine_entries(env) == []


def test_inventory_projection_measures_incremental_unique_bytes_for_overlapping_bundles(
        service, env, disk):
    src = _make_two_commit_repo(env, "overlap-src", shared_size=64 * 1024)
    _add_old_artifact(service, src["commit1"], src["tree1"], src["raw1"], created_at=NOW1)
    _add_old_artifact(service, src["commit2"], src["tree2"], src["raw2"], created_at=NOW2)
    _add_attempt(service, "project-a", "att-overlap-c1", commit=src["commit1"])
    _add_attempt(service, "project-a", "att-overlap-c2", commit=src["commit2"])
    summary = migration.inventory(
        service.db.db_path, rehearsal_sample=2)
    assert summary["status"] == "ok"
    projection = summary["projection"]
    measured = projection["measured"]
    assert measured["sample_row_count"] == 2
    rows = measured["sample_rows"]
    assert [row["project_id"] for row in rows] == ["project-a", "project-a"]
    assert rows[0]["incremental_unique_bytes"] == rows[0]["closure_logical_bytes"]
    assert 0 < rows[1]["incremental_unique_bytes"] < rows[1]["closure_logical_bytes"]
    assert measured["sample_incremental_unique_bytes"] == sum(
        row["incremental_unique_bytes"] for row in rows)
    assert measured["sample_incremental_unique_bytes"] < measured[
        "sample_closure_logical_bytes"]
    projected = projection["projected"]
    assert projected["dedup_applied"] is True
    assert projected["unique_object_bytes"] <= measured["sample_incremental_unique_bytes"]
    assert projected["unique_object_bytes"] <= projected["closure_logical_bytes"]

