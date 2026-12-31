"""Authorized source boundary, exact Git manifest, staging and rollback sync."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import PROBE_AUTOLOAD_LINE, PROBE_FILENAME
from .config import Config, PreviewError
from .envelope import (json_bytes, sha256_bytes,
                       validate_no_symlink_ancestors)

HEX40 = re.compile(r"^[0-9a-f]{40}$")

# Local server-side deny-list matched BEFORE any content is copied.  A hit is
# refused as ``secret_path_refused`` and file contents never enter the answer.
DEFAULT_SECRET_PATTERNS = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa", "id_rsa.*", "id_ed25519*", "id_ecdsa*", "*.ppk",
    ".netrc", ".git-credentials", ".npmrc", ".pypirc",
    "credentials", "credentials.*", "*secret*.txt", "*.token", "*.secrets",
    ".ssh", "authorized_keys", "known_hosts",
)


def _secret_patterns(cfg: Config) -> list[str]:
    return [p.lower() for p in (*DEFAULT_SECRET_PATTERNS, *cfg.secret_patterns)]


def is_secret_path(rel: str, cfg: Config) -> bool:
    low = rel.lower()
    base = low.rsplit("/", 1)[-1]
    for pat in _secret_patterns(cfg):
        if fnmatch.fnmatch(low, pat) or fnmatch.fnmatch(base, pat):
            return True
        if any(fnmatch.fnmatch(part, pat) for part in low.split("/")):
            return True
    return False


def _refuse(code: str, detail: str, **kw) -> PreviewError:
    return PreviewError(code, detail, blocked_by=kw.pop("blocked_by", code), **kw)


def validate_relpath(rel: str) -> str:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise _refuse("source_boundary", "invalid relative path in source")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise _refuse("source_boundary", "absolute path refused in source")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise _refuse("source_boundary", "path traversal refused in source")
    return rel


def _lstat_regular(path: Path, rel: str) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _refuse("source_boundary", f"cannot stat source path {rel}: {exc.strerror}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise _refuse("symlink_refused", f"symlink refused: {rel}")
    if not stat.S_ISREG(st.st_mode):
        raise _refuse("symlink_refused", f"non-regular file refused: {rel}")
    if st.st_nlink != 1:
        raise _refuse("symlink_refused", f"hard-linked file refused: {rel}")
    return st


def _check_no_symlink_prefix(base: Path, rel: str) -> Path:
    """Every component below `base` must be real (no symlink), result inside base."""
    validate_relpath(rel)
    cur = base
    for part in rel.split("/"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _refuse("source_boundary", f"cannot inspect path {rel}: {exc.strerror}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise _refuse("symlink_refused", f"symlink in path refused: {rel}")
    resolved_base = Path(os.path.realpath(base))
    resolved = Path(os.path.realpath(base / rel))
    if os.path.commonpath([str(resolved_base), str(resolved)]) != str(resolved_base):
        raise _refuse("source_boundary", f"path escapes its root: {rel}")
    return base / rel


def _check_arg_symlinks(raw: str) -> None:
    """Refuse a symlink component in the caller-supplied absolute path."""
    if not os.path.isabs(raw):
        raise _refuse("source_boundary", "worktree must be an absolute path")
    if any(part in ("..", ".") for part in raw.split("/")):
        raise _refuse("source_boundary", "path traversal refused in worktree path")
    cur = Path("/")
    for part in [p for p in raw.split("/") if p]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise _refuse("symlink_refused", "symlink ancestor refused in worktree path")


def _git_env() -> dict:
    """Minimal allowlisted Git environment; never inherit worker secrets."""
    return {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LC_ALL": "C",
        "LANG": "C",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def git_run(worktree: Path, args: list[str], *, timeout: float = 60.0,
            check: bool = True) -> bytes:
    env = _git_env()
    try:
        cp = subprocess.run(["git", "-C", str(worktree), *args],
                            capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise _refuse("source_boundary", "git binary unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise _refuse("source_boundary", "git inspection timed out") from exc
    if check and cp.returncode != 0:
        detail = (cp.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise _refuse("source_boundary",
                      "not a readable git worktree: " +
                      (detail[0][:200] if detail else f"git exited {cp.returncode}"))
    return cp.stdout


def authorize_worktree(raw: str, cfg: Config) -> Path:
    """Canonicalize and authorize the source worktree before any read/effect."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise _refuse("source_boundary", "worktree path is required")
    _check_arg_symlinks(raw)
    resolved = Path(os.path.realpath(raw))
    if not cfg.authorized_roots:
        raise _refuse("not_authorized", "no authorized source root is configured",
                      blocked_by="not_authorized")
    if not any(os.path.commonpath([str(resolved), str(root)]) == str(root)
               for root in cfg.authorized_roots):
        raise _refuse("source_boundary",
                      "worktree is outside the configured authorized source roots")
    if os.path.islink(resolved) or not resolved.is_dir():
        raise _refuse("source_boundary", "worktree is not a real directory")
    top = git_run(resolved, ["rev-parse", "--show-toplevel"]).decode().strip()
    if os.path.realpath(top) != str(resolved):
        raise _refuse("source_boundary", "path is not a git worktree root")
    commit = git_run(resolved, ["rev-parse", "HEAD"]).decode().strip()
    tree = git_run(resolved, ["rev-parse", "HEAD^{tree}"]).decode().strip()
    if not HEX40.match(commit) or not HEX40.match(tree):
        raise _refuse("source_boundary", "git HEAD commit/tree is unreadable")
    return resolved


@dataclass
class Manifest:
    worktree: Path
    commit: str
    tree: str
    dirty: bool
    untracked_policy: str
    entries: list[dict]
    sha256: str
    path_count: int
    project_config_sha256: str

    def by_path(self) -> dict[str, dict]:
        return {e["path"]: e for e in self.entries}

    def source_identity(self) -> dict:
        return {
            "commit": self.commit,
            "tree": self.tree,
            "dirty": self.dirty,
            "untracked_policy": self.untracked_policy,
            "sync_manifest_sha256": self.sha256,
            "path_count": self.path_count,
        }


def _nested_project_boundary(worktree: Path) -> None:
    """Walk the real tree: refuse symlinks/non-regular specials and nested projects."""
    root = str(worktree)
    try:
        for dirpath, dirnames, filenames in os.walk(root, topdown=True,
                                                    followlinks=False,
                                                    onerror=lambda e: (_ for _ in ()).throw(e)):
            here = Path(dirpath)
            rel_dir = here.relative_to(worktree).as_posix()
            if here == worktree:
                dirnames[:] = [d for d in dirnames if d not in (".git", ".godot")]
            else:
                dirnames[:] = [d for d in dirnames if d not in (".git", ".godot")]
            keep = []
            for d in sorted(dirnames):
                child = here / d
                try:
                    st = os.lstat(child)
                except OSError as exc:
                    raise _refuse("source_boundary",
                                  f"cannot inspect source directory: {exc.strerror}") from exc
                if stat.S_ISLNK(st.st_mode):
                    raise _refuse("symlink_refused",
                                  f"symlink directory refused: {(Path(rel_dir) / d).as_posix()}")
                keep.append(d)
            dirnames[:] = keep
            if here != worktree and "project.godot" in filenames:
                rel = (Path(rel_dir) / "project.godot").as_posix()
                raise _refuse("other_project_refused",
                              f"nested project boundary refused: {rel}")
            for name in filenames:
                p = here / name
                rel = p.relative_to(worktree).as_posix()
                try:
                    st = os.lstat(p)
                except OSError as exc:
                    raise _refuse("source_boundary",
                                  f"cannot stat source path {rel}: {exc.strerror}") from exc
                if stat.S_ISLNK(st.st_mode):
                    raise _refuse("symlink_refused", f"symlink refused: {rel}")
                if not stat.S_ISREG(st.st_mode):
                    raise _refuse("symlink_refused", f"non-regular file refused: {rel}")
                if st.st_nlink != 1:
                    raise _refuse("symlink_refused", f"hard-linked file refused: {rel}")
    except OSError as exc:
        raise _refuse("source_boundary", f"cannot walk source worktree: {exc.strerror}") from exc


def _read_stable(path: Path, rel: str) -> bytes:
    try:
        before = os.lstat(path)
    except OSError as exc:
        raise _refuse("source_boundary", f"cannot stat {rel}: {exc.strerror}") from exc
    if stat.S_ISLNK(before.st_mode):
        raise _refuse("symlink_refused", f"symlink refused: {rel}")
    if not stat.S_ISREG(before.st_mode):
        raise _refuse("symlink_refused", f"non-regular file refused: {rel}")
    if before.st_nlink != 1:
        raise _refuse("symlink_refused", f"hard-linked file refused: {rel}")
    try:
        data = path.read_bytes()
        after = os.lstat(path)
    except OSError as exc:
        raise _refuse("source_changed", f"source changed while reading {rel}") from exc
    if (before.st_size, before.st_mtime_ns, before.st_ino, before.st_mode,
        before.st_nlink) != \
            (after.st_size, after.st_mtime_ns, after.st_ino, after.st_mode,
             after.st_nlink) or \
            len(data) != before.st_size:
        raise _refuse("source_changed", f"source changed while reading {rel}")
    return data


def _git_status_dirty(worktree: Path) -> bool:
    out = git_run(worktree, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    return bool(out.strip(b"\x00"))


def build_manifest(worktree: Path, untracked_policy: str, cfg: Config) -> Manifest:
    if untracked_policy not in ("include-nonignored", "refuse"):
        raise _refuse("source_boundary", "untracked policy must be include-nonignored or refuse")
    worktree = Path(worktree)
    commit = git_run(worktree, ["rev-parse", "HEAD"]).decode().strip()
    tree = git_run(worktree, ["rev-parse", "HEAD^{tree}"]).decode().strip()
    if not HEX40.match(commit) or not HEX40.match(tree):
        raise _refuse("source_boundary", "git HEAD commit/tree is unreadable")
    _nested_project_boundary(worktree)
    root_cfg = worktree / "project.godot"
    root_st = _lstat_regular(root_cfg, "project.godot") if os.path.lexists(root_cfg) else None
    if root_st is None:
        raise _refuse("source_boundary", "project.godot is required at the worktree root")
    status_before = git_run(worktree, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    dirty = bool(status_before.strip(b"\x00"))
    if untracked_policy == "refuse" and dirty:
        raise _refuse("source_boundary",
                      "worktree has dirty or untracked content with --untracked refuse")

    head_paths = {p for p in git_run(worktree, ["ls-tree", "-r", "-z", "--name-only", "HEAD"])
                  .decode("utf-8", "surrogateescape").split("\x00") if p}
    index_paths = {p for p in git_run(worktree, ["ls-files", "-z"])
                   .decode("utf-8", "surrogateescape").split("\x00") if p}
    untracked_paths = {p for p in git_run(
        worktree, ["ls-files", "-z", "--others", "--exclude-standard"])
        .decode("utf-8", "surrogateescape").split("\x00") if p}
    changed_head = {p for p in git_run(worktree, ["diff", "--name-only", "-z", "HEAD", "--"])
                    .decode("utf-8", "surrogateescape").split("\x00") if p}

    def excluded(rel: str) -> bool:
        return any(part in (".git", ".godot") for part in rel.split("/"))

    candidates: dict[str, str] = {}
    for rel in sorted((head_paths | index_paths) - untracked_paths):
        if excluded(rel):
            continue
        validate_relpath(rel)
        candidates[rel] = "tracked"
    for rel in sorted(untracked_paths):
        if excluded(rel):
            continue
        validate_relpath(rel)
        candidates[rel] = "untracked"

    entries: list[dict] = []
    file_count = 0
    project_sha: str | None = None
    for rel in sorted(candidates):
        kind = candidates[rel]
        if is_secret_path(rel, cfg):
            raise _refuse("secret_path_refused", f"configured secret path refused: {rel}")
        abs_path = _check_no_symlink_prefix(worktree, rel)
        if not os.path.lexists(abs_path):
            if kind == "untracked":
                continue
            entries.append({"path": rel, "kind": "deleted", "mode": None, "size": 0,
                            "sha256": None, "tracked": True, "change": "deleted"})
            continue
        st = _lstat_regular(abs_path, rel)
        data = _read_stable(abs_path, rel)
        mode = stat.S_IMODE(st.st_mode) & 0o777
        digest = sha256_bytes(data)
        if kind == "untracked":
            change = "untracked"
        elif rel in changed_head or rel not in head_paths:
            change = "modified"
        else:
            change = "clean"
        entries.append({"path": rel, "kind": "file", "mode": mode, "size": len(data),
                        "sha256": digest, "tracked": kind == "tracked", "change": change})
        file_count += 1
        if rel == "project.godot":
            project_sha = digest

    if project_sha is None:
        raise _refuse("source_boundary", "project.godot is required at the worktree root")
    commit_after = git_run(worktree, ["rev-parse", "HEAD"]).decode().strip()
    tree_after = git_run(worktree, ["rev-parse", "HEAD^{tree}"]).decode().strip()
    status_after = git_run(worktree, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if (commit, tree, status_before) != (commit_after, tree_after, status_after):
        raise _refuse("source_changed", "source changed while computing the manifest")
    entries.sort(key=lambda e: e["path"])
    digest = sha256_bytes(json_bytes(entries))
    return Manifest(worktree=worktree, commit=commit, tree=tree, dirty=dirty,
                    untracked_policy=untracked_policy, entries=entries, sha256=digest,
                    path_count=file_count, project_config_sha256=project_sha)


def stage_manifest(manifest: Manifest, staging_dir: Path) -> Path:
    """Write every regular file of `manifest` into a private staging copy."""
    root = staging_dir / "proj"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, mode=0o700)
    os.chmod(root, 0o700)
    for entry in manifest.entries:
        if entry["kind"] != "file":
            continue
        rel = validate_relpath(entry["path"])
        src = manifest.worktree / rel
        data = _read_stable(src, rel)
        if sha256_bytes(data) != entry["sha256"]:
            raise _refuse("source_changed", f"source changed before staging: {rel}")
        dest = root / rel
        parent = dest.parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700)
        # Refuse if a symlink somehow exists in staging (should not happen).
        write_mode = 0o700 if (entry["mode"] & 0o111) else 0o600
        with dest.open("wb") as fh:
            fh.write(data)
        os.chmod(dest, write_mode)
    return root


def _apply_write(path: Path, data: bytes, mode: int) -> None:
    """Hookable private file write used by apply_sync (tests may fail it)."""
    path = Path(path)
    validate_no_symlink_ancestors(path, include_self=False)
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        lst = None
    if lst is not None and (stat.S_ISLNK(lst.st_mode) or
                            not stat.S_ISREG(lst.st_mode)):
        raise OSError(f"refusing non-regular write target: {path}")
    tmp_fd = -1
    tmp = None
    try:
        for _ in range(100):
            tmp = path.with_name(
                f".{path.name}.tmp.{secrets.token_hex(12)}")
            try:
                tmp_fd = os.open(
                    str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                    os.O_NOFOLLOW | os.O_CLOEXEC, mode)
                break
            except FileExistsError:
                continue
        if tmp_fd < 0:
            raise OSError(f"could not allocate private temp file for {path.name}")
        os.fchmod(tmp_fd, mode)
        with os.fdopen(tmp_fd, "wb") as fh:
            tmp_fd = -1
            fh.write(data)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp_fd >= 0:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def apply_sync(source_root: Path, old_entries: list[dict], new_entries: list[dict],
               staged_root: Path, *, backups_out: list | None = None) -> dict:
    """Apply add/update/delete with rollback; old files kept until commit.

    When `backups_out` is supplied, every previous file/deletion snapshot is
    appended there and retained after success so a caller can roll the whole
    applied generation back if a later step (e.g. runtime restart) fails.
    """
    if os.path.islink(source_root) or not source_root.is_dir():
        raise _refuse("source_boundary", "session source root is not a real directory")
    old = {e["path"]: e for e in old_entries}
    new = {e["path"]: e for e in new_entries}
    updates, deletes = [], []
    for rel, entry in new.items():
        if entry["kind"] != "file":
            continue
        prev = old.get(rel)
        if prev is None or prev.get("kind") != "file" or \
                prev.get("sha256") != entry["sha256"] or prev.get("mode") != entry["mode"]:
            updates.append(rel)
    for rel, prev in old.items():
        if prev.get("kind") != "file":
            continue
        cur = new.get(rel)
        if cur is None or cur.get("kind") != "file":
            deletes.append(rel)
    updates.sort()
    deletes.sort()

    # Preflight every destination path BEFORE touching anything.
    dests: dict[str, Path] = {}
    for rel in updates + deletes:
        dests[rel] = _check_no_symlink_prefix(source_root, rel)
    for rel in updates:
        if os.path.lexists(dests[rel]) and not dests[rel].is_file():
            raise _refuse("sync_apply_failed",
                          f"destination is not a regular file: {rel}",
                          blocked_by="source_boundary")

    backups: list[tuple[Path, bytes | None, int]] = (
        backups_out if backups_out is not None else [])
    applied_backups = backups
    try:
        for rel in updates:
            dest = dests[rel]
            staged = staged_root / rel
            try:
                data = staged.read_bytes()
            except OSError as exc:
                raise OSError(f"staged file unreadable: {rel}") from exc
            entry = new[rel]
            if sha256_bytes(data) != entry["sha256"]:
                raise OSError(f"staged file digest mismatch: {rel}")
            prev_bytes, prev_mode = None, 0o600
            if os.path.lexists(dest):
                prev_bytes = dest.read_bytes()
                prev_mode = stat.S_IMODE(os.lstat(dest).st_mode)
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_mode = 0o700 if (entry["mode"] & 0o111) else 0o600
            # Snapshot before touching the destination so a failed write is
            # also restored (or removed if newly created).
            applied_backups.append((dest, prev_bytes, prev_mode))
            _apply_write(dest, data, write_mode)
        for rel in deletes:
            dest = dests[rel]
            if not os.path.lexists(dest):
                continue
            if os.path.islink(dest) or not dest.is_file():
                raise OSError(f"delete target is not a regular file: {rel}")
            prev_bytes = dest.read_bytes()
            prev_mode = stat.S_IMODE(os.lstat(dest).st_mode)
            applied_backups.append((dest, prev_bytes, prev_mode))
            dest.unlink()
    except BaseException as exc:
        rollback_errors = []
        for dest, prev_bytes, prev_mode in reversed(applied_backups):
            try:
                if prev_bytes is None:
                    if os.path.lexists(dest) and not dest.is_dir():
                        dest.unlink()
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    if os.path.lexists(dest) and dest.is_dir():
                        raise OSError("directory in rollback path")
                    _apply_write(dest, prev_bytes, prev_mode)
            except OSError as rbe:
                rollback_errors.append(str(rbe))
        if rollback_errors:
            # Source may be mixed old/new.  Keep every backup snapshot for the
            # caller-level recovery, and propagate the partial-apply state so
            # it cannot claim the previous generation was preserved.
            detail = (f"sync apply failed and rollback had errors: {exc}; "
                      f"rollback errors: {len(rollback_errors)}")
            err = PreviewError(
                "sync_apply_failed", detail, status="failed",
                blocked_by="source_boundary", needs_reconciliation=True,
                extra={"partial_apply": True,
                       "rollback_errors": rollback_errors[:8],
                       "rollback_material_preserved": True,
                       "previous_generation_preserved": False})
            setattr(err, "partial_apply", True)
            setattr(err, "rollback_backups", list(applied_backups))
            raise err from exc
        detail = f"sync apply failed and was rolled back: {exc}"
        if backups_out is not None:
            backups_out.clear()
        if isinstance(exc, PreviewError):
            raise
        raise _refuse("sync_apply_failed", detail, blocked_by="source_boundary") from exc
    return {"updated": updates, "deleted": deletes}


def restore_snapshot(backups: list) -> list[str]:
    """Restore previous bytes/deletions from an apply_sync snapshot (reverse order)."""
    errors: list[str] = []
    for dest, prev_bytes, prev_mode in reversed(backups):
        try:
            if prev_bytes is None:
                if os.path.lexists(dest):
                    if dest.is_dir():
                        shutil.rmtree(dest)
                    else:
                        dest.unlink()
            else:
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if os.path.lexists(dest) and dest.is_dir():
                    shutil.rmtree(dest)
                _apply_write(dest, prev_bytes, prev_mode)
        except OSError as exc:
            errors.append(f"{dest.name}: {exc}")
    return errors


_PROBE_LINE_BYTES = PROBE_AUTOLOAD_LINE.encode("utf-8")


def has_probe_autoload(raw: bytes) -> bool:
    return _PROBE_LINE_BYTES in raw


def _find_autoload_header(raw: bytes):
    """Locate an actual [autoload] header line (not an inline comment)."""
    token = b"[autoload]"
    search = 0
    while True:
        idx = raw.find(token, search)
        if idx < 0:
            return None
        line_start = raw.rfind(b"\n", 0, idx) + 1
        prefix = raw[line_start:idx]
        if prefix.strip() == b"":
            nl_idx = raw.find(b"\n", idx + len(token))
            if nl_idx < 0:
                nl = b"\r\n" if b"\r\n" in raw else b"\n"
                return line_start, len(raw), nl, False
            nl = b"\r\n" if (nl_idx > 0 and
                              raw[nl_idx - 1:nl_idx] == b"\r") else b"\n"
            return line_start, nl_idx + 1, nl, True
        search = idx + len(token)


def inject_probe_bytes(raw: bytes) -> bytes:
    """Inject the preview autoload without newline/text normalization."""
    if _PROBE_LINE_BYTES in raw:
        return raw
    header = _find_autoload_header(raw)
    if header is not None:
        _line_start, line_end, nl, had_nl = header
        if had_nl:
            return raw[:line_end] + _PROBE_LINE_BYTES + nl + raw[line_end:]
        return raw + nl + _PROBE_LINE_BYTES + nl
    nl = b"\r\n" if b"\r\n" in raw else b"\n"
    out = raw
    if out and not out.endswith(b"\n"):
        out += nl
    out += b"[autoload]" + nl + _PROBE_LINE_BYTES + nl
    return out


def probe_original_candidates(raw: bytes) -> set[bytes]:
    """All byte-exact originals that our probe injection may have transformed."""
    if _PROBE_LINE_BYTES not in raw:
        return {raw}
    cands: set[bytes] = set()
    lines = raw.splitlines(keepends=True)
    kept = b"".join(
        ln for ln in lines
        if ln.rstrip(b"\r\n").strip() != _PROBE_LINE_BYTES)
    cands.add(kept)
    for nl in (b"\n", b"\r\n"):
        markers = (
            b"[autoload]" + nl + _PROBE_LINE_BYTES + nl,
            nl + b"[autoload]" + nl + _PROBE_LINE_BYTES + nl,
            nl + nl + b"[autoload]" + nl + _PROBE_LINE_BYTES + nl,
        )
        for marker in markers:
            if raw.endswith(marker):
                prefix = raw[:-len(marker)]
                cands.add(prefix)
                if marker.startswith(nl) and prefix.endswith(nl):
                    cands.add(prefix[:-len(nl)])
        suffixes = (
            b"[autoload]" + nl,
            nl + b"[autoload]" + nl,
            nl + nl + b"[autoload]" + nl,
        )
        for suffix in suffixes:
            if kept.endswith(suffix):
                pre = kept[:-len(suffix)]
                cands.add(pre)
                if pre.endswith(nl):
                    cands.add(pre[:-len(nl)])
        if kept.endswith(nl):
            cands.add(kept[:-len(nl)])
    return cands


def strip_probe_bytes(raw: bytes) -> bytes:
    """Best-effort byte-exact inverse of ``inject_probe_bytes``."""
    if _PROBE_LINE_BYTES not in raw:
        return raw
    lines = raw.splitlines(keepends=True)
    out = b"".join(
        ln for ln in lines
        if ln.rstrip(b"\r\n").strip() != _PROBE_LINE_BYTES)
    for nl in (b"\n", b"\r\n"):
        for suffix in (b"[autoload]" + nl, nl + b"[autoload]" + nl,
                       nl + nl + b"[autoload]" + nl):
            if out.endswith(suffix):
                return out[:-len(suffix)]
    return out


def save_manifest_entries(session_dir: Path, entries: list[dict]) -> str:
    from .envelope import write_private_file
    data = json_bytes(entries)
    write_private_file(session_dir / "manifest.json", data)
    return sha256_bytes(data)


def read_committed_manifest(session_dir: Path, *,
                            expected_sha256: str | None = None
                            ) -> tuple[bytes, list[dict], str]:
    """Read and validate manifest.json safely; return (raw, entries, digest)."""
    path = session_dir / "manifest.json"
    try:
        validate_no_symlink_ancestors(path, include_self=False)
        lst = os.lstat(path)
    except OSError as exc:
        raise _manifest_invalid("unreadable or unsafe path") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or \
            lst.st_nlink != 1:
        raise _manifest_invalid("not a private regular file")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _manifest_invalid("unreadable committed manifest") from exc
    digest = sha256_bytes(raw)
    if expected_sha256 is not None and digest != expected_sha256:
        raise _manifest_invalid("digest does not match committed session record")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _manifest_invalid("invalid JSON") from exc
    if not isinstance(data, list) or not data:
        raise _manifest_invalid("not a non-empty list")
    seen_paths: set[str] = set()
    has_project = False
    for entry in data:
        if not isinstance(entry, dict):
            raise _manifest_invalid("malformed entry")
        if not isinstance(entry.get("path"), str) or not entry["path"]:
            raise _manifest_invalid("entry missing path")
        rel = validate_relpath(entry["path"])
        if rel != entry["path"]:
            raise _manifest_invalid("entry path is not canonical")
        if rel in seen_paths:
            raise _manifest_invalid("duplicate entry path")
        seen_paths.add(rel)
        kind = entry.get("kind")
        if kind not in ("file", "deleted"):
            raise _manifest_invalid("entry has invalid kind")
        if kind == "file":
            if not isinstance(entry.get("sha256"), str) or \
                    not re.match(r"^[0-9a-f]{64}$", entry["sha256"]):
                raise _manifest_invalid("file entry has invalid sha256")
            if rel == "project.godot":
                has_project = True
    if not has_project:
        raise _manifest_invalid("manifest missing project.godot")
    return raw, data, digest


def _manifest_invalid(detail: str) -> PreviewError:
    return PreviewError(
        "manifest_invalid",
        f"committed manifest is missing or corrupt: {detail}",
        status="failed", blocked_by="owner_lost_requires_reconciliation",
        error="committed preview manifest requires reconciliation",
        owner_kind="owner_lost", needs_reconciliation=True)


def load_manifest_entries(session_dir: Path, *,
                          expected_sha256: str | None = None) -> list[dict]:
    _raw, data, _digest = read_committed_manifest(
        session_dir, expected_sha256=expected_sha256)
    return data

def source_mismatches(source_root: Path, entries: list[dict], *,
                      allow_unexpected: bool = False) -> list[str]:
    """Compare actual session source files against committed manifest entries.

    ``allow_unexpected`` preserves the documented policy that an unmanifested
    stray file in the session source is ignored during ordinary reloads; failed
    rollback reconciliation always requires an exact manifest match.
    """
    mismatches: list[str] = []
    try:
        validate_no_symlink_ancestors(source_root, include_self=True)
    except OSError as exc:
        return [f"unsafe source path: {exc}"]
    if not source_root.is_dir():
        return ["session source root is missing or not a directory"]
    expected = {e["path"]: e for e in entries
                if isinstance(e, dict) and e.get("kind") == "file"}
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(source_root, topdown=True,
                                                 followlinks=False):
        here = Path(dirpath)
        if here == source_root:
            dirnames[:] = [d for d in dirnames if d != ".godot"]
        for d in list(dirnames):
            dp = here / d
            rel = dp.relative_to(source_root).as_posix()
            try:
                st = os.lstat(dp)
            except OSError:
                mismatches.append(f"unreadable source directory: {rel}")
                dirnames.remove(d)
                continue
            if stat.S_ISLNK(st.st_mode):
                mismatches.append(f"symlink source directory: {rel}")
                dirnames.remove(d)
        for name in filenames:
            p = here / name
            rel = p.relative_to(source_root).as_posix()
            if rel == PROBE_FILENAME:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                mismatches.append(f"unreadable source file: {rel}")
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or \
                    st.st_nlink != 1:
                mismatches.append(f"non-private source file: {rel}")
                seen.add(rel)
                continue
            if rel not in expected:
                if not allow_unexpected:
                    mismatches.append(f"unexpected source file: {rel}")
                seen.add(rel)
                continue
            seen.add(rel)
            try:
                fd = os.open(str(p), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    with os.fdopen(fd, "rb") as fh:
                        data = fh.read()
                except BaseException:
                    raise
                expected_sha = expected[rel].get("sha256")
                if rel == "project.godot":
                    if not has_probe_autoload(data):
                        mismatches.append(
                            "project.godot missing preview probe autoload")
                    elif not any(sha256_bytes(c) == expected_sha
                                 for c in probe_original_candidates(data)):
                        mismatches.append(f"content mismatch: {rel}")
                elif sha256_bytes(data) != expected_sha:
                    mismatches.append(f"content mismatch: {rel}")
            except OSError:
                mismatches.append(f"unreadable source file: {rel}")
    for rel in sorted(expected):
        if rel not in seen:
            mismatches.append(f"missing source file: {rel}")
    probe_path = source_root / PROBE_FILENAME
    try:
        pst = os.lstat(probe_path)
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISREG(pst.st_mode):
            mismatches.append("preview probe is not a private regular file")
    except OSError:
        mismatches.append("preview probe missing")
    return sorted(set(mismatches))


def check_manifest_change(old_session: dict, manifest: Manifest) -> bool:
    old_src = old_session.get("source") or {}
    return (old_src.get("sync_manifest_sha256") != manifest.sha256 or
            old_src.get("commit") != manifest.commit or
            old_src.get("tree") != manifest.tree or
            old_session.get("untracked_policy") != manifest.untracked_policy)
