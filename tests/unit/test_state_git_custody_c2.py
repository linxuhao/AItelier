"""Candidate 2: quarantine intake, verification, promotion and crash recovery.

Covers the frozen acceptance contract q1-q5 of the platform Git custody
store (design sections 3.1-3.2) plus candidate-1 review follow-ups:
crash-safe init fsync, insert-once BEFORE INSERT triggers that close the
SQLite INSERT OR REPLACE trigger-bypass, and verified_project_repo() before
every project-repository write path.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import threading
import time

import pytest

from core import closed_git, state_bundle_limits, state_git_custody as custody
from core import state_git_custody_intake as intake
from core.state_graph import StateConflict
from core.state_database import StateDatabase
from core.state_service import StateService

COMMIT_A = "1" * 40
COMMIT_B = "2" * 40
TREE_A = "3" * 40
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
NOW = "2026-12-17T00:00:00+00:00"


# ------------------------------------------------------------------ helpers
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-c2-home",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    if extra:
        env.update(extra)
    return env


def _commit_env():
    return {
        "GIT_AUTHOR_NAME": "Custody Test",
        "GIT_AUTHOR_EMAIL": "custody-test@example.invalid",
        "GIT_COMMITTER_NAME": "Custody Test",
        "GIT_COMMITTER_EMAIL": "custody-test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }


def _git(repo, *args, input=None, check=True, env_extra=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, text=True,
        env=_git_env(env_extra), check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr[-500:]}")
    return result


def _commit_work(repo, filename, data, message):
    path = Path(repo) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env_extra=_commit_env())
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _new_source(tmp_path, name="src"):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Test")
    _git(repo, "config", "user.email", "custody-test@example.invalid")
    first = _commit_work(repo, "a.txt", "base\n", "base")
    second = _commit_work(repo, "b.txt", "second\n", "second")
    return repo, first, second


def _bundle(repo, path, *revs):
    path = Path(path)
    # `git bundle create` advertises refs; a bare 40-hex rev is not a ref name,
    # so give positive commit arguments a temporary ref for bundle creation.
    temp_refs = []
    args = []
    for rev in revs:
        if isinstance(rev, str) and len(rev) == 40 and all(c in "0123456789abcdef" for c in rev):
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
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw)}


def _descriptor(bundle, base=None):
    desc = {"path": bundle["path"], "sha256": bundle["sha256"]}
    if base is not None:
        desc["base_commit"] = base
    return desc


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def enabled_env(tmp_path, monkeypatch):
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "aitelier-home"))
    return tmp_path


@pytest.fixture
def service(enabled_env):
    svc = StateService(
        StateDatabase(str(enabled_env / "state.sqlite")),
        actor="test", project_read_trusted=True)
    svc.create_project("project-a", "Project A")
    svc.create_project("project-b", "Project B")
    return svc


def _project_rows(service):
    with service.store.transaction() as conn:
        return {
            "intake": [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody_intake ORDER BY intake_id")],
            "pins": [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody_pins ORDER BY pin_id")],
        }


def _deliver(service, project_id, commit, bundle, *, base=None, **kwargs):
    return intake.deliver_intake(
        service.store, project_id=project_id, commit_sha=commit,
        descriptor=_descriptor(bundle, base), **kwargs)


def _quarantine_child_dirs(tmp_path):
    qroot = tmp_path / "aitelier-home" / "state-git-custody" / "quarantine"
    if not qroot.exists():
        return []
    return sorted(p for p in qroot.iterdir())


def _seed_present_row(service, project_id="project-a", commit=None, tree=None):
    commit = commit or COMMIT_A
    tree = tree or TREE_A
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
            (project_id, commit, tree, DIGEST_A, DIGEST_A,
             custody.custody_ref(commit), NOW))


# ------------------------------------------------------ reviewer follow-ups
class TestCandidateOneReviewFollowups:
    def test_insert_once_triggers_close_replace_bypass(self, service):
        with sqlite3.connect(service.db.db_path) as raw:
            raw.row_factory = sqlite3.Row
            triggers = {r[0] for r in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            assert {"state_git_projects_insert_once",
                    "state_git_custody_insert_once"} <= triggers
            raw.execute(
                "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
                ("project-a", "p-" + "a" * 64, NOW))
            raw.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
                "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
                "VALUES('project-a',?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
                (COMMIT_A, TREE_A, DIGEST_A, DIGEST_A, custody.custody_ref(COMMIT_A), NOW))
            raw.commit()
            # INSERT OR REPLACE with a different immutable field must fail
            # before SQLite can delete the existing row (DELETE triggers are
            # not fired by REPLACE).
            variants = [
                ("tree_sha", "9" * 40, "custody rows are insert-once"),
                ("closure_sha256", DIGEST_B, "custody rows are insert-once"),
                ("bundle_sha256", DIGEST_B, "custody rows are insert-once"),
                ("intake_kind", "repair", "custody rows are insert-once"),
                ("ref_name", custody.custody_ref(COMMIT_B), "custody rows are insert-once"),
                ("created_at", "2026-12-18T00:00:00+00:00", "custody rows are insert-once"),
            ]
            for column, value, pattern in variants:
                row = {
                    "project_id": "project-a", "commit_sha": COMMIT_A,
                    "tree_sha": TREE_A, "bundle_sha256": DIGEST_A,
                    "closure_sha256": DIGEST_A, "intake_kind": "bootstrap",
                    "base_commit_sha": None, "ref_name": custody.custody_ref(COMMIT_A),
                    "state": "present", "created_at": NOW, "released_at": None,
                }
                row[column] = value
                with pytest.raises(sqlite3.IntegrityError, match=pattern):
                    raw.execute(
                        "INSERT OR REPLACE INTO state_git_custody(project_id,commit_sha,"
                        "tree_sha,bundle_sha256,closure_sha256,intake_kind,base_commit_sha,"
                        "ref_name,state,created_at,released_at) "
                        "VALUES(:project_id,:commit_sha,:tree_sha,:bundle_sha256,"
                        ":closure_sha256,:intake_kind,:base_commit_sha,:ref_name,:state,"
                        ":created_at,:released_at)", row)
                raw.rollback()
                # Re-seed original after rollback.
                raw.execute(
                    "INSERT OR IGNORE INTO state_git_custody(project_id,commit_sha,tree_sha,"
                    "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,state,"
                    "created_at,released_at) VALUES('project-a',?,?,?,?,'bootstrap',NULL,?,"
                    "'present',?,NULL)",
                    (COMMIT_A, TREE_A, DIGEST_A, DIGEST_A,
                     custody.custody_ref(COMMIT_A), NOW))
                raw.commit()
            original = tuple(raw.execute(
                "SELECT tree_sha,bundle_sha256,closure_sha256,intake_kind,ref_name,created_at "
                "FROM state_git_custody WHERE project_id='project-a' AND commit_sha=?",
                (COMMIT_A,)).fetchone())
            assert original == (TREE_A, DIGEST_A, DIGEST_A, "bootstrap",
                                custody.custody_ref(COMMIT_A), NOW)
            # state_git_projects: replacing with different content or stealing
            # the unique repo_key of another project is refused; original stays.
            with pytest.raises(sqlite3.IntegrityError, match="project custody mappings are insert-once"):
                raw.execute(
                    "INSERT OR REPLACE INTO state_git_projects(project_id,repo_key,created_at) "
                    "VALUES('project-a',?,?)", ("p-" + "b" * 64, NOW))
            with pytest.raises(sqlite3.IntegrityError, match="project custody mappings are insert-once"):
                raw.execute(
                    "INSERT OR REPLACE INTO state_git_projects(project_id,repo_key,created_at) "
                    "VALUES('project-b',?,?)", ("p-" + "a" * 64, NOW))
            assert [tuple(r) for r in raw.execute(
                "SELECT project_id,repo_key FROM state_git_projects").fetchall()] == [
                    ("project-a", "p-" + "a" * 64)]
            # Plain duplicate INSERT still raises the primary-key constraint
            # (candidate 1 behavior) rather than being swallowed.
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(
                    "INSERT INTO state_git_projects(project_id,repo_key,created_at) VALUES(?,?,?)",
                    ("project-a", "p-" + "a" * 64, NOW))

    def test_init_project_repo_fsyncs_tree_before_rename_and_root_after(
            self, enabled_env, monkeypatch):
        events = []
        real_rename = os.rename
        real_fsync = os.fsync

        def spy_rename(src, dst):
            events.append(("rename", str(src), str(dst)))
            return real_rename(src, dst)

        def spy_fsync(fd):
            try:
                path = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                path = ""
            events.append(("fsync", path))
            return real_fsync(fd)

        monkeypatch.setattr(os, "rename", spy_rename)
        monkeypatch.setattr(os, "fsync", spy_fsync)
        root = custody.ensure_custody_root()
        repo = custody.init_project_repo("project-a", root)
        rename_index = next(i for i, e in enumerate(events) if e[0] == "rename")
        assert events[rename_index][2] == str(repo)
        before = [e[1] for e in events[:rename_index] if e[0] == "fsync"]
        after = [e[1] for e in events[rename_index + 1:] if e[0] == "fsync"]
        temp_dir = Path(events[rename_index][1])
        # The temporary repository's config, HEAD, root and objects directory
        # are durable before it is renamed into the formal path.
        assert str(temp_dir / "config") in before
        assert str(temp_dir / "HEAD") in before
        assert str(temp_dir) in before
        assert str(temp_dir / "objects") in before
        assert str(root) in after


# ------------------------------------------------------------- q1 admission
class TestAdmission:
    def test_flag_default_off_refuses_without_touching_filesystem(
            self, tmp_path, monkeypatch):
        monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
        monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home-off"))
        svc = StateService(StateDatabase(str(tmp_path / "off.sqlite")),
                           actor="test", project_read_trusted=True)
        svc.create_project("project-a", "Project A")
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "b.bundle", first)
        desc = _descriptor(bundle)
        with pytest.raises(StateConflict, match="disabled"):
            intake.admit_intake(svc.store, project_id="project-a",
                                commit_sha=first, descriptor=desc)
        assert not (tmp_path / "home-off" / "state-git-custody").exists()
        assert _project_rows(svc) == {"intake": [], "pins": []}
        with pytest.raises(StateConflict, match="disabled"):
            intake.sweep_intakes(svc.store)
        assert not (tmp_path / "home-off" / "state-git-custody").exists()
        with pytest.raises(StateConflict, match="disabled"):
            intake.recover_intake(svc.store, "intake-dead")
        assert not (tmp_path / "home-off" / "state-git-custody").exists()

    def test_descriptor_validation_refuses_bad_shapes_links_and_nonregular(
            self, service, tmp_path):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "b.bundle", first)
        bad_descriptors = [
            None, [], "x",
            {"path": bundle["path"]},
            {"path": bundle["path"], "sha256": bundle["sha256"], "extra": 1},
            {"path": "relative.bundle", "sha256": bundle["sha256"]},
            {"path": bundle["path"], "sha256": "A" * 64},
            {"path": bundle["path"], "sha256": "a" * 63},
        ]
        for desc in bad_descriptors:
            with pytest.raises(StateConflict):
                intake.admit_intake(service.store, project_id="project-a",
                                    commit_sha=first, descriptor=desc)
        # Symlink source is refused (regular no-follow file only).
        link = tmp_path / "link.bundle"
        link.symlink_to(bundle["path"])
        with pytest.raises(StateConflict, match="symlink"):
            intake.admit_intake(service.store, project_id="project-a", commit_sha=first,
                                descriptor={"path": str(link), "sha256": bundle["sha256"]})
        # Directory is refused.
        directory = tmp_path / "dir.bundle"
        directory.mkdir()
        with pytest.raises(StateConflict, match="regular file"):
            intake.admit_intake(service.store, project_id="project-a", commit_sha=first,
                                descriptor={"path": str(directory), "sha256": bundle["sha256"]})
        # Missing file refused.
        with pytest.raises(StateConflict, match="unavailable"):
            intake.admit_intake(service.store, project_id="project-a", commit_sha=first,
                                descriptor={"path": str(tmp_path / "missing.bundle"),
                                            "sha256": bundle["sha256"]})
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []

    def test_overcap_refused_before_git_with_split_and_c3_remedy(
            self, service, tmp_path, monkeypatch):
        assert intake.MAX_BUNDLE_BYTES == state_bundle_limits.MAX_BUNDLE_BYTES
        repo, first, second = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "big.bundle", second)
        caller_calls = []

        def no_git(*args, **kwargs):
            caller_calls.append(args)
            raise AssertionError("Git must not run for an over-cap refusal")

        monkeypatch.setattr(closed_git, "run", no_git)
        monkeypatch.setattr(custody, "_raw_git", no_git)
        monkeypatch.setattr(intake, "MAX_BUNDLE_BYTES", max(1, bundle["size"] - 1))
        # No present base: refusal names cap, absence of base, bootstrap remedy.
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(service.store, project_id="project-a", commit_sha=second,
                                descriptor=_descriptor(bundle))
        message = str(raised.value)
        assert "MAX_BUNDLE_BYTES" in message
        assert "no present base" in message
        assert "ancestor" in message
        assert "bootstrap" in message
        assert "delivered in sequence" in message
        assert "MiB" not in message or "bytes" in message
        assert caller_calls == []
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        # With a present base (full descriptor): split-commit remedy.
        _seed_present_row(service, commit=COMMIT_A)
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(service.store, project_id="project-a", commit_sha=second,
                                descriptor=_descriptor(bundle))
        split_message = str(raised.value)
        assert "split the change into several commits delivered in sequence" in split_message
        assert "MAX_BUNDLE_BYTES" in split_message
        assert caller_calls == []
        # Delta descriptor over the shared cap with a valid base: same split remedy.
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(bundle, base=COMMIT_A))
        assert "split the change into several commits delivered in sequence" in str(raised.value)
        assert caller_calls == []
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        # At exactly the cap the descriptor/size gate admits (file <= cap).
        monkeypatch.setattr(intake, "MAX_BUNDLE_BYTES", bundle["size"])
        held = intake.admit_intake(service.store, project_id="project-a", commit_sha=second,
                                   descriptor=_descriptor(bundle))
        try:
            assert intake.intake_is_live(held.intake_id)
        finally:
            intake._fail_intake_after_admission(held)

    def test_base_resolution_is_one_uniform_refusal_with_no_side_effects(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        # Seed one foreign project base and one released same-project base.
        _seed_present_row(service, project_id="project-b", commit=COMMIT_B)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
                "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,"
                "released_at) VALUES('project-a',?,?,?,?,'bootstrap',NULL,?, 'released',?,?)",
                (COMMIT_A, TREE_A, DIGEST_A, DIGEST_A, custody.custody_ref(COMMIT_A),
                 NOW, NOW))
        malformed_values = ["not-a-sha", "A" * 40, "1" * 39, "", None, 17, ["x"], {"a": 1}]
        base_values = [
            "0" * 40,             # unknown
            COMMIT_B,             # foreign project's present commit
            COMMIT_A,             # released same-project commit
            *malformed_values,    # malformed values
        ]
        messages = set()
        git_calls = []

        def no_git(*args, **kwargs):
            git_calls.append(args)
            raise AssertionError("base refusal must not run Git")

        monkeypatch.setattr(closed_git, "run", no_git)
        monkeypatch.setattr(custody, "_raw_git", no_git)
        for base_value in base_values:
            desc = {"path": bundle["path"], "sha256": bundle["sha256"],
                    "base_commit": base_value}
            with pytest.raises(StateConflict) as raised:
                intake.admit_intake(service.store, project_id="project-a",
                                    commit_sha=second, descriptor=desc)
            messages.add(str(raised.value))
            assert _project_rows(service) == {"intake": [], "pins": []}
            assert _quarantine_child_dirs(tmp_path) == []
            assert not (tmp_path / "aitelier-home" / "state-git-custody").exists()
        assert messages == {intake.BASE_REFUSAL_MESSAGE}
        assert git_calls == []

    def test_released_redelivery_refuses_commit_released_before_git_or_file(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        tree = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
        bundle = _bundle(repo, tmp_path / "rel.bundle", second)
        # Case 1: released custody row.
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
                "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,"
                "released_at) VALUES('project-a',?,?,?,?,'bootstrap',NULL,?, 'released',?,?)",
                (second, tree, DIGEST_A, DIGEST_A, custody.custody_ref(second),
                 NOW, NOW))
        # Case 2: old release ledger row (by commit).
        # Case 3: new custody release ledger row (by commit).
        cases = [service.store]
        git_calls = []

        def no_git(*args, **kwargs):
            git_calls.append(args)
            raise AssertionError("released re-delivery must not run Git")

        monkeypatch.setattr(closed_git, "run", no_git)
        monkeypatch.setattr(custody, "_raw_git", no_git)
        # Nonexistent source path proves refusal happens before any file read.
        desc_missing = {"path": str(tmp_path / "never-read.bundle"),
                        "sha256": bundle["sha256"]}
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(service.store, project_id="project-a",
                                commit_sha=second, descriptor=desc_missing)
        assert intake.RELEASED_TOKEN in str(raised.value)
        assert "released" in str(raised.value).lower()
        assert git_calls == []
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []

        # Old and new ledgers both refuse released re-delivery for another commit.
        other = _commit_work(repo, "other.txt", "other\n", "other")
        other_tree = _git(repo, "rev-parse", other + "^{tree}").stdout.strip()
        old_bundle = _bundle(repo, tmp_path / "other.bundle", other)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_bundle_releases(bundle_sha256,commit_sha,codec,"
                "base_sha256,raw_size,payload_bytes,released_at,actor,rule,rows_before,"
                "payload_before,rows_after,payload_after) "
                "VALUES(?,?,'raw',NULL,1,1,?,'tester','no-live-consumer@2',1,1,0,0)",
                ("c" * 64, other, NOW))
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(service.store, project_id="project-a", commit_sha=other,
                                descriptor=_descriptor(old_bundle))
        assert intake.RELEASED_TOKEN in str(raised.value)
        assert _project_rows(service) == {"intake": [], "pins": []}

        third = _commit_work(repo, "third.txt", "third\n", "third")
        third_tree = _git(repo, "rev-parse", third + "^{tree}").stdout.strip()
        third_bundle = _bundle(repo, tmp_path / "third.bundle", third)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
                "released_at,actor,rule) VALUES(?,?,?,?,?,'no-live-consumer@3/retention=30d')",
                ("d" * 64, third, third_tree, NOW, "tester"))
        with pytest.raises(StateConflict) as raised:
            intake.admit_intake(service.store, project_id="project-a", commit_sha=third,
                                descriptor=_descriptor(third_bundle))
        assert intake.RELEASED_TOKEN in str(raised.value)
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_admission_creates_private_quarantine_lock_and_fetching_row(
            self, service, tmp_path):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "one.bundle", first)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=first,
            descriptor=_descriptor(bundle))
        try:
            qdir = held.quarantine_path
            assert qdir == (tmp_path / "aitelier-home" / "state-git-custody" /
                            "quarantine" / held.intake_id)
            assert stat.S_IMODE(os.lstat(qdir).st_mode) == 0o700
            lock_path = qdir / "intake.lock"
            assert stat.S_IMODE(os.lstat(lock_path).st_mode) == 0o600
            # The exclusive flock is held by the live intake.
            assert intake.intake_is_live(held.intake_id)
            assert intake.intake_is_live(held.intake_id, root=None)
            with pytest.raises(OSError):
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            # The source was copied once into the quarantine file and hashed.
            copy_path = qdir / "input.bundle"
            assert copy_path.is_file()
            assert _sha256(copy_path) == bundle["sha256"]
            assert held.source_size == bundle["size"]
            rows = _project_rows(service)
            assert len(rows["intake"]) == 1
            row = rows["intake"][0]
            assert row["intake_id"] == held.intake_id
            assert row["project_id"] == "project-a"
            assert row["commit_sha"] == first
            assert row["base_commit_sha"] is None
            assert row["kind"] == "bootstrap"
            assert row["state"] == "fetching"
            assert row["quarantine_path"] == str(qdir)
            assert rows["pins"] == []
        finally:
            intake._fail_intake_after_admission(held)
        assert not held.quarantine_path.exists()
        assert _project_rows(service)["intake"][0]["state"] == "abandoned"

    def test_delta_admission_inserts_pin_row_and_ref_under_exclusive_lock(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        try:
            rows = _project_rows(service)
            assert len(rows["intake"]) == 1
            assert rows["intake"][0]["kind"] == "delta"
            assert rows["intake"][0]["base_commit_sha"] == first
            assert len(rows["pins"]) == 1
            pin = rows["pins"][0]
            assert pin["pin_id"] == held.pin_id
            assert pin["base_commit_sha"] == first
            assert pin["intake_id"] == held.intake_id
            assert pin["ref_name"] == custody.pin_ref(held.pin_id, first)
            project_repo = custody.project_repo_path("project-a")
            assert custody.ref_value(project_repo, pin["ref_name"]) == first
            # The base custody ref is still present and untouched.
            assert custody.ref_value(project_repo, custody.custody_ref(first)) == first
        finally:
            intake._fail_intake_after_admission(held)
        rows = _project_rows(service)
        assert rows["pins"] == []
        project_repo = custody.project_repo_path("project-a")
        assert custody.ref_value(project_repo, custody.pin_ref(held.pin_id, first)) is None
        assert _project_rows(service)["intake"][-1]["state"] == "abandoned"

    def test_admission_rolls_back_rows_quarantine_and_pin_ref_on_failures(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        project_repo = custody.project_repo_path("project-a")
        refs_before = _git(project_repo, "show-ref").stdout

        # Failure 1: pin ref creation fails after the DB rows committed.
        real_pin = intake._ensure_pin_ref_locked

        def failing_pin(*args, **kwargs):
            raise StateConflict("simulated pin ref failure")

        monkeypatch.setattr(intake, "_ensure_pin_ref_locked", failing_pin)
        with pytest.raises(StateConflict, match="simulated pin ref failure"):
            intake.admit_intake(service.store, project_id="project-a",
                                commit_sha=second,
                                descriptor=_descriptor(delta_bundle, base=first))
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert _git(project_repo, "show-ref").stdout == refs_before
        monkeypatch.setattr(intake, "_ensure_pin_ref_locked", real_pin)

        # Failure 2: the admission write transaction rolls back after inserting.
        real_insert = intake._insert_admission_rows

        def failing_insert(store, **kwargs):
            with store.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
                    "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,'fetching',?,?,?)",
                    (kwargs["intake_id"], kwargs["project_id"], kwargs["commit_sha"],
                     kwargs["base_commit_sha"], kwargs["kind"],
                     str(kwargs["quarantine_path"]), NOW, NOW))
                raise RuntimeError("simulated DB failure inside transaction")

        monkeypatch.setattr(intake, "_insert_admission_rows", failing_insert)
        with pytest.raises(RuntimeError, match="simulated DB failure"):
            intake.admit_intake(service.store, project_id="project-a",
                                commit_sha=second,
                                descriptor=_descriptor(delta_bundle, base=first))
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert _git(project_repo, "show-ref").stdout == refs_before
        monkeypatch.setattr(intake, "_insert_admission_rows", real_insert)

    def test_stream_copy_is_bounded_hashes_and_refuses_mismatch(
            self, service, tmp_path, monkeypatch):
        repo, first, _ = _new_source(tmp_path)
        # Make a bundle larger than several small chunks.
        payload = b"".join(hashlib.sha512(str(i).encode()).digest() for i in range(160))
        _commit_work(repo, "blob.bin", payload, "blob")
        commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
        bundle = _bundle(repo, tmp_path / "blob.bundle", commit)
        requested = []
        real_read = intake._read_chunk

        def spy_read(fd, size):
            requested.append(size)
            return real_read(fd, size)

        monkeypatch.setattr(intake, "_read_chunk", spy_read)
        monkeypatch.setattr(intake, "COPY_CHUNK_BYTES", 128)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=commit,
            descriptor=_descriptor(bundle))
        try:
            assert requested and max(requested) <= 128
            assert len(requested) > 10
            assert (held.quarantine_path / "input.bundle").stat().st_size == bundle["size"]
        finally:
            intake._fail_intake_after_admission(held)
        # Descriptor digest mismatch is refused and leaves nothing behind.
        rows_before = _project_rows(service)
        bad = {"path": bundle["path"], "sha256": "0" * 64}
        with pytest.raises(StateConflict, match="digest mismatch"):
            intake.admit_intake(service.store, project_id="project-a",
                                commit_sha=commit, descriptor=bad)
        assert _project_rows(service) == rows_before
        assert _quarantine_child_dirs(tmp_path) == []

    def test_no_sqlite_write_lock_is_held_across_copy_or_git(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        active = {"write": 0, "overlaps": [], "writes": 0}
        real_tx = service.store.transaction

        @contextmanager
        def tracked_tx(*, write=False, notebook=None):
            if write:
                active["write"] += 1
                active["writes"] += 1
            try:
                with real_tx(write=write, notebook=notebook) as conn:
                    yield conn
            finally:
                if write:
                    active["write"] -= 1

        monkeypatch.setattr(service.store, "transaction", tracked_tx)
        real_copy = intake._stream_copy_source

        def tracked_copy(*args, **kwargs):
            if active["write"]:
                active["overlaps"].append("copy")
            return real_copy(*args, **kwargs)

        monkeypatch.setattr(intake, "_stream_copy_source", tracked_copy)
        real_pin = intake._ensure_pin_ref_locked

        def tracked_pin(*args, **kwargs):
            if active["write"]:
                active["overlaps"].append("pin")
            return real_pin(*args, **kwargs)

        monkeypatch.setattr(intake, "_ensure_pin_ref_locked", tracked_pin)
        _deliver(service, "project-a", first, base_bundle)
        _deliver(service, "project-a", second, delta_bundle, base=first)
        assert active["overlaps"] == []
        assert active["writes"] >= 4  # admission, pin, verify, promotion steps


# -------------------------------------------------------------- q2 verify
class TestQuarantineVerification:
    def test_stream_copy_survives_source_swap_after_admission(
            self, service, tmp_path):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "one.bundle", first)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=first,
            descriptor=_descriptor(bundle))
        # Swap and then remove the original source path after admission: the
        # quarantine copy was made and hashed at admission, so verification and
        # promotion never read the original path again.
        source = Path(bundle["path"])
        replacement = tmp_path / "replacement.bundle"
        replacement.write_bytes(b"not a bundle at all")
        os.replace(replacement, source)
        source.unlink()
        intake.verify_intake(held)
        result = intake.promote_intake(held)
        assert result["commit_sha"] == first
        project_repo = custody.project_repo_path("project-a")
        assert custody.ref_value(project_repo, custody.custody_ref(first)) == first

    def test_verify_header_rules_second_head_shallow_markers_and_prereqs(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")

        # Second head is refused before fetch.
        _git(repo, "branch", "second-branch", second)
        two_heads = _bundle(repo, tmp_path / "twoheads.bundle", first, "second-branch")
        with pytest.raises(StateConflict, match="exactly one head"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(two_heads))
        # Head not matching reported commit.
        wrong_head = _bundle(repo, tmp_path / "wronghead.bundle", first)
        with pytest.raises(StateConflict, match="head does not match"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(wrong_head))
        # Shallow marker (@) in the header is refused.
        valid = _bundle(repo, tmp_path / "valid.bundle", second)
        raw = Path(valid["path"]).read_bytes()
        blank = raw.find(b"\n\n")
        assert blank > 1
        header_lines = raw[:blank]
        pack_and_blank = raw[blank:]
        bad_shallow = tmp_path / "shallow.bundle"
        bad_shallow.write_bytes(
            header_lines + f"\n@{first} shallow".encode() + pack_and_blank)
        with pytest.raises(StateConflict, match="shallow"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor={"path": str(bad_shallow), "sha256": _sha256(bad_shallow)})
        # A line naming a graft/alternates marker is refused with the marker text.
        bad_marker = tmp_path / "marker.bundle"
        bad_marker.write_bytes(
            header_lines + b"\ngraft " + first.encode() + pack_and_blank)
        with pytest.raises(StateConflict, match="shallow/graft/alternates"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor={"path": str(bad_marker), "sha256": _sha256(bad_marker)})
        # Delta descriptor whose bundle has NO prerequisite lines is refused.
        full_bundle = _bundle(repo, tmp_path / "full-no-prereq.bundle", second)
        with pytest.raises(StateConflict, match="at least one prerequisite"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(full_bundle, base=first))
        # Bundle with no prerequisite lines and a full descriptor is a full bundle.
        result = _deliver(service, "project-a", second, full_bundle)
        assert result["commit_sha"] == second
        # Full descriptor carrying prerequisite lines is refused.
        thin = _bundle(repo, tmp_path / "thin.bundle", second, f"^{first}")
        with pytest.raises(StateConflict, match="cannot carry prerequisite"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(thin))
        assert _git(project_repo, "show-ref").stdout.count("refs/aitelier/custody/") == 2

    def test_prerequisite_ancestry_missing_and_extra_prereq_checks(
            self, service, tmp_path):
        # Three-commit source: base=third, ancestor=second, tip=fourth.
        repo, first, second = _new_source(tmp_path)
        third = _commit_work(repo, "c.txt", "third\n", "third")
        fourth = _commit_work(repo, "d.txt", "fourth\n", "fourth")
        base_bundle = _bundle(repo, tmp_path / "base.bundle", third)
        _deliver(service, "project-a", third, base_bundle)
        # Merge commit with two prerequisite lines both base/ancestors of base.
        _git(repo, "checkout", "-q", "-b", "feature", third)
        feat = _commit_work(repo, "feat.txt", "feature\n", "feature")
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "-q", "--no-ff", "feature", "-m", "merge", env_extra=_commit_env())
        merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
        # A merge commit with multiple prerequisite lines (both the declared
        # base and an ancestor of the base) is accepted.
        multi_base = _bundle(repo, tmp_path / "multi-base.bundle", merge, f"^{third}")
        raw_multi = Path(multi_base["path"]).read_bytes()
        blank_multi = raw_multi.find(b"\n\n")
        assert blank_multi > 1
        multi_path = tmp_path / "multi.bundle"
        multi_path.write_bytes(
            raw_multi[:blank_multi] + f"\n-{second} merge ancestor".encode()
            + raw_multi[blank_multi:])
        parsed_multi = intake.parse_bundle_header(multi_path)
        assert set(parsed_multi["prereqs"]) == {third, second}
        result = intake.deliver_intake(
            service.store, project_id="project-a", commit_sha=merge,
            descriptor={"path": str(multi_path), "sha256": _sha256(multi_path),
                        "base_commit": third})
        assert result["base_commit_sha"] == third
        assert result["commit_sha"] == merge
        # Extra prerequisite outside declared base ancestry is refused.
        other_root = tmp_path / "other-src"
        other_root.mkdir()
        _git(other_root, "init", "-q", "-b", "main")
        _git(other_root, "config", "user.name", "T")
        _git(other_root, "config", "user.email", "t@e")
        unrelated = _commit_work(other_root, "u.txt", "unrelated\n", "unrelated")
        # Branch from third with unrelated commit object's prereq line: craft
        # bundle with an extra prerequisite not in the project repository.
        raw_bundle = _bundle(repo, tmp_path / "raw.bundle", fourth, f"^{third}")
        raw = Path(raw_bundle["path"]).read_bytes()
        blank = raw.find(b"\n\n")
        assert blank > 1
        crafted = tmp_path / "extra-prereq.bundle"
        crafted.write_bytes(
            raw[:blank] + f"\n-{unrelated} unrelated".encode() + raw[blank:])
        with pytest.raises(StateConflict, match="prerequisite"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=fourth,
                descriptor={"path": str(crafted), "sha256": _sha256(crafted),
                            "base_commit": third})
        # A prerequisite commit object present in the project repo but not an
        # ancestor of the declared base is refused. (First is in project repo
        # because base bundle includes its history; declare base=third, add a
        # prerequisite from an unrelated branch that exists in repo.)
        # Create unrelated object in project repo by using merge commit's feat
        # branch is descendant of base, so use `first` ancestor (allowed) and
        # craft a prereq commit not ancestor: make an orphan commit object in
        # project repo via raw git fetch of unrelated source ref.
        _git(custody.project_repo_path("project-a"), "fetch", "-q", str(other_root),
             f"{unrelated}:refs/test/unrelated")
        crafted2 = tmp_path / "nonancestor.bundle"
        crafted2.write_bytes(
            raw[:blank] + f"\n-{unrelated} unrelated".encode() + raw[blank:])
        with pytest.raises(StateConflict, match="outside the declared base ancestry"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=fourth,
                descriptor={"path": str(crafted2), "sha256": _sha256(crafted2),
                            "base_commit": third})
        _git(custody.project_repo_path("project-a"), "update-ref", "-d",
             "refs/test/unrelated")

    def test_alternate_is_only_own_project_and_failure_leaves_project_untouched(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        before_refs = _git(project_repo, "show-ref").stdout
        before_objects = sorted(p.name for p in (project_repo / "objects").rglob("*"))
        # Seed another project repository with an object; project-a quarantine
        # must still point only at project-a's objects.
        other_repo, other_first, _ = _new_source(tmp_path, "other-src")
        other_bundle = _bundle(other_repo, tmp_path / "other.bundle", other_first)
        _deliver(service, "project-b", other_first, other_bundle)
        project_b_repo = custody.project_repo_path("project-b")
        assert project_b_repo != project_repo

        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        # Inspect quarantine repository alternate while verify has produced it.
        real_parse = intake.parse_bundle_header
        seen_alts = []

        def spy_parse(path):
            header = real_parse(path)
            # During verify the quarantine repo is built and fetched; spy after
            # fetch by wrapping _fetch_bundle_into_quarantine below instead.
            return header

        monkeypatch.setattr(intake, "parse_bundle_header", spy_parse)
        real_fetch = intake._fetch_bundle_into_quarantine

        def spy_fetch(qrepo, bundle_copy, commit):
            result = real_fetch(qrepo, bundle_copy, commit)
            alt_path = qrepo / "objects" / "info" / "alternates"
            seen_alts.append(alt_path.read_text(encoding="utf-8"))
            return result

        monkeypatch.setattr(intake, "_fetch_bundle_into_quarantine", spy_fetch)
        intake.verify_intake(held)
        assert seen_alts == [str(project_repo / "objects") + "\n"]
        assert str(project_b_repo) not in seen_alts[0]
        qrepo = held.quarantine_path / "repo.git"
        assert _git(qrepo, "config", "--local", "--get",
                    "transfer.fsckObjects").stdout.strip() == "true"
        assert _git(qrepo, "config", "--local", "--get",
                    "fetch.fsckObjects").stdout.strip() == "true"
        assert _git(qrepo, "config", "--local", "--get",
                    "pack.threads").stdout.strip() == "1"
        # Verify did not add custody refs or objects to the project repository.
        refs_now = _git(project_repo, "show-ref").stdout
        assert "refs/aitelier/custody/" + second not in refs_now
        # Verify cleanup removes quarantine and pin and leaves project untouched.
        intake._fail_intake_after_admission(held)
        assert _project_rows(service)["pins"] == []
        assert _quarantine_child_dirs(tmp_path) == []

    def test_verify_failure_marks_abandoned_and_leaves_project_repo_untouched(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        before_refs = _git(project_repo, "show-ref").stdout
        before_objects = sorted(
            str(p.relative_to(project_repo)) for p in (project_repo / "objects").rglob("*"))
        # Admit a delta intake (pin created), then fail verification via a bad
        # second-head header.
        _git(repo, "branch", "other-head", second)
        bad = _bundle(repo, tmp_path / "two.heabs.bundle", first, "other-head")
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(bad, base=first))
        with pytest.raises(StateConflict, match="exactly one head"):
            intake.verify_intake(held)
        rows = _project_rows(service)
        assert rows["pins"] == []
        abandoned = [r for r in rows["intake"] if r["intake_id"] == held.intake_id]
        assert len(abandoned) == 1 and abandoned[0]["state"] == "abandoned"
        assert not held.quarantine_path.exists()
        assert _git(project_repo, "show-ref").stdout == before_refs
        after_objects = sorted(
            str(p.relative_to(project_repo)) for p in (project_repo / "objects").rglob("*"))
        assert after_objects == before_objects

    def test_tree_mismatch_and_migrated_artifact_digest_rule(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        tree_first = _git(repo, "rev-parse", first + "^{tree}").stdout.strip()
        tree_second = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
        bundle = _bundle(repo, tmp_path / "second.bundle", second)
        # Seed a legacy/migrated artifact row with a historical bundle digest
        # that does NOT equal the new closure digest; no custody row exists.
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
                "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
                (second, tree_second, "e" * 64,
                 "state-db:git-bundle:sha256:" + "e" * 64, b"", NOW))
        # Wrong expected/verify tree conflicts with the artifact row.
        wrong_tree_desc = _descriptor(bundle)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=wrong_tree_desc)
        with pytest.raises(StateConflict, match="tree conflicts"):
            intake.verify_intake(held, expected_tree=tree_first)
        # New admission: closure compares only to state_git_custody, never to
        # legacy artifact bundle_sha256; artifact row stays untouched.
        result = intake.deliver_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=wrong_tree_desc, expected_tree=tree_second)
        assert result["closure_sha256"] != "e" * 64
        assert result["bundle_sha256"] == "e" * 64
        with service.store.transaction() as conn:
            artifact = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone())
            row = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone())
        assert artifact["bundle_sha256"] == "e" * 64
        assert artifact["retained_ref"] == "state-db:git-bundle:sha256:" + "e" * 64
        assert artifact["bundle_bytes"] == b""
        assert row["closure_sha256"] == result["closure_sha256"]
        assert row["bundle_sha256"] == "e" * 64
        assert row["intake_kind"] == "bootstrap"
        # Now a custody row exists: a conflicting closure digest refuses.
        third = _commit_work(repo, "c.txt", "third\n", "third")
        third_tree = _git(repo, "rev-parse", third + "^{tree}").stdout.strip()
        third_bundle = _bundle(repo, tmp_path / "third.bundle", third)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
                "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
                "VALUES('project-a',?,?,?,?,'bootstrap',NULL,?,'present',?,NULL)",
                (third, third_tree, "f" * 64, "f" * 64, custody.custody_ref(third), NOW))
        with pytest.raises(StateConflict, match="closure digest conflicts"):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=third,
                descriptor=_descriptor(third_bundle))

    def test_closure_missing_detects_incomplete_closure(self, tmp_path):
        import zlib
        bare = tmp_path / "incomplete.git"
        _git(tmp_path, "init", "-q", "--bare", "--template=", str(bare))
        fake_tree = "1" * 40
        raw = (f"tree {fake_tree}\nauthor A <a@b> 1 +0000\n"
               "committer A <a@b> 1 +0000\n\nincomplete\n").encode()
        body = b"commit " + str(len(raw)).encode() + b"\0" + raw
        oid = hashlib.sha1(body).hexdigest()
        obj = bare / "objects" / oid[:2]
        obj.mkdir(parents=True)
        (obj / oid[2:]).write_bytes(zlib.compress(body))
        with pytest.raises(StateConflict, match="missing object"):
            intake._closure_missing(bare, oid)

    def test_malformed_incoming_object_is_refused_by_quarantine_fetch(
            self, service, tmp_path):
        import zlib
        bad_repo = tmp_path / "bad-src.git"
        _git(tmp_path, "init", "-q", "--bare", "--template=", str(bad_repo))

        def write_object(objtype, data):
            raw = objtype.encode() + b" " + str(len(data)).encode() + b"\0" + data
            oid = hashlib.sha1(raw).hexdigest()
            parent = bad_repo / "objects" / oid[:2]
            parent.mkdir(parents=True, exist_ok=True)
            (parent / oid[2:]).write_bytes(zlib.compress(raw))
            return oid

        fake_blob = "1" * 40
        bad_tree = write_object("tree", b"100645 x\x00" + bytes.fromhex(fake_blob))
        bad_commit = write_object(
            "commit",
            f"tree {bad_tree}\nauthor A <a@b> 1 +0000\n"
            "committer A <a@b> 1 +0000\n\nbad\n".encode())
        pack = subprocess.run(
            ["git", "-C", str(bad_repo), "pack-objects", "--stdout"],
            input=(bad_commit + "\n").encode(), capture_output=True,
            env=_git_env())
        assert pack.returncode == 0, pack.stderr
        bundle_path = tmp_path / "malformed.bundle"
        bundle_path.write_bytes(
            f"# v2 git bundle\n{bad_commit} HEAD\n\n".encode() + pack.stdout)
        with pytest.raises(StateConflict):
            intake.deliver_intake(
                service.store, project_id="project-a", commit_sha=bad_commit,
                descriptor={"path": str(bundle_path),
                            "sha256": _sha256(bundle_path)})
        assert _quarantine_child_dirs(tmp_path) == []
        assert _project_rows(service)["pins"] == []
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (bad_commit,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (bad_commit,)).fetchone()[0] == 0

    def test_no_per_delivery_full_fsck_and_corrupt_unrelated_object(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Corrupt an unrelated loose object not reachable from the new commit.
        junk = b"not a valid git loose object" * 4
        oid = hashlib.sha1(b"blob 0\0" + junk).hexdigest()
        obj_dir = project_repo / "objects" / oid[:2]
        obj_dir.mkdir(parents=True, exist_ok=True)
        (obj_dir / oid[2:]).write_bytes(b"corrupt-unrelated-object")
        commands = []
        real_run = closed_git.run

        def spy_run(cwd, *args, **kwargs):
            commands.append(args)
            return real_run(cwd, *args, **kwargs)

        monkeypatch.setattr(closed_git, "run", spy_run)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        result = _deliver(service, "project-a", second, delta_bundle, base=first)
        assert result["commit_sha"] == second
        assert not any("fsck" in args for args in commands)
        # The full closure of the new commit is complete in the project repo.
        missing = [line for line in _git(
            project_repo, "rev-list", "--objects", "--missing=print", "--no-object-names",
            second).stdout.splitlines() if line.startswith("?")]
        assert missing == []


def _all_objects(repo):
    out = _git(repo, "cat-file", "--batch-all-objects",
               "--batch-check=%(objectname) %(objecttype)").stdout.splitlines()
    return [tuple(line.split()) for line in out if line.strip()]


def _stage_objects_into_project(repo, source_repo, commit):
    """Test setup: stage an object into the project repo without a custody row."""
    _git(repo, "fetch", "-q", str(source_repo),
         f"{commit}:refs/test-stage/{commit}")
    _git(repo, "update-ref", "-d", f"refs/test-stage/{commit}")


# ------------------------------------------------------------ q3 promotion
class TestPromotion:
    def test_bootstrap_promotion_writes_artifact_custody_and_project_rows(
            self, service, tmp_path):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "one.bundle", first)
        result = _deliver(service, "project-a", first, bundle)
        digest = result["closure_sha256"]
        assert result["bundle_sha256"] == digest
        assert result["retained_ref"] == "state-git:closure:sha256:" + digest
        assert result["ref_name"] == custody.custody_ref(first)
        assert result["kind"] == "bootstrap"
        assert result["artifact_created"] is True
        assert result["custody_created"] is True
        assert result["project_created"] is True
        assert result["missing_objects_packed"] == 3
        assert result["final_write_seconds"] < 10.0
        with service.store.transaction() as conn:
            artifact = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (first,)).fetchone())
            row = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (first,)).fetchone())
            project = dict(conn.execute(
                "SELECT * FROM state_git_projects WHERE project_id='project-a'").fetchone())
            assert conn.execute("SELECT count(*) FROM state_git_bundle_store"
                                ).fetchone()[0] == 0
        tree = _git(repo, "rev-parse", first + "^{tree}").stdout.strip()
        assert artifact["commit_sha"] == first
        assert artifact["tree_sha"] == tree
        assert artifact["bundle_sha256"] == digest
        assert artifact["retained_ref"] == custody.closure_ref(digest)
        assert artifact["bundle_bytes"] == b""
        assert row["project_id"] == "project-a"
        assert row["commit_sha"] == first
        assert row["tree_sha"] == tree
        assert row["bundle_sha256"] == digest
        assert row["closure_sha256"] == digest
        assert row["intake_kind"] == "bootstrap"
        assert row["base_commit_sha"] is None
        assert row["ref_name"] == custody.custody_ref(first)
        assert row["state"] == "present"
        assert row["released_at"] is None
        assert row["created_at"]
        assert project["repo_key"] == custody.repo_key("project-a")
        # Normal success cleanup removes quarantine, pin rows and intake row.
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        project_repo = custody.project_repo_path("project-a")
        assert custody.ref_value(project_repo, custody.custody_ref(first)) == first
        assert custody.closure_digest(project_repo, first) == digest
        missing = [line for line in _git(
            project_repo, "rev-list", "--objects", "--missing=print",
            "--no-object-names", first).stdout.splitlines() if line.startswith("?")]
        assert missing == []

    def test_full_and_delta_deliveries_store_shared_blob_once(
            self, service, tmp_path):
        from random import Random
        repo = tmp_path / "dedup-src"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "T")
        _git(repo, "config", "user.email", "t@e")
        big = Random(42).randbytes(1200 * 1024)
        base = _commit_work(repo, "big.bin", big, "big base")
        tip = _commit_work(repo, "small.txt", "one\n", "small one")
        base_bundle = _bundle(repo, tmp_path / "base.bundle", base)
        result_base = _deliver(service, "project-a", base, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        objects_after_base = _all_objects(project_repo)
        blob_oid = _git(repo, "rev-parse", base + ":big.bin").stdout.strip()
        assert sum(1 for oid, _t in objects_after_base if oid == blob_oid) == 1
        size_after_base = sum(p.stat().st_size for p in project_repo.rglob("*")
                              if p.is_file())
        # Full bundle of later commit still carries the shared blob.
        full_tip = _bundle(repo, tmp_path / "full-tip.bundle", tip)
        assert full_tip["size"] > len(big)
        result_tip = _deliver(service, "project-a", tip, full_tip)
        assert result_tip["missing_objects_packed"] < 10
        objects_after_tip = _all_objects(project_repo)
        ids = [oid for oid, _t in objects_after_tip]
        assert len(ids) == len(set(ids))
        assert sum(1 for oid, _t in objects_after_tip if oid == blob_oid) == 1
        size_after_tip = sum(p.stat().st_size for p in project_repo.rglob("*")
                             if p.is_file())
        # The shared 1.2 MiB blob is stored once: growth is only new objects.
        assert size_after_tip - size_after_base < 120 * 1024
        # Delta delivery against the tip adds only new objects too.
        tip2 = _commit_work(repo, "small.txt", "two\n", "small two")
        delta_tip2 = _bundle(repo, tmp_path / "delta-tip2.bundle", tip2, f"^{tip}")
        result_tip2 = _deliver(service, "project-a", tip2, delta_tip2, base=tip)
        assert result_tip2["kind"] == "delta"
        assert result_tip2["missing_objects_packed"] < 10
        objects_after_tip2 = _all_objects(project_repo)
        assert sum(1 for oid, _t in objects_after_tip2 if oid == blob_oid) == 1
        assert len(objects_after_tip2) > len(objects_after_tip)
        with service.store.transaction() as conn:
            assert conn.execute("SELECT count(*) FROM state_git_bundle_store"
                                ).fetchone()[0] == 0
            rows = [dict(r) for r in conn.execute(
                "SELECT commit_sha,intake_kind,base_commit_sha,state "
                "FROM state_git_custody ORDER BY created_at")]
            artifacts = [dict(r) for r in conn.execute(
                "SELECT commit_sha,bundle_bytes,retained_ref FROM state_git_artifacts")]
        assert len(rows) == 3 and all(r["state"] == "present" for r in rows)
        assert any(r["intake_kind"] == "delta" and r["base_commit_sha"] == tip
                   for r in rows)
        assert all(a["bundle_bytes"] == b"" for a in artifacts)
        assert all(a["retained_ref"].startswith("state-git:closure:sha256:")
                   for a in artifacts)
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []

    def test_promotion_rechecks_active_live_owned_and_released(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        objects_before = sorted(_all_objects(project_repo))
        refs_before = _git(project_repo, "show-ref").stdout

        # (a) intake row abandoned before promotion -> refuses before Git work.
        full_second = _bundle(repo, tmp_path / "full-second.bundle", second)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(full_second))
        intake.verify_intake(held)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "UPDATE state_git_custody_intake SET state='abandoned' "
                "WHERE intake_id=?", (held.intake_id,))
        with pytest.raises(StateConflict, match="no longer active"):
            intake.promote_intake(held)
        assert sorted(_all_objects(project_repo)) == objects_before
        assert _git(project_repo, "show-ref").stdout == refs_before
        held._release_lock_fd()
        held._closed = True

        # (b) quarantine lock not held by the caller -> refuses.
        third = _commit_work(repo, "c.txt", "third\n", "third")
        third_bundle = _bundle(repo, tmp_path / "third.bundle", third)
        held2 = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=third,
            descriptor=_descriptor(third_bundle))
        intake.verify_intake(held2)
        held2._release_lock_fd()
        with pytest.raises(StateConflict, match="not live|lock is not held"):
            intake.promote_intake(held2)
        held2._closed = True
        assert sorted(_all_objects(project_repo)) == objects_before
        assert _git(project_repo, "show-ref").stdout == refs_before
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE commit_sha=?",
                (third,)).fetchone()[0] == 0

        # (c) commit released after verification: commit_released before pack/ref.
        fourth = _commit_work(repo, "d.txt", "fourth\n", "fourth")
        fourth_tree = _git(repo, "rev-parse", fourth + "^{tree}").stdout.strip()
        fourth_bundle = _bundle(repo, tmp_path / "fourth.bundle", fourth)
        held3 = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=fourth,
            descriptor=_descriptor(fourth_bundle))
        intake.verify_intake(held3)
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,"
                "tree_sha,released_at,actor,rule) VALUES(?,?,?,?,?,'test')",
                ("b" * 64, fourth, fourth_tree, NOW, "tester"))
        with pytest.raises(StateConflict) as raised:
            intake.promote_intake(held3)
        assert intake.RELEASED_TOKEN in str(raised.value)
        assert sorted(_all_objects(project_repo)) == objects_before
        assert _git(project_repo, "show-ref").stdout == refs_before
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE commit_sha=?",
                (fourth,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (fourth,)).fetchone()[0] == 0
        assert not (custody.project_repo_path("project-a") /
                    "objects" / "info" / "alternates").exists()

    def test_ref_idempotent_same_target_conflict_different_target(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        second_bundle = _bundle(repo, tmp_path / "second.bundle", second)
        first_result = _deliver(service, "project-a", second, second_bundle)
        assert first_result["ref_created"] is True
        # Re-delivery of the same commit in a different bundle (different head
        # ref name, hence different bundle bytes) produces the same canonical
        # closure digest and is idempotent.
        _git(repo, "repack", "-a", "-d", "-q")
        _git(repo, "branch", "rebuilt", second)
        second_bundle_new = _bundle(repo, tmp_path / "second-new.bundle", "rebuilt")
        assert second_bundle_new["sha256"] != second_bundle["sha256"]
        second_result = _deliver(service, "project-a", second, second_bundle_new)
        assert second_result["closure_sha256"] == first_result["closure_sha256"]
        assert second_result["ref_created"] is False
        assert second_result["artifact_created"] is False
        assert second_result["custody_created"] is False
        assert second_result["missing_objects_packed"] == 0
        assert second_result["kind"] == "repair"
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone()[0] == 1
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone()[0] == 1
        # A custody ref pointing at a DIFFERENT commit is a refusal, never overwritten.
        third = _commit_work(repo, "c.txt", "third\n", "third")
        third_bundle = _bundle(repo, tmp_path / "third.bundle", third)
        project_repo = custody.project_repo_path("project-a")
        _git(project_repo, "update-ref", custody.custody_ref(third), second)
        with pytest.raises(StateConflict, match="different commit"):
            _deliver(service, "project-a", third, third_bundle)
        assert custody.ref_value(project_repo, custody.custody_ref(third)) == second
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (third,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (third,)).fetchone()[0] == 0
        # Recovery also refuses to delete a ref that points to another commit.
        intake.sweep_intakes(service.store, project_id="project-a")
        assert custody.ref_value(project_repo, custody.custody_ref(third)) == second

    def test_repair_redelivery_restores_lost_objects_for_present_commit(
            self, service, tmp_path):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "first.bundle", first)
        original = _deliver(service, "project-a", first, bundle)
        project_repo = custody.project_repo_path("project-a")
        # Simulate object-store loss/corruption while the present row and ref stay.
        for path in sorted((project_repo / "objects").rglob("*")):
            if path.is_file():
                path.unlink()
        missing = [line for line in _git(
            project_repo, "rev-list", "--objects", "--missing=print",
            "--no-object-names", first).stdout.splitlines() if line.startswith("?")]
        assert missing
        repaired = _deliver(service, "project-a", first, bundle)
        assert repaired["kind"] == "repair"
        assert repaired["artifact_created"] is False
        assert repaired["custody_created"] is False
        assert repaired["missing_objects_packed"] > 0
        assert repaired["closure_sha256"] == original["closure_sha256"]
        assert custody.ref_value(project_repo, custody.custody_ref(first)) == first
        assert custody.closure_digest(project_repo, first) == original["closure_sha256"]
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_final_write_transaction_is_inside_repo_lock_and_does_no_git_work(
            self, service, tmp_path, monkeypatch):
        repo = tmp_path / "lock-src"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "T")
        _git(repo, "config", "user.email", "t@e")
        payload = b"".join(hashlib.sha512(str(i).encode()).digest()
                           for i in range(1500))  # ~96 KiB
        commit = _commit_work(repo, "payload.bin", payload, "payload")
        bundle = _bundle(repo, tmp_path / "payload.bundle", commit)
        events = []
        active = {"write": 0, "depth": 0, "final_write_durations": []}
        real_tx = service.store.transaction

        @contextmanager
        def tracked_tx(*, write=False, notebook=None):
            if write:
                active["write"] += 1
                start = time.monotonic()
                events.append(("write_enter", active["depth"]))
            try:
                with real_tx(write=write, notebook=notebook) as conn:
                    yield conn
            finally:
                if write:
                    active["write"] -= 1
                    events.append(("write_exit", active["depth"]))
                    active["final_write_durations"].append(time.monotonic() - start)

        monkeypatch.setattr(service.store, "transaction", tracked_tx)
        real_excl = custody.exclusive_repo_lock

        @contextmanager
        def tracked_excl(repo_arg, *, blocking=True):
            active["depth"] += 1
            events.append(("exclusive_enter", active["depth"]))
            try:
                with real_excl(repo_arg, blocking=blocking) as path:
                    yield path
            finally:
                events.append(("exclusive_exit", active["depth"]))
                active["depth"] -= 1

        monkeypatch.setattr(custody, "exclusive_repo_lock", tracked_excl)
        git_work_during_write = []

        def wrap_git_work(name, fn):
            def wrapper(*args, **kwargs):
                if active["write"]:
                    git_work_during_write.append(name)
                return fn(*args, **kwargs)
            return wrapper

        for name, fn in [
            ("_stream_copy_source", intake._stream_copy_source),
            ("_fetch_bundle_into_quarantine", intake._fetch_bundle_into_quarantine),
            ("_pack_missing_objects", intake._pack_missing_objects),
            ("_verify_commit_tree", intake._verify_commit_tree),
            ("_closure_missing", intake._closure_missing),
            ("closure_objects", custody.closure_objects),
            ("closure_digest", custody.closure_digest),
            ("_missing_project_objects", intake._missing_project_objects),
        ]:
            target_mod = custody if name in ("closure_objects", "closure_digest") else intake
            monkeypatch.setattr(target_mod, name, wrap_git_work(name, fn))
        result = _deliver(service, "project-a", commit, bundle)
        assert git_work_during_write == []
        # Every final write transaction runs while the exclusive repo lock is held.
        final_enter = next(i for i, e in enumerate(events)
                           if e == ("exclusive_enter", 1))
        final_exit = next(i for i in range(final_enter, len(events))
                          if events[i] == ("exclusive_exit", 1))
        write_indices = [i for i, e in enumerate(events) if e[0] == "write_enter"]
        assert write_indices, events
        assert any(final_enter < i < final_exit for i in write_indices)
        # The final measured write transaction is far below the 10 s budget.
        hold = result["final_write_seconds"]
        assert 0 <= hold < 10.0
        assert max(active["final_write_durations"]) < 10.0
        # Record the measurement on the result for reporting without relying on
        # pytest stdout formatting.
        assert result["final_write_seconds"] == hold

    def test_verified_project_repo_before_every_write_and_tamper_refusal(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Tamper the project repo configuration after the base delivery.
        _git(project_repo, "config", "--local", "gc.auto", "5")
        # Admission pin creation must verify after acquiring the exclusive lock
        # before writing the pin ref.
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        refs_before = _git(project_repo, "show-ref").stdout
        with pytest.raises(StateConflict, match="gc.auto is not exact"):
            intake.admit_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(delta_bundle, base=first))
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert _git(project_repo, "show-ref").stdout == refs_before
        # Restore; verify succeeds, then tamper again before promotion: the
        # promotion write path must verify under its exclusive lock and refuse
        # before packing objects or creating the final ref.
        _git(project_repo, "config", "--local", "gc.auto", "0")
        full_second = _bundle(repo, tmp_path / "full-second.bundle", second)
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(full_second))
        intake.verify_intake(held)
        objects_before = sorted(_all_objects(project_repo))
        _git(project_repo, "config", "--local", "gc.auto", "5")
        with pytest.raises(StateConflict, match="gc.auto is not exact"):
            intake.promote_intake(held)
        assert sorted(_all_objects(project_repo)) == objects_before
        assert custody.ref_value(
            project_repo, custody.custody_ref(second)) is None
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE commit_sha=?",
                (second,)).fetchone()[0] == 0
        _git(project_repo, "config", "--local", "gc.auto", "0")


# ------------------------------------------------------- q4 crash recovery
def _insert_intake_row(service, intake_id, project_id, commit, *, base=None,
                       kind="bootstrap", state="fetching", quarantine_path):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
            "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (intake_id, project_id, commit, base, kind, state,
             str(quarantine_path), NOW, NOW))


def _insert_pin_row(service, pin_id, project_id, base, intake_id):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,"
            "ref_name,intake_id,created_at) VALUES(?,?,?,?,?,?)",
            (pin_id, project_id, base, custody.pin_ref(pin_id, base), intake_id, NOW))


class TestCrashRecovery:
    def test_sweeper_live_separate_process_holder_is_left_untouched(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Build a quarantine directory + locked file, a fetching row and a pin.
        intake_id = "intake-live-holder"
        qdir = intake.quarantine_dir(intake_id)
        qroot = intake.quarantine_root()
        qroot.mkdir(parents=True, exist_ok=True)
        os.chmod(qroot, 0o700)
        os.mkdir(qdir, 0o700)
        lock_path = qdir / "intake.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        _insert_intake_row(service, intake_id, "project-a", second, base=first,
                           kind="delta", state="fetching", quarantine_path=qdir)
        _insert_pin_row(service, intake_id, "project-a", first, intake_id)
        pin_ref_name = custody.pin_ref(intake_id, first)
        custody.ensure_ref(project_repo, pin_ref_name, first)
        # A second process holds the exclusive flock, so the intake is live.
        script = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CLOEXEC)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(300)\n")
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(lock_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = child.stdout.readline().strip()
            assert line == "LOCKED", child.stderr.read()
            assert intake.intake_is_live(intake_id) is True
            outcomes = intake.sweep_intakes(service.store, project_id="project-a")
            assert len(outcomes) == 1
            assert outcomes[0]["action"] == "live_skipped"
            assert outcomes[0]["lock_acquired"] is False
            assert outcomes[0]["ref"] == "untouched"
            # Live intake's quarantine, row and pin are untouched.
            assert qdir.is_dir() and lock_path.is_file()
            rows = _project_rows(service)
            assert [r["state"] for r in rows["intake"]] == ["fetching"]
            assert len(rows["pins"]) == 1
            assert custody.ref_value(project_repo, pin_ref_name) == first
        finally:
            child.kill()
            child.wait(timeout=10)
        # The killed owner releases the kernel flock; the dead intake recovers.
        assert intake.intake_is_live(intake_id) is False
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        assert [o["action"] for o in outcomes] == ["recovered"]
        assert outcomes[0]["quarantine_removed"] is True
        assert outcomes[0]["intake_state"] == "deleted"
        assert outcomes[0]["intake_row_deleted"] is True
        assert not qdir.exists()
        rows = _project_rows(service)
        assert rows == {"intake": [], "pins": []}
        assert custody.ref_value(project_repo, pin_ref_name) is None

    def test_missing_lock_or_dir_is_dead_and_cleanup_is_idempotent(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Row whose quarantine directory is completely missing.
        _insert_intake_row(service, "intake-no-dir", "project-a", second,
                           state="fetching", quarantine_path=tmp_path / "gone")
        out1 = intake.sweep_intakes(service.store, project_id="project-a")
        assert len(out1) == 1
        assert out1[0]["action"] == "recovered"
        assert out1[0]["quarantine_removed"] is False
        assert out1[0]["intake_state"] == "deleted"
        assert out1[0]["intake_row_deleted"] is True
        # Repeat does no repeated work once the completed row is reaped.
        out2 = intake.sweep_intakes(service.store, project_id="project-a")
        assert out2 == []
        assert _project_rows(service)["intake"] == []
        # Row whose directory exists but intake.lock is missing (plus a pin ref).
        qdir = intake.quarantine_dir("intake-no-lock")
        os.makedirs(qdir, mode=0o700)
        _insert_intake_row(service, "intake-no-lock", "project-a", second,
                           base=first, kind="delta", state="verified",
                           quarantine_path=qdir)
        _insert_pin_row(service, "intake-no-lock", "project-a", first,
                        "intake-no-lock")
        pin_name = custody.pin_ref("intake-no-lock", first)
        custody.ensure_ref(project_repo, pin_name, first)
        out3 = intake.sweep_intakes(service.store, project_id="project-a")
        by_id = {o["intake_id"]: o for o in out3}
        assert by_id["intake-no-lock"]["action"] == "recovered"
        assert by_id["intake-no-lock"]["quarantine_removed"] is True
        assert by_id["intake-no-lock"]["pin_refs_removed"] == [pin_name]
        assert by_id["intake-no-lock"]["intake_row_deleted"] is True
        assert by_id["intake-no-lock"]["intake_state"] == "deleted"
        assert not qdir.exists()
        assert custody.ref_value(project_repo, pin_name) is None
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_crash_after_quarantine_before_ref_and_after_ref_before_commit(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")

        # Crash after verify/quarantine, before any ref write.
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        intake.verify_intake(held)
        qdir = held.quarantine_path
        pin_name = custody.pin_ref(held.pin_id, first)
        held._release_lock_fd()  # owner process died; kernel releases flock
        held._closed = True
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        assert len(outcomes) == 1
        assert outcomes[0]["action"] == "recovered"
        assert outcomes[0]["ref"] == "none"
        assert outcomes[0]["intake_state"] == "deleted"
        assert outcomes[0]["intake_row_deleted"] is True
        assert not qdir.exists()
        assert custody.ref_value(project_repo, pin_name) is None
        assert custody.ref_value(project_repo, custody.custody_ref(second)) is None
        assert _project_rows(service) == {"intake": [], "pins": []}

        # Crash after final ref creation but before the DB transaction commits:
        # inject a failure inside the final transaction through the finalize hook.
        held2 = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        intake.verify_intake(held2)

        def crash_after_ref(conn, info):
            assert info["ref_created"] is True
            raise RuntimeError("simulated crash after ref before commit")

        with pytest.raises(RuntimeError, match="simulated crash"):
            intake.promote_intake(held2, finalize=crash_after_ref)
        # The final transaction rolled back, but the final ref is orphaned.
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone()[0] == 0
        # Recovery deletes the orphan ref and reaps the completed abandoned row.
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        mine = [o for o in outcomes if o["intake_id"] == held2.intake_id]
        assert len(mine) == 1
        assert any(o.get("commit_sha") == second and o["ref"] == "deleted"
                   for o in outcomes)
        assert mine[0]["intake_state"] == "deleted"
        assert mine[0]["intake_row_deleted"] is True
        assert custody.ref_value(project_repo, custody.custody_ref(second)) is None
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_crash_after_commit_before_cleanup_converges_and_keeps_ref(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "second.bundle", second)
        calls = {"n": 0}
        real_cleanup = intake._cleanup_committed_intake

        def crashing_cleanup(held):
            calls["n"] += 1
            raise RuntimeError("simulated crash after commit before cleanup")

        monkeypatch.setattr(intake, "_cleanup_committed_intake", crashing_cleanup)
        result = _deliver(service, "project-a", second, bundle)
        assert calls["n"] == 1
        assert result["commit_sha"] == second
        assert result["cleanup_pending"] is True
        assert result["cleanup_errors"]
        assert "simulated crash after commit" in result["cleanup_errors"][0]
        assert result["cleanup_error"] == result["cleanup_errors"][0]
        assert len(result["cleanup_error"]) <= 300
        project_repo = custody.project_repo_path("project-a")
        with service.store.transaction() as conn:
            present = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone())
            artifact = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone())
            intake_row = dict(conn.execute(
                "SELECT * FROM state_git_custody_intake WHERE commit_sha=?",
                (second,)).fetchone())
            quarantine_dir = Path(intake_row["quarantine_path"])
        assert present["state"] == "present"
        assert artifact["bundle_bytes"] == b""
        assert intake_row["state"] == "committed"
        assert quarantine_dir.is_dir()
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
        monkeypatch.setattr(intake, "_cleanup_committed_intake", real_cleanup)
        # Dead intake recovery runs under the repo lock, keeps the ref because
        # the present row exists, and finishes cleanup (row deleted last).
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        assert len(outcomes) == 1
        assert outcomes[0]["present_row"] is True
        assert outcomes[0]["ref"] == "kept"
        assert outcomes[0]["quarantine_removed"] is True
        assert outcomes[0]["intake_row_deleted"] is True
        assert outcomes[0]["intake_state"] == "deleted"
        assert not quarantine_dir.exists()
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody_intake WHERE commit_sha=?",
                (second,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT state FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone()[0] == "present"
        # Idempotent repeat sweep does nothing harmful.
        assert intake.sweep_intakes(service.store, project_id="project-a") == []
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second

    def test_recovery_keeps_ref_for_another_live_intake(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Stage second's objects in the project repo (needed for an orphan ref).
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        live_holder = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        intake.verify_intake(live_holder)
        qrepo = live_holder.quarantine_path / "repo.git"
        _stage_objects_into_project(project_repo, qrepo, second)
        orphan_ref = custody.custody_ref(second)
        custody.ensure_ref(project_repo, orphan_ref, second)
        # A second dead intake row for the same (project, commit).
        dead_id = "intake-dead-other"
        dead_dir = intake.quarantine_dir(dead_id)
        os.makedirs(dead_dir, mode=0o700)
        lock_file = dead_dir / "intake.lock"
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)  # dead: nobody holds the lock
        _insert_intake_row(service, dead_id, "project-a", second, state="fetching",
                           quarantine_path=dead_dir)
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        dead_out = next(o for o in outcomes if o["intake_id"] == dead_id)
        assert dead_out["other_live_intake"] is True
        assert dead_out["present_row"] is False
        assert dead_out["ref"] == "kept"
        assert custody.ref_value(project_repo, orphan_ref) == second
        assert not dead_dir.exists()
        assert dead_out["intake_row_deleted"] is False
        dead_rows = [r for r in _project_rows(service)["intake"]
                     if r["intake_id"] == dead_id]
        assert len(dead_rows) == 1 and dead_rows[0]["state"] == "abandoned"
        # The live intake's own row/quarantine/pin remain untouched.
        assert live_holder.quarantine_path.is_dir()
        assert intake.intake_is_live(live_holder.intake_id) is True
        intake._fail_intake_after_admission(live_holder)
        # Once no live intake remains, a later sweep reaps the retained row and
        # deletes the still-orphaned final ref.
        after = intake.sweep_intakes(service.store, project_id="project-a")
        assert after
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert custody.ref_value(project_repo, orphan_ref) is None
        assert list(intake.quarantine_root().iterdir()) == []

    def test_recovery_cannot_delete_ref_accepted_by_concurrent_present_writer(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        # Dead intake A: verified, holds no lock, orphan final ref exists.
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        dead = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        intake.verify_intake(dead)
        qrepo = dead.quarantine_path / "repo.git"
        _stage_objects_into_project(project_repo, qrepo, second)
        custody.ensure_ref(project_repo, custody.custody_ref(second), second)
        dead._release_lock_fd()  # simulate crash of A's process
        dead._closed = True
        # Concurrent writer B holds the exclusive project lock and pauses in its
        # final write transaction after creating/accepting the final ref.
        full_second = _bundle(repo, tmp_path / "full-second.bundle", second)
        writer_b = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(full_second))
        intake.verify_intake(writer_b)
        in_final = threading.Event()
        release_final = threading.Event()

        def hold_final_tx(conn, info):
            in_final.set()
            assert release_final.wait(timeout=15)

        result_holder = {}
        errors = []

        def run_writer():
            try:
                result_holder["result"] = intake.promote_intake(
                    writer_b, finalize=hold_final_tx)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        writer_thread = threading.Thread(target=run_writer, daemon=True)
        writer_thread.start()
        assert in_final.wait(timeout=15)
        sweep_outcomes = {}
        sweep_errors = []

        def run_sweep():
            try:
                sweep_outcomes["out"] = intake.sweep_intakes(
                    service.store, project_id="project-a")
            except BaseException as exc:  # pragma: no cover - asserted below
                sweep_errors.append(exc)

        sweep_thread = threading.Thread(target=run_sweep, daemon=True)
        sweep_thread.start()
        # Recovery must wait on the repo lock held by B, never delete the ref.
        time.sleep(0.25)
        assert sweep_thread.is_alive()
        release_final.set()
        writer_thread.join(timeout=20)
        sweep_thread.join(timeout=20)
        assert not writer_thread.is_alive() and not sweep_thread.is_alive()
        assert errors == [] and sweep_errors == []
        assert result_holder["result"]["commit_sha"] == second
        outcomes = sweep_outcomes["out"]
        dead_out = next(o for o in outcomes if o["intake_id"] == dead.intake_id)
        assert dead_out["present_row"] is True
        assert dead_out["ref"] == "kept"
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT state FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone()[0] == "present"
        assert not dead.quarantine_path.exists()

    def test_recovery_write_path_verifies_repo_under_exclusive_lock(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        intake_id = "intake-recover-tamper"
        qdir = intake.quarantine_dir(intake_id)
        qroot = intake.quarantine_root()
        qroot.mkdir(parents=True, exist_ok=True)
        os.chmod(qroot, 0o700)
        os.mkdir(qdir, 0o700)
        lock_path = qdir / "intake.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        _insert_intake_row(service, intake_id, "project-a", second, base=first,
                           kind="delta", state="fetching", quarantine_path=qdir)
        _insert_pin_row(service, intake_id, "project-a", first, intake_id)
        pin_name = custody.pin_ref(intake_id, first)
        custody.ensure_ref(project_repo, pin_name, first)
        # Tamper the repository config: recovery must verify under its exclusive
        # lock before mutating any ref, leaving the pin ref and quarantine intact.
        _git(project_repo, "config", "--local", "gc.auto", "5")
        failed = intake.sweep_intakes(service.store, project_id="project-a")
        assert len(failed) == 1
        assert failed[0]["intake_id"] == intake_id
        assert failed[0]["action"] == "error"
        assert "gc.auto is not exact" in failed[0]["error"]
        assert custody.ref_value(project_repo, pin_name) == first
        assert qdir.is_dir()
        assert len(_project_rows(service)["pins"]) == 1
        _git(project_repo, "config", "--local", "gc.auto", "0")
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        assert [o["action"] for o in outcomes] == ["recovered"]
        assert outcomes[0]["pin_refs_removed"] == [pin_name]
        assert outcomes[0]["intake_row_deleted"] is True
        assert custody.ref_value(project_repo, pin_name) is None
        assert not qdir.exists()
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_orphan_quarantine_dir_cleanup_and_sweep_skips_live(
            self, service, tmp_path):
        qroot = intake.quarantine_root()
        qroot.mkdir(parents=True, exist_ok=True)
        os.chmod(qroot, 0o700)
        orphan = qroot / "intake-orphan-dir"
        orphan.mkdir(mode=0o700)
        (orphan / "input.bundle").write_bytes(b"stale")
        outcomes = intake.sweep_intakes(service.store)
        assert any(o["intake_id"] == "intake-orphan-dir"
                   and o["action"] == "orphan_removed" and o["quarantine_removed"]
                   for o in outcomes)
        assert not orphan.exists()
        # A quarantine directory whose lock is held live is skipped even with
        # no intake row.
        live_orphan = qroot / "intake-orphan-live"
        live_orphan.mkdir(mode=0o700)
        lock_file = live_orphan / "intake.lock"
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            outcomes = intake.sweep_intakes(service.store)
            assert any(o["intake_id"] == "intake-orphan-live"
                       and o["action"] == "live_skipped_orphan" for o in outcomes)
            assert live_orphan.exists()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        outcomes = intake.sweep_intakes(service.store)
        assert any(o["intake_id"] == "intake-orphan-live"
                   and o["action"] == "orphan_removed" for o in outcomes)
        assert not live_orphan.exists()

    def test_fail_after_admission_pin_ref_failure_then_sweep_converges(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        held = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        pin_name = custody.pin_ref(held.pin_id, first)
        assert custody.ref_value(project_repo, pin_name) == first
        calls = {"n": 0}
        real_delete = intake._delete_pin_ref

        def transient_delete(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StateConflict("simulated transient pin ref delete failure")
            return real_delete(*args, **kwargs)

        monkeypatch.setattr(intake, "_delete_pin_ref", transient_delete)
        intake._fail_intake_after_admission(held)
        # The abandoned row and pin row stay recovery-visible while the ref
        # survives; quarantine is removed and the lock released.
        rows = _project_rows(service)
        assert len(rows["intake"]) == 1
        assert rows["intake"][0]["intake_id"] == held.intake_id
        assert rows["intake"][0]["state"] == "abandoned"
        assert [r["pin_id"] for r in rows["pins"]] == [held.pin_id]
        assert custody.ref_value(project_repo, pin_name) == first
        assert not held.quarantine_path.exists()
        assert intake.intake_is_live(held.intake_id) is False
        # Sweep removes the pin ref before deleting its row and converges.
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        outcome = next(o for o in outcomes if o["intake_id"] == held.intake_id)
        assert outcome["action"] == "recovered_abandoned"
        assert outcome["intake_state"] == "deleted"
        assert outcome["intake_row_deleted"] is True
        assert outcome["pin_refs_removed"] == [pin_name]
        assert custody.ref_value(project_repo, pin_name) is None
        rows = _project_rows(service)
        assert rows == {"intake": [], "pins": []}
        # Repeat sweep does no repeated work once the completed row is reaped.
        again = intake.sweep_intakes(service.store, project_id="project-a")
        assert again == []
        assert custody.ref_value(project_repo, pin_name) is None

    def test_rollback_pin_ref_delete_failure_keeps_recoverable_row_and_sweep_finishes(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        real_pin = intake._ensure_pin_ref_locked

        def create_then_fail(repo_arg, pin_id, base_commit_sha):
            real_pin(repo_arg, pin_id, base_commit_sha)
            raise StateConflict("simulated failure after pin ref creation")

        delete_calls = {"n": 0}
        real_delete = intake._delete_pin_ref

        def failing_delete(*args, **kwargs):
            delete_calls["n"] += 1
            if delete_calls["n"] == 1:
                raise StateConflict("simulated pin ref delete failure")
            return real_delete(*args, **kwargs)

        monkeypatch.setattr(intake, "_ensure_pin_ref_locked", create_then_fail)
        monkeypatch.setattr(intake, "_delete_pin_ref", failing_delete)
        with pytest.raises(StateConflict, match="after pin ref creation"):
            intake.admit_intake(
                service.store, project_id="project-a", commit_sha=second,
                descriptor=_descriptor(delta_bundle, base=first))
        rows = _project_rows(service)
        assert len(rows["intake"]) == 1
        intake_row = rows["intake"][0]
        assert intake_row["state"] == "abandoned"
        assert intake_row["project_id"] == "project-a"
        assert len(rows["pins"]) == 1
        pin_row = rows["pins"][0]
        pin_name = custody.pin_ref(pin_row["pin_id"], first)
        assert pin_row["intake_id"] == intake_row["intake_id"]
        assert custody.ref_value(project_repo, pin_name) == first
        assert _quarantine_child_dirs(tmp_path) == []
        assert intake.intake_is_live(intake_row["intake_id"]) is False
        monkeypatch.setattr(intake, "_ensure_pin_ref_locked", real_pin)
        monkeypatch.setattr(intake, "_delete_pin_ref", real_delete)
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        outcome = next(o for o in outcomes
                       if o["intake_id"] == intake_row["intake_id"])
        assert outcome["action"] == "recovered_abandoned"
        assert outcome["pin_refs_removed"] == [pin_name]
        assert custody.ref_value(project_repo, pin_name) is None
        assert _project_rows(service) == {"intake": [], "pins": []}
        # The base custody ref was never touched.
        assert custody.ref_value(project_repo, custody.custody_ref(first)) == first

    def test_recovery_cleans_derived_pin_ref_when_pin_row_is_missing(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        project_repo = custody.project_repo_path("project-a")
        intake_id = "intake-missing-pin-row"
        qdir = intake.quarantine_dir(intake_id)
        os.makedirs(qdir, mode=0o700)
        lock_path = qdir / "intake.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        _insert_intake_row(service, intake_id, "project-a", second, base=first,
                           kind="delta", state="abandoned", quarantine_path=qdir)
        # Crash window: pin row was already deleted, pin ref still exists.
        pin_name = custody.pin_ref(intake_id, first)
        custody.ensure_ref(project_repo, pin_name, first)
        assert _project_rows(service)["pins"] == []
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        outcome = next(o for o in outcomes if o["intake_id"] == intake_id)
        assert outcome["action"] == "recovered_abandoned"
        assert outcome["intake_state"] == "deleted"
        assert outcome["intake_row_deleted"] is True
        assert outcome["pin_refs_removed"] == [pin_name]
        assert custody.ref_value(project_repo, pin_name) is None
        assert not qdir.exists()
        assert _project_rows(service) == {"intake": [], "pins": []}

    def test_mid_pack_free_space_floor_breach_refuses_without_present_row(
            self, service, tmp_path, monkeypatch):
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "one.bundle", first)
        real_require = intake._require_free_space
        observed = []

        def breach_during_pack(path, needed, *, floor_override=None):
            observed.append((needed, floor_override))
            if needed == 0:
                raise StateConflict(
                    "platform Git custody filesystem has insufficient free space: "
                    "simulated mid-pack floor breach")
            return real_require(path, needed, floor_override=floor_override)

        monkeypatch.setattr(intake, "_require_free_space", breach_during_pack)
        monkeypatch.setattr(intake, "COPY_CHUNK_BYTES", 64)
        with pytest.raises(StateConflict, match="mid-pack floor breach"):
            _deliver(service, "project-a", first, bundle, free_floor=123)
        assert any(needed == 0 and floor == 123 for needed, floor in observed)
        project_repo = custody.project_repo_path("project-a")
        assert custody.ref_value(project_repo, custody.custody_ref(first)) is None
        with service.store.transaction() as conn:
            assert conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (first,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                (first,)).fetchone()[0] == 0
        rows = _project_rows(service)
        assert rows["pins"] == []
        assert len(rows["intake"]) == 1
        assert rows["intake"][0]["state"] == "abandoned"
        assert _quarantine_child_dirs(tmp_path) == []


# ------------------------------------------------- independent review fixes
class TestC2ReviewFixes:
    def test_post_commit_cleanup_failure_is_nonfatal_and_sweep_completes(
            self, service, tmp_path, monkeypatch):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        calls = {"n": 0}
        real_remove = intake._remove_quarantine_dir

        def failing_remove(path):
            calls["n"] += 1
            raise OSError("simulated quarantine cleanup failure")

        monkeypatch.setattr(intake, "_remove_quarantine_dir", failing_remove)
        result = _deliver(service, "project-a", second, delta_bundle, base=first)
        assert calls["n"] == 1
        assert result["commit_sha"] == second
        assert result["cleanup_pending"] is True
        assert result["cleanup_errors"]
        assert result["cleanup_error"] == result["cleanup_errors"][0]
        assert len(result["cleanup_error"]) <= 300
        assert "simulated quarantine cleanup failure" in result["cleanup_error"]
        project_repo = custody.project_repo_path("project-a")
        assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
        with service.store.transaction() as conn:
            row = dict(conn.execute(
                "SELECT * FROM state_git_custody_intake WHERE commit_sha=?",
                (second,)).fetchone())
            present = conn.execute(
                "SELECT state FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone()
        assert row["state"] == "committed"
        assert present["state"] == "present"
        assert Path(row["quarantine_path"]).is_dir()
        monkeypatch.setattr(intake, "_remove_quarantine_dir", real_remove)
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        assert len(outcomes) == 1
        assert outcomes[0]["present_row"] is True
        assert outcomes[0]["ref"] == "kept"
        assert outcomes[0]["quarantine_removed"] is True
        assert outcomes[0]["intake_row_deleted"] is True
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert intake.sweep_intakes(service.store, project_id="project-a") == []

    def test_concurrent_sweepers_and_deliveries_are_race_safe(
            self, service, tmp_path):
        repo = tmp_path / "race-src"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Custody Test")
        _git(repo, "config", "user.email", "custody-test@example.invalid")
        commits = [
            _commit_work(repo, f"f{i}.txt", f"content {i}\n", f"commit {i}")
            for i in range(8)
        ]
        base = commits[0]
        base_bundle = _bundle(repo, tmp_path / "race-base.bundle", base)
        _deliver(service, "project-a", base, base_bundle)
        work = []
        for commit in commits[1:]:
            bundle = _bundle(repo, tmp_path / f"race-{commit[:8]}.bundle",
                             commit, f"^{base}")
            work.append((commit, bundle))
        work = work + work  # repeated deliveries, including repair re-delivery
        stop = threading.Event()
        lock = threading.Lock()
        iterator = iter(work)
        results = []
        delivery_errors = []
        sweep_errors = []
        sweep_error_outcomes = []

        def sweeper():
            while not stop.is_set():
                try:
                    outcomes = intake.sweep_intakes(service.store)
                except BaseException as exc:  # pragma: no cover - asserted below
                    with lock:
                        sweep_errors.append(f"{type(exc).__name__}: {exc}")
                    continue
                for outcome in outcomes:
                    if outcome.get("action") == "error":
                        with lock:
                            sweep_error_outcomes.append(dict(outcome))

        def deliverer():
            while True:
                with lock:
                    item = next(iterator, None)
                if item is None:
                    return
                commit, bundle = item
                try:
                    result = _deliver(
                        service, "project-a", commit, bundle, base=base)
                    with lock:
                        results.append(result["commit_sha"])
                except BaseException as exc:  # pragma: no cover - asserted below
                    with lock:
                        delivery_errors.append(
                            f"{commit[:8]} {type(exc).__name__}: {exc}")

        sweep_threads = [threading.Thread(target=sweeper, daemon=True)
                         for _ in range(3)]
        for thread in sweep_threads:
            thread.start()
        deliver_threads = [threading.Thread(target=deliverer, daemon=True)
                           for _ in range(4)]
        for thread in deliver_threads:
            thread.start()
        for thread in deliver_threads:
            thread.join(timeout=120)
        stop.set()
        for thread in sweep_threads:
            thread.join(timeout=120)
        assert all(not thread.is_alive() for thread in deliver_threads)
        assert all(not thread.is_alive() for thread in sweep_threads)
        intake.sweep_intakes(service.store)
        intake.sweep_intakes(service.store)
        assert delivery_errors == []
        assert len(results) == len(work)
        assert sweep_errors == []
        assert sweep_error_outcomes == []
        assert _project_rows(service) == {"intake": [], "pins": []}
        qroot = intake.quarantine_root()
        assert not qroot.exists() or list(qroot.iterdir()) == []
        project_repo = custody.project_repo_path("project-a")
        with service.store.transaction() as conn:
            present = {r["commit_sha"] for r in conn.execute(
                "SELECT commit_sha FROM state_git_custody "
                "WHERE project_id='project-a' AND state='present'")}
            artifacts = {r["commit_sha"] for r in conn.execute(
                "SELECT commit_sha FROM state_git_artifacts")}
        assert present == set(commits)
        assert artifacts == set(commits)
        refs = _git(project_repo, "for-each-ref",
                    "--format=%(refname) %(objectname)").stdout.splitlines()
        ref_map = dict(line.split() for line in refs if line.strip())
        assert ref_map == {custody.custody_ref(commit): commit for commit in commits}
        assert not any("/pins/" in name for name in ref_map)

    def test_sweep_error_isolation_broken_project_does_not_block_other_project(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        _deliver(service, "project-b", first, base_bundle)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        full_second = _bundle(repo, tmp_path / "second.bundle", second)
        dead_a = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        dead_b = intake.admit_intake(
            service.store, project_id="project-b", commit_sha=second,
            descriptor=_descriptor(full_second))
        for held in (dead_a, dead_b):
            held._release_lock_fd()
            held._closed = True
        project_a_repo = custody.project_repo_path("project-a")
        _git(project_a_repo, "config", "--local", "remote.x.url", "y")
        outcomes = intake.sweep_intakes(service.store)
        outcome_a = next(o for o in outcomes if o["intake_id"] == dead_a.intake_id)
        outcome_b = next(o for o in outcomes if o["intake_id"] == dead_b.intake_id)
        assert outcome_a["action"] == "error"
        assert "remote.x.url" in outcome_a["error"]
        assert outcome_b["action"] == "recovered"
        assert outcome_b["intake_row_deleted"] is True
        assert outcome_b["quarantine_removed"] is True
        assert dead_a.quarantine_path.is_dir()
        assert not dead_b.quarantine_path.exists()
        with service.store.transaction() as conn:
            remaining = [r["intake_id"] for r in conn.execute(
                "SELECT intake_id FROM state_git_custody_intake")]
        assert remaining == [dead_a.intake_id]
        _git(project_a_repo, "config", "--local", "--remove-section", "remote.x")
        recovered = intake.sweep_intakes(service.store)
        assert len(recovered) == 1
        assert recovered[0]["intake_id"] == dead_a.intake_id
        assert recovered[0]["action"] == "recovered"
        assert recovered[0]["intake_row_deleted"] is True
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []

    def test_corrupt_packed_blob_repair_redelivery_replaces_corrupt_pack(
            self, service, tmp_path):
        repo = tmp_path / "corrupt-src"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Custody Test")
        _git(repo, "config", "user.email", "custody-test@example.invalid")
        payload = b"".join(
            hashlib.sha512(str(i).encode()).digest() for i in range(4000))
        commit = _commit_work(repo, "payload.bin", payload, "payload")
        tree = _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()
        bundle = _bundle(repo, tmp_path / "payload.bundle", commit)
        original = _deliver(service, "project-a", commit, bundle)
        project_repo = custody.project_repo_path("project-a")
        blob_oid = _git(repo, "rev-parse", commit + ":payload.bin").stdout.strip()
        corrupted = None
        for pack in sorted((project_repo / "objects" / "pack").glob("*.pack")):
            idx = pack.with_suffix(".idx")
            listing = _git(project_repo, "verify-pack", "-v", str(idx)).stdout
            for line in listing.splitlines():
                fields = line.split()
                if len(fields) >= 5 and fields[0] == blob_oid:
                    packed_size = int(fields[3])
                    offset = int(fields[4])
                    assert packed_size > 200
                    os.chmod(pack, 0o600)
                    raw = bytearray(pack.read_bytes())
                    start = offset + packed_size // 2
                    length = min(200, max(1, packed_size // 4))
                    raw[start:start + length] = b"\0" * length
                    pack.write_bytes(raw)
                    corrupted = pack
                    break
            if corrupted is not None:
                break
        assert corrupted is not None
        with service.store.transaction() as conn:
            custody_before = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (commit,)).fetchone())
            artifact_before = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (commit,)).fetchone())
        refs_before = _git(project_repo, "for-each-ref").stdout
        assert custody_before["closure_sha256"] == original["closure_sha256"]
        assert custody_before["tree_sha"] == tree
        repaired = _deliver(service, "project-a", commit, bundle)
        assert repaired["kind"] == "repair"
        assert repaired["pack_replaced"] is True
        assert repaired["repaired_object_count"] >= 1
        assert repaired["closure_sha256"] == original["closure_sha256"]
        assert not corrupted.exists()
        with service.store.transaction() as conn:
            present_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (commit,))]
            artifact_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (commit,))]
            intake_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody_intake WHERE commit_sha=?",
                (commit,))]
        assert present_rows == [custody_before]
        assert artifact_rows == [artifact_before]
        assert intake_rows == []
        assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
        assert _git(project_repo, "for-each-ref").stdout == refs_before
        assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                    check=False).returncode == 0
        raw_blob = subprocess.run(
            ["git", "-C", str(project_repo), "cat-file", "blob", blob_oid],
            capture_output=True, env=_git_env()).stdout
        assert hashlib.sha1(
            b"blob " + str(len(raw_blob)).encode() + b"\0" + raw_blob).hexdigest() == blob_oid
        assert custody.closure_digest(project_repo, commit) == original["closure_sha256"]
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []

    def test_migrated_artifact_historical_bundle_digest_preserved(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        tree = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
        bundle = _bundle(repo, tmp_path / "second.bundle", second)
        historical = "ee" * 32
        with service.store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
                "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
                (second, tree, historical,
                 "state-db:git-bundle:sha256:" + historical, b"", NOW))
        with service.store.transaction() as conn:
            artifact_before = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone())
        result = _deliver(service, "project-a", second, bundle)
        assert result["bundle_sha256"] == historical
        assert result["closure_sha256"] != historical
        with service.store.transaction() as conn:
            artifact_after = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (second,)).fetchone())
            custody_row = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (second,)).fetchone())
        assert artifact_after == artifact_before
        assert custody_row["bundle_sha256"] == historical
        assert custody_row["closure_sha256"] == result["closure_sha256"]
        assert custody_row["tree_sha"] == tree

    def test_pre_copy_free_space_floor_refuses_before_quarantine_or_rows(
            self, service, tmp_path, monkeypatch):
        assert intake.DEFAULT_FREE_SPACE_FLOOR_BYTES == 5 * 1024 ** 3
        repo, first, _ = _new_source(tmp_path)
        bundle = _bundle(repo, tmp_path / "space.bundle", first)
        observed = []
        real_require = intake._require_free_space

        def spy_require(path, needed, *, floor_override=None):
            observed.append((needed, floor_override))
            return real_require(path, needed, floor_override=floor_override)

        created = []
        copied = []
        real_create = intake._create_quarantine_dir

        def spy_create(*args, **kwargs):
            created.append(args)
            return real_create(*args, **kwargs)

        real_copy = intake._stream_copy_source

        def spy_copy(*args, **kwargs):
            copied.append(args)
            return real_copy(*args, **kwargs)

        monkeypatch.setattr(intake, "_require_free_space", spy_require)
        monkeypatch.setattr(intake, "_create_quarantine_dir", spy_create)
        monkeypatch.setattr(intake, "_stream_copy_source", spy_copy)
        with pytest.raises(StateConflict, match="insufficient free space"):
            _deliver(service, "project-a", first, bundle, free_floor=10 ** 18)
        assert created == []
        assert copied == []
        assert observed and observed[0][1] == 10 ** 18
        assert observed[0][0] >= 3 * bundle["size"]
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert not custody.project_repo_path("project-a").exists()

    def test_abandoned_row_reaped_and_retained_while_other_live_intake_exists(
            self, service, tmp_path):
        repo, first, second = _new_source(tmp_path)
        base_bundle = _bundle(repo, tmp_path / "base.bundle", first)
        _deliver(service, "project-a", first, base_bundle)
        delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
        first_intake = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        second_intake = intake.admit_intake(
            service.store, project_id="project-a", commit_sha=second,
            descriptor=_descriptor(delta_bundle, base=first))
        intake._fail_intake_after_admission(first_intake)
        outcomes = intake.sweep_intakes(service.store, project_id="project-a")
        dead_out = next(o for o in outcomes
                        if o["intake_id"] == first_intake.intake_id)
        live_out = next(o for o in outcomes
                        if o["intake_id"] == second_intake.intake_id)
        assert dead_out["other_live_intake"] is True
        assert dead_out["intake_row_deleted"] is False
        assert live_out["action"] == "live_skipped"
        states = {r["intake_id"]: r["state"]
                  for r in _project_rows(service)["intake"]}
        assert states == {
            first_intake.intake_id: "abandoned",
            second_intake.intake_id: "fetching",
        }
        assert second_intake.quarantine_path.is_dir()
        assert intake.intake_is_live(second_intake.intake_id) is True
        intake._fail_intake_after_admission(second_intake)
        after = intake.sweep_intakes(service.store, project_id="project-a")
        assert after
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_child_dirs(tmp_path) == []
        assert intake.sweep_intakes(service.store, project_id="project-a") == []
