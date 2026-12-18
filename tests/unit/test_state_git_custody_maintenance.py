"""Per-project platform Git custody maintenance and corrupt-pack repair.

Covers design/state_platform_git_custody.md sections 3.2, 5.2, 8.8 and the
owner's 2026-12-17 S6 ruling:

* periodic per-project ``git fsck --strict --no-reflogs`` records
  ``state_git_fsck_runs``, alerts/logs naming the project on corruption, and
  never makes healthy deliveries/materializations scan unrelated objects;
* first-launch pack consolidation records ``state_git_gc_runs`` under the
  exclusive project repo lock running ONLY ``git repack -a -d`` (no ref
  deletion, no ``git prune``, no new-store release) and preserves all refs and
  present closures;
* an exact repair re-delivery of a present (not released) custody commit
  atomically replaces corrupt pack/object content from verified bundle bytes
  under the exclusive repo lock; mismatched digest/closure refuses with the
  repository unchanged, released commits stay refused and the old store is
  untouched;
* the maintenance tool defaults to a read-only safe inventory/plan; ``--apply``
  requires explicit action flags and the feature flag (default-off).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from core import state_git_custody as custody
from core import state_git_custody_intake as intake
from core import state_git_custody_maintenance as maintenance
from core import state_git_custody_reads as reads
from core.state_database import StateDatabase
from core.state_graph import StateConflict
from core.state_service import StateService

ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-18T00:00:00+00:00"


# ------------------------------------------------------------------ helpers
def _git_env(extra=None):
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_")}
    env.update(
        HOME="/nonexistent-custody-maint-home", LC_ALL="C",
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


def _git(repo, *args, input=None, check=True, env_extra=None, text=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True,
        text=text, env=_git_env(env_extra), check=False)
    if check and result.returncode != 0:
        stderr = result.stderr if text else result.stderr.decode("utf-8", "replace")
        raise AssertionError(f"git {' '.join(args)} failed: {stderr[-500:]}")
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
        if (isinstance(rev, str) and len(rev) == 40
                and all(ch in "0123456789abcdef" for ch in rev)):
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


def _descriptor(bundle, base=None, sha256=None):
    desc = {"path": bundle["path"], "sha256": sha256 or bundle["sha256"]}
    if base is not None:
        desc["base_commit"] = base
    return desc


def _deliver(service, project_id, commit, bundle, *, base=None, **kwargs):
    return intake.deliver_intake(
        service.store, project_id=project_id, commit_sha=commit,
        descriptor=_descriptor(bundle, base), free_floor=0, **kwargs)


def _materialize(service, project_id, commit, tmp_path, name=None):
    destination = tmp_path / (name or f"dest-{commit[:8]}")
    _git(tmp_path, "init", "-q", "--bare", "--template=", str(destination))
    result = reads.materialize_project_base(
        service.store, project_id, commit, str(destination))
    assert result is not None
    assert _git(destination, "rev-parse", commit + "^{commit}").stdout.strip() == commit
    assert _git(destination, "fsck", "--strict", check=False).returncode == 0
    return destination


def _blob_sha1(repo, oid):
    raw = _git(repo, "cat-file", "blob", oid, text=False).stdout
    return hashlib.sha1(
        f"blob {len(raw)}\0".encode() + raw).hexdigest()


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


def _reload_tool():
    path = ROOT / "tools" / "maintain_platform_custody.py"
    spec = importlib.util.spec_from_file_location(
        "maintain_platform_custody_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _corrupt_packed_blob(project_repo, blob_oid):
    corrupted = None
    for pack in sorted((project_repo / "objects" / "pack").glob("*.pack")):
        idx = pack.with_suffix(".idx")
        listing = _git(project_repo, "verify-pack", "-v", str(idx)).stdout
        for line in listing.splitlines():
            fields = line.split()
            if len(fields) >= 5 and fields[0] == blob_oid:
                packed_size = int(fields[3])
                offset = int(fields[4])
                assert packed_size > 20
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
    return corrupted


def _corrupt_unrelated_loose_object(project_repo):
    oid = hashlib.sha1(b"blob 0\0" + b"unrelated-corrupt").hexdigest()
    obj_dir = project_repo / "objects" / oid[:2]
    obj_dir.mkdir(parents=True, exist_ok=True)
    (obj_dir / oid[2:]).write_bytes(b"corrupt-unrelated-object")
    return oid


def _repo_snapshot(repo):
    refs = _git(repo, "for-each-ref",
                "--format=%(objectname) %(refname)").stdout
    objects = {}
    obj_root = Path(repo) / "objects"
    for path in sorted(obj_root.rglob("*")):
        if path.is_file():
            objects[str(path.relative_to(obj_root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return {"refs": refs, "objects": objects}


def _refs_set(repo):
    out = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)").stdout
    return sorted(line for line in out.splitlines() if line.strip())


def _closure_complete(repo, commit):
    listing = _git(repo, "rev-list", "--objects", "--missing=print",
                   "--no-object-names", commit).stdout
    return [line for line in listing.splitlines() if line.startswith("?")] == []


def _reachable_oids(repo, commits):
    out = _git(repo, "rev-list", "--objects", "--no-object-names", *commits).stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def _fsck_rows(service, project_id=None):
    with service.store.transaction() as conn:
        if project_id is None:
            rows = conn.execute(
                "SELECT * FROM state_git_fsck_runs ORDER BY checked_at, run_id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM state_git_fsck_runs WHERE project_id=? "
                "ORDER BY checked_at, run_id", (project_id,)).fetchall()
        return [dict(row) for row in rows]


def _gc_rows(service, project_id=None):
    with service.store.transaction() as conn:
        if project_id is None:
            rows = conn.execute(
                "SELECT * FROM state_git_gc_runs ORDER BY started_at, run_id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM state_git_gc_runs WHERE project_id=? "
                "ORDER BY started_at, run_id", (project_id,)).fetchall()
        return [dict(row) for row in rows]


def _quarantine_entries(tmp_path):
    qroot = tmp_path / "aitelier-home" / "state-git-custody" / "quarantine"
    if not qroot.exists():
        return []
    return sorted(qroot.iterdir())


# ------------------------------------------------------- m1 periodic fsck
def test_fsck_records_healthy_detects_unrelated_corruption_and_isolates_projects(
        service, tmp_path, caplog):
    repo, first, second = _new_source(tmp_path)
    _deliver(service, "project-a", first,
             _bundle(repo, tmp_path / "first.bundle", first))
    other_repo, other_first, _ = _new_source(tmp_path, "other-src")
    _deliver(service, "project-b", other_first,
             _bundle(other_repo, tmp_path / "other.bundle", other_first))
    project_a_repo = custody.project_repo_path("project-a")

    # Inject corruption into an unrelated loose object of project-a.
    _corrupt_unrelated_loose_object(project_a_repo)

    # A healthy commit's normal delivery and materialization still succeed:
    # delivery does not run a per-delivery full-repository fsck.
    second_bundle = _bundle(
        repo, tmp_path / "second.bundle", second, f"^{first}")
    delivered = _deliver(service, "project-a", second, second_bundle, base=first)
    assert delivered["commit_sha"] == second
    destination = _materialize(service, "project-a", second, tmp_path)
    expected_tree = _git(repo, "rev-parse", second + "^{tree}").stdout.strip()
    assert _git(destination, "rev-parse", second + "^{tree}").stdout.strip() == expected_tree

    with caplog.at_level(logging.ERROR,
                         logger="aitelier.state_git_custody_maintenance"):
        result_a = maintenance.fsck_project(service.store, "project-a")
    assert result_a["ok"] is False
    assert result_a["errors"] > 0
    assert "project-a" in (result_a["alert"] or "")
    assert any("project-a" in record.getMessage() for record in caplog.records)
    rows_a = _fsck_rows(service, "project-a")
    assert len(rows_a) == 1
    row_a = rows_a[0]
    assert row_a["run_id"] == result_a["run_id"]
    assert row_a["ok"] == 0 and row_a["errors"] > 0
    assert row_a["checked_at"]
    assert row_a["object_count"] > 0
    assert row_a["object_bytes"] > 0

    result_b = maintenance.fsck_project(service.store, "project-b")
    assert result_b["ok"] is True
    assert result_b["errors"] == 0
    assert result_b["alert"] is None
    row_b = _fsck_rows(service, "project-b")[0]
    assert row_b["ok"] == 1 and row_b["errors"] == 0
    assert row_b["object_count"] > 0 and row_b["object_bytes"] > 0


def test_corrupt_commit_materialization_refuses_by_name_healthy_project_serves(
        service, tmp_path):
    repo, first, _ = _new_source(tmp_path)
    payload = b"".join(
        hashlib.sha512(str(i).encode()).digest() for i in range(1000))
    second = _commit_work(repo, "big.bin", payload, "second")
    _deliver(service, "project-a", first,
             _bundle(repo, tmp_path / "first.bundle", first))
    _deliver(service, "project-a", second,
             _bundle(repo, tmp_path / "second.bundle", second, f"^{first}"),
             base=first)
    project_a_repo = custody.project_repo_path("project-a")
    second_blob = _git(repo, "rev-parse", second + ":big.bin").stdout.strip()
    _corrupt_packed_blob(project_a_repo, second_blob)

    with pytest.raises(StateConflict) as raised:
        _materialize(service, "project-a", second, tmp_path, name="dest-second")
    message = str(raised.value)
    assert second in message
    lowered = message.lower()
    assert ("corrupt" in lowered or "missing" in lowered
            or "materialization failed" in lowered)

    # The healthy first commit still materializes and the periodic fsck reports
    # the corrupt commit's project as failed while another project is healthy.
    healthy_dest = _materialize(service, "project-a", first, tmp_path, name="dest-first")
    assert _git(healthy_dest, "rev-parse", first + "^{commit}").stdout.strip() == first
    result_a = maintenance.fsck_project(service.store, "project-a")
    assert result_a["ok"] is False and result_a["errors"] > 0
    other_repo, other_first, _ = _new_source(tmp_path, "other-src")
    _deliver(service, "project-b", other_first,
             _bundle(other_repo, tmp_path / "other.bundle", other_first))
    result_b = maintenance.fsck_project(service.store, "project-b")
    assert result_b["ok"] is True and result_b["errors"] == 0


# ------------------------------------------- m2 first-launch pack consolidation
def test_repack_only_runs_repack_a_d_preserves_refs_and_closures_and_records(
        service, tmp_path, monkeypatch):
    repo, first, second = _new_source(tmp_path)
    _deliver(service, "project-a", first,
             _bundle(repo, tmp_path / "first.bundle", first))
    _deliver(service, "project-a", second,
             _bundle(repo, tmp_path / "second.bundle", second, f"^{first}"),
             base=first)
    other_repo, other_first, _ = _new_source(tmp_path, "other-src")
    _deliver(service, "project-b", other_first,
             _bundle(other_repo, tmp_path / "other.bundle", other_first))

    project_repo = custody.project_repo_path("project-a")
    other_project_repo = custody.project_repo_path("project-b")
    refs_before = _refs_set(project_repo)
    reachable_before = _reachable_oids(project_repo, [first, second])
    other_packs_before = sorted(
        p.name for p in (other_project_repo / "objects" / "pack").iterdir())
    packs_before = list((project_repo / "objects" / "pack").glob("*.pack"))
    assert len(packs_before) >= 1

    commands = []
    original_run = maintenance._run_git

    def spy_run(repo_arg, *args, **kwargs):
        commands.append((str(repo_arg), tuple(str(a) for a in args)))
        return original_run(repo_arg, *args, **kwargs)

    monkeypatch.setattr(maintenance, "_run_git", spy_run)
    result = maintenance.repack_project(service.store, "project-a")
    assert result["result"] == maintenance.GC_RESULT_OK
    assert result["alert"] is None
    assert result["finished_at"]
    assert result["packs_before"] >= 1
    assert result["packs_after"] <= result["packs_before"]
    assert result["object_count_before"] == result["object_count_after"]
    assert result["reclaimed_bytes"] == max(
        0, result["object_bytes_before"] - result["object_bytes_after"])
    pack_commands = [args for _cwd, args in commands if "repack" in args]
    assert pack_commands == [("repack", "-a", "-d")]
    all_args = [args for _cwd, args in commands]
    assert not any("prune" in args for args in all_args)
    assert not any("update-ref" in args and "-d" in args for args in all_args)

    # No ref deleted, every present closure and object preserved.
    assert _refs_set(project_repo) == refs_before
    assert _closure_complete(project_repo, first)
    assert _closure_complete(project_repo, second)
    assert _reachable_oids(project_repo, [first, second]) == reachable_before
    # Other project untouched; no new-store release rows were created.
    assert sorted(p.name for p in (other_project_repo / "objects" / "pack").iterdir()) \
        == other_packs_before
    with service.store.transaction() as conn:
        assert conn.execute(
            "SELECT count(*) FROM state_git_custody_releases").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM state_git_custody WHERE project_id='project-a' "
            "AND state='present'").fetchone()[0] == 2
        row = conn.execute(
            "SELECT * FROM state_git_gc_runs WHERE project_id='project-a' "
            "AND run_id=?", (result["run_id"],)).fetchone()
    assert row is not None
    assert row["result"] == "ok"
    assert row["started_at"] and row["finished_at"]
    assert row["packs_before"] == result["packs_before"]
    assert row["packs_after"] == result["packs_after"]
    assert row["object_count_before"] == row["object_count_after"]
    assert row["object_bytes_before"] == result["object_bytes_before"]
    assert row["object_bytes_after"] == result["object_bytes_after"]
    assert row["reclaimed_bytes"] == result["reclaimed_bytes"]
    assert row["detail"] and "repack-a-d" in row["detail"]


def test_repack_waits_for_exclusive_project_repo_lock(service, tmp_path):
    repo, first, _ = _new_source(tmp_path)
    _deliver(service, "project-a", first,
             _bundle(repo, tmp_path / "first.bundle", first))
    project_repo = custody.project_repo_path("project-a")
    outcome = {}

    def run():
        try:
            outcome["result"] = maintenance.repack_project(
                service.store, "project-a")
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    with custody.shared_repo_lock(project_repo):
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.2)
        assert thread.is_alive()
        assert "result" not in outcome
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["result"]["result"] == maintenance.GC_RESULT_OK


# ------------------------------------------------- m3 corrupt pack replacement
def _payload_commit(tmp_path, name="payload-src"):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Custody Test")
    _git(repo, "config", "user.email", "custody-test@example.invalid")
    payload = b"".join(
        hashlib.sha512(str(i).encode()).digest() for i in range(4000))
    (repo / "payload.bin").write_bytes(payload)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "payload", env_extra=_commit_env())
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, commit, payload


def test_exact_repair_replaces_corrupt_pack_and_restores_exact_materialization(
        service, tmp_path):
    repo, commit, payload = _payload_commit(tmp_path)
    bundle = _bundle(repo, tmp_path / "payload.bundle", commit)
    original = _deliver(service, "project-a", commit, bundle)
    project_repo = custody.project_repo_path("project-a")
    blob_oid = _git(repo, "rev-parse", commit + ":payload.bin").stdout.strip()
    tree = _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()
    refs_before = _refs_set(project_repo)
    pack_before = _corrupt_packed_blob(project_repo, blob_oid)
    assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                check=False).returncode != 0
    with service.store.transaction() as conn:
        custody_before = dict(conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id='project-a' "
            "AND commit_sha=?", (commit,)).fetchone())
        artifact_before = dict(conn.execute(
            "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
            (commit,)).fetchone())
    # Old-store tables are untouched by this repair.
    with service.store.transaction() as conn:
        old_store_before = conn.execute(
            "SELECT count(*) FROM state_git_bundle_store").fetchone()[0]
        old_releases_before = conn.execute(
            "SELECT count(*) FROM state_git_bundle_releases").fetchone()[0]

    repaired = _deliver(service, "project-a", commit, bundle)
    assert repaired["kind"] == "repair"
    assert repaired["closure_sha256"] == original["closure_sha256"]
    assert repaired["pack_replaced"] is True
    assert repaired["repaired_object_count"] >= 1
    assert repaired["repaired_packs"] >= 1
    assert repaired["artifact_created"] is False
    assert repaired["custody_created"] is False
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _refs_set(project_repo) == refs_before
    assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                check=False).returncode == 0
    assert _blob_sha1(project_repo, blob_oid) == blob_oid
    assert _git(project_repo, "cat-file", "-s", blob_oid).stdout.strip() == str(len(payload))
    with service.store.transaction() as conn:
        assert dict(conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id='project-a' "
            "AND commit_sha=?", (commit,)).fetchone()) == custody_before
        assert dict(conn.execute(
            "SELECT * FROM state_git_artifacts WHERE commit_sha=?",
            (commit,)).fetchone()) == artifact_before
        assert conn.execute(
            "SELECT count(*) FROM state_git_bundle_store").fetchone()[0] == old_store_before
        assert conn.execute(
            "SELECT count(*) FROM state_git_bundle_releases").fetchone()[0] \
            == old_releases_before
        assert conn.execute(
            "SELECT count(*) FROM state_git_custody_intake").fetchone()[0] == 0
    destination = _materialize(service, "project-a", commit, tmp_path)
    assert _git(destination, "rev-parse", commit + "^{tree}").stdout.strip() == tree
    assert _blob_sha1(destination, blob_oid) == blob_oid
    assert _quarantine_entries(tmp_path) == []
    fsck_after = maintenance.fsck_project(service.store, "project-a")
    assert fsck_after["ok"] is True and fsck_after["errors"] == 0
    assert not pack_before.exists()  # the corrupt pack was replaced


def test_repair_replaces_corrupt_packed_commit_object(service, tmp_path):
    repo, commit, payload = _payload_commit(tmp_path, "commit-corrupt-src")
    bundle = _bundle(repo, tmp_path / "payload.bundle", commit)
    original = _deliver(service, "project-a", commit, bundle)
    project_repo = custody.project_repo_path("project-a")
    tree = _git(repo, "rev-parse", commit + "^{tree}").stdout.strip()
    _corrupt_packed_blob(project_repo, commit)
    assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                check=False).returncode != 0
    repaired = _deliver(service, "project-a", commit, bundle)
    assert repaired["kind"] == "repair"
    assert repaired["pack_replaced"] is True
    assert repaired["closure_sha256"] == original["closure_sha256"]
    assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                check=False).returncode == 0
    assert _git(project_repo, "rev-parse", commit + "^{commit}").stdout.strip() == commit
    destination = _materialize(service, "project-a", commit, tmp_path)
    assert _git(destination, "rev-parse", commit + "^{tree}").stdout.strip() == tree
    blob_oid = _git(repo, "rev-parse", commit + ":payload.bin").stdout.strip()
    assert _blob_sha1(destination, blob_oid) == blob_oid


def test_repair_mismatch_refuses_and_leaves_corrupt_repository_unchanged(
        service, tmp_path):
    repo, commit, _payload = _payload_commit(tmp_path)
    bundle = _bundle(repo, tmp_path / "payload.bundle", commit)
    _deliver(service, "project-a", commit, bundle)
    project_repo = custody.project_repo_path("project-a")
    blob_oid = _git(repo, "rev-parse", commit + ":payload.bin").stdout.strip()
    _corrupt_packed_blob(project_repo, blob_oid)
    before = _repo_snapshot(project_repo)

    # Descriptor digest mismatch refuses before any repository mutation.
    with pytest.raises(StateConflict, match="digest mismatch"):
        intake.deliver_intake(
            service.store, project_id="project-a", commit_sha=commit,
            descriptor=_descriptor(bundle, sha256="0" * 64), free_floor=0)
    assert _repo_snapshot(project_repo) == before

    # A bundle for another commit reported under the custody commit refuses.
    other_repo, other_commit, _ = _new_source(tmp_path, "wrong-src")
    assert other_commit != commit
    wrong_bundle = _bundle(other_repo, tmp_path / "wrong.bundle", other_commit)
    with pytest.raises(StateConflict):
        _deliver(service, "project-a", commit, wrong_bundle)
    assert _repo_snapshot(project_repo) == before

    assert _repo_snapshot(project_repo) == before
    assert custody.ref_value(project_repo, custody.custody_ref(commit)) == commit
    assert _git(project_repo, "fsck", "--strict", "--no-reflogs",
                check=False).returncode != 0
    intake.sweep_intakes(service.store, project_id="project-a")
    assert _quarantine_entries(tmp_path) == []

    # Closure digest mismatch against an existing present custody row refuses
    # explicitly and leaves the project repository unchanged.
    mismatch_repo = tmp_path / "closure-mismatch-src"
    mismatch_repo.mkdir()
    _git(mismatch_repo, "init", "-q", "-b", "main")
    _git(mismatch_repo, "config", "user.name", "Custody Test")
    _git(mismatch_repo, "config", "user.email", "custody-test@example.invalid")
    mismatch_commit = _commit_work(mismatch_repo, "a.txt", "mismatch\n", "one")
    mismatch_bundle = _bundle(
        mismatch_repo, tmp_path / "mismatch.bundle", mismatch_commit)
    mismatch_tree = _git(
        mismatch_repo, "rev-parse", mismatch_commit + "^{tree}").stdout.strip()
    mismatch_project_repo = custody.init_project_repo("project-b")
    mismatch_before = _repo_snapshot(mismatch_project_repo)
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_projects(project_id,repo_key,created_at) "
            "VALUES('project-b',?,?)",
            (custody.repo_key("project-b"), NOW))
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
            "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
            "state,created_at,released_at) VALUES('project-b',?,?,?,?,"
            "'bootstrap',NULL,?,'present',?,NULL)",
            (mismatch_commit, mismatch_tree, "f" * 64, "f" * 64,
             custody.custody_ref(mismatch_commit), NOW))
    with pytest.raises(StateConflict, match="closure digest conflicts"):
        _deliver(service, "project-b", mismatch_commit, mismatch_bundle)
    assert _repo_snapshot(mismatch_project_repo) == mismatch_before
    intake.sweep_intakes(service.store, project_id="project-b")


def test_released_commit_repair_redelivery_refuses_and_repo_unchanged(
        service, tmp_path):
    repo, first, _ = _new_source(tmp_path)
    bundle = _bundle(repo, tmp_path / "first.bundle", first)
    _deliver(service, "project-a", first, bundle)
    project_repo = custody.project_repo_path("project-a")
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "UPDATE state_git_custody SET state='released', released_at=? "
            "WHERE project_id='project-a' AND commit_sha=?", (NOW, first))
    before = _repo_snapshot(project_repo)
    with pytest.raises(StateConflict) as raised:
        _deliver(service, "project-a", first, bundle)
    assert intake.RELEASED_TOKEN in str(raised.value)
    assert _repo_snapshot(project_repo) == before
    with service.store.transaction() as conn:
        row = conn.execute(
            "SELECT state FROM state_git_custody WHERE project_id='project-a' "
            "AND commit_sha=?", (first,)).fetchone()
        assert row["state"] == "released"
        assert conn.execute(
            "SELECT count(*) FROM state_git_bundle_store").fetchone()[0] == 0


# ------------------------------------------------ m4 tool / flag default-off
def test_tool_default_inventory_and_plan_are_read_only(service, tmp_path,
                                                        monkeypatch, capsys):
    repo, first, _ = _new_source(tmp_path)
    _deliver(service, "project-a", first,
             _bundle(repo, tmp_path / "first.bundle", first))
    project_repo = custody.project_repo_path("project-a")
    db_path = service.db.db_path
    tool = _reload_tool()
    repo_before = _repo_snapshot(project_repo)
    real_run_git = maintenance._run_git
    monkeypatch.setattr(maintenance, "_run_git", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("read-only maintenance mode must not run Git")))
    monkeypatch.setenv(custody.FEATURE_ENV, "0")

    capsys.readouterr()
    assert tool.main([db_path]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "inventory"
    assert summary["writes_performed"] == 0
    assert summary["flag_enabled"] is False
    project = next(p for p in summary["projects"] if p["project_id"] == "project-a")
    assert project["present"] == 1
    assert project["repo_exists"] is True
    assert project["last_fsck"] is None and project["last_gc"] is None

    capsys.readouterr()
    assert tool.main([db_path, "--fsck"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == "plan"
    assert plan["planned_actions"] == ["fsck"]
    assert plan["writes_performed"] == 0
    assert _fsck_rows(service) == []
    assert _gc_rows(service) == []
    assert _repo_snapshot(project_repo) == repo_before

    # --apply refuses while the feature flag is default-off, without rows/Git.
    capsys.readouterr()
    assert tool.main([db_path, "--fsck", "--apply"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["status"] == "error"
    assert custody.FEATURE_ENV in error["error"]
    assert _fsck_rows(service) == []
    assert _repo_snapshot(project_repo) == repo_before
    with pytest.raises(StateConflict):
        maintenance.fsck_project(service.store, "project-a")
    assert _fsck_rows(service) == []

    # With the flag explicitly enabled the tool applies the explicit actions.
    monkeypatch.setattr(maintenance, "_run_git", real_run_git)
    monkeypatch.setenv(custody.FEATURE_ENV, "1")
    capsys.readouterr()
    assert tool.main([db_path, "--fsck", "--apply"]) == 0
    fsck_summary = json.loads(capsys.readouterr().out)
    assert fsck_summary["status"] == "ok"
    assert fsck_summary["fsck"][0]["project_id"] == "project-a"
    assert fsck_summary["fsck"][0]["ok"] is True
    assert len(_fsck_rows(service, "project-a")) == 1
    capsys.readouterr()
    assert tool.main([db_path, "--repack", "--apply"]) == 0
    repack_summary = json.loads(capsys.readouterr().out)
    assert repack_summary["status"] == "ok"
    assert repack_summary["repack"][0]["result"] == maintenance.GC_RESULT_OK
    assert len(_gc_rows(service, "project-a")) == 1
