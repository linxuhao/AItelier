"""Quarantine intake, verification, promotion and crash recovery for platform Git custody.

Design authority: design/state_platform_git_custody.md sections 2.3, 3.1 and
3.2.  This is candidate 2 of the default-off platform Git custody store.  It
admits one full or delta bundle descriptor, copies the payload once into a
private quarantine directory, verifies the bundle header/prerequisites/closure
in a quarantine repository whose ONLY alternate is the requesting project's
repository (read-only), promotes only the closure objects missing from the
project repository, creates the protected custody ref plus the short final
SQLite transaction under the exclusive project repository lock, and recovers
dead intakes from their quarantine flock without touching live ones.

The flag in :mod:`core.state_git_custody` stays default-off: every entry point
refuses without touching the filesystem when ``AITELIER_STATE_GIT_CUSTODY`` is
unset or not an explicit affirmative value.  No production reader/writer is
switched on by this module; the intake functions are the callable contract the
delivery writer switch will invoke.

Quarantine intake hardening (design 3.2/5.2): each quarantine directory is
created under a temporary private name, its ``intake.lock`` is created and
exclusively flocked, and it is published at ``quarantine/<intake_id>`` only by
atomic rename, so a concurrent sweeper can never observe an unlocked published
directory or touch a live staging creator.  Repair re-delivery performs the
whole-closure content verification under the shared project repository lock and
re-checks intake, released, closure and ref preconditions under the exclusive
lock before mutating objects, refs or rows. For a present (not released)
custody commit, a full repair re-delivery is also indexed into a standalone
quarantine repository (no project alternate) so its verified closure bytes can
atomically replace corrupted pack/object content under the exclusive lock; a
mismatched digest/closure refuses explicitly with the repository unchanged.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from core import closed_git, state_git_custody as custody
from core.state_bundle_limits import MAX_BUNDLE_BYTES
from core.state_graph import StateConflict, now

__all__ = [
    "MAX_BUNDLE_BYTES",
    "QUARANTINE_DIRNAME", "INTAKE_LOCK_FILENAME", "QUARANTINE_REPO_DIRNAME",
    "REPAIR_SOURCE_REPO_DIRNAME", "REPAIR_STAGING_PREFIX",
    "TEMP_QUARANTINE_PREFIX", "TOMBSTONE_PREFIX",
    "BUNDLE_COPY_NAME", "COPY_CHUNK_BYTES", "SCRATCH_REF",
    "BASE_REFUSAL_MESSAGE", "RELEASED_TOKEN",
    "CustodyIntake",
    "quarantine_root", "quarantine_dir", "intake_lock_path", "intake_is_live",
    "parse_bundle_header",
    "admit_intake", "verify_intake", "promote_intake", "deliver_intake",
    "recover_intake", "sweep_intakes",
]

QUARANTINE_DIRNAME = "quarantine"
INTAKE_LOCK_FILENAME = "intake.lock"
QUARANTINE_REPO_DIRNAME = "repo.git"
QUARANTINE_HOOKS_DIRNAME = "aitelier-hooks"
REPAIR_SOURCE_REPO_DIRNAME = "repair-source.git"
REPAIR_STAGING_PREFIX = ".aitelier-repair-"
BUNDLE_COPY_NAME = "input.bundle"
# Bounded streaming copy chunk (1 MiB): the source bundle is never read whole
# into Python memory.
COPY_CHUNK_BYTES = 1 << 20
HEADER_MAX_BYTES = 1 << 20
HEADER_LINE_MAX = 4096
SCRATCH_REF = "refs/quarantine/candidate"
FREE_SPACE_FLOOR_ENV = "AITELIER_STATE_GIT_FREE_SPACE_FLOOR_BYTES"
DEFAULT_FREE_SPACE_FLOOR_BYTES = 5 * 1024 ** 3
GIT_TIMEOUT_SEC = custody._GIT_TIMEOUT_SEC
TOMBSTONE_PREFIX = "tombstone-"
# Quarantine directories are built under a temporary sibling name while the
# intake lock file is created and exclusively flocked, then atomically renamed
# to the final intake_id path. A sweeper only ever sees either a temp-named
# staging directory (guarded by the root staging lock) or a fully locked final
# directory, never an unlocked published directory.
TEMP_QUARANTINE_PREFIX = "tmp-"

_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
BASE_REFUSAL_MESSAGE = (
    "Git custody base_commit is not an available present commit of this project")
RELEASED_TOKEN = "commit_released"


# ------------------------------------------------------------------ helpers
def _require_project_id(project_id) -> str:
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    custody.repo_key(project_id)  # validates UTF-8 and project id shape
    return project_id


def _require_commit(value, label: str) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 40 lowercase hexadecimal characters")
    return value


def _root_path(root=None) -> Path:
    if root is not None:
        return Path(os.path.abspath(str(root)))
    return custody.custody_root()


def quarantine_root(root=None) -> Path:
    """The private quarantine root ``<custody-root>/quarantine``."""
    return _root_path(root) / QUARANTINE_DIRNAME


def quarantine_dir(intake_id: str, root=None) -> Path:
    """The private quarantine directory for one intake id."""
    if (not isinstance(intake_id, str) or not _SAFE_COMPONENT_RE.fullmatch(intake_id)
            or ".." in intake_id):
        raise StateConflict("custody intake id is malformed")
    base = quarantine_root(root)
    candidate = base / intake_id
    if candidate.parent != base:  # pragma: no cover - construction invariant
        raise StateConflict("custody quarantine path escaped the custody root")
    return candidate


def intake_lock_path(intake_id: str, root=None) -> Path:
    """The intake's quarantine lock file (``quarantine/<intake_id>/intake.lock``)."""
    return quarantine_dir(intake_id, root) / INTAKE_LOCK_FILENAME


def _released_message(commit_sha: str) -> str:
    return (f"Git artifact {commit_sha} was released ({RELEASED_TOKEN}); released "
            "bytes are never accepted again, submit a new commit")


def _overcap_message(*, has_present_base: bool, cap: int) -> str:
    mib = cap // (1024 * 1024)
    cap_text = (f"MAX_BUNDLE_BYTES ({mib} MiB / {cap} bytes)" if mib
                else f"MAX_BUNDLE_BYTES ({cap} bytes)")
    if has_present_base:
        return (f"Git bundle exceeds {cap_text}; split the change into several "
                "commits delivered in sequence, each bundle within the cap")
    return (f"Git bundle exceeds {cap_text}; this project has no present base "
            "commit, so first bootstrap an earlier ancestor commit whose full "
            "bundle fits the cap and then deliver the target commit as a delta "
            "against that ancestor (splitting the change into several commits "
            "delivered in sequence also requires such a base)")


def _free_floor_bytes(override=None) -> int:
    if override is not None:
        if isinstance(override, bool) or not isinstance(override, int) or override < 0:
            raise StateConflict("custody free-space floor must be a non-negative integer")
        return override
    raw = os.environ.get(FREE_SPACE_FLOOR_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_FREE_SPACE_FLOOR_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise StateConflict("configured custody free-space floor is malformed") from exc
    if value < 0:
        raise StateConflict("configured custody free-space floor is malformed")
    return value


def _require_free_space(path, needed: int, *, floor_override=None) -> None:
    floor = _free_floor_bytes(floor_override)
    needed = max(0, int(needed))
    free = shutil.disk_usage(path).free
    required = floor + needed
    if free < required:
        raise StateConflict(
            "platform Git custody filesystem has insufficient free space: "
            f"free {free} bytes, need {required} bytes ({needed} bytes plus "
            f"{floor} byte floor)")


def _free_space_probe_path(root_path) -> Path:
    """Nearest existing directory at or above the custody root for disk_usage."""
    probe = Path(os.path.abspath(str(root_path)))
    while not os.path.exists(probe):
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    return probe


# --------------------------------------------------------------- descriptor
def _descriptor_shape(descriptor) -> dict:
    if not isinstance(descriptor, dict):
        raise StateConflict(
            "Git custody descriptor must be an object with path and sha256")
    keys = set(descriptor)
    if keys == {"path", "sha256"}:
        kind = "full"
    elif keys == {"path", "sha256", "base_commit"}:
        kind = "delta"
    else:
        raise StateConflict(
            "Git custody descriptor must carry path and sha256 (and base_commit "
            "only for a delta descriptor)")
    path = descriptor["path"]
    if (not isinstance(path, str) or not path or "\x00" in path
            or not os.path.isabs(path)):
        raise StateConflict("Git custody descriptor path must be an absolute local path")
    digest = descriptor["sha256"]
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise StateConflict(
            "Git custody descriptor sha256 must be 64 lowercase hexadecimal characters")
    return {
        "kind": kind,
        "path": path,
        "sha256": digest,
        "base_commit": descriptor.get("base_commit") if kind == "delta" else None,
    }


def _resolve_base_conn(conn, project_id: str, raw_base) -> str:
    """Resolve a declared base with ONE uniform refusal for every failure.

    Unknown, foreign, released and malformed base values all execute the same
    query and raise the same StateConflict text; no Git command and no
    filesystem side effect happens here.
    """
    candidate = raw_base if isinstance(raw_base, str) else ""
    row = conn.execute(
        "SELECT 1 FROM state_git_custody WHERE project_id=? AND commit_sha=? "
        "AND state='present'", (project_id, candidate)).fetchone()
    if row is None:
        raise StateConflict(BASE_REFUSAL_MESSAGE)
    return candidate


def _commit_released(conn, project_id: str, commit_sha: str) -> bool:
    """Whether (project, commit) is released, honoring C1 present-row precedence."""
    row = conn.execute(
        "SELECT state FROM state_git_custody WHERE project_id=? AND commit_sha=?",
        (project_id, commit_sha)).fetchone()
    if row is not None:
        if row["state"] == "released":
            return True
        if row["state"] == "present":
            # Coexistence precedence (C1): a present custody row wins over any
            # release ledger row for this commit.
            return False
    for table in ("state_git_bundle_releases", "state_git_custody_releases"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE commit_sha=? LIMIT 1",
                        (commit_sha,)).fetchone() is not None:
            return True
    artifact = conn.execute(
        "SELECT bundle_sha256 FROM state_git_artifacts WHERE commit_sha=?",
        (commit_sha,)).fetchone()
    if artifact is not None:
        digest = artifact["bundle_sha256"]
        for table in ("state_git_bundle_releases", "state_git_custody_releases"):
            if conn.execute(f"SELECT 1 FROM {table} WHERE bundle_sha256=? LIMIT 1",
                            (digest,)).fetchone() is not None:
                return True
    return False


def _project_has_present_base(store, project_id: str) -> bool:
    with store.transaction() as conn:
        return conn.execute(
            "SELECT 1 FROM state_git_custody WHERE project_id=? AND state='present' "
            "LIMIT 1", (project_id,)).fetchone() is not None


def _validate_kind(kind, *, is_delta: bool, present_custody: bool, has_artifact: bool) -> str:
    if kind not in ("bootstrap", "delta", "migrated", "repair"):
        raise StateConflict("custody intake kind is malformed")
    if kind == "delta" and not is_delta:
        raise StateConflict("a delta intake requires a delta descriptor with base_commit")
    if is_delta and kind == "bootstrap":
        raise StateConflict("a delta descriptor cannot be recorded as a bootstrap intake")
    if kind == "repair" and not (present_custody or has_artifact):
        raise StateConflict(
            "a repair intake requires an existing present custody commit or artifact row")
    return kind


# ---------------------------------------------------------- source & copy
def _open_source_bundle(path_str: str):
    """Open the source file without following the final symlink; return (fd, stat)."""
    path = Path(path_str)
    try:
        parent = path.parent.resolve(strict=True)
    except OSError as exc:
        raise StateConflict("Git bundle source is unavailable") from exc
    try:
        dir_fd = os.open(
            parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise StateConflict("Git bundle source directory is unavailable") from exc
    try:
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        try:
            fd = os.open(path.name, flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StateConflict(
                    "Git bundle source must be a regular file, not a symlink") from exc
            raise StateConflict("Git bundle source is unavailable") from exc
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("Git bundle source must be a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _read_chunk(fd: int, size: int) -> bytes:
    return os.read(fd, size)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise StateConflict("Git bundle quarantine copy failed to write")
        view = view[written:]


def _stream_copy_source(src_fd: int, dest_path: Path, expected_size: int,
                        expected_sha256: str) -> tuple[int, str]:
    """Copy the source once in bounded chunks while hashing its size and SHA-256."""
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        out_fd = os.open(dest_path, flags, 0o600)
    except OSError as exc:
        raise StateConflict("Git bundle quarantine copy could not be created") from exc
    digest = hashlib.sha256()
    total = 0
    try:
        os.fchmod(out_fd, 0o600)
        while True:
            chunk = _read_chunk(src_fd, COPY_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BUNDLE_BYTES:
                raise StateConflict(_overcap_message(
                    has_present_base=True, cap=MAX_BUNDLE_BYTES))
            digest.update(chunk)
            _write_all(out_fd, chunk)
        os.fsync(out_fd)
    finally:
        os.close(out_fd)
    actual = digest.hexdigest()
    if total != expected_size:
        raise StateConflict(
            f"Git bundle size mismatch: expected {expected_size}, copied {total}")
    if actual != expected_sha256:
        raise StateConflict(
            f"Git bundle digest mismatch: expected {expected_sha256}, actual {actual}")
    return total, actual


# ------------------------------------------------------------- git plumbing
def _closed_run(cwd, *args: str, input=None, timeout=None):
    try:
        return closed_git.run(
            cwd, *args, input=input,
            timeout=GIT_TIMEOUT_SEC if timeout is None else timeout)
    except (closed_git.GitRefused, OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"platform Git custody Git operation unavailable: {type(exc).__name__}") from exc


def _checked(result, what: str) -> str:
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        tail = lines[-1][:300] if lines else f"exit {result.returncode}"
        raise StateConflict(f"platform Git custody {what} failed: {tail}")
    return result.stdout


# --------------------------------------------------------- admission store
@dataclass
class CustodyIntake:
    """One live intake holding its quarantine flock until cleanup."""

    store: object
    intake_id: str
    project_id: str
    commit_sha: str
    kind: str
    descriptor: dict
    descriptor_kind: str
    base_commit_sha: str | None
    pin_id: str | None
    pin_ref_name: str | None
    quarantine_path: Path
    bundle_copy_path: Path
    root: Path
    source_size: int
    source_sha256: str
    expected_tree_sha: str | None = None
    copy_identity: tuple[int, int, int, int] | None = None
    tree_sha: str | None = None
    closure_sha256: str | None = None
    source_prereqs: tuple[str, ...] = ()
    verification: dict | None = None
    repair_source_repo: Path | None = None
    repair_source_complete: bool = False
    _lock_fd: int | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    def _release_lock_fd(self) -> None:
        fd = self._lock_fd
        self._lock_fd = None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _require_enabled(operation: str) -> None:
    custody._require_enabled(operation)


@contextmanager
def _quarantine_staging_lock(base: Path, *, exclusive: bool, blocking: bool = True):
    """Flock the root lock file shared by staging creators and the sweeper.

    Creators hold a shared lock across temp-directory creation, lock-file
    creation and the atomic rename that publishes the final intake path; the
    sweeper takes a nonblocking exclusive lock before it may remove a temp-named
    staging directory. While a creator is inside that window the sweeper cannot
    acquire the exclusive lock and leaves the temp directory untouched, closing
    every mkdir-to-lock race. The persistent root lock inode is shared with
    first-time repository initialization and is never unlinked, so two
    processes can never hold locks on different inodes.
    """
    path = Path(base) / custody.ROOT_LOCK_FILENAME
    try:
        fd = os.open(
            path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError as exc:
        raise StateConflict("custody quarantine staging lock is unavailable") from exc
    locked = False
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise StateConflict("custody quarantine staging lock is unavailable") from exc
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as exc:
            if blocking:
                raise StateConflict("custody quarantine staging lock is unavailable") from exc
            yield None
            return
        locked = True
        yield fd
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _create_intake_lock_file(directory: Path) -> int:
    lock_path = Path(directory) / INTAKE_LOCK_FILENAME
    fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _acquire_intake_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise StateConflict("custody intake quarantine lock is already held") from exc


def _discard_unpublished_quarantine(temp_dir: Path | None,
                                    lock_fd: int | None) -> None:
    """Best-effort removal of an unpublished staging directory and its lock."""
    try:
        if temp_dir is not None and os.path.lexists(temp_dir):
            try:
                _remove_quarantine_dir(temp_dir)
            except Exception:
                # The unpublished staging dir is already excluded from the
                # sweeper by the staging lock; remove it directly if the
                # tombstone rename itself failed.
                try:
                    _clear_tombstone(temp_dir)
                except Exception:
                    pass
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def _create_quarantine_dir(intake_id: str, root):
    """Stage a locked quarantine directory and publish it atomically.

    The directory is built under a private temporary name, its ``intake.lock``
    is created and exclusively flocked, and only then is it renamed to the
    final ``quarantine/<intake_id>`` path. A concurrent sweeper therefore never
    observes an unlocked final intake directory: a temp-named directory is
    guarded by :func:`_quarantine_staging_lock`, and the final path appears only
    with a live flock already held.
    """
    base = custody.ensure_custody_root(root)
    qroot = base / QUARANTINE_DIRNAME
    if os.path.lexists(qroot):
        base_q = custody._private_directory(qroot, label="quarantine root")
    else:
        try:
            os.mkdir(qroot, 0o700)
        except FileExistsError:
            pass
        base_q = custody._private_directory(qroot, label="quarantine root")
    qdir = base_q / intake_id
    if os.path.lexists(qdir):
        raise StateConflict("custody quarantine directory already exists")
    temp_dir: Path | None = None
    lock_fd: int | None = None
    published = False
    with _quarantine_staging_lock(base, exclusive=False, blocking=True):
        try:
            for _ in range(16):
                candidate = base_q / (TEMP_QUARANTINE_PREFIX + secrets.token_hex(16))
                if os.path.lexists(candidate):
                    continue
                try:
                    os.mkdir(candidate, 0o700)
                except FileExistsError:
                    continue
                temp_dir = candidate
                break
            if temp_dir is None:  # pragma: no cover - random collision exhaustion
                raise StateConflict("custody quarantine directory could not be staged")
            custody._private_directory(temp_dir, label="quarantine staging directory")
            lock_fd = _create_intake_lock_file(temp_dir)
            _acquire_intake_lock(lock_fd)
            if os.path.lexists(qdir):
                raise StateConflict("custody quarantine directory already exists")
            try:
                os.rename(temp_dir, qdir)
            except OSError as exc:
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR):
                    raise StateConflict(
                        "custody quarantine directory already exists") from exc
                raise StateConflict(
                    "custody quarantine directory could not be published") from exc
            published = True
            temp_dir = None
            result = (base, qdir, lock_fd)
            lock_fd = None
            return result
        finally:
            if not published:
                _discard_unpublished_quarantine(temp_dir, lock_fd)


def _is_tombstone_name(name: str) -> bool:
    return (isinstance(name, str) and name.startswith(TOMBSTONE_PREFIX)
            and _SAFE_COMPONENT_RE.fullmatch(name) is not None)


def _is_temp_quarantine_name(name: str) -> bool:
    return (isinstance(name, str) and name.startswith(TEMP_QUARANTINE_PREFIX)
            and _SAFE_COMPONENT_RE.fullmatch(name) is not None)


def _clear_tombstone(tombstone: Path) -> None:
    """Delete tombstone contents with the intake lock file unlinked last."""
    try:
        with os.scandir(tombstone) as iterator:
            entries = list(iterator)
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.name == INTAKE_LOCK_FILENAME:
            continue
        entry_path = Path(entry.path)
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry_path)
            else:
                os.unlink(entry_path)
        except FileNotFoundError:
            pass
    lock_path = tombstone / INTAKE_LOCK_FILENAME
    try:
        lock_stat = os.lstat(lock_path)
        if stat.S_ISDIR(lock_stat.st_mode) and not stat.S_ISLNK(lock_stat.st_mode):
            shutil.rmtree(lock_path)
        else:
            os.unlink(lock_path)
    except FileNotFoundError:
        pass
    try:
        os.rmdir(tombstone)
    except FileNotFoundError:
        pass


def _remove_quarantine_dir(path: Path) -> bool:
    """Race-safe, idempotent quarantine removal via unique tombstone rename.

    The directory is renamed atomically out of the live intake namespace while
    the caller holds the intake lock fd; its contents are deleted with the lock
    file last, and the final tombstone directory is removed. A concurrent
    sweeper either sees the live lock on the tombstone and skips it or cleans a
    dead tombstone without creating a lock file in it.
    """
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StateConflict("custody quarantine path is not a private directory")
    parent = path.parent
    tombstone = None
    for _ in range(16):
        candidate = parent / (TOMBSTONE_PREFIX + secrets.token_hex(16))
        if os.path.lexists(candidate):
            continue
        try:
            os.rename(path, candidate)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                continue
            raise
        tombstone = candidate
        break
    if tombstone is None:  # pragma: no cover - random collision exhaustion
        raise StateConflict("custody quarantine tombstone could not be allocated")
    _clear_tombstone(tombstone)
    return True


def _insert_admission_rows(store, *, intake_id: str, project_id: str, commit_sha: str,
                           base_commit_sha: str | None, kind: str,
                           quarantine_path: Path, pin_id: str | None) -> None:
    stamp = now()
    with store.transaction(write=True) as conn:
        if base_commit_sha is not None:
            base_row = conn.execute(
                "SELECT 1 FROM state_git_custody WHERE project_id=? AND commit_sha=? "
                "AND state='present'", (project_id, base_commit_sha)).fetchone()
            if base_row is None:
                raise StateConflict(BASE_REFUSAL_MESSAGE)
        if _commit_released(conn, project_id, commit_sha):
            raise StateConflict(_released_message(commit_sha))
        # Plain INSERT only (never INSERT OR REPLACE): triggers make rows insert-once.
        conn.execute(
            "INSERT INTO state_git_custody_intake(intake_id,project_id,commit_sha,"
            "base_commit_sha,kind,state,quarantine_path,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'fetching',?,?,?)",
            (intake_id, project_id, commit_sha, base_commit_sha, kind,
             str(quarantine_path), stamp, stamp))
        if pin_id is not None:
            ref_name = custody.pin_ref(pin_id, base_commit_sha)
            conn.execute(
                "INSERT INTO state_git_custody_pins(pin_id,project_id,base_commit_sha,"
                "ref_name,intake_id,created_at) VALUES(?,?,?,?,?,?)",
                (pin_id, project_id, base_commit_sha, ref_name, intake_id, stamp))


@contextmanager
def _exclusive_verified_repo(project_id: str, root):
    """Acquire the exclusive project repo lock, verify, then permit writes.

    Reviewer follow-up 3: every write path calls verified_project_repo() after
    acquiring the exclusive lock and before the first mutation.
    """
    repo_path = custody.project_repo_path(project_id, root)
    if not os.path.lexists(repo_path):
        raise StateConflict("platform Git custody project repository is missing")
    with custody.exclusive_repo_lock(repo_path):
        verified = custody.verified_project_repo(project_id, root)
        yield verified


def _ensure_pin_ref_locked(repo: Path, pin_id: str, base_commit_sha: str) -> tuple[str, bool]:
    ref_name = custody.pin_ref(pin_id, base_commit_sha)
    created = custody.ensure_ref(repo, ref_name, base_commit_sha)
    return ref_name, created


def _delete_pin_ref(project_id: str, root, pin_id: str, base_commit_sha: str) -> bool:
    ref_name = custody.pin_ref(pin_id, base_commit_sha)
    repo_path = custody.project_repo_path(project_id, root)
    if not os.path.lexists(repo_path):
        return False
    with _exclusive_verified_repo(project_id, root) as repo:
        return custody.delete_ref_if_present(
            repo, ref_name, expected_target=base_commit_sha)


def _abort_admission_quarantine(lock_fd: int | None, qdir: Path) -> None:
    # Hold the quarantine flock until the directory is removed; only then
    # release the kernel lock.
    try:
        _remove_quarantine_dir(qdir)
    except Exception:
        pass
    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _pin_ref_confirmed_absent(intake: CustodyIntake) -> bool:
    """Whether the intake's pin ref is provably absent after a delete failure.

    Only a clean ref lookup proving absence permits dropping the pin/intake
    rows.  Any lookup error is treated as "may still exist" so the rows stay
    recovery-visible.
    """
    try:
        ref_name = custody.pin_ref(intake.pin_id, intake.base_commit_sha)
        repo_path = custody.project_repo_path(intake.project_id, intake.root)
        if not os.path.lexists(repo_path):
            return True
        return custody.ref_value(repo_path, ref_name) is None
    except Exception:
        return False


def _rollback_admission(store, intake: CustodyIntake) -> None:
    """Undo a failed admission: delete the pin ref before rows/quarantine.

    If the pin ref cannot be deleted (and is not provably absent), the pin row
    and an abandoned intake row are kept so dead-intake sweep can retry and
    remove the ref before its rows.
    """
    pin_ref_cleared = True
    if intake.pin_id and intake.base_commit_sha:
        try:
            _delete_pin_ref(intake.project_id, intake.root, intake.pin_id,
                            intake.base_commit_sha)
        except Exception:
            pin_ref_cleared = _pin_ref_confirmed_absent(intake)
    if pin_ref_cleared:
        try:
            with store.transaction(write=True) as conn:
                conn.execute("DELETE FROM state_git_custody_pins WHERE intake_id=?",
                             (intake.intake_id,))
                conn.execute("DELETE FROM state_git_custody_intake WHERE intake_id=?",
                             (intake.intake_id,))
        except Exception:
            pass
    else:
        try:
            with store.transaction(write=True) as conn:
                conn.execute(
                    "UPDATE state_git_custody_intake SET state='abandoned', "
                    "updated_at=? WHERE intake_id=? AND state<>'committed'",
                    (now(), intake.intake_id))
        except Exception:
            pass
    try:
        _remove_quarantine_dir(intake.quarantine_path)
    except Exception:
        pass
    intake._release_lock_fd()
    intake._closed = True


def admit_intake(store, *, project_id: str, commit_sha: str, descriptor: dict,
                 expected_tree: str | None = None, root=None, kind: str | None = None,
                 free_floor=None, normalize_no_prereq_delta: bool = False):
    """Admission (design 3.2 step 1-2): validate, copy, insert rows, pin base.

    No SQLite write lock is held across hashing, quarantine work or Git: the
    source is copied before the short admission write transaction, and the pin
    ref is created after that transaction has committed.

    When ``normalize_no_prereq_delta`` is true (the writer switch path), a
    delta descriptor is classified against the authenticated quarantine copy
    rather than the producer source path: a bundle whose copied header has no
    prerequisite line is admitted as the full descriptor it actually is after
    the declared base preflight has passed.
    """
    _require_enabled("custody intake admission")
    project_id = _require_project_id(project_id)
    commit_sha = _require_commit(commit_sha, "candidate commit")
    if expected_tree is not None:
        expected_tree = _require_commit(expected_tree, "expected tree")
    shaped = _descriptor_shape(descriptor)
    is_delta = shaped["kind"] == "delta"

    # 1. Read-only checks: uniform base resolution, released refusal, kind.
    with store.transaction() as conn:
        base = _resolve_base_conn(conn, project_id, shaped["base_commit"]) if is_delta else None
        if _commit_released(conn, project_id, commit_sha):
            raise StateConflict(_released_message(commit_sha))
        present_row = conn.execute(
            "SELECT 1 FROM state_git_custody WHERE project_id=? AND commit_sha=? "
            "AND state='present'", (project_id, commit_sha)).fetchone()
        artifact_row = conn.execute(
            "SELECT 1 FROM state_git_artifacts WHERE commit_sha=?",
            (commit_sha,)).fetchone()
    if not normalize_no_prereq_delta:
        if kind is None:
            if present_row is not None:
                kind = "repair"
            elif is_delta:
                kind = "delta"
            else:
                kind = "bootstrap"
        kind = _validate_kind(kind, is_delta=is_delta,
                              present_custody=present_row is not None,
                              has_artifact=artifact_row is not None)

    # 2. Source validation: regular no-follow file and shared MAX_BUNDLE_BYTES.
    fd, st = _open_source_bundle(shaped["path"])
    try:
        if st.st_size > MAX_BUNDLE_BYTES:
            has_present = True if is_delta else _project_has_present_base(store, project_id)
            raise StateConflict(_overcap_message(
                has_present_base=has_present, cap=MAX_BUNDLE_BYTES))
        # Pre-copy disk check (3x source size plus the floor) before creating
        # quarantine, copying bytes, writing rows or touching Git.
        probe = _free_space_probe_path(_root_path(root))
        _require_free_space(probe, 3 * st.st_size, floor_override=free_floor)
        intake_id = "intake-" + secrets.token_hex(16)
        pin_id = intake_id if base is not None else None
        # 3. Create the private quarantine directory and hold its exclusive flock
        #    from before row insertion until cleanup.
        base_root, qdir, lock_fd = _create_quarantine_dir(intake_id, root)
    except BaseException:
        os.close(fd)
        raise

    # 4. Stream-copy the source once into quarantine (bounded chunks, sha256).
    copy_path = qdir / BUNDLE_COPY_NAME
    try:
        copied_size, copied_sha = _stream_copy_source(
            fd, copy_path, st.st_size, shaped["sha256"])
        after = os.fstat(fd)
        if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise StateConflict("Git bundle source changed while it was being copied")
        copy_st = os.lstat(copy_path)
        if not stat.S_ISREG(copy_st.st_mode) or stat.S_ISLNK(copy_st.st_mode):
            raise StateConflict("Git bundle quarantine copy must be a regular file")
        copy_identity = (copy_st.st_dev, copy_st.st_ino, copy_st.st_size,
                         copy_st.st_mtime_ns)
    except BaseException:
        _abort_admission_quarantine(lock_fd, qdir)
        raise
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if normalize_no_prereq_delta:
        try:
            if is_delta:
                header = parse_bundle_header(copy_path)
                if not header["prereqs"]:
                    is_delta = False
                    base = None
                    shaped = {"kind": "full", "path": shaped["path"],
                              "sha256": shaped["sha256"], "base_commit": None}
                    pin_id = None
            if kind is None:
                if present_row is not None:
                    kind = "repair"
                elif is_delta:
                    kind = "delta"
                else:
                    kind = "bootstrap"
            kind = _validate_kind(kind, is_delta=is_delta,
                                  present_custody=present_row is not None,
                                  has_artifact=artifact_row is not None)
        except BaseException:
            _abort_admission_quarantine(lock_fd, qdir)
            raise

    intake = CustodyIntake(
        store=store, intake_id=intake_id, project_id=project_id,
        commit_sha=commit_sha, kind=kind,
        descriptor={"path": shaped["path"], "sha256": shaped["sha256"],
                    **({"base_commit": shaped["base_commit"]} if is_delta else {})},
        descriptor_kind=shaped["kind"], base_commit_sha=base,
        pin_id=pin_id,
        pin_ref_name=(custody.pin_ref(pin_id, base) if pin_id is not None else None),
        quarantine_path=qdir, bundle_copy_path=copy_path, root=base_root,
        source_size=copied_size, source_sha256=copied_sha,
        expected_tree_sha=expected_tree, copy_identity=copy_identity,
        _lock_fd=lock_fd)

    # 5. Short write transaction: fetching intake row + base pin row, atomically.
    try:
        _insert_admission_rows(
            store, intake_id=intake_id, project_id=project_id,
            commit_sha=commit_sha, base_commit_sha=base, kind=kind,
            quarantine_path=qdir, pin_id=pin_id)
    except BaseException:
        _abort_admission_quarantine(lock_fd, qdir)
        intake._lock_fd = None
        intake._closed = True
        raise

    # 6. Pin ref under the exclusive project repository lock.
    if base is not None:
        try:
            custody.init_project_repo(project_id, base_root)
            with _exclusive_verified_repo(project_id, base_root) as repo:
                _ensure_pin_ref_locked(repo, pin_id, base)
        except BaseException:
            _rollback_admission(store, intake)
            raise
    return intake


# ----------------------------------------------------------- bundle header
def parse_bundle_header(path) -> dict:
    """Parse and validate the bounded v2 bundle header from a copied file.

    Returns ``{"prereqs": tuple[str, ...], "heads": tuple[(oid, ref), ...]}``.
    Reads only the header block (bounded line/header size), never the whole
    bundle file into memory.  Header lines are parsed as bytes: prerequisite
    subjects and ref names are human-readable bytes that need not be ASCII,
    while OID prefixes are still validated as 40 lowercase hexadecimal.
    """
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise StateConflict("Git bundle copy is unreadable") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("Git bundle copy must be a regular file")
        fh = os.fdopen(fd, "rb", buffering=4096)
        fd = -1
        with fh:
            first = fh.readline(HEADER_LINE_MAX + 1)
            if (len(first) > HEADER_LINE_MAX or first != b"# v2 git bundle\n"):
                raise StateConflict("Git bundle header must be a standard v2 bundle")
            total = len(first)
            prereqs: list[str] = []
            heads: list[tuple[str, str]] = []
            while True:
                line = fh.readline(HEADER_LINE_MAX + 1)
                if not line:
                    raise StateConflict("Git bundle header is truncated")
                total += len(line)
                if total > HEADER_MAX_BYTES:
                    raise StateConflict("Git bundle header is too large")
                if len(line) > HEADER_LINE_MAX:
                    raise StateConflict("Git bundle header line is too large")
                if not line.endswith(b"\n"):
                    raise StateConflict("Git bundle header is malformed")
                if line == b"\n":
                    break
                content = line[:-1]
                if b"\r" in content:
                    raise StateConflict("Git bundle header is malformed")
                if content.startswith(b"@"):
                    raise StateConflict(
                        "Git bundle header contains a refused shallow/graft/alternates marker")
                if content.startswith(b"-"):
                    oid_raw = content[1:].split(b" ", 1)[0]
                    try:
                        oid = oid_raw.decode("ascii")
                    except UnicodeDecodeError as exc:
                        raise StateConflict(
                            "Git bundle prerequisite line is malformed") from exc
                    if not _COMMIT_RE.fullmatch(oid):
                        raise StateConflict("Git bundle prerequisite line is malformed")
                    prereqs.append(oid)
                    continue
                if content[40:41] == b" ":
                    oid_raw = content[:40]
                    try:
                        oid = oid_raw.decode("ascii")
                    except UnicodeDecodeError:
                        oid = None
                    if oid is not None and _COMMIT_RE.fullmatch(oid):
                        ref_raw = content[41:]
                        if (not ref_raw or b".." in ref_raw
                                or any(byte in b" \t\n\r\v\f" for byte in ref_raw)):
                            raise StateConflict("Git bundle head line is malformed")
                        ref = ref_raw.decode("utf-8", errors="surrogateescape")
                        heads.append((oid, ref))
                        continue
                lowered = content.lower()
                if any(marker in lowered for marker in (b"shallow", b"graft", b"alternate")):
                    raise StateConflict(
                        "Git bundle header contains a refused shallow/graft/alternates marker")
                raise StateConflict("Git bundle header is malformed")
        return {"prereqs": tuple(prereqs), "heads": tuple(heads)}
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass


def _validate_bundle_header(header: dict, *, commit_sha: str, is_delta: bool) -> tuple[str, ...]:
    heads = header["heads"]
    if len(heads) != 1:
        raise StateConflict(
            "Git bundle header must contain exactly one head matching the candidate")
    oid, _refname = heads[0]
    if oid != commit_sha:
        raise StateConflict("Git bundle head does not match the reported candidate commit")
    prereqs = header["prereqs"]
    if is_delta:
        if not prereqs:
            raise StateConflict(
                "a delta descriptor bundle must carry at least one prerequisite line")
    elif prereqs:
        raise StateConflict(
            "a full bundle descriptor cannot carry prerequisite lines; deliver a "
            "delta descriptor with a declared base_commit")
    return prereqs


def _project_prereq_check(repo: Path, prereqs: tuple[str, ...], base_commit: str) -> None:
    for prereq in prereqs:
        present = _closed_run(repo, "rev-parse", "--verify", "--quiet",
                              prereq + "^{commit}")
        if present.returncode != 0 or present.stdout.strip() != prereq:
            raise StateConflict(
                "Git bundle prerequisite is not present in the project repository")
        ancestor = _closed_run(repo, "merge-base", "--is-ancestor", prereq, base_commit)
        if ancestor.returncode == 1:
            raise StateConflict(
                "Git bundle prerequisite is outside the declared base ancestry")
        if ancestor.returncode != 0:
            raise StateConflict("Git bundle prerequisite ancestry check failed")


# ------------------------------------------------------- quarantine repo
def _create_quarantine_repo(qrepo: Path, project_repo: Path, hooks: Path) -> None:
    try:
        init = closed_git.run(qrepo.parent, "init", "--bare", "--quiet", "--template=",
                              str(qrepo), timeout=GIT_TIMEOUT_SEC)
    except (closed_git.GitRefused, OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"platform Git custody quarantine repository init unavailable: "
            f"{type(exc).__name__}") from exc
    _checked(init, "quarantine repository init")
    os.chmod(qrepo, 0o700)
    if not os.path.lexists(hooks):
        os.mkdir(hooks, 0o700)
    custody._private_directory(hooks, label="quarantine hooks directory")
    if any(hooks.iterdir()):
        raise StateConflict("quarantine hooks directory is not empty")
    # Remove any inert sample hooks if a template ever wrote them.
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
        _write_all(alt_fd, content)
        os.fsync(alt_fd)
    finally:
        os.close(alt_fd)
    _verify_quarantine_repo(qrepo, project_repo, hooks)


def _verify_quarantine_repo(qrepo: Path, project_repo: Path, hooks: Path | None = None) -> None:
    root = custody._private_directory(Path(qrepo), label="quarantine repository")
    if hooks is None:
        hooks = root / QUARANTINE_HOOKS_DIRNAME
    custody._private_directory(hooks, label="quarantine hooks directory")
    if any(hooks.iterdir()):
        raise StateConflict("platform Git custody quarantine hooks directory is not empty")
    for relative in ("objects/info/http-alternates", "shallow", "info/grafts"):
        if os.path.lexists(root / relative):
            raise StateConflict(
                f"platform Git custody quarantine repository must not contain {relative}")
    if os.path.lexists(root / "refs" / "replace"):
        raise StateConflict(
            "platform Git custody quarantine repository must not contain replace refs")
    refs = _closed_run(root, "show-ref")
    if refs.returncode not in (0, 1):
        raise StateConflict("platform Git custody quarantine ref listing failed")
    for line in refs.stdout.splitlines():
        name = line.partition(" ")[2].strip()
        if name.startswith("refs/replace/"):
            raise StateConflict(
                "platform Git custody quarantine repository must not contain replace refs")
    if _checked(_closed_run(root, "rev-parse", "--is-bare-repository"),
                "quarantine bare repository check").strip() != "true":
        raise StateConflict("platform Git custody quarantine repository is not bare")
    alternates = root / "objects" / "info" / "alternates"
    try:
        alt_st = os.lstat(alternates)
    except FileNotFoundError as exc:
        raise StateConflict("quarantine repository alternate is missing") from exc
    if not stat.S_ISREG(alt_st.st_mode) or stat.S_ISLNK(alt_st.st_mode):
        raise StateConflict("quarantine repository alternate must be a regular file")
    try:
        alt_fd = os.open(alternates, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise StateConflict("quarantine repository alternate is unreadable") from exc
    try:
        raw_alt = os.read(alt_fd, 4096)
    finally:
        os.close(alt_fd)
    expected_alt = (str(Path(os.path.abspath(str(project_repo))) / "objects") + "\n").encode("utf-8")
    if raw_alt != expected_alt:
        raise StateConflict(
            "quarantine repository alternate must be exactly its own project repository")
    names = custody._config_names(root)
    for name in names:
        lowered = name.lower()
        if (lowered.startswith(("remote.", "include.", "includeif.", "url."))
                or lowered in {"core.worktree", "core.alternaterefscommand"}):
            raise StateConflict(
                f"quarantine repository has forbidden config: {name}")
    expected = [*custody._REPO_CONFIG, ("core.hooksPath", str(hooks))]
    for key, value in expected:
        values = custody._config_values(root, key)
        if len(values) != 1 or values[0] != value:
            raise StateConflict(
                f"quarantine repository config {key} is not exact")
    if custody._config_values(root, "core.bare") != ["true"]:
        raise StateConflict("quarantine repository core.bare is not true")


def _fetch_bundle_into_quarantine(qrepo: Path, bundle_copy: Path, commit: str) -> None:
    profile = ("file", ("protocol.file.allow=always",))
    try:
        with closed_git.repo_lock(qrepo):
            closed_git.transport(
                qrepo, "fetch", "--no-tags", "--no-recurse-submodules",
                "--no-write-fetch-head", str(bundle_copy),
                f"{commit}:{SCRATCH_REF}", profile=profile, timeout=GIT_TIMEOUT_SEC)
    except (RuntimeError, closed_git.GitRefused, OSError,
            subprocess.TimeoutExpired) as exc:
        lines = str(exc).strip().splitlines()
        tail = lines[-1][:300] if lines else type(exc).__name__
        raise StateConflict(f"platform Git custody bundle fetch failed: {tail}") from exc


def _run_git_with_files(cwd, args, *, stdin_path=None, stdout_path=None,
                        capture=False, text=True):
    """Run one Git plumbing command under closed_env() with file-backed pipes.

    Bundle packs and pack-objects streams can be hundreds of MiB; they go
    through temporary files or real file descriptors rather than Python memory.
    """
    argv = [custody._GIT, "--no-pager", "--no-replace-objects",
            "-C", str(cwd), *[str(a) for a in args]]
    stdin_fh = stdout_fh = None
    kwargs = {"stderr": subprocess.PIPE, "env": closed_git.closed_env(),
              "timeout": GIT_TIMEOUT_SEC}
    try:
        if stdin_path is not None:
            stdin_fh = open(stdin_path, "rb")
            kwargs["stdin"] = stdin_fh
        if stdout_path is not None:
            stdout_fh = open(stdout_path, "wb")
            kwargs["stdout"] = stdout_fh
        if capture:
            kwargs["stdout"] = subprocess.PIPE
            if text:
                kwargs["text"] = True
                kwargs["encoding"] = "utf-8"
                kwargs["errors"] = "replace"
        return subprocess.run(argv, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"platform Git custody Git operation unavailable: {type(exc).__name__}") from exc
    finally:
        if stdin_fh is not None:
            stdin_fh.close()
        if stdout_fh is not None:
            stdout_fh.close()


def _bundle_pack_offset(bundle_path: Path) -> int:
    """Offset of the PACK stream after the validated v2 bundle header."""
    try:
        fh = open(bundle_path, "rb")
    except OSError as exc:
        raise StateConflict("Git bundle quarantine copy is unreadable") from exc
    with fh:
        first = fh.readline(HEADER_LINE_MAX + 1)
        if (len(first) > HEADER_LINE_MAX or first != b"# v2 git bundle\n"):
            raise StateConflict("Git bundle header must be a standard v2 bundle")
        total = len(first)
        while True:
            line = fh.readline(HEADER_LINE_MAX + 1)
            if not line:
                raise StateConflict("Git bundle header is truncated")
            total += len(line)
            if total > HEADER_MAX_BYTES:
                raise StateConflict("Git bundle header is too large")
            if len(line) > HEADER_LINE_MAX:
                raise StateConflict("Git bundle header line is too large")
            if not line.endswith(b"\n"):
                raise StateConflict("Git bundle header is malformed")
            if line == b"\n":
                break
            content = line[:-1]
            if b"\r" in content:
                raise StateConflict("Git bundle header is malformed")
        return fh.tell()


def _create_repair_source(intake: CustodyIntake) -> Path:
    """Index the admitted bundle's pack into a standalone quarantine repository.

    Unlike the ordinary quarantine repository this one has NO alternate to the
    project repository: every byte it contains comes from the admitted bundle
    copy, so a repair re-delivery can be verified and used as a pack-replacement
    source even when the project repository's pack/object content is corrupt.
    """
    path = intake.quarantine_path / REPAIR_SOURCE_REPO_DIRNAME
    if os.path.lexists(path):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            os.unlink(path)
    custody._init_bare_repo(path)
    os.chmod(path, 0o700)
    offset = _bundle_pack_offset(intake.bundle_copy_path)
    with open(intake.bundle_copy_path, "rb") as branch:
        branch.seek(offset)
        try:
            finished = subprocess.run(
                [custody._GIT, "--no-pager", "--no-replace-objects",
                 "-C", str(path), "index-pack", "--stdin", "--fix-thin"],
                stdin=branch, capture_output=True, env=closed_git.closed_env(),
                timeout=GIT_TIMEOUT_SEC, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StateConflict(
                "repair re-delivery bundle pack could not be indexed: "
                f"{type(exc).__name__}") from exc
    if finished.returncode != 0:
        detail = (finished.stderr or finished.stdout or b"").decode(
            "utf-8", "replace").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {finished.returncode}"
        raise StateConflict(
            f"repair re-delivery bundle pack could not be indexed: {tail}")
    return path


def _local_object_ids(repo: Path) -> set[str]:
    """Object ids physically stored in one repository's own object store."""
    ids: set[str] = set()
    objects = repo / "objects"
    if not objects.is_dir():
        return ids
    for entry in objects.iterdir():
        if (len(entry.name) != 2 or entry.is_symlink()
                or not entry.is_dir()
                or any(ch not in "0123456789abcdef" for ch in entry.name)):
            continue
        for child in entry.iterdir():
            if (child.is_file() and not child.is_symlink()
                    and len(child.name) == 38
                    and all(ch in "0123456789abcdef" for ch in child.name)):
                ids.add(entry.name + child.name)
    pack_dir = objects / "pack"
    if pack_dir.is_dir():
        for idx in sorted(pack_dir.glob("*.idx")):
            result = _run_git_with_files(
                repo, ["show-index"], stdin_path=idx, capture=True, text=True)
            if result.returncode != 0:
                raise StateConflict(
                    "platform Git custody pack index is unreadable: "
                    + _checked(result, "pack index read"))
            for line in (result.stdout or "").splitlines():
                fields = line.split()
                if len(fields) >= 2 and _COMMIT_RE.fullmatch(fields[1]):
                    ids.add(fields[1])
                elif line.strip():
                    raise StateConflict(
                        "platform Git custody pack index listing is malformed")
    return ids


def _scan_objects_segment(repo: Path, oids: list[str],
                          expected: dict[str, tuple[str, int]] | None = None):
    """Read and hash-verify a prefix of ``oids`` with one cat-file --batch.

    Returns ``(valid, failure)`` where ``valid`` maps oid -> (type, size) for
    every object verified before the first failure and ``failure`` is None or
    ``(oid, reason)``.  Corrupt packs make Git's ``cat-file --batch`` exit
    early; the caller restarts after the failed oid, so one corrupt object does
    not hide other corrupt objects in the same closure.
    """
    if not oids:
        return {}, None
    git = custody._GIT
    env = closed_git.closed_env()
    argv = [git, "--no-pager", "--no-replace-objects", "-C", str(repo),
            "cat-file", "--batch"]
    with tempfile.TemporaryFile() as listing, \
            tempfile.TemporaryFile() as err_file:
        for oid in oids:
            listing.write(oid.encode("ascii") + b"\n")
        listing.seek(0)
        process = subprocess.Popen(
            argv, stdin=listing, stdout=subprocess.PIPE, stderr=err_file, env=env)
        timed_out: list[bool] = []
        lock = threading.Lock()

        def expire():
            with lock:
                timed_out.append(True)
            try:
                process.kill()
            except OSError:
                pass

        timer = threading.Timer(GIT_TIMEOUT_SEC, expire)
        timer.daemon = True
        timer.start()
        valid: dict[str, tuple[str, int]] = {}
        failure = None
        returncode = None
        try:
            for oid in oids:
                header = process.stdout.readline(4097)
                if not header or len(header) > 4096:
                    failure = (oid, f"object {oid} is missing or corrupt")
                    break
                line = header.decode("ascii", "replace").rstrip("\n")
                fields = line.split(" ")
                if len(fields) == 2 and fields[0] == oid and fields[1] == "missing":
                    failure = (oid, f"object {oid} is missing or corrupt")
                    break
                if (len(fields) != 3 or fields[0] != oid
                        or fields[1] not in ("commit", "tree", "blob")
                        or not fields[2].isdigit()):
                    failure = (oid, f"object {oid} is missing or corrupt")
                    break
                kind = fields[1]
                size = int(fields[2])
                if expected is not None:
                    expected_kind, expected_size = expected[oid]
                    if kind != expected_kind or size != expected_size:
                        failure = (oid, f"object {oid} is missing or corrupt")
                        break
                digest = hashlib.sha1()
                digest.update(f"{kind} {size}\0".encode("ascii"))
                remaining = size
                truncated = False
                while remaining > 0:
                    chunk = process.stdout.read(min(COPY_CHUNK_BYTES, remaining))
                    if not chunk:
                        truncated = True
                        break
                    digest.update(chunk)
                    remaining -= len(chunk)
                if truncated:
                    failure = (
                        oid, f"object {oid} is missing or corrupt (truncated content)")
                    break
                if process.stdout.read(1) != b"\n":
                    failure = (
                        oid, f"object {oid} is missing or corrupt (malformed separator)")
                    break
                if digest.hexdigest() != oid:
                    failure = (oid, f"object {oid} is corrupt (object hash mismatch)")
                    break
                valid[oid] = (kind, size)
            if failure is None and process.stdout.read(1):
                failure = (
                    oids[-1], "unexpected trailing closure object output")
        except Exception as exc:  # noqa: BLE001 - report as an unreadable object
            current = oids[len(valid)] if len(valid) < len(oids) else oids[-1]
            failure = (current, f"closure object read failed: {type(exc).__name__}")
        finally:
            timer.cancel()
            if failure is not None:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.stdout.close()
            except OSError:
                pass
            try:
                returncode = process.wait(timeout=10)
            except Exception:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    returncode = process.wait(timeout=5)
                except Exception:
                    returncode = -1
        if timed_out:
            raise StateConflict(
                "platform Git custody closure content verification exceeded "
                f"{GIT_TIMEOUT_SEC}s")
        if failure is not None and returncode not in (0, None):
            # Keep the object-level failure reason; the stderr tail only helps
            # when Git exited before emitting any object header.
            if len(valid) == 0:
                err_file.seek(0)
                detail = err_file.read(4096).decode("utf-8", "replace").strip()
                if detail:
                    failure = (failure[0], f"{failure[1]} ({detail[-200:]})")
        return valid, failure


def _scan_objects(repo: Path, oids, *,
                  expected: dict[str, tuple[str, int]] | None = None):
    """Hash-verify every oid; return ``(valid_metadata, failures)``."""
    ordered = list(oids)
    valid: dict[str, tuple[str, int]] = {}
    failures: dict[str, str] = {}
    remaining = ordered
    while remaining:
        segment_valid, failure = _scan_objects_segment(repo, remaining, expected)
        valid.update(segment_valid)
        if failure is None:
            break
        failed_oid, reason = failure
        failures[failed_oid] = reason
        if failed_oid not in remaining:
            break
        index = remaining.index(failed_oid)
        remaining = remaining[index + 1:]
    return valid, failures


def _closure_content_failures(repo: Path, closure: dict[str, tuple[str, int]]):
    if not isinstance(closure, dict) or not closure:
        raise StateConflict(
            "platform Git custody closure content verification has no objects")
    _valid, failures = _scan_objects(repo, sorted(closure), expected=closure)
    return [(oid, failures[oid]) for oid in sorted(closure) if oid in failures]


def _closure_missing(repo: Path, commit: str) -> None:
    result = _closed_run(repo, "rev-list", "--objects", "--missing=print",
                         "--no-object-names", commit)
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        tail = lines[-1][:300] if lines else f"exit {result.returncode}"
        raise StateConflict(
            f"platform Git custody closure reachability check failed: {tail}")
    missing = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("?"):
            missing.append(line[1:].strip())
        elif not _COMMIT_RE.fullmatch(line):
            raise StateConflict("platform Git custody closure listing is malformed")
    if missing:
        raise StateConflict(
            f"platform Git custody closure has {len(missing)} missing object(s)")


def _verify_commit_tree(repo: Path, commit: str, tree: str) -> None:
    resolved = _closed_run(repo, "rev-parse", "--verify", "--quiet", commit + "^{commit}")
    if resolved.returncode != 0 or resolved.stdout.strip() != commit:
        raise StateConflict("candidate commit is not present as a commit object")
    tree_result = _closed_run(repo, "rev-parse", "--verify", "--quiet", commit + "^{tree}")
    actual = tree_result.stdout.strip()
    if tree_result.returncode != 0 or not _COMMIT_RE.fullmatch(actual):
        raise StateConflict("candidate tree is not present")
    if actual != tree:
        raise StateConflict("candidate commit tree does not match the verified tree")


# --------------------------------------------------------------- verify
def _verify_copy_identity(intake: CustodyIntake) -> None:
    try:
        st = os.lstat(intake.bundle_copy_path)
    except FileNotFoundError as exc:
        raise StateConflict("Git bundle quarantine copy is missing") from exc
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise StateConflict("Git bundle quarantine copy must be a regular file")
    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    if intake.copy_identity is not None and identity != intake.copy_identity:
        raise StateConflict("Git bundle quarantine copy changed after hashing")


def _mark_intake_verified(intake: CustodyIntake) -> None:
    with intake.store.transaction(write=True) as conn:
        row = conn.execute(
            "SELECT state FROM state_git_custody_intake WHERE intake_id=?",
            (intake.intake_id,)).fetchone()
        if row is None or row["state"] != "fetching":
            raise StateConflict("custody intake is no longer active")
        conn.execute(
            "UPDATE state_git_custody_intake SET state='verified', updated_at=? "
            "WHERE intake_id=?", (now(), intake.intake_id))


def verify_intake(intake: CustodyIntake, *, expected_tree: str | None = None,
                  expected_tree_sha: str | None = None, free_floor=None) -> dict:
    """Verify one admitted intake in quarantine under the shared project lock.

    Stream-copy happened at admission; this step parses/validates the bundle
    header, verifies prerequisites against the project repository, fetches only
    the quarantine copy into a quarantine repository whose sole alternate is
    its own project repository (read-only), verifies commit/tree/missing
    closure, and compares the canonical closure digest only against
    state_git_custody.closure_sha256 or the verified tree - never against a
    legacy artifact bundle_sha256.
    """
    _require_enabled("custody intake verification")
    if not isinstance(intake, CustodyIntake):
        raise StateConflict("custody intake verification requires an admitted intake")
    if intake._closed or intake._lock_fd is None:
        raise StateConflict("custody intake is not live")
    if expected_tree_sha is None:
        expected_tree_sha = expected_tree
    if expected_tree_sha is not None:
        expected_tree_sha = _require_commit(expected_tree_sha, "expected tree")
    expected_tree_value = expected_tree_sha or intake.expected_tree_sha

    try:
        _verify_copy_identity(intake)
        with intake.store.transaction() as conn:
            if _commit_released(conn, intake.project_id, intake.commit_sha):
                raise StateConflict(_released_message(intake.commit_sha))
            artifact = conn.execute(
                "SELECT tree_sha, bundle_sha256, retained_ref FROM state_git_artifacts "
                "WHERE commit_sha=?", (intake.commit_sha,)).fetchone()
            custody_row = conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id=? AND commit_sha=?",
                (intake.project_id, intake.commit_sha)).fetchone()
            if custody_row is not None and custody_row["state"] == "released":
                raise StateConflict(_released_message(intake.commit_sha))
            if intake.base_commit_sha is not None:
                base_row = conn.execute(
                    "SELECT 1 FROM state_git_custody WHERE project_id=? AND commit_sha=? "
                    "AND state='present'",
                    (intake.project_id, intake.base_commit_sha)).fetchone()
                if base_row is None:
                    raise StateConflict(BASE_REFUSAL_MESSAGE)
        if (artifact is not None and expected_tree_value is not None
                and artifact["tree_sha"] != expected_tree_value):
            raise StateConflict(
                "expected tree conflicts with the retained artifact row")

        repo_path = custody.project_repo_path(intake.project_id, intake.root)
        if not os.path.lexists(repo_path):
            custody.init_project_repo(intake.project_id, intake.root)
        verified = custody.project_repo_path(intake.project_id, intake.root)
        with custody.shared_repo_lock(verified):
            verified = custody.verified_project_repo(intake.project_id, intake.root)
            if intake.base_commit_sha is not None:
                base_present = _closed_run(
                    verified, "rev-parse", "--verify", "--quiet",
                    intake.base_commit_sha + "^{commit}")
                if (base_present.returncode != 0
                        or base_present.stdout.strip() != intake.base_commit_sha):
                    raise StateConflict(
                        "declared base commit is not present in the project repository")
            _require_free_space(intake.root, intake.source_size, floor_override=free_floor)
            header = parse_bundle_header(intake.bundle_copy_path)
            prereqs = _validate_bundle_header(
                header, commit_sha=intake.commit_sha,
                is_delta=(intake.descriptor_kind == "delta"))
            if intake.base_commit_sha is not None:
                _project_prereq_check(verified, prereqs, intake.base_commit_sha)
            present_custody = (custody_row is not None
                               and custody_row["state"] == "present")
            # A repair re-delivery of a present custody commit with a full
            # bundle is verified and stored from a standalone quarantine repo
            # (NO project alternate): the project repository may have corrupt
            # pack/object content and must not be trusted as verification input.
            standalone_repair = present_custody and intake.descriptor_kind == "full"
            qdir = intake.quarantine_path
            if standalone_repair:
                repair_source = _create_repair_source(intake)
                intake.repair_source_repo = repair_source
                intake.repair_source_complete = True
                check_repo = repair_source
            else:
                qrepo = qdir / QUARANTINE_REPO_DIRNAME
                hooks = qdir / QUARANTINE_HOOKS_DIRNAME
                _create_quarantine_repo(qrepo, verified, hooks)
                _fetch_bundle_into_quarantine(
                    qrepo, intake.bundle_copy_path, intake.commit_sha)
                _verify_quarantine_repo(qrepo, verified, hooks)
                if custody.ref_value(qrepo, SCRATCH_REF) != intake.commit_sha:
                    raise StateConflict(
                        "Git bundle fetch did not produce the candidate ref")
                check_repo = qrepo
            resolved = _closed_run(
                check_repo, "rev-parse", "--verify", "--quiet",
                intake.commit_sha + "^{commit}")
            if resolved.returncode != 0 or resolved.stdout.strip() != intake.commit_sha:
                raise StateConflict(
                    "Git bundle candidate commit does not match the reported artifact")
            tree_result = _closed_run(
                check_repo, "rev-parse", "--verify", "--quiet",
                intake.commit_sha + "^{tree}")
            tree = tree_result.stdout.strip()
            if tree_result.returncode != 0 or not _COMMIT_RE.fullmatch(tree):
                raise StateConflict("Git bundle candidate tree is unavailable")
            if expected_tree_value is not None and tree != expected_tree_value:
                raise StateConflict(
                    "delivered commit tree does not match the expected tree")
            if artifact is not None and artifact["tree_sha"] != tree:
                raise StateConflict(
                    "delivered commit tree conflicts with the retained artifact row")
            if present_custody and custody_row["tree_sha"] != tree:
                raise StateConflict(
                    "delivered commit tree conflicts with the existing custody row")
            _closure_missing(check_repo, intake.commit_sha)
            closure = custody.closure_digest(check_repo, intake.commit_sha)
            if present_custody and custody_row["closure_sha256"] != closure:
                raise StateConflict(
                    "delivered commit closure digest conflicts with the custody row")
            if standalone_repair:
                verified_closure = custody.closure_objects(
                    check_repo, intake.commit_sha)
                content_failures = _closure_content_failures(
                    check_repo, verified_closure)
                if content_failures:
                    raise StateConflict(
                        "repair re-delivery bundle closure content is invalid: "
                        + content_failures[0][1])
            elif present_custody:
                # Delta repair: index the admitted pack standalone as the
                # replacement source and verify every closure object it carries.
                repair_source = _create_repair_source(intake)
                intake.repair_source_repo = repair_source
                verified_closure = custody.closure_objects(qrepo, intake.commit_sha)
                local_ids = _local_object_ids(repair_source)
                subset = {oid: verified_closure[oid]
                          for oid in verified_closure if oid in local_ids}
                if subset:
                    _valid, subset_failures = _scan_objects(
                        repair_source, sorted(subset), expected=subset)
                    if subset_failures:
                        failed = sorted(subset_failures)[0]
                        raise StateConflict(
                            "repair re-delivery bundle closure content is invalid: "
                            + subset_failures[failed])
            # Never compare the closure digest against artifact.bundle_sha256:
            # an old/migrated row's digest has the historical normalized-bundle
            # meaning and is deliberately left untouched.
            intake.tree_sha = tree
            intake.closure_sha256 = closure
            intake.source_prereqs = prereqs
            intake.verification = {
                "intake_id": intake.intake_id,
                "project_id": intake.project_id,
                "commit_sha": intake.commit_sha,
                "tree_sha": tree,
                "closure_sha256": closure,
                "source_sha256": intake.source_sha256,
                "source_size": intake.source_size,
                "prerequisites": list(prereqs),
                "kind": intake.kind,
                "base_commit_sha": intake.base_commit_sha,
            }
        _mark_intake_verified(intake)
        return dict(intake.verification)
    except BaseException:
        _fail_intake_after_admission(intake)
        raise


def _fail_intake_after_admission(intake: CustodyIntake) -> None:
    """Mark an admitted-but-failed intake abandoned and clean quarantine/pin.

    Crash-safe ordering: mark abandoned, delete the pin ref, then delete the
    pin row, then remove quarantine and release the lock.  A failed pin-ref
    delete leaves the pin row and abandoned intake row for sweep to retry.
    The project repository is never mutated except deleting the intake's own
    pin ref; the final custody ref is left to dead-intake recovery.
    """
    if intake._closed:
        return
    try:
        with intake.store.transaction(write=True) as conn:
            conn.execute(
                "UPDATE state_git_custody_intake SET state='abandoned', updated_at=? "
                "WHERE intake_id=? AND state<>'committed'", (now(), intake.intake_id))
    except Exception:
        pass
    pin_ref_cleared = True
    if intake.pin_id and intake.base_commit_sha:
        try:
            _delete_pin_ref(intake.project_id, intake.root, intake.pin_id,
                            intake.base_commit_sha)
        except Exception:
            pin_ref_cleared = False
    if pin_ref_cleared:
        try:
            with intake.store.transaction(write=True) as conn:
                conn.execute("DELETE FROM state_git_custody_pins WHERE intake_id=?",
                             (intake.intake_id,))
        except Exception:
            pass
    try:
        _remove_quarantine_dir(intake.quarantine_path)
    except Exception:
        pass
    intake._release_lock_fd()
    intake._closed = True


# -------------------------------------------------------------- promotion
def _assert_intake_live(intake: CustodyIntake) -> None:
    if intake._lock_fd is None:
        intake._closed = True
        raise StateConflict("custody intake quarantine lock is not held")
    lock_path = intake.quarantine_path / INTAKE_LOCK_FILENAME
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        intake._closed = True
        raise StateConflict("custody intake quarantine lock is unavailable") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fcntl.flock(fd, fcntl.LOCK_UN)
        intake._closed = True
        raise StateConflict("custody intake quarantine lock is not held")
    finally:
        os.close(fd)


def _missing_project_objects(repo: Path, oids: list[str]) -> list[str]:
    if not oids:
        return []
    listing = "\n".join(oids) + "\n"
    result = _closed_run(
        repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
        input=listing)
    lines = (result.stdout or "").splitlines() if result.returncode == 0 else []
    if result.returncode != 0 or len(lines) != len(oids):
        # A corrupt pack/object can make cat-file abort before listing every
        # closure object. Fall back to physical presence (loose file or pack
        # index entry): a corrupt-but-present object is NOT missing and is
        # handled by content verification / pack replacement instead.
        try:
            local = _local_object_ids(repo)
        except StateConflict:
            local = None
        if local is not None:
            return [oid for oid in oids if oid not in local]
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {result.returncode}"
            raise StateConflict(
                f"platform Git custody project object inspection failed: {tail}")
        raise StateConflict(
            "platform Git custody project object inspection returned unexpected output")
    missing: list[str] = []
    for oid, line in zip(oids, lines):
        fields = line.split(" ")
        if len(fields) == 2 and fields[0] == oid and fields[1] == "missing":
            missing.append(oid)
        elif (len(fields) == 3 and fields[0] == oid
              and fields[1] in ("commit", "tree", "blob") and fields[2].isdigit()):
            continue
        else:
            # Treat a malformed per-object reply like an abort: derive missing
            # from physical presence rather than failing before corruption
            # repair can inspect the closure contents.
            try:
                local = _local_object_ids(repo)
            except StateConflict:
                local = None
            if local is not None:
                return [x for x in oids if x not in local]
            raise StateConflict(
                "platform Git custody project object inspection is malformed")
    if missing:
        try:
            local = _local_object_ids(repo)
        except StateConflict:
            local = None
        if local is not None:
            missing = [oid for oid in missing if oid not in local]
    return missing


def _pack_missing_objects(qrepo: Path, repo: Path, missing_oids: list[str],
                          free_floor=None) -> None:
    """Pack/index ONLY the missing closure objects from quarantine into repo.

    Pack output is streamed to index-pack through bounded chunks; the
    configured free-space floor is checked periodically during the write and
    both processes are stopped if the floor is breached.
    """
    if not missing_oids:
        return
    git = custody._GIT
    env = closed_git.closed_env()
    base = [git, "--no-pager", "--no-replace-objects"]
    with tempfile.TemporaryFile() as listing, \
            tempfile.TemporaryFile() as pack_err, tempfile.TemporaryFile() as idx_err:
        listing.write(("\n".join(missing_oids) + "\n").encode("ascii"))
        listing.seek(0)
        pack = subprocess.Popen(
            [*base, "-C", str(qrepo), "-c", "pack.threads=1",
             "pack-objects", "--stdout"],
            stdin=listing, stdout=subprocess.PIPE, stderr=pack_err, env=env)
        try:
            index = subprocess.Popen(
                [*base, "-C", str(repo), "-c", "pack.threads=1",
                 "index-pack", "--stdin", "--fix-thin"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=idx_err,
                env=env)
        except BaseException:
            pack.kill()
            pack.wait()
            raise StateConflict(
                "platform Git custody missing-object index-pack failed to start")
        timed_out: list[bool] = []
        lock = threading.Lock()

        def expire():
            with lock:
                timed_out.append(True)
            for process in (pack, index):
                try:
                    process.kill()
                except OSError:
                    pass

        def stop_processes():
            for process in (pack, index):
                try:
                    process.kill()
                except OSError:
                    pass
            for process in (pack, index):
                try:
                    process.wait(timeout=5)
                except Exception:
                    pass

        timer = threading.Timer(GIT_TIMEOUT_SEC, expire)
        timer.daemon = True
        timer.start()
        floor_breach = None
        stream_error = None
        wrote_any = False
        try:
            try:
                while True:
                    read_chunk = getattr(pack.stdout, "read1", pack.stdout.read)
                    chunk = read_chunk(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    try:
                        _require_free_space(repo, 0, floor_override=free_floor)
                    except StateConflict as exc:
                        floor_breach = exc
                        stop_processes()
                        break
                    try:
                        index.stdin.write(chunk)
                        index.stdin.flush()
                        wrote_any = True
                    except (BrokenPipeError, OSError) as exc:
                        stream_error = exc
                        stop_processes()
                        break
                if wrote_any and floor_breach is None and stream_error is None:
                    try:
                        _require_free_space(repo, 0, floor_override=free_floor)
                    except StateConflict as exc:
                        floor_breach = exc
                        stop_processes()
            finally:
                for stream in (pack.stdout, index.stdin):
                    try:
                        stream.close()
                    except OSError:
                        pass
            pack_code = pack.wait()
            index_code = index.wait()
        except BaseException:
            stop_processes()
            raise
        finally:
            timer.cancel()
        if timed_out:
            raise StateConflict(
                f"platform Git custody missing-object pack exceeded {GIT_TIMEOUT_SEC}s")
        if floor_breach is not None:
            raise floor_breach
        if stream_error is not None or pack_code != 0 or index_code != 0:
            pack_err.seek(0)
            idx_err.seek(0)
            detail = (idx_err.read(65536) or pack_err.read(65536)).decode(
                "utf-8", "replace").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {pack_code}/{index_code}"
            raise StateConflict(
                f"platform Git custody missing-object pack failed: {tail}")


def _bounded_cleanup_error(stage: str, exc: BaseException) -> str:
    detail = " ".join(str(exc).split())
    return f"{stage}: {type(exc).__name__}: {detail}"[:300]


def _verify_closure_contents(repo: Path, closure: dict[str, tuple[str, int]]) -> None:
    """Read and recompute the hash of every closure object in the project repo.

    Streams ``git cat-file --batch`` in bounded chunks under the closed backend
    environment with replace objects disabled. Any missing, unreadable,
    malformed, size/type-mismatched or hash-mismatched object refuses with
    StateConflict. Corrupt pack/object content of a present custody commit is
    repaired from an exact verified repair re-delivery under the exclusive repo
    lock; see ``_replace_corrupt_objects_locked``.
    """
    failures = _closure_content_failures(repo, closure)
    if failures:
        _oid, reason = failures[0]
        raise StateConflict(
            f"platform Git custody closure content verification failed: {reason}")


def _cleanup_committed_intake(intake: CustodyIntake) -> list[str]:
    """Post-commit cleanup outside the promotion repo lock; intake row last.

    Every cleanup error is collected and returned (bounded) instead of raised
    so a committed delivery still reports success; remaining cleanup is left
    for dead-intake sweep. Quarantine and pin refs must both clear before the
    committed intake row is deleted.
    """
    errors: list[str] = []
    quarantine_ok = True
    try:
        _remove_quarantine_dir(intake.quarantine_path)
    except Exception as exc:
        quarantine_ok = False
        errors.append(_bounded_cleanup_error("quarantine", exc))
    pin_ok = True
    if intake.pin_id and intake.base_commit_sha:
        try:
            _delete_pin_ref(intake.project_id, intake.root, intake.pin_id,
                            intake.base_commit_sha)
        except Exception as exc:
            pin_ok = False
            errors.append(_bounded_cleanup_error("pin_ref", exc))
    if quarantine_ok and pin_ok:
        try:
            with intake.store.transaction(write=True) as conn:
                conn.execute(
                    "DELETE FROM state_git_custody_pins WHERE intake_id=?",
                    (intake.intake_id,))
                conn.execute(
                    "DELETE FROM state_git_custody_intake WHERE intake_id=? "
                    "AND state='committed'", (intake.intake_id,))
        except Exception as exc:
            errors.append(_bounded_cleanup_error("rows", exc))
    try:
        intake._release_lock_fd()
        intake._closed = True
    except Exception as exc:  # pragma: no cover - lock release swallows errors
        errors.append(_bounded_cleanup_error("lock", exc))
    return errors


def _check_promotion_ref_precondition(repo: Path, ref_name: str,
                                      commit_sha: str) -> None:
    current = custody.ref_value(repo, ref_name)
    if current is not None and current != commit_sha:
        raise StateConflict(
            f"platform Git custody ref {ref_name} already points to a different commit")


def _read_promotion_preconditions(intake: CustodyIntake, repo: Path) -> bool:
    """Re-check the intake, released, delta-base and ref preconditions.

    Called under the shared lock before read-only verification and again under
    the exclusive project repository lock before any mutation, so a state
    change during a slow repair verification is refused explicitly instead of
    being committed from a stale observation.
    """
    with intake.store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM state_git_custody_intake WHERE intake_id=?",
            (intake.intake_id,)).fetchone()
        if (row is None or row["state"] not in ("verified", "promoting")
                or row["project_id"] != intake.project_id
                or row["commit_sha"] != intake.commit_sha
                or row["kind"] != intake.kind
                or row["base_commit_sha"] != intake.base_commit_sha
                or row["quarantine_path"] != str(intake.quarantine_path)):
            raise StateConflict("custody intake is no longer active")
        if _commit_released(conn, intake.project_id, intake.commit_sha):
            raise StateConflict(_released_message(intake.commit_sha))
        if intake.kind == "delta":
            if intake.base_commit_sha is None:
                raise StateConflict("a delta intake requires a declared base")
            base_row = conn.execute(
                "SELECT 1 FROM state_git_custody WHERE project_id=? AND "
                "commit_sha=? AND state='present'",
                (intake.project_id, intake.base_commit_sha)).fetchone()
            if base_row is None:
                raise StateConflict(
                    "delta base is no longer a present same-project commit")
        existing_present_custody = conn.execute(
            "SELECT 1 FROM state_git_custody WHERE project_id=? AND "
            "commit_sha=? AND state='present'",
            (intake.project_id, intake.commit_sha)).fetchone() is not None
    _check_promotion_ref_precondition(
        repo, custody.custody_ref(intake.commit_sha), intake.commit_sha)
    return existing_present_custody


def _verify_promoted_closure(repo: Path, intake: CustodyIntake) -> None:
    _verify_commit_tree(repo, intake.commit_sha, intake.tree_sha)
    _closure_missing(repo, intake.commit_sha)
    project_digest = custody.closure_digest(repo, intake.commit_sha)
    if project_digest != intake.closure_sha256:
        raise StateConflict(
            "promoted project closure digest differs from the verified closure")


def _pack_members(repo: Path) -> dict[Path, set[str]]:
    """Map each project pack file to the object ids listed in its index."""
    pack_dir = repo / "objects" / "pack"
    members: dict[Path, set[str]] = {}
    if not pack_dir.is_dir():
        return members
    for pack in sorted(pack_dir.glob("*.pack")):
        idx = pack.with_suffix(".idx")
        if not idx.is_file():
            raise StateConflict(
                "platform Git custody project pack index is missing")
        result = _run_git_with_files(
            repo, ["show-index"], stdin_path=idx, capture=True, text=True)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {result.returncode}"
            raise StateConflict(
                f"platform Git custody project pack index is unreadable: {tail}")
        oids: set[str] = set()
        for line in (result.stdout or "").splitlines():
            fields = line.split()
            if len(fields) >= 2 and _COMMIT_RE.fullmatch(fields[1]):
                oids.add(fields[1])
            elif line.strip():
                raise StateConflict(
                    "platform Git custody project pack index is malformed")
        members[pack] = oids
    return members


def _refs_snapshot(repo: Path) -> list[tuple[str, str]]:
    result = _run_git_with_files(
        repo, ["for-each-ref", "--format=%(objectname) %(refname)"],
        capture=True, text=True)
    if result.returncode != 0:
        raise StateConflict(
            "platform Git custody ref snapshot failed: "
            + _checked(result, "ref snapshot"))
    rows = []
    for line in (result.stdout or "").splitlines():
        target, sep, name = line.partition(" ")
        if not sep:
            raise StateConflict("platform Git custody ref snapshot is malformed")
        rows.append((target.strip(), name.strip()))
    return sorted(rows)


def _build_pack_file(source_repo: Path, oids: list[str],
                     work_dir: Path) -> Path:
    """Build one pack file from exact object ids in ``source_repo``.

    Output goes through files (bounded memory); the pack is indexed into a
    fresh temporary index repository later, never into the project repository
    while its corrupt pack still contains colliding object ids.
    """
    token = secrets.token_hex(8)
    listing = work_dir / f"oids-{token}.txt"
    pack_file = work_dir / f"pack-{token}.pack"
    listing.write_text("\n".join(sorted(set(oids))) + "\n", encoding="ascii")
    packed = _run_git_with_files(
        source_repo,
        ["-c", "pack.threads=1", "pack-objects", "--stdout"],
        stdin_path=listing, stdout_path=pack_file, text=False)
    if packed.returncode != 0:
        detail = (packed.stderr or b"").decode("utf-8", "replace").strip()
        tail = detail[-300:] if detail else f"exit {packed.returncode}"
        raise StateConflict(
            f"platform Git custody replacement pack creation failed: {tail}")
    try:
        listing.unlink()
    except OSError:
        pass
    return pack_file


def _index_replacement_packs(pack_files: list[Path],
                             work_dir: Path) -> list[Path]:
    """Index replacement pack files in a fresh repo and return .pack/.idx files."""
    if not pack_files:
        return []
    index_repo = work_dir / "index.git"
    custody._init_bare_repo(index_repo)
    os.chmod(index_repo, 0o700)
    for pack_file in pack_files:
        indexed = _run_git_with_files(
            index_repo, ["-c", "pack.threads=1", "index-pack", "--stdin"],
            stdin_path=pack_file, capture=True, text=True)
        if indexed.returncode != 0:
            detail = (indexed.stderr or indexed.stdout or "").strip()
            tail = detail[-300:] if detail else f"exit {indexed.returncode}"
            raise StateConflict(
                f"platform Git custody replacement pack indexing failed: {tail}")
    pack_dir = index_repo / "objects" / "pack"
    if not pack_dir.is_dir():
        raise StateConflict(
            "platform Git custody replacement pack indexing produced no pack")
    return [path for path in sorted(pack_dir.iterdir()) if path.is_file()]


def _replace_corrupt_objects_locked(intake: CustodyIntake, repo: Path,
                                    closure: dict[str, tuple[str, int]],
                                    corrupt_oids: set[str]) -> dict:
    """Atomically replace corrupt pack/object content from verified bundle bytes.

    Called under the project repository exclusive lock for an existing present
    (not released) custody commit whose closure content verification failed.
    The admitted bundle was independently indexed into
    ``intake.repair_source_repo`` (no project alternate) and closure-verified;
    every corrupted closure object must exist there with matching content.
    Replacement packs are built and indexed in a private staging repository
    (never while colliding with the corrupt project pack), then corrupt packs
    and corrupt loose objects are moved aside and the new pack files are
    installed with renames. The closure content, closure digest, refs and a
    full ``git fsck --strict --no-reflogs`` must pass, otherwise every change
    is rolled back and the repository is left untouched.

    Healthy objects in a corrupted pack that are not part of the repaired
    closure are salvaged into a replacement pack; a corrupt object outside the
    repaired closure refuses explicitly before anything is changed.
    """
    source_repo = intake.repair_source_repo
    if source_repo is None or not os.path.lexists(source_repo):
        raise StateConflict(
            "repair re-delivery cannot replace corrupted content: the bundle "
            "carries no verified standalone copy of the commit closure")
    corrupt_oids = set(corrupt_oids)
    if not corrupt_oids:
        return {}
    source_local = _local_object_ids(source_repo)
    missing_source = sorted(oid for oid in corrupt_oids if oid not in source_local)
    if missing_source:
        raise StateConflict(
            "repair re-delivery bundle does not contain verified bytes for "
            f"corrupt object {missing_source[0]}")
    _source_valid, source_failures = _scan_objects(
        source_repo, sorted(corrupt_oids),
        expected={oid: closure[oid] for oid in corrupt_oids})
    if source_failures:
        failed = sorted(source_failures)[0]
        raise StateConflict(
            "repair re-delivery bundle closure content is invalid: "
            + source_failures[failed])

    pack_members = _pack_members(repo)
    bad_pack_paths = {
        pack for pack, members in pack_members.items() if members & corrupt_oids
    }
    bad_pack_members: set[str] = set()
    for pack in bad_pack_paths:
        bad_pack_members |= pack_members[pack]
    salvage_candidates = sorted(
        oid for oid in bad_pack_members if oid not in corrupt_oids)
    salvage_valid, salvage_failures = _scan_objects(repo, salvage_candidates)
    if salvage_failures:
        failed = sorted(salvage_failures)[0]
        raise StateConflict(
            "platform Git custody cannot safely replace corrupted pack: object "
            f"{failed} outside the verified repair content is corrupt "
            f"({salvage_failures[failed]})")
    salvage_oids = set(salvage_valid)
    need_source = set(corrupt_oids)

    refs_before = _refs_snapshot(repo)
    pack_dir = repo / "objects" / "pack"
    before_pack_files = (
        {entry.name for entry in pack_dir.iterdir()} if pack_dir.is_dir() else set())
    staging = Path(tempfile.mkdtemp(
        prefix=REPAIR_STAGING_PREFIX, dir=str(repo)))
    pack_stage: dict[Path, Path] = {}
    loose_stage: dict[Path, Path] = {}
    try:
        os.chmod(staging, 0o700)
        # Build and index replacement packs in staging (no project collision).
        pack_files = [_build_pack_file(source_repo, sorted(need_source), staging)]
        if salvage_oids:
            pack_files.append(
                _build_pack_file(repo, sorted(salvage_oids), staging))
        replacement_files = _index_replacement_packs(pack_files, staging)
        removed = staging / "removed"
        os.mkdir(removed, 0o700)
        # Move corrupt packs and corrupt loose objects out of the object store,
        # then install the already-indexed replacement pack files by rename.
        for pack_path in sorted(bad_pack_paths):
            stem = pack_path.with_suffix("")
            for related in sorted(pack_path.parent.glob(stem.name + ".*")):
                destination = removed / related.name
                os.rename(related, destination)
                pack_stage[related] = destination
        for oid in sorted(corrupt_oids):
            loose = repo / "objects" / oid[:2] / oid[2:]
            if os.path.lexists(loose):
                destination = removed / ("loose-" + oid)
                os.rename(loose, destination)
                loose_stage[loose] = destination
        if pack_dir.is_dir() is False:
            os.mkdir(pack_dir, 0o700)
        for built in replacement_files:
            os.replace(built, pack_dir / built.name)
        remaining = _closure_content_failures(repo, closure)
        if remaining:
            raise StateConflict(
                f"repaired repository still has corrupt object {remaining[0][0]}: "
                f"{remaining[0][1]}")
        _verify_promoted_closure(repo, intake)
        fsck = _run_git_with_files(
            repo, ["fsck", "--strict", "--no-reflogs"], capture=True, text=True)
        if fsck.returncode != 0:
            lines = ((fsck.stderr or "") + "\n" + (fsck.stdout or "")).strip().splitlines()
            detail = lines[0][:300] if lines else f"exit {fsck.returncode}"
            raise StateConflict(
                f"repaired repository fsck is not clean: {detail}")
        if _refs_snapshot(repo) != refs_before:
            raise StateConflict(
                "repaired repository refs changed during pack replacement")
    except BaseException:
        if pack_dir.is_dir():
            for entry in list(pack_dir.iterdir()):
                if entry.name not in before_pack_files:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
        for original, staged in pack_stage.items():
            if os.path.lexists(staged):
                os.rename(staged, original)
        for original, staged in loose_stage.items():
            original.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(staged):
                os.rename(staged, original)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    new_pack_files = (
        sorted(entry.name for entry in pack_dir.iterdir()
               if entry.name not in before_pack_files)
        if pack_dir.is_dir() else [])
    shutil.rmtree(staging, ignore_errors=True)
    return {
        "repaired_objects": sorted(corrupt_oids),
        "replaced_packs": sorted(pack.name for pack in bad_pack_paths),
        "replacement_pack_files": new_pack_files,
    }


def _commit_promotion_locked(intake: CustodyIntake, repo: Path, *,
                             expected_ref_name: str, typed_closure_ref: str,
                             expected_repo_key: str, missing_oids: list[str],
                             finalize=None) -> dict:
    """Create the final ref and run the short final SQLite transaction."""
    ref_name = expected_ref_name
    ref_created = custody.ensure_ref(repo, ref_name, intake.commit_sha)
    digest = intake.closure_sha256
    write_start = time.monotonic()
    final_write_seconds = 0.0
    try:
        with intake.store.transaction(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM state_git_custody_intake WHERE intake_id=?",
                (intake.intake_id,)).fetchone()
            if (row is None or row["state"] != "promoting"
                    or row["project_id"] != intake.project_id
                    or row["commit_sha"] != intake.commit_sha
                    or row["kind"] != intake.kind
                    or row["base_commit_sha"] != intake.base_commit_sha
                    or row["quarantine_path"] != str(intake.quarantine_path)):
                raise StateConflict("custody intake is no longer active")
            if _commit_released(conn, intake.project_id, intake.commit_sha):
                raise StateConflict(_released_message(intake.commit_sha))
            if intake.kind == "delta":
                base_row = conn.execute(
                    "SELECT 1 FROM state_git_custody WHERE project_id=? AND "
                    "commit_sha=? AND state='present'",
                    (intake.project_id, intake.base_commit_sha)).fetchone()
                if base_row is None:
                    raise StateConflict(
                        "delta base is no longer a present same-project commit")
            artifact = conn.execute(
                "SELECT tree_sha, bundle_sha256 FROM state_git_artifacts "
                "WHERE commit_sha=?", (intake.commit_sha,)).fetchone()
            artifact_created = False
            if artifact is not None:
                if artifact["tree_sha"] != intake.tree_sha:
                    raise StateConflict(
                        "retained artifact tree conflicts with the delivered commit")
                # Preserve a legacy/migrated row's recorded historical
                # bundle digest; never rewrite the immutable artifact row.
                artifact_bundle_digest = artifact["bundle_sha256"]
                if (not isinstance(artifact_bundle_digest, str)
                        or not _DIGEST_RE.fullmatch(artifact_bundle_digest)):
                    raise StateConflict(
                        "retained artifact bundle digest is malformed")
            else:
                artifact_bundle_digest = digest
                # Plain INSERT only; insert-once rows carry empty inline
                # bytes, the typed closure ref and the closure digest.
                conn.execute(
                    "INSERT INTO state_git_artifacts(commit_sha,tree_sha,"
                    "bundle_sha256,retained_ref,bundle_bytes,created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (intake.commit_sha, intake.tree_sha, digest,
                     typed_closure_ref, b"", now()))
                artifact_created = True
            existing = conn.execute(
                "SELECT * FROM state_git_custody WHERE project_id=? AND "
                "commit_sha=?", (intake.project_id, intake.commit_sha)).fetchone()
            custody_created = False
            if existing is not None:
                if existing["state"] == "released":
                    raise StateConflict(_released_message(intake.commit_sha))
                if existing["tree_sha"] != intake.tree_sha:
                    raise StateConflict(
                        "existing custody row has a conflicting tree")
                if existing["closure_sha256"] != digest:
                    raise StateConflict(
                        "existing custody row has a conflicting closure digest")
                stored_bundle_digest = existing["bundle_sha256"]
            else:
                base_value = intake.base_commit_sha if intake.kind == "delta" else None
                stored_bundle_digest = artifact_bundle_digest
                conn.execute(
                    "INSERT INTO state_git_custody(project_id,commit_sha,"
                    "tree_sha,bundle_sha256,closure_sha256,intake_kind,"
                    "base_commit_sha,ref_name,state,created_at,released_at) "
                    "VALUES(?,?,?,?,?,?,?,?,'present',?,NULL)",
                    (intake.project_id, intake.commit_sha, intake.tree_sha,
                     stored_bundle_digest, digest, intake.kind, base_value,
                     ref_name, now()))
                custody_created = True
            project = conn.execute(
                "SELECT repo_key FROM state_git_projects WHERE project_id=?",
                (intake.project_id,)).fetchone()
            expected_key = expected_repo_key
            project_created = False
            if project is None:
                conn.execute(
                    "INSERT INTO state_git_projects(project_id,repo_key,created_at) "
                    "VALUES(?,?,?)", (intake.project_id, expected_key, now()))
                project_created = True
            elif project["repo_key"] != expected_key:
                raise StateConflict(
                    "project custody repository mapping conflicts")
            updated = conn.execute(
                "UPDATE state_git_custody_intake SET state='committed', "
                "updated_at=? WHERE intake_id=? AND state='promoting'",
                (now(), intake.intake_id))
            if updated.rowcount != 1:
                raise StateConflict("custody intake is no longer active")
            if finalize is not None:
                finalize(conn, {
                    "intake_id": intake.intake_id,
                    "project_id": intake.project_id,
                    "commit_sha": intake.commit_sha,
                    "tree_sha": intake.tree_sha,
                    "bundle_sha256": stored_bundle_digest,
                    "closure_sha256": digest,
                    "closure_ref": typed_closure_ref,
                    "ref_name": ref_name,
                    "artifact_created": artifact_created,
                    "custody_created": custody_created,
                    "project_created": project_created,
                    "ref_created": ref_created,
                })
    finally:
        final_write_seconds = time.monotonic() - write_start
    return {
        "intake_id": intake.intake_id,
        "project_id": intake.project_id,
        "commit_sha": intake.commit_sha,
        "tree_sha": intake.tree_sha,
        "closure_sha256": digest,
        "bundle_sha256": stored_bundle_digest,
        "retained_ref": typed_closure_ref,
        "ref_name": ref_name,
        "kind": intake.kind,
        "base_commit_sha": intake.base_commit_sha,
        "artifact_created": artifact_created,
        "custody_created": custody_created,
        "project_created": project_created,
        "ref_created": ref_created,
        "missing_objects_packed": len(missing_oids),
        "final_write_seconds": final_write_seconds,
    }


def promote_intake(intake: CustodyIntake, *, finalize=None, free_floor=None) -> dict:
    """Promote a verified intake into its project repository (design 3.2 step 4-5).

    Read-only verification, including the whole-closure content verification of
    a repair re-delivery against an existing present custody row, runs under
    the shared project repository lock. The exclusive lock is acquired only for
    the mutation phase: it verifies the repository, re-checks the intake,
    released, closure and ref preconditions, packs missing objects if any, and
    commits the final ref plus short SQLite transaction. If missing objects had
    to be packed before a repair content verification, the exclusive lock is
    released again for the content verification under the shared lock and then
    re-acquired with a fresh precondition check before the mutation. If that
    verification finds corrupt pack/object content on a present commit, the
    exclusive lock is re-acquired and the damaged pack/objects are replaced
    atomically from the verified standalone repair bundle before the final
    transaction.
    """
    _require_enabled("custody intake promotion")
    if not isinstance(intake, CustodyIntake):
        raise StateConflict("custody intake promotion requires a verified intake")
    if intake.tree_sha is None or intake.closure_sha256 is None:
        raise StateConflict("custody intake must be verified before promotion")
    if intake._closed or intake._lock_fd is None:
        raise StateConflict("custody intake is not live")
    repo_path = custody.project_repo_path(intake.project_id, intake.root)
    if not os.path.lexists(repo_path):
        raise StateConflict("platform Git custody project repository is missing")
    # Everything derived from the payload identity is computed before the final
    # short SQLite transaction; that transaction does only small SQL work.
    expected_repo_key = custody.repo_key(intake.project_id)
    typed_closure_ref = custody.closure_ref(intake.closure_sha256)
    expected_ref_name = custody.custody_ref(intake.commit_sha)
    source_repo = (intake.repair_source_repo
                   if (intake.repair_source_repo is not None
                       and intake.repair_source_complete)
                   else intake.quarantine_path / QUARANTINE_REPO_DIRNAME)

    committed = False
    result = None
    missing_oids: list[str] = []
    try:
        content_verified = False
        closure: dict[str, tuple[str, int]] = {}
        # Phase 1: read-only verification under the shared project lock.
        with custody.shared_repo_lock(repo_path):
            repo = custody.verified_project_repo(intake.project_id, intake.root)
            _assert_intake_live(intake)
            existing_present_custody = _read_promotion_preconditions(intake, repo)
            closure = custody.closure_objects(source_repo, intake.commit_sha)
            missing_oids = _missing_project_objects(repo, sorted(closure))
            if not missing_oids:
                if existing_present_custody:
                    # Repair re-delivery of a present custody commit verifies
                    # actual contents/hashes of every closure object under the
                    # shared lock. Corrupt pack/object content is not reported
                    # as success; it is replaced under the exclusive lock below
                    # from the verified standalone repair-source bundle bytes.
                    try:
                        _verify_closure_contents(repo, closure)
                        _verify_promoted_closure(repo, intake)
                        content_verified = True
                    except StateConflict as exc:
                        if "closure content verification failed" not in str(exc):
                            raise
                else:
                    _verify_promoted_closure(repo, intake)

        needs_content_verify_after_exclusive = False
        # Phase 2: exclusive lock for re-checks and mutations.
        with custody.exclusive_repo_lock(repo_path):
            repo = custody.verified_project_repo(intake.project_id, intake.root)
            _assert_intake_live(intake)
            existing_present_custody = _read_promotion_preconditions(intake, repo)
            # State transition is a tiny write tx under the repo lock; no payload.
            with intake.store.transaction(write=True) as conn:
                updated = conn.execute(
                    "UPDATE state_git_custody_intake SET state='promoting', updated_at=? "
                    "WHERE intake_id=? AND state='verified'",
                    (now(), intake.intake_id))
                if updated.rowcount != 1:
                    raise StateConflict("custody intake is no longer active")
            missing_oids = _missing_project_objects(repo, sorted(closure))
            if missing_oids:
                _require_free_space(intake.root, intake.source_size,
                                    floor_override=free_floor)
                _pack_missing_objects(source_repo, repo, missing_oids,
                                      free_floor=free_floor)
                content_verified = False
            if existing_present_custody and not content_verified:
                needs_content_verify_after_exclusive = True
            else:
                _verify_promoted_closure(repo, intake)
                result = _commit_promotion_locked(
                    intake, repo,
                    expected_ref_name=expected_ref_name,
                    typed_closure_ref=typed_closure_ref,
                    expected_repo_key=expected_repo_key,
                    missing_oids=missing_oids, finalize=finalize)
                committed = True

        repair_info = None
        if needs_content_verify_after_exclusive:
            # Whole-closure content verification outside the exclusive lock.
            content_error = None
            with custody.shared_repo_lock(repo_path):
                repo = custody.verified_project_repo(intake.project_id, intake.root)
                try:
                    _verify_closure_contents(repo, closure)
                except StateConflict as exc:
                    if "closure content verification failed" not in str(exc):
                        raise
                    content_error = exc
            if content_error is None:
                with custody.exclusive_repo_lock(repo_path):
                    repo = custody.verified_project_repo(intake.project_id, intake.root)
                    _assert_intake_live(intake)
                    _read_promotion_preconditions(intake, repo)
                    _verify_promoted_closure(repo, intake)
                    result = _commit_promotion_locked(
                        intake, repo,
                        expected_ref_name=expected_ref_name,
                        typed_closure_ref=typed_closure_ref,
                        expected_repo_key=expected_repo_key,
                        missing_oids=missing_oids, finalize=finalize)
                    committed = True
            else:
                # Corrupt pack/object content on a present (not released)
                # custody commit: replace the damaged pack/objects atomically
                # under the exclusive repo lock from the verified repair bundle.
                with custody.exclusive_repo_lock(repo_path):
                    repo = custody.verified_project_repo(intake.project_id, intake.root)
                    _assert_intake_live(intake)
                    _read_promotion_preconditions(intake, repo)
                    failures = _closure_content_failures(repo, closure)
                    if not failures:
                        raise StateConflict(
                            "repair re-delivery content verification changed "
                            "state before pack replacement")
                    repair_info = _replace_corrupt_objects_locked(
                        intake, repo, closure,
                        {oid for oid, _reason in failures})
                    result = _commit_promotion_locked(
                        intake, repo,
                        expected_ref_name=expected_ref_name,
                        typed_closure_ref=typed_closure_ref,
                        expected_repo_key=expected_repo_key,
                        missing_oids=missing_oids, finalize=finalize)
                    committed = True
        if repair_info:
            result["pack_replaced"] = True
            result["repaired_object_count"] = len(repair_info["repaired_objects"])
            result["repaired_packs"] = len(repair_info["replaced_packs"])
            result["repair"] = repair_info
        else:
            result["pack_replaced"] = False

        cleanup_errors: list[str] = []
        try:
            cleanup_errors = list(_cleanup_committed_intake(intake) or [])
        except Exception as exc:
            cleanup_errors.append(_bounded_cleanup_error("cleanup", exc))
        if intake._lock_fd is not None or not intake._closed:
            try:
                intake._release_lock_fd()
            except Exception:  # pragma: no cover - release swallows errors
                pass
            intake._closed = True
        result["cleanup_pending"] = bool(cleanup_errors)
        result["cleanup_errors"] = cleanup_errors
        if cleanup_errors:
            result["cleanup_error"] = cleanup_errors[0]
        return result
    except BaseException:
        if committed:
            # The final transaction committed: never roll the present row back.
            # Release our lock fd so a dead-intake sweep can finish cleanup.
            intake._release_lock_fd()
            intake._closed = True
            raise
        _fail_intake_after_admission(intake)
        raise


def deliver_intake(store, *, project_id: str, commit_sha: str, descriptor: dict,
                   expected_tree: str | None = None, root=None, kind: str | None = None,
                   finalize=None, free_floor=None,
                   normalize_no_prereq_delta: bool = False) -> dict:
    """Convenience end-to-end admission -> verification -> promotion."""
    intake = admit_intake(
        store, project_id=project_id, commit_sha=commit_sha,
        descriptor=descriptor, expected_tree=expected_tree, root=root, kind=kind,
        free_floor=free_floor,
        normalize_no_prereq_delta=normalize_no_prereq_delta)
    try:
        verify_intake(intake, free_floor=free_floor)
        return promote_intake(intake, finalize=finalize, free_floor=free_floor)
    except BaseException:
        if not intake._closed:
            _fail_intake_after_admission(intake)
        raise


# ------------------------------------------------------------- crash recovery
def intake_is_live(intake_id: str, *, root=None) -> bool:
    """Liveness is exclusively the intake quarantine lock-file flock."""
    _require_enabled("custody intake liveness check")
    path = intake_lock_path(intake_id, root)
    if not os.path.lexists(path):
        return False
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StateConflict("custody intake lock is unavailable") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _acquire_dead_quarantine_lock(qdir: Path) -> tuple[int | None, bool]:
    """Nonblocking flock on the intake's own lock file; missing dir is dead."""
    try:
        st = os.lstat(qdir)
    except FileNotFoundError:
        return None, True
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StateConflict("custody quarantine path is not a private directory")
    lock_path = qdir / INTAKE_LOCK_FILENAME
    fd = None
    for attempt in range(3):
        try:
            fd = os.open(
                lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0), 0o600)
            break
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                # The directory may have been atomically renamed to a
                # tombstone/removed between lstat and open: treat as dead.
                try:
                    current = os.lstat(qdir)
                except FileNotFoundError:
                    return None, True
                if (stat.S_ISLNK(current.st_mode)
                        or not stat.S_ISDIR(current.st_mode)):
                    raise StateConflict(
                        "custody quarantine path is not a private directory") from exc
                if attempt == 2:
                    raise StateConflict(
                        "custody intake lock is unavailable") from exc
                continue
            raise StateConflict("custody intake lock is unavailable") from exc
    if fd is None:  # pragma: no cover - loop always returns/raises/breaks
        return None, True
    try:
        stf = os.fstat(fd)
        if not stat.S_ISREG(stf.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A live owner holds it: leave the lock file completely untouched.
            os.close(fd)
            return None, False
        os.fchmod(fd, 0o600)
        return fd, True
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _lock_file_held(path: Path) -> bool:
    """Whether another live owner holds the flock on ``path`` (no creation)."""
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise StateConflict("custody intake lock is unavailable") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _lock_existing_lock_file(qdir: Path) -> tuple[int | None, bool]:
    """Nonblocking flock on an existing lock file without creating one.

    Returns ``(fd, True)`` when the existing lock was acquired (``fd`` may be
    None when the lock file is already absent), and ``(None, False)`` when a
    live owner holds it. Missing lock file/directory is dead.
    """
    lock_path = qdir / INTAKE_LOCK_FILENAME
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None, True
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None, True
        raise StateConflict("custody intake lock is unavailable") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateConflict("custody intake lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None, False
        return fd, True
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _other_live_intake_exists(store, project_id: str, commit_sha: str,
                              exclude_intake_id: str, root) -> bool:
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT intake_id FROM state_git_custody_intake WHERE project_id=? "
            "AND commit_sha=? AND intake_id<>?",
            (project_id, commit_sha, exclude_intake_id)).fetchall()
    for row in rows:
        other_id = row["intake_id"]
        try:
            qdir = quarantine_dir(other_id, root)
        except StateConflict:
            continue
        if _lock_file_held(qdir / INTAKE_LOCK_FILENAME):
            return True
    return False


def _pin_rows_for(conn, intake_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT pin_id, project_id, base_commit_sha, ref_name FROM state_git_custody_pins "
        "WHERE intake_id=?", (intake_id,)).fetchall()]


def _delete_pin_refs_locked(repo: Path, pin_rows: list[dict]) -> list[str]:
    removed: list[str] = []
    for pin in pin_rows:
        expected = custody.pin_ref(pin["pin_id"], pin["base_commit_sha"])
        if pin["ref_name"] != expected:
            raise StateConflict("custody pin row ref name is malformed")
        if custody.delete_ref_if_present(
                repo, expected, expected_target=pin["base_commit_sha"]):
            removed.append(expected)
    return removed


def recover_intake(store, intake_id: str, *, root=None) -> dict:
    """Recover one dead intake under its quarantine flock and repo exclusive lock."""
    _require_enabled("custody intake recovery")
    qdir = quarantine_dir(intake_id, root)
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM state_git_custody_intake WHERE intake_id=?",
            (intake_id,)).fetchone()
    row_dict = dict(row) if row is not None else None
    lock_fd, acquired = _acquire_dead_quarantine_lock(qdir)
    if not acquired:
        return {
            "intake_id": intake_id, "action": "live_skipped", "lock_acquired": False,
            "quarantine_removed": False, "pin_refs_removed": [],
            "ref": "untouched", "intake_state": row_dict["state"] if row_dict else None,
        }
    outcome = {
        "intake_id": intake_id, "action": "missing_row", "lock_acquired": True,
        "quarantine_removed": False, "pin_refs_removed": [],
        "ref": "none", "intake_state": row_dict["state"] if row_dict else None,
        "project_id": row_dict["project_id"] if row_dict else None,
        "commit_sha": row_dict["commit_sha"] if row_dict else None,
        "present_row": False, "other_live_intake": False, "intake_row_deleted": False,
    }
    fresh_row = None
    try:
        if row_dict is not None:
            project_id = _require_project_id(row_dict["project_id"])
            commit_sha = _require_commit(row_dict["commit_sha"], "intake commit")
            repo_path = custody.project_repo_path(project_id, root)
            repo_exists = os.path.lexists(repo_path)

            def decide_and_clean(repo: Path | None):
                nonlocal fresh_row
                with store.transaction() as conn:
                    fresh = conn.execute(
                        "SELECT * FROM state_git_custody_intake WHERE intake_id=?",
                        (intake_id,)).fetchone()
                    fresh_row = dict(fresh) if fresh is not None else None
                    present = conn.execute(
                        "SELECT 1 FROM state_git_custody WHERE project_id=? AND "
                        "commit_sha=? AND state='present'",
                        (project_id, commit_sha)).fetchone() is not None
                    pins = _pin_rows_for(conn, intake_id)
                if fresh_row is not None and fresh_row.get("base_commit_sha") is not None:
                    base_commit = _require_commit(
                        fresh_row["base_commit_sha"], "intake base commit")
                    derived_ref = custody.pin_ref(intake_id, base_commit)
                    if not any(pin["ref_name"] == derived_ref for pin in pins):
                        pins.append({
                            "pin_id": intake_id,
                            "project_id": project_id,
                            "base_commit_sha": base_commit,
                            "ref_name": derived_ref,
                        })
                other_live = _other_live_intake_exists(
                    store, project_id, commit_sha, intake_id, root)
                ref_deleted = False
                if repo is not None:
                    if not present and not other_live:
                        ref_deleted = custody.delete_ref_if_present(
                            repo, custody.custody_ref(commit_sha),
                            expected_target=commit_sha)
                    pin_removed = _delete_pin_refs_locked(repo, pins)
                else:
                    pin_removed = []
                if fresh_row is not None:
                    state = fresh_row["state"]
                    if state == "committed":
                        with store.transaction(write=True) as conn:
                            conn.execute(
                                "DELETE FROM state_git_custody_pins WHERE intake_id=?",
                                (intake_id,))
                    else:
                        with store.transaction(write=True) as conn:
                            conn.execute(
                                "DELETE FROM state_git_custody_pins WHERE intake_id=?",
                                (intake_id,))
                            conn.execute(
                                "UPDATE state_git_custody_intake SET state='abandoned', "
                                "updated_at=? WHERE intake_id=?", (now(), intake_id))
                return {
                    "present_row": present, "other_live_intake": other_live,
                    "ref": ("kept" if (present or other_live) else
                            ("deleted" if ref_deleted else "none")),
                    "ref_deleted": ref_deleted, "pin_refs_removed": pin_removed,
                }

            if repo_exists:
                with custody.exclusive_repo_lock(repo_path):
                    repo = custody.verified_project_repo(project_id, root)
                    decision = decide_and_clean(repo)
            else:
                decision = decide_and_clean(None)
            outcome.update(decision)
            if fresh_row is None:
                outcome["action"] = "row_missing"
            elif fresh_row["state"] == "committed":
                outcome["action"] = "recovered"
                outcome["intake_state"] = "committed"
            elif fresh_row["state"] == "abandoned":
                outcome["action"] = "recovered_abandoned"
                outcome["intake_state"] = "abandoned"
            else:
                outcome["action"] = "recovered"
                outcome["intake_state"] = "abandoned"
            outcome["intake_row_deleted"] = False
        outcome["quarantine_removed"] = _remove_quarantine_dir(qdir)
        if fresh_row is not None:
            # Reap the completed dead-intake row only after pin refs/final ref/
            # quarantine/pin rows are cleaned and no other live intake exists
            # for this (project, commit); otherwise retain it for a later sweep.
            other_live_now = outcome.get("other_live_intake", False)
            if not other_live_now:
                try:
                    other_live_now = _other_live_intake_exists(
                        store, project_id, commit_sha, intake_id, root)
                except Exception:
                    other_live_now = True
            if other_live_now:
                outcome["other_live_intake"] = True
            else:
                with store.transaction(write=True) as conn:
                    deleted = conn.execute(
                        "DELETE FROM state_git_custody_intake WHERE intake_id=?",
                        (intake_id,))
                outcome["intake_row_deleted"] = deleted.rowcount == 1
                if outcome["intake_row_deleted"]:
                    outcome["intake_state"] = "deleted"
        return outcome
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def _sweep_error_outcome(intake_id: str, exc: BaseException) -> dict:
    detail = " ".join(str(exc).split())
    return {
        "intake_id": intake_id, "action": "error",
        "error": f"{type(exc).__name__}: {detail}"[:300],
        "lock_acquired": False, "quarantine_removed": False,
        "pin_refs_removed": [], "ref": "untouched", "intake_state": None,
    }


def _orphan_skipped_outcome(name: str) -> dict:
    return {
        "intake_id": name, "action": "live_skipped_orphan",
        "lock_acquired": False, "quarantine_removed": False,
        "pin_refs_removed": [], "ref": "untouched", "intake_state": None,
    }


def _orphan_removed_outcome(name: str, removed: bool, lock_fd) -> dict:
    return {
        "intake_id": name, "action": "orphan_removed",
        "lock_acquired": lock_fd is not None,
        "quarantine_removed": removed,
        "pin_refs_removed": [], "ref": "untouched", "intake_state": None,
    }


def sweep_intakes(store, *, project_id: str | None = None, root=None) -> list[dict]:
    """Recover every dead intake and clean dead orphan quarantine directories.

    A live intake whose quarantine flock is held by another process is left
    untouched (quarantine, pin and row all intact). Missing lock/dir is dead
    and its cleanup is retried idempotently. Temp-named staging directories are
    only cleaned while holding the root staging lock exclusively, so a live
    admission between temp-directory creation and publishing is never touched;
    a temp directory that cannot be locked is skipped. Per-intake and
    per-orphan-entry exceptions are isolated into error outcomes and never
    block remaining intakes or projects.
    """
    _require_enabled("custody intake sweep")
    if project_id is not None:
        project_id = _require_project_id(project_id)
    with store.transaction() as conn:
        if project_id is None:
            rows = conn.execute(
                "SELECT intake_id FROM state_git_custody_intake ORDER BY intake_id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT intake_id FROM state_git_custody_intake WHERE project_id=? "
                "ORDER BY intake_id", (project_id,)).fetchall()
    known = {row["intake_id"] for row in rows}
    outcomes: list[dict] = []
    for row in rows:
        intake_id = row["intake_id"]
        try:
            outcomes.append(recover_intake(store, intake_id, root=root))
        except Exception as exc:
            outcomes.append(_sweep_error_outcome(intake_id, exc))
    if project_id is None:
        qroot = quarantine_root(root)
        if os.path.isdir(qroot) and not os.path.islink(qroot):
            try:
                entries = sorted(qroot.iterdir(), key=lambda path: path.name)
            except FileNotFoundError:
                entries = []
            for entry in entries:
                name = entry.name
                if name in known:
                    continue
                lock_fd = None
                try:
                    st = os.lstat(entry)
                    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
                        continue
                    if _is_temp_quarantine_name(name):
                        with _quarantine_staging_lock(
                                qroot.parent, exclusive=True, blocking=False) as stage_fd:
                            if stage_fd is None:
                                outcomes.append(_orphan_skipped_outcome(name))
                                continue
                            try:
                                st2 = os.lstat(entry)
                            except FileNotFoundError:
                                continue
                            if (not stat.S_ISDIR(st2.st_mode)
                                    or stat.S_ISLNK(st2.st_mode)):
                                continue
                            lock_path = entry / INTAKE_LOCK_FILENAME
                            if os.path.lexists(lock_path):
                                lock_fd, acquired = _lock_existing_lock_file(entry)
                            else:
                                acquired = True
                            if not acquired:
                                outcomes.append(_orphan_skipped_outcome(name))
                                continue
                            removed = _remove_quarantine_dir(entry)
                            outcomes.append(_orphan_removed_outcome(
                                name, removed, lock_fd))
                            continue
                    if _is_tombstone_name(name):
                        lock_fd, acquired = _lock_existing_lock_file(entry)
                    else:
                        qdir = quarantine_dir(name, root)
                        lock_fd, acquired = _lock_existing_lock_file(qdir)
                    if not acquired:
                        outcomes.append(_orphan_skipped_outcome(name))
                        continue
                    if _is_tombstone_name(name):
                        removed = _remove_quarantine_dir(entry)
                        outcomes.append(_orphan_removed_outcome(
                            name, removed, lock_fd))
                        continue
                    with store.transaction() as conn:
                        exists = conn.execute(
                            "SELECT 1 FROM state_git_custody_intake WHERE intake_id=?",
                            (name,)).fetchone() is not None
                    if exists:
                        outcomes.append({
                            "intake_id": name, "action": "became_known",
                            "lock_acquired": lock_fd is not None,
                            "quarantine_removed": False,
                            "pin_refs_removed": [], "ref": "untouched",
                            "intake_state": None})
                        continue
                    removed = _remove_quarantine_dir(qdir)
                    outcomes.append(_orphan_removed_outcome(
                        name, removed, lock_fd))
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    outcomes.append(_sweep_error_outcome(name, exc))
                finally:
                    if lock_fd is not None:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                        try:
                            os.close(lock_fd)
                        except OSError:
                            pass
    return outcomes
