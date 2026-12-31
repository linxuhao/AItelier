"""JSON result envelope (``dev-preview-session/v0``) and small shared helpers."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat as _stat
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import RESPONSE_BYTES_LIMIT, SCHEMA


def sanitize_text(value, limit: int | None = None) -> str | None:
    """Make arbitrary strings (including surrogateescape argv) UTF-8 safe."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    if limit is not None and len(text) > limit:
        text = text[:limit]
    return text

def utc_now() -> str:
    return utc_iso(None)


def utc_iso(epoch: float | None) -> str:
    dt = datetime.now(timezone.utc) if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def bounded_text(value: str, limit: int) -> str:
    raw = value.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return value
    kept = raw[-limit:].decode("utf-8", errors="replace") if limit else ""
    return kept


def bounded_state(value, limit: int = 2048) -> dict:
    """Bound a state snapshot so one game object cannot blow the envelope."""
    try:
        encoded = json_bytes(value)
    except (TypeError, ValueError):
        return {"truncated": True, "preview": str(value)[:limit // 2]}
    if len(encoded) <= limit:
        return value if isinstance(value, dict) else {"value": value}
    text = encoded[: max(0, limit - 64)].decode("utf-8", errors="ignore")
    return {"truncated": True, "json_prefix": text, "original_bytes": len(encoded)}


def identity_block(cfg, operation_id: str, session: dict | None = None,
                   requested_session: str | None = None) -> dict:
    if session:
        return {
            "session_id": sanitize_text(session.get("session_id")),
            "worker_id": sanitize_text(session.get("worker_id")),
            "attempt_id": sanitize_text(session.get("attempt_id")),
            "project_id": sanitize_text(session.get("project_id")),
            "owner": sanitize_text(session.get("owner")),
            "operation_id": sanitize_text(operation_id),
        }
    return {
        "session_id": sanitize_text(requested_session),
        "worker_id": sanitize_text(cfg.worker_id),
        "attempt_id": sanitize_text(cfg.attempt_id),
        "project_id": sanitize_text(cfg.project_id),
        "owner": sanitize_text(cfg.owner),
        "operation_id": sanitize_text(operation_id),
    }


def source_block(session: dict | None) -> dict | None:
    if not session:
        return None
    src = session.get("source") or {}
    return {
        "commit": src.get("commit"),
        "tree": src.get("tree"),
        "dirty": bool(src.get("dirty")),
        "untracked_policy": src.get("untracked_policy"),
        "sync_manifest_sha256": src.get("sync_manifest_sha256"),
        "path_count": int(src.get("path_count") or 0),
        "generation": int(session.get("generation") or 0),
    }


def runtime_block(cfg, session: dict | None) -> dict | None:
    if not session:
        return None
    rt = session.get("runtime") or {}
    verified = False
    if rt.get("state") == "running" and rt.get("pid"):
        try:
            from .runtime import runtime_alive
            sid = session.get("session_id")
            sdir = cfg.sessions_dir / sid
            verified = bool(runtime_alive(rt, cfg, sdir, sid))
        except Exception:
            verified = False
    return {
        "state": rt.get("state") or "stopped",
        "verified": verified,
        "pid": rt.get("pid"),
        "started_utc": rt.get("started_utc"),
        "render_backend": rt.get("render_backend") or "cpu",
        "render_gl_device": sanitize_text(rt.get("render_gl_device")),
        "mode": rt.get("mode") or session.get("runtime_mode"),
        "display": sanitize_text(rt.get("display")),
    }


def base_envelope(cfg, command: str, operation_id: str, *, session: dict | None = None,
                  requested_session: str | None = None, status: str = "ok",
                  ok: bool = True) -> dict:
    return {
        "schema": SCHEMA,
        "command": sanitize_text(command, 64) or "unknown",
        "ok": ok,
        "status": status,
        "timestamp_utc": utc_now(),
        "identity": identity_block(cfg, operation_id, session, requested_session),
        "source": source_block(session),
        "slot": None,
        "runtime": runtime_block(cfg, session),
        "result": {},
        "evidence": {"screenshots": [], "logs": [], "state_snapshot": {}},
        "refusal": None,
        "limits": {
            "response_bytes": RESPONSE_BYTES_LIMIT,
            "log_tail_bytes": cfg.log_tail_bytes,
            "screenshot_base64": False,
        },
    }


def _shrink(env: dict) -> bool:
    """One bounded truncation step; returns False when nothing else can shrink."""
    limits = env.setdefault("limits", {})
    limits["truncated"] = True
    ev = env.setdefault("evidence", {})
    for entry in ev.get("logs") or []:
        tail = entry.get("tail") or ""
        if len(tail) > 256:
            entry["tail"] = bounded_text(tail, 256)
            entry["truncated"] = True
            return True
    for entry in ev.get("logs") or []:
        if entry.get("tail"):
            entry["tail"] = ""
            entry["truncated"] = True
            return True
    ref = env.get("refusal")
    if isinstance(ref, dict):
        if len(str(ref.get("detail") or "")) > 256:
            ref["detail"] = str(ref["detail"])[:256]
            return True
        if len(str(ref.get("error") or "")) > 128:
            ref["error"] = str(ref["error"])[:128]
            return True
        if isinstance(ref.get("blocking_owner_ids"), list) and len(ref["blocking_owner_ids"]) > 4:
            ref["blocking_owner_ids"] = ref["blocking_owner_ids"][:4]
            return True
    res = env.setdefault("result", {})
    errors = res.get("errors")
    if isinstance(errors, list):
        compact = []
        changed = False
        for e in errors[:8]:
            if isinstance(e, dict):
                msg = str(e.get("msg") or "")
                if len(msg) > 200:
                    e = {**e, "msg": msg[:200] + "…[truncated]"}
                    changed = True
                compact.append({k: e.get(k) for k in ("kind", "file", "line", "msg")})
        if len(errors) > 8:
            changed = True
        if changed:
            res["errors"] = compact
            res["errors_truncated"] = True
            return True
    snap = ev.get("state_snapshot")
    if isinstance(snap, dict) and snap and not snap.get("_preview_dropped"):
        ev["state_snapshot"] = {"truncated": True, "reason": "response byte bound"}
        return True
    if isinstance(res.get("state"), dict) and res["state"] and not res["state"].get("_preview_dropped"):
        res["state"] = {"truncated": True}
        return True
    web_files = res.get("web", {}).get("files") if isinstance(res.get("web"), dict) else None
    if isinstance(web_files, list) and len(web_files) > 4:
        res["web"]["files"] = web_files[:4]
        res["web"]["truncated"] = True
        return True
    for key in ("compile_stdout", "compile_stderr", "raw_stdout", "raw_stderr",
                "stderr_tail", "stdout_tail"):
        if key in res and res[key]:
            res[key] = bounded_text(str(res[key]), 128)
            return True
    shots = ev.get("screenshots") or []
    if len(shots) > 4:
        ev["screenshots"] = shots[:4]
        ev["screenshots_truncated"] = True
        return True
    if ev.get("logs"):
        ev["logs"] = []
        return True
    if shots:
        ev["screenshots"] = [
            {k: s.get(k) for k in ("path", "sha256", "bytes", "width", "height",
                                   "generation", "fresh")}
            for s in shots[:1]
        ]
        return True
    if res:
        res.clear()
        res["truncated"] = True
        return True
    return False


def _hard_minimal(env: dict, limit: int) -> str:
    """Last-resort bounded envelope: identity/evidence refs preserved, bounded."""
    def _short(v, n=128):
        s = sanitize_text(v) if v is not None else None
        return s[:n] if isinstance(s, str) else s
    ident = env.get("identity") if isinstance(env.get("identity"), dict) else {}
    src = env.get("source") if isinstance(env.get("source"), dict) else None
    slot = env.get("slot") if isinstance(env.get("slot"), dict) else None
    rt = env.get("runtime") if isinstance(env.get("runtime"), dict) else None
    shots = env.get("evidence", {}).get("screenshots") or []
    minimal = {
        "schema": SCHEMA,
        "command": _short(env.get("command") or "unknown", 64),
        "ok": bool(env.get("ok")),
        "status": _short(env.get("status") or "failed", 32),
        "timestamp_utc": _short(env.get("timestamp_utc"), 32),
        "identity": {
            "session_id": _short(ident.get("session_id"), 64),
            "worker_id": _short(ident.get("worker_id"), 128),
            "attempt_id": _short(ident.get("attempt_id"), 128),
            "project_id": _short(ident.get("project_id"), 128),
            "owner": _short(ident.get("owner"), 128),
            "operation_id": _short(ident.get("operation_id"), 64),
        },
        "source": ({k: src.get(k) for k in (
            "commit", "tree", "dirty", "untracked_policy",
            "sync_manifest_sha256", "path_count", "generation")} if src else None),
        "slot": slot,
        "runtime": ({k: rt.get(k) for k in (
            "state", "verified", "pid", "render_backend", "render_gl_device",
            "mode")} if rt else None),
        "result": {"truncated": True},
        "evidence": {
            "screenshots": [
                {k: s.get(k) for k in ("path", "sha256", "bytes", "width", "height",
                                       "generation", "fresh")}
                for s in shots[:1] if isinstance(s, dict)
            ],
            "logs": [],
            "state_snapshot": {"truncated": True},
        },
        "refusal": None,
        "limits": {
            "response_bytes": RESPONSE_BYTES_LIMIT,
            "log_tail_bytes": int(env.get("limits", {}).get("log_tail_bytes") or 0),
            "screenshot_base64": False,
            "truncated": True,
        },
    }
    ref = env.get("refusal")
    if isinstance(ref, dict):
        minimal["refusal"] = {
            "error": _short(ref.get("error"), 96),
            "code": _short(ref.get("code"), 64),
            "blocked_by": _short(ref.get("blocked_by"), 64),
            "detail": _short(ref.get("detail"), 160),
            "needs_reconciliation": bool(ref.get("needs_reconciliation")),
            "queue_allowed": bool(ref.get("queue_allowed")),
        }
    payload = json.dumps(minimal, separators=(",", ":"), ensure_ascii=True)
    while len(payload.encode("utf-8")) > limit:
        # Shrink the few variable strings further; still valid JSON.
        ident = minimal["identity"]
        changed = False
        for key in ("worker_id", "attempt_id", "project_id", "owner"):
            if isinstance(ident.get(key), str) and len(ident[key]) > 32:
                ident[key] = ident[key][:32]
                changed = True
        if minimal.get("refusal") and isinstance(minimal["refusal"].get("detail"), str)                 and len(minimal["refusal"]["detail"]) > 32:
            minimal["refusal"]["detail"] = minimal["refusal"]["detail"][:32]
            changed = True
        if minimal["evidence"]["screenshots"]:
            shot = minimal["evidence"]["screenshots"][0]
            if isinstance(shot.get("path"), str) and len(shot["path"]) > 64:
                shot["path"] = shot["path"][:64]
                changed = True
        if minimal.get("source"):
            minimal["source"] = None
            changed = True
        if minimal["evidence"]["screenshots"]:
            minimal["evidence"]["screenshots"] = []
            changed = True
        if minimal.get("slot") or minimal.get("runtime"):
            minimal["slot"] = None
            minimal["runtime"] = None
            changed = True
        if not changed:
            break
        payload = json.dumps(minimal, separators=(",", ":"), ensure_ascii=True)
    return payload


def render_envelope(env: dict, limit: int = RESPONSE_BYTES_LIMIT) -> str:
    """Serialize one bounded JSON object <= limit in every path."""
    payload = json.dumps(env, separators=(",", ":"), ensure_ascii=True)
    for _ in range(128):
        if len(payload.encode("utf-8")) <= limit:
            return payload
        if not _shrink(env):
            break
        payload = json.dumps(env, separators=(",", ":"), ensure_ascii=True)
    if len(payload.encode("utf-8")) > limit:
        return _hard_minimal(env, limit)
    return payload


def envelope_line_bytes(env: dict, limit: int = RESPONSE_BYTES_LIMIT) -> bytes:
    """Serialize one JSON line whose bytes INCLUDING newline are <= limit."""
    payload_limit = max(32, int(limit) - 1)
    payload = render_envelope(env, limit=payload_limit)
    line = payload.encode("ascii", errors="strict") + b"\n"
    if len(line) > limit:
        # Defensive last resort: hard-minimal already bounded, but never emit
        # more than the contract limit.
        minimal = env.get("refusal") or {}
        line = (json.dumps({"schema": SCHEMA, "ok": False,
                            "status": "failed", "command": "unknown",
                            "limits": {"truncated": True},
                            "refusal": {"code": sanitize_text(minimal.get("code"), 64)}},
                           separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    return line


def emit_envelope(env: dict, limit: int = RESPONSE_BYTES_LIMIT) -> bytes:
    data = envelope_line_bytes(env, limit)
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(data)
        stream.flush()
    else:
        sys.stdout.write(data.decode("ascii"))
        sys.stdout.flush()
    return data


def write_private_dir(path: Path) -> None:
    """Create/chmod a private directory without following any symlink component."""
    import stat as _stat
    p = Path(path)
    if not p.is_absolute():
        p = Path(os.path.abspath(str(p)))
    if p == Path(p.anchor or "/"):
        raise OSError("refusing to use filesystem root as a private directory")
    cur = Path(p.anchor or "/")
    for part in p.parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
            created = False
        except FileNotFoundError:
            try:
                os.mkdir(cur, 0o700)
                created = True
            except FileExistsError:
                created = False
            st = os.lstat(cur)
        if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
            raise OSError(f"path component is not a real directory: {cur}")
        if created or cur == p:
            fd = os.open(str(cur), os.O_RDONLY | os.O_DIRECTORY |
                         os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                fst = os.fstat(fd)
                if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino) or \
                        not _stat.S_ISDIR(fst.st_mode):
                    raise OSError(f"directory changed while validating: {cur}")
                os.fchmod(fd, 0o700)
            finally:
                os.close(fd)


def validate_no_symlink_ancestors(path: Path, *, include_self: bool = True) -> None:
    """Fail closed if any existing component (or self) is a symlink.

    Checks every path component from the filesystem root with lstat before any
    unlink/rmdir/chmod/write.  Missing components are treated as "does not
    exist" (nothing beneath them can exist without a race).
    """
    p = Path(path)
    if not p.is_absolute():
        p = Path(os.path.abspath(str(p)))
    cur = Path(p.anchor or "/")
    parts = p.parts[1:]
    for idx, part in enumerate(parts):
        cur = cur / part
        is_self = idx == len(parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return
        if _stat.S_ISLNK(st.st_mode):
            if is_self and not include_self:
                # Self is explicitly excluded: callers unlink a symlink self
                # safely with lstat/unlink without following it.
                return
            raise OSError(f"symlink path component refused: {cur}")
        if is_self:
            if include_self and not (_stat.S_ISDIR(st.st_mode) or
                                     _stat.S_ISREG(st.st_mode)):
                raise OSError(f"unsupported path type: {cur}")
        elif not _stat.S_ISDIR(st.st_mode):
            raise OSError(f"path ancestor is not a directory: {cur}")


def write_private_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    path = Path(path)
    validate_no_symlink_ancestors(path, include_self=False)
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        lst = None
    if lst is not None and (_stat.S_ISLNK(lst.st_mode) or
                            not _stat.S_ISREG(lst.st_mode)):
        raise OSError(f"refusing non-regular target path: {path}")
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


def open_private_lock_file(path: Path) -> int:
    """Open/create a private regular lock file without following symlinks.

    Validates every ancestor, rejects an existing symlink/non-regular lock or
    hardlink, opens O_NOFOLLOW and re-checks the opened inode is a regular file
    before returning the descriptor for ``flock``.
    """
    path = Path(path)
    validate_no_symlink_ancestors(path, include_self=False)
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        lst = None
    except OSError as exc:
        raise OSError(f"cannot lstat lock file: {exc}") from exc
    if lst is not None:
        if _stat.S_ISLNK(lst.st_mode) or not _stat.S_ISREG(lst.st_mode):
            raise OSError(f"lock path is not a private regular file: {path}")
        if lst.st_nlink != 1:
            raise OSError(f"hard-linked lock file refused: {path}")
    try:
        fd = os.open(str(path),
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise OSError(f"lock open refused: {exc}") from exc
    try:
        fst = os.fstat(fd)
        if not _stat.S_ISREG(fst.st_mode):
            raise OSError(f"opened lock is not a regular file: {path}")
        if lst is not None and (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise OSError(f"lock file changed while opening: {path}")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def write_exclusive_file(path: Path, data: bytes, mode: int = 0o600) -> bool:
    """Create `path` with O_EXCL; never overwrite an existing evidence file."""
    path = Path(path)
    validate_no_symlink_ancestors(path, include_self=False)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                     os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    except FileExistsError:
        return False
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        # Never leave an empty/partial evidence file behind on write failure.
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return True
