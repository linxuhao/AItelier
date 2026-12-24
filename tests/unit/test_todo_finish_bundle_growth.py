"""Issue iss-a3eee9aa496f40c6: delta todo_finish bundles, safe post-custody cleanup and sweep.

Covers:
* package/default hook for ``bundle_bases`` and the core host hook's HTTP read;
* delta bundle creation against an ancestor host-supplied base, prerequisite and
  seeded-repository verification, visible delta/full answer fields and every
  full-bundle fallback reason;
* end-to-end delta production through the real CLI and real State platform Git
  custody commit (flag on), automatic local finish-bundle cleanup, and idempotent
  resend after transfer cleanup;
* every cleanup keep case (not-candidate, owner/artifact mismatch, no-row,
  legacy, released, foreign/missing/unknown project, malformed/multi-head,
  missing, symlink/outside-shape, unreadable State) plus candidate.json kept and
  report descriptor never naming a deletion target; unlink/log failures never
  change a successful report result;
* the dry-run-by-default sweep tool: filters, categories, bytes/counts, apply,
  outside-shape/symlink safety and unreadable State;
* a real-repository measurement comparing delta and full bundle sizes.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error

import pytest
import yaml

from core import dsh_todo_hooks
from core import state_git_custody as custody
from core import state_external
from core import todo_bundle_cleanup as cleanup
from core.state_database import StateDatabase
from core.state_graph import StateConflict, now
from core.state_service import StateService

REPO_ROOT = Path(__file__).resolve().parents[2]
TODO_ROOT = REPO_ROOT / "integrations" / "dsh-director" / "todo"
DRIVER = "dsh-owner"
PROJECT = "project-a"

_GIT_ENV = {"GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@localhost",
            "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@localhost",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


# --------------------------------------------------------------------- helpers
def git(repo, *args, input=None):
    done = subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True,
                          text=True, env={**os.environ, **_GIT_ENV}, timeout=120)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr[-500:]}"
    return done.stdout.strip()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def make_repo(root: Path, files=None, name: str = "repo"):
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "fixture")
    git(repo, "config", "user.email", "fixture@localhost")
    for rel, data in (files or {"app.py": "value = 1\n"}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, (bytes, bytearray)):
            path.write_bytes(bytes(data))
        else:
            path.write_text(data, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def commit(repo: Path, files: dict, message: str = "change") -> str:
    for rel, data in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, (bytes, bytearray)):
            path.write_bytes(bytes(data))
        else:
            path.write_text(data, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def bundle_for(repo: Path, path: Path, commit_sha: str, *extra_revs: str) -> Path:
    """Create a bundle whose single head is commit_sha, without depending on HEAD."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ref = f"refs/todo-test/{commit_sha}"
    git(repo, "update-ref", ref, commit_sha)
    try:
        git(repo, "bundle", "create", str(path), ref, *extra_revs)
    finally:
        git(repo, "update-ref", "-d", ref)
    return path


def node_spec(key: str) -> dict:
    return {
        "key": key, "goal": "Deliver " + key, "dependencies": [],
        "acceptance": [
            {"id": "behaviour", "kind": "test", "description": "Required actual behaviour passes"},
            {"id": "review", "kind": "review", "description": "Subagent independently reviews the artifact"},
        ],
    }


def setup_state(tmp_path: Path, monkeypatch, *, nodes=("node-a",), flag=False, driver_id=DRIVER):
    home = tmp_path / "home"
    monkeypatch.setenv("AITELIER_HOME", str(home))
    if flag:
        monkeypatch.setenv("AITELIER_STATE_GIT_CUSTODY", "true")
    else:
        monkeypatch.delenv("AITELIER_STATE_GIT_CUSTODY", raising=False)
    db_path = tmp_path / "state.sqlite"
    service = StateService(StateDatabase(str(db_path)), actor="fixture",
                           project_read_trusted=True, driver_id=driver_id)
    service.create_project(PROJECT, "Project A")
    service.store.add_nodes(PROJECT, [node_spec(key) for key in nodes])
    repo, base = make_repo(tmp_path)
    return {"home": home, "db_path": db_path, "service": service, "repo": repo, "base": base}


def start_attempt(service, node: str = "node-a", *, project: str = PROJECT):
    return service.start_external_attempt(
        project, node, 1, "fixture", "job-" + node, "request-" + node)


def finish_bundle_path(home: Path, driver: str, attempt_id: str) -> Path:
    return home / "dsh-drivers" / driver / "todo" / "finish" / attempt_id / f"{attempt_id}.bundle"


def candidate_json_path(home: Path, driver: str, attempt_id: str) -> Path:
    return finish_bundle_path(home, driver, attempt_id).with_name(f"{attempt_id}-candidate.json")


def set_attempt(service, attempt_id: str, *, status="candidate", artifact_ref=None,
                artifact_kind="git-sha1"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "UPDATE state_attempts SET status=?, artifact_ref=?, artifact_kind=? WHERE attempt_id=?",
            (status, artifact_ref, artifact_kind, attempt_id))


def insert_custody(service, commit_sha: str, *, project: str = PROJECT, state: str = "present"):
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,bundle_sha256,"
            "closure_sha256,intake_kind,base_commit_sha,ref_name,state,created_at,released_at) "
            "VALUES(?,?,?,?,?,'bootstrap',NULL,?,?,?,?)",
            (project, commit_sha, "1" * 40, "2" * 64, "3" * 64,
             f"refs/aitelier/custody/{commit_sha}", state, now(),
             now() if state == "released" else None))


def insert_legacy_artifact(service, commit_sha: str):
    ref = "state-db:git-bundle:sha256:" + "5" * 64
    with service.store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_artifacts(commit_sha,tree_sha,bundle_sha256,retained_ref,"
            "bundle_bytes,created_at) VALUES(?,?,?,?,?,?)",
            (commit_sha, "4" * 40, "5" * 64, ref, b"", now()))


def classify(service, home: Path, driver: str, attempt_id: str) -> cleanup.BundleClassification:
    with service.store.transaction() as conn:
        return cleanup.classify_finish_bundle(
            conn, home=str(home), driver_id=driver, attempt_id=attempt_id)


def write_report(path: Path, attempt, commit_sha: str, bundle: Path) -> tuple[str, str]:
    body = {
        "attempt": attempt["attempt_id"], "status": "candidate", "settled": True,
        "usable": True, "artifact": commit_sha,
        "git_bundle": {"path": str(bundle), "sha256": sha256_file(bundle)},
    }
    raw = json.dumps(body, sort_keys=True).encode()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(raw)
    return str(path), sha256_bytes(raw)


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def read(self, n: int = -1) -> bytes:
        return self.body if n < 0 else self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# ------------------------------------------------------------- package / hook
def test_package_default_bundle_bases_is_none_and_old_host_falls_back_to_it(tmp_path):
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(TODO_ROOT)!r})\n"
        "import dsh_todo.hooks as h\n"
        "print(repr(h.bundle_bases()))\n"
    )
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("DSH_TODO_", "AITELIER_"))}
    done = subprocess.run([sys.executable, "-I", "-S", "-c", script], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "None"

    host_dir = tmp_path / "hosthooks"
    host_dir.mkdir()
    (host_dir / "oldhost.py").write_text(
        "from dsh_todo.default_hooks import (\n"
        "    DeferralLedger, read_absence, candidate_rejection, setting, TEMPLATES_DIR)\n",
        encoding="utf-8")
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(TODO_ROOT)!r})\n"
        f"sys.path.append({str(host_dir)!r})\n"
        "import dsh_todo\n"
        "dsh_todo.HOOKS = 'oldhost'\n"
        "import dsh_todo.hooks as h\n"
        "print(repr(h.bundle_bases()), h.DeferralLedger.__module__)\n"
    )
    done = subprocess.run([sys.executable, "-I", "-S", "-c", script], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "None dsh_todo.default_hooks"


def test_core_bundle_bases_posts_state_query_and_validates_response(tmp_path, monkeypatch):
    calls = []

    def install_urlopen(body: bytes):
        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            return FakeResponse(body)
        monkeypatch.setattr(dsh_todo_hooks.urllib.request, "urlopen", fake_urlopen)

    monkeypatch.setenv("AITELIER_URL", "http://state.example:4444/")
    monkeypatch.setenv("AITELIER_DSH_PROJECT", "project-x")
    monkeypatch.setenv("AITELIER_DRIVER_TOKEN", "secret-token")
    monkeypatch.delenv("AITELIER_DRIVER_TOKEN_FILE", raising=False)
    install_urlopen(json.dumps({"project_id": "project-x", "bases": [
        {"commit_sha": "b" * 40, "tree_sha": "1" * 40},
        {"commit_sha": "a" * 40, "extra": True},
    ]}).encode())
    assert dsh_todo_hooks.bundle_bases() == ["b" * 40, "a" * 40]
    assert len(calls) == 1
    request, timeout = calls[0]
    assert timeout == dsh_todo_hooks.BUNDLE_BASES_TIMEOUT_SEC == 10.0
    assert request.full_url == "http://state.example:4444/api/state/query/bundle_bases"
    assert request.get_method() == "POST"
    assert json.loads(request.data.decode()) == {"project_id": "project-x", "limit": 40}
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["x-aitelier-driver-token"] == "secret-token"
    assert headers["content-type"] == "application/json"

    # Token file fallback.
    token_file = tmp_path / "driver.token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.delenv("AITELIER_DRIVER_TOKEN")
    monkeypatch.setenv("AITELIER_DRIVER_TOKEN_FILE", str(token_file))
    install_urlopen(b'{"bases": []}')
    calls.clear()
    assert dsh_todo_hooks.bundle_bases() == []
    headers = {k.lower(): v for k, v in calls[0][0].header_items()}
    assert headers["x-aitelier-driver-token"] == "file-token"

    # Missing configuration / token file / malformed answers raise a short reason,
    # never carrying the URL or token, and without making a request where unconfigured.
    monkeypatch.delenv("AITELIER_DRIVER_TOKEN_FILE")
    calls.clear()
    with pytest.raises(RuntimeError, match="^token not configured$"):
        dsh_todo_hooks.bundle_bases()
    assert calls == []
    monkeypatch.setenv("AITELIER_DRIVER_TOKEN_FILE", str(tmp_path / "missing.token"))
    with pytest.raises(RuntimeError, match="^token file unreadable$"):
        dsh_todo_hooks.bundle_bases()
    monkeypatch.setenv("AITELIER_DRIVER_TOKEN", "secret-token")
    monkeypatch.delenv("AITELIER_URL")
    with pytest.raises(RuntimeError, match="^not configured$"):
        dsh_todo_hooks.bundle_bases()
    monkeypatch.setenv("AITELIER_URL", "http://state.example")

    for body, message in (
            (b"not-json", "invalid JSON"),
            (b"[]", "invalid response"),
            (b'{"bases": {}}', "invalid response"),
            (b'{"bases": [{"other": "a"}]}', "invalid response"),
            (b'{"bases": [{"commit_sha": "' + b"A" * 40 + b'"}]}', "invalid response"),
            (b'{"bases": [{"commit_sha": "abc"}]}', "invalid response"),
            (b'{"bases": ["' + b"a" * 40 + b'"]}', "invalid response")):
        install_urlopen(body)
        with pytest.raises(RuntimeError, match=f"^{message}$"):
            dsh_todo_hooks.bundle_bases()

    for failure, message in (
            (urllib.error.URLError("down"), "URLError"),
            (TimeoutError("slow"), "TimeoutError"),
            (urllib.error.HTTPError("http://state.example", 503, "busy", {}, None), "HTTP 503")):
        def failing_urlopen(request, timeout=None, _failure=failure):
            raise _failure
        monkeypatch.setattr(dsh_todo_hooks.urllib.request, "urlopen", failing_urlopen)
        with pytest.raises(RuntimeError, match=f"^{message}$") as exc:
            dsh_todo_hooks.bundle_bases()
        assert "secret-token" not in str(exc.value) and "http://" not in str(exc.value)

    install_urlopen(b"x" * (dsh_todo_hooks.BUNDLE_BASES_MAX_RESPONSE + 1))
    with pytest.raises(RuntimeError, match="^response too large$"):
        dsh_todo_hooks.bundle_bases()


# ------------------------------------------------------------------ delta CLI
def _todo_cli():
    import core.todo_cli
    return sys.modules["core.todo_cli"]


def _candidate(todo_cli, tmp_path: Path, name: str, repo: Path, monkeypatch, bases):
    if isinstance(bases, Exception):
        def bundle_bases():
            raise bases
    else:
        def bundle_bases():
            return bases
    monkeypatch.setattr(todo_cli, "bundle_bases", bundle_bases)
    return todo_cli._candidate(str(tmp_path / ("out-" + name)), str(repo),
                               "attempt-" + name, "p" * 64, [], "brief")


def test_finish_answer_reports_full_fallback_reasons_and_delta_form(tmp_path, monkeypatch):
    todo_cli = _todo_cli()
    repo, base = make_repo(tmp_path)
    base2 = commit(repo, {"mid.txt": "mid\n"}, "mid")
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    # A sibling commit that exists in the workspace but is not an ancestor of HEAD.
    git(repo, "checkout", "-q", "-b", "side", base)
    side = commit(repo, {"side.txt": "side\n"}, "side")
    git(repo, "checkout", "-q", "main")

    cases = [
        ("none", None, "no-host-base-hook"),
        ("hookraise", RuntimeError("boom"), "hook-failed: RuntimeError: boom"),
        ("hookhttp", RuntimeError("HTTP 503"), "hook-failed: RuntimeError: HTTP 503"),
        ("empty", [], "no-usable-base"),
        ("malformed", ["not-a-sha"], "no-usable-base"),
        ("unknown", ["f" * 40], "no-usable-base"),
        ("nonancestor", [side], "no-ancestor-base"),
        ("headonly", [head], "no-usable-base"),
    ]
    for name, bases, reason in cases:
        answer = _candidate(todo_cli, tmp_path, name, repo, monkeypatch, bases)
        assert answer["candidate"] is True
        assert answer["bundle_form"] == "full", (name, answer)
        assert answer["bundle_fallback_reason"] == reason, (name, answer)
        assert set(answer["git_bundle"]) == {"path", "sha256"}
        bundle = Path(answer["git_bundle"]["path"])
        assert answer["bundle_bytes"] == bundle.stat().st_size
        report = json.loads(Path(answer["report"]).read_text())
        assert report["git_bundle"] == answer["git_bundle"]
        assert list(Path(answer["report"]).parent.glob(".*")) == []

    # Delta against a real ancestor.
    delta = _candidate(todo_cli, tmp_path, "delta", repo, monkeypatch, [base])
    assert delta["bundle_form"] == "delta"
    assert "bundle_fallback_reason" not in delta
    assert set(delta["git_bundle"]) == {"path", "sha256", "base_commit"}
    assert delta["git_bundle"]["base_commit"] == base
    assert delta["bundle_bytes"] == Path(delta["git_bundle"]["path"]).stat().st_size
    assert json.loads(Path(delta["report"]).read_text())["git_bundle"] == delta["git_bundle"]

    # Bases are considered in the hook's returned order; non-ancestors are skipped.
    ordered_first = _candidate(todo_cli, tmp_path, "ordered-first", repo, monkeypatch,
                               [side, base2, base])
    assert ordered_first["bundle_form"] == "delta"
    assert ordered_first["git_bundle"]["base_commit"] == base2
    ordered_second = _candidate(todo_cli, tmp_path, "ordered-second", repo, monkeypatch,
                                [side, base, base2])
    assert ordered_second["bundle_form"] == "delta"
    assert ordered_second["git_bundle"]["base_commit"] == base

    # Delta creation failure falls back to the unchanged full path.
    original_git = todo_cli._git

    def fail_create(workspace, *argv):
        if argv[:2] == ("bundle", "create") and any(arg.startswith("^") for arg in argv):
            raise todo_cli.Refusal("git_failed", "simulated delta creation failure")
        return original_git(workspace, *argv)

    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: [base])
    monkeypatch.setattr(todo_cli, "_git", fail_create)
    answer = todo_cli._candidate(str(tmp_path / "out-createfail"), str(repo), "attempt-createfail",
                                 "p" * 64, [], "brief")
    assert answer["bundle_form"] == "full"
    assert answer["bundle_fallback_reason"].startswith("delta-failed:")
    assert set(answer["git_bundle"]) == {"path", "sha256"}
    monkeypatch.setattr(todo_cli, "_git", original_git)

    # Delta verification failure falls back.
    def fail_verify(*args, **kwargs):
        raise todo_cli._DeltaBundleError("delta-verification-failed")

    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: [base])
    monkeypatch.setattr(todo_cli, "_verify_delta_bundle", fail_verify)
    answer = todo_cli._candidate(str(tmp_path / "out-verifyfail"), str(repo), "attempt-verifyfail",
                                 "p" * 64, [], "brief")
    assert answer["bundle_form"] == "full"
    assert answer["bundle_fallback_reason"] == "delta-verification-failed"
    assert set(answer["git_bundle"]) == {"path", "sha256"}

    # Unexpected base-selection exception also falls back visibly.
    def broken_choice(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: [base])
    monkeypatch.setattr(todo_cli, "_choose_delta_base", broken_choice)
    answer = todo_cli._candidate(str(tmp_path / "out-chooserais"), str(repo), "attempt-chooserais",
                                 "p" * 64, [], "brief")
    assert answer["bundle_form"] == "full"
    assert answer["bundle_fallback_reason"] == "base-selection-failed"


def test_delta_verification_requires_prerequisites_of_declared_base_and_ancestry(tmp_path):
    todo_cli = _todo_cli()
    repo, base = make_repo(tmp_path)
    mid = commit(repo, {"mid.txt": "mid\n"}, "mid")
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    git(repo, "checkout", "-q", "-b", "side", mid)
    side = commit(repo, {"side.txt": "side\n"}, "side")
    git(repo, "checkout", "-q", "main")

    no_prereq = tmp_path / "no-prereq.bundle"
    git(repo, "bundle", "create", str(no_prereq), "refs/heads/main")
    with pytest.raises(todo_cli._DeltaBundleError, match="delta-verification-failed"):
        todo_cli._verify_delta_bundle(str(repo), head, mid, no_prereq)

    # Prerequisite mid exists in the workspace but is not the declared base (root)
    # and is not an ancestor of that base.
    valid = tmp_path / "valid-delta.bundle"
    git(repo, "bundle", "create", str(valid), "refs/heads/main", "^" + mid)
    with pytest.raises(todo_cli._DeltaBundleError, match="delta-verification-failed"):
        todo_cli._verify_delta_bundle(str(repo), head, base, valid)

    # The prerequisite is an ancestor of the declared base, but that base (side) is
    # not an ancestor of HEAD.
    with pytest.raises(todo_cli._DeltaBundleError, match="delta-verification-failed"):
        todo_cli._verify_delta_bundle(str(repo), head, side, valid)

    todo_cli._verify_delta_bundle(str(repo), head, mid, valid)
    # Relative workspace paths are rejected before verification.
    with pytest.raises(todo_cli._DeltaBundleError):
        todo_cli._verify_delta_bundle("does-not-exist", head, mid, valid)


def test_delta_with_damaged_pack_fails_verification_and_falls_back_to_full(tmp_path, monkeypatch):
    todo_cli = _todo_cli()
    repo, base = make_repo(tmp_path)
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    good = tmp_path / "good.bundle"
    git(repo, "bundle", "create", str(good), "refs/heads/main", "^" + base)
    data = bytearray(good.read_bytes())
    _, _, offset = todo_cli._bundle_header(good)
    assert len(data) > offset + 40
    data[offset + (len(data) - offset) // 2] ^= 0x01
    damaged = tmp_path / "damaged.bundle"
    damaged.write_bytes(data)
    with pytest.raises(todo_cli._DeltaBundleError, match="delta-verification-failed"):
        todo_cli._verify_delta_bundle(str(repo), head, base, damaged)

    # Through _candidate: a delta whose pack fails verification falls back to full.
    real_verify = todo_cli._verify_delta_bundle

    def verify_damaged(workspace, head_arg, base_arg, staged):
        raw = bytearray(staged.read_bytes())
        _, _, pack_offset = todo_cli._bundle_header(staged)
        raw[pack_offset + (len(raw) - pack_offset) // 2] ^= 0x01
        staged.write_bytes(raw)
        return real_verify(workspace, head_arg, base_arg, staged)

    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: [base])
    monkeypatch.setattr(todo_cli, "_verify_delta_bundle", verify_damaged)
    answer = todo_cli._candidate(str(tmp_path / "out-damaged"), str(repo), "attempt-damaged",
                                 "p" * 64, [], "brief")
    assert answer["bundle_form"] == "full"
    assert answer["bundle_fallback_reason"] == "delta-verification-failed"
    assert set(answer["git_bundle"]) == {"path", "sha256"}


# ------------------------------------------------- end-to-end real custody path
MINI_TEMPLATE = """\
name: mini
version: 1
description: change one file inside a scope
params:
  paths:
    type: list[str]
    required: true
  scope:
    type: list[str]
    required: true
items:
  - id: write
    title: "Write ${paths}"
    predicates:
      - predicate: files_changed
        args: {paths: $paths}
      - predicate: changes_within
        args: {scope: $scope}
"""


def _todo_cli_env(extra=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("DSH_TODO_", "AITELIER_DSH_", "AITELIER_TODO_"))}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(REPO_ROOT),
                "HOME": env.get("HOME", "/tmp")})
    if extra:
        env.update(extra)
    return env


def _run_todo(tmp_path: Path, env_extra: dict, *argv, expect=0):
    store = tmp_path / "store"
    done = subprocess.run(
        [sys.executable, "-m", "core.todo_cli", argv[0], "--store", str(store), *argv[1:]],
        cwd=REPO_ROOT, env=_todo_cli_env(env_extra), capture_output=True, text=True, timeout=120)
    assert done.returncode == expect, (argv, done.returncode, done.stdout, done.stderr)
    return json.loads(done.stdout)


def test_delta_finish_end_to_end_real_custody_complete_commit_auto_cleanup_and_resend(
        tmp_path, monkeypatch, caplog):
    world = setup_state(tmp_path, monkeypatch, flag=True, nodes=("node-a", "node-b"))
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    # Establish the delta base as a real present platform-custody commit first.
    base_attempt = start_attempt(service, "node-b")
    base_bundle = bundle_for(repo, tmp_path / "base.bundle", base)
    base_report, base_report_sha = write_report(tmp_path / "base-report.json", base_attempt,
                                                base, base_bundle)
    base_result = service.report_external_attempt(
        base_attempt["attempt_id"], "obs-base", 0, base_attempt["context_hash"],
        "candidate", base_report, base_report_sha, True, base, "git-sha1")
    assert base_result["status"] == "candidate"
    with service.store.transaction() as conn:
        assert conn.execute(
            "SELECT state FROM state_git_custody WHERE project_id=? AND commit_sha=?",
            (PROJECT, base)).fetchone()["state"] == "present"
    attempt = start_attempt(service, "node-a")
    aid = attempt["attempt_id"]
    state_dir = home / "dsh-drivers" / DRIVER
    store = state_dir / "todo"
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "mini.yaml").write_text(MINI_TEMPLATE, encoding="utf-8")
    hook_dir = tmp_path / "hooks"
    hook_dir.mkdir()
    (hook_dir / "testhooks.py").write_text(
        "import os\n"
        "from core.dsh_todo_hooks import (\n"
        "    DeferralLedger, read_absence, candidate_rejection, setting, TEMPLATES_DIR)\n"
        "def bundle_bases():\n"
        "    raw = os.environ.get('TEST_BUNDLE_BASES', '').strip()\n"
        "    return raw.split(',') if raw else None\n",
        encoding="utf-8")
    env_extra = {
        "AITELIER_DSH_PROJECT": PROJECT,
        "AITELIER_DSH_STATE_DIR": str(state_dir),
        "AITELIER_TODO_TEMPLATES": str(templates),
        "DSH_TODO_HOOKS": "testhooks",
        "DSH_TODO_HOOKS_PATH": str(hook_dir),
        "TEST_BUNDLE_BASES": base,
    }

    created = _run_todo(tmp_path, env_extra, "create", "--template", "mini",
                        "--params", json.dumps({"paths": ["app.py"], "scope": ["app.py"]}),
                        "--attempt", aid, "--node-key", "node-a",
                        "--context-hash", attempt["context_hash"], "--base-sha", base,
                        "--workspace", str(repo), "--goal", "change app.py")
    assert created["created"] is True
    assert created["items"] == ["write", "deliver"], created
    _run_todo(tmp_path, env_extra, "begin", "--attempt", aid, "--item", "write")
    (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
    assert _run_todo(tmp_path, env_extra, "done", "--attempt", aid, "--item", "write")["outcome"] == "pass"
    head = commit(repo, {}, "candidate change")
    assert head != base
    _run_todo(tmp_path, env_extra, "begin", "--attempt", aid, "--item", "deliver")
    assert _run_todo(tmp_path, env_extra, "done", "--attempt", aid, "--item", "deliver")["outcome"] == "pass"

    out_dir = store / "finish" / aid
    finished = _run_todo(tmp_path, env_extra, "finish", "--attempt", aid, "--out", str(out_dir))
    assert finished["candidate"] is True and finished["artifact"] == head
    assert finished["bundle_form"] == "delta"
    assert "bundle_fallback_reason" not in finished
    expected_bundle = finish_bundle_path(home, DRIVER, aid)
    assert expected_bundle == Path(finished["git_bundle"]["path"])
    assert set(finished["git_bundle"]) == {"path", "sha256", "base_commit"}
    assert finished["git_bundle"]["base_commit"] == base
    assert finished["git_bundle"]["sha256"] == sha256_file(expected_bundle)
    assert finished["bundle_bytes"] == expected_bundle.stat().st_size
    report_path = Path(finished["report"])
    assert report_path == out_dir / f"{aid}-candidate.json"
    report_doc = json.loads(report_path.read_text())
    assert report_doc["git_bundle"] == finished["git_bundle"]

    events = []
    real_retain = state_external.retain_report_bytes

    def tracked_retain(*args, **kwargs):
        events.append("retain")
        return real_retain(*args, **kwargs)

    monkeypatch.setattr(state_external, "retain_report_bytes", tracked_retain)
    write_depth = {"active": 0}
    real_tx = service.store.transaction

    @contextmanager
    def watched_tx(*args, **kwargs):
        write = bool(kwargs.get("write") or (args[0] if args else False))
        if write:
            write_depth["active"] += 1
        try:
            with real_tx(*args, **kwargs) as conn:
                yield conn
        finally:
            if write:
                write_depth["active"] -= 1

    monkeypatch.setattr(service.store, "transaction", watched_tx)
    real_cleanup = cleanup.cleanup_candidate_bundle
    cleanup_observations = []

    def tracked_cleanup(*args, **kwargs):
        cleanup_observations.append({"write_active": write_depth["active"], "events": list(events)})
        events.append("cleanup")
        return real_cleanup(*args, **kwargs)

    monkeypatch.setattr(cleanup, "cleanup_candidate_bundle", tracked_cleanup)
    reported = service.report_external_attempt(
        aid, "obs-1", 0, attempt["context_hash"], "candidate", str(report_path),
        finished["report_sha256"], True, head, "git-sha1")
    assert reported["status"] == "candidate" and reported["idempotent"] is False
    assert events == ["retain", "cleanup"]
    assert cleanup_observations == [{"write_active": 0, "events": ["retain"]}]
    # Complete platform custody commit: present rows, closure digest and protected ref.
    project_repo = custody.project_repo_path(PROJECT)
    closure = custody.closure_digest(project_repo, head)
    tree = git(repo, "rev-parse", head + "^{tree}")
    with service.store.transaction() as conn:
        custody_row = dict(conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
            (PROJECT, head)).fetchone())
        artifact_row = dict(conn.execute(
            "SELECT * FROM state_git_artifacts WHERE commit_sha=?", (head,)).fetchone())
        observation = dict(conn.execute(
            "SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?",
            (aid, "obs-1")).fetchone())
    assert custody_row["state"] == "present"
    assert custody_row["tree_sha"] == tree
    assert custody_row["closure_sha256"] == closure
    assert custody_row["bundle_sha256"] == closure
    assert custody_row["intake_kind"] == "delta"
    assert custody_row["base_commit_sha"] == base
    assert artifact_row["tree_sha"] == tree
    assert artifact_row["retained_ref"] == f"state-git:closure:sha256:{closure}"
    assert custody.ref_value(project_repo, custody.custody_ref(head)) == head
    assert observation["resulting_status"] == "candidate"
    # Automatic post-commit cleanup removed the exact finish bundle and kept candidate.json.
    assert not expected_bundle.exists()
    assert report_path.is_file()

    # Identical resend after both paths are gone returns idempotent without reopening either.
    report_path.unlink()
    def forbidden(*args, **kwargs):
        raise AssertionError("idempotent resend reopened a producer path or custody intake")
    monkeypatch.setattr(state_external, "_read_terminal_report_bytes", forbidden)
    from core import state_git_custody_writer
    monkeypatch.setattr(state_git_custody_writer, "report_git_bundle", forbidden)
    monkeypatch.setattr(state_git_custody_writer, "deliver_candidate", forbidden)
    replay = service.report_external_attempt(
        aid, "obs-1", 0, attempt["context_hash"], "candidate", str(report_path),
        finished["report_sha256"], True, head, "git-sha1")
    assert replay["idempotent"] is True and replay["status"] == "candidate"
    assert replay["observation"]["seq"] == reported["observation"]["seq"]
    assert not report_path.exists() and not expected_bundle.exists()


def test_backend_cleanup_derives_path_from_state_not_descriptor_and_keeps_failures_contained(
        tmp_path, monkeypatch, caplog):
    world = setup_state(tmp_path, monkeypatch, flag=True, nodes=("node-a", "node-b", "node-c"))
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    aid = start_attempt(service, "node-a")["attempt_id"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")

    victim = tmp_path / "victim.bundle"
    bundle_for(repo, victim, head)
    exact = finish_bundle_path(home, DRIVER, aid)
    bundle_for(repo, exact, head)
    candidate_json = candidate_json_path(home, DRIVER, aid)
    candidate_json.write_text('{"keep":"candidate"}\n', encoding="utf-8")
    attempt = service.get_attempt(aid)
    report_path, report_sha = write_report(tmp_path / "report-victim.json", attempt, head, victim)
    result = service.report_external_attempt(
        aid, "obs-victim", 0, attempt["context_hash"], "candidate",
        report_path, report_sha, True, head, "git-sha1")
    assert result["status"] == "candidate"
    assert victim.is_file(), "descriptor-named file must never be deleted"
    assert not exact.exists(), "cleanup must unlink the State-derived exact finish path"
    assert candidate_json.is_file()

    # Unlink failure keeps the file, leaves the report successful and logs a warning.
    aid_two = start_attempt(service, "node-b")["attempt_id"]
    head_two = commit(repo, {"app.py": "value = 3\n"}, "candidate two")
    exact_two = finish_bundle_path(home, DRIVER, aid_two)
    bundle_for(repo, exact_two, head_two)
    attempt_two = service.get_attempt(aid_two)
    report_two, report_sha_two = write_report(tmp_path / "report-two.json", attempt_two, head_two, exact_two)
    caplog.clear()
    real_unlink_eligible = cleanup.unlink_eligible

    def failing_unlink(result):
        raise PermissionError("simulated unlink failure")

    monkeypatch.setattr(cleanup, "unlink_eligible", failing_unlink)
    with caplog.at_level("WARNING", logger="core.state_external"):
        result_two = service.report_external_attempt(
            aid_two, "obs-two", 0, attempt_two["context_hash"], "candidate",
            report_two, report_sha_two, True, head_two, "git-sha1")
    monkeypatch.setattr(cleanup, "unlink_eligible", real_unlink_eligible)
    assert result_two["status"] == "candidate"
    assert exact_two.is_file()
    assert any("finish bundle cleanup failed" in rec.getMessage() for rec in caplog.records)

    # Cleanup helper raising never changes the result and logs a warning.
    aid_three = start_attempt(service, "node-c")["attempt_id"]
    head_three = commit(repo, {"app.py": "value = 4\n"}, "candidate three")
    exact_three = finish_bundle_path(home, DRIVER, aid_three)
    bundle_for(repo, exact_three, head_three)
    attempt_three = service.get_attempt(aid_three)
    report_three, report_sha_three = write_report(tmp_path / "report-three.json", attempt_three,
                                                  head_three, exact_three)
    caplog.clear()
    monkeypatch.setattr(cleanup, "cleanup_candidate_bundle",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with caplog.at_level("WARNING", logger="core.state_external"):
        result_three = service.report_external_attempt(
            aid_three, "obs-three", 0, attempt_three["context_hash"], "candidate",
            report_three, report_sha_three, True, head_three, "git-sha1")
    assert result_three["status"] == "candidate"
    assert exact_three.is_file()
    assert any("finish bundle cleanup skipped" in rec.getMessage() for rec in caplog.records)


def test_backend_cleanup_logging_failure_never_changes_successful_result(tmp_path, monkeypatch):
    world = setup_state(tmp_path, monkeypatch, flag=True)
    service, repo, home = world["service"], world["repo"], world["home"]
    aid = start_attempt(service, "node-a")["attempt_id"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    exact = finish_bundle_path(home, DRIVER, aid)
    bundle_for(repo, exact, head)
    attempt = service.get_attempt(aid)
    report_path, report_sha = write_report(tmp_path / "report-logfail.json", attempt, head, exact)

    def boom(*args, **kwargs):
        raise RuntimeError("simulated logging failure")

    monkeypatch.setattr(state_external.logger, "info", boom)
    monkeypatch.setattr(state_external.logger, "warning", boom)
    result = service.report_external_attempt(
        aid, "obs-logfail", 0, attempt["context_hash"], "candidate",
        report_path, report_sha, True, head, "git-sha1")
    assert result["status"] == "candidate" and result["idempotent"] is False
    assert not exact.exists()


# --------------------------------------------------------------- cleanup rules
@pytest.mark.parametrize("case,expected", [
    ("failed", cleanup.NOT_CANDIDATE),
    ("superseded", cleanup.NOT_CANDIDATE),
    ("artifact_mismatch", cleanup.ARTIFACT_MISMATCH),
    ("artifact_kind_mismatch", cleanup.ARTIFACT_MISMATCH),
    ("released", cleanup.RELEASED),
    ("no_row", cleanup.NO_ROW),
    ("legacy", cleanup.LEGACY),
    ("foreign_project", cleanup.NOT_IN_CUSTODY),
    ("malformed", cleanup.MALFORMED),
    ("multi_heads", cleanup.MALFORMED),
    ("missing", cleanup.MISSING),
])
def test_cleanup_classifier_keeps_every_noneligible_case(tmp_path, monkeypatch, case, expected):
    world = setup_state(tmp_path, monkeypatch)
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    aid = start_attempt(service, "node-a")["attempt_id"]
    bundle = finish_bundle_path(home, DRIVER, aid)
    candidate_json = candidate_json_path(home, DRIVER, aid)
    candidate_json.parent.mkdir(parents=True, exist_ok=True)
    candidate_json.write_text('{"keep":true}\n', encoding="utf-8")
    if case != "missing":
        if case == "malformed":
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_bytes(b"not a git bundle\n")
        elif case == "multi_heads":
            git(repo, "branch", "-f", "side", base)
            bundle_for(repo, bundle, head, "refs/heads/side")
        else:
            bundle_for(repo, bundle, head)

    if case == "failed":
        set_attempt(service, aid, status="failed", artifact_ref=head)
        insert_custody(service, head)
    elif case == "superseded":
        set_attempt(service, aid, status="superseded", artifact_ref=head)
        insert_custody(service, head)
    elif case == "artifact_mismatch":
        set_attempt(service, aid, artifact_ref=base)
        insert_custody(service, base)
    elif case == "artifact_kind_mismatch":
        set_attempt(service, aid, artifact_ref="a" * 64, artifact_kind="sha256")
    elif case == "released":
        set_attempt(service, aid, artifact_ref=head)
        insert_custody(service, head, state="released")
    elif case == "no_row":
        set_attempt(service, aid, artifact_ref=head)
    elif case == "legacy":
        set_attempt(service, aid, artifact_ref=head)
        insert_legacy_artifact(service, head)
    elif case == "foreign_project":
        set_attempt(service, aid, artifact_ref=head)
        insert_custody(service, head, project="project-b")
    elif case in ("malformed", "multi_heads"):
        set_attempt(service, aid, artifact_ref=head)
        insert_custody(service, head)
    elif case == "missing":
        set_attempt(service, aid, artifact_ref=head)
        insert_custody(service, head)

    result = classify(service, home, DRIVER, aid)
    assert result.category == expected, result
    assert not result.deleted
    if case != "missing":
        assert bundle.is_file() and result.bytes == bundle.stat().st_size
    kept = cleanup.cleanup_candidate_bundle(service.store, aid, home=str(home))
    assert kept.category == expected and kept.deleted is False
    if case != "missing":
        assert bundle.is_file()
    assert candidate_json.is_file()


def test_cleanup_keeps_unknown_project_attempt_and_unreadable_state(tmp_path, monkeypatch):
    world = setup_state(tmp_path, monkeypatch)
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    aid = start_attempt(service, "node-a")["attempt_id"]
    set_attempt(service, aid, artifact_ref=head)
    bundle = finish_bundle_path(home, DRIVER, aid)
    bundle_for(repo, bundle, head)

    # Unknown project: a copied attempt row naming a project State does not have.
    raw = sqlite3.connect(str(world["db_path"]))
    raw.execute("PRAGMA foreign_keys=OFF")
    row = raw.execute("SELECT * FROM state_attempts WHERE attempt_id=?", (aid,)).fetchone()
    cols = [d[0] for d in raw.execute("SELECT * FROM state_attempts LIMIT 0").description]
    values = dict(zip(cols, row))
    values.update({"seq": None, "attempt_id": "ghost-attempt", "project_id": "ghost-project",
                   "request_key": "ghost-request", "external_id": "ghost-external"})
    raw.execute("INSERT INTO state_attempts(" + ",".join(k for k in values if k != "seq") +
                ") VALUES(" + ",".join("?" for k in values if k != "seq") + ")",
                tuple(v for k, v in values.items() if k != "seq"))
    raw.commit()
    raw.close()
    ghost = finish_bundle_path(home, DRIVER, "ghost-attempt")
    bundle_for(repo, ghost, head)
    ghost_result = classify(service, home, DRIVER, "ghost-attempt")
    assert ghost_result.category == cleanup.NOT_IN_CUSTODY
    assert ghost.is_file()

    # Unreadable State: no tables at all in the opened database.
    broken = tmp_path / "broken.sqlite"
    sqlite3.connect(str(broken)).close()
    conn = sqlite3.connect(str(broken))
    conn.row_factory = sqlite3.Row
    try:
        result = cleanup.classify_finish_bundle(conn, home=str(home), driver_id=DRIVER, attempt_id=aid)
    finally:
        conn.close()
    assert result.category == cleanup.UNREADABLE
    assert result.bytes == bundle.stat().st_size
    assert bundle.is_file()

    # Backend helper catches a State transaction failure too and keeps the bundle.
    class BrokenStore:
        @contextmanager
        def transaction(self, **kwargs):
            raise sqlite3.OperationalError("state locked")
            yield  # pragma: no cover

    result = cleanup.cleanup_candidate_bundle(BrokenStore(), aid, home=str(home))
    assert result.category == cleanup.UNREADABLE
    assert bundle.is_file()


def test_cleanup_no_symlink_or_outside_shape_and_descriptor_never_deletes_target(tmp_path, monkeypatch):
    world = setup_state(tmp_path, monkeypatch, nodes=("node-a", "node-b", "node-c", "node-d"))
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    aid = start_attempt(service, "node-a")["attempt_id"]
    set_attempt(service, aid, artifact_ref=head)
    insert_custody(service, head)
    exact = finish_bundle_path(home, DRIVER, aid)
    exact.parent.mkdir(parents=True, exist_ok=True)
    outside_target = tmp_path / "real-target.bundle"
    bundle_for(repo, outside_target, head)
    exact.symlink_to(outside_target)
    candidate_json = candidate_json_path(home, DRIVER, aid)
    candidate_json.write_text("{}", encoding="utf-8")
    result = classify(service, home, DRIVER, aid)
    assert result.category == cleanup.UNSAFE
    assert cleanup.cleanup_candidate_bundle(service.store, aid, home=str(home)).category == cleanup.UNSAFE
    assert exact.is_symlink() and outside_target.is_file() and candidate_json.is_file()
    exact.unlink()

    # Symlinked attempt directory and symlinked driver directory are rejected without descent.
    outside_dir = tmp_path / "outside-attempt"
    outside_dir.mkdir()
    aid_two = start_attempt(service, "node-b")["attempt_id"]
    set_attempt(service, aid_two, artifact_ref=head)
    target_two = outside_dir / f"{aid_two}.bundle"
    bundle_for(repo, target_two, head)
    link_attempt = home / "dsh-drivers" / DRIVER / "todo" / "finish" / aid_two
    link_attempt.parent.mkdir(parents=True, exist_ok=True)
    link_attempt.symlink_to(outside_dir, target_is_directory=True)
    assert classify(service, home, DRIVER, aid_two).category == cleanup.UNSAFE
    assert target_two.is_file()

    # Unsafe path components never build a path.
    assert cleanup.bundle_path(home, "../escape", "att") is None
    assert cleanup.bundle_path(home, DRIVER, "a/b") is None
    with service.store.transaction() as conn:
        unsafe = cleanup.classify_finish_bundle(conn, home=str(home), driver_id="../x", attempt_id="a")
    assert unsafe.category == cleanup.UNSAFE

    # Descriptor path cannot name a deletion target: cleanup uses State owner+attempt only.
    victim = tmp_path / "victim-report-target.bundle"
    bundle_for(repo, victim, head)
    victim_bytes = victim.read_bytes()
    aid_three = start_attempt(service, "node-c")["attempt_id"]
    set_attempt(service, aid_three, artifact_ref=head)
    # Create an exact eligible finish bundle for aid_three; descriptor would say victim.
    exact_three = finish_bundle_path(home, DRIVER, aid_three)
    bundle_for(repo, exact_three, head)
    candidate_three = candidate_json_path(home, DRIVER, aid_three)
    candidate_three.write_text("{}", encoding="utf-8")
    cleaned = cleanup.cleanup_candidate_bundle(service.store, aid_three, home=str(home))
    assert cleaned.category == cleanup.ELIGIBLE and cleaned.deleted is True
    assert not exact_three.exists()
    assert victim.read_bytes() == victim_bytes and candidate_three.is_file()
    # Owner-mismatch path is kept too.
    aid_four = start_attempt(service, "node-d")["attempt_id"]
    set_attempt(service, aid_four, artifact_ref=head)
    other_path = finish_bundle_path(home, "dsh-other", aid_four)
    bundle_for(repo, other_path, head)
    assert classify(service, home, "dsh-other", aid_four).category == cleanup.OWNER_MISMATCH
    assert cleanup.cleanup_candidate_bundle(service.store, aid_four, home=str(home)).category == cleanup.MISSING
    assert other_path.is_file()


# -------------------------------------------------------------------- sweep
def _run_sweep(*args, env=None):
    done = subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "sweep_todo_bundles.py"), *args],
                          cwd=REPO_ROOT, env=env or _todo_cli_env(), capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, (args, done.returncode, done.stdout, done.stderr)
    return json.loads(done.stdout)


def test_sweep_dry_run_default_filters_apply_categories_and_outside_shape(tmp_path, monkeypatch):
    world = setup_state(tmp_path, monkeypatch, nodes=[
        "node-eligible", "node-failed", "node-norow", "node-released", "node-legacy",
        "node-mismatch", "node-malformed", "node-foreign", "node-other", "node-symlink",
    ])
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    commits = [base]
    for index in range(10):
        commits.append(commit(repo, {"file%d.txt" % index: "x%d\n" % index}, "commit-%d" % index))
    c_elig, c_fail, c_norow, c_rel, c_legacy, c_mismatch, c_malformed, c_foreign, c_other, c_sym = commits[1:]
    bundle_bytes = {}

    def prepare(node, commit_sha, bundle_commit=None):
        aid = start_attempt(service, node)["attempt_id"]
        set_attempt(service, aid, artifact_ref=commit_sha)
        path = finish_bundle_path(home, DRIVER, aid)
        bundle_for(repo, path, bundle_commit or commit_sha)
        bundle_bytes[node] = path.stat().st_size
        candidate_json = candidate_json_path(home, DRIVER, aid)
        candidate_json.parent.mkdir(parents=True, exist_ok=True)
        candidate_json.write_text("{}", encoding="utf-8")
        return aid, path

    aid_elig, path_elig = prepare("node-eligible", c_elig)
    insert_custody(service, c_elig)
    aid_fail, path_fail = prepare("node-failed", c_fail)
    set_attempt(service, aid_fail, status="failed", artifact_ref=c_fail)
    insert_custody(service, c_fail)
    aid_norow, path_norow = prepare("node-norow", c_norow)
    aid_rel, path_rel = prepare("node-released", c_rel)
    insert_custody(service, c_rel, state="released")
    aid_legacy, path_legacy = prepare("node-legacy", c_legacy)
    insert_legacy_artifact(service, c_legacy)
    aid_foreign, path_foreign = prepare("node-foreign", c_foreign)
    insert_custody(service, c_foreign, project="project-b")
    # Artifact mismatch: bundle carries c_mismatch, attempt artifact_ref is another commit.
    aid_mismatch, path_mismatch = prepare("node-mismatch", c_other, bundle_commit=c_mismatch)
    # Malformed bundle.
    aid_malformed, path_malformed = prepare("node-malformed", c_malformed)
    path_malformed.write_bytes(b"not a git bundle\n")
    bundle_bytes["node-malformed"] = path_malformed.stat().st_size
    # Owner mismatch: exact shape under another driver for a DRIVER-owned attempt.
    aid_other = start_attempt(service, "node-other")["attempt_id"]
    set_attempt(service, aid_other, artifact_ref=c_other)
    other_bundle = finish_bundle_path(home, "dsh-other", aid_other)
    bundle_for(repo, other_bundle, c_other)
    candidate_json_path(home, "dsh-other", aid_other).write_text("{}", encoding="utf-8")
    # Symlinked final bundle with all State facts present: still unsafe and target untouched.
    aid_sym, path_sym = prepare("node-symlink", c_sym)
    insert_custody(service, c_sym)
    target = tmp_path / "symlink-target.bundle"
    bundle_for(repo, target, c_sym)
    path_sym.unlink()
    path_sym.symlink_to(target)
    # Outside-shape files beside eligible bundle.
    stray = path_elig.parent / "stray.txt"
    stray.write_text("stay", encoding="utf-8")
    wrong_name = path_elig.parent / "other.bundle"
    wrong_name.write_text("stay", encoding="utf-8")
    candidate_elig = candidate_json_path(home, DRIVER, aid_elig)

    dry = _run_sweep("--home", str(home), "--state-db", str(world["db_path"]))
    assert dry["dry_run"] is True and dry["applied"] is False
    assert dry["deleted"] == {"count": 0, "bytes": 0}
    assert dry["totals"]["deleted_count"] == 0 and dry["totals"]["deleted_bytes"] == 0
    assert dry["categories"]["eligible"]["count"] == 1
    assert dry["categories"]["eligible"]["bytes"] == bundle_bytes["node-eligible"]
    assert dry["categories"]["not-candidate"]["count"] == 1
    assert dry["categories"]["no-row"]["count"] == 1
    assert dry["categories"]["released"]["count"] == 1
    assert dry["categories"]["legacy"]["count"] == 1
    assert dry["categories"]["artifact-mismatch"]["count"] == 1
    assert dry["categories"]["not-in-custody"]["count"] == 1
    assert dry["categories"]["malformed"]["count"] == 1
    assert dry["categories"]["owner-mismatch"]["count"] == 1
    assert dry["categories"]["unsafe"]["count"] == 1
    for category in cleanup.KEPT_CATEGORIES:
        assert category in dry["categories"]
    # Nothing changed in the dry run.
    for path in (path_elig, path_fail, path_norow, path_rel, path_legacy, path_foreign,
                 path_mismatch, path_malformed, other_bundle, target, stray, wrong_name,
                 candidate_elig):
        assert path.exists(), path
    assert path_sym.is_symlink()

    # Driver filter isolates one driver and does not delete another driver's eligible file.
    filtered = _run_sweep("--home", str(home), "--state-db", str(world["db_path"]),
                          "--driver", "dsh-other", "--apply")
    assert filtered["categories"]["owner-mismatch"]["count"] == 1
    assert filtered["deleted"]["count"] == 0
    assert path_elig.is_file()

    # Explicit apply deletes only the eligible exact-shape regular files.
    applied = _run_sweep("--home", str(home), "--state-db", str(world["db_path"]), "--apply")
    assert applied["applied"] is True and applied["dry_run"] is False
    assert applied["deleted"]["count"] == 1
    assert applied["deleted"]["bytes"] == bundle_bytes["node-eligible"]
    assert applied["totals"]["deleted_count"] == 1
    assert not path_elig.exists()
    for path in (path_fail, path_norow, path_rel, path_legacy, path_foreign, path_mismatch,
                 path_malformed, other_bundle, target, stray, wrong_name, candidate_elig):
        assert path.exists(), path
    assert path_sym.is_symlink() and target.is_file()


def test_sweep_keeps_bundles_when_state_is_unreadable(tmp_path, monkeypatch):
    world = setup_state(tmp_path, monkeypatch)
    service, repo, base, home = world["service"], world["repo"], world["base"], world["home"]
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate")
    aid = start_attempt(service, "node-a")["attempt_id"]
    set_attempt(service, aid, artifact_ref=head)
    insert_custody(service, head)
    bundle = finish_bundle_path(home, DRIVER, aid)
    bundle_for(repo, bundle, head)
    broken = tmp_path / "broken.sqlite"
    sqlite3.connect(str(broken)).close()
    for db in (broken, tmp_path / "missing.sqlite"):
        result = _run_sweep("--home", str(home), "--state-db", str(db), "--apply")
        assert result["categories"]["unreadable"]["count"] == 1
        assert result["deleted"]["count"] == 0
        assert bundle.is_file()


# --------------------------------------------------------------- real measurement
def test_real_repository_delta_bundle_is_much_smaller_than_full_bundle(tmp_path, monkeypatch):
    todo_cli = _todo_cli()
    repo, _initial = make_repo(tmp_path, {"seed.bin": bytes(range(256)) * 16})
    for index in range(20):
        payload = random.Random(1000 + index).randbytes(32 * 1024)
        commit(repo, {"history/batch%d.bin" % index: payload}, "history %d" % index)
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"app.py": "value = 2\n"}, "candidate change")

    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: [base])
    delta = todo_cli._candidate(str(tmp_path / "out-full-delta"), str(repo), "attempt-delta",
                                "p" * 64, [], "brief")
    monkeypatch.setattr(todo_cli, "bundle_bases", lambda: None)
    full = todo_cli._candidate(str(tmp_path / "out-full"), str(repo), "attempt-full",
                               "p" * 64, [], "brief")
    delta_bytes = Path(delta["git_bundle"]["path"]).stat().st_size
    full_bytes = Path(full["git_bundle"]["path"]).stat().st_size
    assert delta["bundle_form"] == "delta" and full["bundle_form"] == "full"
    assert delta["artifact"] == head and full["artifact"] == head
    assert delta["bundle_bytes"] == delta_bytes and full["bundle_bytes"] == full_bytes
    assert delta["git_bundle"]["base_commit"] == base
    assert set(full["git_bundle"]) == {"path", "sha256"}
    # The delta carries only work after the base; the full bundle carries the whole history.
    assert full_bytes > 500 * 1024
    assert delta_bytes < full_bytes // 10
    # Both report files match their descriptors.
    assert delta["git_bundle"]["sha256"] == sha256_file(Path(delta["git_bundle"]["path"]))
    assert full["git_bundle"]["sha256"] == sha256_file(Path(full["git_bundle"]["path"]))

STANDALONE_BOOT = """
import runpy, sys
todo, yaml_dir = sys.argv[1], sys.argv[2]
sys.path[:0] = [todo]
sys.path.append(yaml_dir)
sys.argv = ["dsh_todo", *sys.argv[3:]]
runpy.run_module("dsh_todo", run_name="__main__", alter_sys=True)
"""


def test_standalone_package_finish_stays_full_with_visible_fallback(tmp_path):
    """With no host hooks at all, the package's default bundle_bases returns None and
    finish keeps its unchanged full-bundle path while naming the fallback reason."""
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "mini.yaml").write_text(MINI_TEMPLATE, encoding="utf-8")
    repo, base = make_repo(tmp_path)
    store, out = tmp_path / "store", tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "PYTHONDONTWRITEBYTECODE": "1", "DSH_TODO_TEMPLATES": str(templates)}
    yaml_dir = str(Path(yaml.__file__).resolve().parents[1])

    def standalone(*args):
        done = subprocess.run(
            [sys.executable, "-I", "-S", "-c", STANDALONE_BOOT, str(TODO_ROOT), yaml_dir, *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
        assert done.stdout.strip(), f"no stdout (rc={done.returncode}): {done.stderr}"
        result = json.loads(done.stdout)
        assert done.returncode == 0, result
        return result

    created = standalone(
        "create", "--store", str(store), "--template", "mini",
        "--params", json.dumps({"paths": ["app.py"], "scope": ["app.py"]}),
        "--attempt", "att-1", "--node-key", "k", "--context-hash", "c" * 64,
        "--base-sha", base, "--workspace", str(repo), "--goal", "change app.py")
    assert created["items"] == ["write", "deliver"]
    standalone("begin", "--store", str(store), "--attempt", "att-1", "--item", "write")
    (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
    assert standalone("done", "--store", str(store), "--attempt", "att-1",
                      "--item", "write")["outcome"] == "pass"
    head = commit(repo, {}, "change")
    standalone("begin", "--store", str(store), "--attempt", "att-1", "--item", "deliver")
    assert standalone("done", "--store", str(store), "--attempt", "att-1",
                      "--item", "deliver")["outcome"] == "pass"
    finished = standalone("finish", "--store", str(store), "--attempt", "att-1", "--out", str(out))
    assert finished["candidate"] is True and finished["artifact"] == head
    assert finished["bundle_form"] == "full"
    assert finished["bundle_fallback_reason"] == "no-host-base-hook"
    assert set(finished["git_bundle"]) == {"path", "sha256"}
    bundle = Path(finished["git_bundle"]["path"])
    assert bundle == out / "att-1.bundle"
    assert finished["bundle_bytes"] == bundle.stat().st_size
    report = json.loads(Path(finished["report"]).read_text())
    assert report["git_bundle"] == finished["git_bundle"]
    empty = tmp_path / "empty-verify"
    empty.mkdir()
    git(empty, "init", "--bare", "-q")
    git(empty, "bundle", "verify", str(bundle))
    assert "prerequisite" not in git(empty, "bundle", "verify", str(bundle)).lower()

