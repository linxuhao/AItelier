"""Candidate 1: platform Git custody schema, privacy, repository module, closure digest.

Acceptance criteria covered here:
- c1-schema: the additive private custody tables/constraints/triggers exist after
  State initialization, initialization is idempotent, and the existing artifact
  and release tables/triggers keep their definitions and behavior.
- c2-privacy: every new custody table is classified private, has no public
  projection, and an untrusted connection is refused.
- c3-repo-module: the feature flag is default-off, the custody root and
  per-project bare repositories are private 0700 with the exact design Git
  configuration and isolated object stores, the project-to-repo mapping is
  collision-free and traversal-safe, the shared/exclusive flock helpers work,
  and custody/pin refs are validated.
- c4-closure-digest: the canonical manifest bytes and typed closure ref are
  exact, malformed refs fail closed, and the digest is SHA-256 of the manifest.
- c5-tests: a real fixture repository's digest matches an independently computed
  expected value and is unchanged across repack, gc, and a bare copy.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import random
import re
import sqlite3
import stat
import subprocess
import threading
import time

import pytest

from core import closed_git, state_git_artifacts, state_git_custody as custody
from core.state_graph import StateConflict
from core.state_privacy import PRIVATE_STATE_TABLES, PROJECTIONS, PUBLIC_STATE_TABLES

CUSTODY_TABLES = {
    "state_git_projects",
    "state_git_custody",
    "state_git_custody_intake",
    "state_git_custody_pins",
    "state_git_custody_migration",
    "state_git_custody_migration_marker",
    "state_git_custody_releases",
    "state_git_gc_runs",
    "state_git_fsck_runs",
}

TABLE_COLUMNS = {
    "state_git_projects": ["project_id", "repo_key", "created_at"],
    "state_git_custody": [
        "project_id", "commit_sha", "tree_sha", "bundle_sha256", "closure_sha256",
        "intake_kind", "base_commit_sha", "ref_name", "state", "created_at", "released_at"],
    "state_git_custody_intake": [
        "intake_id", "project_id", "commit_sha", "base_commit_sha", "kind", "state",
        "quarantine_path", "created_at", "updated_at"],
    "state_git_custody_pins": [
        "pin_id", "project_id", "base_commit_sha", "ref_name", "intake_id", "created_at"],
    "state_git_custody_migration": [
        "project_id", "commit_sha", "phase", "attempts", "last_error", "updated_at"],
    "state_git_custody_migration_marker": [
        "marker_id", "active", "set_at", "set_by", "set_reason", "cleared_at", "cleared_by"],
    "state_git_custody_releases": [
        "bundle_sha256", "commit_sha", "tree_sha", "released_at", "actor", "rule"],
    "state_git_gc_runs": [
        "project_id", "run_id", "started_at", "finished_at", "packs_before", "packs_after",
        "object_count_before", "object_count_after", "object_bytes_before",
        "object_bytes_after", "reclaimed_bytes", "peak_rss_bytes", "result", "detail"],
    "state_git_fsck_runs": [
        "project_id", "run_id", "checked_at", "ok", "errors", "object_count", "object_bytes"],
}

COMMIT_1 = "1" * 40
COMMIT_2 = "2" * 40
TREE_1 = "3" * 40
BUNDLE_1 = "a" * 64
CLOSURE_1 = "b" * 64
NOW = "2026-12-17T00:00:00+00:00"


# ---------------------------------------------------------------- git helper
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-test-home",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    if extra:
        env.update(extra)
    return env


def _git(repo, *args, input=None, check=True, env_extra=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, text=True,
        env=_git_env(env_extra), check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr[-500:]}")
    return result


def _commit_env():
    return {
        "GIT_AUTHOR_NAME": "Custody Test",
        "GIT_AUTHOR_EMAIL": "custody-test@example.invalid",
        "GIT_COMMITTER_NAME": "Custody Test",
        "GIT_COMMITTER_EMAIL": "custody-test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }


def _commit(repo, message):
    env_extra = _commit_env()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env_extra=env_extra)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def fixture_repo(tmp_path):
    repo = tmp_path / "fixture-source"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Test")
    _git(repo, "config", "user.email", "custody-test@example.invalid")
    (repo / "README.md").write_text("one\n", encoding="utf-8")
    (repo / "dir").mkdir()
    (repo / "dir" / "a.txt").write_text("alpha\n", encoding="utf-8")
    script = repo / "dir" / "script.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(script, 0o755)
    first = _commit(repo, "first")
    (repo / "README.md").write_text("one\ntwo\n", encoding="utf-8")
    (repo / "dir" / "a.txt").unlink()
    nested = repo / "deep" / "nested"
    nested.mkdir(parents=True)
    (nested / "blob.bin").write_bytes(bytes(range(256)) * 4)
    (repo / "link").symlink_to("README.md")
    second = _commit(repo, "second")
    return repo, first, second


def _expected_closure(repo, commit):
    """Independent expected manifest/digest, computed one object at a time."""
    listed = _git(repo, "rev-list", "--objects", commit).stdout.splitlines()
    oids = sorted({line.split()[0] for line in listed if line.strip()})
    manifest = b"aitelier-closure-v1\n"
    for oid in oids:
        kind = _git(repo, "cat-file", "-t", oid).stdout.strip()
        size = int(_git(repo, "cat-file", "-s", oid).stdout.strip())
        assert kind in {"commit", "tree", "blob"}
        manifest += f"{oid} {kind} {size}\n".encode("ascii")
    return manifest, hashlib.sha256(manifest).hexdigest(), oids


# ------------------------------------------------------------ schema (c1)
class TestSchemaInitialization:
    def _service(self, tmp_path):
        from core.state_database import StateDatabase
        from core.state_service import StateService
        return StateService(StateDatabase(str(tmp_path / "state.sqlite")),
                            actor="test", project_read_trusted=True)

    def test_state_initialization_creates_every_custody_table_and_column(self, tmp_path):
        service = self._service(tmp_path)
        with sqlite3.connect(service.db.db_path) as raw:
            tables = {row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            assert CUSTODY_TABLES <= tables
            for table, columns in TABLE_COLUMNS.items():
                actual = [row[1] for row in raw.execute(f"PRAGMA table_info({table})")]
                assert actual == columns, (table, actual)
            triggers = {row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            assert {
                "state_git_custody_delta_base_present",
                "state_git_custody_delta_base_update",
                "state_git_custody_immutable_update",
                "state_git_custody_no_delete",
                "state_git_projects_immutable",
                "state_git_projects_no_delete",
                "state_git_custody_releases_no_update",
                "state_git_custody_releases_no_delete",
            } <= triggers

    def test_existing_artifact_release_tables_and_triggers_are_preserved(self, tmp_path):
        service = self._service(tmp_path)
        with sqlite3.connect(service.db.db_path) as raw:
            triggers = {row[0]: row[1] for row in raw.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger'")}
            views = {row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='view'")}
            tables = {row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "state_git_artifacts_no_update", "state_git_artifacts_no_delete",
            "state_git_bundle_store_depth_one", "state_git_bundle_store_no_update",
            "state_git_bundle_store_no_delete", "state_git_bundle_releases_no_update",
            "state_git_bundle_releases_no_delete",
        } <= set(triggers)
        assert "'recoverable Git artifacts are immutable'" in triggers[
            "state_git_artifacts_no_update"]
        assert "'retained Git bundle bytes are retained until released'" in triggers[
            "state_git_bundle_store_no_delete"]
        assert "state_git_bundle_releases" in triggers["state_git_bundle_store_no_delete"]
        assert {
            "state_git_artifacts", "state_git_bundle_store", "state_git_bundle_releases",
        } <= tables
        assert "state_git_bundle_custody" in views
        # The old artifact/release triggers still act.
        with sqlite3.connect(service.db.db_path) as raw:
            raw.execute(
                "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,retained_ref,"
                "bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
                (COMMIT_1, TREE_1, BUNDLE_1, "state-db:git-bundle:sha256:" + BUNDLE_1,
                 b"", NOW))
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                raw.execute("UPDATE state_git_artifacts SET tree_sha=? WHERE commit_sha=?",
                            (COMMIT_2, COMMIT_1))
            raw.execute(
                "INSERT INTO state_git_bundle_releases(bundle_sha256,commit_sha,codec,"
                "base_sha256,raw_size,payload_bytes,released_at,actor,rule,rows_before,"
                "payload_before,rows_after,payload_after) "
                "VALUES(?,?, 'raw',NULL,1,1,?,?,'no-live-consumer@2',1,1,0,0)",
                (BUNDLE_1, COMMIT_1, NOW, "tester"))
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                raw.execute("DELETE FROM state_git_bundle_releases WHERE bundle_sha256=?",
                            (BUNDLE_1,))
            raw.rollback()

    def test_initialization_is_idempotent_and_preserves_custody_rows(self, tmp_path):
        service = self._service(tmp_path)
        with sqlite3.connect(service.db.db_path) as raw:
            raw.execute(
                "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
                ("project-a", "p-" + "a" * 64, NOW))
            raw.commit()
            before = [tuple(row) for row in raw.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]
        from core.state_attempt_schema import initialize
        from core.state_attempts import SCHEMA
        initialize(service.db, SCHEMA)
        initialize(service.db, SCHEMA)
        with sqlite3.connect(service.db.db_path) as raw:
            after = [tuple(row) for row in raw.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]
            rows = raw.execute("SELECT project_id,repo_key FROM state_git_projects").fetchall()
        assert after == before
        assert rows == [("project-a", "p-" + "a" * 64)]


class TestSchemaConstraintsAndTriggers:
    def _db(self, tmp_path):
        from core.state_database import StateDatabase
        from core.state_service import StateService
        service = StateService(StateDatabase(str(tmp_path / "state.sqlite")),
                               actor="test", project_read_trusted=True)
        return sqlite3.connect(service.db.db_path)

    @staticmethod
    def _project(conn, project_id="project-a", repo_key=None):
        if repo_key is None:
            repo_key = "p-" + hashlib.sha256(project_id.encode()).hexdigest()
        conn.execute(
            "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
            (project_id, repo_key, NOW))

    def _custody(self, conn, project_id="project-a", commit=COMMIT_1, tree=TREE_1,
                 intake_kind="bootstrap", base=None, state="present", released_at=None,
                 ref_name=None):
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, commit, tree, BUNDLE_1, CLOSURE_1, intake_kind, base,
             ref_name or custody.custody_ref(commit), state, NOW, released_at))

    def test_project_key_mapping_constraints(self, tmp_path):
        conn = self._db(tmp_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                self._project(conn, "p1", "../escape")
            with pytest.raises(sqlite3.IntegrityError):
                self._project(conn, "p2", "a/b")
            with pytest.raises(sqlite3.IntegrityError):
                self._project(conn, "p3", "")
            self._project(conn, "project-a", "p-" + "a" * 64)
            with pytest.raises(sqlite3.IntegrityError):
                self._project(conn, "project-b", "p-" + "a" * 64)
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
                    ("project-a", "p-" + "b" * 64, NOW))
        finally:
            conn.close()

    def test_custody_row_constraints_and_delta_base_trigger(self, tmp_path):
        conn = self._db(tmp_path)
        try:
            self._custody(conn)
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn)  # duplicate primary key
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-bad-kind", commit=COMMIT_2,
                              intake_kind="unknown")
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-bad-state", commit=COMMIT_2, state="gone")
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-bad-sha", commit="A" * 40,
                              ref_name="refs/aitelier/custody/" + "A" * 40)
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-released", commit=COMMIT_2, state="released")
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-present-at", commit=COMMIT_2,
                              released_at=NOW)
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="p-ref", commit=COMMIT_2,
                              ref_name="refs/aitelier/custody/" + COMMIT_1)
            # A delta base must be a present same-project custody commit.
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="project-a", commit=COMMIT_2,
                              intake_kind="delta", base=COMMIT_1 + "0")
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="project-a", commit=COMMIT_2,
                              intake_kind="delta", base=None)
            self._custody(conn, project_id="project-a", commit=COMMIT_2)
            self._custody(conn, project_id="project-b", commit="4" * 40)
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="project-a", commit="5" * 40,
                              intake_kind="delta", base="4" * 40)  # foreign project base
            self._custody(conn, project_id="project-a", commit="6" * 40,
                          intake_kind="delta", base=COMMIT_2)
            # A released base can no longer authorize a new delta.
            conn.execute("UPDATE state_git_custody SET state='released',released_at=? "
                         "WHERE project_id='project-a' AND commit_sha=?", (NOW, COMMIT_2))
            with pytest.raises(sqlite3.IntegrityError):
                self._custody(conn, project_id="project-a", commit="7" * 40,
                              intake_kind="delta", base=COMMIT_2)
        finally:
            conn.close()

    def test_intake_pin_migration_and_maintenance_constraints(self, tmp_path):
        conn = self._db(tmp_path)
        try:
            conn.execute(
                "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                "VALUES('intake-1','project-a',?,NULL,'bootstrap','fetching','/tmp/q',?,?)",
                (COMMIT_1, NOW, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                    "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                    "VALUES('intake-2','project-a',?,NULL,'bootstrap','bad','/tmp/q',?,?)",
                    (COMMIT_2, NOW, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                    "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                    "VALUES('intake-3','project-a',?,NULL,'delta','fetching','/tmp/q',?,?)",
                    (COMMIT_2, NOW, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                    "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                    "VALUES('intake-1','project-a',?,NULL,'bootstrap','fetching','/tmp/q',?,?)",
                    (COMMIT_2, NOW, NOW))

            ref_name = custody.pin_ref("pin-1", COMMIT_1)
            conn.execute(
                "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,ref_name,"
                "intake_id,created_at) VALUES('pin-1','project-a',?,?,'intake-1',?)",
                (COMMIT_1, ref_name, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,"
                    "ref_name,intake_id,created_at) VALUES('pin-2','project-a',?,?,'i-2',?)",
                    (COMMIT_1, "refs/aitelier/pins/wrong/" + COMMIT_1, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,"
                    "ref_name,intake_id,created_at) VALUES('../bad','project-a',?,?,'i-3',?)",
                    (COMMIT_1, ref_name, NOW))

            conn.execute(
                "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,attempts,"
                "last_error,updated_at) VALUES('project-a',?,'exported',0,NULL,?)",
                (COMMIT_1, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,"
                    "attempts,last_error,updated_at) VALUES('project-a',?,'exported',-1,NULL,?)",
                    (COMMIT_2, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,"
                    "attempts,last_error,updated_at) VALUES('project-a',?,'exported',0,NULL,?)",
                    (COMMIT_1, NOW))

            conn.execute(
                "INSERT INTO state_git_gc_runs(project_id,run_id,started_at,finished_at,"
                "packs_before,packs_after,object_count_before,object_count_after,"
                "object_bytes_before,object_bytes_after,reclaimed_bytes,peak_rss_bytes,result,detail) "
                "VALUES('project-a','run-1',?,?,1,1,10,9,100,90,10,1024,'ok','done')",
                (NOW, NOW))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_gc_runs(project_id,run_id,started_at,result) "
                    "VALUES('project-a','run-1',?,'ok')", (NOW,))  # duplicate PK
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_gc_runs(project_id,run_id,started_at,packs_before,result) "
                    "VALUES('project-a','run-3',?,-1,'ok')", (NOW,))
            conn.execute(
                "INSERT INTO state_git_fsck_runs(project_id,run_id,checked_at,ok,errors,"
                "object_count,object_bytes) VALUES('project-a','fsck-1',?,1,0,10,100)",
                (NOW,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_fsck_runs(project_id,run_id,checked_at,ok,errors,"
                    "object_count,object_bytes) VALUES('project-a','fsck-2',?,2,0,10,100)",
                    (NOW,))
        finally:
            conn.close()

    def test_custody_and_project_rows_refuse_delete_and_immutable_updates(self, tmp_path):
        conn = self._db(tmp_path)
        try:
            self._project(conn)
            self._custody(conn)
            conn.commit()
            # DELETE is never accepted on custody rows or project mappings.
            with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
                conn.execute("DELETE FROM state_git_custody WHERE project_id='project-a'")
            with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
                conn.execute("DELETE FROM state_git_projects WHERE project_id='project-a'")
            # Every column except state/released_at is immutable, so a direct
            # tamper of the recorded tree/closure/digest/ref is refused.
            immutable_updates = [
                ("tree_sha", "9" * 40),
                ("bundle_sha256", "c" * 64),
                ("closure_sha256", "d" * 64),
                ("intake_kind", "migrated"),
                ("base_commit_sha", COMMIT_2),
                ("ref_name", custody.custody_ref(COMMIT_2)),
                ("created_at", "2026-12-18T00:00:00+00:00"),
                ("project_id", "project-b"),
                ("commit_sha", COMMIT_2),
            ]
            for column, value in immutable_updates:
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    conn.execute(
                        f"UPDATE state_git_custody SET {column}=? "
                        "WHERE project_id='project-a' AND commit_sha=?",
                        (value, COMMIT_1))
            # No-op and present-to-released are the only admitted shapes.
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute("UPDATE state_git_custody SET state='present' "
                             "WHERE project_id='project-a' AND commit_sha=?", (COMMIT_1,))
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute("UPDATE state_git_custody SET state='released' "
                             "WHERE project_id='project-a' AND commit_sha=?", (COMMIT_1,))
            conn.execute("UPDATE state_git_custody SET state='released', released_at=? "
                         "WHERE project_id='project-a' AND commit_sha=?", (NOW, COMMIT_1))
            row = conn.execute(
                "SELECT state, released_at FROM state_git_custody "
                "WHERE project_id='project-a' AND commit_sha=?", (COMMIT_1,)).fetchone()
            assert row == ("released", NOW)
            # A released row can no longer be updated back or forward.
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute("UPDATE state_git_custody SET state='present', released_at=NULL "
                             "WHERE project_id='project-a' AND commit_sha=?", (COMMIT_1,))
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute("UPDATE state_git_custody SET released_at=? "
                             "WHERE project_id='project-a' AND commit_sha=?",
                             ("2026-12-19T00:00:00+00:00", COMMIT_1))
            assert conn.execute(
                "SELECT state, released_at FROM state_git_custody "
                "WHERE project_id='project-a' AND commit_sha=?", (COMMIT_1,)).fetchone() \
                == ("released", NOW)
            # state_git_projects: key, id and creation time are immutable; an
            # identical-value update is a harmless no-op.
            for column, value in (("repo_key", "p-" + "b" * 64),
                                  ("project_id", "project-b"),
                                  ("created_at", "2026-12-18T00:00:00+00:00")):
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    conn.execute(
                        f"UPDATE state_git_projects SET {column}=? WHERE project_id='project-a'",
                        (value,))
            conn.execute("UPDATE state_git_projects SET repo_key=repo_key "
                         "WHERE project_id='project-a'")
            assert conn.execute("SELECT project_id, repo_key FROM state_git_projects").fetchall() \
                == [("project-a", "p-" + hashlib.sha256(b"project-a").hexdigest())]
        finally:
            conn.close()

    def test_custody_tamper_triggers_survive_reopen(self, tmp_path):
        path = tmp_path / "state.sqlite"
        conn = self._db(tmp_path)
        try:
            self._project(conn)
            self._custody(conn)
            conn.commit()
        finally:
            conn.close()
        # Reopening the database file without re-running initialization keeps
        # the persisted triggers and their refusals.
        with sqlite3.connect(path) as reopened:
            triggers = {row[0] for row in reopened.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            assert {
                "state_git_projects_immutable", "state_git_projects_no_delete",
                "state_git_custody_immutable_update", "state_git_custody_no_delete",
            } <= triggers
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                reopened.execute("UPDATE state_git_custody SET tree_sha=? "
                                 "WHERE project_id='project-a' AND commit_sha=?",
                                 ("9" * 40, COMMIT_1))
            with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
                reopened.execute("DELETE FROM state_git_custody")
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                reopened.execute("UPDATE state_git_projects SET repo_key=? "
                                 "WHERE project_id='project-a'", ("p-" + "c" * 64,))
            with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
                reopened.execute("DELETE FROM state_git_projects")
            assert reopened.execute(
                "SELECT tree_sha FROM state_git_custody WHERE project_id='project-a'"
            ).fetchone() == (TREE_1,)

    def test_custody_release_ledger_is_append_only(self, tmp_path):
        conn = self._db(tmp_path)
        try:
            conn.execute(
                "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
                "released_at,actor,rule) VALUES(?,?,?,?,?,'no-live-consumer@3/retention=30d')",
                (BUNDLE_1, COMMIT_1, TREE_1, NOW, "tester"))
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute("UPDATE state_git_custody_releases SET actor='x' "
                             "WHERE bundle_sha256=?", (BUNDLE_1,))
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute("DELETE FROM state_git_custody_releases WHERE bundle_sha256=?",
                             (BUNDLE_1,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
                    "released_at,actor,rule) VALUES(?,?,?,?,?,'r')",
                    ("not-a-digest", COMMIT_1, TREE_1, NOW, "tester"))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
                    "released_at,actor,rule) VALUES(?,?,?,?,?,'r')",
                    (BUNDLE_1, COMMIT_2, TREE_1, NOW, "tester"))
        finally:
            conn.close()


# ------------------------------------------------- C1 coexistence release skip
class TestC1CoexistenceReleaseSkip:
    """Old-store release selection never selects a present custody commit.

    design/state_platform_git_custody.md sections 2.2 and 5.2: while both
    stores coexist, a present ``state_git_custody`` row in any project wins
    over old-store release selection; an absent or released custody row keeps
    the ordinary no-live-consumer eligibility rules.
    """

    @staticmethod
    def _conn(tmp_path):
        from core.state_database import StateDatabase
        from core.state_service import StateService
        service = StateService(StateDatabase(str(tmp_path / "coexistence.sqlite")),
                               actor="test", project_read_trusted=True)
        conn = sqlite3.connect(service.db.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _artifact(conn, commit, tree, data):
        digest = hashlib.sha256(data).hexdigest()
        state_git_artifacts.store_candidate(conn, {
            "commit_sha": commit, "tree_sha": tree, "bundle_sha256": digest,
            "retained_ref": state_git_artifacts.typed_ref(digest),
            "bundle_bytes": data,
        })
        return digest

    @staticmethod
    def _present_custody(conn, project_id, commit, tree, digest):
        repo_key = "p-" + hashlib.sha256(project_id.encode()).hexdigest()
        conn.execute(
            "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
            (project_id, repo_key, NOW))
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
            (project_id, commit, tree, digest, "d" * 64,
             custody.custody_ref(commit), NOW))

    def test_release_plan_skips_present_custody_commit_in_any_project(self, tmp_path):
        conn = self._conn(tmp_path)
        try:
            skipped_commit, skipped_tree = "c" * 40, "d" * 40
            control_commit, control_tree = "e" * 40, "f" * 40
            skipped_data = random.Random(31).randbytes(64 * 1024)
            control_data = random.Random(32).randbytes(64 * 1024)
            skipped_digest = self._artifact(conn, skipped_commit, skipped_tree, skipped_data)
            control_digest = self._artifact(conn, control_commit, control_tree, control_data)
            before = state_git_artifacts.release_plan(conn)
            assert set(before["digests"]) == {skipped_digest, control_digest}
            # The custody row names a different project on purpose: C1 skips by
            # commit across every project, not only the artifact's own project.
            self._present_custody(conn, "other-project", skipped_commit, skipped_tree,
                                  skipped_digest)
            plan = state_git_artifacts.release_plan(conn)
            assert plan["digests"] == [control_digest]
            assert plan["rows"] == 1 and plan["eligible_rows"] == 1
            assert [row["commit_sha"] for row in plan["selected"]] == [control_commit]
        finally:
            conn.close()

    def test_released_custody_row_does_not_make_the_artifact_ineligible(self, tmp_path):
        conn = self._conn(tmp_path)
        try:
            commit, tree = "1" * 40, "2" * 40
            data = random.Random(33).randbytes(64 * 1024)
            digest = self._artifact(conn, commit, tree, data)
            self._present_custody(conn, "project-a", commit, tree, digest)
            assert state_git_artifacts.release_plan(conn)["digests"] == []
            conn.execute("UPDATE state_git_custody SET state='released',released_at=? "
                         "WHERE project_id=? AND commit_sha=?", (NOW, "project-a", commit))
            plan = state_git_artifacts.release_plan(conn)
            assert plan["digests"] == [digest]
            assert plan["rows"] == 1
        finally:
            conn.close()

    def test_release_bundles_apply_skips_present_custody_commit(self, tmp_path):
        conn = self._conn(tmp_path)
        try:
            skipped_commit, skipped_tree = "3" * 40, "4" * 40
            control_commit, control_tree = "5" * 40, "6" * 40
            skipped_data = random.Random(34).randbytes(64 * 1024)
            control_data = random.Random(35).randbytes(64 * 1024)
            skipped_digest = self._artifact(conn, skipped_commit, skipped_tree, skipped_data)
            control_digest = self._artifact(conn, control_commit, control_tree, control_data)
            self._present_custody(conn, "other-project", skipped_commit, skipped_tree,
                                  skipped_digest)
            result = state_git_artifacts.release_bundles(
                conn, actor="fixture:release", admin=True, retention_days=0)
            assert result["released_rows"] == 1
            assert result["digests"] == [control_digest]
            # The skipped commit's old payload, custody row and artifact row stay
            # untouched; only the control commit left the old store.
            assert state_git_artifacts.load_stored_bundle(conn, skipped_digest) == skipped_data
            assert [row["bundle_sha256"] for row in conn.execute(
                "SELECT bundle_sha256 FROM state_git_bundle_store")] == [skipped_digest]
            assert conn.execute("SELECT tree_sha FROM state_git_artifacts WHERE commit_sha=?",
                                (skipped_commit,)).fetchone()[0] == skipped_tree
            assert conn.execute("SELECT count(*) FROM state_git_artifacts").fetchone()[0] == 2
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='other-project' "
                "AND commit_sha=? AND state='present'", (skipped_commit,)).fetchone()[0] == 1
            releases = [dict(row) for row in conn.execute(
                "SELECT bundle_sha256,commit_sha,rule FROM state_git_bundle_releases")]
            assert [(row["bundle_sha256"], row["commit_sha"]) for row in releases] == [
                (control_digest, control_commit)]
            assert releases[0]["rule"] == "no-live-consumer@2/retention=unbounded"
            with pytest.raises(StateConflict, match="released"):
                state_git_artifacts.load_stored_bundle(conn, control_digest)
            assert state_git_artifacts.release_plan(conn)["digests"] == []
        finally:
            conn.close()


# ----------------------------------------------------------- privacy (c2)
class TestCustodyPrivacy:
    def test_every_custody_table_is_private_and_unprojected(self):
        assert CUSTODY_TABLES <= set(PRIVATE_STATE_TABLES)
        assert not (CUSTODY_TABLES & set(PUBLIC_STATE_TABLES))
        assert not (CUSTODY_TABLES & set(PROJECTIONS))

    def test_untrusted_connection_is_refused_for_every_custody_table(self, tmp_path):
        from core.state_commands import ProjectPrivate
        from core.state_database import StateDatabase
        from core.state_graph import StateGraphStore
        from core.state_service import StateService
        service = StateService(StateDatabase(str(tmp_path / "state.sqlite")),
                               actor="test", project_read_trusted=True)
        service.create_project("project-a", "Project A")
        service.open_project("project-a")
        canary = "CANARY-CUSTODY-ROW"
        with sqlite3.connect(service.db.db_path) as raw:
            raw.execute(
                "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
                (canary, "p-" + "a" * 64, NOW))
            raw.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
                "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
                "VALUES(?,?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
                (canary, COMMIT_1, TREE_1, BUNDLE_1, CLOSURE_1, custody.custody_ref(COMMIT_1), NOW))
            raw.execute(
                "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                "VALUES(?, 'project-a', ?, NULL, 'bootstrap', 'fetching', ?, ?, ?)",
                (canary, COMMIT_1, canary, NOW, NOW))
            raw.execute(
                "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,ref_name,"
                "intake_id,created_at) VALUES('pin-canary','project-a',?,?,?,?)",
                (COMMIT_1, custody.pin_ref("pin-canary", COMMIT_1), canary, NOW))
            raw.execute(
                "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,attempts,"
                "last_error,updated_at) VALUES('project-a',?,'exported',0,?,?)",
                (COMMIT_1, canary, NOW))
            raw.execute(
                "INSERT INTO state_git_custody_migration_marker(marker_id,active,set_at,"
                "set_by,set_reason,cleared_at,cleared_by) VALUES(1,1,?,?,?,NULL,NULL)",
                (NOW, canary, canary))
            raw.execute(
                "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
                "released_at,actor,rule) VALUES(?,?,?,?,?,'r')",
                (BUNDLE_1, COMMIT_1, TREE_1, NOW, canary))
            raw.execute(
                "INSERT INTO state_git_gc_runs(project_id,run_id,started_at,result,detail) "
                "VALUES('project-a','run-1',?,'ok',?)", (NOW, canary))
            raw.execute(
                "INSERT INTO state_git_fsck_runs(project_id,run_id,checked_at,ok,errors,"
                "object_count,object_bytes) VALUES(?, 'fsck-1', ?, 1, 0, 0, 0)",
                (canary, NOW))
            raw.commit()
        with sqlite3.connect(service.db.db_path) as raw:
            for table in sorted(CUSTODY_TABLES):
                rows = raw.execute(f"SELECT * FROM {table}").fetchall()
                assert canary in repr(rows), table
        untrusted = StateGraphStore(service.db, project_read_trusted=False)
        for table in sorted(CUSTODY_TABLES):
            for sql in (f"SELECT * FROM {table}", f"SELECT count(*) FROM main.{table}"):
                with pytest.raises(ProjectPrivate):
                    with untrusted.transaction() as conn:
                        conn.execute(sql).fetchall()


# ------------------------------------------------------- repo module (c3)
class TestFeatureFlagDefaultOff:
    @pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "random", "  "])
    def test_unset_or_disabled_means_disabled_and_refuses_mutation(
            self, tmp_path, monkeypatch, value):
        if value is None:
            monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
        else:
            monkeypatch.setenv(custody.FEATURE_ENV, value)
        assert custody.enabled() is False
        root = tmp_path / "custody-root"
        with pytest.raises(StateConflict, match="disabled"):
            custody.ensure_custody_root(root)
        assert not root.exists()
        with pytest.raises(StateConflict, match="disabled"):
            custody.init_project_repo("project-a", root)
        assert not root.exists()

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " On "])
    def test_explicit_affirmative_enables(self, monkeypatch, value):
        monkeypatch.setenv(custody.FEATURE_ENV, value)
        assert custody.enabled() is True


@pytest.fixture
def enabled_env(monkeypatch, tmp_path):
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "aitelier-home"))
    return tmp_path


class TestCustodyRootAndRepositories:
    def test_default_custody_root_is_private_and_idempotent(self, enabled_env):
        expected = enabled_env / "aitelier-home" / "state-git-custody"
        assert custody.custody_root() == expected
        root = custody.ensure_custody_root()
        assert root == expected
        assert stat.S_IMODE(os.lstat(root).st_mode) == 0o700
        assert custody.ensure_custody_root() == root
        assert stat.S_IMODE(os.lstat(root).st_mode) == 0o700
        os.chmod(root, 0o755)
        assert custody.ensure_custody_root() == root
        assert stat.S_IMODE(os.lstat(root).st_mode) == 0o700

    def test_custody_root_refuses_symlinks(self, enabled_env):
        target = enabled_env / "real-root"
        target.mkdir(mode=0o700)
        link = enabled_env / "link-root"
        link.symlink_to(target)
        with pytest.raises(StateConflict, match="private directory"):
            custody.ensure_custody_root(link)

    def test_repo_key_mapping_is_collision_free_and_traversal_safe(self, enabled_env):
        root = enabled_env / "custody-root"
        project_ids = [
            "../escape", "/etc/passwd", "a/b", "..", ".", "project-one",
            "project.one", "project_ä", "x" * 500, "a\\b", "a\x00b",
        ]
        keys = [custody.repo_key(pid) for pid in project_ids]
        assert len(set(keys)) == len(project_ids)
        for pid, key in zip(project_ids, keys):
            assert re.fullmatch(r"p-[0-9a-f]{64}", key), (pid, key)
            assert "/" not in key and "\\" not in key and ".." not in key
            path = custody.project_repo_path(pid, root)
            assert path.parent == root
            assert path.name == key + ".git"
            assert path.resolve(strict=False).is_relative_to(root.resolve(strict=False))
        assert custody.repo_key("project-one") == custody.repo_key("project-one")
        with pytest.raises(StateConflict):
            custody.repo_key("")
        with pytest.raises(StateConflict):
            custody.repo_key(None)

    def test_project_repo_is_private_bare_and_exactly_configured(self, enabled_env):
        root = enabled_env / "custody-root"
        repo = custody.init_project_repo("project-a", root)
        assert repo == root / (custody.repo_key("project-a") + ".git")
        assert stat.S_IMODE(os.lstat(root).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(repo).st_mode) == 0o700
        assert _git(repo, "rev-parse", "--is-bare-repository").stdout.strip() == "true"
        assert _git(repo, "remote").stdout.strip() == ""
        expected = {
            "gc.auto": "0",
            "receive.autogc": "false",
            "core.logAllRefUpdates": "false",
            "transfer.fsckObjects": "true",
            "fetch.fsckObjects": "true",
            "pack.threads": "1",
            "core.fsync": "all",
        }
        for key, value in expected.items():
            actual = _git(repo, "config", "--local", "--no-includes", "--get", key).stdout.strip()
            assert actual == value, (key, actual)
        hooks_path = Path(_git(repo, "config", "--local", "--no-includes", "--get",
                               "core.hooksPath").stdout.strip())
        assert hooks_path.parts[-1] == custody.HOOKS_DIRNAME
        assert hooks_path.is_dir() and not hooks_path.is_symlink()
        assert stat.S_IMODE(os.lstat(hooks_path).st_mode) == 0o700
        assert list(hooks_path.iterdir()) == []
        default_hooks = repo / "hooks"
        assert not default_hooks.exists() or list(default_hooks.iterdir()) == []
        assert not (repo / "objects" / "info" / "alternates").exists()
        assert not (repo / "objects" / "info" / "http-alternates").exists()
        assert not (repo / "shallow").exists()
        assert not (repo / "info" / "grafts").exists()
        # Idempotent re-initialization keeps the same repository and config.
        assert custody.init_project_repo("project-a", root) == repo
        assert _git(repo, "config", "--local", "--no-includes", "--get",
                    "core.hooksPath").stdout.strip() == str(hooks_path)

    def test_projects_get_separate_object_stores(self, enabled_env):
        root = enabled_env / "custody-root"
        repo_a = custody.init_project_repo("project-a", root)
        repo_b = custody.init_project_repo("project-b", root)
        assert repo_a != repo_b
        assert os.stat(repo_a / "objects").st_ino != os.stat(repo_b / "objects").st_ino
        blob = _git(repo_a, "hash-object", "-w", "--stdin", input="only in a\n").stdout.strip()
        assert _git(repo_a, "cat-file", "-e", blob, check=False).returncode == 0
        assert _git(repo_b, "cat-file", "-e", blob, check=False).returncode != 0
        for repo in (repo_a, repo_b):
            assert not (repo / "objects" / "info" / "alternates").exists()

    def test_shared_and_exclusive_lock_helpers(self, enabled_env):
        repo = custody.init_project_repo("project-a", enabled_env / "custody-root")
        lock_path = repo / custody.LOCK_FILENAME
        assert custody.repo_lock_path(repo) == lock_path
        with custody.shared_repo_lock(repo) as path:
            assert path == lock_path
            assert stat.S_IMODE(os.lstat(lock_path).st_mode) == 0o600
            with custody.shared_repo_lock(repo):
                with pytest.raises(BlockingIOError):
                    with custody.exclusive_repo_lock(repo, blocking=False):
                        pass
        with custody.exclusive_repo_lock(repo) as path:
            assert path == lock_path
            with pytest.raises(BlockingIOError):
                with custody.shared_repo_lock(repo, blocking=False):
                    pass
            with pytest.raises(BlockingIOError):
                with custody.exclusive_repo_lock(repo, blocking=False):
                    pass
        acquired = threading.Event()

        def waiter():
            with custody.exclusive_repo_lock(repo):
                acquired.set()

        with custody.shared_repo_lock(repo):
            thread = threading.Thread(target=waiter, daemon=True)
            thread.start()
            time.sleep(0.05)
            assert not acquired.is_set()
        thread.join(timeout=5)
        assert acquired.is_set()

    def test_custody_and_pin_ref_helpers_validate_inputs(self, enabled_env):
        ref = custody.custody_ref(COMMIT_1)
        assert ref == "refs/aitelier/custody/" + COMMIT_1
        pin = custody.pin_ref("pin-01", COMMIT_2)
        assert pin == "refs/aitelier/pins/pin-01/" + COMMIT_2
        for bad in ("", COMMIT_1[:-1], "A" * 40, "g" * 40, None, COMMIT_1 + "/x"):
            with pytest.raises(StateConflict):
                custody.custody_ref(bad)
            with pytest.raises(StateConflict):
                custody.pin_ref("pin-01", bad)
        for bad_pin in ("", ".", "..", "../x", "a/b", "pin id", "pin..x", "a" * 129):
            with pytest.raises(StateConflict):
                custody.pin_ref(bad_pin, COMMIT_1)
        # Generated refs are valid Git refs and can be created in a project repo.
        repo = custody.init_project_repo("project-a", enabled_env / "custody-root")
        check = _git(repo, "check-ref-format", ref)
        assert check.returncode == 0
        check = _git(repo, "check-ref-format", pin)
        assert check.returncode == 0
        blob = _git(repo, "hash-object", "-w", "--stdin", input="ref target\n").stdout.strip()
        assert _git(repo, "update-ref", ref, blob).returncode == 0
        assert _git(repo, "update-ref", pin, blob).returncode == 0
        show = _git(repo, "show-ref").stdout
        assert ref in show and pin in show


class TestAtomicConcurrentInitialization:
    def test_concurrent_first_initialization_all_succeed(self, enabled_env):
        root = enabled_env / "custody-root"
        project = "project-concurrent"
        rounds, threads_n = 5, 6
        barrier = threading.Barrier(threads_n)
        results, errors = [], []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=30)
                for _ in range(rounds):
                    repo = custody.init_project_repo(project, root)
                    with lock:
                        results.append(repo)
            except BaseException as exc:  # noqa: BLE001 - reported to the assertion
                with lock:
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(threads_n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
            assert not thread.is_alive(), "an initializer thread did not finish"
        assert errors == []
        expected = custody.project_repo_path(project, root)
        assert len(results) == threads_n * rounds
        assert all(repo == expected for repo in results)
        assert _git(expected, "rev-parse", "--is-bare-repository").stdout.strip() == "true"
        assert not [p for p in root.iterdir()
                    if p.name.startswith(custody.TEMP_REPO_PREFIX)]

    def test_stale_temp_dirs_are_cleaned_under_the_root_lock(self, enabled_env):
        root = custody.ensure_custody_root(enabled_env / "custody-root")
        stale = root / (custody.TEMP_REPO_PREFIX + "stale-partial")
        stale.mkdir()
        (stale / "partial.txt").write_text("partial\n", encoding="utf-8")
        # A temp directory left by a crash mid-`git init --bare`.
        _git(enabled_env, "init", "--bare", "--quiet", str(stale))
        repo = custody.init_project_repo("project-a", root)
        assert not stale.exists()
        assert _git(repo, "rev-parse", "--is-bare-repository").stdout.strip() == "true"
        # Cleanup also happens when the formal repository already exists, and
        # the existing repository is verified rather than rewritten.
        stale_existing = root / (custody.TEMP_REPO_PREFIX + "stale-second")
        stale_existing.mkdir()
        before = (repo / "config").read_bytes()
        assert custody.init_project_repo("project-a", root) == repo
        assert not stale_existing.exists()
        assert (repo / "config").read_bytes() == before

    def test_interrupted_initialization_leaves_no_formal_or_temp_repo(
            self, enabled_env, monkeypatch):
        root = enabled_env / "custody-root"
        real_build = custody._build_project_repo
        seen = []

        def crashing_build(temp_repo, final_repo):
            real_build(temp_repo, final_repo)
            seen.append(temp_repo)
            raise RuntimeError("simulated crash after full build")

        monkeypatch.setattr(custody, "_build_project_repo", crashing_build)
        with pytest.raises(RuntimeError, match="simulated crash"):
            custody.init_project_repo("project-a", root)
        assert len(seen) == 1 and not seen[0].exists()
        formal = custody.project_repo_path("project-a", root)
        assert not formal.exists()
        assert not [p for p in root.iterdir()
                    if p.name.startswith(custody.TEMP_REPO_PREFIX)]
        # A crash in the middle of a previous build is not fatal: the next call
        # cleans any stale temp directory and initializes the formal repo.
        stale = root / (custody.TEMP_REPO_PREFIX + "left-by-crash")
        stale.mkdir()
        (stale / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        monkeypatch.setattr(custody, "_build_project_repo", real_build)
        repo = custody.init_project_repo("project-a", root)
        assert repo == formal and not stale.exists()
        assert _git(repo, "rev-parse", "--is-bare-repository").stdout.strip() == "true"

    def test_corrupt_existing_formal_repo_is_refused_never_rebuilt(self, enabled_env):
        root = enabled_env / "custody-root"
        repo = custody.init_project_repo("project-a", root)
        _git(repo, "config", "--local", "gc.auto", "5")
        with pytest.raises(StateConflict, match="gc.auto is not exact"):
            custody.init_project_repo("project-a", root)
        # Refused, not silently rewritten, and no temp directory left behind.
        assert _git(repo, "config", "--local", "--get", "gc.auto").stdout.strip() == "5"
        assert not [p for p in root.iterdir()
                    if p.name.startswith(custody.TEMP_REPO_PREFIX)]
        # A repository left half-initialized by an older mid-init crash (formal
        # directory exists, configuration absent) is refused too, never rebuilt.
        other = custody.project_repo_path("project-b", root)
        _git(enabled_env, "init", "--bare", "--quiet", str(other))
        with pytest.raises(StateConflict):
            custody.init_project_repo("project-b", root)
        missing = _git(other, "config", "--local", "--no-includes", "--get", "gc.auto",
                       check=False)
        assert missing.returncode == 1
        assert not [p for p in root.iterdir()
                    if p.name.startswith(custody.TEMP_REPO_PREFIX)]

    def test_verified_project_repo_is_the_documented_write_hook(self, enabled_env):
        root = enabled_env / "custody-root"
        repo = custody.init_project_repo("project-a", root)
        assert custody.verified_project_repo("project-a", root) == repo
        with pytest.raises(StateConflict):
            custody.verified_project_repo("missing-project", root)
        _git(repo, "config", "--local", "gc.auto", "9")
        with pytest.raises(StateConflict, match="gc.auto is not exact"):
            custody.verified_project_repo("project-a", root)


# ------------------------------------------------- closure digest (c4/c5)
class TestClosureManifestAndTypedRef:
    def test_manifest_prefix_exact_sorted_lines_and_digest(self):
        oid_a, oid_b, oid_c = "a" * 40, "b" * 40, "c" * 40
        manifest = custody.closure_manifest([
            (oid_c, "commit", 345),
            (oid_a, "blob", 12),
            (oid_b, "tree", 7),
        ])
        expected = (
            b"aitelier-closure-v1\n"
            + f"{oid_a} blob 12\n".encode("ascii")
            + f"{oid_b} tree 7\n".encode("ascii")
            + f"{oid_c} commit 345\n".encode("ascii")
        )
        assert manifest == expected
        assert hashlib.sha256(expected).hexdigest() == hashlib.sha256(manifest).hexdigest()
        for bad in (
            [(oid_a, "blob", 1), (oid_a, "blob", 1)],  # duplicate oid
            [(oid_a, "tag", 1)],
            [(oid_a, "blob", -1)],
            [(oid_a, "blob", True)],
            [("A" * 40, "blob", 1)],
            [("a" * 39, "blob", 1)],
            [("a" * 40, "blob")],
        ):
            with pytest.raises(StateConflict):
                custody.closure_manifest(bad)

    def test_typed_closure_ref_round_trip_and_malformed_refusal(self):
        digest = "0123456789abcdef" * 4
        expected = "state-git:closure:sha256:" + digest
        assert custody.closure_ref(digest) == expected
        assert custody.parse_closure_ref(expected) == digest
        with pytest.raises(StateConflict):
            custody.closure_ref(digest.upper())
        with pytest.raises(StateConflict):
            custody.closure_ref(digest[:-1])
        malformed = [
            None, b"state-git:closure:sha256:" + digest.encode(), "",
            "state-git:", "state-git:closure:", "state-git:closure:sha256:",
            "state-git:closure:sha256:" + digest.upper(),
            "state-git:closure:sha256:" + digest[:-1],
            "state-git:closure:sha256:" + digest + "0",
            "state-git:closure:sha256:" + digest + "\n",
            "state-git:other:sha256:" + digest,
            "state-db:git-bundle:sha256:" + digest,
            "refs/aitelier/custody/" + COMMIT_1,
            " state-git:closure:sha256:" + digest,
        ]
        for value in malformed:
            with pytest.raises(StateConflict) as raised:
                custody.parse_closure_ref(value)
            if isinstance(value, str) and len(value) > 10:
                assert value not in str(raised.value)


class TestClosureDigestRealRepository:
    def test_fixture_digest_matches_independent_expected_value(self, fixture_repo):
        repo, first, second = fixture_repo
        expected_manifest, expected_digest, oids = _expected_closure(repo, second)
        assert expected_manifest.startswith(b"aitelier-closure-v1\n")
        assert first in oids and second in oids
        actual = custody.closure_digest(repo, second)
        assert actual == expected_digest
        # The module's manifest builder agrees line-for-line with the independent one.
        entries = []
        for oid in oids:
            entries.append((oid,
                            _git(repo, "cat-file", "-t", oid).stdout.strip(),
                            int(_git(repo, "cat-file", "-s", oid).stdout.strip())))
        assert custody.closure_manifest(entries) == expected_manifest
        # A dangling object not reachable from the commit changes nothing.
        _git(repo, "hash-object", "-w", "--stdin", input="dangling bytes\n")
        assert custody.closure_digest(repo, second) == expected_digest
        # Each commit has its own closure digest.
        assert custody.closure_digest(repo, first) != expected_digest
        assert custody.closure_digest(repo, first) == _expected_closure(repo, first)[1]

    def test_digest_is_independent_of_repack_gc_and_bare_copy(
            self, fixture_repo, tmp_path):
        repo, first, second = fixture_repo
        before = custody.closure_digest(repo, second)
        assert before == _expected_closure(repo, second)[1]
        _git(repo, "repack", "-a", "-d", "-q")
        assert custody.closure_digest(repo, second) == before
        _git(repo, "gc", "--prune=now", "--quiet")
        assert custody.closure_digest(repo, second) == before
        assert custody.closure_digest(repo, first) == _expected_closure(repo, first)[1]
        bare = tmp_path / "bare-copy.git"
        _git(tmp_path, "clone", "--bare", "--quiet", str(repo), str(bare))
        assert custody.closure_digest(bare, second) == before
        assert custody.closure_digest(bare, first) == _expected_closure(bare, first)[1]

    def test_submodule_gitlink_is_not_fetched_as_an_object(self, fixture_repo):
        repo, _, _ = fixture_repo
        fake_submodule = "f" * 40
        _git(repo, "update-index", "--add", "--cacheinfo",
             f"160000,{fake_submodule},submodule")
        _git(repo, "commit", "-q", "-m", "add gitlink", env_extra=_commit_env())
        commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
        listed = _git(repo, "rev-list", "--objects", commit).stdout
        assert fake_submodule not in listed
        expected_manifest, expected_digest, oids = _expected_closure(repo, commit)
        assert fake_submodule not in oids
        assert custody.closure_digest(repo, commit) == expected_digest

    def test_closure_digest_refuses_missing_or_non_commit(self, fixture_repo):
        repo, _, second = fixture_repo
        with pytest.raises(StateConflict):
            custody.closure_digest(repo, "0" * 40)
        with pytest.raises(StateConflict):
            custody.closure_digest(repo, "A" * 40)
        tree = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
        with pytest.raises(StateConflict):
            custody.closure_digest(repo, tree)
        with pytest.raises(StateConflict):
            custody.closure_digest(repo / "missing-repo", second)

    def test_replace_refs_do_not_change_the_digest_and_are_refused(
            self, fixture_repo, enabled_env):
        repo, first, second = fixture_repo
        before = custody.closure_digest(repo, first)
        assert before == _expected_closure(repo, first)[1]
        tree_one = _git(repo, "rev-parse", first + "^{tree}").stdout.strip()
        tree_two = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
        _git(repo, "update-ref", "refs/replace/" + tree_one, tree_two)
        _git(repo, "pack-refs", "--all")
        replace_dir = repo / ".git" / "refs" / "replace"
        if replace_dir.is_dir() and not any(replace_dir.iterdir()):
            replace_dir.rmdir()
        # Ordinary Git follows the packed replace ref, so its listing differs...
        assert _expected_closure(repo, first)[1] != before
        # ...while the custody closure (closed_env: GIT_NO_REPLACE_OBJECTS=1)
        # ignores it and computes the same canonical digest.
        assert custody.closure_digest(repo, first) == before

        # A custody repository carrying a replace ref (loose or packed) is
        # refused by verification rather than silently accepted.
        custody_repo = custody.init_project_repo("project-replace", enabled_env / "custody-root")
        blob = _git(custody_repo, "hash-object", "-w", "--stdin",
                    input="replace target\n").stdout.strip()
        replace_ref = "refs/replace/" + "1" * 40
        _git(custody_repo, "update-ref", replace_ref, blob)
        with pytest.raises(StateConflict, match="replace refs"):
            custody._verify_project_repo(custody_repo)
        _git(custody_repo, "pack-refs", "--all")
        loose = custody_repo / "refs" / "replace"
        if loose.is_dir() and not any(loose.iterdir()):
            loose.rmdir()
        assert not loose.exists()
        assert replace_ref in _git(custody_repo, "show-ref").stdout
        with pytest.raises(StateConflict, match="replace refs"):
            custody._verify_project_repo(custody_repo)

    def test_git_operations_use_the_closed_environment_without_backend_env(
            self, fixture_repo, enabled_env, monkeypatch):
        repo, _, second = fixture_repo
        monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
        monkeypatch.setenv("AITELIER_GITHUB_TOKEN_FILE",
                           "/run/aitelier-secrets/GITHUB_TOKEN")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak-to-git")
        seen = []
        real = closed_git.closed_env

        def spy(*args, **kwargs):
            env = real(*args, **kwargs)
            seen.append(dict(env))
            return env

        monkeypatch.setattr(closed_git, "closed_env", spy)
        assert custody.closure_digest(repo, second) == _expected_closure(repo, second)[1]
        custody.init_project_repo("project-closed-env", enabled_env / "custody-root")
        assert seen, "custody Git commands must build the closed environment"
        for env in seen:
            assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
            assert env["GIT_NO_LAZY_FETCH"] == "1"
            assert env["GIT_ALLOW_PROTOCOL"] == ""
            assert "GIT_DIR" not in env
            assert "AWS_SECRET_ACCESS_KEY" not in env
            assert not any(name.startswith("AITELIER_") for name in env)
        assert not hasattr(custody, "_git_env")

    def test_noisy_stderr_does_not_deadlock_the_closure_pipeline(
            self, fixture_repo, tmp_path, monkeypatch):
        repo, _, second = fixture_repo
        expected = _expected_closure(repo, second)[1]
        real_git = custody._GIT
        wrapper = tmp_path / "noisy-git.sh"
        wrapper.write_text(
            "#!/bin/sh\n"
            "i=0\n"
            "while [ $i -lt 1200 ]; do\n"
            "  echo 'custody-stderr-noise-" + "x" * 80 + "' >&2\n"
            "  i=$((i+1))\n"
            "done\n"
            f"exec {real_git} \"$@\"\n", encoding="utf-8")
        os.chmod(wrapper, 0o755)
        monkeypatch.setattr(custody, "_GIT", str(wrapper))
        monkeypatch.setattr(custody, "_GIT_TIMEOUT_SEC", 20)
        assert custody.closure_digest(repo, second) == expected
