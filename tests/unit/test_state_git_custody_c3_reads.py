"""Candidate 3: readers and materialization for the per-project platform Git custody store.

Covers the frozen reader acceptance criteria:
- b1 project-aware base materialization from the platform repository (present,
  released, missing object, cross-project/unassigned uniformity, legacy rows);
- b2 dual-ledger ``get_attempt.git_artifact`` with C1 present-custody precedence,
  trusted-vs-public actor disclosure, and no Git/object-store read;
- b3 retained-producer/review-input reference integrity from custody metadata
  without bundle bytes, and review bases through project-aware materialization;
- b4 authenticated project-scoped ``bundle_bases`` base discovery (bound,
  ordering, parent edges, project isolation, privacy) and driver-guide prose;
- b5 feature flag default-off and unchanged old-row behavior.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

import pytest

from core import closed_git, state_git_custody as custody
from core import state_git_custody_intake as intake
from core import state_git_artifacts as artifacts
from core.review_input_bundle import manifest as review_manifest
from core.state_attempts import StateAttempts
from core.state_commands import (ProjectPrivate, PUBLIC_READS, READ_REQUESTS, execute,
                                 read_visibility)
from core.state_database import StateDatabase
from core.state_driver_guide import GUIDE_SECTIONS, STATE_DRIVER_GUIDE
from core.state_graph import StateConflict
from core.state_privacy import PRIVATE_STATE_TABLES
from core.state_service import StateService

COMMIT_RE = "0123456789abcdef"
NOW = "2026-12-17T00:00:00+00:00"


# ------------------------------------------------------------------ helpers
def _git_env():
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-c3-home",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    return env


_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "Custody Reader Test",
    "GIT_AUTHOR_EMAIL": "custody-reader@example.invalid",
    "GIT_COMMITTER_NAME": "Custody Reader Test",
    "GIT_COMMITTER_EMAIL": "custody-reader@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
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


def _init_repo(path, *, name="base.txt", payload=None):
    path = Path(path)
    if payload is None:
        payload = f"base {path.name}\n"
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Custody Reader Test")
    _git(path, "config", "user.email", "custody-reader@example.invalid")
    if name is not None:
        (path / name).write_text(payload, encoding="utf-8")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "base", env_extra=_COMMIT_ENV)
    return path


def _commit_file(repo, name, payload, message):
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        path.write_text(payload, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env_extra=_COMMIT_ENV)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _tree(repo, commit):
    return _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()


def _bundle(repo, path, *revs):
    path = Path(path)
    args = []
    temp_refs = []
    for rev in revs:
        if isinstance(rev, str) and len(rev) == 40 and all(c in COMMIT_RE for c in rev):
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
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def _deliver(service, project_id, commit, bundle, *, base=None):
    descriptor = {"path": bundle["path"], "sha256": bundle["sha256"]}
    if base is not None:
        descriptor["base_commit"] = base
    return intake.deliver_intake(
        service.store, project_id=project_id, commit_sha=commit,
        descriptor=descriptor, free_floor=0)


def _node(key):
    return {"key": key, "goal": "Goal " + key,
            "acceptance": [{"id": "review", "kind": "review", "description": "Reviewed"}]}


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
    for project_id in ("project-a", "project-b", "project-c", "project-empty"):
        svc.create_project(project_id, project_id)
        svc.store.add_nodes(project_id, [
            _node("review"), _node("review2"), _node("review3"),
            _node("review4"), _node("review5")])
    return svc


def _custody_row(service, project_id, commit):
    with service.store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
            (project_id, commit)).fetchone()
        return None if row is None else dict(row)


def _mark_released(service, project_id, commit, *, actor="release-actor",
                   rule="no-live-consumer@3/retention=30d"):
    row = _custody_row(service, project_id, commit)
    assert row is not None and row["state"] == "present"
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "UPDATE state_git_custody SET state='released', released_at=? "
            "WHERE project_id=? AND commit_sha=?", (NOW, project_id, commit))
        conn.execute(
            "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
            "released_at,actor,rule) VALUES(?,?,?,?,?,?)",
            (row["bundle_sha256"], commit, row["tree_sha"], NOW, actor, rule))
    return row


def _insert_new_release(service, digest, commit, tree, *, actor="release-actor",
                        rule="no-live-consumer@3/retention=30d"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,tree_sha,"
            "released_at,actor,rule) VALUES(?,?,?,?,?,?)",
            (digest, commit, tree, NOW, actor, rule))


def _insert_old_release(service, digest, commit, *, actor="old-actor",
                        rule="no-live-consumer@2/retention=30d"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_bundle_releases(bundle_sha256,commit_sha,codec,base_sha256,"
            "raw_size,payload_bytes,released_at,actor,rule,rows_before,payload_before,"
            "rows_after,payload_after) VALUES(?,?,'raw',NULL,1,1,?,?,?,1,1,0,0)",
            (digest, commit, NOW, actor, rule))


def _insert_custody(service, project_id, commit, tree, digest, *, state="present",
                    closure=None, bundle_digest=None, released_at=None,
                    base_commit=None, created_at=NOW, kind="bootstrap"):
    closure = closure or digest
    bundle_digest = bundle_digest or digest
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, commit, tree, bundle_digest, closure, kind, base_commit,
             custody.custody_ref(commit), state, created_at, released_at))


def _insert_artifact(service, commit, tree, digest, *, retained_ref=None):
    retained_ref = retained_ref or custody.closure_ref(digest)
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit, tree, digest, retained_ref, b"", NOW))


def _external_attempt(service, project_id, node_key, *, commit=None, kind=None):
    attempt = service.start_external_attempt(
        project_id, node_key, 1, "harness", "ext-" + node_key, "req-" + node_key)
    if commit is not None:
        with service.store.transaction(write=True) as conn:
            if kind == "candidate":
                conn.execute(
                    "INSERT INTO state_external_observations(attempt_id,observation_id,version,"
                    "status,resulting_status,quiescent,artifact_ref,artifact_kind,report_ref,"
                    "report_sha256,actor,detail,payload_hash,context_hash,created_at,"
                    "late_after_abandon,fence) VALUES(?,?,1,'candidate','candidate',1,?,"
                    "'git-sha1','report',?, 'test','', 'hash', ?, ?, 0, NULL)",
                    (attempt["attempt_id"], "obs-" + node_key, commit,
                     "0" * 64, attempt["context_hash"], NOW))
                conn.execute(
                    "UPDATE state_attempts SET status='candidate', artifact_ref=?, "
                    "artifact_kind='git-sha1', terminal_observation_id=?, updated_at=? "
                    "WHERE attempt_id=?",
                    (commit, "obs-" + node_key, NOW, attempt["attempt_id"]))
            else:
                conn.execute(
                    "UPDATE state_attempts SET status='candidate', artifact_ref=?, "
                    "artifact_kind='git-sha1', updated_at=? WHERE attempt_id=?",
                    (commit, NOW, attempt["attempt_id"]))
    return attempt


def _public_service(service):
    return StateService(
        StateDatabase(service.db.db_path),
        actor="public-reader", project_read_trusted=False)


# --------------------------------------------------------- b1 materialization
def test_materialize_present_platform_commit_project_aware_and_incremental(
        service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "producer")
    first = _git(producer, "rev-parse", "HEAD").stdout.strip()
    second = _commit_file(producer, "next.txt", "second\n", "second")
    _deliver(service, "project-a", first, _bundle(producer, tmp_path / "first.bundle", first))
    _deliver(service, "project-a", second, _bundle(producer, tmp_path / "second.bundle", second))
    destination = _init_repo(tmp_path / "destination")
    service.bind_source("project-a", str(destination))

    transport_calls = []
    original_transport = closed_git.transport

    def spy_transport(cwd, *args, **kwargs):
        transport_calls.append((cwd, args, kwargs))
        return original_transport(cwd, *args, **kwargs)

    monkeypatch.setattr(closed_git, "transport", spy_transport)

    attempt = service.start_external_attempt(
        "project-a", "review", 1, "harness", "ext-1", "req-1", base_sha=first)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + first).stdout.strip() == first
    assert _tree(destination, first) == _tree(producer, first)
    assert len(transport_calls) == 1
    _, args, _ = transport_calls[0]
    assert refspec_count(args) == 1
    assert ("refs/aitelier/custody/" + first + ":refs/aitelier/artifacts/" + first) in args
    assert args.index("--") < args.index(str(custody.project_repo_path("project-a")))
    # Only the requested ref was fetched; the platform repo's second commit is
    # not mirrored into the destination.
    assert _git(destination, "cat-file", "-e", second, check=False).returncode != 0

    attempt2 = service.start_external_attempt(
        "project-a", "review2", 1, "harness", "ext-2", "req-2", base_sha=second)
    assert attempt2["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + second).stdout.strip() == second
    assert _tree(destination, second) == _tree(producer, second)
    assert len(transport_calls) == 2
    _, args2, _ = transport_calls[1]
    assert ("refs/aitelier/custody/" + second + ":refs/aitelier/artifacts/" + second) in args2
    # Materialization verified the closure in the destination (fsck clean).
    assert _git(destination, "fsck", "--strict", check=False).returncode == 0


def refspec_count(args):
    """Count source:destination refspec operands in one fetch argv."""
    tail = args[args.index("--") + 1:]
    # tail = [repository, refspec, ...]
    return len([item for item in tail[1:] if ":" in item])


def test_materialize_refuses_released_commit_by_name(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    _mark_released(service, "project-a", commit)
    destination = _init_repo(tmp_path / "destination")
    service.bind_source("project-a", str(destination))
    before = _git(destination, "for-each-ref").stdout
    with pytest.raises(StateConflict) as raised:
        service.start_external_attempt(
            "project-a", "review", 1, "harness", "ext-1", "req-1", base_sha=commit)
    message = str(raised.value)
    assert commit in message and "released" in message.lower()
    assert _git(destination, "for-each-ref").stdout == before
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_attempts").fetchone()[0] == 0


def test_materialize_present_custody_wins_over_old_release_ledger(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    row = _custody_row(service, "project-a", commit)
    # Seed an old release-ledger row for this commit/digest: C1 says a present
    # custody row wins for every reader, including materialization.
    _insert_old_release(service, row["bundle_sha256"], commit)
    destination = _init_repo(tmp_path / "destination")
    service.bind_source("project-a", str(destination))
    attempt = service.start_external_attempt(
        "project-a", "review", 1, "harness", "ext-1", "req-1", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse",
                "refs/aitelier/artifacts/" + commit).stdout.strip() == commit


def test_materialize_refuses_missing_object_by_name(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    platform_repo = custody.project_repo_path("project-a")
    objects = platform_repo / "objects"
    assert any(objects.iterdir()), "promotion must have stored objects in the project repository"
    shutil.rmtree(objects, ignore_errors=True)
    (objects / "info").mkdir(parents=True, exist_ok=True)
    (objects / "pack").mkdir(parents=True, exist_ok=True)
    destination = _init_repo(tmp_path / "destination")
    service.bind_source("project-a", str(destination))
    before = _git(destination, "for-each-ref").stdout
    with pytest.raises(StateConflict) as raised:
        service.start_external_attempt(
            "project-a", "review", 1, "harness", "ext-1", "req-1", base_sha=commit)
    assert commit in str(raised.value)
    assert _git(destination, "for-each-ref").stdout == before
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_attempts").fetchone()[0] == 0


def test_materialize_refuses_foreign_commit_like_random_40_hex(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    destination = _init_repo(tmp_path / "destination-b")
    service.bind_source("project-b", str(destination))
    before = _git(destination, "for-each-ref").stdout
    foreign = _external_attempt(service, "project-b", "review")  # no base: just node exists
    # That attempt is active; use another node so both refusals are preflight-only.
    random_sha = "f" * 40
    messages, durations = [], []
    for node_key, sha in (("review2", commit), ("review3", random_sha)):
        started = time.monotonic()
        with pytest.raises(StateConflict) as raised:
            service.start_external_attempt(
                "project-b", node_key, 1, "harness", "ext-" + node_key,
                "req-" + node_key, base_sha=sha)
        durations.append(time.monotonic() - started)
        messages.append(str(raised.value))
    assert messages[0].replace(commit, "<sha>") == messages[1].replace(random_sha, "<sha>")
    assert messages[0] == f"expected Git artifact {commit}; actual None"
    assert messages[1] == f"expected Git artifact {random_sha}; actual None"
    assert _git(destination, "for-each-ref").stdout == before
    assert all(duration < 5 for duration in durations)
    with service.store.transaction() as conn:
        # Only the unrelated active attempt in project-b exists.
        attempt_ids = [r[0] for r in conn.execute(
            "SELECT attempt_id FROM state_attempts WHERE project_id='project-b'")]
        assert attempt_ids == [foreign["attempt_id"]]
        # Both refusals recorded their event through the same refusal path.
        events = conn.execute(
            "SELECT payload_json FROM state_events WHERE project_id='project-b' "
            "AND event_type='artifact_preflight_failed'").fetchall()
        assert len(events) == 2


def test_legacy_old_artifact_row_still_materializes(service, tmp_path):
    producer = _init_repo(tmp_path / "old-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    tree = _tree(producer, commit)
    bundle_path = tmp_path / "old.bundle"
    _git(producer, "bundle", "create", str(bundle_path), "HEAD")
    body = json.dumps({
        "status": "candidate", "settled": True, "usable": True, "artifact": commit,
        "git_bundle": {"path": str(bundle_path),
                       "sha256": hashlib.sha256(bundle_path.read_bytes()).hexdigest()},
    }).encode()
    report = tmp_path / "old-report.json"
    report.write_bytes(body)
    service.bind_source("project-a", str(_init_repo(tmp_path / "old-source-a")))
    started = service.start_external_attempt(
        "project-a", "review", 1, "harness", "old-candidate", "old-candidate")
    service.report_external_attempt(
        started["attempt_id"], "obs-old", 0, started["context_hash"], "candidate",
        str(report), hashlib.sha256(body).hexdigest(), True, commit, "git-sha1")
    # No new custody row exists; the old artifact row materializes as before.
    assert _custody_row(service, "project-a", commit) is None
    destination = _init_repo(tmp_path / "legacy-dest")
    service.bind_source("project-b", str(destination))
    attempt = service.start_external_attempt(
        "project-b", "review", 1, "harness", "legacy-base", "legacy-base", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + commit).stdout.strip() == commit
    assert _tree(destination, commit) == tree


# ------------------------------------------------------- b2 get_attempt ledger
def test_get_attempt_present_custody_beats_release_ledgers(service, tmp_path):
    commit = "a" * 40
    tree = "b" * 40
    closure = "c" * 64
    old_digest = "d" * 64
    attempt = _external_attempt(service, "project-a", "review", commit=commit)
    _insert_artifact(service, commit, tree, old_digest,
                     retained_ref="state-db:git-bundle:sha256:" + old_digest)
    _insert_old_release(service, old_digest, commit)
    _insert_custody(service, "project-a", commit, tree, old_digest, closure=closure)
    meta = service.get_attempt(attempt["attempt_id"])["git_artifact"]
    assert meta["custody"] == "platform_git_repo"
    assert meta["legacy_cas_path"] is None and meta["released"] is None
    assert meta["retained_ref"] == custody.closure_ref(closure)
    assert meta["bundle_sha256"] == closure
    assert meta["tree_sha"] == tree and meta["commit_sha"] == commit

    # Also present custody wins even when a new-ledger release row exists (C1).
    commit2 = "e" * 40
    tree2 = "f" * 40
    closure2 = "1" * 64
    attempt2 = _external_attempt(service, "project-a", "review2", commit=commit2)
    _insert_artifact(service, commit2, tree2, closure2)
    _insert_new_release(service, closure2, commit2, tree2)
    _insert_custody(service, "project-a", commit2, tree2, closure2, closure=closure2)
    meta2 = service.get_attempt(attempt2["attempt_id"])["git_artifact"]
    assert meta2["custody"] == "platform_git_repo" and meta2["released"] is None
    assert meta2["retained_ref"] == custody.closure_ref(closure2)


@pytest.mark.parametrize("ledger", ["old", "new"])
def test_get_attempt_released_only_without_present_custody_and_actor_disclosure(
        service, ledger):
    commit = "2" * 40
    tree = "3" * 40
    digest = "4" * 64
    attempt = _external_attempt(service, "project-a", "review", commit=commit)
    if ledger == "old":
        _insert_artifact(service, commit, tree, digest,
                         retained_ref="state-db:git-bundle:sha256:" + digest)
        _insert_old_release(service, digest, commit, actor="old-secret-actor")
    else:
        _insert_artifact(service, commit, tree, digest)
        _insert_new_release(service, digest, commit, tree, actor="new-secret-actor")
    trusted = service.get_attempt(attempt["attempt_id"])["git_artifact"]
    assert trusted["custody"] == "released"
    assert trusted["legacy_cas_path"] is None
    assert trusted["released"]["actor"] in {"old-secret-actor", "new-secret-actor"}
    assert trusted["released"]["released_at"] == NOW
    assert trusted["released"]["rule"].startswith("no-live-consumer")

    service.open_project("project-a")
    public = _public_service(service)
    opened = execute(public, "get_attempt", {"attempt_id": attempt["attempt_id"]})
    public_meta = opened["git_artifact"]
    assert public_meta["custody"] == "released"
    assert public_meta["legacy_cas_path"] is None
    assert set(public_meta["released"]) == {"released_at", "rule"}
    assert "actor" not in public_meta["released"]
    assert "secret-actor" not in json.dumps(opened)


def test_get_attempt_released_from_released_custody_row_without_ledger(service):
    commit = "5" * 40
    tree = "6" * 40
    digest = "7" * 64
    attempt = _external_attempt(service, "project-a", "review", commit=commit)
    _insert_artifact(service, commit, tree, digest)
    _insert_custody(service, "project-a", commit, tree, digest, state="released",
                    released_at=NOW)
    meta = service.get_attempt(attempt["attempt_id"])["git_artifact"]
    assert meta["custody"] == "released"
    assert meta["released"]["released_at"] == NOW


def test_get_attempt_metadata_read_uses_no_git_or_object_store(service, monkeypatch):
    commit = "8" * 40
    tree = "9" * 40
    digest = "a" * 64
    attempt = _external_attempt(service, "project-a", "review", commit=commit)
    _insert_artifact(service, commit, tree, digest)
    _insert_custody(service, "project-a", commit, tree, digest)
    service.open_project("project-a")

    def forbid(*args, **kwargs):
        raise AssertionError("get_attempt must not run Git or read bundle/object bytes")

    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(closed_git, "run", forbid)
    monkeypatch.setattr(closed_git, "transport", forbid)
    monkeypatch.setattr(artifacts, "retained_bundle_bytes", forbid)
    monkeypatch.setattr(artifacts, "load_stored_bundle", forbid)
    trusted = service.get_attempt(attempt["attempt_id"])["git_artifact"]
    public = execute(_public_service(service), "get_attempt",
                     {"attempt_id": attempt["attempt_id"]})["git_artifact"]
    public_released = execute(_public_service(service), "get_attempt",
                              {"attempt_id": attempt["attempt_id"]})
    assert trusted["custody"] == "platform_git_repo"
    assert trusted["retained_ref"] == custody.closure_ref(digest)
    # The untrusted connection sees the public artifact projection: typed
    # closure ref/label and no bytes, no actor.
    assert public["retained_ref"] == custody.closure_ref(digest)
    assert public["custody"] == "platform_git_repo"
    assert public_released["git_artifact"] == public


# ---------------------------------------------------- b3 producer/review input
def test_review_attempt_naming_platform_custody_commit_base(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    destination = _init_repo(tmp_path / "destination")
    service.bind_source("project-a", str(destination))
    # External review attempt naming the custody commit as exact base.
    attempt = service.start_external_attempt(
        "project-a", "review", 1, "harness", "review-base", "review-base", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + commit).stdout.strip() == commit
    # SkillFlow-style reserved attempt base admission also goes through reader 2.
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation (run_id TEXT PRIMARY KEY, "
            "project_id TEXT, base_sha TEXT, released_at TEXT)")
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation_requests (project_id TEXT PRIMARY KEY, "
            "base_sha TEXT, note TEXT)")
    reserved = service.attempts.reserve(
        "project-a", "review2", 1, "fixture", "review-request-base")
    result = service.request_attempt_base(reserved["attempt_id"], commit)
    assert result["base_sha"] == commit
    with sqlite3.connect(service.db.db_path) as raw:
        row = raw.execute("SELECT base_sha FROM run_isolation_requests WHERE project_id=?",
                          (reserved["execution_project_id"],)).fetchone()
    assert row and row[0] == commit


def _review_expected(project_id, attempt_id, artifact, payload=b"review input\n"):
    item = {
        "name": "review.md", "reference": "candidate://synthetic/review.md",
        "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload),
        "content_base64": base64.b64encode(payload).decode(),
    }
    arguments = {"producer": {"project_id": project_id, "attempt_id": attempt_id,
                              "artifact": artifact}, "items": [item]}
    return review_manifest(arguments)


def test_retained_producer_and_review_input_binding_resolve_custody_metadata(
        service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    tree = _tree(producer, commit)
    delivered = _deliver(service, "project-a", commit,
                         _bundle(producer, tmp_path / "b.bundle", commit))
    terminal = _external_attempt(service, "project-a", "review", commit=commit, kind="candidate")

    def forbid(*args, **kwargs):
        raise AssertionError("producer reference integrity must not read bytes or run Git")

    monkeypatch.setattr(artifacts, "retained_bundle_bytes", forbid)
    monkeypatch.setattr(artifacts, "load_stored_bundle", forbid)
    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(closed_git, "run", forbid)
    retained = service.attempts.retained_producer(
        "project-a", terminal["attempt_id"], commit)
    assert retained["artifact_ref"] == commit  # artifact identity stays commit SHA
    assert retained["node_key"] == "review"
    assert retained["tree_sha"] == tree
    assert retained["closure_sha256"] == delivered["closure_sha256"]
    assert retained["retained_ref"] == custody.closure_ref(delivered["closure_sha256"])
    assert retained["custody"] == "platform_git_repo"

    expected = _review_expected("project-a", terminal["attempt_id"], commit)
    # Reference integrity only: the composition binding accepts the platform
    # custody producer without reading bundle bytes or running Git.
    service._check_review_input_binding(
        {"project_id": "project-a", "dependencies": {}}, expected)


def test_review_input_binding_refuses_missing_and_released_references(service, tmp_path):
    # Missing: a terminal external producer claims a commit with no custody or
    # legacy artifact identity at all.
    missing_commit = "b" * 40
    missing_attempt = _external_attempt(
        service, "project-a", "review", commit=missing_commit, kind="candidate")
    with pytest.raises(StateConflict, match="missing"):
        service.attempts.retained_producer(
            "project-a", missing_attempt["attempt_id"], missing_commit)
    with pytest.raises(StateConflict, match="missing"):
        service._check_review_input_binding(
            {"project_id": "project-a", "dependencies": {}},
            _review_expected("project-a", missing_attempt["attempt_id"], missing_commit))

    # Released: a platform custody commit whose row is released refuses the
    # review-input reference without reading bytes.
    producer = _init_repo(tmp_path / "producer-released")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "rel.bundle", commit))
    _mark_released(service, "project-a", commit)
    released_attempt = _external_attempt(
        service, "project-a", "review2", commit=commit, kind="candidate")
    with pytest.raises(StateConflict, match="released"):
        service.attempts.retained_producer(
            "project-a", released_attempt["attempt_id"], commit)
    with pytest.raises(StateConflict, match="released"):
        service._check_review_input_binding(
            {"project_id": "project-a", "dependencies": {}},
            _review_expected("project-a", released_attempt["attempt_id"], commit))


# ---------------------------------------------------------- b4 bundle_bases
def test_bundle_bases_orders_and_reports_parent_edges(service, tmp_path):
    producer = _init_repo(tmp_path / "producer")
    first = _git(producer, "rev-parse", "HEAD").stdout.strip()
    second = _commit_file(producer, "next.txt", "second\n", "second")
    _deliver(service, "project-a", first, _bundle(producer, tmp_path / "first.bundle", first))
    _deliver(service, "project-a", second, _bundle(producer, tmp_path / "second.bundle", second))
    result = execute(service, "bundle_bases", {"project_id": "project-a"})
    assert result["project_id"] == "project-a"
    bases = result["bases"]
    assert [item["commit_sha"] for item in bases] == [second, first]
    assert bases[0]["parents"] == [first]
    assert bases[1]["parents"] == []
    assert bases[0]["tree_sha"] == _tree(producer, second)
    assert bases[1]["tree_sha"] == _tree(producer, first)
    assert all(item["created_at"] for item in bases)
    assert all(set(item) >= {"commit_sha", "tree_sha", "created_at", "parents"} for item in bases)


def test_bundle_bases_bounds_40_isolates_projects_and_empty(service):
    for index in range(45):
        commit = f"{index:040x}"
        tree = f"{index + 1000:040x}"
        digest = hashlib.sha256(f"row-{index}".encode()).hexdigest()
        _insert_custody(
            service, "project-b", commit, tree, digest,
            created_at=f"2026-12-01T00:00:{index:02d}+00:00")
    other_commit = "f" * 39 + "1"
    _insert_custody(
        service, "project-c", other_commit, "e" * 40, "1" * 64,
        created_at="2026-12-31T00:00:00+00:00")
    result = execute(service, "bundle_bases", {"project_id": "project-b"})
    bases = result["bases"]
    assert len(bases) == 40
    # Newest first: index 44 ... index 5.
    assert [item["commit_sha"] for item in bases[:3]] == [f"{44:040x}", f"{43:040x}", f"{42:040x}"]
    assert bases[-1]["commit_sha"] == f"{5:040x}"
    all_commits = {item["commit_sha"] for item in bases}
    assert other_commit not in all_commits
    assert all_commits == {f"{index:040x}" for index in range(5, 45)}
    empty = execute(service, "bundle_bases", {"project_id": "project-empty"})
    assert empty["project_id"] == "project-empty" and empty["bases"] == []


def test_bundle_bases_is_private_authenticated_and_project_scoped(service):
    assert "bundle_bases" in READ_REQUESTS
    assert "bundle_bases" not in PUBLIC_READS
    assert read_visibility("bundle_bases") == "private"
    assert "state_git_custody" in PRIVATE_STATE_TABLES
    assert "state_git_custody_releases" in PRIVATE_STATE_TABLES
    commit = "c" * 40
    _insert_custody(service, "project-a", commit, "d" * 40, "e" * 64)
    service.open_project("project-a")
    public = _public_service(service)
    with pytest.raises(ProjectPrivate):
        execute(public, "bundle_bases", {"project_id": "project-a"})
    with pytest.raises(ProjectPrivate):
        public.bundle_bases("project-a")
    with pytest.raises(ProjectPrivate):
        execute(public, "bundle_bases", {"project_id": "project-not-opened"})
    # Project isolation: B's answer never contains A's custody commit.
    other = execute(service, "bundle_bases", {"project_id": "project-b"})
    assert other["bases"] == []
    own = execute(service, "bundle_bases", {"project_id": "project-a"})
    assert [item["commit_sha"] for item in own["bases"]] == [commit]


def test_driver_guide_documents_full_bundle_delta_and_base_discovery():
    section = GUIDE_SECTIONS["handle-changes-without-inventing-acceptance"]["text"]
    assert section in STATE_DRIVER_GUIDE
    assert "bundle_bases" in section
    assert "Full bundles remain accepted for every project" in section
    assert "A delta bundle is OPTIONAL" in section
    assert "base_commit" in section
    assert "present custody commits" in section
    assert "newest first" in section
    assert "most recent 40" in section
    assert "parent edges" in section
    assert "640 MiB" in section
    assert "platform_git_repo" in section
    assert "state-git:closure:sha256:" in section


# ---------------------------------------------------- b5 flag and legacy paths
def test_feature_flag_default_off_and_old_behavior_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "off-home"))
    assert custody.enabled() is False
    service = StateService(
        StateDatabase(str(tmp_path / "off.sqlite")), actor="test", project_read_trusted=True)
    service.create_project("legacy", "Legacy")
    service.store.add_nodes("legacy", [_node("review"), _node("review2")])
    service.bind_source("legacy", str(_init_repo(tmp_path / "legacy-source")))

    producer = _init_repo(tmp_path / "legacy-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    bundle_path = tmp_path / "legacy.bundle"
    _git(producer, "bundle", "create", str(bundle_path), "HEAD")
    body = json.dumps({
        "status": "candidate", "settled": True, "usable": True, "artifact": commit,
        "git_bundle": {"path": str(bundle_path),
                       "sha256": hashlib.sha256(bundle_path.read_bytes()).hexdigest()},
    }).encode()
    report = tmp_path / "legacy-report.json"
    report.write_bytes(body)
    started = service.start_external_attempt(
        "legacy", "review", 1, "harness", "legacy-ext", "legacy-ext")
    service.report_external_attempt(
        started["attempt_id"], "legacy-obs", 0, started["context_hash"], "candidate",
        str(report), hashlib.sha256(body).hexdigest(), True, commit, "git-sha1")
    meta = service.get_attempt(started["attempt_id"])["git_artifact"]
    assert meta["custody"] == "state_db_fullpack"
    assert meta["retained_ref"] == "state-db:git-bundle:sha256:" + meta["bundle_sha256"]
    # Old-row materialization still works with the flag off.
    destination = _init_repo(tmp_path / "legacy-dest")
    # Bind a fresh receiver project for a materialization into a clean repo.
    service.create_project("receiver", "Receiver")
    service.store.add_nodes("receiver", [_node("review")])
    service.bind_source("receiver", str(destination))
    attempt = service.start_external_attempt(
        "receiver", "review", 1, "harness", "receiver-ext", "receiver-ext", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + commit).stdout.strip() == commit
    assert not (tmp_path / "off-home" / "state-git-custody").exists()
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_git_custody").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM state_git_projects").fetchone()[0] == 0
