"""Candidate 3: readers and materialization for the per-project platform Git custody store.

Covers the frozen reader acceptance criteria:
- b1 project-aware base materialization from the platform repository (present,
  released, missing object, unassigned legacy artifact refusal, foreign/random
  bound-source fallback uniformity including plain source bases, legacy rows);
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


def _ensure_run_isolation_tables(service):
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation (run_id TEXT PRIMARY KEY, "
            "project_id TEXT, base_sha TEXT, released_at TEXT)")
        raw.execute(
            "CREATE TABLE IF NOT EXISTS run_isolation_requests (project_id TEXT PRIMARY KEY, "
            "base_sha TEXT, note TEXT)")


def _legacy_owned_artifact(service, tmp_path, monkeypatch, project_id, node_key, *,
                           attempt_id):
    """Create a genuine old-format artifact row owned by an external attempt."""
    producer = _init_repo(tmp_path / f"{attempt_id}-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    tree = _tree(producer, commit)
    bundle_path = tmp_path / f"{attempt_id}.bundle"
    _git(producer, "bundle", "create", str(bundle_path), "HEAD")
    body = json.dumps({
        "status": "candidate", "settled": True, "usable": True, "artifact": commit,
        "git_bundle": {"path": str(bundle_path),
                       "sha256": hashlib.sha256(bundle_path.read_bytes()).hexdigest()},
    }).encode()
    report = tmp_path / f"{attempt_id}-report.json"
    report.write_bytes(body)
    started = service.start_external_attempt(
        project_id, node_key, 1, "harness", attempt_id, attempt_id)
    monkeypatch.setenv(custody.FEATURE_ENV, "0")
    service.report_external_attempt(
        started["attempt_id"], "obs-" + attempt_id, 0, started["context_hash"],
        "candidate", str(report), hashlib.sha256(body).hexdigest(), True, commit,
        "git-sha1")
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    return commit, tree, producer


def _record_git_commands(monkeypatch):
    recorded = []
    original = subprocess.run

    def spy(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        if isinstance(argv, (list, tuple)):
            recorded.append((tuple(str(item) for item in argv), kwargs.get("cwd")))
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    return recorded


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


def test_materialize_warm_destination_refuses_platform_objects_removed(service, tmp_path):
    producer = _init_repo(tmp_path / "warm-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "warm.bundle", commit))
    destination = _init_repo(tmp_path / "warm-destination")
    service.bind_source("project-a", str(destination))
    first = service.start_external_attempt(
        "project-a", "review", 1, "harness", "warm-1", "warm-1", base_sha=commit)
    assert first["status"] == "running"
    ref = "refs/aitelier/artifacts/" + commit
    assert _git(destination, "rev-parse", ref).stdout.strip() == commit
    platform_repo = custody.project_repo_path("project-a")
    objects = platform_repo / "objects"
    assert any(objects.iterdir()), "promotion must have stored objects in the project repository"
    # Destination is warm; removing every platform object used to be invisible
    # because Git fetch transferred nothing and destination connectivity passed.
    shutil.rmtree(objects, ignore_errors=True)
    (objects / "info").mkdir(parents=True, exist_ok=True)
    (objects / "pack").mkdir(parents=True, exist_ok=True)
    refs_before = _git(destination, "for-each-ref").stdout
    with pytest.raises(StateConflict) as raised:
        service.start_external_attempt(
            "project-a", "review2", 1, "harness", "warm-2", "warm-2", base_sha=commit)
    message = str(raised.value)
    assert commit in message
    assert "missing" in message.lower() or "closure" in message.lower()
    assert _git(destination, "rev-parse", ref).stdout.strip() == commit
    assert _git(destination, "for-each-ref").stdout == refs_before
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_attempts").fetchone()[0] == 1


def test_failed_repeat_fetch_preserves_preexisting_destination_ref(
        service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "failed-fetch-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit,
             _bundle(producer, tmp_path / "failed-fetch.bundle", commit))
    destination = _init_repo(tmp_path / "failed-fetch-destination")
    service.bind_source("project-a", str(destination))
    first = service.start_external_attempt(
        "project-a", "review", 1, "harness", "fetch-1", "fetch-1", base_sha=commit)
    assert first["status"] == "running"
    ref = "refs/aitelier/artifacts/" + commit
    assert _git(destination, "rev-parse", ref).stdout.strip() == commit
    refs_before = _git(destination, "for-each-ref").stdout

    def fail_transport(*args, **kwargs):
        raise RuntimeError("injected transport failure")

    monkeypatch.setattr(closed_git, "transport", fail_transport)
    with pytest.raises(StateConflict) as raised:
        service.start_external_attempt(
            "project-a", "review2", 1, "harness", "fetch-2", "fetch-2", base_sha=commit)
    message = str(raised.value)
    assert commit in message and "materialization failed" in message.lower()
    # The pre-existing destination artifact ref was valid before this failed
    # fetch and must not be deleted by failure cleanup.
    assert _git(destination, "rev-parse", ref).stdout.strip() == commit
    assert _git(destination, "for-each-ref").stdout == refs_before
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_attempts").fetchone()[0] == 1


def test_materialize_refuses_foreign_commit_like_random_40_hex(service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit, _bundle(producer, tmp_path / "b.bundle", commit))
    destination = _init_repo(tmp_path / "destination-b")
    service.bind_source("project-b", str(destination))
    before = _git(destination, "for-each-ref").stdout
    foreign = _external_attempt(service, "project-b", "review")  # no base: just node exists
    # That attempt is active; use another node so both refusals are preflight-only.
    random_sha = "f" * 40
    commands = _record_git_commands(monkeypatch)
    messages, durations, observed = [], [], {}
    for node_key, sha in (("review2", commit), ("review3", random_sha)):
        commands.clear()
        started = time.monotonic()
        with pytest.raises(StateConflict) as raised:
            service.start_external_attempt(
                "project-b", node_key, 1, "harness", "ext-" + node_key,
                "req-" + node_key, base_sha=sha)
        durations.append(time.monotonic() - started)
        messages.append(str(raised.value))
        observed[sha] = [
            (tuple(token.replace(sha, "<sha>") for token in argv), cwd)
            for argv, cwd in commands]
    # Identical Git command/argv set and side-effect class, not merely a timing bound.
    assert observed[commit] == observed[random_sha]
    assert observed[commit], "legacy no-custody path should run identical source verification Git"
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
            "AND event_type='artifact_preflight_failed' ORDER BY seq").fetchall()
        assert len(events) == 2
        payloads = [json.loads(row[0]) for row in events]
        assert payloads[0]["expected"] == commit and payloads[1]["expected"] == random_sha
        assert payloads[0]["actual"].replace(commit, "<sha>") == payloads[1]["actual"].replace(
            random_sha, "<sha>")

    # request_attempt_base in the same legacy no-custody project: foreign and
    # random commits are both accepted and write the same base-request shape
    # with identical Git side effects (never reject foreign while accepting
    # random).
    _ensure_run_isolation_tables(service)
    reserved = [
        service.attempts.reserve("project-b", node_key, 1, "fixture", key)
        for node_key, key in (("review4", "foreign-base"), ("review5", "random-base"))]
    request_observed, results = {}, {}
    for reserved_attempt, sha in zip(reserved, (commit, random_sha)):
        commands.clear()
        result = service.request_attempt_base(reserved_attempt["attempt_id"], sha)
        results[sha] = result
        request_observed[sha] = [
            (tuple(token.replace(sha, "<sha>") for token in argv), cwd)
            for argv, cwd in commands]
        with sqlite3.connect(service.db.db_path) as raw:
            row = raw.execute(
                "SELECT base_sha, note FROM run_isolation_requests WHERE project_id=?",
                (reserved_attempt["execution_project_id"],)).fetchone()
        assert row is not None and row[0] == sha
        assert reserved_attempt["attempt_id"] in row[1]
    assert request_observed[commit] == request_observed[random_sha] == []
    assert results[commit]["base_sha"] == commit
    assert results[random_sha]["base_sha"] == random_sha
    assert results[commit]["status"] == results[random_sha]["status"] == "reserved"


def test_custody_project_foreign_and_random_fall_back_to_source_like_no_custody(
        service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "custody-foreign-producer")
    foreign = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", foreign,
             _bundle(producer, tmp_path / "foreign.bundle", foreign))
    # Make project-c a platform-custody project with an unrelated present row.
    _insert_custody(service, "project-c", "1" * 40, "2" * 40, "3" * 64)
    destination = _init_repo(tmp_path / "destination-c")
    service.bind_source("project-c", str(destination))
    refs_before = _git(destination, "for-each-ref").stdout
    _ensure_run_isolation_tables(service)
    reserved = [
        service.attempts.reserve("project-c", node_key, 1, "fixture", key)
        for node_key, key in (("review4", "custody-foreign-base"),
                              ("review5", "custody-random-base"))]
    commands = _record_git_commands(monkeypatch)
    random_sha = "f" * 40
    messages, observed = [], {}
    for node_key, sha in (("review2", foreign), ("review3", random_sha)):
        commands.clear()
        with pytest.raises(StateConflict) as raised:
            service.start_external_attempt(
                "project-c", node_key, 1, "harness", "ext-c-" + node_key,
                "req-c-" + node_key, base_sha=sha)
        observed[sha] = [
            (tuple(token.replace(sha, "<sha>") for token in argv), cwd)
            for argv, cwd in commands]
        messages.append(str(raised.value).replace(sha, "<sha>"))
    # Identical bound-source rev-parse command/argv set and cwd, not merely a
    # timing bound: foreign and random absent commits are indistinguishable.
    assert observed[foreign] == observed[random_sha]
    assert observed[foreign], "fallback must run bound source rev-parse validation"
    assert any("rev-parse" in argv and "--verify" in argv for argv, _ in observed[foreign])
    assert messages == ["expected Git artifact <sha>; actual None"] * 2
    assert _git(destination, "for-each-ref").stdout == refs_before
    with service.store.transaction() as conn:
        assert conn.execute(
            "SELECT count(*) FROM state_attempts WHERE project_id='project-c'"
        ).fetchone()[0] == 2  # only the two reserved attempts; no external created
        events = conn.execute(
            "SELECT payload_json FROM state_events WHERE project_id='project-c' "
            "AND event_type='artifact_preflight_failed' ORDER BY seq").fetchall()
        assert len(events) == 2
        payloads = [json.loads(row[0]) for row in events]
        assert payloads[0]["expected"] == foreign and payloads[1]["expected"] == random_sha
        assert payloads[0]["actual"].replace(foreign, "<sha>") == payloads[1]["actual"].replace(
            random_sha, "<sha>")

    # candidate_only request_attempt_base accepts both with no source check/Git
    # side effects and an identical base-request row shape, matching a no-custody
    # project even though project-c has a present custody row.
    request_observed, results, rows = {}, {}, {}
    for reserved_attempt, sha in zip(reserved, (foreign, random_sha)):
        commands.clear()
        result = service.request_attempt_base(reserved_attempt["attempt_id"], sha)
        results[sha] = result
        request_observed[sha] = [
            (tuple(token.replace(sha, "<sha>") for token in argv), cwd)
            for argv, cwd in commands]
        with sqlite3.connect(service.db.db_path) as raw:
            row = raw.execute(
                "SELECT base_sha, note FROM run_isolation_requests WHERE project_id=?",
                (reserved_attempt["execution_project_id"],)).fetchone()
        assert row is not None and row[0] == sha
        assert reserved_attempt["attempt_id"] in row[1]
        rows[sha] = (row[0].replace(sha, "<sha>"),
                     row[1].replace(reserved_attempt["attempt_id"], "<attempt>"))
    assert request_observed[foreign] == request_observed[random_sha] == []
    assert results[foreign]["base_sha"] == foreign
    assert results[random_sha]["base_sha"] == random_sha
    assert results[foreign]["status"] == results[random_sha]["status"] == "reserved"
    assert rows[foreign] == rows[random_sha]


def test_source_only_base_before_and_after_first_custody_row(service, tmp_path, monkeypatch):
    source = _init_repo(tmp_path / "source")
    head = _git(source, "rev-parse", "HEAD").stdout.strip()
    service.bind_source("project-a", str(source))
    _ensure_run_isolation_tables(service)
    commands = _record_git_commands(monkeypatch)
    commands.clear()
    before = service.start_external_attempt(
        "project-a", "review2", 1, "harness", "ext-before", "req-before", base_sha=head)
    before_commands = list(commands)
    assert before["status"] == "running"

    producer = _init_repo(tmp_path / "producer", name="other.txt")
    candidate = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", candidate,
             _bundle(producer, tmp_path / "c.bundle", candidate))
    assert _custody_row(service, "project-a", candidate) is not None
    assert _custody_row(service, "project-a", head) is None

    refs_before = _git(source, "for-each-ref").stdout
    commands.clear()
    after = service.start_external_attempt(
        "project-a", "review3", 1, "harness", "ext-after", "req-after", base_sha=head)
    after_commands = list(commands)
    assert after["status"] == "running"
    # The plain source commit never became custody: no custody row/ref was
    # created for it and the bound source repo was not modified.
    assert _custody_row(service, "project-a", head) is None
    assert _git(source, "show-ref", "--verify",
                "refs/aitelier/artifacts/" + head, check=False).returncode != 0
    assert _git(source, "for-each-ref").stdout == refs_before
    platform_repo = custody.project_repo_path("project-a")
    assert _git(platform_repo, "show-ref", "--verify",
                custody.custody_ref(head), check=False).returncode != 0
    for observed in (before_commands, after_commands):
        assert observed, "bound source rev-parse validation must run"
        assert any("rev-parse" in argv and "--verify" in argv
                   and head + "^{commit}" in argv for argv, _ in observed)
        assert all("fetch" not in argv for argv, _ in observed)


def test_custody_project_foreign_commit_present_in_bound_source_accepted(
        service, tmp_path, monkeypatch):
    producer = _init_repo(tmp_path / "source-present-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", commit,
             _bundle(producer, tmp_path / "present.bundle", commit))
    # project-c is a custody project (unrelated present row) whose bound source
    # repo actually contains project-a's commit: source rev-parse accepts it.
    _insert_custody(service, "project-c", "1" * 40, "2" * 40, "3" * 64)
    service.bind_source("project-c", str(producer))
    refs_before = _git(producer, "for-each-ref").stdout
    commands = _record_git_commands(monkeypatch)
    commands.clear()
    attempt = service.start_external_attempt(
        "project-c", "review", 1, "harness", "ext-source-present",
        "req-source-present", base_sha=commit)
    observed = list(commands)
    assert attempt["status"] == "running"
    assert any("rev-parse" in argv and "--verify" in argv
               and commit + "^{commit}" in argv for argv, _ in observed)
    assert all("fetch" not in argv for argv, _ in observed)
    assert _git(producer, "for-each-ref").stdout == refs_before
    assert _git(producer, "show-ref", "--verify",
                "refs/aitelier/artifacts/" + commit, check=False).returncode != 0


def test_legacy_old_artifact_row_still_materializes(service, tmp_path, monkeypatch):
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
    # Produce the old-format row through the flag-off path, then re-enable
    # platform custody: a legacy row must stay materializable by readers.
    monkeypatch.setenv(custody.FEATURE_ENV, "0")
    service.report_external_attempt(
        started["attempt_id"], "obs-old", 0, started["context_hash"], "candidate",
        str(report), hashlib.sha256(body).hexdigest(), True, commit, "git-sha1")
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    # No platform custody row exists; the old artifact row materializes as before.
    assert _custody_row(service, "project-a", commit) is None
    destination = _init_repo(tmp_path / "legacy-dest")
    service.bind_source("project-b", str(destination))
    attempt = service.start_external_attempt(
        "project-b", "review", 1, "harness", "legacy-base", "legacy-base", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse", "refs/aitelier/artifacts/" + commit).stdout.strip() == commit
    assert _tree(destination, commit) == tree


def test_orphan_legacy_artifact_with_no_owner_is_not_materializable(service, tmp_path):
    producer = _init_repo(tmp_path / "orphan-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    tree = _tree(producer, commit)
    bundle = _bundle(producer, tmp_path / "orphan.bundle", commit)
    raw = Path(bundle["path"]).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == bundle["sha256"]
    # A valid legacy inline artifact row owned by no attempt and with no custody
    # row anywhere: stored bytes exist, but no project may import it.
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit, tree, digest, artifacts.typed_ref(digest), raw, NOW))
    destination = _init_repo(tmp_path / "orphan-destination")
    service.bind_source("project-b", str(destination))
    before = _git(destination, "for-each-ref").stdout
    with pytest.raises(StateConflict) as raised:
        artifacts.materialize_candidate(service.store, commit, str(destination))
    assert str(raised.value) == f"expected Git artifact {commit}; actual None"
    assert _git(destination, "for-each-ref").stdout == before
    with pytest.raises(StateConflict) as raised_service:
        service.start_external_attempt(
            "project-b", "review", 1, "harness", "orphan-ext", "orphan-ext",
            base_sha=commit)
    assert str(raised_service.value) == f"expected Git artifact {commit}; actual None"
    assert _git(destination, "for-each-ref").stdout == before
    with service.store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state_attempts").fetchone()[0] == 0


def test_foreign_custody_candidate_is_indistinguishable_from_random(
        service, tmp_path, monkeypatch):
    """Reviewer probe (c3/test_q5_foreign_owned.py): project-c delivers a
    custody candidate via the writer, creating a present project-c row and an
    owning attempt there.  project-a asking for that commit must get the same
    plan and bound-source refusal as a random absent 40-hex commit."""
    from core.state_git_custody_reads import materialize_project_base, resolve_base_plan
    producer = _init_repo(tmp_path / "c-producer")
    commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    bundle = tmp_path / "c.bundle"
    _git(producer, "bundle", "create", str(bundle), "HEAD")
    body = json.dumps({
        "status": "candidate", "settled": True, "usable": True, "artifact": commit,
        "git_bundle": {"path": str(bundle),
                       "sha256": hashlib.sha256(bundle.read_bytes()).hexdigest()},
    }).encode()
    report = tmp_path / "c-report.json"
    report.write_bytes(body)
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    started = service.start_external_attempt(
        "project-c", "review", 1, "harness", "c-att", "c-att")
    service.report_external_attempt(
        started["attempt_id"], "obs-c", 0, started["context_hash"], "candidate",
        str(report), hashlib.sha256(body).hexdigest(), True, commit, "git-sha1")
    custody_row = _custody_row(service, "project-c", commit)
    assert custody_row is not None and custody_row["state"] == "present"
    foreign_digests = {custody_row["bundle_sha256"], custody_row["closure_sha256"]}
    with service.store.transaction() as conn:
        owning = conn.execute(
            "SELECT project_id FROM state_attempts WHERE artifact_ref=?",
            (commit,)).fetchall()
    assert {row["project_id"] for row in owning} == {"project-c"}

    destination = _init_repo(tmp_path / "a-source", name="a.txt")
    service.bind_source("project-a", str(destination))
    _ensure_run_isolation_tables(service)
    random_sha = "f" * 40
    plans = {
        commit: resolve_base_plan(service.store, "project-a", commit),
        random_sha: resolve_base_plan(service.store, "project-a", random_sha),
    }
    assert plans[commit] == plans[random_sha] == {"kind": "legacy_unknown"}
    assert materialize_project_base(
        service.store, "project-a", commit, str(destination)) is None
    assert materialize_project_base(
        service.store, "project-a", random_sha, str(destination)) is None
    for digest in foreign_digests:
        assert digest not in json.dumps(plans, default=str)

    refs_before = _git(destination, "for-each-ref").stdout
    commands = _record_git_commands(monkeypatch)
    messages = {}
    for node_key, sha in (("review2", commit), ("review3", random_sha)):
        commands.clear()
        with pytest.raises(StateConflict) as raised:
            service.start_external_attempt(
                "project-a", node_key, 1, "harness", "a-" + node_key,
                "a-" + node_key, base_sha=sha)
        raw = str(raised.value)
        assert raw == f"expected Git artifact {sha}; actual None"
        for digest in foreign_digests:
            assert digest not in raw
        assert any("rev-parse" in argv and "--verify" in argv
                   and sha + "^{commit}" in argv for argv, _ in commands)
        messages[sha] = raw.replace(sha, "<sha>")
    assert messages[commit] == messages[random_sha] == (
        "expected Git artifact <sha>; actual None")
    assert _git(destination, "for-each-ref").stdout == refs_before
    with service.store.transaction() as conn:
        assert conn.execute(
            "SELECT count(*) FROM state_attempts WHERE project_id='project-a'"
        ).fetchone()[0] == 0


def test_local_owned_legacy_resolves_despite_foreign_custody_row(
        service, tmp_path, monkeypatch):
    from core.state_git_custody_reads import materialize_project_base, resolve_base_plan
    destination = _init_repo(tmp_path / "legacy-owner-destination")
    service.bind_source("project-a", str(destination))
    commit, tree, _producer = _legacy_owned_artifact(
        service, tmp_path, monkeypatch, "project-a", "review",
        attempt_id="foreign-legacy-owner")
    assert _custody_row(service, "project-a", commit) is None
    with service.store.transaction() as conn:
        digest = conn.execute(
            "SELECT bundle_sha256 FROM state_git_artifacts WHERE commit_sha=?",
            (commit,)).fetchone()["bundle_sha256"]
    # Another project has a present custody row for the same commit; the
    # requesting project's locally owned legacy artifact still resolves legacy.
    _insert_custody(service, "project-c", commit, tree, digest)
    assert _custody_row(service, "project-c", commit)["state"] == "present"
    assert resolve_base_plan(service.store, "project-a", commit) == {"kind": "legacy"}
    assert materialize_project_base(
        service.store, "project-a", commit, str(destination)) is None
    attempt = service.start_external_attempt(
        "project-a", "review2", 1, "harness", "foreign-legacy-base",
        "foreign-legacy-base", base_sha=commit)
    assert attempt["status"] == "running"
    assert _git(destination, "rev-parse",
                "refs/aitelier/artifacts/" + commit).stdout.strip() == commit
    assert _tree(destination, commit) == tree
    assert not custody.project_repo_path("project-c").exists()


def test_resolve_base_plan_ownership_scope_and_existing_precedence(
        service, tmp_path, monkeypatch):
    from core.state_git_custody_reads import resolve_base_plan
    # A same-project released custody row still refuses as released even when
    # a legacy artifact row is locally owned.
    released_commit = "6" * 40
    released_tree = "7" * 40
    released_digest = "8" * 64
    _external_attempt(service, "project-a", "review", commit=released_commit)
    _insert_artifact(service, released_commit, released_tree, released_digest)
    _insert_custody(service, "project-a", released_commit, released_tree,
                    released_digest, state="released", released_at=NOW)
    with pytest.raises(StateConflict) as released_refusal:
        resolve_base_plan(service.store, "project-a", released_commit)
    assert released_commit in str(released_refusal.value)
    assert "released" in str(released_refusal.value).lower()

    # A malformed same-project custody row keeps its malformed refusal.
    malformed_commit = "5" * 40
    with sqlite3.connect(service.db.db_path) as raw:
        raw.execute("PRAGMA ignore_check_constraints=ON")
        raw.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("project-a", malformed_commit, "4" * 40, "3" * 64, "3" * 64,
             "bootstrap", None, custody.custody_ref(malformed_commit),
             "unknown", NOW, None))
    with pytest.raises(StateConflict) as malformed_refusal:
        resolve_base_plan(service.store, "project-a", malformed_commit)
    assert "malformed" in str(malformed_refusal.value)

    # A foreign-only custody row with no local owning attempt stays
    # indistinguishable from a random absent 40-hex commit.
    foreign_commit = "9" * 40
    _insert_custody(service, "project-c", foreign_commit, "a" * 40, "b" * 64)
    assert resolve_base_plan(service.store, "project-a", foreign_commit) == {
        "kind": "legacy_unknown"}
    assert resolve_base_plan(service.store, "project-a", "f" * 40) == {
        "kind": "legacy_unknown"}

    # An unowned legacy artifact with no custody row anywhere keeps the
    # uniform missing refusal.
    unowned_commit = "1" * 40
    _insert_artifact(service, unowned_commit, "2" * 40, "3" * 64)
    with pytest.raises(StateConflict) as unowned_refusal:
        resolve_base_plan(service.store, "project-a", unowned_commit)
    assert str(unowned_refusal.value) == (
        f"expected Git artifact {unowned_commit}; actual None")

    # An unowned legacy artifact alongside a foreign custody row keeps the
    # existing foreign fallback rather than the missing refusal.
    unowned_foreign = "b" * 40
    _insert_artifact(service, unowned_foreign, "c" * 40, "d" * 64)
    _insert_custody(service, "project-c", unowned_foreign, "c" * 40, "d" * 64)
    assert resolve_base_plan(service.store, "project-a", unowned_foreign) == {
        "kind": "legacy_unknown"}

    # A legacy artifact owned only by another project's attempt is not locally
    # owned: once a foreign custody row exists the ownership check is scoped to
    # the requesting project, not global.
    foreign_owned_commit, foreign_tree, _producer = _legacy_owned_artifact(
        service, tmp_path, monkeypatch, "project-c", "review2",
        attempt_id="foreign-owned-legacy")
    with service.store.transaction() as conn:
        foreign_owned_digest = conn.execute(
            "SELECT bundle_sha256 FROM state_git_artifacts WHERE commit_sha=?",
            (foreign_owned_commit,)).fetchone()["bundle_sha256"]
        assert {row["project_id"] for row in conn.execute(
            "SELECT project_id FROM state_attempts WHERE artifact_ref=?",
            (foreign_owned_commit,)).fetchall()} == {"project-c"}
    # No custody row anywhere: existing global ownership behavior is unchanged.
    assert resolve_base_plan(service.store, "project-a", foreign_owned_commit) == {
        "kind": "legacy"}
    _insert_custody(service, "project-c", foreign_owned_commit, foreign_tree,
                    foreign_owned_digest)
    assert resolve_base_plan(service.store, "project-a", foreign_owned_commit) == {
        "kind": "legacy_unknown"}

    # An owned attempt whose artifact row is missing still resolves as legacy in
    # the requesting project, with or without a foreign custody row.
    owned_missing = "4" * 40
    _external_attempt(service, "project-a", "review2", commit=owned_missing)
    assert resolve_base_plan(service.store, "project-a", owned_missing) == {
        "kind": "legacy"}
    _insert_custody(service, "project-c", owned_missing, "e" * 40, "f" * 64)
    assert resolve_base_plan(service.store, "project-a", owned_missing) == {
        "kind": "legacy"}

    # With NO custody row anywhere, an attempt-only owner in another project
    # keeps main's existing global owned check (resolves legacy for any caller).
    global_owned = "c" * 40
    _external_attempt(service, "project-c", "review3", commit=global_owned)
    assert resolve_base_plan(service.store, "project-a", global_owned) == {
        "kind": "legacy"}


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


def test_get_attempt_public_coexistence_and_effective_projection_boundary(
        service, tmp_path):
    from core import state_privacy
    # Present custody row + old typed artifact row + old release ledger.
    commit_old = "a" * 40
    tree_old = "b" * 40
    closure_old = "c" * 64
    old_digest = "d" * 64
    attempt_old = _external_attempt(service, "project-a", "review", commit=commit_old)
    _insert_artifact(service, commit_old, tree_old, old_digest,
                     retained_ref="state-db:git-bundle:sha256:" + old_digest)
    _insert_old_release(service, old_digest, commit_old, actor="old-hidden-actor")
    _insert_custody(service, "project-a", commit_old, tree_old, old_digest, closure=closure_old)

    # Present custody row + new release ledger.
    commit_new = "e" * 40
    tree_new = "f" * 40
    closure_new = "1" * 64
    attempt_new = _external_attempt(service, "project-a", "review2", commit=commit_new)
    _insert_artifact(service, commit_new, tree_new, closure_new)
    _insert_new_release(service, closure_new, commit_new, tree_new,
                        actor="new-hidden-actor")
    _insert_custody(service, "project-a", commit_new, tree_new, closure_new,
                    closure=closure_new)

    # No present custody row: released custody row + new ledger must still
    # answer released publicly with only {released_at, rule}.
    commit_rel = "2" * 40
    tree_rel = "3" * 40
    closure_rel = "4" * 64
    attempt_rel = _external_attempt(service, "project-a", "review3", commit=commit_rel)
    _insert_artifact(service, commit_rel, tree_rel, closure_rel)
    _insert_custody(service, "project-a", commit_rel, tree_rel, closure_rel,
                    closure=closure_rel, state="released", released_at=NOW)
    _insert_new_release(service, closure_rel, commit_rel, tree_rel,
                        actor="released-hidden-actor", rule="custody-rule@3")

    # A real promoted platform row works publicly (present, then released).
    producer = _init_repo(tmp_path / "pub-producer")
    live_commit = _git(producer, "rev-parse", "HEAD").stdout.strip()
    live_tree = _tree(producer, live_commit)
    delivered = _deliver(service, "project-a", live_commit,
                         _bundle(producer, tmp_path / "pub.bundle", live_commit))
    attempt_live = _external_attempt(service, "project-a", "review4",
                                     commit=live_commit)

    service.open_project("project-a")
    public = _public_service(service)
    for attempt_id, commit, tree, closure in (
            (attempt_old["attempt_id"], commit_old, tree_old, closure_old),
            (attempt_new["attempt_id"], commit_new, tree_new, closure_new)):
        opened = execute(public, "get_attempt", {"attempt_id": attempt_id})
        meta = opened["git_artifact"]
        assert meta["custody"] == "platform_git_repo"
        assert meta["legacy_cas_path"] is None and meta["released"] is None
        assert meta["retained_ref"] == custody.closure_ref(closure)
        assert meta["bundle_sha256"] == closure
        assert meta["tree_sha"] == tree and meta["commit_sha"] == commit
    assert "hidden-actor" not in json.dumps(
        [execute(public, "get_attempt", {"attempt_id": a["attempt_id"]})
         for a in (attempt_old, attempt_new, attempt_rel, attempt_live)])

    released_public = execute(public, "get_attempt",
                              {"attempt_id": attempt_rel["attempt_id"]})["git_artifact"]
    assert released_public["custody"] == "released"
    assert set(released_public["released"]) == {"released_at", "rule"}
    assert released_public["released"]["rule"] == "custody-rule@3"

    live_public = execute(public, "get_attempt",
                          {"attempt_id": attempt_live["attempt_id"]})["git_artifact"]
    assert live_public["custody"] == "platform_git_repo"
    assert live_public["retained_ref"] == custody.closure_ref(delivered["closure_sha256"])
    assert live_public["tree_sha"] == live_tree
    _mark_released(service, "project-a", live_commit, actor="live-hidden-actor")
    live_released = execute(public, "get_attempt",
                            {"attempt_id": attempt_live["attempt_id"]})["git_artifact"]
    assert live_released["custody"] == "released"
    assert set(live_released["released"]) == {"released_at", "rule"}
    assert "live-hidden-actor" not in json.dumps(live_released)

    # Privacy: the custody tables stay refused by direct table name on an
    # untrusted connection; the derived projection carries no actor or custody
    # table columns.
    for table in ("state_git_custody", "state_git_custody_releases"):
        with pytest.raises(ProjectPrivate):
            with public.store.transaction() as conn:
                conn.execute(f"SELECT * FROM {table}").fetchall()
    with public.store.transaction() as conn:
        rows = [dict(row) for row in conn.execute(
            f"SELECT * FROM {state_privacy.ARTIFACT_EFFECTIVE_PROJECTION}").fetchall()]
    assert rows, "opened project attempts must have an effective projection row"
    assert all(set(row) == set(state_privacy.ARTIFACT_EFFECTIVE_COLUMNS) for row in rows)
    assert "hidden-actor" not in json.dumps(rows)
    assert not ({"state_git_custody", "state_git_custody_releases"}
                & set(state_privacy.PROJECTIONS))


def test_effective_custody_projection_same_project_semantics_and_indexed_exists(service):
    """The effective custody projection keeps same-project attempt semantics and
    probes state_attempts through the indexed artifact_ref EXISTS lookup, not a
    correlated IN that rescans every attempt of the project per custody row."""
    from core import state_privacy

    same_project = "a" * 40
    shared = "b" * 40
    no_attempt = "c" * 40
    unopened = "d" * 40
    unopened_ref = "e" * 40
    repeated = "f" * 40
    released_commit = "1" * 40

    _external_attempt(service, "project-a", "review", commit=same_project)
    _insert_custody(service, "project-a", same_project, "2" * 40, "3" * 64)

    # project-a and project-b both have a custody row for this commit, while
    # only project-a's attempt references it: same-project semantics project
    # only project-a's row, even though both projects are opened.
    _external_attempt(service, "project-a", "review2", commit=shared)
    _insert_custody(service, "project-a", shared, "4" * 40, "5" * 64)
    _insert_custody(service, "project-b", shared, "6" * 40, "7" * 64)

    # No attempt anywhere references this custody row.
    _insert_custody(service, "project-a", no_attempt, "8" * 40, "9" * 64)

    # Custody row and attempt both belong to an unopened project.
    _external_attempt(service, "project-c", "review", commit=unopened)
    _insert_custody(service, "project-c", unopened, "0" * 40, "1" * 64)

    # Opened project-a owns the custody row, but only unopened project-c's
    # attempt references the commit: the same-project probe excludes it.
    _external_attempt(service, "project-c", "review2", commit=unopened_ref)
    _insert_custody(service, "project-a", unopened_ref, "a" * 40, "b" * 64)

    # Two attempts of the same project reference one custody commit; the row
    # appears once, not once per referencing attempt.
    _external_attempt(service, "project-a", "review3", commit=repeated)
    _external_attempt(service, "project-a", "review4", commit=repeated)
    _insert_custody(service, "project-a", repeated, "c" * 40, "d" * 64)

    # Released custody row of an opened project with a same-project attempt.
    _external_attempt(service, "project-b", "review", commit=released_commit)
    _insert_custody(service, "project-b", released_commit, "e" * 40, "f" * 64,
                    state="released", released_at=NOW)

    service.open_project("project-a")
    service.open_project("project-b")
    public = _public_service(service)
    with public.store.transaction() as conn:
        projected = [tuple(row) for row in conn.execute(
            "SELECT project_id, commit_sha, tree_sha, closure_sha256, released_at "
            f"FROM {state_privacy.ARTIFACT_EFFECTIVE_PROJECTION}").fetchall()]
    assert sorted(projected) == sorted([
        ("project-a", same_project, "2" * 40, "3" * 64, None),
        ("project-a", shared, "4" * 40, "5" * 64, None),
        ("project-a", repeated, "c" * 40, "d" * 64, None),
        ("project-b", released_commit, "e" * 40, "f" * 64, NOW),
    ])

    # Deterministic plan witness: capture the exact CREATE TEMP TABLE statement
    # _arm executes and assert its plan probes state_attempts through
    # state_attempts_artifact_ref with no correlated rescan.
    statements = []
    raw = sqlite3.connect(service.db.db_path)
    try:
        raw.set_trace_callback(statements.append)
        state_privacy._arm(raw, None)
    finally:
        raw.close()
    creates = [sql for sql in statements
               if state_privacy.ARTIFACT_EFFECTIVE_PROJECTION in sql
               and sql.lstrip().upper().startswith("CREATE")]
    assert len(creates) == 1
    probe = sqlite3.connect(service.db.db_path)
    try:
        plan = [row[3] for row in probe.execute("EXPLAIN QUERY PLAN " + creates[0])]
    finally:
        probe.close()
    plan_text = "\n".join(plan)
    assert any("state_attempts_artifact_ref" in detail for detail in plan), plan_text
    assert not any("state_attempts_node" in detail for detail in plan), plan_text
    assert not any("CORRELATED LIST SUBQUERY" in detail.upper()
                   for detail in plan), plan_text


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


def test_producer_identity_refuses_typed_platform_reference_without_custody_row(
        service, tmp_path):
    from core.state_git_custody_reads import producer_artifact_identity
    commit = "a" * 40
    tree = "b" * 40
    closure = "c" * 64
    attempt = _external_attempt(service, "project-a", "review",
                                commit=commit, kind="candidate")
    _insert_artifact(service, commit, tree, closure,
                     retained_ref=custody.closure_ref(closure))
    # No state_git_custody row exists anywhere: an artifact row carrying a
    # typed state-git closure reference is not enough to claim platform custody.
    with service.store.transaction() as conn:
        with pytest.raises(StateConflict, match="missing"):
            producer_artifact_identity(conn, "project-a", commit, trusted=True)
    with pytest.raises(StateConflict, match="missing"):
        service.attempts.retained_producer("project-a", attempt["attempt_id"], commit)
    service.open_project("project-a")
    public = _public_service(service)
    with pytest.raises(StateConflict, match="missing"):
        with public.store.transaction() as conn:
            producer_artifact_identity(conn, "project-a", commit, trusted=False)

    # Legacy fallback is restricted to genuine legacy retained_ref shapes.
    unrecognized_commit = "d" * 40
    _insert_artifact(service, unrecognized_commit, tree, closure,
                     retained_ref="refs/vault/unrecognized")
    with service.store.transaction() as conn:
        with pytest.raises(StateConflict, match="unrecognized"):
            producer_artifact_identity(
                conn, "project-a", unrecognized_commit, trusted=True)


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
    assert bases[0]["parents_available"] is True
    assert bases[1]["parents_available"] is True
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
    assert all(item["parents"] is None and item["parents_available"] is False
               for item in bases)
    empty = execute(service, "bundle_bases", {"project_id": "project-empty"})
    assert empty["project_id"] == "project-empty" and empty["bases"] == []


def test_bundle_bases_unavailable_repo_and_commit_never_invent_parent_edges(
        service, tmp_path):
    # No platform repository exists for project-b: declared base_commit_sha is
    # metadata, never substituted for a verified Git parent edge.
    commit_no_repo = "a" * 40
    declared_base = "b" * 40
    _insert_custody(service, "project-b", commit_no_repo, "c" * 40, "d" * 64,
                    base_commit=declared_base)
    no_repo = execute(service, "bundle_bases", {"project_id": "project-b"})
    assert len(no_repo["bases"]) == 1
    entry = no_repo["bases"][0]
    assert entry["parents"] is None and entry["parents_available"] is False
    assert entry["base_commit_sha"] == declared_base
    assert entry["parents"] != [declared_base]

    # In an existing platform repository, a commit present in Git exposes its
    # verified parent edges while an unavailable commit reports null metadata.
    producer = _init_repo(tmp_path / "compare-parents-producer")
    real = _git(producer, "rev-parse", "HEAD").stdout.strip()
    _deliver(service, "project-a", real,
             _bundle(producer, tmp_path / "compare.bundle", real))
    missing_commit = "e" * 40
    _insert_custody(service, "project-a", missing_commit, "f" * 40, "1" * 64,
                    base_commit=real, created_at="2027-01-01T00:00:00+00:00")
    mixed = execute(service, "bundle_bases", {"project_id": "project-a"})
    entries = {item["commit_sha"]: item for item in mixed["bases"]}
    assert entries[real]["parents_available"] is True
    assert entries[real]["parents"] == []
    assert entries[missing_commit]["parents"] is None
    assert entries[missing_commit]["parents_available"] is False
    assert entries[missing_commit]["base_commit_sha"] == real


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
    assert "parents_available" in section
    assert "never an invented edge" in section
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
