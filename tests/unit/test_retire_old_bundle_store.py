"""M5: ``tools/retire_old_bundle_store.py`` writes a new State database without the
old bundle rows that platform custody replaced, and with everything else exact."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from core import state_git_artifacts as artifacts
from core import state_git_custody_migration as migration
from core.state_database import StateDatabase
from core.state_graph import StateConflict
from core.state_service import StateService
from tests.unit.test_state_git_custody_migration import (  # noqa: F401 - fixtures
    _add_attempt, _add_old_artifact, _add_released_artifact, _git, _make_single_commit_repo,
    _make_two_commit_repo, disk, env, service)


def _tool():
    path = Path(__file__).resolve().parents[2] / "tools" / "retire_old_bundle_store.py"
    spec = importlib.util.spec_from_file_location("retire_old_bundle_store_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _tool()


@pytest.fixture
def migrated(service, env):  # noqa: F811
    """Two owned migrated bundles, one released before, one nobody owns."""
    src = _make_two_commit_repo(env)
    for n, attempt in ((1, "attempt-1"), (2, "attempt-2")):
        _add_old_artifact(service, src[f"commit{n}"], src[f"tree{n}"], src[f"raw{n}"])
        _add_attempt(service, "project-a", attempt, commit=src[f"commit{n}"])
    db = service.store.db.db_path
    assert migration.export(db, apply=True)["status"] == "ok"
    gone = _make_single_commit_repo(env, "gone")
    _add_released_artifact(service, gone["commit"], gone["tree"], gone["raw"])
    stray = _make_single_commit_repo(env, "stray")
    _add_old_artifact(service, stray["commit"], stray["tree"], stray["raw"])
    with service.store.transaction(write=True) as conn:
        # A hole in a rowid table: a copy that renumbers rows would close it.
        conn.execute("CREATE TABLE holes(v)")
        conn.executemany("INSERT INTO holes(rowid,v) VALUES(?,?)", [(3, "x"), (9, b"x"), (11, None)])
    return {"db": db, "src": src, "gone": gone, "stray": stray, "new": str(env / "new.db"), "env": env}


def _store(db):
    with sqlite3.connect(db) as conn:
        return {r[0] for r in conn.execute("SELECT bundle_sha256 FROM state_git_bundle_store")}


def _build(m):
    return tool.build(m["db"], m["new"], actor="owner", reason="M5")


def test_projection_writes_nothing(migrated, capsys):
    before = _store(migrated["db"])
    assert tool.main([migrated["db"]]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["retire_rows"], out["keep_rows"]) == (2, 1)
    assert list(out["keep"]) == [migrated["stray"]["digest"]]
    assert _store(migrated["db"]) == before
    assert not Path(migrated["new"]).exists()


def test_build_drops_only_replaced_rows_and_keeps_the_rest_exact(migrated):
    before = _store(migrated["db"])
    summary = _build(migrated)
    assert summary["source_changed"] is False
    assert _store(migrated["db"]) == before, "the source is never written"
    assert _store(migrated["new"]) == {migrated["stray"]["digest"]}
    with sqlite3.connect(migrated["new"]) as conn, sqlite3.connect(migrated["db"]) as old:
        rows = conn.execute("SELECT bundle_sha256,commit_sha,custody_projects,actor,reason "
                            "FROM state_git_bundle_retirements ORDER BY commit_sha").fetchall()
        src = migrated["src"]
        assert rows == sorted([(src[f"digest{n}"], src[f"commit{n}"], "project-a", "owner", "M5")
                               for n in (1, 2)], key=lambda r: r[1])
        assert conn.execute("SELECT rowid,v FROM holes").fetchall() == [(3, "x"), (9, b"x"), (11, None)]
        schema = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY 1,2"
        assert conn.execute(schema).fetchall() == old.execute(schema).fetchall()
        # The guards work in the new file, not only their text.
        with pytest.raises(sqlite3.IntegrityError, match="retained until released"):
            conn.execute("DELETE FROM state_git_bundle_store")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM state_git_bundle_retirements")
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_readers_on_the_new_file(migrated):
    _build(migrated)
    src, gone = migrated["src"], migrated["gone"]
    svc = StateService(StateDatabase(migrated["new"]), actor="test", project_read_trusted=True)
    dest = migrated["env"] / "dest"
    dest.mkdir()
    _git(dest, "init", "-q")
    from core.state_git_custody_reads import materialize_project_base
    got = materialize_project_base(svc.store, "project-a", src["commit2"], str(dest))
    assert got["tree_sha"] == src["tree2"]
    assert _git(dest, "rev-parse", src["commit2"] + "^{tree}").stdout.strip() == src["tree2"]
    with svc.store.transaction() as conn:
        with pytest.raises(StateConflict, match="left the old bundle store .*project-a"):
            artifacts.load_stored_bundle(conn, src["digest1"])
        with pytest.raises(StateConflict, match="was released"):
            artifacts.load_stored_bundle(conn, gone["digest"])
        assert artifacts.bundle_release(conn, src["digest1"]) is None, "retired is not released"


def test_verify_accepts_retired_rows_and_still_reports_a_hole(migrated):
    _build(migrated)
    report = migration.verify(migrated["new"])
    assert report["healthy"], report["failures"]
    assert report["counts"]["old_retired"] == 2
    with sqlite3.connect(migrated["new"]) as conn:
        conn.execute("DROP TRIGGER state_git_bundle_retirements_no_delete")
        conn.execute("DELETE FROM state_git_bundle_retirements")
    assert {f["kind"] for f in migration.verify(migrated["new"])["failures"]} == {"missing_store"}


def test_an_owner_without_custody_keeps_the_row_and_its_keyframe(migrated):
    src = migrated["src"]
    with sqlite3.connect(migrated["db"]) as conn:
        codec = dict(conn.execute("SELECT bundle_sha256,codec FROM state_git_bundle_store"))
        base = dict(conn.execute("SELECT bundle_sha256,base_sha256 FROM state_git_bundle_store"))
    late = next(n for n in (1, 2) if codec[src[f"digest{n}"]] == "zstd-prefix")
    service_b = StateService(StateDatabase(migrated["db"]), actor="test", project_read_trusted=True)
    _add_attempt(service_b, "project-b", "attempt-b", commit=src[f"commit{late}"])
    _build(migrated)
    kept = _store(migrated["new"])
    assert {src[f"digest{late}"], base[src[f"digest{late}"]]} <= kept
    with sqlite3.connect(migrated["new"]) as conn:
        assert artifacts.load_stored_bundle(conn, src[f"digest{late}"]) == src[f"raw{late}"]


def test_a_difference_removes_the_new_file(migrated, monkeypatch, capsys):
    real = tool._copy

    def damaged(conn, *args):
        real(conn, *args)
        conn.execute("UPDATE holes SET v='y' WHERE rowid=3")
    monkeypatch.setattr(tool, "_copy", damaged)
    assert tool.main([migrated["db"], "--build", migrated["new"], "--actor", "o", "--reason", "r"]) == 1
    assert "table holes" in capsys.readouterr().out
    assert not Path(migrated["new"]).exists()


def test_a_write_during_the_build_is_reported(migrated, monkeypatch, capsys):
    real = tool._copy

    def meanwhile(conn, *args):
        real(conn, *args)
        with sqlite3.connect(migrated["db"]) as other:
            other.execute("INSERT INTO holes VALUES('late')")
    monkeypatch.setattr(tool, "_copy", meanwhile)
    assert tool.main([migrated["db"], "--build", migrated["new"], "--actor", "o", "--reason", "r"]) == 3
    assert json.loads(capsys.readouterr().out)["source_changed"] is True
    # The file is still one consistent snapshot, but no longer the database.
    assert tool.main([migrated["db"], "--compare", migrated["new"]]) == 1


def test_an_existing_target_is_refused(migrated):
    Path(migrated["new"]).write_text("keep me")
    with pytest.raises(StateConflict, match="already exists"):
        _build(migrated)
    assert Path(migrated["new"]).read_text() == "keep me"
