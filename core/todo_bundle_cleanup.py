"""Removal rules for a producer's local ``todo_finish`` bundle after State custody commits.

One classifier and one unlink rule are shared by the backend's post-commit cleanup
(``core/state_external.py``) and the offline sweep tool (``tools/sweep_todo_bundles.py``).

A bundle is eligible for removal ONLY when all of these hold:

* its path is exactly
  ``<home>/dsh-drivers/<driver>/todo/finish/<attempt_id>/<attempt_id>.bundle``
  with safe single path components (no separators, ``..`` or NUL), no symlink in
  any component (including the final file), and the final object is a regular file;
  the path is derived from the State attempt row's registered ``owner_driver_id``
  and ``attempt_id``, never from a candidate report's ``git_bundle.path``;
* a fresh State read shows the attempt row settled with status exactly ``candidate``,
  ``artifact_kind == 'git-sha1'`` and ``artifact_ref`` equal to the bundle header's
  single head commit;
* a fresh State read shows that commit as present platform custody
  (``state_git_custody`` row with ``state='present'``) for the attempt's project.

Everything else is kept: failed/superseded/other status, artifact mismatch,
malformed or multi/zero-head bundles, legacy rows, missing custody rows, released
custody, unknown projects, missing files, symlinks/outside shape and unreadable
State (schema/query/sqlite errors). ``candidate.json`` is never touched.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import sqlite3
import stat

DRIVERS_DIRNAME = "dsh-drivers"
BUNDLE_SUFFIX = ".bundle"
HEADER_MAX_BYTES = 1 << 20
HEADER_LINE_MAX = 4096
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")

ELIGIBLE = "eligible"
NOT_CANDIDATE = "not-candidate"
OWNER_MISMATCH = "owner-mismatch"
ARTIFACT_MISMATCH = "artifact-mismatch"
NOT_IN_CUSTODY = "not-in-custody"
LEGACY = "legacy"
NO_ROW = "no-row"
RELEASED = "released"
MALFORMED = "malformed"
MISSING = "missing"
UNREADABLE = "unreadable"
UNSAFE = "unsafe"

KEPT_CATEGORIES = (NOT_CANDIDATE, OWNER_MISMATCH, ARTIFACT_MISMATCH, NOT_IN_CUSTODY,
                   LEGACY, NO_ROW, RELEASED, MALFORMED, MISSING, UNREADABLE, UNSAFE)


def safe_component(value) -> bool:
    """One plain path component: no separator, no '.'/'..', no NUL."""
    if not isinstance(value, str) or not value or value in {".", ".."}:
        return False
    if "/" in value or "\\" in value or "\x00" in value:
        return False
    return len(value.encode("utf-8", errors="surrogatepass")) <= 255


def bundle_path(home, driver_id, attempt_id) -> Path | None:
    """The exact eligible bundle path, or None when a component is unsafe."""
    if not safe_component(driver_id) or not safe_component(attempt_id):
        return None
    try:
        root = Path(home)
    except TypeError:
        return None
    return root / DRIVERS_DIRNAME / driver_id / "todo" / "finish" / attempt_id / f"{attempt_id}{BUNDLE_SUFFIX}"


@dataclass
class BundleClassification:
    category: str
    path: str = ""
    bytes: int = 0
    driver_id: str | None = None
    attempt_id: str | None = None
    head_commit: str | None = None
    detail: str = ""
    home: str | None = None
    dev: int | None = None
    inode: int | None = None
    deleted: bool = False
    unlink_error: str | None = None

    @property
    def eligible(self) -> bool:
        return self.category == ELIGIBLE

    def as_dict(self) -> dict:
        out = {"category": self.category, "path": self.path, "bytes": self.bytes}
        if self.driver_id is not None:
            out["driver_id"] = self.driver_id
        if self.attempt_id is not None:
            out["attempt_id"] = self.attempt_id
        if self.head_commit is not None:
            out["head_commit"] = self.head_commit
        if self.detail:
            out["detail"] = self.detail
        if self.deleted:
            out["deleted"] = True
        if self.unlink_error:
            out["unlink_error"] = self.unlink_error
        return out


def _lstat_component(path: Path) -> str:
    """Return 'ok', 'missing' or 'unsafe' for one path component (never follows symlinks)."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unsafe"
    if stat.S_ISLNK(info.st_mode):
        return "unsafe"
    return "ok"


def _open_regular_bundle(path: Path):
    """Open the final bundle without following symlinks.

    Returns ``(status, fd, stat_result)`` where status is 'ok', 'missing' or 'unsafe'.
    """
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing", None, None
    except OSError:
        return "unsafe", None, None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "unsafe", None, None
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return "missing", None, None
        return "unsafe", None, None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            os.close(fd)
            return "unsafe", None, None
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            os.close(fd)
            return "unsafe", None, None
    except OSError:
        os.close(fd)
        return "unsafe", None, None
    return "ok", fd, opened


def _parse_header(handle) -> tuple[list[str], list[str]]:
    """Parse a v2 bundle header from an open binary stream; raises ValueError if malformed."""
    first = handle.readline(HEADER_LINE_MAX + 1)
    if len(first) > HEADER_LINE_MAX or first != b"# v2 git bundle\n":
        raise ValueError("Git bundle header must be a standard v2 bundle")
    total = len(first)
    prereqs: list[str] = []
    heads: list[str] = []
    while True:
        line = handle.readline(HEADER_LINE_MAX + 1)
        if not line:
            raise ValueError("Git bundle header is truncated")
        total += len(line)
        if total > HEADER_MAX_BYTES or len(line) > HEADER_LINE_MAX:
            raise ValueError("Git bundle header is too large")
        if not line.endswith(b"\n"):
            raise ValueError("Git bundle header is malformed")
        if line == b"\n":
            break
        content = line[:-1]
        if b"\r" in content or content.startswith(b"@"):
            raise ValueError("Git bundle header is malformed")
        if content.startswith(b"-"):
            raw = content[1:].split(b" ", 1)[0]
            try:
                oid = raw.decode("ascii")
            except UnicodeDecodeError:
                raise ValueError("Git bundle prerequisite line is malformed") from None
            if not _COMMIT_RE.fullmatch(oid):
                raise ValueError("Git bundle prerequisite line is malformed")
            prereqs.append(oid)
            continue
        if content[40:41] == b" ":
            try:
                oid = content[:40].decode("ascii")
            except UnicodeDecodeError:
                oid = None
            if oid is not None and _COMMIT_RE.fullmatch(oid):
                ref_raw = content[41:]
                if (not ref_raw or b".." in ref_raw
                        or any(byte in b" \t\n\r\v\f" for byte in ref_raw)):
                    raise ValueError("Git bundle head line is malformed")
                heads.append(oid)
                continue
        lowered = content.lower()
        if any(marker in lowered for marker in (b"shallow", b"graft", b"alternate")):
            raise ValueError("Git bundle header contains a refused marker")
        raise ValueError("Git bundle header is malformed")
    return prereqs, heads


def _field(row, name: str, index: int):
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return row[index]


def _table_exists(conn, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _classify_state(conn, *, attempt_id: str, driver_id: str, head: str | None) -> tuple[str, str, str | None]:
    """Return (category, detail, head_commit) from fresh State facts."""
    row = conn.execute(
        "SELECT attempt_id, project_id, status, artifact_ref, artifact_kind, owner_driver_id "
        "FROM state_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        return NOT_CANDIDATE, "attempt not found", head
    project_id = _field(row, "project_id", 1)
    status = _field(row, "status", 2)
    artifact_ref = _field(row, "artifact_ref", 3)
    artifact_kind = _field(row, "artifact_kind", 4)
    owner = _field(row, "owner_driver_id", 5)
    if not isinstance(owner, str) or owner != driver_id:
        return OWNER_MISMATCH, "path driver is not the registered attempt owner", head
    if status != "candidate":
        return NOT_CANDIDATE, f"attempt status is {status!r}", head
    if artifact_kind != "git-sha1" or not isinstance(artifact_ref, str) or not _COMMIT_RE.fullmatch(artifact_ref):
        return ARTIFACT_MISMATCH, "attempt artifact is not a git-sha1 commit", head
    if head is None:
        return MALFORMED, "bundle header has no single head", head
    if head != artifact_ref:
        return ARTIFACT_MISMATCH, "bundle head does not match attempt artifact_ref", head
    if not _table_exists(conn, "state_projects"):
        raise sqlite3.OperationalError("state_projects table is missing")
    if conn.execute("SELECT 1 FROM state_projects WHERE project_id=?", (project_id,)).fetchone() is None:
        return NOT_IN_CUSTODY, "attempt project is unknown", head
    if not _table_exists(conn, "state_git_custody"):
        raise sqlite3.OperationalError("state_git_custody table is missing")
    custody = conn.execute(
        "SELECT state FROM state_git_custody WHERE project_id=? AND commit_sha=?",
        (project_id, artifact_ref)).fetchone()
    if custody is not None:
        state = _field(custody, "state", 0)
        if state == "present":
            return ELIGIBLE, "candidate artifact has present platform custody", artifact_ref
        if state == "released":
            return RELEASED, "platform custody was released", artifact_ref
        return NOT_IN_CUSTODY, "platform custody is not present", artifact_ref
    foreign = conn.execute(
        "SELECT project_id, state FROM state_git_custody WHERE commit_sha=? LIMIT 1",
        (artifact_ref,)).fetchone()
    if foreign is not None:
        return NOT_IN_CUSTODY, "custody row belongs to another project", artifact_ref
    if _table_exists(conn, "state_git_custody_releases") and conn.execute(
            "SELECT 1 FROM state_git_custody_releases WHERE commit_sha=?", (artifact_ref,)).fetchone():
        return RELEASED, "platform custody release record exists", artifact_ref
    if _table_exists(conn, "state_git_bundle_releases") and conn.execute(
            "SELECT 1 FROM state_git_bundle_releases WHERE commit_sha=?", (artifact_ref,)).fetchone():
        return RELEASED, "legacy bundle release record exists", artifact_ref
    if _table_exists(conn, "state_git_artifacts"):
        artifact = conn.execute(
            "SELECT retained_ref FROM state_git_artifacts WHERE commit_sha=?", (artifact_ref,)).fetchone()
        if artifact is not None:
            return LEGACY, "legacy State DB artifact row has no platform custody", artifact_ref
    return NO_ROW, "no platform custody row for this project and commit", artifact_ref


def classify_finish_bundle(conn, *, home, driver_id, attempt_id) -> BundleClassification:
    """Classify one exact finish-bundle path using fresh State facts.

    ``conn`` may be None only when the State database could not be opened; the
    path/file checks still run and the result is ``unreadable``. This function
    never raises for a path, bundle or State problem: those become kept categories.
    """
    base_result = BundleClassification(category=UNREADABLE, driver_id=driver_id,
                                       attempt_id=attempt_id, home=str(home) if home is not None else None)
    path = bundle_path(home, driver_id, attempt_id)
    if path is None:
        base_result.category = UNSAFE
        base_result.detail = "unsafe attempt or driver path component"
        return base_result
    base_result.path = str(path)
    current = Path(home)
    steps = [current, current / DRIVERS_DIRNAME, current / DRIVERS_DIRNAME / driver_id,
             current / DRIVERS_DIRNAME / driver_id / "todo",
             current / DRIVERS_DIRNAME / driver_id / "todo" / "finish",
             current / DRIVERS_DIRNAME / driver_id / "todo" / "finish" / attempt_id]
    for step in steps:
        state = _lstat_component(Path(step))
        if state == "missing":
            base_result.category = MISSING
            base_result.detail = "bundle path is incomplete"
            return base_result
        if state == "unsafe":
            base_result.category = UNSAFE
            base_result.detail = "symlink or non-directory in bundle path"
            return base_result
        try:
            info = os.lstat(step)
        except OSError:
            base_result.category = UNSAFE
            base_result.detail = "bundle path component is unreadable"
            return base_result
        if not stat.S_ISDIR(info.st_mode):
            base_result.category = UNSAFE
            base_result.detail = "bundle path component is not a directory"
            return base_result
    status, fd, info = _open_regular_bundle(path)
    if status == "missing":
        base_result.category = MISSING
        base_result.detail = "bundle file does not exist"
        return base_result
    if status == "unsafe" or fd is None:
        base_result.category = UNSAFE
        base_result.detail = "bundle path is not a regular non-symlink file"
        return base_result
    try:
        base_result.bytes = int(info.st_size)
        base_result.dev = int(info.st_dev)
        base_result.inode = int(info.st_ino)
        try:
            with os.fdopen(fd, "rb", buffering=4096) as handle:
                fd = -1
                _prereqs, heads = _parse_header(handle)
        except ValueError as exc:
            base_result.category = MALFORMED
            base_result.detail = str(exc)[:200]
            return base_result
        except OSError:
            base_result.category = MALFORMED
            base_result.detail = "bundle header is unreadable"
            return base_result
        if len(heads) != 1:
            base_result.category = MALFORMED
            base_result.detail = f"bundle header has {len(heads)} heads, expected exactly one"
            return base_result
        base_result.head_commit = heads[0]
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if conn is None:
        base_result.category = UNREADABLE
        base_result.detail = "State database is unreadable"
        return base_result
    try:
        category, detail, head = _classify_state(
            conn, attempt_id=attempt_id, driver_id=driver_id, head=base_result.head_commit)
    except Exception as exc:  # noqa: BLE001 - schema/query/sqlite errors all keep the file
        base_result.category = UNREADABLE
        base_result.detail = f"State read failed: {type(exc).__name__}"
        return base_result
    base_result.category = category
    base_result.detail = detail
    if head is not None:
        base_result.head_commit = head
    return base_result


def _unlink_exact(result: BundleClassification) -> None:
    """Unlink ``result``'s bundle using a no-symlink directory-fd walk."""
    if not (result.home and safe_component(result.driver_id) and safe_component(result.attempt_id)):
        raise OSError("unsafe bundle path components")
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(result.home, flags)
    try:
        for component in (DRIVERS_DIRNAME, result.driver_id, "todo", "finish", result.attempt_id):
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        name = f"{result.attempt_id}{BUNDLE_SUFFIX}"
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("bundle is not a regular file")
        if result.dev is not None and (info.st_dev, info.st_ino) != (result.dev, result.inode):
            raise OSError("bundle changed before unlink")
        os.unlink(name, dir_fd=fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def unlink_eligible(result: BundleClassification) -> BundleClassification:
    """Delete an ``eligible`` classification's exact bundle path, no-symlink walk."""
    if result.category != ELIGIBLE:
        raise ValueError(f"refusing to unlink a {result.category} bundle")
    _unlink_exact(result)
    result.deleted = True
    return result


def cleanup_candidate_bundle(store, attempt_id: str, *, home=None, apply: bool = True) -> BundleClassification:
    """Backend post-commit cleanup: derive path from State's owner+attempt, classify, unlink if eligible.

    The State read is fresh (a new read transaction after the custody commit) and
    contains no write lock. Any State-side failure returns an ``unreadable``
    classification; an unlink failure records ``unlink_error`` and keeps the file.
    """
    if home is None:
        from core.datadir import aitelier_home
        home = aitelier_home()
    home_str = str(home)
    try:
        with store.transaction() as conn:
            row = conn.execute(
                "SELECT attempt_id, owner_driver_id FROM state_attempts WHERE attempt_id=?",
                (attempt_id,)).fetchone()
            if row is None:
                return BundleClassification(category=NOT_CANDIDATE, detail="attempt not found",
                                            attempt_id=attempt_id, home=home_str)
            owner = _field(row, "owner_driver_id", 1)
            row_attempt = _field(row, "attempt_id", 0)
            if not isinstance(owner, str) or not safe_component(owner):
                return BundleClassification(category=OWNER_MISMATCH,
                                            detail="attempt has no safe registered owner driver",
                                            attempt_id=attempt_id, home=home_str)
            result = classify_finish_bundle(conn, home=home_str, driver_id=owner,
                                            attempt_id=row_attempt if isinstance(row_attempt, str) else attempt_id)
    except Exception as exc:  # noqa: BLE001 - unreadable State keeps the bundle
        return BundleClassification(category=UNREADABLE, detail=f"State read failed: {type(exc).__name__}",
                                    attempt_id=attempt_id, home=home_str)
    if result.category == ELIGIBLE and apply:
        try:
            unlink_eligible(result)
        except OSError as exc:
            result.unlink_error = f"{type(exc).__name__}: {str(exc)[:200]}"
    return result


__all__ = [
    "DRIVERS_DIRNAME", "BUNDLE_SUFFIX",
    "ELIGIBLE", "KEPT_CATEGORIES", "BundleClassification", "safe_component", "bundle_path",
    "classify_finish_bundle", "unlink_eligible", "cleanup_candidate_bundle",
]
