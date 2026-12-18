"""Per-project maintenance for the default-off platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 5.2, 8.8 and
the owner's 2026-12-17 S6 ruling.

First-launch maintenance is deliberately non-destructive:

* ``fsck_project`` runs ``git fsck --strict --no-reflogs`` for one project
  repository under its repository lock (a shared lock: read-only verification
  still excludes a concurrent repack/pack replacement, which takes the
  exclusive lock), and records ``checked_at``, ``ok``, ``errors``,
  ``object_count`` and ``object_bytes`` in ``state_git_fsck_runs``.  A failure
  is logged at ERROR level naming the project (and returned as the result's
  ``alert`` text).
* ``repack_project`` performs first-launch pack consolidation for one project
  under its exclusive repository lock: it runs ONLY
  ``git repack -a -d``.  It never deletes a ref, never runs ``git prune`` and
  never releases new-store versions (the 4b release/ref-deletion/GC path is
  intentionally absent under the S6 ruling).  Before/after pack count, object
  count and object bytes, ``reclaimed_bytes`` and ``result`` are recorded in
  ``state_git_gc_runs``.  Every ref and every present custody commit's closure
  is verified to survive the consolidation; a mismatch fails the run.

Every mutating entry point requires ``AITELIER_STATE_GIT_CUSTODY`` to be
explicitly enabled (the feature stays default-off), reads and validates the
project's mapping in ``state_git_projects``, and refuses before touching the
filesystem when disabled.  ``inventory`` is the read-only default used by
``tools/maintain_platform_custody.py``: it opens the State database read-only,
runs no Git command, writes nothing and never creates the custody root or a
project repository.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess

from core import closed_git, state_git_custody as custody
from core.state_graph import StateConflict, now

__all__ = [
    "GC_RESULT_OK", "GC_RESULT_FAILED", "GC_RESULT_SKIPPED",
    "custody_projects", "fsck_project", "repack_project",
    "run_fsck", "run_repack", "inventory",
]

logger = logging.getLogger("aitelier.state_git_custody_maintenance")

GC_RESULT_OK = "ok"
GC_RESULT_FAILED = "failed"
GC_RESULT_SKIPPED = "skipped"

_GIT = custody._GIT
_GIT_TIMEOUT_SEC = custody._GIT_TIMEOUT_SEC
_DETAIL_LIMIT = 2000


def _bounded_detail(value) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text[:_DETAIL_LIMIT]


def _run_git(repo, *args: str, timeout: float | None = None):
    """Run one maintenance Git command under the closed backend environment."""
    argv = [
        _GIT, "--no-pager", "--no-replace-objects", "-C", str(repo), *args,
    ]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=closed_git.closed_env(),
            timeout=_GIT_TIMEOUT_SEC if timeout is None else timeout,
            check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            "platform Git custody maintenance Git operation unavailable: "
            f"{type(exc).__name__}") from exc


def _error_tail(result) -> str:
    lines = ((result.stderr or "") + "\n" + (result.stdout or "")).strip().splitlines()
    return lines[-1][:300] if lines else f"exit {result.returncode}"


def _parse_count_objects(text: str) -> dict:
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, raw = line.partition(": ")
        if not sep:
            continue
        key = key.strip()
        raw = raw.strip()
        if key not in {"count", "size", "in-pack", "size-pack", "packs"}:
            continue
        try:
            values[key] = int(raw)
        except ValueError as exc:
            raise StateConflict(
                f"platform Git custody object accounting is malformed: {key}") from exc
    try:
        loose_count = values["count"]
        loose_kib = values["size"]
        in_pack = values["in-pack"]
        size_pack_kib = values["size-pack"]
        packs = values["packs"]
    except KeyError as exc:
        raise StateConflict(
            f"platform Git custody object accounting is incomplete: {exc.args[0]}") from exc
    return {
        "packs": packs,
        "count": loose_count,
        "size_kib": loose_kib,
        "in_pack": in_pack,
        "size_pack_kib": size_pack_kib,
        "object_count": loose_count + in_pack,
        "object_bytes": (loose_kib + size_pack_kib) * 1024,
    }


def _count_objects(repo) -> dict:
    result = _run_git(repo, "count-objects", "-v")
    if result.returncode != 0:
        raise StateConflict(
            "platform Git custody object accounting failed: " + _error_tail(result))
    return _parse_count_objects(result.stdout or "")


def _refs_snapshot(repo) -> list[tuple[str, str]]:
    result = _run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    if result.returncode != 0:
        raise StateConflict(
            "platform Git custody ref snapshot failed: " + _error_tail(result))
    rows: list[tuple[str, str]] = []
    for line in (result.stdout or "").splitlines():
        target, sep, name = line.partition(" ")
        if not sep:
            raise StateConflict("platform Git custody ref snapshot is malformed")
        rows.append((target.strip(), name.strip()))
    return sorted(rows)


def _is_fsck_error_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if lowered.startswith(("notice:", "warning:")):
        return False
    return lowered.startswith((
        "error:", "fatal:", "missing ", "broken link", "damaged ", "sha1 mismatch",
        "bad ", "cannot ", "corrupt"))


def _project_repo_path(store, project_id: str, root=None) -> Path:
    with store.transaction() as conn:
        mapping = conn.execute(
            "SELECT repo_key FROM state_git_projects WHERE project_id=?",
            (project_id,)).fetchone()
    if mapping is None:
        raise StateConflict(
            f"platform Git custody maintenance for project {project_id} refused: "
            "project repository mapping is missing")
    expected = custody.repo_key(project_id)
    if mapping["repo_key"] != expected:
        raise StateConflict(
            f"platform Git custody maintenance for project {project_id} refused: "
            "project repository mapping conflicts")
    return custody.project_repo_path(project_id, root)


def custody_projects(store) -> list[str]:
    """Projects that have platform custody maintenance state, sorted by id."""
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT project_id FROM state_git_projects "
            "UNION SELECT project_id FROM state_git_custody "
            "WHERE state='present' ORDER BY project_id").fetchall()
    return [row[0] for row in rows]


def _require_project(project_id) -> str:
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    custody.repo_key(project_id)
    return project_id


def _present_custody_rows(store, project_id: str) -> list[dict]:
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT commit_sha, tree_sha, ref_name FROM state_git_custody "
            "WHERE project_id=? AND state='present' ORDER BY commit_sha",
            (project_id,)).fetchall()
    return [dict(row) for row in rows]


def _verify_present_closures(repo: Path, rows: list[dict]) -> None:
    for row in rows:
        commit_sha = row["commit_sha"]
        ref_name = row["ref_name"]
        target = custody.ref_value(repo, ref_name)
        if target != commit_sha:
            raise StateConflict(
                f"platform Git custody present ref {ref_name} is missing or wrong")
        resolved = _run_git(repo, "rev-parse", "--verify", "--quiet",
                            commit_sha + "^{commit}")
        if resolved.returncode != 0 or (resolved.stdout or "").strip() != commit_sha:
            raise StateConflict(
                f"platform Git custody present commit {commit_sha} is missing or corrupt")
        tree = _run_git(repo, "rev-parse", "--verify", "--quiet",
                        commit_sha + "^{tree}")
        if (tree.returncode != 0
                or (tree.stdout or "").strip() != row["tree_sha"]):
            raise StateConflict(
                f"platform Git custody present commit {commit_sha} tree is missing or wrong")
        listing = _run_git(repo, "rev-list", "--objects", "--missing=print",
                           "--no-object-names", commit_sha)
        if listing.returncode != 0:
            raise StateConflict(
                f"platform Git custody present closure {commit_sha} check failed: "
                + _error_tail(listing))
        missing = [line for line in (listing.stdout or "").splitlines()
                   if line.strip().startswith("?")]
        if missing:
            raise StateConflict(
                f"platform Git custody present closure {commit_sha} is missing "
                f"{len(missing)} object(s)")


def _insert_fsck_run(store, *, project_id: str, run_id: str, checked_at: str,
                     ok: int, errors: int, object_count: int,
                     object_bytes: int) -> None:
    with store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_fsck_runs(project_id,run_id,checked_at,ok,errors,"
            "object_count,object_bytes) VALUES(?,?,?,?,?,?,?)",
            (project_id, run_id, checked_at, ok, errors, object_count, object_bytes))


def _insert_gc_run(store, *, project_id: str, run_id: str, started_at: str,
                   finished_at: str, before: dict | None, after: dict | None,
                   reclaimed_bytes: int | None, result: str,
                   detail: str | None) -> None:
    with store.transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO state_git_gc_runs(project_id,run_id,started_at,finished_at,"
            "packs_before,packs_after,object_count_before,object_count_after,"
            "object_bytes_before,object_bytes_after,reclaimed_bytes,peak_rss_bytes,"
            "result,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                project_id, run_id, started_at, finished_at,
                before["packs"] if before else None,
                after["packs"] if after else None,
                before["object_count"] if before else None,
                after["object_count"] if after else None,
                before["object_bytes"] if before else None,
                after["object_bytes"] if after else None,
                reclaimed_bytes, None, result, detail,
            ))


def fsck_project(store, project_id: str, *, root=None, run_id: str | None = None) -> dict:
    """Run ``git fsck --strict --no-reflogs`` for one project under its lock.

    The result is always recorded in ``state_git_fsck_runs`` (ok=0 and
    errors>=1 on corruption or repository failure) and a failed run logs an
    ERROR naming the project and returns the same text as ``alert``.
    """
    custody._require_enabled("custody fsck maintenance")
    project_id = _require_project(project_id)
    run_id = run_id or ("fsck-" + secrets.token_hex(12))
    checked_at = now()
    ok = 0
    errors = 0
    object_count = 0
    object_bytes = 0
    alert = None
    try:
        repo = _project_repo_path(store, project_id, root)
        if not os.path.lexists(repo):
            raise StateConflict(
                f"platform Git custody maintenance for project {project_id} refused: "
                "project repository is missing")
        with custody.shared_repo_lock(repo):
            custody._verify_project_repo(repo)
            stats = _count_objects(repo)
            object_count = stats["object_count"]
            object_bytes = stats["object_bytes"]
            result = _run_git(repo, "fsck", "--strict", "--no-reflogs")
            output = ((result.stderr or "") + "\n" + (result.stdout or ""))
            if result.returncode == 0:
                ok = 1
                errors = 0
            else:
                error_lines = [line.strip() for line in output.splitlines()
                               if _is_fsck_error_line(line)]
                ok = 0
                errors = max(1, len(error_lines))
                first = error_lines[0][:300] if error_lines else _error_tail(result)
                alert = (f"platform Git custody fsck failed for project {project_id} "
                         f"(run {run_id}): {errors} error(s): {first}")
        if ok:
            logger.info(
                "platform Git custody fsck ok for project %s (run %s, objects=%d)",
                project_id, run_id, object_count)
        else:
            logger.error("%s", alert)
    except Exception as exc:  # noqa: BLE001 - record and alert per project
        ok = 0
        errors = max(errors, 1)
        alert = (f"platform Git custody fsck failed for project {project_id} "
                 f"(run {run_id}): {exc}")
        logger.error("%s", alert)
    _insert_fsck_run(
        store, project_id=project_id, run_id=run_id, checked_at=checked_at,
        ok=ok, errors=errors, object_count=object_count,
        object_bytes=object_bytes)
    return {
        "project_id": project_id,
        "run_id": run_id,
        "checked_at": checked_at,
        "ok": bool(ok),
        "errors": errors,
        "object_count": object_count,
        "object_bytes": object_bytes,
        "alert": alert,
    }


def repack_project(store, project_id: str, *, root=None,
                   run_id: str | None = None) -> dict:
    """First-launch pack consolidation: ``git repack -a -d`` only, per project.

    Runs under the exclusive project repository lock.  No ref is deleted, no
    ``git prune`` runs and no new-store release/ref-deletion/GC path exists.
    All refs and every present custody closure are verified to survive, and
    before/after accounting is recorded in ``state_git_gc_runs``.
    """
    custody._require_enabled("custody pack consolidation")
    project_id = _require_project(project_id)
    run_id = run_id or ("gc-" + secrets.token_hex(12))
    started_at = now()
    before: dict | None = None
    after: dict | None = None
    result_name = GC_RESULT_FAILED
    detail = None
    alert = None
    try:
        repo = _project_repo_path(store, project_id, root)
        if not os.path.lexists(repo):
            raise StateConflict(
                f"platform Git custody maintenance for project {project_id} refused: "
                "project repository is missing")
        present_rows = _present_custody_rows(store, project_id)
        with custody.exclusive_repo_lock(repo):
            custody._verify_project_repo(repo)
            refs_before = _refs_snapshot(repo)
            before = _count_objects(repo)
            proc = _run_git(repo, "repack", "-a", "-d")
            if proc.returncode != 0:
                raise StateConflict(
                    "platform Git custody pack consolidation failed: " + _error_tail(proc))
            after = _count_objects(repo)
            refs_after = _refs_snapshot(repo)
            if refs_after != refs_before:
                raise StateConflict(
                    "platform Git custody pack consolidation changed repository refs")
            _verify_present_closures(repo, present_rows)
            result_name = GC_RESULT_OK
            detail = _bounded_detail(json.dumps({
                "mode": "repack-a-d",
                "packs_before": before["packs"],
                "packs_after": after["packs"],
                "object_count_before": before["object_count"],
                "object_count_after": after["object_count"],
                "object_bytes_before": before["object_bytes"],
                "object_bytes_after": after["object_bytes"],
                "refs_preserved": len(refs_after),
            }, sort_keys=True))
            logger.info(
                "platform Git custody pack consolidation ok for project %s "
                "(run %s, packs %d->%d, objects=%d)",
                project_id, run_id, before["packs"], after["packs"],
                after["object_count"])
    except Exception as exc:  # noqa: BLE001 - record and alert per project
        result_name = GC_RESULT_FAILED
        detail = _bounded_detail(f"{type(exc).__name__}: {exc}")
        alert = (f"platform Git custody pack consolidation failed for project "
                 f"{project_id} (run {run_id}): {exc}")
        logger.error("%s", alert)
    finished_at = now()
    reclaimed = None
    if before is not None and after is not None:
        reclaimed = max(0, before["object_bytes"] - after["object_bytes"])
    _insert_gc_run(
        store, project_id=project_id, run_id=run_id, started_at=started_at,
        finished_at=finished_at, before=before, after=after,
        reclaimed_bytes=reclaimed, result=result_name, detail=detail)
    return {
        "project_id": project_id,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "packs_before": before["packs"] if before else None,
        "packs_after": after["packs"] if after else None,
        "object_count_before": before["object_count"] if before else None,
        "object_count_after": after["object_count"] if after else None,
        "object_bytes_before": before["object_bytes"] if before else None,
        "object_bytes_after": after["object_bytes"] if after else None,
        "reclaimed_bytes": reclaimed,
        "result": result_name,
        "detail": detail,
        "alert": alert,
    }


def run_fsck(store, *, project_id: str | None = None, root=None) -> list[dict]:
    """Run fsck maintenance for one project or every custody project."""
    projects = ([_require_project(project_id)] if project_id is not None
                else custody_projects(store))
    return [fsck_project(store, project, root=root) for project in projects]


def run_repack(store, *, project_id: str | None = None, root=None) -> list[dict]:
    """Run first-launch pack consolidation for one or every custody project."""
    projects = ([_require_project(project_id)] if project_id is not None
                else custody_projects(store))
    return [repack_project(store, project, root=root) for project in projects]


def _connect_readonly(db_path):
    path = Path(db_path)
    if not path.is_file():
        raise StateConflict(f"State database {db_path} does not exist")
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise StateConflict(
            f"State database {db_path} is unavailable: {type(exc).__name__}") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def inventory(db_path, *, project_id: str | None = None, root=None) -> dict:
    """Read-only maintenance inventory/plan; writes nothing and runs no Git."""
    conn = _connect_readonly(db_path)
    try:
        projects_j = []
        if _table_exists(conn, "state_git_projects"):
            projects_j.append(conn.execute(
                "SELECT project_id FROM state_git_projects").fetchall())
        if _table_exists(conn, "state_git_custody"):
            projects_j.append(conn.execute(
                "SELECT DISTINCT project_id FROM state_git_custody "
                "WHERE state='present'").fetchall())
        names = sorted({row[0] for rows in projects_j for row in rows
                        if isinstance(row[0], str)})
        if project_id is not None:
            names = [name for name in names if name == project_id]
        projects = []
        for name in names:
            present = released = 0
            if _table_exists(conn, "state_git_custody"):
                for state in ("present", "released"):
                    row = conn.execute(
                        "SELECT count(*) FROM state_git_custody "
                        "WHERE project_id=? AND state=?", (name, state)).fetchone()
                    if state == "present":
                        present = row[0]
                    else:
                        released = row[0]
            mapping = None
            if _table_exists(conn, "state_git_projects"):
                row = conn.execute(
                    "SELECT repo_key FROM state_git_projects WHERE project_id=?",
                    (name,)).fetchone()
                mapping = row[0] if row is not None else None
            repo = custody.project_repo_path(name, root)
            last_fsck = last_gc = None
            if _table_exists(conn, "state_git_fsck_runs"):
                row = conn.execute(
                    "SELECT run_id, checked_at, ok, errors FROM state_git_fsck_runs "
                    "WHERE project_id=? ORDER BY checked_at DESC, run_id DESC LIMIT 1",
                    (name,)).fetchone()
                if row is not None:
                    last_fsck = dict(row)
            if _table_exists(conn, "state_git_gc_runs"):
                row = conn.execute(
                    "SELECT run_id, started_at, finished_at, result FROM state_git_gc_runs "
                    "WHERE project_id=? ORDER BY started_at DESC, run_id DESC LIMIT 1",
                    (name,)).fetchone()
                if row is not None:
                    last_gc = dict(row)
            projects.append({
                "project_id": name,
                "present": present,
                "released": released,
                "repo_key": mapping,
                "repo_path": str(repo),
                "repo_exists": os.path.lexists(repo),
                "last_fsck": last_fsck,
                "last_gc": last_gc,
            })
        return {
            "status": "ok",
            "mode": "inventory",
            "writes_performed": 0,
            "flag_enabled": custody.enabled(),
            "projects": projects,
        }
    finally:
        conn.close()
