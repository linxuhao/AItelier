"""Backup pair, restore verification and maintenance pause gate for platform Git custody.

Design authority: design/state_platform_git_custody.md sections 5.2, 7 and 8.9.

The backup unit is a PAIR: a consistent snapshot of the State SQLite database
plus one snapshot of every per-project platform Git repository under the private
custody root.  The backup tool and functions in this module implement that
pair in the fixed order the design requires:

1. acquire the durable maintenance/backup gate (the single-row private table
   ``state_git_custody_maintenance_gate``).  While active, the gate pauses old
   store release (``core.state_git_artifacts.release_plan``/``release_bundles``)
   and every GC/repack maintenance step (``require_gc_maintenance_allowed``);
   it deliberately does NOT block custody intake or materialization, so the
   backend keeps running and deliveries may continue during a backup;
2. take a WAL-safe State database snapshot with ``sqlite3.Connection.backup``
   (never a raw copy of a live database, which would lose committed WAL pages);
3. snapshot each per-project platform repository with ``git bundle create
   --all`` into the backup set and record its refs, sha256 and timestamps;
4. release the gate and write the manifest naming the DB snapshot time, every
   repository snapshot time, its refs and digests.

Because release/GC are paused and an intake commits a present custody row only
after its Git objects and ref are durable, taking the DB snapshot first and the
repository snapshots second guarantees every present row in the DB snapshot has
its ref and closure in the repository snapshot.  Deliveries that happen during
the repository copy may add extra refs/objects; they are harmless on restore.

Restore verification opens the restored State database and, for every present
custody row, checks that its project repository and custody ref exist, the
commit/tree match, the reachable closure is complete (missing check plus a full
``git fsck --strict --no-reflogs`` on the restored repository) and the closure
digest matches the recorded ``closure_sha256``.  A missing or corrupt ref, or a
DB backup whose manifest lacks the matching repository snapshot, refuses that
commit by name and never falls back to another store or source repository.

Restoring a backup pair fixes the database and repositories in the backup set;
the restored database has any active backup gate row cleared so release/GC are
not stuck paused.  Replacing a live State database file IN PLACE requires a
backend restart because ``core.state_schema_setup`` caches schema setup per
file identity (realpath, st_dev, st_ino); restoring to a fresh path and pointing
the backend at it, or restarting after replacing the file, is required.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from core import closed_git, state_git_custody as custody
from core.state_graph import StateConflict, now

__all__ = [
    "MAINTENANCE_GATE_TABLE",
    "BACKUP_FORMAT", "MANIFEST_FILENAME", "DATABASE_FILENAME", "REPOS_DIRNAME",
    "RESTORE_RESTART_NOTE",
    "maintenance_gate", "set_maintenance_gate", "clear_maintenance_gate",
    "release_gc_pause", "require_gc_maintenance_allowed",
    "backup_state_database", "snapshot_repository", "list_custody_repositories",
    "create_backup_pair", "load_manifest", "restore_backup_pair",
    "verify_restored_pair",
]

MAINTENANCE_GATE_TABLE = "state_git_custody_maintenance_gate"
BACKUP_FORMAT = "aitelier-platform-custody-backup-v1"
MANIFEST_FILENAME = "manifest.json"
DATABASE_FILENAME = "state.sqlite"
REPOS_DIRNAME = "repos"
DEFAULT_ACTOR = "platform-custody-backup"
DEFAULT_REASON = "maintenance/backup gate"
_TEXT_LIMIT = 200
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_REPO_KEY_RE = re.compile(r"p-[0-9a-f]{64}\Z")
_SAFE_REL = re.compile(r"[A-Za-z0-9._/-]+\Z")

RESTORE_RESTART_NOTE = (
    "Replacing a State SQLite database file in place requires a backend restart: "
    "core.state_schema_setup caches schema setup per file identity (realpath, "
    "st_dev, st_ino), so an in-place overwrite or sqlite3 .restore into the live "
    "path is not re-initialized until the backend restarts. Restore to a fresh "
    "path and point the backend at it, or replace the file and restart.")


# --------------------------------------------------------------- validation
def _bounded_text(value, label: str) -> str:
    if not isinstance(value, str):
        raise StateConflict(f"{label} must be a non-empty string of at most "
                            f"{_TEXT_LIMIT} characters")
    text = value.strip()
    if not text:
        raise StateConflict(f"{label} must not be empty")
    if len(text) > _TEXT_LIMIT:
        raise StateConflict(f"{label} must be at most {_TEXT_LIMIT} characters")
    return text


def _timestamp(value) -> str:
    if value is None:
        return now()
    if not isinstance(value, str) or not value.strip():
        raise StateConflict("maintenance gate timestamp must be a non-empty string")
    return value


def _require_sha256(value, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 64 lowercase hexadecimal characters")
    return value


def _require_commit(value, label: str) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 40 lowercase hexadecimal characters")
    return value


def _safe_relative(rel, label: str) -> str:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise StateConflict(f"{label} must be a relative POSIX path")
    if not _SAFE_REL.fullmatch(rel) or ".." in rel.split("/"):
        raise StateConflict(f"{label} must be a safe relative POSIX path")
    return rel


def _safe_join(base: Path, rel: str, label: str) -> Path:
    rel = _safe_relative(rel, label)
    target = base / rel
    resolved_base = Path(os.path.realpath(base))
    resolved_target = Path(os.path.realpath(target))
    if resolved_target != resolved_base and resolved_base not in resolved_target.parents:
        raise StateConflict(f"{label} escapes the backup directory")
    return target


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _fsync_path(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise StateConflict(
            f"backup durability target is unavailable: {type(exc).__name__}") from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        raise StateConflict(
            f"backup durability sync failed: {type(exc).__name__}") from exc
    finally:
        os.close(fd)


def _copy_file_atomic(source: Path, target: Path, *, overwrite: bool) -> tuple[str, int]:
    """Copy a STATIC backup file atomically with chunked reads and fsync.

    This is only used for restoring files that are already immutable backup
    snapshots; it is never used to copy a live SQLite database.  The live
    database snapshot path is ``backup_state_database`` (Connection.backup).
    """
    if os.path.lexists(target) and not overwrite:
        raise StateConflict(f"restore target already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-restore-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        _fsync_path(target.parent, directory=True)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return digest.hexdigest(), size


# ---------------------------------------------------------- maintenance gate
def _gate_table_present(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (MAINTENANCE_GATE_TABLE,)).fetchone() is not None


def _gate_table_required() -> None:
    raise StateConflict(
        f"{MAINTENANCE_GATE_TABLE} is missing; start the server once so State schema "
        "initialization upgrades the database")


def _gate_row(conn):
    row = conn.execute(
        f"SELECT active,set_at,set_by,set_reason,cleared_at,cleared_by "
        f"FROM {MAINTENANCE_GATE_TABLE} WHERE gate_id=1").fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        values = tuple(row)
    else:
        values = tuple(row)
    return {
        "active": bool(values[0]),
        "set_at": values[1],
        "set_by": values[2],
        "set_reason": values[3],
        "cleared_at": values[4],
        "cleared_by": values[5],
    }


def maintenance_gate(conn):
    """The durable maintenance/backup gate row as a plain dict, or None.

    Returns None when the database predates the gate table or no row exists;
    never writes.  ``active`` is the release/GC pause switch.
    """
    if not _gate_table_present(conn):
        return None
    return _gate_row(conn)


def set_maintenance_gate(conn, *, actor, reason=DEFAULT_REASON, now=None):
    """Acquire the durable maintenance/backup gate; caller owns commit.

    Refuses when the gate is already active (a second backup/maintenance run
    must not share or steal the single gate row) and when the gate table is
    missing.  Returns ``{"changed": True, "gate": row_dict}``.
    """
    actor = _bounded_text(actor, "maintenance gate actor")
    reason = _bounded_text(reason, "maintenance gate reason")
    set_at = _timestamp(now)
    if not _gate_table_present(conn):
        _gate_table_required()
    existing = _gate_row(conn)
    if existing is not None and existing["active"]:
        raise StateConflict(
            "maintenance/backup gate is already held by "
            f"{existing['set_by']} since {existing['set_at']}: {existing['set_reason']}")
    if existing is None:
        conn.execute(
            f"INSERT INTO {MAINTENANCE_GATE_TABLE}(gate_id,active,set_at,set_by,"
            "set_reason,cleared_at,cleared_by) VALUES(1,1,?,?,?,NULL,NULL)",
            (set_at, actor, reason))
    else:
        conn.execute(
            f"UPDATE {MAINTENANCE_GATE_TABLE} SET active=1,set_at=?,set_by=?,"
            "set_reason=?,cleared_at=NULL,cleared_by=NULL WHERE gate_id=1",
            (set_at, actor, reason))
    return {"changed": True, "gate": _gate_row(conn)}


def clear_maintenance_gate(conn, *, actor, now=None):
    """Release the durable maintenance/backup gate; caller owns commit.

    With no row the result is ``changed=False, gate=None``; clearing an already
    cleared gate is a no-op preserving its audit fields.
    """
    actor = _bounded_text(actor, "maintenance gate actor")
    cleared_at = _timestamp(now)
    if not _gate_table_present(conn):
        _gate_table_required()
    existing = _gate_row(conn)
    if existing is None:
        return {"changed": False, "gate": None}
    if existing["active"]:
        conn.execute(
            f"UPDATE {MAINTENANCE_GATE_TABLE} SET active=0,cleared_at=?,cleared_by=? "
            "WHERE gate_id=1", (cleared_at, actor))
        changed = True
    else:
        changed = False
    return {"changed": changed, "gate": _gate_row(conn)}


def release_gc_pause(conn) -> dict:
    """Whether release/GC maintenance is currently paused, and by which brake."""
    marker = custody.migration_marker(conn)
    gate = maintenance_gate(conn)
    migration_active = bool(marker is not None and marker["active"])
    gate_active = bool(gate is not None and gate["active"])
    return {
        "paused": migration_active or gate_active,
        "paused_by_migration": migration_active,
        "migration_marker": marker,
        "paused_by_maintenance_gate": gate_active,
        "maintenance_gate": gate,
    }


def require_gc_maintenance_allowed(conn) -> None:
    """Fail closed for GC/repack while the durable pause gate is active.

    The GC/repack maintenance job (design section 5.2) must call this before
    touching project repositories.  Intake and materialization do not call it:
    the gate deliberately pauses only release and GC.
    """
    pause = release_gc_pause(conn)
    if pause["paused_by_maintenance_gate"]:
        gate = pause["maintenance_gate"] or {}
        raise StateConflict(
            "GC/repack maintenance is paused by the maintenance/backup gate held by "
            f"{gate.get('set_by')} since {gate.get('set_at')}: {gate.get('set_reason')}")
    if pause["paused_by_migration"]:
        marker = pause["migration_marker"] or {}
        raise StateConflict(
            "GC/repack maintenance is paused by the migration marker held by "
            f"{marker.get('set_by')} since {marker.get('set_at')}")


# ------------------------------------------------------------- DB snapshot
def _sqlite_connect(path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60,
                               isolation_level=None)
    else:
        conn = sqlite3.connect(str(path), timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def backup_state_database(source_db, destination_path, *, timeout: float = 600.0) -> dict:
    """Take a WAL-safe consistent SQLite snapshot with ``Connection.backup``.

    The live database is never raw-copied: SQLite's online backup API reads a
    single consistent snapshot including committed WAL pages and writes a
    standalone database file.  The destination is fsynced, verified with
    ``PRAGMA integrity_check`` and renamed into place atomically; its SHA-256 and
    snapshot timestamps are returned for the backup manifest.
    """
    started_at = now()
    source = Path(os.path.abspath(str(source_db)))
    destination = Path(os.path.abspath(str(destination_path)))
    try:
        source_st = os.lstat(source)
    except FileNotFoundError as exc:
        raise StateConflict("state database for backup is missing") from exc
    if stat.S_ISLNK(source_st.st_mode) or not stat.S_ISREG(source_st.st_mode):
        raise StateConflict("state database for backup must be a regular file")
    if os.path.lexists(destination):
        raise StateConflict(f"backup destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-db-backup-", dir=str(destination.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(str(source), timeout=60)
        src_conn.execute("PRAGMA busy_timeout=60000")
        # query_only guarantees this connection cannot write the live database;
        # Connection.backup still works on a query_only source connection.
        src_conn.execute("PRAGMA query_only=ON")
        dst_conn = sqlite3.connect(str(tmp_path), timeout=60)
        src_conn.backup(dst_conn)
        # A destination inherits WAL header mode from the source; make the
        # backup file a self-contained DELETE-journal database before hashing.
        dst_conn.execute("PRAGMA journal_mode=DELETE")
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        # Verify the snapshot is readable and intact before publishing it.
        verify = sqlite3.connect(str(tmp_path), timeout=60)
        try:
            integrity = verify.execute("PRAGMA integrity_check").fetchone()[0]
            journal = verify.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            verify.close()
        if integrity != "ok":
            raise StateConflict(f"state database backup integrity check failed: {integrity}")
        if str(journal).lower() != "delete":
            raise StateConflict(
                f"state database backup is not a self-contained file: journal_mode={journal}")
        os.chmod(tmp_path, 0o600)
        _fsync_path(tmp_path)
        sha256, size = _sha256_file(tmp_path)
        os.replace(tmp_path, destination)
        _fsync_path(destination.parent, directory=True)
        completed_at = now()
        return {
            "method": "sqlite3.Connection.backup",
            "size": size,
            "sha256": sha256,
            "snapshot_started_at": started_at,
            "snapshot_completed_at": completed_at,
        }
    except sqlite3.Error as exc:
        raise StateConflict(f"state database backup failed: {type(exc).__name__}: {exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


# -------------------------------------------------------- repository snapshot
def _repo_refs(repo: Path) -> dict[str, str]:
    result = custody._raw_git(
        ["-C", str(repo), "for-each-ref", "--format=%(objectname) %(refname)"])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise StateConflict(f"platform Git custody ref listing failed: {tail}")
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        target, sep, name = line.partition(" ")
        if not sep or not _COMMIT_RE.fullmatch(target.strip()):
            raise StateConflict("platform Git custody ref listing is malformed")
        refs[name.strip()] = target.strip()
    return refs


def _bundle_refs(bundle: Path) -> dict[str, str]:
    result = custody._raw_git(["-C", str(bundle.parent), "bundle", "list-heads", str(bundle)])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise StateConflict(f"repository snapshot bundle header listing failed: {tail}")
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        target, sep, name = line.partition(" ")
        if not sep or not _COMMIT_RE.fullmatch(target.strip()) or not name.strip().startswith("refs/"):
            raise StateConflict("repository snapshot bundle header is malformed")
        refs[name.strip()] = target.strip()
    return refs


def _project_id_by_repo_key(db_path) -> dict[str, str]:
    """Read-only mapping of repo_key -> State project_id from the State DB."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_git_projects'"
        ).fetchone()
        if present is None:
            return {}
        mapping: dict[str, str] = {}
        for row in conn.execute("SELECT project_id, repo_key FROM state_git_projects"):
            pid, key = row["project_id"], row["repo_key"]
            if not isinstance(pid, str) or not pid or not isinstance(key, str) \
                    or not _REPO_KEY_RE.fullmatch(key) \
                    or key != custody.repo_key(pid):
                raise StateConflict("project custody repository mapping is malformed")
            mapping[key] = pid
        return mapping
    finally:
        conn.close()


def list_custody_repositories(root=None) -> list[dict]:
    """Enumerate private per-project repositories under the custody root."""
    base = Path(root) if root is not None else custody.custody_root()
    base = Path(os.path.abspath(str(base)))
    if not os.path.lexists(base):
        return []
    try:
        st = os.lstat(base)
    except OSError as exc:
        raise StateConflict(
            f"platform Git custody root is unavailable: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StateConflict("platform Git custody root must be a private directory")
    found: list[dict] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        name = entry.name
        if not name.endswith(".git"):
            continue
        repo_key = name[:-4]
        if not _REPO_KEY_RE.fullmatch(repo_key):
            continue
        try:
            repo_st = os.lstat(entry)
        except OSError as exc:
            raise StateConflict(
                f"platform Git custody repository is unavailable: {type(exc).__name__}") from exc
        if stat.S_ISLNK(repo_st.st_mode) or not stat.S_ISDIR(repo_st.st_mode):
            raise StateConflict("platform Git custody project repository must be a private directory")
        found.append({"repo_key": repo_key, "path": entry})
    return found


def snapshot_repository(repo, destination_bundle, *, project_id=None, repo_key=None) -> dict:
    """Snapshot one verified private project repository into a git bundle.

    Records the snapshot start/completion timestamps, the bundle's refs and the
    bundle SHA-256.  An empty repository (no refs) gets a zero-byte snapshot
    file with ``format='empty'`` so the manifest shape stays uniform.
    """
    repo_path = Path(os.path.abspath(str(repo)))
    destination = Path(os.path.abspath(str(destination_bundle)))
    if repo_key is None:
        if repo_path.name.endswith(".git"):
            repo_key = repo_path.name[:-4]
        else:
            raise StateConflict("repository snapshot requires its repo_key")
    if not _REPO_KEY_RE.fullmatch(repo_key):
        raise StateConflict("repository snapshot repo_key is malformed")
    if os.path.lexists(destination):
        raise StateConflict(f"repository snapshot destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    custody._verify_project_repo(repo_path)
    started_at = now()
    refs_before = _repo_refs(repo_path)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-bundle-", dir=str(destination.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if not refs_before:
            os.chmod(tmp_path, 0o600)
            _fsync_path(tmp_path)
            fmt = "empty"
            refs = {}
        else:
            # git bundle create overwrites/creates the temp path; remove the
            # empty placeholder first so Git's own exclusive creation applies.
            tmp_path.unlink()
            custody._checked(
                custody._raw_git(
                    ["-C", str(repo_path), "bundle", "create", str(tmp_path), "--all"]),
                "repository snapshot bundle creation")
            os.chmod(tmp_path, 0o600)
            _fsync_path(tmp_path)
            refs = _bundle_refs(tmp_path)
            fmt = "git-bundle"
            # Every ref observed before the snapshot must be in the bundle:
            # release/GC are paused, so a custody ref cannot disappear during
            # the copy.  A transient pin ref may be deleted by a concurrent
            # delivery cleanup, which is harmless; only non-pin custody refs
            # are required to be present.
            missing = [
                name for name in refs_before
                if name.startswith(custody.CUSTODY_REF_PREFIX) and name not in refs
            ]
            if missing:
                raise StateConflict(
                    "repository snapshot is missing pre-existing custody ref " + missing[0])
            for name in refs:
                if name in refs_before and refs[name] != refs_before[name]:
                    raise StateConflict(
                        f"repository snapshot ref {name} changed during snapshot")
        sha256, size = _sha256_file(tmp_path)
        os.replace(tmp_path, destination)
        _fsync_path(destination.parent, directory=True)
        completed_at = now()
        return {
            "project_id": project_id,
            "repo_key": repo_key,
            "format": fmt,
            "size": size,
            "sha256": sha256,
            "snapshot_started_at": started_at,
            "snapshot_completed_at": completed_at,
            "refs": refs,
        }
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------- manifest
def _write_manifest(backup_dir: Path, manifest: dict) -> Path:
    manifest_path = backup_dir / MANIFEST_FILENAME
    if os.path.lexists(manifest_path):
        raise StateConflict(f"backup manifest already exists: {manifest_path}")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-manifest-", dir=str(backup_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, manifest_path)
        _fsync_path(backup_dir, directory=True)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return manifest_path


def load_manifest(backup_dir) -> dict:
    """Load and validate a backup manifest document."""
    base = Path(os.path.abspath(str(backup_dir)))
    manifest_file = base / MANIFEST_FILENAME
    try:
        st = os.lstat(manifest_file)
    except FileNotFoundError as exc:
        raise StateConflict("backup manifest is missing") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise StateConflict("backup manifest must be a regular file")
    try:
        document = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise StateConflict(f"backup manifest is unreadable: {type(exc).__name__}") from exc
    if not isinstance(document, dict) or document.get("format") != BACKUP_FORMAT:
        raise StateConflict("backup manifest has an unsupported format")
    database = document.get("database")
    if not isinstance(database, dict):
        raise StateConflict("backup manifest database section is missing")
    _safe_relative(database.get("file"), "manifest database file")
    _require_sha256(database.get("sha256"), "manifest database sha256")
    if not isinstance(database.get("size"), int) or database["size"] < 0:
        raise StateConflict("manifest database size is malformed")
    for field in ("snapshot_started_at", "snapshot_completed_at"):
        if not isinstance(database.get(field), str) or not database[field]:
            raise StateConflict(f"manifest database {field} is missing")
    repositories = document.get("repositories")
    if not isinstance(repositories, list):
        raise StateConflict("backup manifest repositories section is missing")
    seen: set[str] = set()
    for entry in repositories:
        if not isinstance(entry, dict):
            raise StateConflict("backup manifest repository entry is malformed")
        repo_key = entry.get("repo_key")
        if not isinstance(repo_key, str) or not _REPO_KEY_RE.fullmatch(repo_key):
            raise StateConflict("backup manifest repository key is malformed")
        if repo_key in seen:
            raise StateConflict("backup manifest repeats a repository key")
        seen.add(repo_key)
        _safe_relative(entry.get("snapshot_file"), "manifest repository snapshot file")
        _require_sha256(entry.get("sha256"), "manifest repository sha256")
        if not isinstance(entry.get("size"), int) or entry["size"] < 0:
            raise StateConflict("manifest repository size is malformed")
        if entry.get("format") not in ("git-bundle", "empty"):
            raise StateConflict("manifest repository snapshot format is unsupported")
        for field in ("snapshot_started_at", "snapshot_completed_at"):
            if not isinstance(entry.get(field), str) or not entry[field]:
                raise StateConflict(f"manifest repository {field} is missing")
        refs = entry.get("refs")
        if not isinstance(refs, dict):
            raise StateConflict("manifest repository refs are missing")
        for name, target in refs.items():
            if (not isinstance(name, str) or not name.startswith("refs/aitelier/")
                    or not isinstance(target, str) or not _COMMIT_RE.fullmatch(target)):
                raise StateConflict("manifest repository ref is malformed")
        if entry["format"] == "empty" and refs:
            raise StateConflict("manifest empty repository snapshot carries refs")
        if entry["format"] == "git-bundle" and not refs:
            raise StateConflict("manifest git-bundle snapshot carries no refs")
    return document


# --------------------------------------------------------------- backup pair
def create_backup_pair(db_path, backup_dir, *, custody_root=None, actor=DEFAULT_ACTOR,
                       reason=DEFAULT_REASON) -> dict:
    """Create the consistent (State DB + project repositories) backup pair.

    Acquires the durable maintenance/backup gate (pausing release and GC while
    keeping intake/materialization running), snapshots the database first with
    ``Connection.backup``, then snapshots every per-project platform repository,
    releases the gate and writes the manifest.  The gate is released in a finally
    block; a crash leaves the durable gate row active (fail-closed) until
    cleared explicitly.
    """
    actor = _bounded_text(actor, "maintenance gate actor")
    reason = _bounded_text(reason, "maintenance gate reason")
    source_db = Path(os.path.abspath(str(db_path)))
    backup_root = Path(os.path.abspath(str(backup_dir)))
    custody_base = Path(os.path.abspath(str(custody_root))) if custody_root is not None \
        else custody.custody_root()
    if os.path.lexists(backup_root):
        root_st = os.lstat(backup_root)
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise StateConflict("backup directory must be a regular directory")
        if os.path.lexists(backup_root / MANIFEST_FILENAME):
            raise StateConflict(f"backup directory already contains a manifest: {backup_root}")
    else:
        backup_root.mkdir(parents=True, mode=0o700)
    (backup_root / REPOS_DIRNAME).mkdir(parents=True, exist_ok=True, mode=0o700)

    gate_conn = _sqlite_connect(source_db)
    gate_acquired = None
    gate_cleared = None
    try:
        try:
            gate_conn.execute("BEGIN IMMEDIATE")
            acquired = set_maintenance_gate(
                gate_conn, actor=actor, reason=reason)
            gate_conn.commit()
            gate_acquired = acquired["gate"]
        except BaseException:
            if gate_conn.in_transaction:
                gate_conn.rollback()
            raise
        try:
            db_bucket = backup_state_database(
                source_db, backup_root / DATABASE_FILENAME)
            db_bucket["file"] = DATABASE_FILENAME
            mapping = _project_id_by_repo_key(source_db)
            repos = []
            for index, repo in enumerate(list_custody_repositories(custody_base)):
                repo_key = repo["repo_key"]
                project_id = mapping.get(repo_key)
                snapshot_rel = f"{REPOS_DIRNAME}/{repo_key}.bundle"
                snap = snapshot_repository(
                    repo["path"], backup_root / snapshot_rel,
                    project_id=project_id, repo_key=repo_key)
                if snap["snapshot_started_at"] < db_bucket["snapshot_completed_at"]:
                    raise StateConflict(
                        "backup ordering violation: repository snapshot started before the "
                        "database snapshot completed")
                snap["snapshot_file"] = snapshot_rel
                repos.append(snap)
        finally:
            try:
                gate_conn.execute("BEGIN IMMEDIATE")
                cleared = clear_maintenance_gate(gate_conn, actor=actor)
                gate_conn.commit()
                gate_cleared = cleared["gate"]
            except BaseException:
                if gate_conn.in_transaction:
                    gate_conn.rollback()
                raise
    finally:
        gate_conn.close()

    manifest = {
        "format": BACKUP_FORMAT,
        "created_at": now(),
        "ordering": "database-snapshot-before-repository-snapshots",
        "database": db_bucket,
        "repositories": repos,
        "gate": {
            "actor": actor,
            "reason": reason,
            "acquired_at": gate_acquired["set_at"] if gate_acquired else None,
            "released_at": gate_cleared["cleared_at"] if gate_cleared else None,
            "released_by": gate_cleared["cleared_by"] if gate_cleared else None,
        },
        "restore_note": RESTORE_RESTART_NOTE,
    }
    manifest_path = _write_manifest(backup_root, manifest)
    manifest["manifest_path"] = str(manifest_path)
    manifest["backup_dir"] = str(backup_root)
    return manifest


# ------------------------------------------------------------ restore/verify
def _restore_repository(project_id: str, repo_key: str, bundle_path: Path,
                        target_custody_root: Path, entry: dict) -> Path:
    """Restore one project repository from its snapshot bundle."""
    expected_key = custody.repo_key(project_id)
    if repo_key != expected_key:
        raise StateConflict(
            f"repository snapshot key {repo_key} does not match project {project_id}")
    repo = custody.init_project_repo(project_id, target_custody_root)
    if entry["format"] == "empty":
        if custody._repo_refs(repo):
            raise StateConflict("restored empty repository snapshot unexpectedly has refs")
        return repo
    try:
        with closed_git.repo_lock(repo):
            closed_git.transport(
                repo, "fetch", "--no-tags", "--no-recurse-submodules",
                "--no-write-fetch-head", str(bundle_path),
                "+refs/aitelier/*:refs/aitelier/*",
                profile=("file", ("protocol.file.allow=always",)), timeout=600)
    except (RuntimeError, closed_git.GitRefused, OSError) as exc:
        lines = str(exc).strip().splitlines()
        tail = lines[-1][:300] if lines else type(exc).__name__
        raise StateConflict(f"restored repository snapshot fetch failed: {tail}") from exc
    for name, target in sorted((entry.get("refs") or {}).items()):
        actual = custody.ref_value(repo, name)
        if actual != target:
            raise StateConflict(
                f"restored repository snapshot ref {name} does not match the manifest")
    return repo


def restore_backup_pair(backup_dir, target_db, target_custody_root, *, overwrite=False) -> dict:
    """Restore the full backup pair into fresh paths and verify it.

    Verifies the manifest, database snapshot digest and every repository
    snapshot digest before writing; copies the static database snapshot,
    clears the backup's own maintenance gate row carried inside that snapshot so
    release/GC are not left paused, restores each project repository from its
    bundle, then runs ``verify_restored_pair`` against the restored pair.
    """
    base = Path(os.path.abspath(str(backup_dir)))
    manifest = load_manifest(base)
    database = manifest["database"]
    db_source = _safe_join(base, database["file"], "manifest database file")
    if not os.path.lexists(db_source):
        raise StateConflict("backup database snapshot is missing")
    db_sha, db_size = _sha256_file(db_source)
    if db_sha != database["sha256"] or db_size != database["size"]:
        raise StateConflict("backup database snapshot digest does not match the manifest")
    verified_repos: dict[str, Path] = {}
    for entry in manifest["repositories"]:
        snapshot_file = _safe_join(
            base, entry["snapshot_file"], "manifest repository snapshot file")
        if not os.path.lexists(snapshot_file):
            raise StateConflict(
                f"backup repository snapshot is missing for {entry['repo_key']}")
        digest, size = _sha256_file(snapshot_file)
        if digest != entry["sha256"] or size != entry["size"]:
            raise StateConflict(
                f"backup repository snapshot digest does not match the manifest for {entry['repo_key']}")
        verified_repos[entry["repo_key"]] = snapshot_file

    target_db_path = Path(os.path.abspath(str(target_db)))
    if os.path.lexists(target_db_path) and not overwrite:
        raise StateConflict(f"restore database target already exists: {target_db_path}")
    sha, _size = _copy_file_atomic(db_source, target_db_path, overwrite=overwrite)
    if sha != database["sha256"]:
        raise StateConflict("restored database copy digest does not match the manifest")
    root = Path(os.path.abspath(str(target_custody_root)))
    if os.path.lexists(root):
        root_st = os.lstat(root)
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise StateConflict("restore custody root must be a private directory")

    # Clear the backup's own active maintenance gate row in the restored DB.
    restored_conn = _sqlite_connect(target_db_path)
    try:
        restored_conn.execute("BEGIN IMMEDIATE")
        try:
            gate = maintenance_gate(restored_conn)
            cleared_gate = None
            if gate is not None and gate["active"]:
                expected = manifest.get("gate") or {}
                if (gate["set_at"] != expected.get("acquired_at")
                        or gate["set_by"] != expected.get("actor")
                        or gate["set_reason"] != expected.get("reason")):
                    raise StateConflict(
                        "restored database carries an active maintenance gate that does not "
                        "match the backup manifest")
                cleared = clear_maintenance_gate(
                    restored_conn, actor="platform-custody-restore")
                cleared_gate = cleared["gate"]
            restored_conn.commit()
        except BaseException:
            if restored_conn.in_transaction:
                restored_conn.rollback()
            raise
    finally:
        restored_conn.close()

    for entry in manifest["repositories"]:
        project_id = entry.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise StateConflict(
                f"repository snapshot for {entry['repo_key']} has no State project id")
        _restore_repository(
            project_id, entry["repo_key"], verified_repos[entry["repo_key"]],
            root, entry)
    report = verify_restored_pair(base, target_db_path, root, manifest=manifest)
    report["restored_database"] = str(target_db_path)
    report["restored_custody_root"] = str(root)
    report["cleared_backup_gate"] = bool(cleared_gate)
    report["cleared_gate"] = cleared_gate
    return report


def _verify_repo_snapshot_files(base: Path, manifest: dict) -> tuple[dict, list[str]]:
    """Check every manifest repository snapshot file digest; returns per-repo status."""
    status: dict[str, dict] = {}
    errors: list[str] = []
    for entry in manifest["repositories"]:
        repo_key = entry["repo_key"]
        info = {
            "snapshot_file": entry["snapshot_file"],
            "sha256": entry["sha256"],
            "ok": True,
            "error": None,
        }
        try:
            snapshot_file = _safe_join(
                base, entry["snapshot_file"], "manifest repository snapshot file")
            if not os.path.lexists(snapshot_file):
                raise StateConflict("repository snapshot file is missing")
            st = os.lstat(snapshot_file)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise StateConflict("repository snapshot is not a regular file")
            digest, size = _sha256_file(snapshot_file)
            if digest != entry["sha256"] or size != entry["size"]:
                raise StateConflict("repository snapshot digest does not match the manifest")
        except (StateConflict, OSError) as exc:
            info["ok"] = False
            info["error"] = str(exc)
            errors.append(f"repository snapshot {repo_key}: {exc}")
        status[repo_key] = info
    return status, errors


def _repo_fsck(repo: Path) -> tuple[bool, str | None]:
    result = custody._raw_git(["-C", str(repo), "fsck", "--strict", "--no-reflogs"])
    if result.returncode == 0:
        return True, None
    detail = (result.stderr or result.stdout or "").strip().splitlines()
    tail = " | ".join(line.strip() for line in detail[-3:] if line.strip())[:300]
    return False, tail or f"git fsck exited {result.returncode}"


def verify_restored_pair(backup_dir, restored_db, restored_custody_root,
                         *, manifest=None) -> dict:
    """Verify every present custody row in a restored State DB + custody root.

    Checks, per present row: project mapping, matching repository snapshot in
    the backup manifest (its file and digest), restored repository validity and
    full fsck, the custody ref's existence/target, commit and tree match, closure
    completeness and closure digest.  Any failure refuses that commit by name in
    ``refused``; it never falls back to the old bundle store or a bound source
    repository.  Read-only.
    """
    base = Path(os.path.abspath(str(backup_dir)))
    if manifest is None:
        manifest = load_manifest(base)
    root = Path(os.path.abspath(str(restored_custody_root)))
    db_path = Path(os.path.abspath(str(restored_db)))
    repo_status, errors = _verify_repo_snapshot_files(base, manifest)
    manifest_repos = {entry["repo_key"]: entry for entry in manifest["repositories"]}

    conn = _sqlite_connect(db_path, readonly=True)
    try:
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_git_custody'"
        ).fetchone()
        rows = []
        if present is not None:
            rows = [dict(row) for row in conn.execute(
                "SELECT project_id, commit_sha, tree_sha, bundle_sha256, closure_sha256, "
                "intake_kind, base_commit_sha, ref_name, state, created_at, released_at "
                "FROM state_git_custody WHERE state='present' "
                "ORDER BY project_id, commit_sha")]
        mapping_present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_git_projects'"
        ).fetchone() is not None
        mappings: dict[str, str] = {}
        if mapping_present:
            for row in conn.execute("SELECT project_id, repo_key FROM state_git_projects"):
                mappings[row["project_id"]] = row["repo_key"]
    finally:
        conn.close()

    verified: list[dict] = []
    refused: list[dict] = []
    repositories_report: dict[str, dict] = {}
    fsck_cache: dict[str, tuple[bool, str | None]] = {}

    def refuse(pid, commit, kind, message):
        text = message if commit in message else f"commit {commit}: {message}"
        refused.append({
            "project_id": pid,
            "commit_sha": commit,
            "kind": kind,
            "reason": text if text.startswith("commit ") else f"commit {commit}: {text}",
        })

    for row in rows:
        pid = row["project_id"]
        commit = row["commit_sha"]
        try:
            if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
                refuse(pid, str(commit), "malformed_row", "custody commit sha is malformed")
                continue
            if row["ref_name"] != custody.custody_ref(commit):
                refuse(pid, commit, "malformed_row", "custody ref name is malformed")
                continue
            if not isinstance(pid, str) or not pid:
                refuse(pid, commit, "malformed_row", "custody project id is malformed")
                continue
            expected_key = custody.repo_key(pid)
            mapped_key = mappings.get(pid)
            if mapped_key is None:
                refuse(pid, commit, "mapping",
                       "platform custody project repository mapping is missing")
                continue
            if mapped_key != expected_key:
                refuse(pid, commit, "mapping",
                       "platform custody project repository mapping conflicts")
                continue
            entry = manifest_repos.get(expected_key)
            if entry is None:
                refuse(pid, commit, "missing_repo_snapshot",
                       f"backup manifest has no repository snapshot for project {pid} "
                       f"({expected_key})")
                continue
            snapshot_state = repo_status.get(expected_key) or {}
            if not snapshot_state.get("ok"):
                refuse(pid, commit, "corrupt_repo_snapshot",
                       f"repository snapshot for project {pid} is missing or corrupt: "
                       f"{snapshot_state.get('error')}")
                continue
            repo_path = custody.project_repo_path(pid, root)
            repo_report = repositories_report.setdefault(expected_key, {
                "project_id": pid,
                "path": str(repo_path),
                "manifest_refs": sorted(entry.get("refs") or {}),
                "snapshot_ok": True,
                "fsck_ok": None,
                "fsck_errors": None,
                "ok": True,
            })
            if not os.path.lexists(repo_path):
                repo_report["ok"] = False
                refuse(pid, commit, "missing_repo",
                       f"restored platform custody repository is missing for project {pid}")
                continue
            try:
                custody._verify_project_repo(repo_path)
            except StateConflict as exc:
                repo_report["ok"] = False
                refuse(pid, commit, "invalid_repo",
                       f"restored platform custody repository is invalid: {exc}")
                continue
            if expected_key not in fsck_cache:
                fsck_cache[expected_key] = _repo_fsck(repo_path)
                ok, detail = fsck_cache[expected_key]
                repo_report["fsck_ok"] = ok
                repo_report["fsck_errors"] = detail
                if not ok:
                    repo_report["ok"] = False
            fsck_ok, fsck_detail = fsck_cache[expected_key]
            if not fsck_ok:
                refuse(pid, commit, "fsck",
                       f"restored platform custody repository full fsck failed: {fsck_detail}")
                continue
            try:
                current = custody.ref_value(repo_path, row["ref_name"])
            except (StateConflict, OSError) as exc:
                refuse(pid, commit, "corrupt_ref",
                       f"custody ref {row['ref_name']} could not be read: {exc}")
                continue
            if current is None:
                refuse(pid, commit, "missing_ref",
                       f"custody ref {row['ref_name']} is missing")
                continue
            if current != commit:
                refuse(pid, commit, "corrupt_ref",
                       f"custody ref {row['ref_name']} points to {current}, not {commit}")
                continue
            try:
                resolved = custody._closed(
                    repo_path, "rev-parse", "--verify", "--quiet", commit + "^{commit}")
            except StateConflict as exc:
                refuse(pid, commit, "corrupt_object", f"commit check failed: {exc}")
                continue
            if resolved.returncode != 0 or resolved.stdout.strip() != commit:
                refuse(pid, commit, "corrupt_object",
                       "commit object is missing or corrupt in the restored repository")
                continue
            try:
                tree_result = custody._closed(
                    repo_path, "rev-parse", "--verify", "--quiet", commit + "^{tree}")
            except StateConflict as exc:
                refuse(pid, commit, "corrupt_object", f"tree check failed: {exc}")
                continue
            actual_tree = tree_result.stdout.strip() if tree_result.returncode == 0 else ""
            if actual_tree != row["tree_sha"]:
                refuse(pid, commit, "tree_mismatch",
                       f"tree {actual_tree or 'missing'} differs from recorded tree "
                       f"{row['tree_sha']}")
                continue
            try:
                listing = custody._closed(
                    repo_path, "rev-list", "--objects", "--missing=print",
                    "--no-object-names", commit)
            except StateConflict as exc:
                refuse(pid, commit, "missing_closure", f"closure check failed: {exc}")
                continue
            if listing.returncode != 0:
                detail = (listing.stderr or listing.stdout or "").strip().splitlines()
                tail = detail[-1][:300] if detail else f"exit {listing.returncode}"
                refuse(pid, commit, "missing_closure",
                       f"closure reachability check failed: {tail}")
                continue
            missing = []
            malformed = False
            for line in listing.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("?"):
                    missing.append(line[1:].strip())
                elif not _COMMIT_RE.fullmatch(line):
                    malformed = True
                    break
            if malformed:
                refuse(pid, commit, "missing_closure", "closure listing is malformed")
                continue
            if missing:
                refuse(pid, commit, "missing_closure",
                       f"closure is missing {len(missing)} object(s): {missing[0]}")
                continue
            try:
                digest = custody.closure_digest(repo_path, commit)
            except StateConflict as exc:
                refuse(pid, commit, "closure_digest", f"closure digest failed: {exc}")
                continue
            if digest != row["closure_sha256"]:
                refuse(pid, commit, "closure_digest",
                       f"closure digest {digest} differs from recorded {row['closure_sha256']}")
                continue
            verified.append({
                "project_id": pid,
                "commit_sha": commit,
                "tree_sha": row["tree_sha"],
                "closure_sha256": row["closure_sha256"],
                "ref_name": row["ref_name"],
                "repo_key": expected_key,
            })
        except Exception as exc:  # noqa: BLE001 - every failure refuses this commit by name
            refuse(pid, str(commit), "verification_error",
                   f"verification error: {type(exc).__name__}: {exc}")

    return {
        "ok": not refused and not errors,
        "checked": len(rows),
        "verified_count": len(verified),
        "refused_count": len(refused),
        "verified": verified,
        "refused": refused,
        "repositories": repositories_report,
        "errors": errors,
        "database": str(db_path),
        "custody_root": str(root),
        "manifest": str(base / MANIFEST_FILENAME),
        "restart_required_after_in_place_database_replace": True,
        "restore_note": RESTORE_RESTART_NOTE,
    }
