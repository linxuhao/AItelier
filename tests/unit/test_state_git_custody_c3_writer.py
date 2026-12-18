"""Candidate 3: default-off writer switch for platform Git candidate custody.

Covers the frozen acceptance contract c1-c5 of the writer switch in
``report_external_attempt`` (design sections 3.1, 3.2, 5.1 item 1 and 8.1/8.3):

* c1: flag off keeps the existing State DB bundle path with zero custody rows or
  project-repository files; flag on delivers a git-sha1 candidate through the
  quarantine intake path with a present custody row, the typed closure ref and
  no inline/DB bundle payload, committing the observation/version/event
  atomically with the custody row.
* c2: full bundles are accepted with present custody commits and store only
  objects the project repository lacks; delta descriptors validate a present
  same-project base and accept deltas within the shared cap; a no-prerequisite
  delta is treated as full; foreign/released/unknown/malformed bases refuse with
  the uniform C1 message before Git; released re-delivery refuses
  ``commit_released`` with no bytes returned or side effects; a migrated legacy
  artifact row keeps its historical digest/reference untouched.
* c3: the writer never holds the State SQLite write lock across payload copy,
  verification, hashing or packing; the final short transaction runs under the
  project repository exclusive lock (after the quarantine flock); the measured
  final write hold on a near-real-size (500 MiB) fixture stays below the 10 s
  writer budget.
* c4: observation authorization/preconditions are checked inside the same final
  transaction that commits the artifact/custody rows; failed final transaction
  and failed post-commit cleanup are covered; a present custody row never exists
  without its committed observation/event and an orphan final ref is swept.
* c5: the feature flag remains default-off.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

from core import closed_git, datadir, state_external
from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core import state_git_custody_writer as writer
from core import state_git_artifacts as artifacts
from core.state_database import StateDatabase
from core.state_graph import StateConflict, StateGraphError, now
from core.state_service import StateService

MIB = 1024 * 1024


# ------------------------------------------------------------------- git
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-c3-home", LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull, GIT_TERMINAL_PROMPT="0")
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


def _git(repo, *args, input=None, check=True, env_extra=None, timeout=600):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True,
        text=True, env=_git_env(env_extra), check=False, timeout=timeout)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr[-500:]}")
    return result


def _init_repo(path, *, compression=None):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Custody Test")
    _git(path, "config", "user.email", "custody-test@example.invalid")
    if compression is not None:
        _git(path, "config", "core.compression", str(compression))
        _git(path, "config", "pack.compression", str(compression))
    return path


def _commit(repo, message, files=None, *, large=None):
    files = files or {}
    for name, data in files.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
    if large is not None:
        name, size = large
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        chunk = 1 * MIB
        remaining = size
        with open(path, "wb") as fh:
            while remaining > 0:
                take = min(chunk, remaining)
                fh.write(os.urandom(take))
                remaining -= take
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env_extra=_commit_env())
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _bundle(repo, path, *revs):
    path = Path(path)
    temp_refs = []
    args = []
    for rev in revs:
        if (isinstance(rev, str) and len(rev) == 40
                and all(ch in "0123456789abcdef" for ch in rev)):
            ref = f"refs/test-bundle/{rev}"
            _git(repo, "update-ref", ref, rev)
            temp_refs.append(ref)
            args.append(ref)
        else:
            args.append(rev)
    try:
        _git(repo, "bundle", "create", str(path), *args, timeout=900)
    finally:
        for ref in temp_refs:
            _git(repo, "update-ref", "-d", ref, check=False)
    raw_size = path.stat().st_size
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 * MIB)
            if not chunk:
                break
            digest.update(chunk)
    return {"path": str(path), "sha256": digest.hexdigest(), "size": raw_size}


def _descriptor(bundle, base=None):
    descriptor = {"path": bundle["path"], "sha256": bundle["sha256"]}
    if base is not None:
        descriptor["base_commit"] = base
    return descriptor


def _tree(repo, commit):
    return _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()


# ---------------------------------------------------------------- service
def _node_spec(key):
    return {
        "key": key, "goal": "Deliver " + key, "dependencies": [],
        "acceptance": [
            {"id": "behaviour", "kind": "test",
             "description": "Required actual behaviour passes"},
            {"id": "review", "kind": "review",
             "description": "Subagent independently reviews the artifact"},
        ],
    }


def _service(root, *, projects=("project-a",), nodes=("node-a", "node-b", "node-c"),
             driver_id=None, actor="custody-test"):
    service = StateService(
        StateDatabase(str(root / "state.sqlite")), actor=actor,
        project_read_trusted=True, driver_id=driver_id)
    for project_id in projects:
        service.create_project(project_id, "Project " + project_id)
        service.store.add_nodes(project_id, [_node_spec(node) for node in nodes])
    return service


def _start(service, project_id="project-a", node="node-a"):
    return service.start_external_attempt(
        project_id, node, 1, "fixture", node, "request-" + node)


def _report_file(tmp_path, attempt, commit, descriptor, *, name="report.json"):
    body = json.dumps({
        "attempt": attempt["attempt_id"], "status": "candidate",
        "settled": True, "usable": True, "artifact": commit,
        "git_bundle": descriptor,
    }, sort_keys=True).encode()
    path = tmp_path / name
    path.write_bytes(body)
    return str(path), hashlib.sha256(body).hexdigest()


def _report(service, attempt, tmp_path, commit, descriptor, *, obs="done",
            name="report.json", expected_status="candidate", expected_version=None,
            artifact_kind="git-sha1", extra_report=None):
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, descriptor, name=name)
    if extra_report is not None:
        body = json.loads(Path(report_ref).read_bytes())
        body.update(extra_report)
        raw = json.dumps(body, sort_keys=True).encode()
        Path(report_ref).write_bytes(raw)
        report_sha = hashlib.sha256(raw).hexdigest()
    return service.report_external_attempt(
        attempt["attempt_id"], obs,
        attempt["observation_version"] if expected_version is None else expected_version,
        attempt["context_hash"], expected_status, report_ref, report_sha, True,
        commit, artifact_kind)


def _rows(service, table, where="", args=()):
    with service.store.transaction() as conn:
        return [dict(row) for row in conn.execute(
            f"SELECT * FROM {table}" + (f" WHERE {where}" if where else ""),
            args).fetchall()]


def _present_rows(service, project_id, commit_sha):
    return _rows(service, "state_git_custody",
                 "project_id=? AND commit_sha=? AND state='present'",
                 (project_id, commit_sha))


def _assert_atomic_present_row(service, project_id, commit_sha):
    """A present custody row always has its committed observation and event."""
    rows = _present_rows(service, project_id, commit_sha)
    if not rows:
        return
    custody_row = rows[0]
    artifact = _rows(service, "state_git_artifacts", "commit_sha=?", (commit_sha,))
    assert len(artifact) == 1
    assert artifact[0]["tree_sha"] == custody_row["tree_sha"]
    observations = _rows(
        service, "state_external_observations",
        "artifact_ref=? AND resulting_status IN ('candidate','superseded')",
        (commit_sha,))
    assert observations
    observation = observations[-1]
    events = _rows(
        service, "state_events",
        "event_type='external_attempt_observed' AND project_id=?",
        (project_id,))
    decoded = [json.loads(row["payload_json"]) for row in events]
    assert any(
        payload.get("attempt_id") == observation["attempt_id"]
        and payload.get("observation_id") == observation["observation_id"]
        for payload in decoded)


def _project_repo(project_id):
    return custody.project_repo_path(project_id)


def _quarantine_child_dirs():
    root = intake.quarantine_root()
    if not root.exists():
        return []
    return sorted(root.iterdir())


def _tree_snapshot(root: Path):
    if not root.exists():
        return None
    entries = []
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        if path.is_dir():
            entries.append((relative, "dir", None))
        else:
            entries.append((relative, "file", path.read_bytes()))
    return entries


def _call_with_timeout(seconds, func, *args):
    def expired(signum, frame):
        raise TimeoutError("operation blocked on a non-regular file")

    previous = signal.signal(signal.SIGALRM, expired)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return func(*args)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "aitelier-home"
    monkeypatch.setenv("AITELIER_HOME", str(root))
    return root


@pytest.fixture
def flag_on(home, monkeypatch):
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    return home


@pytest.fixture
def flag_off(home, monkeypatch):
    monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    return home


# -------------------------------------------------------------- c1 tests
@pytest.mark.parametrize("value", [None, "0", "false", "off"])
def test_flag_off_keeps_the_state_db_bundle_path_with_zero_custody_rows(
        home, tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    else:
        monkeypatch.setenv(custody.FEATURE_ENV, value)
    service = _service(home)
    repo = _init_repo(tmp_path / "source-off")
    commit = _commit(repo, "candidate", {"value.txt": "old path\n"})
    bundle = _bundle(repo, tmp_path / "off.bundle", commit)
    attempt = _start(service)
    # The new custody writer must not even be called while the flag is off.
    monkeypatch.setattr(writer, "deliver_candidate", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("custody writer called while disabled")))
    monkeypatch.setattr(writer, "report_git_bundle", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("custody descriptor parsed while disabled")))
    result = _report(service, attempt, tmp_path, commit, _descriptor(bundle))
    assert result["status"] == "candidate"
    assert result["idempotent"] is False
    artifacts_rows = _rows(service, "state_git_artifacts", "commit_sha=?", (commit,))
    assert len(artifacts_rows) == 1
    artifact = artifacts_rows[0]
    assert artifact["retained_ref"].startswith("state-db:git-bundle:sha256:")
    assert artifact["bundle_bytes"] == b""
    assert artifact["bundle_sha256"] in artifact["retained_ref"]
    stored = _rows(service, "state_git_bundle_store", "bundle_sha256=?",
                   (artifact["bundle_sha256"],))
    assert len(stored) == 1
    for table in ("state_git_projects", "state_git_custody",
                  "state_git_custody_intake", "state_git_custody_pins"):
        assert _rows(service, table) == []
    assert not (home / custody.ROOT_DIRNAME).exists()
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (attempt["attempt_id"],))[0]["resulting_status"] == "candidate"


def test_flag_on_delivers_git_candidate_through_quarantine_intake_atomically(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-on")
    commit = _commit(repo, "candidate", {"value.txt": "new path\n"})
    bundle = _bundle(repo, tmp_path / "on.bundle", commit)
    attempt = _start(service)
    # The legacy State DB bundle path must not run while the flag is on.
    def legacy_called(*args, **kwargs):
        raise AssertionError("legacy bundle store path called while custody is enabled")
    monkeypatch.setattr(artifacts, "retain_candidate", legacy_called)
    monkeypatch.setattr(artifacts, "plan_candidate", legacy_called)
    monkeypatch.setattr(artifacts, "store_candidate", legacy_called)
    result = _report(service, attempt, tmp_path, commit, _descriptor(bundle))
    assert result["status"] == "candidate"
    assert result["idempotent"] is False
    assert result["stale_inputs"] is False
    assert result["observation"]["observation_id"] == "done"
    assert result["observation"]["status"] == "candidate"
    assert result["observation"]["resulting_status"] == "candidate"
    assert result["observation"]["artifact_ref"] == commit
    assert result["observation"]["artifact_kind"] == "git-sha1"
    assert result["observation_version"] == 1
    attempt_row = _rows(service, "state_attempts", "attempt_id=?",
                        (attempt["attempt_id"],))[0]
    assert attempt_row["status"] == "candidate"
    assert attempt_row["observation_version"] == 1
    events = _rows(service, "state_events", "project_id='project-a' AND "
                   "node_key='node-a' AND event_type='external_attempt_observed'")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["attempt_id"] == attempt["attempt_id"]
    assert payload["observation_id"] == "done"
    assert payload["version"] == 1
    assert payload["status"] == "candidate"
    assert _rows(service, "state_external_report_blobs", "report_sha256=?",
                 (result["observation"]["report_sha256"],))
    project_repo = _project_repo("project-a")
    expected_closure = custody.closure_digest(project_repo, commit)
    expected_tree = _tree(repo, commit)
    present = _rows(
        service, "state_git_custody",
        "project_id='project-a' AND commit_sha=?", (commit,))
    assert len(present) == 1
    row = present[0]
    assert row["state"] == "present"
    assert row["tree_sha"] == expected_tree
    assert row["closure_sha256"] == expected_closure
    assert row["bundle_sha256"] == expected_closure
    assert row["intake_kind"] == "bootstrap"
    assert row["base_commit_sha"] is None
    assert row["ref_name"] == f"refs/aitelier/custody/{commit}"
    assert row["released_at"] is None
    artifact = _rows(service, "state_git_artifacts", "commit_sha=?", (commit,))
    assert len(artifact) == 1
    assert artifact[0]["tree_sha"] == expected_tree
    assert artifact[0]["bundle_sha256"] == expected_closure
    assert artifact[0]["retained_ref"] == f"state-git:closure:sha256:{expected_closure}"
    assert artifact[0]["bundle_bytes"] == b""
    assert _rows(service, "state_git_bundle_store") == []
    projects = _rows(service, "state_git_projects", "project_id='project-a'")
    assert len(projects) == 1 and projects[0]["repo_key"] == custody.repo_key("project-a")
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _rows(service, "state_git_custody_intake") == []
    assert _rows(service, "state_git_custody_pins") == []
    assert _quarantine_child_dirs() == []
    _assert_atomic_present_row(service, "project-a", commit)


# -------------------------------------------------------------- c2 tests
def test_full_bundle_with_present_commits_stores_only_missing_objects(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-full")
    shared = os.urandom(256 * 1024)
    first = _commit(repo, "first", {"shared.bin": shared, "one.txt": "one\n"})
    second = _commit(repo, "second", {"two.txt": "two\n"})
    shared_oid = _git(repo, "rev-parse", first + ":shared.bin").stdout.strip()
    first_bundle = _bundle(repo, tmp_path / "first.bundle", first)
    second_bundle = _bundle(repo, tmp_path / "second-full.bundle", second)
    # Consumer project already has a present custody commit.
    _report(service, _start(service, node="node-a"), tmp_path, first,
            _descriptor(first_bundle), name="first.json")
    assert len(_present_rows(service, "project-a", first)) == 1
    packed_calls = []
    real_pack = intake._pack_missing_objects

    def tracked_pack(qrepo, project_repo, missing_oids, free_floor=None):
        packed_calls.append(list(missing_oids))
        return real_pack(qrepo, project_repo, missing_oids, free_floor=free_floor)

    monkeypatch.setattr(intake, "_pack_missing_objects", tracked_pack)
    result = _report(service, _start(service, node="node-b"), tmp_path, second,
                     _descriptor(second_bundle), name="second.json")
    assert result["status"] == "candidate"
    assert len(packed_calls) == 1
    missing = packed_calls[0]
    assert second in missing
    assert shared_oid not in missing
    assert first not in missing
    project_repo = _project_repo("project-a")
    closure = custody.closure_objects(project_repo, second)
    assert shared_oid in closure
    assert len(missing) < len(closure)
    rows = _present_rows(service, "project-a", second)
    assert len(rows) == 1
    assert rows[0]["intake_kind"] == "bootstrap"
    assert rows[0]["base_commit_sha"] is None
    assert _rows(service, "state_git_bundle_store") == []
    assert custody.ref_value(project_repo, custody.custody_ref(first)) == first
    assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
    _assert_atomic_present_row(service, "project-a", second)


def test_delta_descriptor_validates_present_base_and_respects_cap(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-delta")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    second = _commit(repo, "tip", {"tip.txt": "tip\n"})
    third = _commit(repo, "third", {"third.txt": "third\n"})
    first_bundle = _bundle(repo, tmp_path / "base.bundle", first)
    _report(service, _start(service, node="node-a"), tmp_path, first,
            _descriptor(first_bundle), name="base.json")
    delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
    result = _report(service, _start(service, node="node-b"), tmp_path, second,
                     _descriptor(delta_bundle, base=first), name="delta.json")
    assert result["status"] == "candidate"
    rows = _present_rows(service, "project-a", second)
    assert len(rows) == 1
    assert rows[0]["intake_kind"] == "delta"
    assert rows[0]["base_commit_sha"] == first
    project_repo = _project_repo("project-a")
    assert custody.ref_value(project_repo, custody.custody_ref(second)) == second
    assert _rows(service, "state_git_custody_intake") == []
    assert _rows(service, "state_git_custody_pins") == []
    assert custody.ref_value(project_repo, custody.pin_ref(
        "unused", first)) is None

    # A delta descriptor within the shared cap is accepted; over the cap is
    # refused before Git with the present-base remedy.
    third_delta = _bundle(repo, tmp_path / "third-delta.bundle", third, f"^{second}")
    assert third_delta["size"] <= intake.MAX_BUNDLE_BYTES
    monkeypatch.setattr(intake, "MAX_BUNDLE_BYTES", third_delta["size"] - 1)
    git_calls = []

    def no_git(*args, **kwargs):
        git_calls.append(args)
        raise AssertionError("over-cap delta must refuse before Git")

    monkeypatch.setattr(closed_git, "run", no_git)
    monkeypatch.setattr(custody, "_raw_git", no_git)
    over_attempt = _start(service, node="node-c")
    with pytest.raises(StateConflict) as raised:
        _report(service, over_attempt, tmp_path, third,
                _descriptor(third_delta, base=second), name="overcap.json")
    message = str(raised.value)
    assert "MAX_BUNDLE_BYTES" in message
    assert "split the change into several commits delivered in sequence" in message
    assert git_calls == []
    assert _present_rows(service, "project-a", third) == []
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (over_attempt["attempt_id"],)) == []
    assert _rows(service, "state_git_custody_intake") == []


def test_no_prerequisite_delta_descriptor_is_treated_as_full(
        flag_on, tmp_path):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-no-prereq")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    second = _commit(repo, "second", {"second.txt": "second\n"})
    first_bundle = _bundle(repo, tmp_path / "base.bundle", first)
    _report(service, _start(service, node="node-a"), tmp_path, first,
            _descriptor(first_bundle), name="base.json")
    full_second = _bundle(repo, tmp_path / "full-second.bundle", second)
    header = intake.parse_bundle_header(full_second["path"])
    assert header["prereqs"] == ()
    result = _report(service, _start(service, node="node-b"), tmp_path, second,
                     _descriptor(full_second, base=first), name="full.json")
    assert result["status"] == "candidate"
    rows = _present_rows(service, "project-a", second)
    assert len(rows) == 1
    assert rows[0]["intake_kind"] == "bootstrap"
    assert rows[0]["base_commit_sha"] is None
    assert _rows(service, "state_git_custody_pins") == []
    _assert_atomic_present_row(service, "project-a", second)


def test_base_refusals_are_uniform_before_git_or_file(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on, projects=("project-a", "project-b"))
    repo = _init_repo(tmp_path / "source-base")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    candidate = _commit(repo, "candidate", {"cand.txt": "cand\n"})
    delta_bundle = _bundle(repo, tmp_path / "base-delta.bundle", candidate, f"^{first}")
    with service.store.transaction(write=True) as conn:
        # Foreign project's present base: same commit hash exists in project-b.
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
            "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
            "state,created_at,released_at) VALUES('project-b',?,?,?,?,"
            "'bootstrap',NULL,?,'present',?,NULL)",
            (first, _tree(repo, first), "a" * 64, "b" * 64,
             custody.custody_ref(first), now()))
        released_base = "1" * 40
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
            "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
            "state,created_at,released_at) VALUES('project-a',?,?,?,?,"
            "'bootstrap',NULL,?,'released',?,?)",
            (released_base, "3" * 40, "a" * 64, "b" * 64,
             custody.custody_ref(released_base), now(), now()))
    bad_bases = [
        "0" * 40,       # unknown
        first,          # foreign project's present commit
        released_base,  # same-project released commit
        "not-a-sha", "A" * 40, "", None, 17, ["x"], {"a": 1},
    ]
    attempt = _start(service, node="node-a")
    git_calls = []

    def no_git(*args, **kwargs):
        git_calls.append(args)
        raise AssertionError("base refusal must not run Git")

    monkeypatch.setattr(closed_git, "run", no_git)
    monkeypatch.setattr(custody, "_raw_git", no_git)
    monkeypatch.setattr(intake, "parse_bundle_header", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("base refusal must not read the bundle file")))
    messages = set()
    for index, base in enumerate(bad_bases):
        descriptor = {"path": delta_bundle["path"], "sha256": delta_bundle["sha256"],
                      "base_commit": base}
        with pytest.raises(StateConflict) as raised:
            _report(service, attempt, tmp_path, candidate, descriptor,
                    name=f"bad-base-{index}.json")
        messages.add(str(raised.value))
        assert _rows(service, "state_git_custody_intake") == []
        assert _rows(service, "state_git_custody_pins") == []
        assert _rows(service, "state_external_observations",
                     "attempt_id=?", (attempt["attempt_id"],)) == []
        assert not (flag_on / custody.ROOT_DIRNAME).exists()
    assert messages == {intake.BASE_REFUSAL_MESSAGE}
    assert git_calls == []


def test_released_redelivery_refuses_commit_released_without_bytes_or_side_effects(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-released")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    second = _commit(repo, "second", {"second.txt": "second\n"})
    first_bundle = _bundle(repo, tmp_path / "first.bundle", first)
    first_attempt = _start(service, node="node-a")
    _report(service, first_attempt, tmp_path, first,
            _descriptor(first_bundle), name="first.json")
    project_repo = _project_repo("project-a")
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "UPDATE state_git_custody SET state='released', released_at=? "
            "WHERE project_id='project-a' AND commit_sha=?", (now(), first))
    # A released old-store ledger row also refuses another commit by identity.
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_bundle_releases(bundle_sha256,commit_sha,codec,"
            "base_sha256,raw_size,payload_bytes,released_at,actor,rule,rows_before,"
            "payload_before,rows_after,payload_after) VALUES(?,?,'raw',NULL,1,1,"
            "?,'tester','no-live-consumer@2',1,1,0,0)",
            ("c" * 64, second, now()))
    attempt_one = _start(service, node="node-b")
    attempt_two = _start(service, node="node-c")
    before = {
        table: _rows(service, table)
        for table in ("state_git_custody", "state_git_artifacts",
                      "state_git_bundle_store", "state_external_observations",
                      "state_events")
    }
    git_calls = []

    def no_git(*args, **kwargs):
        git_calls.append(args)
        raise AssertionError("released re-delivery must not run Git")

    real_raw_git = custody._raw_git

    def no_open(path):
        raise AssertionError("released re-delivery must not open the bundle file")

    monkeypatch.setattr(closed_git, "run", no_git)
    monkeypatch.setattr(custody, "_raw_git", no_git)
    monkeypatch.setattr(intake, "_open_source_bundle", no_open)
    monkeypatch.setattr(intake, "parse_bundle_header", lambda *a, **k: no_open(a))
    missing_bundle = tmp_path / "never-read.bundle"
    # Case 1: released custody row.
    with pytest.raises(StateConflict) as raised:
        _report(service, attempt_one, tmp_path, first,
                {"path": str(missing_bundle), "sha256": "d" * 64},
                name="released-custody.json")
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert "released" in str(raised.value).lower()
    # Case 2: old release ledger row by commit.
    with pytest.raises(StateConflict) as raised:
        _report(service, attempt_two, tmp_path, second,
                {"path": str(missing_bundle), "sha256": "e" * 64},
                name="released-ledger.json")
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert git_calls == []
    assert not missing_bundle.exists()
    for table, rows_before in before.items():
        assert _rows(service, table) == rows_before
    for attempt in (attempt_one, attempt_two):
        row = _rows(service, "state_attempts", "attempt_id=?",
                    (attempt["attempt_id"],))[0]
        assert row["status"] == "running"
        assert row["observation_version"] == 0
    assert _rows(service, "state_git_custody_intake") == []
    assert _quarantine_child_dirs() == []
    monkeypatch.setattr(custody, "_raw_git", real_raw_git)
    assert custody.ref_value(project_repo, custody.custody_ref(first)) == first


def test_migrated_legacy_artifact_row_keeps_historical_digest_and_ref(
        flag_on, tmp_path):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-legacy")
    commit = _commit(repo, "legacy", {"legacy.txt": "legacy\n"})
    tree = _tree(repo, commit)
    bundle = _bundle(repo, tmp_path / "legacy.bundle", commit)
    historical = "a" * 64
    historical_ref = artifacts.typed_ref(historical)
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit, tree, historical, historical_ref, b"", now()))
    result = _report(service, _start(service), tmp_path, commit,
                     _descriptor(bundle))
    assert result["status"] == "candidate"
    artifact = _rows(service, "state_git_artifacts", "commit_sha=?", (commit,))[0]
    assert artifact["bundle_sha256"] == historical
    assert artifact["retained_ref"] == historical_ref
    assert artifact["tree_sha"] == tree
    project_repo = _project_repo("project-a")
    closure = custody.closure_digest(project_repo, commit)
    assert closure != historical
    row = _present_rows(service, "project-a", commit)[0]
    assert row["bundle_sha256"] == historical
    assert row["closure_sha256"] == closure
    assert row["intake_kind"] == "bootstrap"
    assert _rows(service, "state_git_bundle_store") == []
    _assert_atomic_present_row(service, "project-a", commit)


# -------------------------------------------------------------- c3 tests
class WriterLockTracker:
    """Instrument write transactions, repo locks and payload phases."""

    def __init__(self, monkeypatch, service):
        self.write_active = 0
        self.write_durations = []
        self.write_exclusive_depths = []
        self.exclusive_depth = 0
        self.shared_depth = 0
        self.lock_acquire_while_write = []
        self.payload_during_write = []
        self.payload_calls = []
        self.intake_live_checks = []
        self.finalize_observations = []
        real_transaction = service.store.transaction
        real_excl = custody.exclusive_repo_lock
        real_shared = custody.shared_repo_lock
        tracker = self

        @contextmanager
        def watched_transaction(*args, **kwargs):
            write = kwargs.get("write", False)
            if not write and args:
                write = bool(args[0])
            if write:
                started = time.monotonic()
                try:
                    with real_transaction(*args, **kwargs) as conn:
                        tracker.write_active += 1
                        tracker.write_exclusive_depths.append(tracker.exclusive_depth)
                        try:
                            yield conn
                        finally:
                            tracker.write_active -= 1
                finally:
                    tracker.write_durations.append(time.monotonic() - started)
            else:
                with real_transaction(*args, **kwargs) as conn:
                    yield conn

        @contextmanager
        def watched_exclusive(repo_arg, *, blocking=True):
            if tracker.write_active:
                tracker.lock_acquire_while_write.append(("exclusive", str(repo_arg)))
            with real_excl(repo_arg, blocking=blocking) as path:
                tracker.exclusive_depth += 1
                try:
                    yield path
                finally:
                    tracker.exclusive_depth -= 1

        @contextmanager
        def watched_shared(repo_arg, *, blocking=True):
            if tracker.write_active:
                tracker.lock_acquire_while_write.append(("shared", str(repo_arg)))
            with real_shared(repo_arg, blocking=blocking) as path:
                tracker.shared_depth += 1
                try:
                    yield path
                finally:
                    tracker.shared_depth -= 1

        def guard(name, original):
            def wrapped(*args, **kwargs):
                tracker.payload_calls.append(name)
                if tracker.write_active:
                    tracker.payload_during_write.append(name)
                return original(*args, **kwargs)
            return wrapped

        monkeypatch.setattr(service.store, "transaction", watched_transaction)
        monkeypatch.setattr(custody, "exclusive_repo_lock", watched_exclusive)
        monkeypatch.setattr(custody, "shared_repo_lock", watched_shared)
        monkeypatch.setattr(intake, "_stream_copy_source", guard(
            "copy", intake._stream_copy_source))
        monkeypatch.setattr(intake, "parse_bundle_header", guard(
            "header", intake.parse_bundle_header))
        monkeypatch.setattr(intake, "_fetch_bundle_into_quarantine", guard(
            "fetch", intake._fetch_bundle_into_quarantine))
        monkeypatch.setattr(custody, "closure_digest", guard(
            "closure_digest", custody.closure_digest))
        monkeypatch.setattr(intake, "_pack_missing_objects", guard(
            "pack", intake._pack_missing_objects))
        real_assert_live = intake._assert_intake_live

        def watched_assert_live(intake_obj):
            tracker.intake_live_checks.append(
                (tracker.shared_depth, tracker.exclusive_depth))
            return real_assert_live(intake_obj)

        monkeypatch.setattr(intake, "_assert_intake_live", watched_assert_live)
        real_deliver = writer.deliver_candidate

        def watched_deliver(store, **kwargs):
            original_finalize = kwargs.get("finalize")
            if original_finalize is not None:
                def watched_finalize(conn, info):
                    tracker.finalize_observations.append(
                        (tracker.shared_depth, tracker.exclusive_depth,
                         tracker.write_active))
                    return original_finalize(conn, info)
                kwargs["finalize"] = watched_finalize
            return real_deliver(store, **kwargs)

        monkeypatch.setattr(writer, "deliver_candidate", watched_deliver)


def test_writer_lock_ordering_and_final_hold_on_near_real_size_fixture(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    # Near-real-size candidate: 500 MiB incompressible blob (design 8.1 band
    # is 500-640 MiB).  Producer stores it uncompressed so bundle creation and
    # the test itself stay bounded in wall time while the delivered bundle is
    # genuinely near real size.
    repo = _init_repo(tmp_path / "source-large", compression=0)
    commit = _commit(repo, "large candidate", {"value.txt": "large\n"},
                     large=("large.bin", 500 * MIB))
    bundle = _bundle(repo, tmp_path / "large.bundle", commit)
    assert bundle["size"] >= 500 * MIB
    assert bundle["size"] <= intake.MAX_BUNDLE_BYTES
    tracker = WriterLockTracker(monkeypatch, service)
    attempt = _start(service)
    started = time.monotonic()
    result = _report(service, attempt, tmp_path, commit, _descriptor(bundle),
                     name="large.json")
    elapsed = time.monotonic() - started
    assert result["status"] == "candidate"
    # Payload copy/header/fetch/closure digest/pack all ran.
    assert {"copy", "header", "fetch", "closure_digest", "pack"} <= set(
        tracker.payload_calls)
    assert tracker.payload_during_write == []
    assert tracker.lock_acquire_while_write == []
    # The final write transactions (promoting state + observation/artifact/
    # custody/event) ran while the exclusive project repo lock was held; the
    # lock was acquired before any SQLite write lock.
    assert any(depth > 0 for depth in tracker.write_exclusive_depths)
    assert tracker.intake_live_checks
    shared_live_checks = [check for check in tracker.intake_live_checks
                          if check[0] > 0]
    exclusive_live_checks = [check for check in tracker.intake_live_checks
                             if check[1] > 0]
    assert shared_live_checks
    assert all(shared > 0 and exclusive == 0
               for shared, exclusive in shared_live_checks)
    assert exclusive_live_checks
    assert all(shared == 0 and exclusive > 0
               for shared, exclusive in exclusive_live_checks)
    # Witness the actual final observation transaction through the finalize
    # callback: it runs under the exclusive project repo lock inside the write
    # transaction that commits the artifact/custody/observation rows.
    assert tracker.finalize_observations
    assert all(shared == 0 and exclusive > 0 and write_active > 0
               for shared, exclusive, write_active in tracker.finalize_observations)
    # Quarantine flock is live while promotion holds the repo lock and final
    # transaction; the final write hold stays far below the 10 s writer budget.
    assert tracker.write_durations
    assert max(tracker.write_durations) < 10.0, tracker.write_durations
    assert sum(tracker.write_durations) < 10.0, tracker.write_durations
    assert elapsed > 1.0  # the payload work really happened outside the lock
    project_repo = _project_repo("project-a")
    expected_closure = custody.closure_digest(project_repo, commit)
    row = _present_rows(service, "project-a", commit)[0]
    assert row["closure_sha256"] == expected_closure
    artifact = _rows(service, "state_git_artifacts", "commit_sha=?", (commit,))[0]
    assert artifact["bundle_bytes"] == b""
    assert artifact["retained_ref"] == f"state-git:closure:sha256:{expected_closure}"
    assert _rows(service, "state_git_bundle_store") == []
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _rows(service, "state_git_custody_intake") == []
    assert _quarantine_child_dirs() == []
    _assert_atomic_present_row(service, "project-a", commit)


# -------------------------------------------------------------- c4 tests
def test_failed_final_transaction_rolls_back_artifact_and_custody_rows(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-rollback")
    commit = _commit(repo, "rollback", {"value.txt": "rollback\n"})
    bundle = _bundle(repo, tmp_path / "rollback.bundle", commit)
    attempt = _start(service)
    events_before = _rows(service, "state_events")
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, _descriptor(bundle), name="rollback.json")
    report_store = datadir.state_report_store_dir()
    reports_before = _tree_snapshot(report_store)
    assert reports_before is None

    def failing_report_blob(conn, *args, **kwargs):
        raise RuntimeError("simulated final transaction failure")

    monkeypatch.setattr(state_external, "store_report_blob", failing_report_blob)
    with pytest.raises(RuntimeError, match="simulated final transaction failure"):
        service.report_external_attempt(
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert _tree_snapshot(report_store) == reports_before
    project_repo = _project_repo("project-a")
    # Promotion created the protected ref before the failed final transaction;
    # the final transaction rolled the present row and observation back.
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _present_rows(service, "project-a", commit) == []
    assert _rows(service, "state_git_artifacts", "commit_sha=?", (commit,)) == []
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (attempt["attempt_id"],)) == []
    attempt_row = _rows(service, "state_attempts", "attempt_id=?",
                        (attempt["attempt_id"],))[0]
    assert attempt_row["status"] == "running"
    assert attempt_row["observation_version"] == 0
    assert _rows(service, "state_events") == events_before
    abandoned = _rows(service, "state_git_custody_intake",
                      "project_id='project-a' AND commit_sha=?", (commit,))
    assert len(abandoned) == 1
    assert abandoned[0]["state"] == "abandoned"
    assert Path(abandoned[0]["quarantine_path"]).exists() is False
    _assert_atomic_present_row(service, "project-a", commit)
    # Dead-intake sweep recovers the orphan final ref and reaps the row.
    outcomes = intake.sweep_intakes(service.store, project_id="project-a")
    mine = [row for row in outcomes if row["intake_id"] == abandoned[0]["intake_id"]]
    assert len(mine) == 1
    assert mine[0]["present_row"] is False
    assert mine[0]["ref"] == "deleted"
    assert mine[0]["intake_row_deleted"] is True
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) is None
    assert _rows(service, "state_git_custody_intake") == []
    _assert_atomic_present_row(service, "project-a", commit)


@pytest.mark.parametrize("mutation,message", [
    ("version", "external observation version changed"),
    ("context", "different frozen goal/contract/dependency context"),
    ("authorization", "stale_fence|now owned by driver"),
    ("candidate", "candidate completion is immutable"),
])
def test_final_transaction_rechecks_observation_preconditions_after_admission(
        flag_on, tmp_path, monkeypatch, mutation, message):
    service = _service(flag_on, driver_id="driver-owner")
    repo = _init_repo(tmp_path / f"source-{mutation}")
    commit = _commit(repo, "precondition", {"value.txt": mutation + "\n"})
    bundle = _bundle(repo, tmp_path / f"{mutation}.bundle", commit)
    attempt = _start(service)
    real_promote = intake.promote_intake

    def mutating_promote(intake_obj, *, finalize=None, free_floor=None):
        with service.store.transaction(write=True) as conn:
            if mutation == "version":
                conn.execute(
                    "UPDATE state_attempts SET observation_version=1 "
                    "WHERE attempt_id=?", (attempt["attempt_id"],))
            elif mutation == "context":
                conn.execute(
                    "UPDATE state_attempts SET context_json='{}' "
                    "WHERE attempt_id=?", (attempt["attempt_id"],))
            elif mutation == "authorization":
                conn.execute(
                    "UPDATE state_attempts SET owner_driver_id='other-driver' "
                    "WHERE attempt_id=?", (attempt["attempt_id"],))
            elif mutation == "candidate":
                conn.execute(
                    "UPDATE state_attempts SET status='candidate' "
                    "WHERE attempt_id=?", (attempt["attempt_id"],))
        return real_promote(intake_obj, finalize=finalize, free_floor=free_floor)

    monkeypatch.setattr(intake, "promote_intake", mutating_promote)
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, _descriptor(bundle),
        name=f"{mutation}.json")
    report_store = datadir.state_report_store_dir()
    reports_before = _tree_snapshot(report_store)
    assert reports_before is None
    with pytest.raises(StateConflict, match=message):
        service.report_external_attempt(
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert _tree_snapshot(report_store) == reports_before
    # The final transaction rolled back every artifact/custody/observation write.
    assert _present_rows(service, "project-a", commit) == []
    assert _rows(service, "state_git_artifacts", "commit_sha=?", (commit,)) == []
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (attempt["attempt_id"],)) == []
    events = _rows(service, "state_events",
                   "event_type='external_attempt_observed' AND project_id='project-a'")
    assert events == []
    assert _rows(service, "state_git_bundle_store") == []
    project_repo = _project_repo("project-a")
    # Promotion created the final ref before the final transaction failed.
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    _assert_atomic_present_row(service, "project-a", commit)
    outcomes = intake.sweep_intakes(service.store, project_id="project-a")
    assert any(row.get("commit_sha") == commit and row["ref"] == "deleted"
               for row in outcomes)
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) is None
    assert _rows(service, "state_git_custody_intake") == []


def test_failed_post_commit_cleanup_keeps_delivery_and_sweep_finishes(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-cleanup")
    commit = _commit(repo, "cleanup", {"value.txt": "cleanup\n"})
    bundle = _bundle(repo, tmp_path / "cleanup.bundle", commit)
    real_cleanup = intake._cleanup_committed_intake

    def failing_cleanup(intake_obj):
        raise RuntimeError("simulated post-commit cleanup failure")

    monkeypatch.setattr(intake, "_cleanup_committed_intake", failing_cleanup)
    result = _report(service, _start(service), tmp_path, commit,
                     _descriptor(bundle), name="cleanup.json")
    assert result["status"] == "candidate"
    assert result.get("cleanup_pending") is True
    assert any("simulated post-commit cleanup failure" in error
               for error in result.get("cleanup_errors", []))
    project_repo = _project_repo("project-a")
    present = _present_rows(service, "project-a", commit)
    assert len(present) == 1
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (result["attempt_id"],))[0]["status"] == "candidate"
    intake_rows = _rows(service, "state_git_custody_intake",
                        "project_id='project-a' AND commit_sha=?", (commit,))
    assert len(intake_rows) == 1
    assert intake_rows[0]["state"] == "committed"
    quarantine_path = Path(intake_rows[0]["quarantine_path"])
    assert quarantine_path.is_dir()
    _assert_atomic_present_row(service, "project-a", commit)
    # Sweep finishes the committed intake's cleanup without touching the ref.
    monkeypatch.setattr(intake, "_cleanup_committed_intake", real_cleanup)
    outcomes = intake.sweep_intakes(service.store, project_id="project-a")
    assert len(outcomes) == 1
    assert outcomes[0]["present_row"] is True
    assert outcomes[0]["ref"] == "kept"
    assert outcomes[0]["quarantine_removed"] is True
    assert outcomes[0]["intake_row_deleted"] is True
    assert not quarantine_path.exists()
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert len(_present_rows(service, "project-a", commit)) == 1
    _assert_atomic_present_row(service, "project-a", commit)


def test_idempotent_replay_skips_intake_and_keeps_committed_rows(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-replay")
    commit = _commit(repo, "replay", {"value.txt": "replay\n"})
    bundle = _bundle(repo, tmp_path / "replay.bundle", commit)
    attempt = _start(service)
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, _descriptor(bundle), name="replay.json")
    first = service.report_external_attempt(
        attempt["attempt_id"], "done", 0, attempt["context_hash"],
        "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert first["idempotent"] is False and first["status"] == "candidate"
    snapshot = {
        table: _rows(service, table)
        for table in ("state_git_custody", "state_git_artifacts",
                      "state_external_observations", "state_events",
                      "state_git_custody_intake", "state_git_custody_pins")
    }
    # Remove the producer files: an idempotent replay binds the retained
    # payload and must not re-enter quarantine intake or legacy retention.
    Path(report_ref).unlink()
    Path(bundle["path"]).unlink()
    monkeypatch.setattr(writer, "deliver_candidate", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("idempotent replay re-entered custody intake")))
    monkeypatch.setattr(writer, "report_git_bundle", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("idempotent replay parsed the bundle report")))
    monkeypatch.setattr(artifacts, "retain_candidate", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("idempotent replay re-entered legacy retention")))
    replay = service.report_external_attempt(
        attempt["attempt_id"], "done", 0, attempt["context_hash"],
        "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert replay["idempotent"] is True
    assert replay["observation"]["seq"] == first["observation"]["seq"]
    for table, rows in snapshot.items():
        assert _rows(service, table) == rows
    # Same report digest bound to another attempt/observation is refused before
    # intake, leaving that attempt untouched.
    second_attempt = _start(service, node="node-b")
    with pytest.raises(StateConflict, match="fresh report"):
        service.report_external_attempt(
            second_attempt["attempt_id"], "other", 0,
            second_attempt["context_hash"], "candidate", report_ref, report_sha,
            True, commit, "git-sha1")
    second_row = _rows(service, "state_attempts", "attempt_id=?",
                       (second_attempt["attempt_id"],))[0]
    assert second_row["status"] == "running"
    assert second_row["observation_version"] == 0
    _assert_atomic_present_row(service, "project-a", commit)


def test_stale_inputs_and_late_after_abandon_keep_custody_coupled(
        flag_on, tmp_path):
    # Stale inputs: node revision changed after registration.
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-stale")
    stale_commit = _commit(repo, "stale", {"stale.txt": "stale\n"})
    stale_bundle = _bundle(repo, tmp_path / "stale.bundle", stale_commit)
    stale_attempt = _start(service, node="node-a")
    service.revise_node("project-a", "node-a", 1, "owner changed the goal")
    stale_result = _report(
        service, stale_attempt, tmp_path, stale_commit,
        _descriptor(stale_bundle), name="stale.json")
    assert stale_result["status"] == "superseded"
    assert stale_result["stale_inputs"] is True
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (stale_attempt["attempt_id"],))[0][
        "resulting_status"] == "superseded"
    assert service.store.get_node("project-a", "node-a")["status"] != "CANDIDATE"
    assert len(_present_rows(service, "project-a", stale_commit)) == 1
    _assert_atomic_present_row(service, "project-a", stale_commit)

    # Late after abandon: an abandoned attempt's late candidate is recorded
    # superseded with late_after_abandon while the custody bytes are retained.
    late_commit = _commit(repo, "late", {"late.txt": "late\n"})
    late_bundle = _bundle(repo, tmp_path / "late.bundle", late_commit)
    late_attempt = _start(service, node="node-b")
    stamp = now()
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "UPDATE state_attempts SET status='abandoned', abandon_kind='unknown', "
            "error='lease lapsed', owner_fence=owner_fence+1, updated_at=? "
            "WHERE attempt_id=?", (stamp, late_attempt["attempt_id"]))
        conn.execute(
            "UPDATE state_external_owners SET status='abandoned', updated_at=?, "
            "settled_at=? WHERE attempt_id=?", (stamp, stamp,
                                                late_attempt["attempt_id"]))
    late_result = _report(
        service, late_attempt, tmp_path, late_commit, _descriptor(late_bundle),
        name="late.json")
    assert late_result["status"] == "abandoned"
    assert late_result["late_after_abandon"] is True
    assert late_result["owner_settled"] is True
    late_observation = _rows(
        service, "state_external_observations", "attempt_id=?",
        (late_attempt["attempt_id"],))[0]
    assert late_observation["late_after_abandon"] == 1
    assert late_observation["resulting_status"] == "superseded"
    assert len(_present_rows(service, "project-a", late_commit)) == 1
    late_events = [json.loads(row["payload_json"]) for row in _rows(
        service, "state_events",
        "event_type='external_attempt_observed' AND project_id='project-a'")]
    assert any(payload.get("attempt_id") == late_attempt["attempt_id"]
               and payload.get("late_after_abandon") is True
               for payload in late_events)
    assert service.store.get_node("project-a", "node-b")["status"] != "CANDIDATE"
    _assert_atomic_present_row(service, "project-a", late_commit)


# --------------------------------------------------- review finding tests
def test_refused_custody_preflight_leaves_report_evidence_unchanged(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-preflight")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    second = _commit(repo, "second", {"second.txt": "second\n"})
    third = _commit(repo, "third", {"third.txt": "third\n"})
    first_bundle = _bundle(repo, tmp_path / "base.bundle", first)
    _report(service, _start(service, node="node-a"), tmp_path, first,
            _descriptor(first_bundle), name="base.json")
    report_store = datadir.state_report_store_dir()
    before = _tree_snapshot(report_store)
    assert before  # the successful baseline retained its report evidence
    git_calls = []

    def no_git(*args, **kwargs):
        git_calls.append(args)
        raise AssertionError("refused custody preflight must not run Git")

    monkeypatch.setattr(closed_git, "run", no_git)
    monkeypatch.setattr(custody, "_raw_git", no_git)
    # Invalid delta base refuses before report retention or bundle open.
    delta_bundle = _bundle(repo, tmp_path / "delta.bundle", second, f"^{first}")
    with pytest.raises(StateConflict) as raised:
        _report(service, _start(service, node="node-b"), tmp_path, second,
                {"path": delta_bundle["path"], "sha256": delta_bundle["sha256"],
                 "base_commit": "0" * 40}, name="bad-base.json")
    assert str(raised.value) == intake.BASE_REFUSAL_MESSAGE
    assert _tree_snapshot(report_store) == before
    # Released candidate commit refuses before report retention or bundle open.
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
            "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
            "state,created_at,released_at) VALUES('project-a',?,?,?,?,"
            "'bootstrap',NULL,?,'released',?,?)",
            (third, _tree(repo, third), "a" * 64, "b" * 64,
             custody.custody_ref(third), now(), now()))
    missing_bundle = tmp_path / "never-read-released.bundle"
    with pytest.raises(StateConflict) as raised:
        _report(service, _start(service, node="node-c"), tmp_path, third,
                {"path": str(missing_bundle), "sha256": "e" * 64},
                name="released.json")
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert not missing_bundle.exists()
    assert git_calls == []
    assert _tree_snapshot(report_store) == before


def test_fifo_report_path_refused_promptly_for_preflight_retention_and_observe(
        flag_on, tmp_path):
    from core.state_report_integrity import retain_report

    service = _service(flag_on)
    fifo = tmp_path / "report.fifo"
    os.mkfifo(fifo)
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(2.0, state_external._read_terminal_report_bytes,
                           str(fifo), "a" * 64)
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(
            2.0, lambda: retain_report(str(fifo), "a" * 64, completed=True))
    repo = _init_repo(tmp_path / "source-fifo-report")
    commit = _commit(repo, "fifo", {"value.txt": "fifo\n"})
    attempt = _start(service)
    report_store = datadir.state_report_store_dir()
    before = _tree_snapshot(report_store)
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(
            2.0, service.report_external_attempt,
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", str(fifo), "a" * 64, True, commit, "git-sha1")
    assert _tree_snapshot(report_store) == before
    attempt_row = _rows(service, "state_attempts", "attempt_id=?",
                        (attempt["attempt_id"],))[0]
    assert attempt_row["status"] == "running"
    assert attempt_row["observation_version"] == 0


def test_regular_report_swapped_to_fifo_after_preflight_is_not_reopened(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-report-swap")
    commit = _commit(repo, "report-swap", {"value.txt": "swap\n"})
    bundle = _bundle(repo, tmp_path / "report-swap.bundle", commit)
    attempt = _start(service)
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, _descriptor(bundle), name="report-swap.json")
    original_body = Path(report_ref).read_bytes()
    real_prepare = writer.prepare_descriptor
    swapped = {"done": False}

    def swap_after_preflight(store, *, project_id, commit_sha, descriptor):
        prepared = real_prepare(
            store, project_id=project_id, commit_sha=commit_sha,
            descriptor=descriptor)
        Path(report_ref).unlink()
        os.mkfifo(report_ref)
        swapped["done"] = True
        return prepared

    monkeypatch.setattr(writer, "prepare_descriptor", swap_after_preflight)
    result = _call_with_timeout(
        5.0, service.report_external_attempt,
        attempt["attempt_id"], "done", 0, attempt["context_hash"],
        "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert swapped["done"] is True
    assert result["status"] == "candidate"
    retained = datadir.state_report_store_dir() / report_sha[:2] / report_sha
    assert retained.read_bytes() == original_body
    _assert_atomic_present_row(service, "project-a", commit)


def test_post_preflight_concurrent_release_leaves_report_store_unchanged(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-release-race")
    commit = _commit(repo, "release-race", {"value.txt": "race\n"})
    bundle = _bundle(repo, tmp_path / "release-race.bundle", commit)
    attempt = _start(service)
    report_ref, report_sha = _report_file(
        tmp_path, attempt, commit, _descriptor(bundle), name="race.json")
    real_prepare = writer.prepare_descriptor

    def release_after_preflight(store, *, project_id, commit_sha, descriptor):
        prepared = real_prepare(
            store, project_id=project_id, commit_sha=commit_sha,
            descriptor=descriptor)
        with store.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
                "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
                "state,created_at,released_at) VALUES(?,?,?,?,?,"
                "'bootstrap',NULL,?,'released',?,?)",
                (project_id, commit_sha, _tree(repo, commit), "a" * 64,
                 "b" * 64, custody.custody_ref(commit_sha), now(), now()))
        return prepared

    monkeypatch.setattr(writer, "prepare_descriptor", release_after_preflight)
    report_store = datadir.state_report_store_dir()
    before = _tree_snapshot(report_store)
    assert before is None
    with pytest.raises(StateConflict) as raised:
        service.report_external_attempt(
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", report_ref, report_sha, True, commit, "git-sha1")
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert _tree_snapshot(report_store) == before
    assert not (flag_on / custody.ROOT_DIRNAME).exists()
    assert _rows(service, "state_external_observations",
                 "attempt_id=?", (attempt["attempt_id"],)) == []
    assert _rows(service, "state_git_artifacts", "commit_sha=?", (commit,)) == []
    assert _rows(service, "state_git_custody_intake") == []
    attempt_row = _rows(service, "state_attempts", "attempt_id=?",
                        (attempt["attempt_id"],))[0]
    assert attempt_row["status"] == "running"
    assert attempt_row["observation_version"] == 0


@pytest.mark.parametrize("kind", ["missing", "malformed", "fifo"])
def test_released_commit_precedence_over_unusable_report(
        flag_on, tmp_path, kind):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / f"source-released-{kind}")
    commit = _commit(repo, "released-precedence", {"value.txt": kind + "\n"})
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
            "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
            "state,created_at,released_at) VALUES('project-a',?,?,?,?,"
            "'bootstrap',NULL,?,'released',?,?)",
            (commit, _tree(repo, commit), "a" * 64, "b" * 64,
             custody.custody_ref(commit), now(), now()))
    attempt = _start(service)
    if kind == "missing":
        report_path = tmp_path / "missing-report.json"
        report_sha = "d" * 64
    elif kind == "malformed":
        report_path = tmp_path / "malformed-report.json"
        body = b'{"partial":'
        report_path.write_bytes(body)
        report_sha = hashlib.sha256(body).hexdigest()
    else:
        report_path = tmp_path / "fifo-report.json"
        os.mkfifo(report_path)
        report_sha = "d" * 64
    report_store = datadir.state_report_store_dir()
    before = _tree_snapshot(report_store)
    with pytest.raises(StateConflict) as raised:
        _call_with_timeout(
            2.0, service.report_external_attempt,
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", str(report_path), report_sha, True, commit,
            "git-sha1")
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert "released" in str(raised.value).lower()
    assert _tree_snapshot(report_store) == before
    attempt_row = _rows(service, "state_attempts", "attempt_id=?",
                        (attempt["attempt_id"],))[0]
    assert attempt_row["status"] == "running"
    assert attempt_row["observation_version"] == 0


@pytest.mark.parametrize("artifact", [["x"], {"a": 1}], ids=["list", "dict"])
def test_nonscalar_artifact_refuses_shape_without_release_query_or_side_effects(
        flag_on, tmp_path, artifact):
    service = _service(flag_on)
    attempt = _start(service)
    report_path = tmp_path / "nonscalar-report.json"
    report_body = json.dumps({
        "attempt": attempt["attempt_id"], "status": "candidate",
        "settled": True, "usable": True, "artifact": "a" * 40,
    }, sort_keys=True).encode()
    report_path.write_bytes(report_body)
    report_sha = hashlib.sha256(report_body).hexdigest()
    report_store = datadir.state_report_store_dir()
    report_before = _tree_snapshot(report_store)
    tables = ("state_git_custody", "state_git_artifacts",
              "state_git_bundle_store", "state_git_custody_intake",
              "state_git_custody_pins", "state_external_observations",
              "state_external_report_blobs", "state_events")
    db_before = {table: _rows(service, table) for table in tables}
    attempt_before = _rows(service, "state_attempts", "attempt_id=?",
                           (attempt["attempt_id"],))
    with pytest.raises(StateGraphError) as raised:
        service.report_external_attempt(
            attempt["attempt_id"], "done", 0, attempt["context_hash"],
            "candidate", str(report_path), report_sha, True, artifact,
            "git-sha1")
    assert type(raised.value) is StateGraphError
    assert str(raised.value) == (
        "candidate requires an exact artifact digest and explicit git-sha1 or sha256 kind")
    assert _tree_snapshot(report_store) == report_before
    assert not (flag_on / custody.ROOT_DIRNAME).exists()
    assert _quarantine_child_dirs() == []
    for table in tables:
        assert _rows(service, table) == db_before[table]
    attempt_after = _rows(service, "state_attempts", "attempt_id=?",
                          (attempt["attempt_id"],))
    assert attempt_after == attempt_before
    assert attempt_after[0]["status"] == "running"
    assert attempt_after[0]["observation_version"] == 0
    assert report_path.read_bytes() == report_body


def test_second_candidate_on_completed_candidate_refuses_preflight_without_side_effects(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-immutable")
    first = _commit(repo, "first", {"a.txt": "a\n"})
    second = _commit(repo, "second", {"b.txt": "b\n"})
    first_bundle = _bundle(repo, tmp_path / "first.bundle", first)
    second_bundle = _bundle(repo, tmp_path / "second.bundle", second)
    attempt = _start(service, node="node-a")
    first_result = _report(service, attempt, tmp_path, first,
                           _descriptor(first_bundle), name="first.json")
    assert first_result["status"] == "candidate"
    project_repo = _project_repo("project-a")
    refs_before = _git(project_repo, "show-ref").stdout
    pack_calls = []
    real_pack = intake._pack_missing_objects

    def tracked_pack(qrepo, project_repo_arg, missing_oids, free_floor=None):
        pack_calls.append(list(missing_oids))
        return real_pack(qrepo, project_repo_arg, missing_oids,
                         free_floor=free_floor)

    monkeypatch.setattr(intake, "_pack_missing_objects", tracked_pack)
    with pytest.raises(StateConflict, match="candidate completion is immutable"):
        _report(service, attempt, tmp_path, second, _descriptor(second_bundle),
                obs="second-observation", name="second.json", expected_version=1)
    assert pack_calls == []
    assert _quarantine_child_dirs() == []
    assert _rows(service, "state_git_custody_intake") == []
    assert _rows(service, "state_git_custody_pins") == []
    assert custody.ref_value(project_repo, custody.custody_ref(second)) is None
    assert _git(project_repo, "show-ref").stdout == refs_before
    observations = _rows(service, "state_external_observations",
                         "attempt_id=?", (attempt["attempt_id"],))
    assert len(observations) == 1
    assert _present_rows(service, "project-a", second) == []


@pytest.mark.parametrize("direction,expected_kind", [
    ("delta_to_full", "bootstrap"),
    ("full_to_delta", "delta"),
])
def test_delta_classification_uses_authenticated_quarantine_copy_after_source_swap(
        flag_on, tmp_path, monkeypatch, direction, expected_kind):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / f"source-swap-{direction}")
    first = _commit(repo, "base", {"base.txt": "base\n"})
    second = _commit(repo, "tip", {"tip.txt": "tip\n"})
    first_bundle = _bundle(repo, tmp_path / f"base-{direction}.bundle", first)
    _report(service, _start(service, node="node-a"), tmp_path, first,
            _descriptor(first_bundle), name=f"base-{direction}.json")
    delta_path = tmp_path / f"delta-{direction}.bundle"
    full_path = tmp_path / f"full-{direction}.bundle"
    _bundle(repo, delta_path, second, f"^{first}")
    _bundle(repo, full_path, second)
    delta_sha = hashlib.sha256(delta_path.read_bytes()).hexdigest()
    full_sha = hashlib.sha256(full_path.read_bytes()).hexdigest()
    source_path = tmp_path / f"source-{direction}.bundle"
    if direction == "delta_to_full":
        source_path.write_bytes(delta_path.read_bytes())
        target_sha = full_sha
        swap_source = full_path
    else:
        source_path.write_bytes(full_path.read_bytes())
        target_sha = delta_sha
        swap_source = delta_path
    real_open = intake._open_source_bundle
    swapped = {"done": False}

    def swapping_open(path_str):
        if not swapped["done"]:
            os.replace(swap_source, source_path)
            swapped["done"] = True
        return real_open(path_str)

    monkeypatch.setattr(intake, "_open_source_bundle", swapping_open)
    descriptor = {"path": str(source_path), "sha256": target_sha,
                  "base_commit": first}
    result = _report(service, _start(service, node="node-b"), tmp_path, second,
                     descriptor, name=f"swap-{direction}.json")
    assert swapped["done"] is True
    assert result["status"] == "candidate"
    rows = _present_rows(service, "project-a", second)
    assert len(rows) == 1
    assert rows[0]["intake_kind"] == expected_kind
    assert rows[0]["base_commit_sha"] == (
        first if expected_kind == "delta" else None)
    _assert_atomic_present_row(service, "project-a", second)


def test_bundle_header_accepts_non_ascii_prerequisite_subject(
        flag_on, tmp_path):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-nonascii")
    base = _commit(repo, "基础提交：中文主题", {"base.txt": "base\n"})
    tip = _commit(repo, "tip", {"tip.txt": "tip\n"})
    base_bundle = _bundle(repo, tmp_path / "base-nonascii.bundle", base)
    _report(service, _start(service, node="node-a"), tmp_path, base,
            _descriptor(base_bundle), name="base-nonascii.json")
    delta_path = tmp_path / "nonascii-delta.bundle"
    ref = f"refs/test-bundle/{tip}"
    _git(repo, "update-ref", ref, tip)
    try:
        _git(repo, "bundle", "create", "--version=2", str(delta_path),
             ref, f"^{base}")
    finally:
        _git(repo, "update-ref", "-d", ref, check=False)
    raw = delta_path.read_bytes()
    header = raw.split(b"\n\n", 1)[0]
    prereq_lines = [line for line in header.split(b"\n")
                    if line.startswith(b"-")]
    assert prereq_lines
    assert any(any(byte >= 128 for byte in line) for line in prereq_lines)
    parsed = intake.parse_bundle_header(delta_path)
    assert parsed["prereqs"] == (base,)
    bundle = {"path": str(delta_path), "sha256": hashlib.sha256(raw).hexdigest(),
              "size": len(raw)}
    result = _report(service, _start(service, node="node-b"), tmp_path, tip,
                     _descriptor(bundle, base=base), name="nonascii-delta.json")
    assert result["status"] == "candidate"
    row = _present_rows(service, "project-a", tip)[0]
    assert row["intake_kind"] == "delta"
    assert row["base_commit_sha"] == base


def test_fifo_source_and_fifo_header_refused_promptly(flag_on, tmp_path):
    fifo = tmp_path / "fifo.bundle"
    os.mkfifo(fifo)
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(2.0, intake._open_source_bundle, str(fifo))
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(2.0, intake.parse_bundle_header, fifo)
    service = _service(flag_on)
    attempt = _start(service)
    descriptor = {"path": str(fifo), "sha256": "f" * 64}
    with pytest.raises(StateConflict, match="must be a regular file"):
        _call_with_timeout(2.0, _report, service, attempt, tmp_path,
                           "a" * 40, descriptor)


def test_released_redelivery_refuses_new_custody_ledger_and_digest_only_cases(
        flag_on, tmp_path, monkeypatch):
    service = _service(flag_on)
    repo = _init_repo(tmp_path / "source-release-new")
    one = _commit(repo, "one", {"one.txt": "one\n"})
    two = _commit(repo, "two", {"two.txt": "two\n"})
    three = _commit(repo, "three", {"three.txt": "three\n"})
    ledger_commit = "f" * 40
    with service.store.transaction(write=True) as conn:
        # Case 1: new custody release ledger row by commit.
        conn.execute(
            "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,"
            "tree_sha,released_at,actor,rule) VALUES(?,?,?,?,?,'test')",
            ("a" * 64, one, _tree(repo, one), now(), "tester"))
        # Case 2: legacy bundle-release ledger row matching only the retained
        # artifact digest for commit two (its commit_sha names another commit).
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (two, _tree(repo, two), "b" * 64, artifacts.typed_ref("b" * 64),
             b"", now()))
        conn.execute(
            "INSERT INTO state_git_bundle_releases(bundle_sha256,commit_sha,codec,"
            "base_sha256,raw_size,payload_bytes,released_at,actor,rule,rows_before,"
            "payload_before,rows_after,payload_after) VALUES(?,?,'raw',NULL,1,1,"
            "?,'tester','test',1,1,0,0)",
            ("b" * 64, ledger_commit, now()))
        # Case 3: new custody release ledger row matching only the retained
        # artifact digest for commit three.
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,"
            "retained_ref,bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (three, _tree(repo, three), "c" * 64, artifacts.typed_ref("c" * 64),
             b"", now()))
        conn.execute(
            "INSERT INTO state_git_custody_releases(bundle_sha256,commit_sha,"
            "tree_sha,released_at,actor,rule) VALUES(?,?,?,?,?,'test')",
            ("c" * 64, ledger_commit, _tree(repo, one), now(), "tester"))
    attempts = [_start(service, node=node)
                for node in ("node-a", "node-b", "node-c")]
    before = {
        table: _rows(service, table)
        for table in ("state_git_custody", "state_git_artifacts",
                      "state_git_custody_intake", "state_git_custody_pins",
                      "state_external_observations", "state_events")
    }
    git_calls = []

    def no_git(*args, **kwargs):
        git_calls.append(args)
        raise AssertionError("released re-delivery must not run Git")

    def no_open(*args, **kwargs):
        raise AssertionError("released re-delivery must not open the bundle file")

    monkeypatch.setattr(closed_git, "run", no_git)
    monkeypatch.setattr(custody, "_raw_git", no_git)
    monkeypatch.setattr(intake, "_open_source_bundle", no_open)
    monkeypatch.setattr(intake, "parse_bundle_header", no_open)
    cases = [
        (one, attempts[0], "missing-one.bundle", "d" * 64, "new-ledger.json"),
        (two, attempts[1], "missing-two.bundle", "e" * 64, "legacy-digest.json"),
        (three, attempts[2], "missing-three.bundle", "1" * 64, "custody-digest.json"),
    ]
    for commit, attempt, filename, digest, report_name in cases:
        missing_bundle = tmp_path / filename
        with pytest.raises(StateConflict) as raised:
            _report(service, attempt, tmp_path, commit,
                    {"path": str(missing_bundle), "sha256": digest},
                    name=report_name)
        assert intake.RELEASED_TOKEN in str(raised.value)
        assert "released" in str(raised.value).lower()
        assert not missing_bundle.exists()
        assert _rows(service, "state_attempts",
                     "attempt_id=?", (attempt["attempt_id"],))[0]["status"] == "running"
        assert _rows(service, "state_attempts",
                     "attempt_id=?", (attempt["attempt_id"],))[0]["observation_version"] == 0
    assert git_calls == []
    for table, rows_before in before.items():
        assert _rows(service, table) == rows_before
    assert _quarantine_child_dirs() == []


# -------------------------------------------------------------- c5 tests
def test_feature_flag_default_off_and_writer_switch_follows_it(
        home, monkeypatch):
    monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    assert custody.enabled() is False
    assert writer.enabled() is False
    for value in ("", "0", "false", "off", "no", "random"):
        monkeypatch.setenv(custody.FEATURE_ENV, value)
        assert custody.enabled() is False
        assert writer.enabled() is False
    for value in ("1", "true", "yes", "on"):
        monkeypatch.setenv(custody.FEATURE_ENV, value)
        assert custody.enabled() is True
        assert writer.enabled() is True
