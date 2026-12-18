"""Per-project platform Git custody: private repositories, locks, refs, closure digest.

Design authority: design/state_platform_git_custody.md sections 2.1, 2.3 and
3.2. This module is the candidate-1 foundation: the feature flag, the private
custody root and per-project bare repositories (their exact configuration),
the collision-free project-to-repository key, the shared/exclusive repository
lock helpers, the custody and pin ref names, and the canonical closure manifest
digest with its typed ``state-git:closure:sha256:<digest>`` reference.

The feature is DEFAULT-OFF: ``AITELIER_STATE_GIT_CUSTODY`` unset or set to
anything but an explicit affirmative value means disabled, and the operations
that create the custody root or a project repository refuse without touching
the filesystem. The additive SQLite tables live in core.state_attempt_schema
and are visible to the privacy classification; no production reader or writer
is switched on by this module.

Git commands run under the closed backend environment from ``core.closed_git``
(``closed_env()``: no inherited backend env/secrets or Git routing, no replace
objects, no lazy fetch, no protocols) and through ``closed_git.run`` wherever
that closed command set admits the operation. Repository provisioning writes
local configuration and ``git init`` runs with the same closed environment,
because the closed profile deliberately refuses configuration writes and only
admits ``git init`` with an explicit ``--template=`` argument.

The per-project lock file ``<project-repo>/aitelier.lock`` and the custody-root
lock file ``<custody-root>/.init.lock`` are intentionally persistent empty
files, not delivery residue. ``fcntl.flock`` attaches the lock to the open file
description and inode: unlinking a released lock file would let a later process
create and lock a fresh inode while another process still holds the old one,
breaking mutual exclusion. They are therefore never removed by delivery
cleanup or the recovery sweeper and stay mode 0600.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading

from core import closed_git, datadir
from core.state_graph import StateConflict, now

__all__ = [
    "FEATURE_ENV", "enabled",
    "ROOT_DIRNAME", "LOCK_FILENAME", "HOOKS_DIRNAME",
    "ROOT_LOCK_FILENAME", "TEMP_REPO_PREFIX",
    "custody_root", "ensure_custody_root", "repo_key", "project_repo_path",
    "init_project_repo", "verified_project_repo",
    "repo_lock_path", "repo_lock",
    "shared_repo_lock", "exclusive_repo_lock",
    "CUSTODY_REF_PREFIX", "PIN_REF_PREFIX", "custody_ref", "pin_ref",
    "ZERO_SHA", "ref_value", "ensure_ref", "delete_ref_if_present",
    "CLOSURE_MANIFEST_PREFIX", "CLOSURE_REF_PREFIX",
    "closure_manifest", "closure_objects", "closure_digest", "closure_ref",
    "parse_closure_ref",
    "MIGRATION_MARKER_TABLE", "migration_marker",
    "set_migration_marker", "clear_migration_marker",
]

FEATURE_ENV = "AITELIER_STATE_GIT_CUSTODY"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
MIGRATION_MARKER_TABLE = "state_git_custody_migration_marker"
_MARKER_TEXT_LIMIT = 200

ROOT_DIRNAME = "state-git-custody"
LOCK_FILENAME = "aitelier.lock"
HOOKS_DIRNAME = "aitelier-hooks"
# Initialization is serialized on a root-level exclusive flock (also taken
# shared/exclusive by quarantine staging and its sweeper) and each repository
# is assembled in a temporary sibling directory under this prefix before being
# renamed into place, so interrupted or concurrent first initialization cannot
# leave a half-configured formal repository. The lock file inode is persistent:
# unlink/recreate would allow two processes to lock different inodes.
ROOT_LOCK_FILENAME = ".init.lock"
TEMP_REPO_PREFIX = ".aitelier-init-"

_SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_GIT = shutil.which("git", path=_SAFE_PATH) or "git"
_GIT_TIMEOUT_SEC = 1800
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_REPO_KEY_RE = re.compile(r"p-[0-9a-f]{64}\Z")
_PIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ZERO_SHA = "0" * 40

# Exact repository configuration required by design section 2.1. core.hooksPath
# is added per repository (it names that repository's own empty directory).
_REPO_CONFIG = (
    ("gc.auto", "0"),
    ("receive.autogc", "false"),
    ("core.logAllRefUpdates", "false"),
    ("transfer.fsckObjects", "true"),
    ("fetch.fsckObjects", "true"),
    ("pack.threads", "1"),
    ("core.fsync", "all"),
)


def enabled() -> bool:
    """Whether platform Git custody is explicitly enabled (default OFF).

    Read at call time so a test or operator can set/unset it without a restart.
    Only an explicit affirmative value enables it; unset, empty, "0", "false",
    "off" and any unrecognized value are disabled.
    """
    return os.environ.get(FEATURE_ENV, "").strip().lower() in _TRUTHY


def _require_enabled(operation: str) -> None:
    if not enabled():
        raise StateConflict(
            f"platform Git custody is disabled ({FEATURE_ENV} unset or disabled); "
            f"{operation} refused")


# ----------------------------------------------------------- migration marker
def _marker_text(value, label: str) -> str:
    if not isinstance(value, str):
        raise StateConflict(
            f"migration marker {label} must be a non-empty string of at most "
            f"{_MARKER_TEXT_LIMIT} characters")
    text = value.strip()
    if not text:
        raise StateConflict(f"migration marker {label} must not be empty")
    if len(text) > _MARKER_TEXT_LIMIT:
        raise StateConflict(
            f"migration marker {label} must be at most {_MARKER_TEXT_LIMIT} characters")
    return text


def _marker_timestamp(value) -> str:
    if value is None:
        return now()
    if not isinstance(value, str) or not value.strip():
        raise StateConflict("migration marker timestamp must be a non-empty string")
    return value


def _marker_table_present(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (MIGRATION_MARKER_TABLE,)).fetchone() is not None


def _marker_table_required() -> None:
    raise StateConflict(
        f"{MIGRATION_MARKER_TABLE} is missing; start the server once so State schema "
        "initialization upgrades the database")


def _marker_row(conn):
    row = conn.execute(
        f"SELECT active,set_at,set_by,set_reason,cleared_at,cleared_by "
        f"FROM {MIGRATION_MARKER_TABLE} WHERE marker_id=1").fetchone()
    if row is None:
        return None
    return {
        "active": bool(row[0]),
        "set_at": row[1],
        "set_by": row[2],
        "set_reason": row[3],
        "cleared_at": row[4],
        "cleared_by": row[5],
    }


def migration_marker(conn):
    """The single migration safety marker row as a plain dict, or None.

    Returns None when the database predates the marker table or no marker row
    exists; never writes. A row's ``active`` field is the pause switch for
    old-store release selection.
    """
    if not _marker_table_present(conn):
        return None
    return _marker_row(conn)


def set_migration_marker(conn, *, actor, reason, now=None):
    """Set (activate) the migration marker idempotently; caller owns commit.

    If a marker row is already active its original ``set_at``/``set_by``/
    ``set_reason`` audit fields are preserved and ``changed`` is False. Re-
    setting after a clear records the new set fields and clears the cleared
    fields. Raises StateConflict for invalid text or a missing marker table.
    """
    actor = _marker_text(actor, "actor")
    reason = _marker_text(reason, "reason")
    set_at = _marker_timestamp(now)
    if not _marker_table_present(conn):
        _marker_table_required()
    existing = _marker_row(conn)
    if existing is None:
        conn.execute(
            f"INSERT INTO {MIGRATION_MARKER_TABLE}(marker_id,active,set_at,set_by,"
            "set_reason,cleared_at,cleared_by) VALUES(1,1,?,?,?,NULL,NULL)",
            (set_at, actor, reason))
        changed = True
    elif existing["active"]:
        changed = False
    else:
        conn.execute(
            f"UPDATE {MIGRATION_MARKER_TABLE} SET active=1,set_at=?,set_by=?,"
            "set_reason=?,cleared_at=NULL,cleared_by=NULL WHERE marker_id=1",
            (set_at, actor, reason))
        changed = True
    return {"changed": changed, "marker": _marker_row(conn)}


def clear_migration_marker(conn, *, actor, now=None):
    """Clear (deactivate) the migration marker idempotently; caller owns commit.

    With no marker row the result is ``changed=False, marker=None``; clearing an
    already cleared marker is a no-op preserving its original audit fields.
    Raises StateConflict for an invalid actor or a missing marker table.
    """
    actor = _marker_text(actor, "actor")
    cleared_at = _marker_timestamp(now)
    if not _marker_table_present(conn):
        _marker_table_required()
    existing = _marker_row(conn)
    if existing is None:
        return {"changed": False, "marker": None}
    if existing["active"]:
        conn.execute(
            f"UPDATE {MIGRATION_MARKER_TABLE} SET active=0,cleared_at=?,cleared_by=? "
            "WHERE marker_id=1", (cleared_at, actor))
        changed = True
    else:
        changed = False
    return {"changed": changed, "marker": _marker_row(conn)}


# ------------------------------------------------------------------- git I/O
def _closed(cwd, *args: str, timeout: float = _GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run one closed-profile Git command through core.closed_git.run."""
    try:
        return closed_git.run(cwd, *args, timeout=timeout)
    except (closed_git.GitRefused, OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"platform Git custody Git operation unavailable: {type(exc).__name__}") from exc


def _raw_git(args: list[str], *, timeout: float = _GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run a Git command the closed profile refuses, still under closed_env().

    ``closed_git.run`` admits configuration only as read-only data (``--list``,
    ``--get``...) and admits ``git init`` only with an explicit ``--template=``.
    Provisioning a private project repository has to write its exact local
    configuration and remove sample hooks, so those two steps call Git directly
    with the same hardened environment from ``closed_git.closed_env()`` (built
    from nothing inherited: no backend env/secrets, no inherited GIT_* routing,
    GIT_NO_REPLACE_OBJECTS=1, GIT_NO_LAZY_FETCH=1, no protocols) and
    ``--no-replace-objects``.
    """
    try:
        return subprocess.run(
            [_GIT, "--no-pager", "--no-replace-objects", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=closed_git.closed_env(), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(
            f"platform Git custody Git operation unavailable: {type(exc).__name__}") from exc


def _checked(result: subprocess.CompletedProcess, what: str) -> str:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise StateConflict(f"platform Git custody {what} failed: {tail}")
    return result.stdout


def _git_repo(repo, *args: str) -> list[str]:
    return ["-C", str(repo), *args]


def _private_directory(path: Path, *, label: str) -> Path:
    """Refuse a symlink or non-directory; narrow an existing directory to 0700."""
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        raise
    if stat.S_ISLNK(found.st_mode) or not stat.S_ISDIR(found.st_mode):
        raise StateConflict(f"platform Git custody {label} must be a private directory")
    if stat.S_IMODE(found.st_mode) != 0o700:
        os.chmod(path, 0o700)
    return path


def custody_root() -> Path:
    """The private custody root: ``<AItelier home>/state-git-custody``."""
    return datadir.aitelier_home() / ROOT_DIRNAME


def ensure_custody_root(root=None) -> Path:
    """Create (or verify) the private 0700 custody root; idempotent."""
    _require_enabled("custody root initialization")
    target = Path(root) if root is not None else custody_root()
    target = Path(os.path.abspath(str(target)))
    if os.path.lexists(target):
        return _private_directory(target, label="custody root")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.mkdir(target, 0o700)
    except FileExistsError:
        pass
    return _private_directory(target, label="custody root")


def repo_key(project_id: str) -> str:
    """Collision-free safe repository key for the exact State ``project_id``.

    A SHA-256-derived key has no path separators, no dots and no dependency on
    untrusted text, so different project ids map to different directory names
    and no project id can traverse out of the custody root.
    """
    if not isinstance(project_id, str) or not project_id:
        raise StateConflict("State project id must be a non-empty string")
    try:
        raw = project_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StateConflict("State project id is not valid UTF-8 text") from exc
    key = "p-" + hashlib.sha256(raw).hexdigest()
    if not _REPO_KEY_RE.fullmatch(key):  # pragma: no cover - construction invariant
        raise StateConflict("platform Git custody repository key is malformed")
    return key


def project_repo_path(project_id: str, root=None) -> Path:
    """The bare repository path ``<root>/<repo_key>.git`` for one project."""
    base = Path(root) if root is not None else custody_root()
    base = Path(os.path.abspath(str(base)))
    key = repo_key(project_id)
    candidate = base / (key + ".git")
    if candidate.parent != base or candidate.name != key + ".git":  # pragma: no cover
        raise StateConflict("platform Git custody repository path escaped the custody root")
    return candidate


def _config_names(repo: Path) -> list[str]:
    result = _closed(repo, "config", "--local", "--no-includes", "--list", "--name-only")
    return [line.strip() for line in _checked(result, "config inspection").splitlines()
            if line.strip()]


def _config_values(repo: Path, key: str) -> list[str]:
    result = _closed(repo, "config", "--local", "--no-includes", "--get-all", key)
    if result.returncode not in (0, 1):
        raise StateConflict(
            "platform Git custody config read failed: " + (result.stderr or "").strip()[:300])
    if result.returncode == 1:
        return []
    return result.stdout.splitlines()


def _configure_repo(repo: Path, hooks: Path) -> None:
    wanted = [*_REPO_CONFIG, ("core.hooksPath", str(hooks))]
    for key, value in wanted:
        _checked(_raw_git([*_git_repo(repo, "-c", "core.fsmonitor=false", "config",
                                      "--local", key, value)]),
                 f"config write of {key}")


def _verify_project_repo(repo: Path, hooks: Path | None = None,
                         expected_hooks: Path | None = None) -> None:
    """Fail closed unless the repository is private, bare, hook-free and exact."""
    try:
        root = _private_directory(repo, label="project repository")
    except FileNotFoundError:
        raise StateConflict("platform Git custody project repository is missing") from None
    if hooks is None:
        hooks = root / HOOKS_DIRNAME
    if expected_hooks is None:
        expected_hooks = hooks
    try:
        _private_directory(hooks, label="empty hooks directory")
    except FileNotFoundError:
        raise StateConflict(
            "platform Git custody empty hooks directory is missing") from None
    if any(hooks.iterdir()):
        raise StateConflict("platform Git custody hooks directory is not empty")
    for relative in ("objects/info/alternates", "objects/info/http-alternates",
                     "shallow", "info/grafts"):
        if os.path.lexists(root / relative):
            raise StateConflict(f"platform Git custody repository must not contain {relative}")
    if os.path.lexists(root / "refs" / "replace"):
        raise StateConflict("platform Git custody repository must not contain replace refs")
    # A replace ref can also live packed in packed-refs; show-ref lists loose
    # and packed refs alike and the closed profile ignores replace refs anyway.
    # A present commit whose objects were lost/corrupted may still have its
    # custody ref (dangling): show-ref fails on that, so fall back to
    # for-each-ref (closed env) which enumerates ref names without resolving
    # their objects. A genuinely damaged repository fails both.
    refs = _closed(root, "show-ref")
    ref_names = []
    if refs.returncode == 0:
        ref_names = [line.partition(" ")[2].strip()
                     for line in refs.stdout.splitlines()]
    elif refs.returncode == 1 and not refs.stdout.strip() and not refs.stderr.strip():
        ref_names = []
    else:
        fallback = _raw_git([*_git_repo(root, "for-each-ref", "--format=%(refname)")])
        if fallback.returncode != 0:
            raise StateConflict("platform Git custody repository ref listing failed: "
                                + (fallback.stderr or fallback.stdout or "").strip()[:300])
        ref_names = [line.strip() for line in fallback.stdout.splitlines() if line.strip()]
    for name in ref_names:
        if name.startswith("refs/replace/"):
            raise StateConflict("platform Git custody repository must not contain replace refs")
    if _checked(_closed(root, "rev-parse", "--is-bare-repository"),
                "bare repository check").strip() != "true":
        raise StateConflict("platform Git custody project repository is not bare")
    git_dir = _checked(_closed(root, "rev-parse", "--absolute-git-dir"),
                       "repository path check").strip()
    if os.path.realpath(git_dir) != os.path.realpath(root):
        raise StateConflict("platform Git custody repository path does not match its directory")
    names = _config_names(root)
    for name in names:
        lowered = name.lower()
        if (lowered.startswith(("remote.", "include.", "includeif.", "url."))
                or lowered in {"core.worktree", "core.alternaterefscommand"}):
            raise StateConflict(f"platform Git custody repository has forbidden config: {name}")
    expected = [*_REPO_CONFIG, ("core.hooksPath", str(expected_hooks))]
    for key, value in expected:
        values = _config_values(root, key)
        if len(values) != 1 or values[0] != value:
            raise StateConflict(f"platform Git custody repository config {key} is not exact")
    if _config_values(root, "core.bare") != ["true"]:
        raise StateConflict("platform Git custody repository core.bare is not true")
    if _config_values(root, "core.repositoryformatversion") not in (["0"], ["1"]):
        raise StateConflict("platform Git custody repository format version is not supported")


def _fsync_fd(path: Path, *, directory: bool) -> None:
    """fsync one private file or directory without following its final name."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise StateConflict(
            f"platform Git custody durability target is unavailable: {type(exc).__name__}") from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        raise StateConflict(
            f"platform Git custody durability sync failed: {type(exc).__name__}") from exc
    finally:
        os.close(fd)


def _fsync_tree(root: Path) -> None:
    """Persist every regular file and directory in a freshly built repository."""
    for current, _dirs, files in os.walk(root, topdown=False, followlinks=False):
        directory = Path(current)
        for name in files:
            entry = directory / name
            st = os.lstat(entry)
            if stat.S_ISREG(st.st_mode):
                _fsync_fd(entry, directory=False)
            elif stat.S_ISLNK(st.st_mode):
                continue
        _fsync_fd(directory, directory=True)


def _init_bare_repo(repo: Path) -> None:
    # closed_git.run admits init only with an explicit --template= argument; an
    # empty template keeps Git from installing sample hooks or other templates.
    _checked(_closed(repo.parent, "init", "--bare", "--quiet", "--template=", str(repo)),
             "project repository init")


def _build_project_repo(temp_repo: Path, final_repo: Path) -> None:
    """Fully initialize and verify one repository at its temporary path.

    ``core.hooksPath`` is configured with the FINAL repository's hooks path,
    while the temporary repository's own empty hooks directory is verified, so
    the repository remains exact after the atomic rename.
    """
    hooks = temp_repo / HOOKS_DIRNAME
    expected_hooks = final_repo / HOOKS_DIRNAME
    _init_bare_repo(temp_repo)
    # Remove the inert sample hooks a templated `git init --bare` would write;
    # the active hook directory is the dedicated empty one below.
    default_hooks = temp_repo / "hooks"
    if default_hooks.is_dir() and not default_hooks.is_symlink():
        for entry in default_hooks.iterdir():
            if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".sample"):
                entry.unlink()
    if os.path.lexists(hooks):
        _private_directory(hooks, label="empty hooks directory")
        if any(hooks.iterdir()):
            raise StateConflict("platform Git custody hooks directory is not empty")
    else:
        os.mkdir(hooks, 0o700)
        _private_directory(hooks, label="empty hooks directory")
    _configure_repo(temp_repo, expected_hooks)
    _verify_project_repo(temp_repo, hooks=hooks, expected_hooks=expected_hooks)


@contextmanager
def _init_root_lock(base: Path):
    """Exclusive root-level flock serializing first-time repository creation."""
    path = base / ROOT_LOCK_FILENAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise StateConflict(
            "platform Git custody initialization lock is unavailable") from exc
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _cleanup_stale_init_dirs(base: Path) -> None:
    """Remove leftover temporary build directories; caller holds the root lock."""
    for entry in sorted(base.iterdir()):
        if not entry.name.startswith(TEMP_REPO_PREFIX):
            continue
        st = os.lstat(entry)
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(entry)
        else:
            os.unlink(entry)


def init_project_repo(project_id: str, root=None) -> Path:
    """Idempotently initialize one project's private bare custody repository.

    The repository is 0700, uses its own object store (no alternates, no
    remotes, no shared packs), has an empty hooks directory selected as
    ``core.hooksPath``, and carries the exact design Git configuration.

    First-time creation is crash- and concurrency-safe: under the root-level
    exclusive flock, stale temporary directories are removed, a complete
    repository is built and verified in a temporary directory under the custody
    root, and only then atomically renamed to the formal path. If the formal
    path already exists it is only verified (its configuration is never
    rewritten), and a corrupt existing repository is refused rather than
    silently rebuilt.
    """
    _require_enabled("project repository initialization")
    base = ensure_custody_root(root)
    base = Path(os.path.abspath(str(base)))
    repo = project_repo_path(project_id, base)
    with _init_root_lock(base):
        _cleanup_stale_init_dirs(base)
        if os.path.lexists(repo):
            _verify_project_repo(repo)
            return Path(os.path.abspath(str(repo)))
        temp_repo = Path(tempfile.mkdtemp(prefix=TEMP_REPO_PREFIX, dir=str(base)))
        try:
            _private_directory(temp_repo, label="temporary project repository")
            _build_project_repo(temp_repo, repo)
            # Power-loss ordering: every file and directory of the built
            # repository is durable BEFORE its name appears in the custody root,
            # and the custody root directory entry is durable after the rename.
            # A crash can then never leave a formal path with an empty config or
            # HEAD that verification would permanently refuse as corrupt.
            _fsync_tree(temp_repo)
            try:
                os.rename(temp_repo, repo)
                _fsync_fd(base, directory=True)
            except OSError as exc:
                if not os.path.lexists(repo):
                    raise StateConflict(
                        "platform Git custody repository could not be installed") from exc
                # The formal path appeared concurrently despite the init lock;
                # never overwrite or rebuild it, only verify it.
                shutil.rmtree(temp_repo, ignore_errors=True)
                _verify_project_repo(repo)
                return Path(os.path.abspath(str(repo)))
        except BaseException:
            if os.path.lexists(temp_repo):
                shutil.rmtree(temp_repo, ignore_errors=True)
            raise
    _verify_project_repo(repo)
    return Path(os.path.abspath(str(repo)))


def verified_project_repo(project_id: str, root=None) -> Path:
    """Return the project's repository after verifying its exact private shape.

    Write-path hook for candidate-2 operations (promotion, ref updates, repair):
    call this (or ``_verify_project_repo``) while holding the repository's
    exclusive lock BEFORE opening the repository for any mutation, so a
    tampered configuration, hook directory, alternate, graft or replace ref is
    refused before a write. Candidate 1 only creates/verifies repositories in
    ``init_project_repo``; no other write path exists yet.
    """
    _require_enabled("project repository verification")
    base = ensure_custody_root(root)
    repo = project_repo_path(project_id, base)
    if not os.path.lexists(repo):
        raise StateConflict("platform Git custody project repository is missing")
    _verify_project_repo(repo)
    return Path(os.path.abspath(str(repo)))


# ------------------------------------------------------------------- locks
def repo_lock_path(repo) -> Path:
    """The per-project lock file ``<project-repo>/aitelier.lock``.

    The empty 0600 lock file intentionally persists inside the bare repository
    after every delivery (it is lock state, not residue): an ``flock`` belongs
    to its inode, so removing a released lock file would let a concurrent
    process lock a fresh inode while another still holds the old one.
    """
    return Path(os.path.abspath(str(repo))) / LOCK_FILENAME


@contextmanager
def repo_lock(repo, *, exclusive: bool, blocking: bool = True):
    """Acquire the project repository's flock, shared or exclusive.

    Shared locks let read-only verification/materialization run concurrently
    (including whole-closure content verification of a repair re-delivery); the
    exclusive lock serializes only short ref/promotion/repair/GC mutations.
    ``blocking`` False raises ``BlockingIOError`` when the lock is held. The
    lock file is a private 0600 regular file inside the 0700 repository
    directory and is deliberately never unlinked between acquisitions, so all
    holders lock the same persistent inode.
    """
    path = repo_lock_path(repo)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)
        try:
            yield path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def shared_repo_lock(repo, *, blocking: bool = True):
    with repo_lock(repo, exclusive=False, blocking=blocking) as path:
        yield path


@contextmanager
def exclusive_repo_lock(repo, *, blocking: bool = True):
    with repo_lock(repo, exclusive=True, blocking=blocking) as path:
        yield path


# -------------------------------------------------------------------- refs
CUSTODY_REF_PREFIX = "refs/aitelier/custody/"
PIN_REF_PREFIX = "refs/aitelier/pins/"


def _commit_sha(value, label: str) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value):
        raise StateConflict(f"{label} must be 40 lowercase hexadecimal characters")
    return value


def custody_ref(commit_sha: str) -> str:
    """The protected custody ref for one present (project, commit)."""
    return CUSTODY_REF_PREFIX + _commit_sha(commit_sha, "custody commit")


def pin_ref(pin_id: str, base_commit_sha: str) -> str:
    """The transient base-object pin ref held by one intake."""
    if (not isinstance(pin_id, str) or not _PIN_ID_RE.fullmatch(pin_id)
            or ".." in pin_id):
        raise StateConflict("pin id must be one safe ref path component")
    return PIN_REF_PREFIX + pin_id + "/" + _commit_sha(base_commit_sha, "pin base commit")


def ref_value(repo, ref: str) -> str | None:
    """Resolve one ref to its exact object id, or None when the ref is absent.

    Reads the ref namespace with ``for-each-ref`` under the closed environment
    so a ref whose target object was lost (a present commit awaiting repair)
    can still be resolved to its recorded object id. An unreadable repository
    or malformed ref fails closed.
    """
    if not isinstance(ref, str) or not ref.startswith("refs/"):
        raise StateConflict("platform Git custody ref name is malformed")
    result = _raw_git([*_git_repo(repo, "for-each-ref", "--format=%(objectname) %(refname)")])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise StateConflict(f"platform Git custody ref lookup failed: {tail}")
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        target, sep, name = line.partition(" ")
        if not sep:
            raise StateConflict("platform Git custody ref listing is malformed")
        if name.strip() != ref:
            continue
        target = target.strip()
        if not _COMMIT_RE.fullmatch(target):
            raise StateConflict("platform Git custody ref target is malformed")
        return target
    return None


def ensure_ref(repo, ref: str, target: str) -> bool:
    """Create ``ref`` at ``target`` idempotently; refuse a different target.

    Returns True when the ref was created by this call and False when it already
    pointed at exactly ``target``. A ref pointing anywhere else is a conflict and
    is never overwritten.
    """
    target = _commit_sha(target, "ref target")
    current = ref_value(repo, ref)
    if current == target:
        return False
    if current is not None:
        raise StateConflict(
            f"platform Git custody ref {ref} already points to a different commit")
    result = _closed(repo, "update-ref", ref, target, ZERO_SHA)
    if result.returncode != 0:
        raise StateConflict(
            "platform Git custody ref creation failed: "
            + (result.stderr or result.stdout or "").strip()[:300])
    return True


def delete_ref_if_present(repo, ref: str, *, expected_target: str | None = None) -> bool:
    """Delete ``ref`` when absent-safe; refuse to delete an unexpected target.

    With ``expected_target`` the delete is a compare-and-swap against that exact
    object id: a ref pointing elsewhere is left untouched and False is returned.
    """
    if expected_target is not None:
        expected_target = _commit_sha(expected_target, "expected ref target")
    current = ref_value(repo, ref)
    if current is None:
        return False
    if expected_target is not None and current != expected_target:
        return False
    result = _closed(repo, "update-ref", "-d", ref, current)
    if result.returncode != 0:
        if ref_value(repo, ref) is None:
            return False
        raise StateConflict(
            "platform Git custody ref deletion failed: "
            + (result.stderr or result.stdout or "").strip()[:300])
    return True


# ----------------------------------------------------------- closure digest
CLOSURE_MANIFEST_PREFIX = b"aitelier-closure-v1\n"
CLOSURE_REF_PREFIX = "state-git:closure:sha256:"


def _validated_object(entry) -> tuple[str, str, int]:
    if not isinstance(entry, (tuple, list)) or len(entry) != 3:
        raise StateConflict("closure manifest entry must be (oid, type, size)")
    oid, kind, size = entry
    if not isinstance(oid, str) or not _COMMIT_RE.fullmatch(oid):
        raise StateConflict("closure manifest object id must be 40 lowercase hex")
    if kind not in ("commit", "tree", "blob"):
        raise StateConflict("closure manifest object type must be commit, tree or blob")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise StateConflict("closure manifest object size must be a non-negative integer")
    return oid, kind, size


def _manifest_lines(entries) -> list[bytes]:
    seen: dict[str, tuple[str, int]] = {}
    for entry in entries:
        oid, kind, size = _validated_object(entry)
        if oid in seen:
            raise StateConflict("closure manifest repeats an object id")
        seen[oid] = (kind, size)
    return [f"{oid} {seen[oid][0]} {seen[oid][1]}\n".encode("ascii")
            for oid in sorted(seen)]


def closure_manifest(entries) -> bytes:
    """The exact canonical manifest bytes for ``(oid, type, size)`` entries.

    ``aitelier-closure-v1\\n`` followed by one ``{oid} {type} {size}\\n`` line per
    object, sorted lexicographically by object id.
    """
    return CLOSURE_MANIFEST_PREFIX + b"".join(_manifest_lines(entries))


def _closure_objects(repo, commit: str) -> dict[str, tuple[str, int]]:
    repo_path = Path(os.path.abspath(str(repo)))
    if not repo_path.is_dir():
        raise StateConflict("platform Git custody closure repository is missing")
    resolved = _closed(repo_path, "rev-parse", "--verify", commit + "^{commit}")
    if resolved.returncode != 0 or resolved.stdout.strip() != commit:
        raise StateConflict("platform Git custody closure commit is not present")
    # closed_git.run captures one command's output; the manifest needs
    # rev-list's object ids streamed into one persistent cat-file --batch-check
    # process, so the two children run directly with the SAME closed
    # environment (closed_git.closed_env: no inherited env/secrets, no replace
    # objects, no lazy fetch, no protocols) and --no-replace-objects.
    env = closed_git.closed_env()
    base_argv = [_GIT, "--no-pager", "--no-replace-objects", "-C", str(repo_path)]
    # stderr goes to temporary files, never pipes: a child that writes more
    # than a pipe buffer to stderr would block while we read cat-file's stdout,
    # deadlocking the two processes (and the timeout only fires late).
    with tempfile.TemporaryFile() as rev_err, tempfile.TemporaryFile() as cat_err:
        rev = subprocess.Popen(
            [*base_argv, "rev-list", "--objects", "--no-object-names", commit],
            stdout=subprocess.PIPE, stderr=rev_err, env=env)
        try:
            cat = subprocess.Popen(
                [*base_argv, "cat-file",
                 "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                stdin=rev.stdout, stdout=subprocess.PIPE, stderr=cat_err, env=env)
        except BaseException:
            rev.kill()
            rev.wait()
            raise StateConflict("platform Git custody closure metadata command failed to start")
        # The child owns the read end now; closing ours lets rev-list see EPIPE
        # if cat-file exits early instead of the children deadlocking each other.
        rev.stdout.close()
        timed_out = []
        lock = threading.Lock()

        def _expire():
            with lock:
                timed_out.append(True)
            for process in (rev, cat):
                try:
                    process.kill()
                except OSError:
                    pass

        timer = threading.Timer(_GIT_TIMEOUT_SEC, _expire)
        timer.daemon = True
        timer.start()
        entries: dict[str, tuple[str, int]] = {}
        parse_error = None
        try:
            for raw_line in cat.stdout:
                line = raw_line.decode("ascii", "replace").rstrip("\n")
                fields = line.split(" ")
                if len(fields) != 3:
                    parse_error = "Git closure object metadata is malformed"
                    break
                oid, kind, size_text = fields
                if (not _COMMIT_RE.fullmatch(oid) or kind not in ("commit", "tree", "blob")
                        or not size_text.isdigit()):
                    parse_error = "Git closure object metadata is malformed"
                    break
                if oid in entries:
                    parse_error = "Git closure object metadata repeats an object id"
                    break
                entries[oid] = (kind, int(size_text))
        finally:
            timer.cancel()
            if parse_error is not None:
                for process in (rev, cat):
                    try:
                        process.kill()
                    except OSError:
                        pass
            rev_code = rev.wait()
            cat_code = cat.wait()
            if cat.stdout is not None:
                cat.stdout.close()
            rev_err.seek(0)
            rev_stderr = rev_err.read(65536)
            cat_err.seek(0)
            cat_stderr = cat_err.read(65536)
        if timed_out:
            raise StateConflict(
                f"platform Git custody closure computation exceeded {_GIT_TIMEOUT_SEC}s")
        if parse_error is not None:
            raise StateConflict(parse_error)
        if rev_code != 0 or cat_code != 0:
            detail = (cat_stderr or rev_stderr or b"").decode("utf-8", "replace").strip()[:300]
            raise StateConflict("platform Git custody closure object listing failed: " + detail)
        if not entries:
            raise StateConflict("platform Git custody closure has no objects")
        return entries


def closure_objects(repo, commit: str) -> dict[str, tuple[str, int]]:
    """The reachable commit/tree/blob closure of ``commit`` in ``repo``."""
    return _closure_objects(repo, _commit_sha(commit, "closure commit"))


def closure_digest(repo, commit: str) -> str:
    """SHA-256 of the canonical closure manifest of ``commit`` in ``repo``.

    The digest is independent of Git version, pack layout, deltas and delivery
    order: it hashes only the sorted ``{oid} {type} {size}`` manifest described
    in design section 2.3, computed from ``git rev-list --objects`` and
    ``git cat-file --batch-check`` streamed metadata.
    """
    commit = _commit_sha(commit, "closure commit")
    entries = _closure_objects(repo, commit)
    digest = hashlib.sha256()
    digest.update(CLOSURE_MANIFEST_PREFIX)
    for line in _manifest_lines((oid, kind, size) for oid, (kind, size) in entries.items()):
        digest.update(line)
    return digest.hexdigest()


def closure_ref(digest: str) -> str:
    """The typed retained-ref value for a closure manifest digest."""
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise StateConflict("closure digest must be 64 lowercase hexadecimal characters")
    return CLOSURE_REF_PREFIX + digest


def parse_closure_ref(value: str) -> str:
    """Extract the digest from ``state-git:closure:sha256:<digest>``.

    The ``state-git:`` namespace is reserved and fails closed: any malformed
    value is refused and never reclassified as legacy. The refusal never echoes
    the stored reference.
    """
    if not isinstance(value, str) or not value.startswith("state-git:"):
        raise StateConflict("malformed state-git custody reference")
    if not value.startswith(CLOSURE_REF_PREFIX):
        raise StateConflict("malformed state-git custody reference")
    digest = value[len(CLOSURE_REF_PREFIX):]
    if not _DIGEST_RE.fullmatch(digest):
        raise StateConflict("malformed state-git custody reference")
    return digest
