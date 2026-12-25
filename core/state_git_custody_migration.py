"""Owner-run migration for the default-off per-project platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 6 (M0/M2/M4),
8.7 and 10. This module is the implementation behind
``tools/migrate_platform_custody.py``. It never touches the old store's bytes
or the release ledgers: old ``state_git_artifacts`` rows and
``state_git_bundle_store`` payloads stay byte-for-byte unchanged; only the
additive platform custody tables (``state_git_projects``, ``state_git_custody``,
``state_git_custody_migration``) and per-project custody repositories are
written, and only when the caller explicitly asks to export with the feature
flag enabled.

Three operations:

* ``inventory`` (the default, read-only) reads the ACTUAL present old rows at
  run time (no hard-coded baseline count), records a watermark timestamp,
  derives project ownership ONLY from State tables (attempts, evidence,
  acceptances and history links; ``run_isolation`` run/project ids are never
  used), reports legacy vs typed ``retained_ref`` shapes, lists unowned commits
  separately, verifies stored-byte digests (all rows by default, or an explicit
  prefix sample), checks every verified bundle header against the migration
  exportability rule, and reports a disk/time projection from a sampled export
  rehearsal. Malformed references, unreadable/missing stored bytes, digest
  mismatches, malformed/non-exportable bundle headers and rehearsal failures
  fail closed with the row listed. The projection imports each project's
  sampled bundles sequentially into one throwaway bare repository and reports
  the measured incremental unique bytes, so cross-version object dedup within a
  project is reflected instead of linear single-sample extrapolation; a bound
  State source repository's object-store size caps the projected unique bytes
  when a source binding is present. It opens the database read-only and never
  creates the custody root or a project repository; the rehearsal runs in a
  system temporary directory.
* ``export`` (explicit ``--apply`` and feature flag enabled) exports, per
  owning project, present owned rows oldest to newest (by
  ``state_git_artifacts.created_at``, tie-break commit SHA). Each (project,
  commit) target loads the verified stored bundle bytes through
  ``load_stored_bundle`` (the legacy absolute-path CAS shape is never opened),
  verifies the old digest once, imports the bundle only into a short-lived
  per-project quarantine repository whose sole alternate is that project's
  repository (read-only), verifies commit/tree/closure, computes the canonical
  closure digest, and promotes ONLY the missing objects into the project
  repository under its exclusive lock. It then creates the protected custody
  ref, and under the same exclusive lock commits a short SQLite transaction
  inserting the project mapping, the ``state_git_custody`` row
  (``intake_kind='migrated'``, historical artifact ``bundle_sha256`` preserved,
  computed ``closure_sha256``, ``base_commit_sha=NULL``, ``state='present'``)
  and the ``state_git_custody_migration`` checkpoint. Objects/ref are durable
  before the DB commit; the quarantine directory is deleted immediately after
  each commit and also on failure. A single failed target is recorded as
  failed (checkpoint and summary) and the pass continues with the remaining
  targets, returning overall ``failed`` (nonzero) at the end. No SQLite write
  lock is held across Git, hashing or copying work. A hard disk-free floor is
  checked before each target's writes (three times the bundle size plus the
  configured floor, the same admission conservatism as intake); crossing it
  stops the run with a resumable pending checkpoint and status
  ``stopped_disk_floor``.
* ``verify`` (read-only) re-verifies every present row in both stores: old
  artifact store bytes/digest load for unreleased present rows, and every
  present ``state_git_custody`` row is materialized through the reader
  (``core.state_git_custody_reads.materialize_platform_plan``) into a fresh
  empty temporary destination repository and its closure digest compared.
  Failures name the commit (and project where applicable). State is not
  written.

Migration-only legacy multi-head snapshot rule: October legacy bundles are
whole-repository snapshots whose v2 header may list many heads (for example
``refs/retained/heads/main`` plus dozens of
``refs/retained/remotes/origin/*``), carry no prerequisites, and whose
candidate commit is not necessarily one of the heads. For migration only, the
bundle is unbundled in its per-project quarantine and accepted when the
candidate commit exists, its tree matches the recorded artifact tree, and the
candidate commit's closure is complete; no refs are created for the other
heads, and promotion copies only the missing objects reachable from the
candidate commit's closure so objects reachable only from other heads never
enter the project repository. New custody intake keeps its strict
single-head-matching-candidate rule unchanged (this module never relaxes
``core.state_git_custody_intake._validate_bundle_header``).

Runbook precondition for the migration marker: the private
``state_git_custody_migration_marker`` table is created when ``StateService``
initializes the State schema, not by a bare ``StateDatabase()`` connection. On
switch day the backend must be restarted once (or ``StateService`` initialized
once) before ``tools/release_bundle_store.py --set-migration-marker`` can be
used; that CLI reports the missing table until the schema upgrade has run.

Safe choices for points left open by the design:

* The "62 priority list" is external evidence from a host repository check
  this tool cannot reproduce; the tool never fabricates it. ``priority`` is
  the validation-failure list (unreadable/missing stored bytes, digest
  mismatches, malformed references) in row order, followed by the sampled
  projection.
* Legacy inline ``bundle_bytes`` rows are reported explicitly. Export reads
  bytes only from ``state_git_bundle_store``; a present non-released artifact
  with no readable stored bundle (including inline-only rows and legacy CAS
  path rows whose store entry is gone) fails closed instead of consulting the
  inline bytes or the CAS path.
* ``state_git_custody_migration.phase`` uses ``pending`` / ``failed`` / ``done``
  (``verified`` checkpoints are recognized as done-like when read). Every
  export attempt increments ``attempts`` and records ``last_error`` and
  ``updated_at``. A disk-floor stop leaves a resumable ``pending`` row whose
  ``last_error`` starts with ``stopped_disk_floor``.
* A pre-existing protected custody ref with no committed custody row is treated
  as crash recovery: after verifying the old stored bytes, the repository,
  the ref target, commit/tree, closure connectivity and computed closure
  digest are verified, then the mapping/custody/migration rows are committed
  without re-importing the bundle.
* ``--limit`` bounds the number of (project, commit) exports or recoveries in a
  run; already-verified existing targets that are only re-checked do not count.
* Quarantine directories created by this tool use the ``mig-`` prefix and a
  dead ``mig-*`` quarantine left by a killed process (its kernel flock is no
  longer held) is removed at export start; live intakes are never touched.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time

from core import closed_git, state_git_custody as custody
from core import state_git_artifacts as artifacts
from core import state_git_custody_intake as intake
from core.state_bundle_limits import MAX_BUNDLE_BYTES
from core.state_graph import StateConflict, now

__all__ = [
    "DEFAULT_FREE_FLOOR_BYTES", "DEFAULT_FREE_FLOOR_MIB", "MIGRATION_INTAKE_PREFIX",
    "STATUS_OK", "STATUS_FAILED", "STATUS_STOPPED_DISK_FLOOR",
    "DiskFloorStop", "inventory", "export", "verify",
]

DEFAULT_FREE_FLOOR_MIB = 5 * 1024
DEFAULT_FREE_FLOOR_BYTES = DEFAULT_FREE_FLOOR_MIB * 1024 * 1024
MIGRATION_INTAKE_PREFIX = "mig-"
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_STOPPED_DISK_FLOOR = "stopped_disk_floor"

PHASE_PENDING = "pending"
PHASE_FAILED = "failed"
PHASE_DONE = "done"
PHASE_DONE_LIKE = frozenset({"done", "verified"})

_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_MAX_ERROR_CHARS = 500


class DiskFloorStop(Exception):
    """The configured custody filesystem free-space floor would be crossed."""


# --------------------------------------------------------------------- helpers
def _bounded_error(exc: BaseException | str) -> str:
    text = exc if isinstance(exc, str) else str(exc)
    text = " ".join(text.split())
    return text[:_MAX_ERROR_CHARS]


def _cleanup_error(stage: str, exc: BaseException) -> str:
    return _bounded_error(f"{stage}: {type(exc).__name__}: {exc}")[:300]


def _state_now() -> str:
    return now()


def _connect(db_path, *, readonly: bool):
    path = Path(db_path)
    if not path.is_file():
        raise StateConflict(f"State database {db_path} does not exist")
    try:
        if readonly:
            conn = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
        else:
            conn = sqlite3.connect(str(path), isolation_level=None)
    except sqlite3.Error as exc:
        raise StateConflict(f"State database {db_path} is unavailable: {type(exc).__name__}") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _require_tables(conn, names) -> None:
    missing = [name for name in names if not _table_exists(conn, name)]
    if missing:
        raise StateConflict(
            f"State database lacks {', '.join(missing)}; start the server once so the "
            "State schema upgrade runs, then retry")


def _validate_commit(value, label: str) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 40 lowercase hexadecimal characters")
    return value


def _validate_digest(value, label: str) -> str:
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 64 lowercase hexadecimal characters")
    return value


def _validate_migration_bundle_header(header: dict, *, commit_sha: str) -> tuple[str, ...]:
    """Validate a bundle header under the MIGRATION-ONLY legacy snapshot rule.

    Legacy migration bundles are whole-repository snapshots: one or more head
    lines, no prerequisite lines, and the candidate commit need not appear as
    one of the heads. Whether the candidate commit actually exists, matches the
    artifact tree and has a complete closure is verified after unboundling it
    into the per-project quarantine. New custody intake continues to use
    ``core.state_git_custody_intake._validate_bundle_header`` with its strict
    single-head-matching-candidate rule.
    """
    _validate_commit(commit_sha, "candidate commit")
    if not isinstance(header, dict):
        raise StateConflict("Git bundle header is malformed")
    heads = header.get("heads")
    prereqs = header.get("prereqs")
    if not isinstance(heads, tuple) or not isinstance(prereqs, tuple):
        raise StateConflict("Git bundle header is malformed")
    if not heads:
        raise StateConflict("Git bundle header contains no head lines")
    if prereqs:
        raise StateConflict(
            "migration bundle cannot carry prerequisite lines; legacy migration "
            "bundles are full snapshots")
    for entry in heads:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise StateConflict("Git bundle header is malformed")
        oid, ref = entry
        if not isinstance(oid, str) or not _COMMIT_RE.fullmatch(oid) \
                or not isinstance(ref, str) or not ref:
            raise StateConflict("Git bundle header is malformed")
    return prereqs


def _root_path(root=None) -> Path:
    return Path(os.path.abspath(str(root))) if root is not None else custody.custody_root()


def _free_bytes(path) -> int:
    """Free bytes on the filesystem holding ``path`` (monkeypatchable probe)."""
    return shutil.disk_usage(path).free


def _require_free_space(path, needed: int, floor: int) -> None:
    free = _free_bytes(path)
    required = int(floor) + max(0, int(needed))
    if free < required:
        raise DiskFloorStop(
            "platform Git custody filesystem has insufficient free space: "
            f"free {free} bytes, need {required} bytes ({max(0, int(needed))} bytes plus "
            f"{int(floor)} byte floor)")


def _is_disk_floor_error(exc: BaseException) -> bool:
    if isinstance(exc, DiskFloorStop):
        return True
    text = str(exc).lower()
    return "insufficient free space" in text or "free-space floor" in text


def _safe_release(conn, digest):
    if not isinstance(digest, str) or not digest:
        return None
    try:
        return artifacts.bundle_release(conn, digest)
    except sqlite3.Error:
        return None


# ---------------------------------------------------------- state table scans
def _load_store_map(conn) -> dict:
    if not _table_exists(conn, artifacts.BUNDLE_STORE):
        return {}
    result = {}
    for row in conn.execute(
            f"SELECT bundle_sha256, codec, base_sha256, raw_size, length(payload) AS payload_bytes "
            f"FROM {artifacts.BUNDLE_STORE}"):
        result[row["bundle_sha256"]] = {
            "codec": row["codec"],
            "base_sha256": row["base_sha256"],
            "raw_size": int(row["raw_size"]),
            "payload_bytes": int(row["payload_bytes"]),
        }
    return result


def _load_custody_rows(conn):
    by_project: dict = {}
    by_commit: dict = {}
    if not _table_exists(conn, "state_git_custody"):
        return by_project, by_commit
    rows = [dict(row) for row in conn.execute(
        "SELECT project_id, commit_sha, tree_sha, bundle_sha256, closure_sha256, "
        "intake_kind, base_commit_sha, ref_name, state, created_at, released_at "
        "FROM state_git_custody ORDER BY project_id, created_at, commit_sha")]
    for row in rows:
        by_project[(row["project_id"], row["commit_sha"])] = row
        by_commit.setdefault(row["commit_sha"], []).append(row)
    return by_project, by_commit


def _load_migration_rows(conn) -> dict:
    if not _table_exists(conn, "state_git_custody_migration"):
        return {}
    return {
        (row["project_id"], row["commit_sha"]): dict(row)
        for row in conn.execute(
            "SELECT project_id, commit_sha, phase, attempts, last_error, updated_at "
            "FROM state_git_custody_migration")
    }


def _load_ownership(conn) -> dict:
    """Seed contract: owning State project ids from State tables ONLY.

    Run-level ``run_isolation`` identifiers are never consulted. Evidence is
    joined through its attempt to ``state_attempts.project_id``; receipts use
    their own ``project_id``; history links count both ``artifact_ref`` and
    ``kind='commit' AND ref=commit``.
    """
    owners: dict = {}

    def add(commit, project_id):
        if isinstance(commit, str) and commit and isinstance(project_id, str) and project_id:
            owners.setdefault(commit, set()).add(project_id)

    if _table_exists(conn, "state_attempts"):
        for row in conn.execute(
                "SELECT artifact_ref, project_id FROM state_attempts "
                "WHERE artifact_ref IS NOT NULL"):
            add(row["artifact_ref"], row["project_id"])
    if _table_exists(conn, "state_evidence") and _table_exists(conn, "state_attempts"):
        for row in conn.execute(
                "SELECT e.artifact_ref AS artifact_ref, a.project_id AS project_id "
                "FROM state_evidence e JOIN state_attempts a ON a.attempt_id = e.attempt_id "
                "WHERE e.artifact_ref IS NOT NULL"):
            add(row["artifact_ref"], row["project_id"])
    if _table_exists(conn, "state_acceptances"):
        for row in conn.execute(
                "SELECT artifact_ref, project_id FROM state_acceptances "
                "WHERE artifact_ref IS NOT NULL"):
            add(row["artifact_ref"], row["project_id"])
    if _table_exists(conn, "state_history_links"):
        for row in conn.execute(
                "SELECT project_id, artifact_ref, kind, ref FROM state_history_links "
                "WHERE artifact_ref IS NOT NULL OR kind = 'commit'"):
            if row["artifact_ref"]:
                add(row["artifact_ref"], row["project_id"])
            if row["kind"] == "commit" and row["ref"]:
                add(row["ref"], row["project_id"])
    return {commit: sorted(projects) for commit, projects in owners.items()}


def _load_source_bindings(conn) -> dict:
    """Read State source bindings (if the table exists) for projection bounds."""
    if not _table_exists(conn, "state_source_bindings"):
        return {}
    bindings: dict = {}
    for row in conn.execute(
            "SELECT project_id, repo_path, common_dir FROM state_source_bindings"):
        bindings[row["project_id"]] = {
            "repo_path": row["repo_path"],
            "common_dir": row["common_dir"],
        }
    return bindings


def _source_repo_object_bytes(binding: dict) -> int | None:
    """On-disk size of a bound source repository's Git object store (read-only)."""
    if not isinstance(binding, dict):
        return None
    candidates = []
    common = binding.get("common_dir")
    if isinstance(common, str) and common:
        common_path = Path(common)
        candidates.append(common_path if common_path.name == "objects"
                          else common_path / "objects")
    repo = binding.get("repo_path")
    if isinstance(repo, str) and repo:
        repo_path = Path(repo)
        candidates.append(repo_path / ".git" / "objects")
        candidates.append(repo_path / "objects")
    for objects in candidates:
        try:
            if not objects.is_dir():
                continue
            total = 0
            for directory, _subdirs, files in os.walk(objects, followlinks=False):
                for name in files:
                    try:
                        st = os.lstat(os.path.join(directory, name))
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        total += int(st.st_size)
            return total
        except OSError:
            continue
    return None


# --------------------------------------------------------------- analysis
def _collect(conn) -> dict:
    """Read State metadata once and classify every ``state_git_artifacts`` row."""
    _require_tables(conn, ("state_git_artifacts",))
    store_map = _load_store_map(conn)
    custody_by_project, custody_by_commit = _load_custody_rows(conn)
    ownership = _load_ownership(conn)
    watermark = _state_now()
    failures: list[dict] = []
    items: list[dict] = []
    rows = [dict(row) for row in conn.execute(
        "SELECT commit_sha, tree_sha, bundle_sha256, retained_ref, "
        "length(bundle_bytes) AS inline_len, created_at "
        "FROM state_git_artifacts ORDER BY created_at, commit_sha")]
    for row in rows:
        commit = row["commit_sha"]
        digest = row["bundle_sha256"]
        release = _safe_release(conn, digest)
        store_info = store_map.get(digest) if isinstance(digest, str) else None
        inline_legacy = int(row["inline_len"] or 0) > 0
        custody_rows = custody_by_commit.get(commit, [])
        present_custody = [c for c in custody_rows if c.get("state") == "present"]
        owning = list(ownership.get(commit, []))

        ref_shape = None
        ref_error = None
        embedded = None
        try:
            ref_shape, _legacy_path, embedded = artifacts.git_custody(row["retained_ref"])
        except StateConflict as exc:
            ref_shape = "malformed"
            ref_error = _bounded_error(exc)
        if ref_error is None and ref_shape == "unrecognized":
            ref_error = "unrecognized retained_ref shape"
        if ref_error is None and embedded is not None and embedded != digest:
            ref_error = "custody reference does not match bundle digest"
        if ref_error is None and (not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest)):
            ref_error = "artifact bundle_sha256 is malformed"
        if ref_error is None and (not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit)):
            ref_error = "artifact commit_sha is malformed"
        if ref_error is None and (not isinstance(row["tree_sha"], str)
                                  or not _COMMIT_RE.fullmatch(row["tree_sha"])):
            ref_error = "artifact tree_sha is malformed"

        metadata_failures: list[dict] = []
        if ref_error is None and present_custody:
            for crow in present_custody:
                expected_ref = None
                if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit):
                    expected_ref = custody.custody_ref(commit)
                if crow["tree_sha"] != row["tree_sha"]:
                    metadata_failures.append({
                        "commit_sha": commit, "project_id": crow["project_id"],
                        "kind": "custody_conflict",
                        "reason": "existing present custody row tree differs from artifact tree",
                    })
                if expected_ref is not None and crow["ref_name"] != expected_ref:
                    metadata_failures.append({
                        "commit_sha": commit, "project_id": crow["project_id"],
                        "kind": "custody_conflict",
                        "reason": "existing present custody row ref name is malformed",
                    })
                if not isinstance(crow["closure_sha256"], str) \
                        or not _DIGEST_RE.fullmatch(crow["closure_sha256"]):
                    metadata_failures.append({
                        "commit_sha": commit, "project_id": crow["project_id"],
                        "kind": "custody_conflict",
                        "reason": "existing present custody row closure digest is malformed",
                    })

        is_new_platform = (
            ref_shape == "platform_git_repo" and not inline_legacy and store_info is None)

        target_statuses = []
        for pid in owning:
            crow = custody_by_project.get((pid, commit))
            if crow is not None:
                if crow.get("state") == "present":
                    status = "already_migrated"
                elif crow.get("state") == "released":
                    status = "released_custody"
                else:
                    status = "failed"
            elif release is not None:
                status = "released"
            elif inline_legacy and store_info is None:
                status = "legacy_inline"
            elif store_info is not None:
                status = "present"
            elif is_new_platform:
                status = "missing_custody"
            else:
                status = "missing_store"
            target_statuses.append({"project_id": pid, "status": status})

        failure_reason = None
        failure_kind = None
        item_status = None
        if ref_error is not None:
            item_status = "failed"
            failure_reason = ref_error
            failure_kind = "reference"
            failures.append({"commit_sha": commit, "kind": failure_kind, "reason": failure_reason})
        if metadata_failures:
            failures.extend(metadata_failures)
        if metadata_failures:
            item_status = "failed"
            if failure_reason is None:
                failure_reason = metadata_failures[0]["reason"]
                failure_kind = metadata_failures[0]["kind"]
        if item_status is None:
            if present_custody:
                item_status = "already_migrated"
            elif release is not None:
                item_status = "released"
            elif is_new_platform:
                item_status = "failed"
                failure_reason = "platform custody artifact has no present custody row"
                failure_kind = "missing_custody"
                failures.append({"commit_sha": commit, "kind": failure_kind,
                                 "reason": failure_reason})
            elif inline_legacy and store_info is None:
                item_status = "failed"
                failure_reason = "legacy inline artifact has no stored bundle"
                failure_kind = "legacy_inline"
                failures.append({"commit_sha": commit, "kind": failure_kind,
                                 "reason": failure_reason})
            elif store_info is not None:
                item_status = "present" if owning else "unowned"
            else:
                item_status = "failed"
                failure_reason = "present artifact has no readable stored bundle"
                failure_kind = "missing_store"
                failures.append({"commit_sha": commit, "kind": failure_kind,
                                 "reason": failure_reason})
        items.append({
            "commit_sha": commit,
            "tree_sha": row["tree_sha"],
            "bundle_sha256": digest,
            "retained_ref": row["retained_ref"],
            "created_at": row["created_at"],
            "ref_shape": ref_shape,
            "inline_legacy": inline_legacy,
            "store_info": store_info,
            "release": release,
            "owning_projects": owning,
            "custody_rows": custody_rows,
            "present_custody_projects": sorted(c["project_id"] for c in present_custody),
            "is_new_platform": is_new_platform,
            "target_statuses": target_statuses,
            "status": item_status,
            "failure_reason": failure_reason,
            "failure_kind": failure_kind,
            "c1_release_overridden": bool(release is not None and present_custody),
        })
    return {
        "watermark": watermark,
        "items": items,
        "store_map": store_map,
        "custody_by_project": custody_by_project,
        "custody_by_commit": custody_by_commit,
        "ownership": ownership,
        "failures": failures,
    }


def _sample_even(values: list, count: int) -> list:
    """Deterministic, order-preserving even sample without replacement."""
    total = len(values)
    if count <= 0 or total == 0:
        return []
    if count >= total:
        return list(values)
    if count == 1:
        return [values[0]]
    indexes = []
    for index in range(count):
        raw = round(index * (total - 1) / (count - 1))
        if raw not in indexes:
            indexes.append(raw)
    return [values[index] for index in indexes]


# --------------------------------------------------------- quarantine repos
def _project_object_format(repo: Path) -> str | None:
    values = custody._config_values(repo, "extensions.objectformat")
    if not values:
        return None
    if len(values) != 1 or values[0] not in ("sha1", "sha256"):
        raise StateConflict("platform Git custody project repository object format is unsupported")
    return values[0]


def _create_quarantine_repo_compat(qrepo: Path, project_repo: Path, hooks: Path) -> None:
    """Create the quarantine repository, honouring the project's object format.

    The intake helper is used for the default SHA-1 format. A project repository
    configured with a non-default ``extensions.objectFormat`` gets an equivalent
    quarantine repository initialized with the same format, so Git never reads
    its read-only alternate with a mismatched hash algorithm.
    """
    fmt = _project_object_format(project_repo)
    if fmt in (None, "sha1"):
        intake._create_quarantine_repo(qrepo, project_repo, hooks)
        return
    try:
        init = closed_git.run(
            qrepo.parent, "init", "--bare", "--quiet", "--template=",
            "--object-format=" + fmt, str(qrepo),
            timeout=custody._GIT_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001
        raise StateConflict(
            f"platform Git custody quarantine repository init unavailable: "
            f"{type(exc).__name__}") from exc
    custody._checked(init, "quarantine repository init")
    os.chmod(qrepo, 0o700)
    if not os.path.lexists(hooks):
        os.mkdir(hooks, 0o700)
    custody._private_directory(hooks, label="quarantine hooks directory")
    if any(hooks.iterdir()):
        raise StateConflict("quarantine hooks directory is not empty")
    default_hooks = qrepo / "hooks"
    if default_hooks.is_dir() and not default_hooks.is_symlink():
        for entry in default_hooks.iterdir():
            if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".sample"):
                entry.unlink()
    custody._configure_repo(qrepo, hooks)
    info = qrepo / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    alternates = info / "alternates"
    content = (str(Path(os.path.abspath(str(project_repo))) / "objects") + "\n").encode("utf-8")
    alt_fd = os.open(
        alternates,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        intake._write_all(alt_fd, content)
        os.fsync(alt_fd)
    finally:
        os.close(alt_fd)
    intake._verify_quarantine_repo(qrepo, project_repo, hooks)


def _cleanup_quarantine(qdir: Path, lock_fd) -> list[str]:
    errors: list[str] = []
    try:
        intake._remove_quarantine_dir(qdir)
    except Exception as exc:  # noqa: BLE001 - post-commit cleanup never masks success
        errors.append(_cleanup_error("quarantine", exc))
    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass
    return errors


def _sweep_stale_migration_quarantine(root: Path) -> list[str]:
    """Remove dead ``mig-*`` quarantine directories; never touch live intakes."""
    qroot = intake.quarantine_root(root)
    if not os.path.isdir(qroot):
        return []
    removed: list[str] = []
    try:
        entries = sorted(os.scandir(qroot), key=lambda entry: entry.name)
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        if not name.startswith(MIGRATION_INTAKE_PREFIX):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        qdir = Path(entry.path)
        lock_path = qdir / intake.INTAKE_LOCK_FILENAME
        if os.path.lexists(lock_path):
            try:
                fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_CLOEXEC", 0))
            except FileNotFoundError:
                fd = None
            except OSError:
                continue
            if fd is not None:
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    try:
                        intake._remove_quarantine_dir(qdir)
                        removed.append(name)
                    except Exception:
                        pass
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        else:
            try:
                intake._remove_quarantine_dir(qdir)
                removed.append(name)
            except Exception:
                pass
    return removed


# ------------------------------------------------------------- rehearsal
def _rehearsal_env(home: Path) -> dict:
    """Closed Git environment for the throwaway rehearsal (no backend env/secrets)."""
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(home),
        "LC_ALL": "C",
        "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_PROTOCOL_FROM_USER": "0",
    }


def _rehearsal_git(root: Path, args: list[str], *, input_text=None) -> str:
    argv = [custody._GIT, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "gc.auto=0", "-c", "protocol.file.allow=always", *args]
    try:
        result = subprocess.run(
            argv, cwd=str(root), input=input_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=_rehearsal_env(root),
            timeout=custody._GIT_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"rehearsal Git operation unavailable: {type(exc).__name__}") from exc
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        tail = lines[-1][:300] if lines else f"exit {result.returncode}"
        raise StateConflict(f"rehearsal Git operation failed: {tail}")
    return result.stdout


def _write_bundle_copy(dest: Path, raw: bytes) -> None:
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(dest, flags, 0o600)
    try:
        intake._write_all(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)


def _parse_bundle_header_prefix(raw: bytes, scratch: Path) -> dict:
    """Parse a stored bundle's bounded header without writing the whole bundle."""
    limit = intake.HEADER_MAX_BYTES + intake.HEADER_LINE_MAX + 16
    path = scratch / ("header-" + secrets.token_hex(8) + ".bundle")
    _write_bundle_copy(path, raw[:min(len(raw), limit)])
    try:
        return intake.parse_bundle_header(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _closed_bundle_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess:
    """Run one bundle-only Git command in the closed backend environment."""
    argv = [custody._GIT, "--no-pager", "--no-replace-objects",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "core.pager=cat",
            "-c", "gc.auto=0",
            "-c", "maintenance.auto=false",
            "-c", "protocol.allow=never",
            *args]
    try:
        return subprocess.run(
            argv, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=closed_git.closed_env(),
            timeout=custody._GIT_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"migration Git operation unavailable: {type(exc).__name__}") from exc


def _unbundle_into_repo(repo: Path, bundle_copy: Path) -> None:
    """Unbundle all objects into ``repo`` without creating refs for any head."""
    result = _closed_bundle_git(
        Path(repo).parent, ["-C", str(repo), "bundle", "unbundle", str(bundle_copy)])
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        tail = lines[-1][:300] if lines else f"exit {result.returncode}"
        raise StateConflict(f"migration bundle unbundle failed: {tail}")


def _rehearsal_repo_init(root: Path, repo: Path) -> None:
    if repo.exists():
        return
    _rehearsal_git(root, ["init", "--bare", "--quiet", "--template=", str(repo)])


def _rehearse_bundle_import_into(root: Path, repo: Path, raw: bytes, commit: str,
                                 tree: str, present_custody_rows: list[dict],
                                 seen_oids: set[str] | None = None, *,
                                 bundle_name: str = intake.BUNDLE_COPY_NAME) -> dict:
    """Import one stored bundle into a throwaway bare repo and measure closure.

    The repository may accumulate earlier sampled versions of the same project
    so ``incremental_unique_bytes`` measures only closure objects not already
    seen in that project's throwaway repository (cross-version dedup).
    """
    started = time.monotonic()
    if not raw:
        raise StateConflict("stored bundle bytes are empty")
    if len(raw) > MAX_BUNDLE_BYTES:
        raise StateConflict("stored bundle bytes exceed MAX_BUNDLE_BYTES")
    if not isinstance(seen_oids, set):
        seen_oids = set()
    bundle_copy = root / bundle_name
    if os.path.lexists(bundle_copy):
        bundle_copy = root / (bundle_name + "-" + secrets.token_hex(8))
    _write_bundle_copy(bundle_copy, raw)
    header = intake.parse_bundle_header(bundle_copy)
    _validate_migration_bundle_header(header, commit_sha=commit)
    _rehearsal_repo_init(root, repo)
    _rehearsal_git(root, ["-C", str(repo), "bundle", "unbundle", str(bundle_copy)])
    try:
        actual = _rehearsal_git(
            root, ["-C", str(repo), "rev-parse", "--verify", "--quiet",
                   commit + "^{commit}"]).strip()
    except StateConflict as exc:
        raise StateConflict("candidate commit is not present as a commit object") from exc
    if actual != commit:
        raise StateConflict("candidate commit is not present as a commit object")
    try:
        actual_tree = _rehearsal_git(
            root, ["-C", str(repo), "rev-parse", "--verify", "--quiet",
                   commit + "^{tree}"]).strip()
    except StateConflict as exc:
        raise StateConflict("candidate tree is not present") from exc
    if actual_tree != tree:
        raise StateConflict("candidate commit tree does not match the verified tree")
    listing = _rehearsal_git(
        root, ["-C", str(repo), "rev-list", "--objects", "--missing=print",
               "--no-object-names", commit])
    oids: list[str] = []
    for line in listing.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("?"):
            raise StateConflict("rehearsal bundle closure has a missing object")
        if not _COMMIT_RE.fullmatch(line):
            raise StateConflict("rehearsal bundle closure listing is malformed")
        oids.append(line)
    if not oids:
        raise StateConflict("rehearsal bundle closure has no objects")
    batch = _rehearsal_git(
        root, ["-C", str(repo), "cat-file",
               "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
        input_text="\n".join(oids) + "\n")
    closure: dict[str, tuple[str, int]] = {}
    for line in batch.splitlines():
        fields = line.split(" ")
        if len(fields) != 3 or fields[0] not in oids or fields[1] not in (
                "commit", "tree", "blob") or not fields[2].isdigit():
            raise StateConflict("rehearsal bundle closure metadata is malformed")
        oid, kind, size = fields[0], fields[1], int(fields[2])
        if oid in closure:
            raise StateConflict("rehearsal bundle closure repeats an object id")
        closure[oid] = (kind, size)
    if len(closure) != len(set(oids)):
        raise StateConflict("rehearsal bundle closure metadata is incomplete")
    manifest = custody.CLOSURE_MANIFEST_PREFIX + b"".join(
        f"{oid} {closure[oid][0]} {closure[oid][1]}\n".encode("ascii")
        for oid in sorted(closure))
    closure_digest = hashlib.sha256(manifest).hexdigest()
    for crow in present_custody_rows:
        if crow.get("state") != "present":
            continue
        if crow.get("tree_sha") != tree:
            raise StateConflict(
                "existing present custody row tree differs from artifact tree")
        if crow.get("closure_sha256") != closure_digest:
            raise StateConflict(
                "existing present custody row closure digest differs from bundle closure")
    incremental = {oid: size for oid, (_kind, size) in closure.items()
                   if oid not in seen_oids}
    seen_oids.update(closure)
    wall = max(0.0, time.monotonic() - started)
    logical = sum(int(size) for _kind, size in closure.values())
    return {
        "closure_digest": closure_digest,
        "closure_object_count": len(closure),
        "closure_logical_bytes": logical,
        "closure_objects": {oid: int(size) for oid, (_kind, size) in closure.items()},
        "incremental_unique_bytes": sum(int(size) for size in incremental.values()),
        "incremental_unique_object_count": len(incremental),
        "raw_bundle_bytes": len(raw),
        "wall_seconds": round(wall, 6),
    }


def _rehearse_bundle_import(raw: bytes, commit: str, tree: str,
                            present_custody_rows: list[dict]) -> dict:
    """Import stored bundle bytes in a throwaway empty repo and measure closure."""
    with tempfile.TemporaryDirectory(prefix="state-custody-rehearsal-") as tmp:
        root = Path(tmp)
        return _rehearse_bundle_import_into(
            root, root / "rehearsal.git", raw, commit, tree, present_custody_rows,
            set(), bundle_name=intake.BUNDLE_COPY_NAME)


# --------------------------------------------------------------- inventory
def _partition_counts(items: list[dict]) -> dict:
    counts = {
        "total_artifacts": len(items),
        "present": 0,
        "released": 0,
        "already_migrated": 0,
        "unowned": 0,
        "failed": 0,
        "legacy_inline": 0,
    }
    for item in items:
        status = item["status"]
        if status in ("present", "released", "already_migrated", "unowned", "failed"):
            counts[status] += 1
        else:  # pragma: no cover - statuses are closed
            counts["failed"] += 1
        if item.get("inline_legacy"):
            counts["legacy_inline"] += 1
    return counts


def _ref_shape_counts(items: list[dict]) -> dict:
    shapes: dict = {}
    for item in items:
        shape = item.get("ref_shape") or "unknown"
        shapes[shape] = shapes.get(shape, 0) + 1
    return shapes


def _public_item(item: dict, *, include_custody: bool = True) -> dict:
    out = {
        "commit_sha": item["commit_sha"],
        "tree_sha": item["tree_sha"],
        "bundle_sha256": item["bundle_sha256"],
        "created_at": item["created_at"],
        "ref_shape": item["ref_shape"],
        "inline_legacy": item["inline_legacy"],
        "owning_projects": list(item["owning_projects"]),
        "target_statuses": list(item["target_statuses"]),
        "status": item["status"],
    }
    if include_custody:
        out["present_custody_projects"] = list(item["present_custody_projects"])
        out["c1_release_overridden"] = bool(item.get("c1_release_overridden"))
        out["store_present"] = item["store_info"] is not None
    if item.get("failure_reason"):
        out["reason"] = item["failure_reason"]
    return out


def inventory(db_path, *, sample=None, rehearsal_sample: int = 1, free_floor=None,
              root=None) -> dict:
    """Read-only M0 inventory/dry-run with digest verification and projection."""
    if sample is not None:
        if isinstance(sample, bool) or not isinstance(sample, int) or sample < 1:
            raise StateConflict("--sample must be a positive integer")
    if isinstance(rehearsal_sample, bool) or not isinstance(rehearsal_sample, int) \
            or rehearsal_sample < 0:
        raise StateConflict("--rehearsal-sample must be a non-negative integer")
    floor = DEFAULT_FREE_FLOOR_BYTES if free_floor is None else int(free_floor)
    if floor < 0:
        raise StateConflict("free-space floor must be non-negative")
    root_path = _root_path(root)
    conn = _connect(db_path, readonly=True)
    try:
        collected = _collect(conn)
        items = collected["items"]
        failures = list(collected["failures"])
        counts = _partition_counts(items)
        ref_shapes = _ref_shape_counts(items)
        source_bindings = _load_source_bindings(conn)
        per_project: dict = {}
        for item in items:
            for target in item["target_statuses"]:
                bucket = per_project.setdefault(
                    target["project_id"], {"present": 0, "already_migrated": 0,
                                           "released": 0, "other": 0})
                status = target["status"]
                if status in bucket:
                    bucket[status] += 1
                else:
                    bucket["other"] += 1
        unowned = [
            {"commit_sha": item["commit_sha"], "bundle_sha256": item["bundle_sha256"],
             "created_at": item["created_at"], "ref_shape": item["ref_shape"]}
            for item in items if item["status"] == "unowned"]

        # Verification candidates: unreleased old-store rows (including old rows
        # that already have a present custody row; old bytes stay until M5).
        store_candidates = [
            item for item in items
            if item["release"] is None and not item["is_new_platform"]
            and item["store_info"] is not None
            and item["status"] in ("present", "unowned", "already_migrated")
        ]
        if sample is not None:
            verified_items = store_candidates[:sample]
        else:
            verified_items = list(store_candidates)
        verified_ids = {id(item) for item in verified_items}
        rehearsal_rows = _sample_even(
            [item for item in verified_items if item["status"] == "present"],
            rehearsal_sample)
        if not rehearsal_rows and rehearsal_sample > 0:
            rehearsal_rows = _sample_even(
                [item for item in verified_items if item["store_info"] is not None],
                rehearsal_sample)
        rehearsal_ids = {id(item) for item in rehearsal_rows}

        verified_count = 0
        unverified_count = len(store_candidates) - len(verified_items)
        measured_rows: list[dict] = []
        sample_objects: dict = {}
        sample_summed_closure = 0
        sample_incremental_unique = 0
        sample_raw_total = 0
        sample_wall_total = 0.0
        rehearsal_counter = 0
        rehearsal_groups: dict = {}
        with tempfile.TemporaryDirectory(prefix="state-custody-rehearsal-") as rehearsal_tmp, \
                tempfile.TemporaryDirectory(prefix="state-custody-header-") as header_tmp:
            rehearsal_root = Path(rehearsal_tmp)
            header_scratch = Path(header_tmp)
            for item in items:
                commit = item["commit_sha"]
                digest = item["bundle_sha256"]
                if item["release"] is None and item["inline_legacy"] \
                        and item["status"] != "released":
                    try:
                        inline_row = conn.execute(
                            "SELECT bundle_bytes FROM state_git_artifacts WHERE commit_sha=?",
                            (commit,)).fetchone()
                        inline_raw = bytes(inline_row["bundle_bytes"]) if inline_row else b""
                        actual = hashlib.sha256(inline_raw).hexdigest()
                        if not inline_raw or actual != digest:
                            failures.append({
                                "commit_sha": commit, "kind": "inline_digest",
                                "reason": "legacy inline bundle_bytes do not match bundle_sha256",
                            })
                    except sqlite3.Error as exc:
                        failures.append({
                            "commit_sha": commit, "kind": "inline_digest",
                            "reason": f"legacy inline bundle_bytes unreadable: {type(exc).__name__}",
                        })
                if id(item) not in verified_ids:
                    continue
                try:
                    raw = artifacts.load_stored_bundle(conn, digest)
                    actual = hashlib.sha256(raw).hexdigest()
                    if actual != digest:
                        raise StateConflict(
                            f"stored bundle bytes hash {actual} does not match bundle_sha256 {digest}")
                    verified_count += 1
                except StateConflict as exc:
                    failures.append({
                        "commit_sha": commit, "kind": "verification",
                        "reason": _bounded_error(exc),
                    })
                    continue
                # Migration exportability preflight: every verified bundle's
                # header must satisfy the migration-only legacy snapshot rule
                # (one or many heads, no prerequisites, valid bounded v2 shape).
                try:
                    header = _parse_bundle_header_prefix(raw, header_scratch)
                    _validate_migration_bundle_header(header, commit_sha=commit)
                except Exception as exc:  # noqa: BLE001
                    failures.append({
                        "commit_sha": commit, "kind": "bundle_header",
                        "reason": _bounded_error(exc),
                    })
                    continue
                if id(item) in rehearsal_ids:
                    owning = item["owning_projects"]
                    group_key = owning[0] if owning else "__unowned__"
                    group = rehearsal_groups.get(group_key)
                    if group is None:
                        group = {
                            "repo": rehearsal_root / (
                                f"rehearsal-{len(rehearsal_groups)}.git"),
                            "seen": set(),
                        }
                        rehearsal_groups[group_key] = group
                    rehearsal_counter += 1
                    try:
                        measured = _rehearse_bundle_import_into(
                            rehearsal_root, group["repo"], raw, commit, item["tree_sha"],
                            [c for c in item["custody_rows"] if c.get("state") == "present"],
                            group["seen"],
                            bundle_name=f"bundle-{rehearsal_counter}.bundle")
                    except Exception as exc:  # noqa: BLE001
                        failures.append({
                            "commit_sha": commit, "kind": "rehearsal",
                            "reason": _bounded_error(exc),
                        })
                        continue
                    objects = measured.pop("closure_objects")
                    sample_objects.update(objects)
                    sample_summed_closure += measured["closure_logical_bytes"]
                    sample_incremental_unique += measured["incremental_unique_bytes"]
                    sample_raw_total += measured["raw_bundle_bytes"]
                    sample_wall_total += measured["wall_seconds"]
                    measured_rows.append({
                        "commit_sha": commit,
                        "project_id": None if group_key == "__unowned__" else group_key,
                        "raw_bundle_bytes": measured["raw_bundle_bytes"],
                        "closure_object_count": measured["closure_object_count"],
                        "closure_logical_bytes": measured["closure_logical_bytes"],
                        "incremental_unique_bytes": measured["incremental_unique_bytes"],
                        "incremental_unique_object_count": measured[
                            "incremental_unique_object_count"],
                        "closure_digest": measured["closure_digest"],
                        "wall_seconds": measured["wall_seconds"],
                    })

        present_export = [item for item in items if item["status"] == "present"]
        raw_total = sum(int(item["store_info"]["raw_size"]) for item in present_export)
        payload_total = sum(int(item["store_info"]["payload_bytes"]) for item in present_export)
        max_raw = max((int(item["store_info"]["raw_size"]) for item in present_export), default=0)
        probe = intake._free_space_probe_path(root_path)
        free_now = _free_bytes(probe)
        sample_unique = sum(int(size) for size in sample_objects.values())
        ratio = (sample_summed_closure / sample_raw_total) if sample_raw_total else None
        unique_ratio = (sample_unique / sample_raw_total) if sample_raw_total else None
        incremental_ratio = (
            sample_incremental_unique / sample_raw_total) if sample_raw_total else None
        wall_per_byte = (sample_wall_total / sample_raw_total) if sample_raw_total else None
        present_export_projects = sorted({
            pid for item in present_export for pid in item["owning_projects"]})
        bound_by_project: dict = {}
        for pid in present_export_projects:
            binding = source_bindings.get(pid)
            if binding is None:
                continue
            bound = _source_repo_object_bytes(binding)
            if bound is not None:
                bound_by_project[pid] = bound
        source_bound = sum(bound_by_project.values()) if bound_by_project else None
        projected_closure = int(raw_total * ratio) if ratio is not None else None
        linear_unique = (
            int(raw_total * incremental_ratio)
            if incremental_ratio is not None else None)
        projected_unique = None
        if linear_unique is not None:
            projected_unique = linear_unique
            if projected_closure is not None:
                projected_unique = min(projected_unique, projected_closure)
            if source_bound is not None:
                projected_unique = min(projected_unique, source_bound)
            projected_unique = max(0, projected_unique)
        projected_required = floor + 3 * max_raw
        projection = {
            "measured": {
                "sample_rows": measured_rows,
                "sample_row_count": len(measured_rows),
                "sample_raw_bundle_bytes": sample_raw_total,
                "sample_closure_logical_bytes": sample_summed_closure,
                "sample_unique_object_bytes": sample_unique,
                "sample_incremental_unique_bytes": sample_incremental_unique,
                "incremental_unique_bytes": sample_incremental_unique,
                "sample_duplicate_object_bytes": max(
                    0, sample_summed_closure - sample_unique),
                "sample_incremental_duplicate_bytes": max(
                    0, sample_summed_closure - sample_incremental_unique),
                "sample_incremental_unique_to_closure_ratio": (
                    round(sample_incremental_unique / sample_summed_closure, 6)
                    if sample_summed_closure else None),
                "sample_wall_seconds": round(sample_wall_total, 6),
                "sample_closure_to_bundle_ratio": round(ratio, 6) if ratio is not None else None,
                "source_repo_object_bytes_bound": source_bound,
                "free_bytes_at_inventory": free_now,
                "free_floor_bytes": floor,
                "rehearsal_method": (
                    "stored bytes imported sequentially per project into a throwaway "
                    "bare repository under the migration legacy-snapshot rule "
                    "(commit/tree/closure verified; incremental unique closure bytes "
                    "measured across versions; no custody root or project repo touched)"),
            },
            "from_db_metadata": {
                "present_export_rows": len(present_export),
                "raw_bundle_bytes_total": raw_total,
                "stored_payload_bytes_total": payload_total,
                "max_bundle_bytes": max_raw,
                "source_repo_bounds_by_project": bound_by_project,
            },
            "projected": {
                "basis": "scaled from the measured sequential per-project sample and "
                         "present-row metadata; unique bytes use measured incremental "
                         "unique bytes (dedup across versions) and are capped by the "
                         "projected closure bytes and any bound State source repository "
                         "object-store size; estimates only",
                "export_rows": len(present_export),
                "closure_logical_bytes": projected_closure,
                "unique_object_bytes": projected_unique,
                "dedup_applied": bool(
                    sample_incremental_unique < sample_summed_closure),
                "source_repo_object_bytes_bound": source_bound,
                "capped_by_source_repo_bound": bool(
                    source_bound is not None and linear_unique is not None
                    and linear_unique > source_bound),
                "wall_seconds": (
                    round(raw_total * wall_per_byte, 6) if wall_per_byte is not None else None),
                "quarantine_peak_bytes_at_max_bundle": 3 * max_raw,
                "required_free_for_largest_admission": projected_required,
                "free_margin_after_largest_admission": free_now - projected_required,
                "disk_floor_may_stop": bool(free_now < projected_required),
            },
        }
        failures.sort(key=lambda entry: 0 if entry.get("kind") in (
            "reference", "verification", "bundle_header", "missing_store", "legacy_inline",
            "inline_digest", "custody_conflict", "missing_custody") else 1)
        status = STATUS_OK if not failures else STATUS_FAILED
        priority = [
            {"commit_sha": entry.get("commit_sha"), "reason": entry.get("reason"),
             "kind": entry.get("kind"), **({"project_id": entry["project_id"]}
                                            if entry.get("project_id") else {})}
            for entry in failures
        ]
        output_items = [
            _public_item(item) for item in items if item["status"] != "released"]
        summary = {
            "mode": "inventory",
            "status": status,
            "database": str(db_path),
            "watermark": collected["watermark"],
            "flag_enabled": custody.enabled(),
            "priority_source": "validation_failures (the external 62-commit list is not fabricated)",
            "priority": priority,
            "failures": failures,
            "counts": counts,
            "ref_shapes": ref_shapes,
            "ownership": {
                "owned_commits": sum(1 for v in collected["ownership"].values() if v),
                "two_or_more_projects": sum(
                    1 for item in items if len(item["owning_projects"]) >= 2),
            },
            "per_project": per_project,
            "unowned": unowned,
            "verification": {
                "sampled": sample is not None,
                "sample_size_requested": sample,
                "candidates": len(store_candidates),
                "verified": verified_count,
                "unverified_sampled_out": unverified_count,
            },
            "projection": projection,
            "items": output_items,
            "finished_at": _state_now(),
        }
        return summary
    finally:
        conn.close()


# ----------------------------------------------------------- migration rows
def _write_migration_row(conn, project_id: str, commit: str, phase: str,
                         attempts: int, last_error: str | None) -> None:
    stamp = _state_now()
    error = None if last_error is None else _bounded_error(last_error)
    with _write_transaction(conn):
        existing = conn.execute(
            "SELECT attempts FROM state_git_custody_migration "
            "WHERE project_id=? AND commit_sha=?", (project_id, commit)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,"
                "attempts,last_error,updated_at) VALUES(?,?,?,?,?,?)",
                (project_id, commit, phase, int(attempts), error, stamp))
        else:
            conn.execute(
                "UPDATE state_git_custody_migration SET phase=?, attempts=?, last_error=?, "
                "updated_at=? WHERE project_id=? AND commit_sha=?",
                (phase, int(attempts), error, stamp, project_id, commit))


def _ensure_migration_done(conn, project_id: str, commit: str) -> None:
    existing = conn.execute(
        "SELECT phase, last_error, attempts FROM state_git_custody_migration "
        "WHERE project_id=? AND commit_sha=?", (project_id, commit)).fetchone()
    if existing is not None and existing["phase"] == PHASE_DONE \
            and existing["last_error"] is None:
        return
    attempts = int(existing["attempts"]) if existing is not None else 0
    _write_migration_row(conn, project_id, commit, PHASE_DONE, attempts, None)


# ------------------------------------------------------------ verification
def _verify_existing_custody_row(conn, project_id: str, commit: str, artifact: dict,
                                 root: Path, custody_row: dict) -> None:
    expected_ref = custody.custody_ref(commit)
    if custody_row.get("state") != "present":
        raise StateConflict(
            f"project custody row for commit {commit} is not present")
    if custody_row.get("tree_sha") != artifact["tree_sha"]:
        raise StateConflict(
            f"existing custody row tree conflicts with artifact tree for commit {commit}")
    if custody_row.get("ref_name") != expected_ref:
        raise StateConflict(
            f"existing custody row ref name is malformed for commit {commit}")
    closure_digest = _validate_digest(
        custody_row.get("closure_sha256"), "custody closure digest")
    mapping = conn.execute(
        "SELECT repo_key FROM state_git_projects WHERE project_id=?", (project_id,)).fetchone() \
        if _table_exists(conn, "state_git_projects") else None
    if mapping is None:
        raise StateConflict(
            f"platform custody project repository mapping is missing for commit {commit}")
    expected_key = custody.repo_key(project_id)
    if mapping["repo_key"] != expected_key:
        raise StateConflict(
            f"platform custody project repository mapping conflicts for commit {commit}")
    repo_path = custody.project_repo_path(project_id, root)
    if not os.path.lexists(repo_path):
        raise StateConflict(
            f"platform Git custody project repository is missing for commit {commit}")
    with custody.shared_repo_lock(repo_path):
        if not os.path.lexists(repo_path):
            raise StateConflict(
                f"platform Git custody project repository is missing for commit {commit}")
        custody._verify_project_repo(repo_path)
        current = custody.ref_value(repo_path, expected_ref)
        if current is None:
            raise StateConflict(
                f"platform Git custody ref {expected_ref} is missing for commit {commit}")
        if current != commit:
            raise StateConflict(
                f"platform Git custody ref {expected_ref} points to {current}, not {commit}")
        intake._verify_commit_tree(repo_path, commit, artifact["tree_sha"])
        intake._closure_missing(repo_path, commit)
        computed = custody.closure_digest(repo_path, commit)
        if computed != closure_digest:
            raise StateConflict(
                f"existing custody row closure digest for commit {commit} "
                "differs from the repository closure")


# --------------------------------------------------------------- export
def _commit_db_rows_locked(conn, project_id: str, commit: str, artifact: dict,
                           closure_digest: str, attempts: int, *,
                           repo_key: str, ref_name: str, ref_created: bool,
                           missing_objects: int, recovered: bool) -> dict:
    tree = artifact["tree_sha"]
    digest = artifact["bundle_sha256"]
    stamp = _state_now()
    with _write_transaction(conn):
        current_artifact = conn.execute(
            "SELECT commit_sha, tree_sha, bundle_sha256 FROM state_git_artifacts "
            "WHERE commit_sha=?", (commit,)).fetchone()
        if current_artifact is None:
            raise StateConflict(f"artifact row for commit {commit} disappeared during export")
        if (current_artifact["tree_sha"] != tree
                or current_artifact["bundle_sha256"] != digest):
            raise StateConflict(f"artifact row for commit {commit} changed during export")
        existing_custody = conn.execute(
            "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
            (project_id, commit)).fetchone()
        if existing_custody is not None:
            if existing_custody["state"] == "released":
                raise StateConflict(
                    f"project custody row for commit {commit} is released")
            if existing_custody["tree_sha"] != tree \
                    or existing_custody["closure_sha256"] != closure_digest:
                raise StateConflict(
                    f"existing custody row for commit {commit} conflicts with "
                    "the exported tree/closure")
        project = conn.execute(
            "SELECT repo_key FROM state_git_projects WHERE project_id=?",
            (project_id,)).fetchone()
        project_created = False
        if project is None:
            if existing_custody is not None:
                raise StateConflict(
                    f"platform custody project repository mapping is missing for commit {commit}")
            conn.execute(
                "INSERT INTO state_git_projects(project_id,repo_key,created_at) "
                "VALUES(?,?,?)", (project_id, repo_key, stamp))
            project_created = True
        elif project["repo_key"] != repo_key:
            raise StateConflict(
                f"platform custody project repository mapping conflicts for commit {commit}")
        custody_created = False
        if existing_custody is None:
            conn.execute(
                "INSERT INTO state_git_custody(project_id,commit_sha,tree_sha,"
                "bundle_sha256,closure_sha256,intake_kind,base_commit_sha,ref_name,"
                "state,created_at,released_at) "
                "VALUES(?,?,?,?,?,'migrated',NULL,?,'present',?,NULL)",
                (project_id, commit, tree, digest, closure_digest, ref_name, stamp))
            custody_created = True
        existing_mig = conn.execute(
            "SELECT attempts FROM state_git_custody_migration "
            "WHERE project_id=? AND commit_sha=?", (project_id, commit)).fetchone()
        final_attempts = max(attempts, int(existing_mig["attempts"])) \
            if existing_mig is not None else attempts
        if existing_mig is None:
            conn.execute(
                "INSERT INTO state_git_custody_migration(project_id,commit_sha,phase,"
                "attempts,last_error,updated_at) VALUES(?,?,'done',?,NULL,?)",
                (project_id, commit, final_attempts, stamp))
        else:
            conn.execute(
                "UPDATE state_git_custody_migration SET phase='done', attempts=?, "
                "last_error=NULL, updated_at=? WHERE project_id=? AND commit_sha=?",
                (final_attempts, stamp, project_id, commit))
    return {
        "project_id": project_id,
        "commit_sha": commit,
        "tree_sha": tree,
        "bundle_sha256": digest,
        "closure_sha256": closure_digest,
        "ref_name": ref_name,
        "custody_created": custody_created,
        "project_created": project_created,
        "ref_created": ref_created,
        "missing_objects_packed": int(missing_objects),
        "recovered": bool(recovered),
        "attempts": final_attempts,
    }


def _recover_existing_ref_target(conn, project_id: str, commit: str, artifact: dict,
                                 root: Path, attempts: int, repo_key: str,
                                 ref_name: str) -> dict:
    repo_path = custody.project_repo_path(project_id, root)
    with custody.exclusive_repo_lock(repo_path):
        verified_repo = custody.verified_project_repo(project_id, root)
        current = custody.ref_value(verified_repo, ref_name)
        if current is None:
            raise StateConflict(
                f"platform Git custody ref {ref_name} disappeared during recovery")
        if current != commit:
            raise StateConflict(
                f"platform Git custody ref {ref_name} points to {current}, not {commit}")
        intake._verify_commit_tree(verified_repo, commit, artifact["tree_sha"])
        intake._closure_missing(verified_repo, commit)
        closure_digest = custody.closure_digest(verified_repo, commit)
        return _commit_db_rows_locked(
            conn, project_id, commit, artifact, closure_digest, attempts,
            repo_key=repo_key, ref_name=ref_name, ref_created=False,
            missing_objects=0, recovered=True)


def _export_target(conn, project_id: str, artifact: dict, root: Path, floor: int,
                   migration_row: dict | None) -> dict:
    """Export one (project, commit) target; writes only on success."""
    commit = artifact["commit_sha"]
    tree = artifact["tree_sha"]
    digest = artifact["bundle_sha256"]
    ref_name = custody.custody_ref(commit)
    repo_key = custody.repo_key(project_id)

    existing_custody = conn.execute(
        "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
        (project_id, commit)).fetchone()
    if existing_custody is not None:
        existing_dict = dict(existing_custody)
        if existing_dict.get("state") == "released":
            return {"status": "skipped_released", "project_id": project_id,
                    "commit_sha": commit}
        _verify_existing_custody_row(conn, project_id, commit, artifact, root, existing_dict)
        _ensure_migration_done(conn, project_id, commit)
        return {"status": "already_migrated", "project_id": project_id,
                "commit_sha": commit, "ref_name": ref_name,
                "closure_sha256": existing_dict["closure_sha256"],
                "bundle_sha256": existing_dict["bundle_sha256"]}

    release = _safe_release(conn, digest)
    if release is not None:
        return {"status": "skipped_released", "project_id": project_id,
                "commit_sha": commit}

    attempts = int(migration_row["attempts"]) if migration_row is not None else 0
    # Load and verify the stored bundle bytes ONCE before any write.
    try:
        raw = artifacts.load_stored_bundle(conn, digest)
        actual = hashlib.sha256(raw).hexdigest()
        if actual != digest:
            raise StateConflict(
                f"stored bundle bytes hash {actual} does not match bundle_sha256 {digest}")
        if not raw or len(raw) > MAX_BUNDLE_BYTES:
            raise StateConflict("stored bundle bytes are missing or exceed MAX_BUNDLE_BYTES")
    except Exception as exc:  # noqa: BLE001
        attempts += 1
        _write_migration_row(conn, project_id, commit, PHASE_FAILED, attempts,
                             _bounded_error(exc))
        raise

    probe = intake._free_space_probe_path(root)
    try:
        _require_free_space(probe, 3 * len(raw), floor)
    except Exception as exc:  # noqa: BLE001
        if _is_disk_floor_error(exc):
            attempts += 1
            _write_migration_row(
                conn, project_id, commit, PHASE_PENDING, attempts,
                "stopped_disk_floor: " + _bounded_error(exc))
            raise DiskFloorStop(_bounded_error(exc)) from exc
        raise

    attempts += 1
    _write_migration_row(conn, project_id, commit, PHASE_PENDING, attempts, None)

    qdir = None
    lock_fd = None
    outcome = None
    error: BaseException | None = None
    cleanup_errors: list[str] = []
    committed = False
    try:
        try:
            project_repo = custody.init_project_repo(project_id, root)
            # Crash recovery: a protected ref may already exist from a run that
            # created it before its DB transaction committed.
            existing_ref = custody.ref_value(project_repo, ref_name)
            if existing_ref is not None:
                if existing_ref != commit:
                    raise StateConflict(
                        f"platform Git custody ref {ref_name} points to "
                        f"{existing_ref}, not {commit}")
                outcome = _recover_existing_ref_target(
                    conn, project_id, commit, artifact, root, attempts, repo_key, ref_name)
                committed = True
            else:
                intake_id = MIGRATION_INTAKE_PREFIX + secrets.token_hex(12)
                _base, qdir, lock_fd = intake._create_quarantine_dir(intake_id, root)
                bundle_copy = qdir / intake.BUNDLE_COPY_NAME
                _write_bundle_copy(bundle_copy, raw)
                header = intake.parse_bundle_header(bundle_copy)
                _validate_migration_bundle_header(header, commit_sha=commit)
                qrepo = qdir / intake.QUARANTINE_REPO_DIRNAME
                hooks = qdir / intake.QUARANTINE_HOOKS_DIRNAME
                _create_quarantine_repo_compat(qrepo, project_repo, hooks)
                # Migration-only legacy snapshot rule: unbundle into quarantine
                # (no refs for the other heads), then verify the candidate
                # commit exists, its tree matches and its closure is complete.
                _unbundle_into_repo(qrepo, bundle_copy)
                intake._verify_quarantine_repo(qrepo, project_repo, hooks)
                intake._verify_commit_tree(qrepo, commit, tree)
                intake._closure_missing(qrepo, commit)
                closure = custody.closure_objects(qrepo, commit)
                closure_digest = custody.closure_digest(qrepo, commit)
                with custody.exclusive_repo_lock(project_repo):
                    verified_repo = custody.verified_project_repo(project_id, root)
                    current_ref = custody.ref_value(verified_repo, ref_name)
                    if current_ref is not None and current_ref != commit:
                        raise StateConflict(
                            f"platform Git custody ref {ref_name} points to "
                            f"{current_ref}, not {commit}")
                    if current_ref == commit:
                        # Ref appeared between the pre-check and the lock: recover.
                        intake._verify_commit_tree(verified_repo, commit, tree)
                        intake._closure_missing(verified_repo, commit)
                        computed = custody.closure_digest(verified_repo, commit)
                        if computed != closure_digest:
                            raise StateConflict(
                                f"existing custody ref closure digest differs for {commit}")
                        outcome = _commit_db_rows_locked(
                            conn, project_id, commit, artifact, closure_digest, attempts,
                            repo_key=repo_key, ref_name=ref_name, ref_created=False,
                            missing_objects=0, recovered=True)
                        committed = True
                    else:
                        missing_oids = intake._missing_project_objects(
                            verified_repo, sorted(closure))
                        if missing_oids:
                            _require_free_space(verified_repo, 0, floor)
                            intake._pack_missing_objects(
                                qrepo, verified_repo, missing_oids, free_floor=floor)
                        intake._verify_commit_tree(verified_repo, commit, tree)
                        intake._closure_missing(verified_repo, commit)
                        project_digest = custody.closure_digest(verified_repo, commit)
                        if project_digest != closure_digest:
                            raise StateConflict(
                                "promoted project closure digest differs from the "
                                "verified quarantine closure")
                        created_ref = custody.ensure_ref(verified_repo, ref_name, commit)
                        outcome = _commit_db_rows_locked(
                            conn, project_id, commit, artifact, closure_digest, attempts,
                            repo_key=repo_key, ref_name=ref_name, ref_created=created_ref,
                            missing_objects=len(missing_oids), recovered=False)
                        committed = True
        except BaseException as exc:  # noqa: BLE001
            error = exc
    finally:
        if qdir is not None or lock_fd is not None:
            cleanup_errors = _cleanup_quarantine(qdir, lock_fd)

    if error is not None:
        if committed:
            # Post-commit cleanup problems never fail an already-committed export.
            raise error
        if _is_disk_floor_error(error):
            if not isinstance(error, DiskFloorStop):
                error = DiskFloorStop(_bounded_error(error))
            _write_migration_row(
                conn, project_id, commit, PHASE_PENDING, attempts,
                "stopped_disk_floor: " + _bounded_error(error))
        else:
            _write_migration_row(
                conn, project_id, commit, PHASE_FAILED, attempts, _bounded_error(error))
        raise error
    if outcome is None:  # pragma: no cover - defensive
        raise StateConflict("migration export produced no result")
    outcome["status"] = "recovered" if outcome.get("recovered") else "exported"
    outcome["cleanup_pending"] = bool(cleanup_errors)
    if cleanup_errors:
        outcome["cleanup_errors"] = cleanup_errors
    return outcome


def export(db_path, *, apply: bool = False, project=None, limit=None, free_floor=None,
           root=None, catch_up: bool = False, log=None) -> dict:
    """Resumable M2/M4 export; without ``apply=True`` it is a read-only dry run."""
    if not apply:
        summary = inventory(db_path, free_floor=free_floor, root=root)
        summary["mode"] = "export_dry_run"
        summary["catch_up"] = bool(catch_up)
        return summary
    if not custody.enabled():
        raise StateConflict(
            f"platform Git custody is disabled ({custody.FEATURE_ENV} unset or disabled); "
            "export requires the flag explicitly enabled and --apply")
    if project is not None:
        if not isinstance(project, str) or not project:
            raise StateConflict("--project must be a non-empty State project id")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise StateConflict("--limit must be a non-negative integer")
    if free_floor is None:
        free_floor = DEFAULT_FREE_FLOOR_BYTES
    if isinstance(free_floor, bool) or not isinstance(free_floor, int) or free_floor < 0:
        raise StateConflict("free-space floor must be a non-negative integer")
    floor = int(free_floor)
    root_path = _root_path(root)
    conn = _connect(db_path, readonly=False)
    report = log or (lambda *_args, **_kwargs: None)
    summary: dict = {
        "mode": "export",
        "status": STATUS_OK,
        "database": str(db_path),
        "apply": True,
        "catch_up": bool(catch_up),
        "flag_enabled": custody.enabled(),
        "watermark": _state_now(),
        "free_floor_bytes": floor,
        "project_filter": project,
        "limit": limit,
        "exported": 0,
        "recovered": 0,
        "already_migrated": 0,
        "skipped_released": 0,
        "failures": [],
        "stopped": None,
        "limit_reached": False,
        "cleanup_pending": False,
        "stale_quarantine_removed": [],
        "targets": [],
        "per_project": {},
    }
    try:
        _require_tables(conn, ("state_git_artifacts", "state_git_custody",
                               "state_git_projects", "state_git_custody_migration"))
        summary["stale_quarantine_removed"] = _sweep_stale_migration_quarantine(root_path)
        collected = _collect(conn)
        items = collected["items"]
        migration_rows = _load_migration_rows(conn)
        # Metadata/inline validation failures are recorded per target and do not
        # stop the remaining targets from being exported (overall pass fails).
        preflight_failures = list(collected["failures"])
        for item in items:
            if item["release"] is not None or not item["inline_legacy"]:
                continue
            try:
                inline_row = conn.execute(
                    "SELECT bundle_bytes FROM state_git_artifacts WHERE commit_sha=?",
                    (item["commit_sha"],)).fetchone()
                inline_raw = bytes(inline_row["bundle_bytes"]) if inline_row else b""
                actual = hashlib.sha256(inline_raw).hexdigest()
                if not inline_raw or actual != item["bundle_sha256"]:
                    preflight_failures.append({
                        "commit_sha": item["commit_sha"], "kind": "inline_digest",
                        "reason": "legacy inline bundle_bytes do not match bundle_sha256",
                    })
            except sqlite3.Error as exc:
                preflight_failures.append({
                    "commit_sha": item["commit_sha"], "kind": "inline_digest",
                    "reason": f"legacy inline bundle_bytes unreadable: {type(exc).__name__}",
                })
        summary["failures"] = preflight_failures
        if preflight_failures:
            summary["status"] = STATUS_FAILED
        preflight_reason_by_commit: dict = {}
        for entry in preflight_failures:
            commit_value = entry.get("commit_sha")
            if isinstance(commit_value, str) and commit_value not in preflight_reason_by_commit:
                preflight_reason_by_commit[commit_value] = (
                    entry.get("reason") or entry.get("kind") or "preflight validation failed")

        # Build work items grouped by project; each project oldest -> newest.
        work_by_project: dict = {}

        def artifact_entry(item: dict) -> dict:
            return {
                "commit_sha": item["commit_sha"],
                "tree_sha": item["tree_sha"],
                "bundle_sha256": item["bundle_sha256"],
                "retained_ref": item["retained_ref"],
                "created_at": item["created_at"],
            }

        def add_work(pid: str, item: dict, action: str, reason: str | None = None) -> None:
            entry = {
                "project_id": pid,
                "artifact": artifact_entry(item),
                "created_at": item["created_at"],
                "commit_sha": item["commit_sha"],
                "action": action,
            }
            if reason is not None:
                entry["reason"] = reason
            work_by_project.setdefault(pid, []).append(entry)

        for item in items:
            commit = item["commit_sha"]
            if item["status"] == "released":
                for target in item["target_statuses"]:
                    if target["status"] == "released":
                        summary["skipped_released"] += 1
                continue
            if item["status"] == "unowned":
                continue
            projects = set(item["owning_projects"]) | set(item["present_custody_projects"])
            if item["status"] == "failed":
                reason = (preflight_reason_by_commit.get(commit)
                          or item["failure_reason"] or "preflight validation failed")
                for pid in sorted(projects):
                    crow = collected["custody_by_project"].get((pid, commit))
                    if crow is not None and crow.get("state") == "released":
                        summary["skipped_released"] += 1
                        continue
                    add_work(pid, item, "preflight_failed", reason)
                continue
            if commit in preflight_reason_by_commit:
                reason = preflight_reason_by_commit[commit]
                for pid in sorted(projects):
                    crow = collected["custody_by_project"].get((pid, commit))
                    if crow is not None and crow.get("state") == "released":
                        summary["skipped_released"] += 1
                        continue
                    add_work(pid, item, "preflight_failed", reason)
                continue
            if item["is_new_platform"] or item["release"] is not None:
                if item["release"] is not None and not item["present_custody_projects"]:
                    for target in item["target_statuses"]:
                        if target["status"] == "released":
                            summary["skipped_released"] += 1
                    continue
            for pid in sorted(projects):
                crow = collected["custody_by_project"].get((pid, commit))
                if crow is not None and crow.get("state") == "present":
                    action = "verify_existing"
                elif crow is not None and crow.get("state") == "released":
                    summary["skipped_released"] += 1
                    continue
                elif item["release"] is not None:
                    summary["skipped_released"] += 1
                    continue
                else:
                    action = "export"
                add_work(pid, item, action)
        summary["counts_before"] = _partition_counts(items)
        if project is not None and project not in work_by_project:
            # Nothing for the requested project; still report an ok empty pass
            # unless preflight failures were already recorded.
            work_by_project = {}
        elif project is not None:
            work_by_project = {project: work_by_project[project]}

        def bucket(pid):
            return summary["per_project"].setdefault(pid, {
                "present": 0, "exported": 0, "recovered": 0,
                "already_migrated": 0, "skipped_released": 0, "failed": 0})

        for pid, entries in work_by_project.items():
            entries.sort(key=lambda entry: (entry["created_at"] or "", entry["commit_sha"]))
            bucket(pid)
        stop_pass = False
        for pid in sorted(work_by_project):
            entries = work_by_project[pid]
            for entry in entries:
                commit = entry["commit_sha"]
                action = entry["action"]
                if action == "export" and limit is not None \
                        and (summary["exported"] + summary["recovered"]) >= limit:
                    summary["limit_reached"] = True
                    stop_pass = True
                    break
                if action == "preflight_failed":
                    reason = entry.get("reason") or "preflight validation failed"
                    summary["status"] = STATUS_FAILED
                    summary["targets"].append({
                        "project_id": pid, "commit_sha": commit,
                        "status": "failed", "reason": reason})
                    bucket(pid)["failed"] += 1
                    if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit):
                        attempts = int(
                            (migration_rows.get((pid, commit)) or {}).get("attempts", 0)) + 1
                        try:
                            _write_migration_row(
                                conn, pid, commit, PHASE_FAILED, attempts, reason)
                            migration_rows[(pid, commit)] = {
                                "attempts": attempts, "phase": PHASE_FAILED,
                                "last_error": _bounded_error(reason)}
                        except sqlite3.Error:
                            pass
                    report(f"migration failed: {pid} {commit}")
                    continue
                try:
                    target = _export_target(
                        conn, pid, entry["artifact"], root_path, floor,
                        migration_rows.get((pid, commit)))
                except DiskFloorStop as exc:
                    summary["status"] = STATUS_STOPPED_DISK_FLOOR
                    summary["stopped"] = {
                        "project_id": pid, "commit_sha": commit,
                        "reason": _bounded_error(exc)}
                    summary["targets"].append({
                        "project_id": pid, "commit_sha": commit,
                        "status": "stopped_disk_floor", "reason": _bounded_error(exc)})
                    stop_pass = True
                    break
                except Exception as exc:  # noqa: BLE001
                    reason = _bounded_error(exc)
                    summary["failures"].append({
                        "project_id": pid, "commit_sha": commit, "reason": reason})
                    summary["targets"].append({
                        "project_id": pid, "commit_sha": commit,
                        "status": "failed", "reason": reason})
                    summary["status"] = STATUS_FAILED
                    bucket(pid)["failed"] += 1
                    report(f"migration failed: {pid} {commit}")
                    # Per-target isolation: continue with the remaining targets.
                    continue
                status = target.get("status")
                summary["targets"].append(target)
                if status == "already_migrated":
                    summary["already_migrated"] += 1
                    bucket(pid)["already_migrated"] += 1
                elif status == "skipped_released":
                    summary["skipped_released"] += 1
                    bucket(pid)["skipped_released"] += 1
                elif status == "recovered":
                    summary["exported"] += 1
                    summary["recovered"] += 1
                    bucket(pid)["present"] += 1
                    bucket(pid)["exported"] += 1
                    bucket(pid)["recovered"] += 1
                    if target.get("cleanup_pending"):
                        summary["cleanup_pending"] = True
                elif status == "exported":
                    summary["exported"] += 1
                    bucket(pid)["present"] += 1
                    bucket(pid)["exported"] += 1
                    if target.get("cleanup_pending"):
                        summary["cleanup_pending"] = True
                report(f"migration {status}: {pid} {commit}")
                if summary["limit_reached"]:
                    stop_pass = True
                    break
            if stop_pass:
                break
        summary["finished_at"] = _state_now()
        summary["counts_after"] = {
            "custody_rows": conn.execute(
                "SELECT count(*) FROM state_git_custody").fetchone()[0],
            "present_custody_rows": conn.execute(
                "SELECT count(*) FROM state_git_custody WHERE state='present'").fetchone()[0],
            "migration_done_rows": conn.execute(
                "SELECT count(*) FROM state_git_custody_migration WHERE phase='done'"
            ).fetchone()[0],
        }
        return summary
    finally:
        conn.close()


# ------------------------------------------------------------------ verify
def verify(db_path, *, root=None, free_floor=None) -> dict:
    """Read-only verification of every present row in both stores."""
    from core import state_git_custody_reads as reads
    root_path = _root_path(root)
    conn = _connect(db_path, readonly=True)
    failures: list[dict] = []
    try:
        collected = _collect(conn)
        items = collected["items"]
        failures.extend(collected["failures"])
        counts = {
            "total_artifacts": len(items),
            "present_artifacts": sum(1 for item in items if item["release"] is None),
            "released": sum(1 for item in items if item["status"] == "released"),
            "old_verified": 0,
            "platform_verified": 0,
            "present_custody_rows": 0,
            "unowned": 0,
            "c1_release_overridden": 0,
            "old_retired": 0,
        }
        unowned = []
        # 1. Old artifact store bytes/digest for unreleased present old rows.
        for item in items:
            commit = item["commit_sha"]
            digest = item["bundle_sha256"]
            if item["release"] is not None:
                if item["present_custody_projects"]:
                    counts["c1_release_overridden"] += 1
                continue
            if item["is_new_platform"]:
                # New platform row: its bytes live in the platform repository,
                # verified by the custody-row pass below.
                pass
            elif item["store_info"] is not None:
                try:
                    raw = artifacts.load_stored_bundle(conn, digest)
                    actual = hashlib.sha256(raw).hexdigest()
                    if actual != digest:
                        raise StateConflict(
                            f"stored bundle bytes hash {actual} does not match "
                            f"bundle_sha256 {digest}")
                    counts["old_verified"] += 1
                except StateConflict as exc:
                    failures.append({
                        "commit_sha": commit, "kind": "old_store",
                        "reason": _bounded_error(exc)})
            elif item["inline_legacy"]:
                try:
                    row = conn.execute(
                        "SELECT bundle_bytes FROM state_git_artifacts WHERE commit_sha=?",
                        (commit,)).fetchone()
                    raw = bytes(row["bundle_bytes"]) if row else b""
                    actual = hashlib.sha256(raw).hexdigest()
                    if not raw or actual != digest:
                        raise StateConflict(
                            "legacy inline bundle_bytes do not match bundle_sha256")
                    # An inline row without a stored bundle is still reported as
                    # an old-store shape failure below.
                    if item["status"] != "failed":
                        failures.append({
                            "commit_sha": commit, "kind": "legacy_inline",
                            "reason": "legacy inline artifact has no stored bundle"})
                except StateConflict as exc:
                    failures.append({
                        "commit_sha": commit, "kind": "legacy_inline",
                        "reason": _bounded_error(exc)})
            elif item["present_custody_projects"] \
                    and artifacts.bundle_retirement(conn, digest) is not None:
                # M5 dropped the old copy on purpose; the custody passes below
                # verify the one that remains.
                counts["old_retired"] += 1
            else:
                if item["status"] != "failed":
                    failures.append({
                        "commit_sha": commit, "kind": "missing_store",
                        "reason": "present artifact has no readable stored bundle"})
            # Ownership coverage: every owned present artifact must have a
            # present per-project custody row.
            owning = item["owning_projects"]
            if not owning:
                counts["unowned"] += 1
                unowned.append({
                    "commit_sha": commit, "bundle_sha256": digest,
                    "created_at": item["created_at"], "ref_shape": item["ref_shape"]})
                continue
            for pid in owning:
                crow = collected["custody_by_project"].get((pid, commit))
                if crow is None:
                    failures.append({
                        "commit_sha": commit, "project_id": pid, "kind": "missing_custody",
                        "reason": "owned present artifact has no platform custody row"})
                elif crow.get("state") != "present":
                    failures.append({
                        "commit_sha": commit, "project_id": pid, "kind": "custody_state",
                        "reason": f"owned present artifact custody row state is "
                                  f"{crow.get('state')}"})
        # 2. Every present platform custody row: materialize through the reader
        # into a fresh empty destination and compare the closure digest.
        present_rows = []
        if _table_exists(conn, "state_git_custody"):
            present_rows = [dict(row) for row in conn.execute(
                "SELECT project_id, commit_sha, tree_sha, bundle_sha256, closure_sha256, "
                "intake_kind, base_commit_sha, ref_name, state, created_at, released_at "
                "FROM state_git_custody WHERE state='present' "
                "ORDER BY project_id, created_at, commit_sha")]
        counts["present_custody_rows"] = len(present_rows)
        artifact_by_commit = {item["commit_sha"]: item for item in items}
        for row in present_rows:
            pid = row["project_id"]
            commit = row["commit_sha"]
            try:
                _validate_commit(commit, "custody commit")
                _validate_digest(row["closure_sha256"], "custody closure digest")
                if row["ref_name"] != custody.custody_ref(commit):
                    raise StateConflict("custody row ref name is malformed")
                artifact = artifact_by_commit.get(commit)
                if artifact is not None and artifact["tree_sha"] != row["tree_sha"]:
                    raise StateConflict("custody row tree differs from artifact tree")
                if not _table_exists(conn, "state_git_projects"):
                    raise StateConflict("project custody repository mapping is missing")
                mapping = conn.execute(
                    "SELECT repo_key FROM state_git_projects WHERE project_id=?",
                    (pid,)).fetchone()
                if mapping is None:
                    raise StateConflict("project custody repository mapping is missing")
                expected_key = custody.repo_key(pid)
                if mapping["repo_key"] != expected_key:
                    raise StateConflict("project custody repository mapping conflicts")
                repo_path = custody.project_repo_path(pid, root_path)
                with tempfile.TemporaryDirectory(prefix="state-custody-verify-") as tmp:
                    dest = Path(tmp) / "destination.git"
                    init = custody._closed(
                        Path(tmp), "init", "--bare", "--quiet", "--template=", str(dest))
                    custody._checked(init, "verification destination init")
                    plan = {"kind": "platform", "row": row, "platform_repo": repo_path}
                    result = reads.materialize_platform_plan(None, pid, plan, str(dest))
                    if result.get("commit_sha") != commit \
                            or result.get("tree_sha") != row["tree_sha"]:
                        raise StateConflict(
                            "materialized commit/tree differs from the custody row")
                    dest_digest = custody.closure_digest(dest, commit)
                    if dest_digest != row["closure_sha256"]:
                        raise StateConflict(
                            "materialized closure digest differs from the custody row")
                counts["platform_verified"] += 1
            except Exception as exc:  # noqa: BLE001
                failures.append({
                    "project_id": pid, "commit_sha": commit,
                    "kind": "platform_custody", "reason": _bounded_error(exc)})
        healthy = not failures
        return {
            "mode": "verify",
            "status": STATUS_OK if healthy else STATUS_FAILED,
            "healthy": healthy,
            "database": str(db_path),
            "watermark": collected["watermark"],
            "flag_enabled": custody.enabled(),
            "failures": failures,
            "counts": counts,
            "unowned": unowned,
            "finished_at": _state_now(),
        }
    finally:
        conn.close()
