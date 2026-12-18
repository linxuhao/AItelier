"""Candidate 3: quarantine intake hardening regression tests.

Covers the two C2 non-author review defects and the cleanup observations:
- quarantine directories are staged under a temporary private name with their
  intake lock already flocked and published by atomic rename, and a concurrent
  sweeper never races the mkdir-to-lock window;
- repair re-delivery verifies whole-closure contents under the shared project
  repository lock, then re-checks intake/released/closure/ref preconditions
  under the exclusive lock before mutation, and atomically replaces corrupt
  pack/object content from the verified standalone repair bundle;
- cleanup observations: no unused free_floor on sweep/recover, no dead
  sweep_dead_intakes alias, and the persistent lock-file inode is documented and
  tested as intentional lock state rather than delivery residue.
"""
from __future__ import annotations

import fcntl
import hashlib
import inspect
import os
from pathlib import Path
import stat
import subprocess
import threading
import time

import pytest

from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core.state_database import StateDatabase
from core.state_graph import StateConflict
from core.state_service import StateService

NOW = "2026-12-17T00:00:00+00:00"


# ------------------------------------------------------------------ helpers
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-c3-home",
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


def _deliver(service, project_id, commit, bundle, *, base=None, **kwargs):
    return intake.deliver_intake(
        service.store, project_id=project_id, commit_sha=commit,
        descriptor=_descriptor(bundle, base), **kwargs)


def _project_rows(service):
    with service.store.transaction() as conn:
        return {
            "intake": [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody_intake ORDER BY intake_id")],
            "pins": [dict(r) for r in conn.execute(
                "SELECT * FROM state_git_custody_pins ORDER BY pin_id")],
        }


def _quarantine_entries():
    qroot = intake.quarantine_root()
    if not qroot.exists():
        return []
    return sorted(p.name for p in qroot.iterdir())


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
    return svc


# --------------------------------------------------- a1 atomic quarantine
def test_quarantine_dir_is_staged_temp_and_published_locked(
        service, tmp_path, monkeypatch):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "one.bundle", first)
    qroot = intake.quarantine_root()
    observations = []
    real_rename = os.rename

    def spy_rename(src, dst):
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path.parent == qroot and dst_path.parent == qroot:
            lock_path = src_path / intake.INTAKE_LOCK_FILENAME
            lock_held = False
            fd = None
            if lock_path.exists():
                fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held = True
                finally:
                    os.close(fd)
            observations.append({
                "src": src_path,
                "dst": dst_path,
                "lock_exists": lock_path.exists(),
                "lock_mode": (stat.S_IMODE(os.lstat(lock_path).st_mode)
                              if lock_path.exists() else None),
                "lock_held": lock_held,
                "dst_existed_before": os.path.lexists(dst_path),
            })
        return real_rename(src, dst)

    monkeypatch.setattr(intake.os, "rename", spy_rename)
    held = intake.admit_intake(
        service.store, project_id="project-a", commit_sha=first,
        descriptor=_descriptor(bundle))
    try:
        assert len(observations) == 1
        seen = observations[0]
        assert seen["src"].name.startswith(intake.TEMP_QUARANTINE_PREFIX)
        assert seen["src"].name != seen["dst"].name
        assert seen["dst"] == held.quarantine_path
        assert seen["lock_exists"] is True
        assert seen["lock_mode"] == 0o600
        # The exclusive intake flock is already held before atomic publication.
        assert seen["lock_held"] is True
        assert seen["dst_existed_before"] is False
        assert held.quarantine_path.is_dir()
        assert not seen["src"].exists()
        assert intake.intake_is_live(held.intake_id) is True
        assert _quarantine_entries() == [held.intake_id]
    finally:
        intake._fail_intake_after_admission(held)
    assert _quarantine_entries() == []


def test_concurrent_admissions_and_sweeps_have_no_false_lock_failures_or_leftovers(
        service, enabled_env):
    repo = enabled_env / "concurrent-src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Test")
    _git(repo, "config", "user.email", "custody-test@example.invalid")
    commits = [
        _commit_work(repo, f"file-{i}.txt", f"content {i}\n", f"commit {i}")
        for i in range(8)
    ]
    work_items = []
    for commit in commits:
        bundle = _bundle(repo, enabled_env / f"bundle-{commit[:8]}.bundle", commit)
        work_items.append((commit, bundle))
    # Widen the staging-to-lock and publish-to-row windows so sweeps run while
    # admissions are between temp-dir creation and row insertion.
    real_create_lock = intake._create_intake_lock_file
    real_insert = intake._insert_admission_rows

    def delayed_create_lock(directory):
        time.sleep(0.002)
        return real_create_lock(directory)

    def delayed_insert(store, **kwargs):
        time.sleep(0.003)
        return real_insert(store, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(intake, "_create_intake_lock_file", delayed_create_lock)
    monkeypatch.setattr(intake, "_insert_admission_rows", delayed_insert)
    try:
        queues = [work_items[i::4] for i in range(4)]
        barrier = threading.Barrier(len(queues))
        stop = threading.Event()
        lock = threading.Lock()
        results = []
        delivery_errors = []
        sweep_errors = []
        sweep_outcome_errors = []
        false_lock_failures = []
        sweep_count = [0]

        def deliverer(items):
            try:
                barrier.wait(timeout=30)
            except threading.BrokenBarrierError:  # pragma: no cover
                pass
            for commit, bundle in items:
                try:
                    result = _deliver(service, "project-a", commit, bundle)
                    with lock:
                        results.append(result["commit_sha"])
                except BaseException as exc:  # pragma: no cover - asserted below
                    detail = f"{commit[:8]} {type(exc).__name__}: {exc}"
                    with lock:
                        delivery_errors.append(detail)
                        if "custody intake quarantine lock is already held" in str(exc):
                            false_lock_failures.append(detail)

        def sweeper():
            while not stop.is_set():
                try:
                    outcomes = intake.sweep_intakes(service.store)
                except BaseException as exc:  # pragma: no cover - asserted below
                    with lock:
                        sweep_errors.append(f"{type(exc).__name__}: {exc}")
                    continue
                with lock:
                    sweep_count[0] += 1
                    for outcome in outcomes:
                        if outcome.get("action") == "error":
                            sweep_outcome_errors.append(dict(outcome))

        sweep_threads = [threading.Thread(target=sweeper, daemon=True)
                         for _ in range(3)]
        deliver_threads = [threading.Thread(target=deliverer, args=(items,),
                                             daemon=True)
                           for items in queues]
        for thread in sweep_threads:
            thread.start()
        for thread in deliver_threads:
            thread.start()
        for thread in deliver_threads:
            thread.join(timeout=120)
        stop.set()
        for thread in sweep_threads:
            thread.join(timeout=120)
        assert all(not thread.is_alive() for thread in deliver_threads)
        assert all(not thread.is_alive() for thread in sweep_threads)
        assert sweep_count[0] > 0
        intake.sweep_intakes(service.store)
        intake.sweep_intakes(service.store)
        assert false_lock_failures == []
        assert delivery_errors == []
        assert sweep_errors == []
        assert sweep_outcome_errors == []
        assert sorted(results) == sorted(commits)
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_entries() == []
        project_repo = custody.project_repo_path("project-a")
        assert not any("/pins/" in line for line in _git(
            project_repo, "for-each-ref", "--format=%(refname)").stdout.splitlines())
        with service.store.transaction() as conn:
            present = {r["commit_sha"] for r in conn.execute(
                "SELECT commit_sha FROM state_git_custody "
                "WHERE project_id='project-a' AND state='present'")}
        assert present == set(commits)
    finally:
        monkeypatch.undo()


# ------------------------------------------- a2 deterministic sweep races
def test_sweep_skips_live_staging_dir_before_lock_file_is_created(
        service, tmp_path, monkeypatch):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "stage.bundle", first)
    entered = threading.Event()
    release = threading.Event()
    seen = {}
    real_create_lock = intake._create_intake_lock_file

    def paused_create_lock(directory):
        seen["temp_dir"] = Path(directory)
        entered.set()
        if not release.wait(timeout=15):  # pragma: no cover
            raise AssertionError("staging pause was never released")
        return real_create_lock(directory)

    monkeypatch.setattr(intake, "_create_intake_lock_file", paused_create_lock)
    outcome = {}

    def admit():
        try:
            outcome["held"] = intake.admit_intake(
                service.store, project_id="project-a", commit_sha=first,
                descriptor=_descriptor(bundle))
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=admit, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=15)
        temp_dir = seen["temp_dir"]
        assert temp_dir.parent == intake.quarantine_root()
        assert temp_dir.name.startswith(intake.TEMP_QUARANTINE_PREFIX)
        assert temp_dir.is_dir()
        assert not (temp_dir / intake.INTAKE_LOCK_FILENAME).exists()
        sweeps = intake.sweep_intakes(service.store)
        assert temp_dir.is_dir()
        assert not any(o["intake_id"] == temp_dir.name
                       and o["action"] == "orphan_removed" for o in sweeps)
        assert not any(o["action"] == "error" for o in sweeps)
        release.set()
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        held = outcome["held"]
        assert held.quarantine_path.is_dir()
        assert not temp_dir.exists()
        assert held.quarantine_path.name.endswith(held.intake_id)
        assert intake.intake_is_live(held.intake_id) is True
        intake._fail_intake_after_admission(held)
        assert _quarantine_entries() == []
    finally:
        release.set()
        thread.join(timeout=5)


def test_sweep_skips_live_staging_dir_before_flock_is_acquired(
        service, tmp_path, monkeypatch):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "stage-flock.bundle", first)
    entered = threading.Event()
    release = threading.Event()
    seen = {}
    real_acquire = intake._acquire_intake_lock

    def paused_acquire(fd):
        # The lock file exists now but is not yet flocked by its creator.
        try:
            seen["lock_path"] = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:  # pragma: no cover - diagnostic only
            seen["lock_path"] = None
        entered.set()
        if not release.wait(timeout=15):  # pragma: no cover
            raise AssertionError("flock pause was never released")
        return real_acquire(fd)

    monkeypatch.setattr(intake, "_acquire_intake_lock", paused_acquire)
    outcome = {}

    def admit():
        try:
            outcome["held"] = intake.admit_intake(
                service.store, project_id="project-a", commit_sha=first,
                descriptor=_descriptor(bundle))
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=admit, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=15)
        lock_path = seen["lock_path"]
        assert lock_path is not None
        assert lock_path.parent.parent == intake.quarantine_root()
        assert lock_path.parent.name.startswith(intake.TEMP_QUARANTINE_PREFIX)
        assert lock_path.exists()
        sweeps = intake.sweep_intakes(service.store)
        assert lock_path.exists()
        assert lock_path.parent.is_dir()
        assert not any(o["intake_id"] == lock_path.parent.name
                       and o["action"] == "orphan_removed" for o in sweeps)
        assert not any(o["action"] == "error" for o in sweeps)
        release.set()
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        held = outcome["held"]
        assert held.quarantine_path.is_dir()
        assert intake.intake_is_live(held.intake_id) is True
        intake._fail_intake_after_admission(held)
        assert _quarantine_entries() == []
    finally:
        release.set()
        thread.join(timeout=5)


def test_dead_lockless_and_dead_staging_dirs_clean_idempotently(
        service, tmp_path):
    qroot = intake.quarantine_root()
    qroot.mkdir(parents=True, exist_ok=True)
    os.chmod(qroot, 0o700)
    dead_final = qroot / "intake-dead-lockless"
    dead_final.mkdir(mode=0o700)
    (dead_final / "input.bundle").write_bytes(b"stale")
    dead_temp = qroot / (intake.TEMP_QUARANTINE_PREFIX + "dead-staging")
    dead_temp.mkdir(mode=0o700)
    lock_fd = os.open(dead_temp / intake.INTAKE_LOCK_FILENAME,
                      os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(lock_fd)
    outcomes = intake.sweep_intakes(service.store)
    by_name = {o["intake_id"]: o for o in outcomes}
    assert by_name["intake-dead-lockless"]["action"] == "orphan_removed"
    assert by_name["intake-dead-lockless"]["quarantine_removed"] is True
    assert by_name[dead_temp.name]["action"] == "orphan_removed"
    assert by_name[dead_temp.name]["quarantine_removed"] is True
    assert not dead_final.exists()
    assert not dead_temp.exists()
    assert _quarantine_entries() == []
    assert intake.sweep_intakes(service.store) == []
    # A temp-named directory whose lock is held live is skipped, never removed.
    live_temp = qroot / (intake.TEMP_QUARANTINE_PREFIX + "live-staging")
    live_temp.mkdir(mode=0o700)
    live_lock = live_temp / intake.INTAKE_LOCK_FILENAME
    held_fd = os.open(live_lock, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    fcntl.flock(held_fd, fcntl.LOCK_EX)
    try:
        skipped = intake.sweep_intakes(service.store)
        assert any(o["intake_id"] == live_temp.name
                   and o["action"] == "live_skipped_orphan" for o in skipped)
        assert live_temp.is_dir()
        assert live_lock.exists()
    finally:
        fcntl.flock(held_fd, fcntl.LOCK_UN)
        os.close(held_fd)
    cleaned = intake.sweep_intakes(service.store)
    assert any(o["intake_id"] == live_temp.name
               and o["action"] == "orphan_removed" for o in cleaned)
    assert not live_temp.exists()
    assert _quarantine_entries() == []


# ----------------------------------------- a3 repair verification lock scope
def test_repair_content_verification_runs_under_shared_repo_lock(
        service, tmp_path, monkeypatch):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "repair.bundle", first)
    _deliver(service, "project-a", first, bundle)
    project_repo = custody.project_repo_path("project-a")
    entered = threading.Event()
    release = threading.Event()
    observed = {}
    real_verify = intake._verify_closure_contents

    def slowed_verify(repo_arg, closure):
        repo_path = Path(repo_arg)
        try:
            with custody.exclusive_repo_lock(repo_path, blocking=False):
                observed["exclusive_free_inside_verify"] = True
        except BlockingIOError:
            observed["exclusive_free_inside_verify"] = False
        with custody.shared_repo_lock(repo_path, blocking=False) as lock_path:
            observed["shared_lock_path"] = lock_path
        entered.set()
        if not release.wait(timeout=15):  # pragma: no cover
            raise AssertionError("verification pause was never released")
        return real_verify(repo_arg, closure)

    monkeypatch.setattr(intake, "_verify_closure_contents", slowed_verify)
    outcome = {}

    def repair():
        try:
            outcome["result"] = _deliver(service, "project-a", first, bundle)
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=repair, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=15)
        assert observed["exclusive_free_inside_verify"] is False
        assert observed["shared_lock_path"] == custody.repo_lock_path(project_repo)
        # A concurrent shared-lock reader proceeds while verification is slowed.
        with custody.shared_repo_lock(project_repo, blocking=False):
            pass
        with pytest.raises(BlockingIOError):
            with custody.exclusive_repo_lock(project_repo, blocking=False):
                pass
        release.set()
        thread.join(timeout=60)
        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        result = outcome["result"]
        assert result["kind"] == "repair"
        assert result["missing_objects_packed"] == 0
        assert _project_rows(service) == {"intake": [], "pins": []}
        assert _quarantine_entries() == []
    finally:
        release.set()
        thread.join(timeout=5)


@pytest.mark.parametrize("mutation", ["released", "intake_abandoned", "ref_conflict"])
def test_repair_rechecks_preconditions_under_exclusive_lock_before_mutation(
        service, tmp_path, monkeypatch, mutation):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "recheck.bundle", first)
    first_result = _deliver(service, "project-a", first, bundle)
    project_repo = custody.project_repo_path("project-a")
    tree = _git(repo, "rev-parse", first + "^{tree}").stdout.strip()
    entered = threading.Event()
    release = threading.Event()
    real_verify = intake._verify_closure_contents

    def slowed_verify(repo_arg, closure):
        entered.set()
        if not release.wait(timeout=15):  # pragma: no cover
            raise AssertionError("verification pause was never released")
        return real_verify(repo_arg, closure)

    monkeypatch.setattr(intake, "_verify_closure_contents", slowed_verify)
    outcome = {}

    def repair():
        try:
            outcome["result"] = _deliver(service, "project-a", first, bundle)
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=repair, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=15)
        if mutation == "released":
            with service.store.transaction(write=True) as conn:
                conn.execute(
                    "UPDATE state_git_custody SET state='released', released_at=? "
                    "WHERE project_id='project-a' AND commit_sha=?", (NOW, first))
        elif mutation == "intake_abandoned":
            with service.store.transaction(write=True) as conn:
                rows = conn.execute(
                    "SELECT intake_id FROM state_git_custody_intake WHERE commit_sha=? "
                    "AND state='verified'", (first,)).fetchall()
                assert len(rows) == 1
                conn.execute(
                    "UPDATE state_git_custody_intake SET state='abandoned' "
                    "WHERE intake_id=?", (rows[0]["intake_id"],))
        else:
            _git(project_repo, "update-ref", custody.custody_ref(first), tree)
        release.set()
        thread.join(timeout=60)
        assert not thread.is_alive()
        assert "error" in outcome, outcome
        error = outcome["error"]
        assert isinstance(error, StateConflict)
        if mutation == "released":
            assert intake.RELEASED_TOKEN in str(error)
        elif mutation == "intake_abandoned":
            assert "no longer active" in str(error)
        else:
            assert "different commit" in str(error)
        with service.store.transaction() as conn:
            artifact = dict(conn.execute(
                "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
                (first,)).fetchone())
            custody_row = dict(conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id='project-a' "
                "AND commit_sha=?", (first,)).fetchone())
        assert artifact["tree_sha"] == first_result["tree_sha"]
        assert artifact["bundle_sha256"] == first_result["bundle_sha256"]
        if mutation == "ref_conflict":
            assert custody_row["state"] == "present"
            assert custody.ref_value(project_repo, custody.custody_ref(first)) == tree
        elif mutation == "intake_abandoned":
            assert custody_row["state"] == "present"
            assert custody.ref_value(
                project_repo, custody.custody_ref(first)) == first
        assert _quarantine_entries() == []
    finally:
        release.set()
        thread.join(timeout=5)


def test_corrupt_packed_blob_repair_replacement_under_shared_lock(
        service, tmp_path, monkeypatch):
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
    observed = {}
    real_verify = intake._verify_closure_contents

    def inspected_verify(repo_arg, closure):
        repo_path = Path(repo_arg)
        try:
            with custody.exclusive_repo_lock(repo_path, blocking=False):
                observed["exclusive_free_inside_verify"] = True
        except BlockingIOError:
            observed["exclusive_free_inside_verify"] = False
        with custody.shared_repo_lock(repo_path, blocking=False):
            observed["shared_reader_proceeds"] = True
        return real_verify(repo_arg, closure)

    monkeypatch.setattr(intake, "_verify_closure_contents", inspected_verify)
    with service.store.transaction() as conn:
        custody_before = dict(conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id='project-a' "
            "AND commit_sha=?", (commit,)).fetchone())
        artifact_before = dict(conn.execute(
            "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
            (commit,)).fetchone())
    refs_before = _git(project_repo, "for-each-ref").stdout
    repaired = _deliver(service, "project-a", commit, bundle)
    assert repaired["kind"] == "repair"
    assert repaired["pack_replaced"] is True
    assert observed == {
        "exclusive_free_inside_verify": False,
        "shared_reader_proceeds": True,
    }
    assert custody_before["closure_sha256"] == original["closure_sha256"]
    assert custody_before["tree_sha"] == tree
    with service.store.transaction() as conn:
        present_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id='project-a' "
            "AND commit_sha=?", (commit,))]
        artifact_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM state_git_artifacts WHERE commit_sha=?", (commit,))]
        intake_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM state_git_custody_intake WHERE commit_sha=?", (commit,))]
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
    intake.sweep_intakes(service.store, project_id="project-a")
    assert _project_rows(service) == {"intake": [], "pins": []}
    assert _quarantine_entries() == []
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit


# ------------------------------------------------------------ a4 cleanup
def test_cleanup_free_floor_removed_alias_removed_and_lock_inode_persistent(
        service, tmp_path):
    assert "free_floor" not in inspect.signature(intake.recover_intake).parameters
    assert "free_floor" not in inspect.signature(intake.sweep_intakes).parameters
    assert not hasattr(intake, "sweep_dead_intakes")
    lock_doc = (custody.repo_lock_path.__doc__ or "").lower()
    assert "inode" in lock_doc and "persist" in lock_doc

    repo, first, second = _new_source(tmp_path)
    first_bundle = _bundle(repo, tmp_path / "first.bundle", first)
    second_bundle = _bundle(repo, tmp_path / "second.bundle", second)
    _deliver(service, "project-a", first, first_bundle)
    project_repo = custody.project_repo_path("project-a")
    lock_path = project_repo / custody.LOCK_FILENAME
    assert lock_path.is_file() and not lock_path.is_symlink()
    lock_st = os.lstat(lock_path)
    assert stat.S_ISREG(lock_st.st_mode)
    assert stat.S_IMODE(lock_st.st_mode) == 0o600
    assert lock_st.st_size == 0
    inode_before = lock_st.st_ino
    root = custody.ensure_custody_root()
    root_lock = root / custody.ROOT_LOCK_FILENAME
    assert root_lock.is_file() and not root_lock.is_symlink()
    assert stat.S_IMODE(os.lstat(root_lock).st_mode) == 0o600
    assert os.lstat(root_lock).st_size == 0
    # Only the documented persistent lock files remain; no git-side *.lock
    # residue (such as index.lock/packed-refs.lock) survives a delivery.
    assert sorted(p.relative_to(project_repo)
                  for p in project_repo.rglob("*.lock")) == [
        Path(custody.LOCK_FILENAME)]
    assert _quarantine_entries() == []

    _deliver(service, "project-a", second, second_bundle)
    after_st = os.lstat(lock_path)
    assert after_st.st_ino == inode_before
    assert after_st.st_size == 0
    assert stat.S_IMODE(after_st.st_mode) == 0o600
    assert sorted(p.relative_to(project_repo)
                  for p in project_repo.rglob("*.lock")) == [
        Path(custody.LOCK_FILENAME)]
    assert _quarantine_entries() == []


def test_feature_flag_remains_default_off(tmp_path, monkeypatch):
    monkeypatch.delenv(custody.FEATURE_ENV, raising=False)
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home-default-off"))
    assert custody.FEATURE_ENV == "AITELIER_STATE_GIT_CUSTODY"
    assert custody.enabled() is False
    with pytest.raises(StateConflict, match="disabled"):
        intake._require_enabled("custody intake sweep")
    assert not (tmp_path / "home-default-off" / "state-git-custody").exists()
