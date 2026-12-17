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
import threading

from core import datadir
from core.state_graph import StateConflict

__all__ = [
    "FEATURE_ENV", "enabled",
    "ROOT_DIRNAME", "LOCK_FILENAME", "HOOKS_DIRNAME",
    "custody_root", "ensure_custody_root", "repo_key", "project_repo_path",
    "init_project_repo", "repo_lock_path", "repo_lock",
    "shared_repo_lock", "exclusive_repo_lock",
    "CUSTODY_REF_PREFIX", "PIN_REF_PREFIX", "custody_ref", "pin_ref",
    "CLOSURE_MANIFEST_PREFIX", "CLOSURE_REF_PREFIX",
    "closure_manifest", "closure_digest", "closure_ref", "parse_closure_ref",
]

FEATURE_ENV = "AITELIER_STATE_GIT_CUSTODY"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

ROOT_DIRNAME = "state-git-custody"
LOCK_FILENAME = "aitelier.lock"
HOOKS_DIRNAME = "aitelier-hooks"

_SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_GIT = shutil.which("git", path=_SAFE_PATH) or "git"
_GIT_HOME = "/nonexistent-aitelier-custody-home"
_GIT_TIMEOUT_SEC = 1800
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_REPO_KEY_RE = re.compile(r"p-[0-9a-f]{64}\Z")
_PIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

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


def _git_env() -> dict:
    """A Git environment built without inherited routing or user/system config."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        PATH=_SAFE_PATH,
        HOME=_GIT_HOME,
        LC_ALL="C",
        LANG="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="",
        SSH_ASKPASS="",
        GIT_PAGER="cat",
        PAGER="cat",
        GIT_EDITOR=":",
    )
    return env


def _git(args: list[str], *, timeout: float = _GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [_GIT, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=_git_env(), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateConflict(f"platform Git custody Git operation unavailable: {type(exc).__name__}") from exc


def _git_checked(args: list[str], *, what: str, timeout: float = _GIT_TIMEOUT_SEC) -> str:
    result = _git(args, timeout=timeout)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise StateConflict(f"platform Git custody {what} failed: {tail}")
    return result.stdout


def _git_repo(repo, *args: str, timeout: float = _GIT_TIMEOUT_SEC) -> list[str]:
    return ["-C", str(repo), "-c", "core.fsmonitor=false", *args]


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
    output = _git_checked(_git_repo(repo, "config", "--local", "--no-includes",
                                    "--list", "--name-only"), what="config inspection")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _config_values(repo: Path, key: str) -> list[str]:
    result = _git(_git_repo(repo, "config", "--local", "--no-includes", "--get-all", key))
    if result.returncode not in (0, 1):
        raise StateConflict("platform Git custody config read failed: " + (result.stderr or "").strip()[:300])
    if result.returncode == 1:
        return []
    return result.stdout.splitlines()


def _configure_repo(repo: Path, hooks: Path) -> None:
    wanted = [*_REPO_CONFIG, ("core.hooksPath", str(hooks))]
    for key, value in wanted:
        _git_checked(_git_repo(repo, "config", "--local", key, value),
                     what=f"config write of {key}")


def _verify_project_repo(repo: Path, hooks: Path | None = None) -> None:
    """Fail closed unless the repository is private, bare, hook-free and exact."""
    root = _private_directory(repo, label="project repository")
    if hooks is None:
        hooks = root / HOOKS_DIRNAME
    _private_directory(hooks, label="empty hooks directory")
    if any(hooks.iterdir()):
        raise StateConflict("platform Git custody hooks directory is not empty")
    for relative in ("objects/info/alternates", "objects/info/http-alternates",
                     "shallow", "info/grafts"):
        if os.path.lexists(root / relative):
            raise StateConflict(f"platform Git custody repository must not contain {relative}")
    if os.path.lexists(root / "refs" / "replace"):
        raise StateConflict("platform Git custody repository must not contain replace refs")
    if _git_checked(_git_repo(root, "rev-parse", "--is-bare-repository"),
                    what="bare repository check").strip() != "true":
        raise StateConflict("platform Git custody project repository is not bare")
    git_dir = _git_checked(_git_repo(root, "rev-parse", "--absolute-git-dir"),
                           what="repository path check").strip()
    if os.path.realpath(git_dir) != os.path.realpath(root):
        raise StateConflict("platform Git custody repository path does not match its directory")
    names = _config_names(root)
    for name in names:
        lowered = name.lower()
        if (lowered.startswith(("remote.", "include.", "includeif.", "url."))
                or lowered in {"core.worktree", "core.alternaterefscommand"}):
            raise StateConflict(f"platform Git custody repository has forbidden config: {name}")
    expected = [*_REPO_CONFIG, ("core.hooksPath", str(hooks))]
    for key, value in expected:
        values = _config_values(root, key)
        if len(values) != 1 or values[0] != value:
            raise StateConflict(f"platform Git custody repository config {key} is not exact")
    if _config_values(root, "core.bare") != ["true"]:
        raise StateConflict("platform Git custody repository core.bare is not true")
    if _config_values(root, "core.repositoryformatversion") not in (["0"], ["1"]):
        raise StateConflict("platform Git custody repository format version is not supported")


def init_project_repo(project_id: str, root=None) -> Path:
    """Idempotently initialize one project's private bare custody repository.

    The repository is 0700, uses its own object store (no alternates, no
    remotes, no shared packs), has an empty hooks directory selected as
    ``core.hooksPath``, and carries the exact design Git configuration.
    """
    _require_enabled("project repository initialization")
    base = ensure_custody_root(root)
    repo = project_repo_path(project_id, base)
    if not os.path.lexists(repo):
        _git_checked(["-c", "core.fsmonitor=false", "init", "--bare", "--quiet", str(repo)],
                     what="project repository init")
    _private_directory(repo, label="project repository")
    # Remove the inert sample hooks `git init --bare` writes; the active hook
    # directory is the dedicated empty one below.
    default_hooks = repo / "hooks"
    if default_hooks.is_dir() and not default_hooks.is_symlink():
        for entry in default_hooks.iterdir():
            if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".sample"):
                entry.unlink()
    hooks = repo / HOOKS_DIRNAME
    if os.path.lexists(hooks):
        _private_directory(hooks, label="empty hooks directory")
        if any(hooks.iterdir()):
            raise StateConflict("platform Git custody hooks directory is not empty")
    else:
        os.mkdir(hooks, 0o700)
        _private_directory(hooks, label="empty hooks directory")
    _configure_repo(repo, hooks)
    _verify_project_repo(repo, hooks)
    return Path(os.path.abspath(str(repo)))


# ------------------------------------------------------------------- locks
def repo_lock_path(repo) -> Path:
    """The per-project lock file ``<project-repo>/aitelier.lock``."""
    return Path(os.path.abspath(str(repo))) / LOCK_FILENAME


@contextmanager
def repo_lock(repo, *, exclusive: bool, blocking: bool = True):
    """Acquire the project repository's flock, shared or exclusive.

    Shared locks let read-only verification/materialization run concurrently;
    the exclusive lock serializes ref/promotion/repair/GC mutations. ``blocking``
    False raises ``BlockingIOError`` when the lock is held. The lock file is a
    private 0600 regular file inside the 0700 repository directory.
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
    resolved = _git(_git_repo(repo_path, "rev-parse", "--verify", commit + "^{commit}"))
    if resolved.returncode != 0 or resolved.stdout.strip() != commit:
        raise StateConflict("platform Git custody closure commit is not present")
    env = _git_env()
    rev = subprocess.Popen(
        [_GIT, *_git_repo(repo_path, "rev-list", "--objects", "--no-object-names", commit)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        cat = subprocess.Popen(
            [_GIT, *_git_repo(repo_path, "cat-file",
                              "--batch-check=%(objectname) %(objecttype) %(objectsize)")],
            stdin=rev.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except BaseException:
        rev.kill()
        rev.wait()
        raise StateConflict("platform Git custody closure metadata command failed to start")
    # The child owns the read end now; closing ours lets rev-list see EPIPE if
    # cat-file exits early instead of the children deadlocking each other.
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
        rev_stderr = rev.stderr.read() if rev.stderr is not None else b""
        cat_stderr = cat.stderr.read() if cat.stderr is not None else b""
        rev_code = rev.wait()
        cat_code = cat.wait()
        for process in (rev, cat):
            for stream in (process.stdout, process.stdin, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
    if timed_out:
        raise StateConflict(f"platform Git custody closure computation exceeded {_GIT_TIMEOUT_SEC}s")
    if parse_error is not None:
        raise StateConflict(parse_error)
    if rev_code != 0 or cat_code != 0:
        detail = (cat_stderr or rev_stderr or b"").decode("utf-8", "replace").strip()[:300]
        raise StateConflict("platform Git custody closure object listing failed: " + detail)
    if not entries:
        raise StateConflict("platform Git custody closure has no objects")
    return entries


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
