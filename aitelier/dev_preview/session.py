"""Preview session commands: start/check/reload/look/play/logs/stop/health."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from . import (PROBE_FILENAME, SCHEMA)
from .config import Config, PreviewError
from .envelope import (base_envelope, bounded_state, bounded_text, json_bytes,
                       sha256_bytes, sha256_file, utc_iso, write_exclusive_file,
                       write_private_dir, write_private_file)
from .runtime import (RequestCancelled, _unseal_and_remove, apply_stop_result,
                      cache_identity, compile_staged, has_residual_records,
                      install_probe, make_request, parse_png_size,
                      prepare_candidate_cache, read_cache_identity,
                      resolve_session_cache, run_web_export, runtime_alive,
                      start_runtime, start_watcher, stop_runtime,
                      watcher_alive)
from .slots import (FormalPark, HeartbeatThread, SlotLedger, boot_id,
                    check_formal_demand)
from .source import (Manifest, apply_sync, authorize_worktree, build_manifest,
                     check_manifest_change, load_manifest_entries,
                     restore_snapshot, save_manifest_entries, stage_manifest)

SID_RE = re.compile(r"^dp_[0-9a-f]{16}$")
_LOCK_LOCAL = threading.local()


class CommandContext:
    def __init__(self, cfg: Config, command: str):
        self.cfg = cfg
        self.command = command
        self.operation_id = "preview-op-" + uuid.uuid4().hex[:16]
        self.session: dict | None = None
        self.requested_session: str | None = None
        self.slot: dict | None = None
        self.cancel = None
        self.ledger = SlotLedger(cfg)


def _session_dir(cfg: Config, sid: str) -> Path:
    return cfg.sessions_dir / sid


@contextmanager
def session_lock(sdir: Path):
    """Re-entrant per-session exclusive flock serializing state/runtime edits."""
    locks = getattr(_LOCK_LOCAL, "locks", None)
    if locks is None:
        locks = {}
        _LOCK_LOCAL.locks = locks
    key = str(sdir)
    if key in locks:
        locks[key][1] += 1
        try:
            yield
        finally:
            locks[key][1] -= 1
        return
    write_private_dir(sdir)
    fd = os.open(str(sdir / "session.lock"),
                 os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    locks[key] = [fd, 1]
    try:
        yield
    finally:
        locks.pop(key, None)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _fresh_state(sdir: Path, session: dict | None = None) -> dict:
    """Re-read state.json under the session lock; never clobber newer state."""
    try:
        fresh = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PreviewError("unknown_session", "preview session record is unreadable",
                           blocked_by="not_authorized") from exc
    if not isinstance(fresh, dict):
        raise PreviewError("unknown_session", "preview session record is invalid",
                           blocked_by="not_authorized")
    if session is not None:
        session.clear()
        session.update(fresh)
        return session
    return fresh


def load_session(cfg: Config, sid: str) -> tuple[dict, Path]:
    if not isinstance(sid, str) or not SID_RE.match(sid or ""):
        raise PreviewError("unknown_session", "unknown preview session",
                           blocked_by="not_authorized")
    sdir = _session_dir(cfg, sid)
    state_path = sdir / "state.json"
    try:
        st = os.lstat(state_path)
    except OSError:
        raise PreviewError("unknown_session", "unknown preview session",
                           blocked_by="not_authorized")
    if not stat.S_ISREG(st.st_mode):
        raise PreviewError("unknown_session", "unknown preview session",
                           blocked_by="not_authorized")
    try:
        session = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise PreviewError("unknown_session", "preview session record is unreadable",
                           blocked_by="not_authorized")
    if not isinstance(session, dict) or session.get("session_id") != sid:
        raise PreviewError("unknown_session", "preview session record is invalid",
                           blocked_by="not_authorized")
    # Verified identity is mandatory: all four fields from config must match.
    checks = (
        ("owner", cfg.owner, "caller owner does not own this session"),
        ("worker_id", cfg.worker_id, "caller worker identity does not match"),
        ("attempt_id", cfg.attempt_id, "caller attempt identity does not match"),
        ("project_id", cfg.project_id, "caller project identity does not match"),
    )
    for field, expected, message in checks:
        if session.get(field) != expected:
            raise PreviewError("not_authorized", message, blocked_by="not_authorized")
    return session, sdir


def save_state(sdir: Path, session: dict) -> None:
    session["updated_utc"] = utc_iso(None)
    write_private_file(sdir / "state.json", json_bytes(session))


def _formal_error(formal: dict, waited_sec: float = 0.0,
                  wait_timeout_sec: float = 0.0) -> PreviewError:
    owner_kind = formal.get("owner_kind") or "active"
    return PreviewError(
        "formal_demand", formal.get("detail") or "formal render demand present",
        blocked_by=formal.get("blocked_by") or "formal_render_owner",
        status="parked", error="formal render demand present",
        owner_kind=owner_kind, owner_id=formal.get("owner_id"),
        blocking_owner_ids=[formal["owner_id"]] if formal.get("owner_id") else [],
        queue_allowed=False, waited_sec=waited_sec,
        wait_timeout_sec=wait_timeout_sec,
        needs_reconciliation=formal.get("owner_kind") == "owner_lost")


def _parked_formal_error(rt: dict) -> PreviewError:
    reason = rt.get("parked_reason") or "formal_render_owner"
    return _formal_error({
        "formal_demand": True, "blocked_by": reason,
        "detail": "formal render/deployment demand parked the preview session",
        "owner_kind": rt.get("parked_owner_kind") or "active",
        "owner_id": rt.get("parked_owner_id"),
    })


def _residual_error(session: dict, action: str) -> PreviewError:
    rt = session.get("runtime") or {}
    residual = rt.get("residual_processes") or []
    return PreviewError(
        "residual_processes_require_reconciliation",
        f"unconfirmed residual preview process records remain; run stop cleanup before {action}",
        blocked_by="owner_lost_requires_reconciliation", status="refused",
        error="preview residual processes require reconciliation",
        owner_kind="owner_lost", needs_reconciliation=True,
        extra={"generation": session.get("generation"),
               "residual_processes": residual[:8]})


def _require_residual_clear(session: dict, action: str) -> None:
    if has_residual_records(session.get("runtime")):
        raise _residual_error(session, action)


def _launch_runtime(cfg: Config, sdir: Path, session_id: str, generation: int,
                    mode: str) -> dict:
    """Start runtime + resident formal-demand watcher (caller holds lock)."""
    runtime = start_runtime(cfg, sdir, session_id, generation, mode)
    try:
        watcher = start_watcher(cfg, sdir, session_id)
    except PreviewError:
        stop_runtime(cfg, runtime, "runtime_start_failed")
        raise
    procs = list(runtime.get("processes") or [])
    procs.append(watcher)
    runtime["processes"] = procs
    return runtime


def park_session(cfg: Config, ledger: SlotLedger, session: dict, sdir: Path,
                 formal: dict, reason: str = "formal_demand_parked") -> dict:
    """Stop own processes, release slots, keep workspace; preserve residuals."""
    with session_lock(sdir):
        _fresh_state(sdir, session)
        rt = session.get("runtime") or {}
        stop_res = stop_runtime(cfg, rt, "formal_demand_parked")
        ledger.release_session_slots(session["session_id"], "formal_demand_parked")
        ledger.clear_session_queue(session["session_id"])
        park_reason = formal.get("blocked_by") or "formal_demand"
        new_rt = apply_stop_result(rt, stop_res, park_reason, "parked")
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        if not stop_res.get("stopped"):
            new_rt["parked_reason"] = park_reason
        session["runtime"] = new_rt
        save_state(sdir, session)
        return stop_res


def _stop_and_record(cfg: Config, ledger: SlotLedger, session: dict, sdir: Path,
                     reason: str, desired_state: str,
                     *, release_slots: bool = False) -> dict:
    """Stop own processes and record truthfully under the session lock."""
    with session_lock(sdir):
        _fresh_state(sdir, session)
        rt = session.get("runtime") or {}
        stop_res = stop_runtime(cfg, rt, reason)
        if release_slots:
            ledger.release_session_slots(session["session_id"], reason)
            ledger.clear_session_queue(session["session_id"])
        new_rt = apply_stop_result(rt, stop_res, reason, desired_state)
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        session["runtime"] = new_rt
        save_state(sdir, session)
        return stop_res


def _ensure_formal_clear(ctx: CommandContext, session: dict, sdir: Path) -> dict:
    formal = check_formal_demand(ctx.cfg)
    if formal.get("formal_demand"):
        park_session(ctx.cfg, ctx.ledger, session, sdir, formal)
        ctx.session = session
        raise _formal_error(formal)
    return formal


def _log_entries(sdir: Path, cfg: Config, streams: str = "all",
                 tail_bytes: int | None = None) -> list[dict]:
    tail_max = cfg.log_tail_bytes if tail_bytes is None else max(
        0, min(int(tail_bytes), cfg.log_tail_bytes))
    names = ["stdout", "stderr"] if streams == "all" else [streams]
    entries = []
    for name in names:
        path = sdir / "logs" / f"{name}.log"
        entry = {"stream": name, "path": str(path), "bytes": 0, "tail": "",
                 "truncated": False, "sha256": None,
                 "tail_sha256": sha256_bytes(b"")}
        try:
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode):
                total = st.st_size
                entry["bytes"] = total
                entry["sha256"] = sha256_file(path)
                with path.open("rb") as fh:
                    if tail_max > 0:
                        fh.seek(max(0, total - tail_max))
                        data = fh.read(tail_max)
                    else:
                        data = b""
                entry["tail_sha256"] = sha256_bytes(data)
                entry["tail"] = data.decode("utf-8", errors="replace")
                entry["truncated"] = total > len(data)
        except OSError:
            pass
        entries.append(entry)
    return entries


def _source_stale_error(session: dict, manifest: Manifest) -> PreviewError:
    old = session.get("source") or {}
    detail = (f"source worktree changed since generation {session.get('generation')} "
              "(observed manifest differs); reload is required")
    return PreviewError(
        "stale_generation", detail, blocked_by="stale_generation", status="refused",
        extra={"observed": manifest.source_identity(),
               "generation": session.get("generation"),
               "reload_required": True,
               "recorded_manifest_sha256": old.get("sync_manifest_sha256")})


def _current_manifest_or_stale(session: dict, cfg: Config) -> Manifest:
    worktree = authorize_worktree(session["worktree"], cfg)
    if str(worktree) != session["worktree"]:
        raise PreviewError("source_boundary", "session source worktree path changed",
                           blocked_by="source_boundary")
    manifest = build_manifest(worktree, session["untracked_policy"], cfg)
    old = session.get("source") or {}
    if (manifest.sha256 != old.get("sync_manifest_sha256") or
            manifest.commit != old.get("commit") or manifest.tree != old.get("tree")):
        raise _source_stale_error(session, manifest)
    return manifest


# ── start ───────────────────────────────────────────────────────────────────
def cmd_start(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    project, attempt, raw_worktree = args.project, args.attempt, args.worktree
    if not project or not attempt or not raw_worktree:
        raise PreviewError("invalid_argument", "--project, --attempt and --worktree are required",
                           blocked_by="not_authorized", exit_code=2)
    if cfg.project_id != project or cfg.attempt_id != attempt:
        raise PreviewError("not_authorized",
                           "caller project/attempt identity does not match --project/--attempt",
                           blocked_by="not_authorized")
    worktree = authorize_worktree(raw_worktree, cfg)
    manifest = build_manifest(worktree, args.untracked, cfg)
    from .runtime import ensure_render_backend
    ensure_render_backend(cfg)  # refuse explicit GPU without node before any effect
    mode = args.runtime
    # Validation complete: now create the private session root.
    write_private_dir(cfg.state_root)
    write_private_dir(cfg.sessions_dir)
    sid = "dp_" + secrets.token_hex(8)
    sdir = _session_dir(cfg, sid)
    while sdir.exists():
        sid = "dp_" + secrets.token_hex(8)
        sdir = _session_dir(cfg, sid)
    write_private_dir(sdir)
    from .runtime import create_session_layout
    create_session_layout(sdir)
    session = {
        "schema": SCHEMA,
        "session_id": sid,
        "worker_id": cfg.worker_id,
        "attempt_id": cfg.attempt_id,
        "project_id": cfg.project_id,
        "owner": cfg.owner,
        "worktree": str(worktree),
        "untracked_policy": args.untracked,
        "runtime_mode": mode,
        "backend": "cpu",
        "generation": 0,
        "source": manifest.source_identity(),
        "cache": {},
        "runtime": {"state": "stopped", "mode": mode, "processes": []},
        "evidence_seq": 0,
        "created_utc": utc_iso(None),
        "updated_utc": utc_iso(None),
    }
    with session_lock(sdir):
        save_state(sdir, session)
        stage = sdir / "tmp" / ("start-" + uuid.uuid4().hex[:10])
        write_private_dir(stage)
        try:
            staged_root = stage_manifest(manifest, stage)
            apply_sync(sdir / "source", [], manifest.entries, staged_root)
            install_probe(sdir / "source")
        except PreviewError:
            raise
        except OSError as exc:
            raise PreviewError("sync_apply_failed", f"initial sync failed: {exc}",
                               status="failed", blocked_by="source_boundary") from exc
        finally:
            _unseal_and_remove(stage)
        try:
            cache = resolve_session_cache(
                cfg, sdir, manifest,
                reuse_requested=bool(getattr(args, "reuse_cache", False)))
        except PreviewError as exc:
            session["runtime"] = {"state": "failed", "mode": mode, "processes": [],
                                  "reason": exc.code}
            save_state(sdir, session)
            ctx.session = session
            exc.extra.setdefault("compile_ok", exc.code != "import_failed")
            exc.extra.setdefault("generation", 0)
            if exc.status == "refused":
                exc.status = "failed"
            raise
        save_manifest_entries(sdir, manifest.entries)
        session["generation"] = 1
        session["source"] = manifest.source_identity()
        session["cache"] = cache
        save_state(sdir, session)
        ctx.session = session
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            park_session(cfg, ctx.ledger, session, sdir, formal)
            ctx.session = session
            raise _formal_error(formal)
        try:
            runtime = _launch_runtime(cfg, sdir, sid, 1, mode)
        except PreviewError as exc:
            session["runtime"] = {"state": "failed", "mode": mode, "processes": [],
                                  "reason": exc.code}
            save_state(sdir, session)
            ctx.session = session
            raise
        session["runtime"] = runtime
        save_state(sdir, session)
        ctx.session = session
    env = base_envelope(cfg, "start", ctx.operation_id, session=session)
    env["result"] = {
        "session_path": str(sdir),
        "worktree": str(worktree),
        "cache": cache,
        "runtime_started": True,
    }
    if cache.get("identity_mismatch"):
        env["warnings"] = ["cache_identity_mismatch"]
    return env


# ── check ───────────────────────────────────────────────────────────────────
def cmd_check(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    formal = check_formal_demand(cfg)
    web = bool(getattr(args, "web", False))
    if web and formal.get("formal_demand"):
        park_session(cfg, ctx.ledger, session, sdir, formal)
        ctx.session = session
        raise _formal_error(formal)
    worktree = authorize_worktree(session["worktree"], cfg)
    if str(worktree) != session["worktree"]:
        raise PreviewError("source_boundary", "session source worktree path changed",
                           blocked_by="source_boundary")
    manifest = build_manifest(worktree, session["untracked_policy"], cfg)
    stage = sdir / "tmp" / ("check-" + uuid.uuid4().hex[:10])
    write_private_dir(stage)
    write_private_dir(stage / "tmp")
    lease = None
    try:
        proj = stage_manifest(manifest, stage)
        compile_res = compile_staged(cfg, stage, proj)
        web_res = None
        if web and compile_res["compile_ok"]:
            formal = check_formal_demand(cfg)
            if formal.get("formal_demand"):
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
                raise _formal_error(formal)
            lease = _acquire_slot(ctx, session, sdir, "check_web",
                                  getattr(args, "timeout", None))
            with session_lock(sdir):
                _fresh_state(sdir, session)
                ctx.session = session
                formal = check_formal_demand(cfg)
                if formal.get("formal_demand"):
                    ctx.ledger.release(lease, "formal_demand_parked")
                    lease = None
                    park_session(cfg, ctx.ledger, session, sdir, formal)
                    ctx.session = session
                    raise _formal_error(formal)
                hb = HeartbeatThread(ctx.ledger, lease).start()
                released = False
                try:
                    try:
                        web_res = run_web_export(
                            cfg, sdir, proj, stage / "home",
                            cancel=ctx.cancel,
                            formal_check=lambda: check_formal_demand(cfg))
                    except RequestCancelled:
                        hb.stop()
                        ctx.ledger.release(lease, "cancelled/not rendered")
                        released = True
                        lease_used = lease
                        raise PreviewError(
                            "cancelled", "cancelled/not rendered; Web check stopped",
                            blocked_by="cancelled", status="refused",
                            error="preview request cancelled", exit_code=130)
                    except FormalPark as exc:
                        hb.stop()
                        ctx.ledger.release(lease, "formal_demand_parked")
                        released = True
                        ctx.session = session
                        park_session(cfg, ctx.ledger, session, sdir, exc.formal)
                        ctx.session = session
                        raise _formal_error(exc.formal, exc.waited_sec,
                                            exc.wait_timeout_sec)
                    except PreviewError:
                        hb.stop()
                        ctx.ledger.release(lease, "failed/not rendered")
                        released = True
                        raise
                    else:
                        hb.stop()
                        ctx.ledger.release(lease, "completed")
                        released = True
                finally:
                    hb.stop()
                    if not released and lease is not None:
                        ctx.ledger.release(lease, "failed/not rendered")
        if not compile_res["compile_ok"]:
            first = compile_res["errors"][0] if compile_res["errors"] else {}
            loc = ""
            if first.get("file"):
                loc = f" at {first['file']}:{first.get('line')}"
            raise PreviewError(
                "compile_failed",
                f"compile failed{loc}: {first.get('msg', 'unknown error')}",
                status="failed", blocked_by="compile_failed",
                extra={"compile_ok": False, "runtime_verified": False,
                       "errors": compile_res["errors"],
                       "phases": compile_res.get("phases"),
                       "generation": session.get("generation"),
                       "web": web_res or {"requested": web, "exported": False}})
    finally:
        _unseal_and_remove(stage)
    env = base_envelope(cfg, "check", ctx.operation_id, session=session)
    env["slot"] = _public_slot(lease) if lease else None
    result = {
        "compile_ok": True,
        "runtime_verified": False,
        "errors": [],
        "phases": compile_res.get("phases"),
        "generation": session.get("generation"),
        "observed_manifest_sha256": manifest.sha256,
        "observed_dirty": manifest.dirty,
        "web": web_res,
    }
    env["result"] = result
    if web and web_res is not None and not web_res.get("exported"):
        raise PreviewError(
            "web_export_failed",
            "Web export did not produce index.html inside session evidence",
            status="failed", blocked_by="runtime_absent",
            extra={**result, "web": web_res})
    return env


# ── reload (transactional) ──────────────────────────────────────────────────
def _perform_reload(ctx: CommandContext, session: dict, sdir: Path,
                    manifest: Manifest, mode: str, *, bump_generation: bool,
                    reuse_requested: bool) -> dict:
    """Stage compile/import/cache first, then stop/apply/start/commit with rollback."""
    cfg = ctx.cfg
    old_gen = int(session.get("generation") or 0)
    old_runtime = dict(session.get("runtime") or {})
    _require_residual_clear(session, "reload restart")
    target_gen = old_gen + 1 if bump_generation else old_gen
    old_entries = load_manifest_entries(sdir)
    stage = sdir / "tmp" / ("reload-" + uuid.uuid4().hex[:10])
    write_private_dir(stage)
    write_private_dir(stage / "tmp")
    backups: list = []
    old_stopped = False
    applied = False
    new_runtime = None
    old_godot_moved = None
    old_cache_moved = None
    cache_swapped = False
    try:
        raw_stage = stage / "raw"
        write_private_dir(raw_stage)
        raw_root = stage_manifest(manifest, raw_stage)
        compile_res = compile_staged(cfg, stage, raw_root)
        if not compile_res["compile_ok"]:
            first = compile_res["errors"][0] if compile_res["errors"] else {}
            loc = f" at {first['file']}:{first.get('line')}" if first.get("file") else ""
            raise PreviewError(
                "compile_failed",
                f"reload refused{loc}: {first.get('msg', 'unknown error')}",
                status="failed", blocked_by="compile_failed",
                extra={"compile_ok": False, "errors": compile_res["errors"],
                       "phases": compile_res.get("phases"),
                       "generation": old_gen,
                       "previous_generation_preserved": True})
        run_root = stage / "run" / "proj"
        run_root.parent.mkdir(parents=True, mode=0o700)
        shutil.copytree(raw_root, run_root,
                        ignore=shutil.ignore_patterns(".godot", ".git"))
        install_probe(run_root)
        try:
            cache_report = prepare_candidate_cache(
                cfg, sdir, manifest, run_root, stage, stage / "cache_new",
                reuse_requested=reuse_requested)
        except PreviewError as exc:
            exc.extra.setdefault("generation", old_gen)
            exc.extra.setdefault("previous_generation_preserved", True)
            raise
        # Stage succeeded; only now stop the old own runtime.
        stop_res = stop_runtime(cfg, old_runtime, "reload")
        old_stopped = True
        if not stop_res.get("stopped"):
            new_rt = apply_stop_result(old_runtime, stop_res, "reload", "stopped")
            new_rt["mode"] = old_runtime.get("mode") or mode
            session["runtime"] = new_rt
            save_state(sdir, session)
            ctx.session = session
            raise PreviewError(
                "residual_processes",
                "old runtime could not be confirmed exited before reload",
                status="failed", blocked_by="owner_lost_requires_reconciliation",
                needs_reconciliation=True,
                extra={"generation": old_gen,
                       "previous_generation_preserved": True,
                       "residual_processes": stop_res.get("residual_processes")})
        diff = apply_sync(sdir / "source", old_entries, manifest.entries,
                          raw_root, backups_out=backups)
        applied = True
        install_probe(sdir / "source")
        source_godot = sdir / "source" / ".godot"
        rollback_godot = stage / "rollback_godot"
        if source_godot.exists():
            shutil.move(str(source_godot), str(rollback_godot))
            old_godot_moved = rollback_godot
        candidate_godot = run_root / ".godot"
        if candidate_godot.is_dir():
            shutil.move(str(candidate_godot), str(source_godot))
        else:
            write_private_dir(source_godot)
        cache_dir = sdir / "cache"
        rollback_cache = stage / "rollback_cache"
        if cache_dir.exists():
            shutil.move(str(cache_dir), str(rollback_cache))
            old_cache_moved = rollback_cache
        shutil.move(str(stage / "cache_new"), str(cache_dir))
        cache_swapped = True
        new_runtime = _launch_runtime(cfg, sdir, session["session_id"],
                                      target_gen, mode)
        save_manifest_entries(sdir, manifest.entries)
        session["generation"] = target_gen
        session["source"] = manifest.source_identity()
        session["cache"] = cache_report
        session["runtime"] = new_runtime
        save_state(sdir, session)
        ctx.session = session
        result = {
            "changed": bool(bump_generation), "restarted": True,
            "updated": diff["updated"][:64],
            "deleted": diff["deleted"][:64],
            "updated_count": len(diff["updated"]),
            "deleted_count": len(diff["deleted"]),
            "cache": cache_report,
            "previous_generation": old_gen,
        }
        return result
    except BaseException as exc:
        # Roll back every mutation; keep old generation/manifest/cache truthfully.
        if new_runtime is not None:
            stop_runtime(cfg, new_runtime, "reload_rollback")
        if applied:
            try:
                src_godot = sdir / "source" / ".godot"
                if src_godot.exists() or src_godot.is_symlink():
                    _unseal_and_remove(src_godot)
                if old_godot_moved is not None and old_godot_moved.exists():
                    shutil.move(str(old_godot_moved), str(src_godot))
            except OSError:
                pass
        if cache_swapped:
            try:
                cache_dir = sdir / "cache"
                if cache_dir.exists():
                    _unseal_and_remove(cache_dir)
                if old_cache_moved is not None and old_cache_moved.exists():
                    shutil.move(str(old_cache_moved), str(cache_dir))
            except OSError:
                pass
        if applied and backups:
            restore_snapshot(backups)
        if old_stopped:
            if not has_residual_records(session.get("runtime")):
                session["runtime"] = {
                    "state": "failed" if new_runtime is not None or applied else "stopped",
                    "mode": mode, "processes": [],
                    "reason": getattr(exc, "code", "reload_failed"),
                    "stopped_utc": utc_iso(None),
                }
            save_state(sdir, session)
            ctx.session = session
        if isinstance(exc, PreviewError):
            exc.extra.setdefault("generation", old_gen)
            exc.extra.setdefault("previous_generation_preserved", True)
            raise
        raise
    finally:
        _unseal_and_remove(stage)


def cmd_reload(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        _ensure_formal_clear(ctx, session, sdir)
        _fresh_state(sdir, session)
        worktree = authorize_worktree(session["worktree"], cfg)
        if str(worktree) != session["worktree"]:
            raise PreviewError("source_boundary", "session source worktree path changed",
                               blocked_by="source_boundary")
        manifest = build_manifest(worktree, session["untracked_policy"], cfg)
        mode = (session.get("runtime") or {}).get("mode") or \
            session.get("runtime_mode") or "windowed"
        changed = check_manifest_change(session, manifest)
        rt = session.get("runtime") or {}
        target_cache = cache_identity(cfg, manifest.project_config_sha256)
        existing_key = (session.get("cache") or {}).get("cache_key") or \
            (read_cache_identity(sdir) or {}).get("cache_key")
        cache_changed = existing_key != target_cache["cache_key"]
        needs_restart = (rt.get("state") == "parked" or not runtime_alive(rt) or
                         cache_changed)
        if not changed and not needs_restart:
            cache_report = dict(session.get("cache") or {})
            cache_report.update({
                "reused": True, "fresh_import": False, "import_ran": False,
                "requested_reuse": bool(getattr(args, "reuse_cache", False)),
                "identity_mismatch": False, "code": None,
                "engine_version": target_cache["engine_version"],
                "engine_digest": target_cache["engine_digest"],
                "project_config_sha256": target_cache["project_config_sha256"],
                "cache_format": target_cache["cache_format"],
            })
            session["cache"] = cache_report
            save_state(sdir, session)
            ctx.session = session
            env = base_envelope(cfg, "reload", ctx.operation_id, session=session)
            env["result"] = {"changed": False, "restarted": False,
                             "generation": int(session.get("generation") or 0),
                             "cache": cache_report}
            return env
        result = _perform_reload(
            ctx, session, sdir, manifest, mode,
            bump_generation=changed,
            reuse_requested=bool(getattr(args, "reuse_cache", False)))
        env = base_envelope(cfg, "reload", ctx.operation_id, session=session)
        env["result"] = result
        if (result.get("cache") or {}).get("identity_mismatch"):
            env["warnings"] = ["cache_identity_mismatch"]
        return env


# ── slot/observation helpers ────────────────────────────────────────────────
def _public_slot(lease: dict | None) -> dict | None:
    if not lease:
        return None
    return {
        "slot_id": lease.get("slot_id"),
        "slot_capacity": lease.get("slot_capacity"),
        "backend": lease.get("backend") or "cpu",
        "lease_expires_utc": lease.get("lease_expires_utc"),
        "queue_position": lease.get("queue_position"),
    }


def _acquire_slot(ctx: CommandContext, session: dict, sdir: Path, action: str,
                  timeout) -> dict:
    cfg = ctx.cfg
    formal = check_formal_demand(cfg)
    if formal.get("formal_demand"):
        park_session(cfg, ctx.ledger, session, sdir, formal)
        ctx.session = session
        raise _formal_error(formal)
    try:
        lease = ctx.ledger.acquire(
            session_id=session["session_id"], generation=int(session["generation"]),
            action=action, timeout=timeout,
            cancel_check=ctx.cancel.is_set if ctx.cancel else (lambda: False),
            formal_check=lambda: check_formal_demand(cfg),
            operation_id=ctx.operation_id)
    except FormalPark as exc:
        park_session(cfg, ctx.ledger, session, sdir, exc.formal)
        ctx.session = session
        raise _formal_error(exc.formal, exc.waited_sec, exc.wait_timeout_sec)
    ctx.slot = _public_slot(lease)
    return lease


def _ensure_runtime_for_observation(ctx: CommandContext, session: dict,
                                    sdir: Path, manifest: Manifest) -> dict:
    cfg = ctx.cfg
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        rt = session.get("runtime") or {}
        if runtime_alive(rt):
            return dict(rt)
        _require_residual_clear(session, "restoring the preview runtime")
        if rt.get("state") == "parked":
            # Re-check exact cache identity before restoring a parked runtime.
            target = cache_identity(cfg, manifest.project_config_sha256)
            existing_key = (session.get("cache") or {}).get("cache_key") or \
                (read_cache_identity(sdir) or {}).get("cache_key")
            if existing_key != target["cache_key"] or \
                    not (sdir / "source" / ".godot").is_dir():
                session["cache"] = resolve_session_cache(
                    cfg, sdir, manifest, reuse_requested=False)
            formal = check_formal_demand(cfg)
            if formal.get("formal_demand"):
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
                raise _formal_error(formal)
            mode = rt.get("mode") or session.get("runtime_mode") or "windowed"
            try:
                restored = _launch_runtime(cfg, sdir, session["session_id"],
                                           int(session["generation"]), mode)
            except PreviewError:
                session["runtime"] = {"state": "failed", "mode": mode,
                                      "processes": [],
                                      "reason": "runtime_start_failed"}
                save_state(sdir, session)
                ctx.session = session
                raise
            session["runtime"] = restored
            save_state(sdir, session)
            ctx.session = session
            return dict(restored)
        if rt.get("state") == "running":
            stop_res = stop_runtime(cfg, rt, "runtime_absent")
            new_rt = apply_stop_result(rt, stop_res, "runtime_absent", "stopped")
            new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
            session["runtime"] = new_rt
            save_state(sdir, session)
            ctx.session = session
            raise PreviewError("runtime_absent", "session runtime process is not running",
                               status="failed", blocked_by="runtime_absent")
        raise PreviewError("runtime_absent", "session runtime is not running",
                           status="failed", blocked_by="runtime_absent",
                           extra={"runtime_state": rt.get("state")})


def _all_saved_images(sdir: Path) -> set[str]:
    ev = sdir / "evidence"
    return {p.name for p in ev.glob("shot-*.png")} if ev.is_dir() else set()


def _collect_captures(session: dict, sdir: Path, expected_paths: list[Path],
                      generation: int, reply: dict, operation_id: str) -> list[dict]:
    replies = reply.get("captures")
    if not isinstance(replies, list):
        replies = []
    by_path = {}
    for cap in replies:
        if isinstance(cap, dict) and cap.get("path"):
            by_path[str(cap["path"])] = cap
    shots: list[dict] = []
    tmp_root = os.path.realpath(sdir / "tmp")
    evidence = sdir / "evidence"
    seq = int(session.get("evidence_seq") or 0)
    op_short = re.sub(r"[^0-9a-z]", "", operation_id.lower())[-8:] or uuid.uuid4().hex[:8]
    for tmp_path in expected_paths:
        cap = by_path.get(str(tmp_path))
        if cap is None:
            raise PreviewError("capture_failed", "runtime produced no capture for expected path",
                               status="failed", blocked_by="runtime_absent")
        if cap.get("error"):
            raise PreviewError("capture_failed", f"runtime capture failed: {cap['error']}",
                               status="failed", blocked_by="runtime_absent")
        try:
            st = os.lstat(tmp_path)
        except OSError:
            raise PreviewError("capture_failed", "runtime produced no fresh screenshot",
                               status="failed", blocked_by="runtime_absent")
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise PreviewError("capture_failed", "capture path is not a regular file",
                               status="failed", blocked_by="runtime_absent")
        if os.path.commonpath([tmp_root, os.path.realpath(tmp_path)]) != tmp_root:
            raise PreviewError("capture_failed", "capture escaped session tmp",
                               status="failed", blocked_by="runtime_absent")
        data = tmp_path.read_bytes()
        if not data:
            raise PreviewError("capture_failed", "empty screenshot capture",
                               status="failed", blocked_by="runtime_absent")
        dims = parse_png_size(tmp_path)
        if dims is None:
            raise PreviewError("capture_failed", "capture is not a valid PNG",
                               status="failed", blocked_by="runtime_absent")
        width, height = dims
        dest = None
        for _ in range(10000):
            seq += 1
            name = f"shot-g{generation}-{seq:04d}-{op_short}.png"
            candidate = evidence / name
            if write_exclusive_file(candidate, data, 0o600):
                dest = candidate
                break
        if dest is None:
            raise PreviewError("capture_failed", "could not allocate unique evidence file",
                               status="failed", blocked_by="runtime_absent")
        session["evidence_seq"] = seq
        shots.append({
            "path": str(dest),
            "sha256": sha256_bytes(data),
            "bytes": len(data),
            "width": width,
            "height": height,
            "generation": generation,
            "fresh": True,
        })
        try:
            tmp_path.unlink()
        except OSError:
            pass
    return shots


def _run_observation(ctx: CommandContext, session: dict, sdir: Path, action: str,
                     timeout, runtime_actions: list[dict],
                     expected_paths: list[Path]) -> tuple[dict, dict, list[dict]]:
    """Acquire a preview slot, run one runtime action batch, release cleanly."""
    cfg = ctx.cfg
    lease = _acquire_slot(ctx, session, sdir, action, timeout)
    hb = None
    released = False

    def cleanup_tmp():
        for p in expected_paths:
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

    try:
        with session_lock(sdir):
            _fresh_state(sdir, session)
            ctx.session = session
            rt = session.get("runtime") or {}
            if not runtime_alive(rt):
                raise PreviewError("runtime_absent", "session runtime is not running",
                                   status="failed", blocked_by="runtime_absent")
            runtime_for_request = dict(rt)
        hb = HeartbeatThread(ctx.ledger, lease).start()
        expected_pid = runtime_for_request.get("pid")
        gen = int(session.get("generation") or 0)
        try:
            reply, req_id = make_request(
                cfg, sdir, runtime_for_request, gen, runtime_actions,
                ctx.cancel, lambda: check_formal_demand(cfg))
        except RequestCancelled:
            hb.stop()
            _stop_and_record(cfg, ctx.ledger, session, sdir, "cancelled", "stopped")
            ctx.session = session
            ctx.ledger.release(lease, "cancelled/not rendered")
            released = True
            cleanup_tmp()
            raise PreviewError(
                "cancelled",
                "cancelled/not rendered; own session process group stopped",
                blocked_by="cancelled", status="refused",
                error="preview request cancelled", exit_code=130)
        except FormalPark as exc:
            hb.stop()
            ctx.ledger.release(lease, "formal_demand_parked")
            released = True
            park_session(cfg, ctx.ledger, session, sdir, exc.formal,
                         reason="formal_demand_parked")
            ctx.session = session
            cleanup_tmp()
            raise _formal_error(exc.formal, exc.waited_sec, exc.wait_timeout_sec)
        except PreviewError as exc:
            hb.stop()
            if exc.code in ("action_timeout", "runtime_absent"):
                with session_lock(sdir):
                    _fresh_state(sdir, session)
                    ctx.session = session
                    parked_rt = session.get("runtime") or {}
                if parked_rt.get("state") == "parked" and \
                        parked_rt.get("parked_reason") in ("formal_render_owner",
                                                           "deployment_fence"):
                    ctx.ledger.release(lease, "formal_demand_parked")
                    released = True
                    cleanup_tmp()
                    raise _parked_formal_error(parked_rt)
                _stop_and_record(cfg, ctx.ledger, session, sdir, exc.code, "stopped")
                ctx.session = session
            ctx.ledger.release(lease, f"{exc.code}/not rendered")
            released = True
            cleanup_tmp()
            raise
        try:
            if not isinstance(reply, dict):
                raise PreviewError("runtime_action_failed", "runtime reply is not an object",
                                   status="failed", blocked_by="runtime_absent")
            if str(reply.get("reply_id") or "") != req_id:
                raise PreviewError("runtime_mismatch",
                                   "runtime reply_id does not match request id",
                                   status="failed", blocked_by="runtime_absent")
            if int(reply.get("generation", -1)) != gen:
                raise PreviewError(
                    "runtime_mismatch",
                    "runtime reply generation does not match the session generation",
                    status="failed", blocked_by="stale_generation")
            reply_pid = reply.get("pid")
            if not isinstance(reply_pid, int) or isinstance(reply_pid, bool) or \
                    reply_pid != expected_pid:
                raise PreviewError("runtime_mismatch",
                                   "runtime reply pid does not match the session runtime pid",
                                   status="failed", blocked_by="runtime_absent")
            if not reply.get("ok", False):
                detail = "runtime action failed: " + str(reply.get("error"))
                raise PreviewError("runtime_action_failed", detail, status="failed",
                                   blocked_by="runtime_absent")
            with session_lock(sdir):
                _fresh_state(sdir, session)
                ctx.session = session
                fresh_rt = session.get("runtime") or {}
                if fresh_rt.get("state") == "parked" and \
                        fresh_rt.get("parked_reason") in ("formal_render_owner",
                                                          "deployment_fence"):
                    raise _parked_formal_error(fresh_rt)
                if fresh_rt.get("state") != "running" or \
                        not runtime_alive(fresh_rt) or \
                        fresh_rt.get("pid") != reply_pid:
                    stop_res = stop_runtime(cfg, fresh_rt, "runtime_absent")
                    new_rt = apply_stop_result(fresh_rt, stop_res,
                                               "runtime_absent", "stopped")
                    new_rt["mode"] = fresh_rt.get("mode") or \
                        session.get("runtime_mode") or "windowed"
                    session["runtime"] = new_rt
                    save_state(sdir, session)
                    ctx.session = session
                    raise PreviewError(
                        "runtime_absent",
                        "runtime process exited after reply; no fresh frame",
                        status="failed", blocked_by="runtime_absent")
                shots = _collect_captures(session, sdir, expected_paths, gen,
                                          reply, ctx.operation_id)
                save_state(sdir, session)
                ctx.session = session
            hb.stop()
            ctx.ledger.release(lease, "completed")
            released = True
            return reply, lease, shots
        except PreviewError:
            hb.stop()
            if not released:
                ctx.ledger.release(lease, "failed/not rendered")
                released = True
            cleanup_tmp()
            raise
    finally:
        if hb is not None:
            hb.stop()
        if not released:
            ctx.ledger.release(lease, "failed/not rendered")
        cleanup_tmp()


# ── look ────────────────────────────────────────────────────────────────────
def cmd_look(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    timeout = args.timeout
    manifest = _current_manifest_or_stale(session, cfg)
    _ensure_formal_clear(ctx, session, sdir)
    _ensure_runtime_for_observation(ctx, session, sdir, manifest)
    cap = sdir / "tmp" / ("capture-" + ctx.operation_id + "-0.png")
    actions = [{"type": "look", "capture_path": str(cap)}]
    reply, lease, shots = _run_observation(ctx, session, sdir, "look", timeout,
                                           actions, [cap])
    env = base_envelope(cfg, "look", ctx.operation_id, session=session)
    env["slot"] = _public_slot(lease)
    env["evidence"]["screenshots"] = shots
    env["evidence"]["state_snapshot"] = bounded_state(reply.get("state") or {}, 2048)
    env["evidence"]["logs"] = _log_entries(sdir, cfg, "all",
                                           min(cfg.log_tail_bytes, 512))
    env["result"] = {
        "frames": reply.get("frames"),
        "fresh": True,
        "screenshot_count": len(shots),
        "generation": session.get("generation"),
    }
    return env


# ── play ────────────────────────────────────────────────────────────────────
_ALLOWED_ACTIONS = {
    "mouse_move": {"type", "x", "y"},
    "mouse_click": {"type", "x", "y", "button"},
    "key": {"type", "key"},
    "touch": {"type", "x", "y", "phase", "index"},
    "wait_frames": {"type", "frames"},
    "look": {"type"},
}
_KEY_RE = re.compile(r"^[A-Za-z0-9_+ -]{1,32}$")
_FORBIDDEN_KEYS = {"eval", "exec", "shell", "bash", "sh", "cmd", "script",
                   "system", "path", "file", "write", "read", "run"}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _coord_ok(v) -> bool:
    return _is_int(v) and 0 <= v <= 4096


def validate_actions(raw: str, cfg: Config) -> list[dict]:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 8192:
        raise PreviewError("invalid_action", "actions JSON is missing or too large",
                           blocked_by="invalid_action")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PreviewError("invalid_action", f"actions JSON is invalid: {exc.msg}",
                           blocked_by="invalid_action") from exc
    if not isinstance(parsed, list) or not parsed:
        raise PreviewError("invalid_action", "actions must be a non-empty JSON list",
                           blocked_by="invalid_action")
    if len(parsed) > cfg.action_max:
        raise PreviewError("invalid_action",
                           f"action count exceeds bound {cfg.action_max}",
                           blocked_by="invalid_action")
    out = []
    for idx, action in enumerate(parsed):
        if not isinstance(action, dict):
            raise PreviewError("invalid_action", f"action {idx} must be an object",
                               blocked_by="invalid_action")
        kind = action.get("type")
        if kind not in _ALLOWED_ACTIONS:
            raise PreviewError("invalid_action",
                               f"action {idx} has unsupported type {kind!r}",
                               blocked_by="invalid_action")
        allowed = _ALLOWED_ACTIONS[kind]
        extra = set(action) - allowed
        if extra:
            raise PreviewError("invalid_action",
                               f"action {idx} ({kind}) carries unsupported field(s)",
                               blocked_by="invalid_action")
        for value in action.values():
            if isinstance(value, str) and any(tok in value for tok in
                                              ("/", "\\", "..", "\x00", "`", "$(")):
                raise PreviewError("invalid_action",
                                   f"action {idx} ({kind}) contains a forbidden path/script token",
                                   blocked_by="invalid_action")
        if kind == "mouse_move":
            if not _coord_ok(action.get("x")) or not _coord_ok(action.get("y")):
                raise PreviewError("invalid_action",
                                   f"action {idx} mouse_move coordinates out of range",
                                   blocked_by="invalid_action")
            out.append({"type": kind, "x": action["x"], "y": action["y"]})
        elif kind == "mouse_click":
            x = action.get("x", 0)
            y = action.get("y", 0)
            if not _coord_ok(x) or not _coord_ok(y):
                raise PreviewError("invalid_action",
                                   f"action {idx} mouse_click coordinates out of range",
                                   blocked_by="invalid_action")
            button = action.get("button", "left")
            if button not in ("left", "right", "middle"):
                raise PreviewError("invalid_action",
                                   f"action {idx} mouse_click button is invalid",
                                   blocked_by="invalid_action")
            out.append({"type": kind, "x": x, "y": y, "button": button})
        elif kind == "key":
            key = action.get("key")
            if not isinstance(key, str) or not _KEY_RE.match(key) or \
                    key.lower() in _FORBIDDEN_KEYS:
                raise PreviewError("invalid_action",
                                   f"action {idx} key is not an allowed key name",
                                   blocked_by="invalid_action")
            out.append({"type": kind, "key": key})
        elif kind == "touch":
            if not _coord_ok(action.get("x")) or not _coord_ok(action.get("y")):
                raise PreviewError("invalid_action",
                                   f"action {idx} touch coordinates out of range",
                                   blocked_by="invalid_action")
            phase = action.get("phase", "press")
            if phase not in ("press", "release"):
                raise PreviewError("invalid_action",
                                   f"action {idx} touch phase must be press or release",
                                   blocked_by="invalid_action")
            index = action.get("index", 0)
            if not _is_int(index) or not 0 <= index <= 9:
                raise PreviewError("invalid_action",
                                   f"action {idx} touch index out of range",
                                   blocked_by="invalid_action")
            out.append({"type": kind, "x": action["x"], "y": action["y"],
                        "phase": phase, "index": index})
        elif kind == "wait_frames":
            frames = action.get("frames")
            if not _is_int(frames) or not 1 <= frames <= 600:
                raise PreviewError("invalid_action",
                                   f"action {idx} wait_frames out of range 1..600",
                                   blocked_by="invalid_action")
            out.append({"type": kind, "frames": frames})
        elif kind == "look":
            out.append({"type": "look"})
    return out


def cmd_play(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    validated = validate_actions(args.actions, cfg)
    manifest = _current_manifest_or_stale(session, cfg)
    _ensure_formal_clear(ctx, session, sdir)
    _ensure_runtime_for_observation(ctx, session, sdir, manifest)
    runtime_actions: list[dict] = []
    expected: list[Path] = []
    look_seen = False
    for idx, action in enumerate(validated):
        if action["type"] == "look":
            cap = sdir / "tmp" / ("capture-" + ctx.operation_id + f"-{idx}.png")
            runtime_actions.append({"type": "look", "capture_path": str(cap)})
            expected.append(cap)
            look_seen = True
        else:
            runtime_actions.append(dict(action))
    if not look_seen:
        cap = sdir / "tmp" / ("capture-" + ctx.operation_id + "-final.png")
        runtime_actions.append({"type": "look", "capture_path": str(cap)})
        expected.append(cap)
    reply, lease, shots = _run_observation(ctx, session, sdir, "play",
                                           args.timeout, runtime_actions, expected)
    env = base_envelope(cfg, "play", ctx.operation_id, session=session)
    env["slot"] = _public_slot(lease)
    env["evidence"]["screenshots"] = shots
    state = bounded_state(reply.get("state") or {}, 2048)
    if isinstance(state, dict) and state.get("truncated"):
        env["limits"]["truncated"] = True
    env["evidence"]["state_snapshot"] = state
    env["evidence"]["logs"] = _log_entries(sdir, cfg, "all",
                                           min(cfg.log_tail_bytes, 512))
    inputs = reply.get("inputs")
    env["result"] = {
        "actions_applied": len(validated),
        "frames": reply.get("frames"),
        "state": bounded_state(state, 1024),
        "inputs": inputs[:64] if isinstance(inputs, list) else [],
        "screenshot_count": len(shots),
        "generation": session.get("generation"),
    }
    return env


# ── logs / stop / health ────────────────────────────────────────────────────
def cmd_logs(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    entries = _log_entries(sdir, cfg, args.stream, args.tail)
    env = base_envelope(cfg, "logs", ctx.operation_id, session=session)
    env["evidence"]["logs"] = entries
    env["result"] = {
        "stream": args.stream,
        "tail_bytes": max(0, min(int(args.tail) if args.tail is not None
                                 else cfg.log_tail_bytes, cfg.log_tail_bytes)),
        "log_count": len(entries),
    }
    return env


def cmd_stop(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        rt = session.get("runtime") or {}
        already_stopped = (not rt.get("processes") and
                           rt.get("state") in ("stopped", "parked"))
        released = ctx.ledger.release_session_slots(session["session_id"], "stopped")
        ctx.ledger.clear_session_queue(session["session_id"])
        stop_res = stop_runtime(cfg, rt, "stopped")
        new_rt = apply_stop_result(rt, stop_res, "stopped", "stopped")
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        session["runtime"] = new_rt
        save_state(sdir, session)
        ctx.session = session
    result = {
        "stopped": stop_res["stopped"],
        "already_stopped": bool(already_stopped),
        "released_slots": released,
        "residual_processes": stop_res["residual_processes"],
    }
    if not stop_res["stopped"]:
        raise PreviewError("residual_processes",
                           "stop could not confirm owned processes exited",
                           status="failed",
                           blocked_by="owner_lost_requires_reconciliation",
                           needs_reconciliation=True, extra=result)
    env = base_envelope(cfg, "stop", ctx.operation_id, session=session,
                        status="stopped", ok=True)
    env["result"] = result
    return env


def cmd_health(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    requested = getattr(args, "session", None)
    session = None
    if requested:
        session, _sdir = load_session(cfg, requested)
        ctx.requested_session = requested
        ctx.session = session
    inspect = ctx.ledger.inspect()
    own_ids: set[str] = set()
    summaries: list[dict] = []
    if session:
        own_ids.add(session["session_id"])
        summaries.append(_session_summary(session))
    elif cfg.sessions_dir.is_dir():
        for child in sorted(cfg.sessions_dir.iterdir()):
            if not SID_RE.match(child.name):
                continue
            state_path = child / "state.json"
            try:
                st = os.lstat(state_path)
                if not stat.S_ISREG(st.st_mode):
                    continue
                rec = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(rec, dict) or rec.get("session_id") != child.name:
                continue
            if rec.get("owner") != cfg.owner or rec.get("worker_id") != cfg.worker_id:
                continue
            if rec.get("attempt_id") != cfg.attempt_id or \
                    rec.get("project_id") != cfg.project_id:
                continue
            own_ids.add(child.name)
            summaries.append(_session_summary(rec))
    own_slots = [r for r in inspect["slots"] if r.get("session_id") in own_ids]
    own_queue = [r for r in inspect["queue"] if r.get("session_id") in own_ids]
    formal = check_formal_demand(cfg)
    env = base_envelope(cfg, "health", ctx.operation_id, session=session)
    env["result"] = {
        "worker": {
            "worker_id": cfg.worker_id,
            "scope": "cli-invocation",
            "resident": False,
            "liveness": "transient-cli-process",
            "alive_observed": True,
            "pid": os.getpid(),
            "boot_id": boot_id(),
            "timestamp_utc": utc_iso(None),
            "note": ("health reports this single CLI invocation only; V0 has no "
                     "resident preview service. Per-session watcher/runtime live "
                     "states are in sessions[]."),
        },
        "slots": {
            "capacity": inspect["capacity"],
            "used": inspect["used"],
            "owner_lost": inspect["owner_lost"],
            "queue_count": inspect["queue_count"],
            "rows": own_slots,
            "queue": own_queue,
        },
        "formal": formal,
        "formal_render_owner_active": bool(formal["formal_render_owner_active"]),
        "deployment_fence_held": bool(formal["deployment_fence_held"]),
        "render_backend": {
            "mode": cfg.render_backend,
            "backend": "cpu" if cfg.render_backend == "cpu" else "gpu",
            "gpu_available": False,
            "device": None,
            "gl_device": "not_observed",
        },
        "sessions": summaries,
    }
    return env


def _session_summary(rec: dict) -> dict:
    rt = rec.get("runtime") or {}
    return {
        "session_id": rec.get("session_id"),
        "project_id": rec.get("project_id"),
        "attempt_id": rec.get("attempt_id"),
        "worker_id": rec.get("worker_id"),
        "owner": rec.get("owner"),
        "generation": rec.get("generation"),
        "runtime_state": rt.get("state"),
        "runtime_pid": rt.get("pid"),
        "runtime_live": runtime_alive(rt),
        "watcher_live": watcher_alive(rt),
        "residual_unconfirmed": has_residual_records(rt),
        "residual_processes": (rt.get("residual_processes") or [])[:8],
        "created_utc": rec.get("created_utc"),
        "updated_utc": rec.get("updated_utc"),
    }


# ── resident formal-demand watcher (internal `_watch` command) ──────────────
def watch_main(argv: list[str]) -> int:
    if len(argv) < 6:
        return 2
    try:
        sdir = Path(argv[0])
        state_root = Path(argv[1])
        owners_db = Path(argv[2])
        dep_lock = Path(argv[3])
        poll = max(0.02, float(argv[4]))
        stop_wait = max(0.05, float(argv[5]))
    except (ValueError, OSError):
        return 2
    wcfg = SimpleNamespace(
        state_root=state_root,
        ledger_path=state_root / "preview-slots.sqlite3",
        fence_path=state_root / "preview-slots.lock",
        formal_owners_db=owners_db,
        deployment_lock=dep_lock,
        stop_wait_sec=stop_wait,
        worker_id="watcher",
    )
    while True:
        try:
            formal = check_formal_demand(wcfg)
            if formal.get("formal_demand"):
                with session_lock(sdir):
                    try:
                        fresh = _fresh_state(sdir)
                    except PreviewError:
                        return 0
                    sid = fresh.get("session_id")
                    rt = fresh.get("runtime") or {}
                    if not isinstance(rt, dict) or not rt.get("processes"):
                        return 0
                    # Never signal our own watcher record/process group; the
                    # watcher exits naturally after saving the parked state.
                    me = os.getpid()
                    stoppable = dict(rt)
                    stoppable["processes"] = [
                        p for p in (rt.get("processes") or [])
                        if not (isinstance(p, dict) and
                                (p.get("pid") == me or p.get("role") == "watcher"))]
                    stop_res = stop_runtime(wcfg, stoppable,
                                            "formal_demand_parked")
                    ledger = SlotLedger(wcfg)
                    ledger.release_session_slots(sid, "formal_demand_parked")
                    ledger.clear_session_queue(sid)
                    park_reason = formal.get("blocked_by") or "formal_demand"
                    new_rt = apply_stop_result(rt, stop_res, park_reason, "parked")
                    new_rt["mode"] = rt.get("mode") or fresh.get("runtime_mode") or "windowed"
                    if not stop_res.get("stopped"):
                        new_rt["parked_reason"] = park_reason
                    fresh["runtime"] = new_rt
                    save_state(sdir, fresh)
                return 0
            if not (sdir / "state.json").is_file():
                return 0
        except PreviewError:
            pass
        except Exception:
            pass
        time.sleep(poll)
