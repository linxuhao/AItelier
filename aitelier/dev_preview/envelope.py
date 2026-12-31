"""JSON result envelope (``dev-preview-session/v0``) and small shared helpers."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import RESPONSE_BYTES_LIMIT, SCHEMA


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
                      ensure_ascii=False).encode("utf-8")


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
            "session_id": session.get("session_id"),
            "worker_id": session.get("worker_id"),
            "attempt_id": session.get("attempt_id"),
            "project_id": session.get("project_id"),
            "owner": session.get("owner"),
            "operation_id": operation_id,
        }
    return {
        "session_id": requested_session,
        "worker_id": cfg.worker_id,
        "attempt_id": cfg.attempt_id,
        "project_id": cfg.project_id,
        "owner": cfg.owner,
        "operation_id": operation_id,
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


def runtime_block(session: dict | None) -> dict | None:
    if not session:
        return None
    rt = session.get("runtime") or {}
    return {
        "state": rt.get("state") or "stopped",
        "verified": rt.get("state") == "running" and bool(rt.get("pid")),
        "pid": rt.get("pid"),
        "started_utc": rt.get("started_utc"),
        "render_backend": rt.get("render_backend") or "cpu",
        "render_gl_device": rt.get("render_gl_device"),
        "mode": rt.get("mode") or session.get("runtime_mode"),
        "display": rt.get("display"),
    }


def base_envelope(cfg, command: str, operation_id: str, *, session: dict | None = None,
                  requested_session: str | None = None, status: str = "ok",
                  ok: bool = True) -> dict:
    return {
        "schema": SCHEMA,
        "command": command,
        "ok": ok,
        "status": status,
        "timestamp_utc": utc_now(),
        "identity": identity_block(cfg, operation_id, session, requested_session),
        "source": source_block(session),
        "slot": None,
        "runtime": runtime_block(session),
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
    res = env.setdefault("result", {})
    snap = ev.get("state_snapshot")
    if isinstance(snap, dict) and snap and not snap.get("_preview_dropped"):
        ev["state_snapshot"] = {"truncated": True, "reason": "response byte bound"}
        return True
    errors = res.get("errors")
    if isinstance(errors, list) and len(errors) > 3:
        res["errors"] = errors[:3]
        return True
    web_files = res.get("web", {}).get("files") if isinstance(res.get("web"), dict) else None
    if isinstance(web_files, list) and len(web_files) > 4:
        res["web"]["files"] = web_files[:4]
        res["web"]["truncated"] = True
        return True
    for key in ("compile_stdout", "compile_stderr", "raw_stdout", "raw_stderr"):
        if key in res and res[key]:
            res[key] = bounded_text(str(res[key]), 128)
            return True
    return False


def render_envelope(env: dict, limit: int = RESPONSE_BYTES_LIMIT) -> str:
    """Serialize one bounded JSON object; disk evidence paths/hashes stay exact."""
    payload = json.dumps(env, separators=(",", ":"), ensure_ascii=False)
    for _ in range(64):
        if len(payload.encode("utf-8")) <= limit:
            return payload
        if not _shrink(env):
            break
        payload = json.dumps(env, separators=(",", ":"), ensure_ascii=False)
    if len(payload.encode("utf-8")) > limit:
        # Last resort: keep identity/source/evidence refs, drop result internals.
        env["result"] = {"truncated": True}
        env["limits"]["truncated"] = True
        env["evidence"]["logs"] = []
        env["evidence"]["state_snapshot"] = {"truncated": True}
        payload = json.dumps(env, separators=(",", ":"), ensure_ascii=False)
        if len(payload.encode("utf-8")) > limit:
            env["evidence"]["screenshots"] = [
                {k: v for k, v in s.items() if k in ("path", "sha256", "bytes", "fresh", "generation")}
                for s in env["evidence"]["screenshots"]
            ]
            payload = json.dumps(env, separators=(",", ":"), ensure_ascii=False)
    return payload


def write_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_private_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    with tmp.open("wb") as fh:
        fh.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
