"""Preview session commands: start/check/reload/look/play/logs/stop/health."""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import select
import shutil
import stat
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from . import (PROBE_FILENAME, SCHEMA)
from .config import Config, PreviewError, load_config
from .envelope import (base_envelope, bounded_state, bounded_text,
                       emit_envelope, envelope_line_bytes, json_bytes,
                       open_private_lock_file, sanitize_text, sha256_bytes,
                       sha256_file, utc_iso, validate_no_symlink_ancestors,
                       write_exclusive_file, write_private_dir,
                       write_private_file)
from .runtime import (RequestCancelled, _unseal_and_remove, apply_stop_result,
                      cache_identity, compile_staged, has_residual_records,
                      install_probe, make_request, parse_png_size,
                      parse_png_size_bytes, prepare_candidate_cache,
                      read_cache_identity, resolve_session_cache,
                      run_web_export, runtime_alive, start_runtime,
                      start_watcher, stop_runtime, verify_process_record,
                      watcher_alive)
from .slots import (FormalPark, HeartbeatThread, SlotLedger, boot_id,
                    check_formal_demand, proc_identity)
from .source import (Manifest, _manifest_invalid, apply_sync,
                     authorize_worktree, build_manifest,
                     check_manifest_change, load_manifest_entries,
                     read_committed_manifest, restore_snapshot,
                     save_manifest_entries, source_mismatches,
                     stage_manifest)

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
    try:
        fd = open_private_lock_file(sdir / "session.lock")
    except OSError as exc:
        raise PreviewError(
            "session_layout_invalid",
            f"session lock file is not a safe private regular file: {exc}",
            status="failed", blocked_by="source_boundary") from exc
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
    try:
        sst = os.lstat(sdir)
        if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode):
            raise PreviewError("unknown_session", "unknown preview session",
                               blocked_by="not_authorized")
    except OSError:
        raise PreviewError("unknown_session", "unknown preview session",
                           blocked_by="not_authorized")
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


def _bump_lifecycle(session: dict) -> None:
    """Increment session lifecycle revision on runtime state transitions."""
    session["lifecycle_revision"] = int(session.get("lifecycle_revision") or 0) + 1


def _manifest_matches_session(session: dict, manifest: Manifest) -> bool:
    src = session.get("source") or {}
    return (src.get("sync_manifest_sha256") == manifest.sha256 and
            src.get("commit") == manifest.commit and
            src.get("tree") == manifest.tree and
            session.get("untracked_policy") == manifest.untracked_policy)


def _bound_stale_error(detail: str, generation: int | None = None) -> PreviewError:
    extra = {"reload_required": True}
    if generation is not None:
        extra["generation"] = generation
    return PreviewError("stale_generation", detail,
                        blocked_by="stale_generation", status="refused",
                        error="preview source is stale", extra=extra)


def _remove_shots(shots: list[dict]) -> None:
    from .envelope import validate_no_symlink_ancestors
    for shot in shots or []:
        try:
            path = shot.get("path") if isinstance(shot, dict) else None
            if isinstance(path, str) and path:
                validate_no_symlink_ancestors(path, include_self=False)
                os.unlink(path)
        except (OSError, PreviewError):
            pass


def _source_reconciliation_error(session: dict, mismatches: list[str],
                                 action: str) -> PreviewError:
    marker = session.get("rollback_reconciliation") or {}
    return PreviewError(
        "source_reconciliation_required",
        f"session source does not match committed manifest; {action} refused",
        blocked_by="owner_lost_requires_reconciliation", status="refused",
        error="preview source requires reconciliation", owner_kind="owner_lost",
        needs_reconciliation=True,
        extra={
            "generation": session.get("generation"),
            "source_mismatches": mismatches[:8],
            "previous_generation_preserved": False,
            "rollback_material_preserved": bool(
                marker.get("rollback_material_preserved", bool(marker))),
            "rollback_material": marker.get("rollback_material"),
            "rollback_errors": (marker.get("rollback_errors") or [])[:8],
        })


def _read_private_regular(path: Path) -> bytes:
    from .envelope import validate_no_symlink_ancestors
    validate_no_symlink_ancestors(path, include_self=False)
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or \
            lst.st_nlink != 1:
        raise OSError(f"not a private regular file: {path.name}")
    return path.read_bytes()


def _committed_manifest_digest(session: dict) -> str:
    top = session.get("manifest_sha256")
    src = (session.get("source") or {}).get("sync_manifest_sha256")
    if not isinstance(top, str) or not top:
        raise _manifest_invalid(
            "session record is missing top-level committed manifest digest")
    if not isinstance(src, str) or not src:
        raise _manifest_invalid(
            "session record is missing source committed manifest digest")
    if top != src:
        raise _manifest_invalid(
            "committed manifest digest fields disagree")
    return top


def _verify_committed_source(session: dict, sdir: Path, action: str) -> list[dict]:
    """Committed manifest digest/material and source must match byte-for-byte."""
    expected = _committed_manifest_digest(session)
    raw, entries, digest = read_committed_manifest(
        sdir, expected_sha256=expected)
    marker = session.get("rollback_reconciliation") or {}
    if marker:
        marker_digest = marker.get("manifest_sha256")
        if marker_digest != digest:
            raise _manifest_invalid(
                "manifest digest does not match rollback reconciliation record")
        if marker.get("rollback_material_preserved"):
            mat_stage = marker.get("rollback_material")
            if not isinstance(mat_stage, str) or not mat_stage:
                raise _manifest_invalid("rollback material path is missing")
            mat_path = Path(mat_stage) / "rollback_material" / \
                "manifest.previous.json"
            try:
                prev_raw = _read_private_regular(mat_path)
            except OSError as exc:
                raise _manifest_invalid(
                    "rollback manifest material is unavailable") from exc
            if prev_raw != raw or sha256_bytes(prev_raw) != marker_digest:
                raise _manifest_invalid(
                    "manifest does not match persisted rollback material")
    strict = bool(marker)
    mismatches = source_mismatches(sdir / "source", entries,
                                   allow_unexpected=not strict)
    if mismatches:
        raise _source_reconciliation_error(session, mismatches, action)
    return entries


def _persist_rollback_material(stage: Path, backups: list,
                               old_manifest) -> tuple[list[str], bool]:
    """Persist durable rollback bytes/metadata inside the retained stage.

    Returns (errors, preserved) where preserved is True only if every write
    (backup bytes, previous manifest snapshot, metadata) succeeded.
    """
    errs: list[str] = []
    try:
        from .envelope import validate_no_symlink_ancestors
        validate_no_symlink_ancestors(stage, include_self=True)
        mat_dir = stage / "rollback_material"
        write_private_dir(mat_dir)
        meta = {"created_utc": utc_iso(None), "backups": []}
        for idx, item in enumerate(backups or []):
            dest, prev_bytes, prev_mode = item
            entry = {"dest": str(dest), "had_prev": prev_bytes is not None,
                     "mode": prev_mode}
            if prev_bytes is not None:
                rel_name = f"backup-{idx:04d}.bin"
                write_private_file(mat_dir / rel_name, prev_bytes, 0o600)
                entry["file"] = rel_name
            meta["backups"].append(entry)
        if isinstance(old_manifest, tuple) and len(old_manifest) == 2:
            write_private_file(mat_dir / "manifest.previous.json",
                               old_manifest[0], 0o600)
            meta["manifest_previous_sha256"] = sha256_bytes(old_manifest[0])
        write_private_file(mat_dir / "backups.json", json_bytes(meta), 0o600)
    except (OSError, PreviewError) as exc:
        errs.append(f"rollback material persistence failed: {type(exc).__name__}")
        return errs, False
    return errs, True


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


def _expected_runtime_identity(rt: dict) -> dict | None:
    if not isinstance(rt, dict):
        return None
    godot = next((p for p in (rt.get("processes") or [])
                  if isinstance(p, dict) and p.get("role") == "godot"), None)
    if godot is None:
        return None
    return {
        "generation": None,
        "pid": rt.get("pid"),
        "display": rt.get("display"),
        "godot": {k: godot.get(k) for k in
                  ("role", "pid", "pgid", "boot_id", "process_start_ticks")},
    }


def _runtime_matches_identity(fresh_rt: dict, expected: dict) -> bool:
    if not isinstance(fresh_rt, dict) or not isinstance(expected, dict):
        return False
    if fresh_rt.get("state") != "running":
        return False
    if fresh_rt.get("pid") != expected.get("pid"):
        return False
    godot = next((p for p in (fresh_rt.get("processes") or [])
                  if isinstance(p, dict) and p.get("role") == "godot"), None)
    if godot is None:
        return False
    return all(godot.get(k) == expected["godot"].get(k)
               for k in ("role", "pid", "pgid", "boot_id", "process_start_ticks"))


def _close_registration_fd(fd) -> None:
    if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _merge_record_dicts(first, second) -> list[dict]:
    out: list[dict] = []
    seen: set = set()
    for item in list(first or []) + list(second or []):
        if not isinstance(item, dict):
            continue
        key = (item.get("role"), item.get("pid"), item.get("pgid"))
        if key in seen:
            continue
        out.append(dict(item))
        seen.add(key)
    return out


def _runtime_display(runtime: dict | None) -> str | None:
    if not isinstance(runtime, dict):
        return None
    disp = runtime.get("display")
    if isinstance(disp, str) and disp:
        return disp
    for key in ("processes", "residual_records", "residual_processes"):
        for proc in runtime.get(key) or []:
            if isinstance(proc, dict) and proc.get("role") == "xvfb":
                d = proc.get("display")
                if isinstance(d, str) and d:
                    return d
    return None


def _attach_cleanup_facts(target: BaseException, stop_res: dict, *,
                           persisted: bool | None = None) -> dict:
    """Attach truthful cleanup/reconciliation facts without dropping prior facts."""
    extra = getattr(target, "extra", None)
    if not isinstance(extra, dict):
        extra = {}
        try:
            setattr(target, "extra", extra)
        except Exception:
            return {}
    display = stop_res.get("display") if isinstance(stop_res, dict) else None
    if display is not None and not extra.get("display"):
        extra["display"] = display
    old_records = extra.get("residual_records") or []
    old_procs = extra.get("residual_processes") or []
    if not stop_res.get("stopped"):
        records = _merge_record_dicts(old_records,
                                      stop_res.get("residual_records"))
        procs = _merge_record_dicts(old_procs,
                                    stop_res.get("residual_processes"))
        if not records:
            records = [dict(p) for p in procs]
        if not procs:
            procs = [dict(r) for r in records]
        extra["residual_processes"] = procs
        extra["residual_records"] = records
        extra["cleanup_confirmed"] = False
        if persisted is not None:
            extra["residuals_persisted"] = bool(persisted)
            extra["state_persisted"] = bool(persisted)
        try:
            setattr(target, "needs_reconciliation", True)
        except Exception:
            pass
    elif old_records or old_procs:
        extra["cleanup_confirmed"] = False
        try:
            setattr(target, "needs_reconciliation", True)
        except Exception:
            pass
        if persisted is not None:
            extra["residuals_persisted"] = bool(persisted)
            extra["state_persisted"] = bool(persisted)
    else:
        extra.setdefault("cleanup_confirmed", True)
        if persisted is not None:
            extra["residuals_persisted"] = bool(persisted)
            extra["state_persisted"] = bool(persisted)
    return extra


def _runtime_residual_lists(runtime: dict | None) -> tuple[list, list]:
    if not isinstance(runtime, dict):
        return [], []
    if not (runtime.get("residual_unconfirmed") or
            runtime.get("residual_processes") or
            runtime.get("residual_records")):
        return [], []
    records = [dict(p) for p in (runtime.get("residual_records") or [])
               if isinstance(p, dict)]
    procs = [dict(p) for p in (runtime.get("residual_processes") or [])
             if isinstance(p, dict)]
    if not records:
        records = [dict(p) for p in (runtime.get("processes") or [])
                   if isinstance(p, dict)]
    if not procs:
        procs = [dict(p) for p in records]
    return procs, records


def _merge_residual_lists(procs_a, records_a, procs_b, records_b
                          ) -> tuple[list, list]:
    procs = _merge_record_dicts(procs_a, procs_b)
    records = _merge_record_dicts(records_a, records_b)
    if not records:
        records = [dict(p) for p in procs]
    if not procs:
        procs = [dict(r) for r in records]
    return procs, records


def _attach_reconciliation_from_session(target: BaseException, session: dict | None,
                                        *, persisted: bool = True
                                        ) -> BaseException:
    rt = (session or {}).get("runtime") if isinstance(session, dict) else None
    procs, records = _runtime_residual_lists(rt)
    extra = getattr(target, "extra", None)
    if isinstance(extra, dict):
        eprocs = extra.get("residual_processes") or []
        erecords = extra.get("residual_records") or []
        if eprocs or erecords:
            procs, records = _merge_residual_lists(procs, records,
                                                   eprocs, erecords)
    if not procs and not records:
        return target
    if not isinstance(extra, dict):
        extra = {}
        try:
            setattr(target, "extra", extra)
        except Exception:
            return target
    extra["residual_processes"] = procs
    extra["residual_records"] = records
    extra["cleanup_confirmed"] = False
    if extra.get("state_persisted") is False:
        persisted = False
    extra["residuals_persisted"] = bool(persisted)
    extra.setdefault("state_persisted", bool(persisted))
    display = _runtime_display(rt)
    if display and not extra.get("display"):
        extra["display"] = display
    try:
        setattr(target, "needs_reconciliation", True)
    except Exception:
        pass
    return target


def _persisted_state_facts(sdir: Path) -> dict:
    try:
        data = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    rt = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
    return {
        "persisted_generation": data.get("generation"),
        "persisted_runtime_state": rt.get("state"),
    }


def _save_state_checked(sdir: Path, session: dict) -> tuple[bool, str | None]:
    try:
        save_state(sdir, session)
        return True, None
    except BaseException as exc:
        return False, f"{type(exc).__name__}: {exc}"[:256]


def _persist_failed_state_checked(sdir: Path, session: dict, ctx,
                                  exc: BaseException, *, mode: str) -> None:
    """Persist terminal failed state and record truthful persistence facts."""
    _bump_lifecycle(session)
    persisted, save_error = _save_state_checked(sdir, session)
    ctx.session = session
    rt = session.get("runtime") or {}
    procs, records = _runtime_residual_lists(rt)
    extra = getattr(exc, "extra", None)
    if not isinstance(extra, dict):
        extra = {}
        try:
            setattr(exc, "extra", extra)
        except Exception:
            extra = {}
    ep = extra.get("residual_processes") or []
    er = extra.get("residual_records") or []
    if ep or er:
        procs, records = _merge_residual_lists(procs, records, ep, er)
    has_residual = bool(procs or records)
    if has_residual:
        extra["residual_processes"] = procs
        extra["residual_records"] = records
        extra["cleanup_confirmed"] = False
    else:
        extra.setdefault("cleanup_confirmed", True)
    extra["residuals_persisted"] = bool(persisted)
    extra["state_persisted"] = bool(persisted)
    if save_error is not None:
        extra["save_error"] = save_error
    if not persisted:
        extra.update(_persisted_state_facts(sdir))
    display = _runtime_display(rt) or extra.get("display")
    if display and not extra.get("display"):
        extra["display"] = display
    needs = bool(has_residual or not persisted)
    if isinstance(exc, PreviewError):
        if needs:
            exc.needs_reconciliation = True
            if not persisted:
                exc.blocked_by = "owner_lost_requires_reconciliation"
        if save_error is not None:
            detail = getattr(exc, "detail", "") or str(exc)
            if "state persistence failed" not in detail:
                exc.detail = f"{detail}; state persistence failed"
                exc.error = exc.detail
                exc.args = (exc.detail,)
    else:
        if needs:
            try:
                setattr(exc, "needs_reconciliation", True)
            except Exception:
                pass
            if not persisted:
                try:
                    setattr(exc, "blocked_by",
                            "owner_lost_requires_reconciliation")
                except Exception:
                    pass


def _failed_runtime_from_exc(exc: BaseException, mode: str) -> dict:
    extra = getattr(exc, "extra", {}) or {}
    res_records = list(extra.get("residual_records") or [])
    res_procs = list(extra.get("residual_processes") or [])
    display = extra.get("display")
    if display is None:
        for rec in res_records + res_procs:
            if isinstance(rec, dict) and rec.get("role") == "xvfb" and \
                    isinstance(rec.get("display"), str):
                display = rec.get("display")
                break
    if res_records or res_procs:
        if not res_records:
            res_records = [{"role": "godot", "status": "unknown",
                            "reason": "unconfirmed cleanup"}]
        out = {
            "state": "failed", "mode": mode, "processes": res_records,
            "residual_processes": res_procs,
            "residual_records": res_records,
            "residual_unconfirmed": True,
            "failed_reason": "residual_processes",
            "reason": getattr(exc, "code", "runtime_start_failed"),
            "stopped_utc": utc_iso(None),
        }
    else:
        out = {"state": "failed", "mode": mode, "processes": [],
               "reason": getattr(exc, "code", "runtime_start_failed"),
               "stopped_utc": utc_iso(None)}
    if display:
        out["display"] = display
    return out


def _cleanup_failed_registration(cfg: Config, runtime: dict, sdir: Path,
                                 sid: str, mode: str,
                                 exc: BaseException) -> dict:
    display = _runtime_display(runtime)
    try:
        stop_res = stop_runtime(cfg, runtime, "runtime_start_failed",
                                session_dir=sdir, session_id=sid,
                                display=runtime.get("display"))
    except BaseException:
        records = [dict(p) for p in (runtime.get("processes") or [])
                   if isinstance(p, dict)]
        stop_res = {"stopped": False,
                    "residual_processes": records,
                    "residual_records": records}
    if not isinstance(stop_res, dict):
        stop_res = {"stopped": False, "residual_processes": [],
                    "residual_records": []}
    if stop_res.get("display") is None and display:
        stop_res["display"] = display
    if isinstance(exc, PreviewError):
        err = exc
        _attach_cleanup_facts(err, stop_res)
    else:
        err = PreviewError(
            "runtime_start_failed",
            f"watcher registration failed: {type(exc).__name__}",
            status="failed", blocked_by="runtime_absent")
        _attach_cleanup_facts(err, stop_res)
        _attach_cleanup_facts(exc, stop_res)
    failed = _failed_runtime_from_exc(err, mode)
    if display and not failed.get("display"):
        failed["display"] = display
    return failed

def _runtime_ready_verified(cfg: Config, runtime: dict, sdir: Path,
                            sid: str) -> bool:
    if not runtime_alive(runtime, cfg, sdir, sid):
        return False
    control_dir = runtime.get("control_dir")
    if not control_dir:
        return True
    ready_path = Path(control_dir) / "ready.json"
    try:
        validate_no_symlink_ancestors(ready_path, include_self=True)
        lst = os.lstat(ready_path)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return False
        data = json.loads(ready_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    # Recheck liveness after the final ready.json read so an exit during that
    # read cannot be reported as a live runtime.
    if not runtime_alive(runtime, cfg, sdir, sid):
        return False
    procs = runtime.get("processes") or []
    godot = next((p for p in procs
                  if isinstance(p, dict) and p.get("role") == "godot"), None)
    if not isinstance(data, dict) or godot is None:
        return False
    return (data.get("pid") == godot.get("pid") and
            data.get("generation") == runtime.get("generation"))


def _verify_success_boundary(cfg: Config, runtime: dict, sdir: Path,
                             sid: str, mode: str, deadline: float | None, *,
                             require_watcher: bool = True) -> None:
    """Recheck watcher, runtime, display helper, and deadline atomically."""
    def _fail(detail: str) -> None:
        raise PreviewError("runtime_start_failed", detail,
                           status="failed", blocked_by="runtime_absent")

    def _check_deadline() -> None:
        if deadline is None:
            if require_watcher:
                _fail("watcher registration deadline is missing")
            return
        try:
            dl = float(deadline)
        except (TypeError, ValueError):
            _fail("watcher registration deadline is invalid")
        now = time.monotonic()
        upper = now + float(cfg.start_wait_sec)
        if not math.isfinite(dl) or not math.isfinite(upper):
            _fail("watcher registration deadline is not finite")
        if now >= min(dl, upper):
            _fail("watcher registration deadline exceeded before start success")

    def _check_runtime() -> None:
        _check_deadline()
        if not _runtime_ready_verified(cfg, runtime, sdir, sid):
            _check_deadline()
            _fail("runtime exited before start success")
        _check_deadline()

    def _check_watcher() -> None:
        _check_deadline()
        if require_watcher and not watcher_alive(runtime, cfg, sdir, sid):
            _check_deadline()
            _fail("watcher exited before start success")
        _check_deadline()

    def _check_xvfb() -> None:
        _check_deadline()
        if mode == "windowed":
            procs = runtime.get("processes") or []
            xvfb = next((p for p in procs
                         if isinstance(p, dict) and p.get("role") == "xvfb"),
                        None)
            if xvfb is None or verify_process_record(
                    xvfb, cfg, sdir, sid,
                    display=runtime.get("display"))["status"] != "live":
                _check_deadline()
                _fail("display helper exited before start success")
            _check_deadline()

    for _ in range(2):
        _check_runtime()
        _check_watcher()
        _check_xvfb()
    _check_runtime()
    _check_watcher()
    _check_deadline()

def _launch_runtime(cfg: Config, sdir: Path, session_id: str, generation: int,
                    mode: str) -> dict:
    """Start runtime + registered resident watcher; verify all live identities."""
    runtime = start_runtime(cfg, sdir, session_id, generation, mode)
    registration_fd = None
    watcher = None
    try:
        watcher_launch_started = time.monotonic()
        watcher = start_watcher(cfg, sdir, session_id)
        registration_deadline = watcher.pop("_registration_deadline", None)
        registration_fd = watcher.pop("_registration_fd", None)
        configured_upper = watcher_launch_started + float(cfg.start_wait_sec)
        if registration_deadline is None:
            registration_deadline = configured_upper
        else:
            registration_deadline = min(float(registration_deadline),
                                        configured_upper)
        if not math.isfinite(float(registration_deadline)):
            registration_deadline = None
        procs = list(runtime.get("processes") or [])
        procs.append(watcher)
        runtime["processes"] = procs
        godot_live = runtime_alive(runtime, cfg, sdir, session_id)
        watch_live = watcher_alive(runtime, cfg, sdir, session_id)
        xvfb_live = True
        if mode == "windowed":
            xvfb = next((p for p in procs if p.get("role") == "xvfb"), None)
            xvfb_live = xvfb is not None and verify_process_record(
                xvfb, cfg, sdir, session_id,
                display=runtime.get("display"))["status"] == "live"
        if not (godot_live and watch_live and xvfb_live):
            raise PreviewError("runtime_start_failed",
                               "runtime/watcher readiness verification failed",
                               status="failed", blocked_by="runtime_absent")
        if registration_deadline is not None:
            runtime["_registration_deadline"] = registration_deadline
        if registration_fd is not None:
            runtime["_registration_fd"] = registration_fd
            registration_fd = None
        return runtime
    except BaseException as exc:
        fds: list[int] = []
        if isinstance(registration_fd, int) and registration_fd >= 0:
            fds.append(registration_fd)
            registration_fd = None
        if watcher is not None:
            try:
                watcher.pop("_registration_deadline", None)
                wfd = watcher.pop("_registration_fd", None)
            except Exception:
                wfd = None
            if isinstance(wfd, int) and not isinstance(wfd, bool) and wfd >= 0:
                if wfd not in fds:
                    fds.append(wfd)
            procs = runtime.get("processes") if isinstance(runtime, dict) else None
            if isinstance(procs, list) and not any(p is watcher for p in procs):
                procs.append(watcher)
                runtime["processes"] = procs
        if isinstance(runtime, dict):
            rfd = runtime.pop("_registration_fd", None)
            if isinstance(rfd, int) and not isinstance(rfd, bool) and rfd >= 0:
                if rfd not in fds:
                    fds.append(rfd)
        for fd in fds:
            _close_registration_fd(fd)
        try:
            stop_res = stop_runtime(cfg, runtime, "runtime_start_failed",
                                    session_dir=sdir, session_id=session_id,
                                    display=runtime.get("display"))
        except BaseException:
            records = [dict(p) for p in (runtime.get("processes") or [])
                       if isinstance(p, dict)]
            stop_res = {"stopped": False,
                        "residual_processes": records,
                        "residual_records": records}
        if isinstance(stop_res, dict) and stop_res.get("display") is None:
            stop_res["display"] = _runtime_display(runtime)
        _attach_cleanup_facts(exc, stop_res)
        if isinstance(exc, PreviewError):
            raise
        if isinstance(exc, Exception):
            wrapped = PreviewError(
                "runtime_start_failed",
                f"runtime start failed: {type(exc).__name__}",
                status="failed", blocked_by="runtime_absent")
            _attach_cleanup_facts(wrapped, stop_res)
            raise wrapped from exc
        raise

def _best_effort_ledger_cleanup(ledger, session_id: str, reason: str
                                ) -> tuple[int, PreviewError | None]:
    """Settle preview slots/queue without ever masking a confirmed stop."""
    released = 0
    refusal: PreviewError | None = None
    try:
        released = ledger.release_session_slots(session_id, reason)
    except PreviewError as exc:
        refusal = exc
    except Exception as exc:
        refusal = PreviewError(
            "ledger_cleanup_failed",
            f"preview ledger cleanup failed: {type(exc).__name__}",
            status="failed", blocked_by="preview_render_slot")
    if refusal is None:
        try:
            ledger.clear_session_queue(session_id)
        except PreviewError as exc:
            refusal = exc
        except Exception as exc:
            refusal = PreviewError(
                "ledger_cleanup_failed",
                f"preview ledger cleanup failed: {type(exc).__name__}",
                status="failed", blocked_by="preview_render_slot")
    return released, refusal


def park_session(cfg: Config, ledger: SlotLedger, session: dict, sdir: Path,
                 formal: dict, reason: str = "formal_demand_parked") -> dict:
    """Park a running session under formal demand; never resurrect stopped."""
    with session_lock(sdir):
        _fresh_state(sdir, session)
        rt = session.get("runtime") or {}
        state = rt.get("state")
        sid = session["session_id"]
        has_moved = bool(rt.get("processes")) or bool(rt.get("pid")) or \
            has_residual_records(rt)
        # Stopped or empty failed/parked sessions are not converted or
        # rewritten; a failed session that still records live/residual
        # processes must have those owned processes stopped under formal demand.
        if state == "stopped" or (
                state in ("failed", "parked") and not has_moved):
            released, refusal = _best_effort_ledger_cleanup(
                ledger, sid, "formal_demand_parked")
            out = {"stopped": not has_residual_records(rt),
                   "residual_processes": rt.get("residual_processes") or [],
                   "residual_records": rt.get("residual_records") or [],
                   "residual_groups": rt.get("residual_groups") or [],
                   "killed": False, "state_unchanged": True,
                   "released_slots": released,
                   "ledger_cleanup_ok": refusal is None}
            if refusal is not None:
                out["ledger_refusal"] = refusal.refusal()
            return out
        stop_res = stop_runtime(cfg, rt, "formal_demand_parked",
                                session_dir=sdir, session_id=sid,
                                display=rt.get("display"))
        park_reason = formal.get("blocked_by") or "formal_demand"
        desired = "parked" if state in ("running", "parked") else "failed"
        new_rt = apply_stop_result(rt, stop_res, park_reason, desired)
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        if not stop_res.get("stopped"):
            if desired == "parked":
                new_rt["parked_reason"] = park_reason
                new_rt["parked_owner_kind"] = formal.get("owner_kind")
                new_rt["parked_owner_id"] = formal.get("owner_id")
        session["runtime"] = new_rt
        _bump_lifecycle(session)
        # Persist confirmed process stop before any best-effort ledger cleanup;
        # attempt cleanup even if that save fails (original error propagates).
        released = 0
        refusal = None
        try:
            save_state(sdir, session)
        finally:
            released, refusal = _best_effort_ledger_cleanup(
                ledger, sid, "formal_demand_parked")
        session["ledger_cleanup_ok"] = refusal is None
        if refusal is not None:
            session["ledger_refusal"] = refusal.refusal()
        else:
            session.pop("ledger_refusal", None)
        try:
            save_state(sdir, session)
        except OSError:
            # The stopped/parked runtime state is already durable.
            pass
        out = dict(stop_res)
        out["released_slots"] = released
        out["ledger_cleanup_ok"] = refusal is None
        if refusal is not None:
            out["ledger_refusal"] = refusal.refusal()
        return out


def _stop_and_record(cfg: Config, ledger: SlotLedger, session: dict, sdir: Path,
                     reason: str, desired_state: str,
                     *, release_slots: bool = False) -> dict:
    """Stop own processes and record truthfully under the session lock."""
    with session_lock(sdir):
        _fresh_state(sdir, session)
        rt = session.get("runtime") or {}
        stop_res = stop_runtime(cfg, rt, reason, session_dir=sdir,
                                session_id=session["session_id"],
                                display=rt.get("display"))
        new_rt = apply_stop_result(rt, stop_res, reason, desired_state)
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        session["runtime"] = new_rt
        _bump_lifecycle(session)
        save_state(sdir, session)
        if release_slots:
            released, refusal = _best_effort_ledger_cleanup(
                ledger, session["session_id"], reason)
            session["ledger_cleanup_ok"] = refusal is None
            if refusal is not None:
                session["ledger_refusal"] = refusal.refusal()
            else:
                session.pop("ledger_refusal", None)
            try:
                save_state(sdir, session)
            except OSError:
                pass
            out = dict(stop_res)
            out["released_slots"] = released
            out["ledger_cleanup_ok"] = refusal is None
            if refusal is not None:
                out["ledger_refusal"] = refusal.refusal()
            return out
        return stop_res


def _ensure_formal_clear(ctx: CommandContext, session: dict, sdir: Path) -> dict:
    formal = check_formal_demand(ctx.cfg)
    if formal.get("formal_demand"):
        park_session(ctx.cfg, ctx.ledger, session, sdir, formal)
        ctx.session = session
        raise _formal_error(formal)
    return formal


def _open_log_fd(sdir: Path, name: str) -> int | None:
    """Open a session log without following symlinks/hardlinks in any component."""
    def _real_dir(p: Path) -> bool:
        try:
            st = os.lstat(p)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    if not _real_dir(sdir):
        return None
    logs = sdir / "logs"
    if not _real_dir(logs):
        return None
    path = logs / f"{name}.log"
    try:
        lst = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        fst = os.fstat(fd)
    except OSError:
        return None
    if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1 or \
            (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    return fd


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
        fd = _open_log_fd(sdir, name)
        if fd is not None:
            try:
                h = hashlib.sha256()
                tail_buf = bytearray()
                total = 0
                while True:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    total += len(chunk)
                    h.update(chunk)
                    if tail_max > 0:
                        tail_buf.extend(chunk)
                        if len(tail_buf) > tail_max:
                            del tail_buf[:len(tail_buf) - tail_max]
                tail_data = bytes(tail_buf[-tail_max:]) if tail_max and total else b""
                entry["bytes"] = total
                entry["sha256"] = h.hexdigest()
                entry["tail_sha256"] = sha256_bytes(tail_data)
                entry["tail"] = tail_data.decode("utf-8", errors="replace")
                entry["truncated"] = total > len(tail_data)
            finally:
                try:
                    os.close(fd)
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
    # Validation complete: now create the private session root (no symlink
    # ancestors/components followed at any step).
    try:
        write_private_dir(cfg.state_root)
        write_private_dir(cfg.sessions_dir)
        sid = "dp_" + secrets.token_hex(8)
        sdir = _session_dir(cfg, sid)
        while os.path.lexists(sdir):
            sid = "dp_" + secrets.token_hex(8)
            sdir = _session_dir(cfg, sid)
        write_private_dir(sdir)
        from .runtime import create_session_layout
        create_session_layout(sdir)
    except PreviewError:
        raise
    except OSError as exc:
        raise PreviewError(
            "session_layout_invalid",
            f"session layout path is not a real directory chain: {exc}",
            status="failed", blocked_by="source_boundary") from exc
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
        "lifecycle_revision": 1,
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
            _bump_lifecycle(session)
            save_state(sdir, session)
            ctx.session = session
            exc.extra.setdefault("compile_ok", exc.code != "import_failed")
            exc.extra.setdefault("generation", 0)
            if exc.status == "refused":
                exc.status = "failed"
            raise
        manifest_digest = save_manifest_entries(sdir, manifest.entries)
        session["generation"] = 1
        session["source"] = manifest.source_identity()
        session["manifest_sha256"] = manifest_digest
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
        except BaseException as exc:
            session["runtime"] = _failed_runtime_from_exc(exc, mode)
            _persist_failed_state_checked(sdir, session, ctx, exc, mode=mode)
            raise
        registration_deadline = runtime.pop("_registration_deadline", None)
        registration_fd = runtime.pop("_registration_fd", None)
        watcher_present = any(
            isinstance(p, dict) and p.get("role") == "watcher"
            for p in (runtime.get("processes") or []))
        if watcher_present and registration_deadline is None:
            registration_deadline = time.monotonic() + float(cfg.start_wait_sec)
        session["runtime"] = runtime
        _bump_lifecycle(session)
        try:
            save_state(sdir, session)
        except BaseException as save_exc:
            _close_registration_fd(registration_fd)
            registration_fd = None
            display = _runtime_display(runtime)
            try:
                stop_res = stop_runtime(cfg, runtime, "state_save_failed",
                                        session_dir=sdir, session_id=sid,
                                        display=runtime.get("display"))
            except BaseException:
                records = [dict(p) for p in (runtime.get("processes") or [])
                           if isinstance(p, dict)]
                stop_res = {"stopped": False,
                            "residual_processes": records,
                            "residual_records": records}
            if stop_res.get("display") is None and display:
                stop_res["display"] = display
            new_rt = apply_stop_result(runtime, stop_res, "state_save_failed",
                                       "failed")
            new_rt["mode"] = runtime.get("mode") or mode
            if display and not new_rt.get("display"):
                new_rt["display"] = display
            session["runtime"] = new_rt
            _bump_lifecycle(session)
            persisted, second_save_error = _save_state_checked(sdir, session)
            ctx.session = session
            procs, records = _runtime_residual_lists(new_rt)
            ep = stop_res.get("residual_processes") or []
            er = stop_res.get("residual_records") or []
            if ep or er:
                procs, records = _merge_residual_lists(procs, records, ep, er)
            save_error = second_save_error or \
                f"{type(save_exc).__name__}: {save_exc}"
            extra = {
                "residual_processes": procs,
                "residual_records": records,
                "residuals_persisted": bool(persisted),
                "state_persisted": bool(persisted),
                "save_error": save_error[:256],
                "cleanup_confirmed": bool(stop_res.get("stopped") and not procs),
            }
            if procs or records:
                extra["cleanup_confirmed"] = False
            if display:
                extra["display"] = display
            if not stop_res.get("stopped") or not persisted:
                raise PreviewError(
                    "state_save_failed",
                    "runtime started but state save failed; cleanup/state requires reconciliation",
                    status="failed",
                    blocked_by="owner_lost_requires_reconciliation",
                    needs_reconciliation=True, extra=extra) from save_exc
            raise PreviewError(
                "state_save_failed",
                "runtime started but state save failed; spawned runtime cleaned up",
                status="failed", blocked_by="runtime_absent",
                extra=extra) from save_exc
        if watcher_present:
            try:
                _confirm_watcher_registered(
                    cfg, runtime, sdir, sid, registration_deadline,
                    registration_fd)
            except BaseException as reg_exc:
                session["runtime"] = _cleanup_failed_registration(
                    cfg, runtime, sdir, sid, mode, reg_exc)
                _persist_failed_state_checked(sdir, session, ctx, reg_exc,
                                              mode=mode)
                raise
            finally:
                _close_registration_fd(registration_fd)
                registration_fd = None
        else:
            _close_registration_fd(registration_fd)
            registration_fd = None
        try:
            _verify_success_boundary(
                cfg, runtime, sdir, sid, mode, registration_deadline,
                require_watcher=watcher_present)
            env = base_envelope(cfg, "start", ctx.operation_id, session=session)
            env["result"] = {
                "session_path": str(sdir),
                "worktree": str(worktree),
                "cache": cache,
                "runtime_started": True,
            }
            if cache.get("identity_mismatch"):
                env["warnings"] = ["cache_identity_mismatch"]
            _verify_success_boundary(
                cfg, runtime, sdir, sid, mode, registration_deadline,
                require_watcher=watcher_present)
        except BaseException as boundary_exc:
            session["runtime"] = _cleanup_failed_registration(
                cfg, runtime, sdir, sid, mode, boundary_exc)
            _persist_failed_state_checked(sdir, session, ctx, boundary_exc,
                                          mode=mode)
            raise
        ctx.session = session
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
            with session_lock(sdir):
                _fresh_state(sdir, session)
                ctx.session = session
                lease_gen = int(session.get("generation") or 0)
            lease = _acquire_slot(ctx, session, sdir, "check_web",
                                  getattr(args, "timeout", None),
                                  generation=lease_gen)
            released = False
            try:
                with session_lock(sdir):
                    _fresh_state(sdir, session)
                    ctx.session = session
                    formal = check_formal_demand(cfg)
                    if formal.get("formal_demand"):
                        ctx.ledger.release_checked(lease, "formal_demand_parked")
                        released = True
                        lease = None
                        park_session(cfg, ctx.ledger, session, sdir, formal)
                        ctx.session = session
                        raise _formal_error(formal)
                    if int(session.get("generation") or 0) != lease.get("generation"):
                        ctx.ledger.release_checked(
                            lease, "stale_generation/not rendered")
                        released = True
                        lease = None
                        raise PreviewError(
                            "stale_generation",
                            "session generation changed before Web export",
                            blocked_by="stale_generation", status="refused",
                            error="preview source is stale")
                    if not ctx.ledger.lease_owned(lease):
                        ctx.ledger.release_checked(lease, "failed/not rendered")
                        released = True
                        lease = None
                        raise PreviewError(
                            "slot_lost", "preview slot lease is no longer owned",
                            blocked_by="preview_render_slot", status="refused",
                            error="preview slot lease lost")
                    hb = HeartbeatThread(ctx.ledger, lease).start()
                    hb_stopped = False

                    def stop_hb():
                        nonlocal hb_stopped
                        if not hb_stopped:
                            hb_stopped = True
                            hb.stop()

                    def remove_web_evidence():
                        _unseal_and_remove(sdir / "evidence" / "web")

                    try:
                        lease_check = lambda: (not hb.lost.is_set() and
                                               ctx.ledger.lease_owned(lease))
                        if not lease_check():
                            raise PreviewError(
                                "slot_lost",
                                "preview slot lease is no longer owned",
                                blocked_by="preview_render_slot",
                                status="refused",
                                error="preview slot lease lost")
                        try:
                            web_res = run_web_export(
                                cfg, sdir, proj, stage / "home",
                                cancel=ctx.cancel,
                                formal_check=lambda: check_formal_demand(cfg),
                                lease_check=lease_check)
                        except RequestCancelled:
                            stop_hb()
                            remove_web_evidence()
                            ctx.ledger.release_checked(
                                lease, "cancelled/not rendered")
                            released = True
                            raise PreviewError(
                                "cancelled",
                                "cancelled/not rendered; Web check stopped",
                                blocked_by="cancelled", status="refused",
                                error="preview request cancelled", exit_code=130)
                        except FormalPark as exc:
                            stop_hb()
                            remove_web_evidence()
                            ctx.ledger.release_checked(
                                lease, "formal_demand_parked")
                            released = True
                            ctx.session = session
                            park_session(cfg, ctx.ledger, session, sdir,
                                         exc.formal)
                            ctx.session = session
                            raise _formal_error(exc.formal, exc.waited_sec,
                                                exc.wait_timeout_sec)
                        except PreviewError as exc:
                            stop_hb()
                            remove_web_evidence()
                            ctx.ledger.release_checked(
                                lease, "cancelled/not rendered"
                                if exc.code == "cancelled"
                                else "failed/not rendered")
                            released = True
                            raise
                        stop_hb()
                        # Recheck cancellation after heartbeat shutdown and
                        # before atomic completion.
                        if ctx.cancel is not None and ctx.cancel.is_set():
                            remove_web_evidence()
                            ctx.ledger.release_checked(
                                lease, "cancelled/not rendered")
                            released = True
                            raise PreviewError(
                                "cancelled",
                                "cancelled/not rendered; Web check cancelled before completion",
                                blocked_by="cancelled", status="refused",
                                error="preview request cancelled", exit_code=130)
                        if hb.lost.is_set():
                            remove_web_evidence()
                            ctx.ledger.release_checked(
                                lease, "failed/not rendered")
                            released = True
                            raise PreviewError(
                                "slot_lost",
                                "preview slot lease heartbeat was lost",
                                blocked_by="preview_render_slot",
                                status="refused",
                                error="preview slot lease lost")
                        lease["_cancel_check"] = (
                            ctx.cancel.is_set if ctx.cancel is not None else None)
                        completed_ok = ctx.ledger.release(lease, "completed")
                        released = True
                        outcome = lease.get("_settlement") or {}
                        if isinstance(outcome, dict) and outcome.get("cancelled"):
                            remove_web_evidence()
                            raise PreviewError(
                                "cancelled",
                                "cancelled/not rendered; Web check cancelled during final settlement",
                                blocked_by="cancelled", status="refused",
                                error="preview request cancelled", exit_code=130)
                        if not (completed_ok and
                                (not isinstance(outcome, dict) or
                                 outcome.get("completed", True))):
                            remove_web_evidence()
                            raise PreviewError(
                                "slot_lost",
                                "preview slot lease expired or was lost before Web result commit",
                                blocked_by="preview_render_slot",
                                status="refused",
                                error="preview slot lease lost")
                    finally:
                        stop_hb()
                        if not released and lease is not None:
                            ctx.ledger.release_checked(
                                lease, "failed/not rendered")
                            released = True
            finally:
                if not released and lease is not None:
                    ctx.ledger.release_checked(lease, "failed/not rendered")
                    released = True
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
class _ReloadFormal(Exception):
    def __init__(self, formal: dict):
        super().__init__("formal demand")
        self.formal = formal


_SNAPSHOT_MISSING = object()


def _file_snapshot(path: Path):
    """Snapshot a private regular file; only ENOENT is legitimate absence."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return _SNAPSHOT_MISSING
    except OSError as exc:
        raise PreviewError(
            "snapshot_read_failed",
            f"cannot stat {path.name} before reload: {exc.strerror or exc}",
            status="failed", blocked_by="reload_failed") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PreviewError(
            "snapshot_read_failed",
            f"cannot snapshot {path.name}: not a private regular file",
            status="failed", blocked_by="reload_failed")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise PreviewError(
            "snapshot_read_failed",
            f"cannot read {path.name} before reload: {exc.strerror or exc}",
            status="failed", blocked_by="reload_failed") from exc
    return (data, stat.S_IMODE(st.st_mode))


def _validate_snapshot(snap, label: str):
    if snap is _SNAPSHOT_MISSING:
        return snap
    if isinstance(snap, tuple) and len(snap) == 2 and \
            isinstance(snap[0], bytes) and isinstance(snap[1], int):
        return snap
    raise PreviewError(
        "snapshot_read_failed",
        f"invalid snapshot for {label}; refusing reload before mutation",
        status="failed", blocked_by="reload_failed")


def _restore_file_snapshot(path: Path, snap, errors: list, label: str) -> None:
    try:
        if snap is _SNAPSHOT_MISSING:
            if os.path.lexists(path):
                if os.path.islink(path) or not os.path.isdir(path):
                    os.unlink(path)
        elif isinstance(snap, tuple) and len(snap) == 2 and \
                isinstance(snap[0], bytes):
            data, mode = snap
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_private_file(path, data, mode)
        else:
            raise OSError("no valid snapshot available (read error preserved)")
    except OSError as exc:
        errors.append(f"{label}: {exc}")


def _perform_reload_commit(ctx: CommandContext, session: dict, sdir: Path,
                           manifest: Manifest, mode: str, *, old_gen: int,
                           target_gen: int, bump_generation: bool,
                           reuse_requested: bool, old_entries: list[dict],
                           candidate_root: Path,
                           pristine_project: bytes | None,
                           cache_new_dir: Path, cache_report: dict,
                           stage: Path) -> dict:
    """Apply/stop/swap/start/commit inside the session lock with full rollback."""
    cfg = ctx.cfg
    sid = session["session_id"]
    old_state = json.loads(json.dumps(session))
    old_runtime = copy.deepcopy(session.get("runtime") or {})
    manifest_path = sdir / "manifest.json"
    source_dir = sdir / "source"
    probe_path = source_dir / PROBE_FILENAME
    project_path = source_dir / "project.godot"
    try:
        old_manifest = _validate_snapshot(
            _file_snapshot(manifest_path), "manifest.json")
        probe_snap = _validate_snapshot(
            _file_snapshot(probe_path), "probe")
        project_snap = _validate_snapshot(
            _file_snapshot(project_path), "project.godot")
    except PreviewError:
        raise
    except OSError as exc:
        raise PreviewError(
            "snapshot_read_failed",
            f"cannot snapshot committed reload inputs: {exc.strerror or exc}",
            status="failed", blocked_by="reload_failed") from exc
    backups: list = []
    applied = False
    probe_installed = False
    mutated = False
    old_stop_attempted = False
    old_stopped = False
    old_stop_res = None
    old_godot_moved = None
    old_godot_path = stage / "rollback_godot"
    new_godot_installed = False
    old_cache_moved = None
    old_cache_path = stage / "rollback_cache"
    new_cache_installed = False
    new_runtime = None
    new_registration_fd = None
    launch_residual_records: list = []
    launch_residual_procs: list = []
    partial_apply = False
    manifest_written_holder = {"v": False}
    old_shutdown_interrupt = {"msg": None}
    rollback_persist = {"persisted": None, "save_error": None}
    launch_cleanup_display = {"v": None}

    def _rollback_persist_fields() -> dict:
        out: dict = {}
        if rollback_persist.get("persisted") is not None:
            out["residuals_persisted"] = bool(rollback_persist["persisted"])
            out["state_persisted"] = bool(rollback_persist["persisted"])
        if rollback_persist.get("save_error"):
            out["save_error"] = rollback_persist["save_error"]
        if rollback_persist.get("persisted") is False:
            out.update(_persisted_state_facts(sdir))
        return out

    def rollback(reason_code: str, *, formal: dict | None = None
                 ) -> tuple[list[str], bool]:
        nonlocal old_stop_attempted, old_stopped, old_stop_res
        errors: list[str] = []
        if old_shutdown_interrupt.get("msg"):
            errors.append(old_shutdown_interrupt["msg"])
        residual_records: list = launch_residual_records
        residual_procs: list = launch_residual_procs
        if new_runtime is not None:
            try:
                sr = stop_runtime(cfg, new_runtime, reason_code,
                                  session_dir=sdir, session_id=sid,
                                  display=new_runtime.get("display"))
            except BaseException as stop_exc:
                records = [dict(p) for p in (new_runtime.get("processes") or [])
                           if isinstance(p, dict)]
                sr = {"stopped": False,
                      "residual_processes": records,
                      "residual_records": records,
                      "display": _runtime_display(new_runtime)}
                errors.append(
                    f"candidate shutdown interrupted: {type(stop_exc).__name__}")
            if not sr.get("stopped"):
                residual_records.extend(sr.get("residual_records") or [])
                residual_procs.extend(sr.get("residual_processes") or [])
        # Restore source/.godot only when we actually moved/replaced it.
        source_godot = source_dir / ".godot"
        try:
            if new_godot_installed and os.path.lexists(source_godot):
                _unseal_and_remove(source_godot)
            if old_godot_moved is not None and os.path.lexists(old_godot_moved):
                if os.path.lexists(source_godot):
                    _unseal_and_remove(source_godot)
                shutil.move(str(old_godot_moved), str(source_godot))
        except Exception as exc:
            errors.append(f"godot rollback: {exc}")
        # Restore cache only when we moved/replaced it.
        cache_dir = sdir / "cache"
        try:
            if new_cache_installed and os.path.lexists(cache_dir):
                _unseal_and_remove(cache_dir)
            if old_cache_moved is not None and os.path.lexists(old_cache_moved):
                if os.path.lexists(cache_dir):
                    _unseal_and_remove(cache_dir)
                shutil.move(str(old_cache_moved), str(cache_dir))
        except Exception as exc:
            errors.append(f"cache rollback: {exc}")
        if partial_apply or backups:
            # apply_sync already attempted an internal rollback; retry from the
            # retained snapshots and propagate any restoration failure.
            errors.extend(restore_snapshot(backups))
        if applied or probe_installed:
            _restore_file_snapshot(probe_path, probe_snap, errors, "probe rollback")
            _restore_file_snapshot(project_path, project_snap, errors,
                                   "project.godot rollback")
        if mutated:
            _restore_file_snapshot(manifest_path, old_manifest, errors,
                                   "manifest rollback")
        if not mutated:
            return errors, False
        # Restore the complete old session record, then set truthful runtime.
        session.clear()
        session.update(json.loads(json.dumps(old_state)))
        old_rt_state = (old_state.get("runtime") or {}).get("state")
        if residual_records or residual_procs:
            merged = apply_stop_result(
                {"state": "failed", "processes": []},
                {"stopped": False,
                 "residual_processes": residual_procs,
                 "residual_records": residual_records},
                reason_code, "failed")
            merged["mode"] = old_runtime.get("mode") or session.get("runtime_mode") or mode
            display = (_runtime_display(new_runtime) or
                       launch_cleanup_display.get("v") or
                       _runtime_display(merged) or
                       _runtime_display(old_runtime))
            if display:
                merged["display"] = display
            session["runtime"] = merged
        elif old_stop_attempted and not old_stopped:
            merged = apply_stop_result(old_runtime, old_stop_res or {},
                                       reason_code, "failed")
            merged["mode"] = old_runtime.get("mode") or session.get("runtime_mode") or mode
            if _runtime_display(old_runtime) and not merged.get("display"):
                merged["display"] = _runtime_display(old_runtime)
            session["runtime"] = merged
        elif formal is not None:
            park_reason = formal.get("blocked_by") or "formal_demand"
            if old_rt_state in ("running", "parked"):
                if old_rt_state == "running" and not old_stopped:
                    try:
                        sr = stop_runtime(cfg, old_runtime,
                                          "formal_demand_parked",
                                          session_dir=sdir, session_id=sid,
                                          display=old_runtime.get("display"))
                    except BaseException as stop_exc:
                        records = [dict(p) for p in (old_runtime.get("processes") or [])
                                   if isinstance(p, dict)]
                        sr = {"stopped": False,
                              "residual_processes": records,
                              "residual_records": records,
                              "display": _runtime_display(old_runtime)}
                        errors.append(
                            f"old runtime shutdown interrupted: {type(stop_exc).__name__}")
                    old_stop_attempted = True
                    old_stop_res = sr
                    old_stopped = bool(sr.get("stopped"))
                    if not old_stopped:
                        residual_records.extend(sr.get("residual_records") or [])
                        residual_procs.extend(sr.get("residual_processes") or [])
                    nrt = apply_stop_result(old_runtime, sr, park_reason, "parked")
                    if not sr.get("stopped"):
                        nrt["parked_reason"] = park_reason
                else:
                    nrt = dict(old_state.get("runtime") or {})
                    nrt.update({"state": "parked", "pid": None, "pgid": None,
                                "processes": [], "residual_processes": [],
                                "residual_records": [], "residual_unconfirmed": False,
                                "last_stop_ok": True, "parked_reason": park_reason,
                                "parked_utc": utc_iso(None),
                                "parked_owner_kind": formal.get("owner_kind"),
                                "parked_owner_id": formal.get("owner_id")})
                nrt["mode"] = old_runtime.get("mode") or session.get("runtime_mode") or mode
                session["runtime"] = nrt
            else:
                # stopped/failed stays stopped/failed; never resurrect.
                session["runtime"] = old_state.get("runtime") or {}
        elif old_stopped:
            if old_rt_state in ("stopped", "failed") and \
                    not (old_state.get("runtime") or {}).get("processes"):
                session["runtime"] = old_state.get("runtime") or {}
            else:
                session["runtime"] = {
                    "state": "failed",
                    "mode": old_runtime.get("mode") or session.get("runtime_mode") or mode,
                    "processes": [], "reason": reason_code,
                    "stopped_utc": utc_iso(None),
                }
        else:
            session["runtime"] = old_state.get("runtime") or {}
        material_ok = False
        if errors:
            mat_errs, material_ok = _persist_rollback_material(
                stage, backups, old_manifest)
            errors.extend(mat_errs)
            old_rt = old_state.get("runtime") or {}
            old_residual = bool(
                old_rt.get("residual_unconfirmed") or
                old_rt.get("residual_processes") or
                old_rt.get("residual_records"))
            # A live old runtime that was never stopped still has actual
            # recorded processes to stop; a confirmed old stop means its old
            # process list is gone and must not invent residual state.
            old_unstopped = (not old_stop_attempted) and bool(
                old_rt.get("processes") or old_rt.get("pid"))
            unconfirmed_stop = bool(old_stop_attempted and not old_stopped)
            has_process_residual = bool(
                residual_records or residual_procs or old_residual or
                old_unstopped or unconfirmed_stop)
            rt = dict(session.get("runtime") or {})
            rt.update({"state": "failed", "rollback_failed": True,
                       "rollback_errors": errors[:8],
                       "failed_reason": "reload_rollback_failed"})
            if has_process_residual:
                rt["residual_unconfirmed"] = True
            else:
                # Source-only rollback reconciliation is tracked by the
                # top-level marker, never as an unresolvable process residual.
                rt.update({"residual_unconfirmed": False,
                           "residual_processes": [],
                           "residual_records": [],
                           "residual_groups": []})
            display = (_runtime_display(rt) or _runtime_display(new_runtime) or
                       launch_cleanup_display.get("v") or
                       _runtime_display(old_runtime) or
                       _runtime_display(old_state.get("runtime")))
            if display and not rt.get("display"):
                rt["display"] = display
            session["runtime"] = rt
            manifest_digest = old_state.get("manifest_sha256") or \
                (old_state.get("source") or {}).get("sync_manifest_sha256")
            session["rollback_reconciliation"] = {
                "reason": reason_code,
                "generation": old_gen,
                "rollback_errors": errors[:8],
                "rollback_material": str(stage),
                "rollback_material_preserved": material_ok,
                "source_dir": str(source_dir),
                "manifest_sha256": manifest_digest,
                "created_utc": utc_iso(None),
            }
        if (mutated or formal is not None or errors) and not (
                not old_stop_attempted and new_runtime is None and
                manifest_written_holder["v"] is False and formal is None and
                not residual_records and not residual_procs and not errors):
            _bump_lifecycle(session)
            try:
                save_state(sdir, session)
                rollback_persist["persisted"] = True
                rollback_persist["save_error"] = None
            except BaseException as exc:
                rollback_persist["persisted"] = False
                rollback_persist["save_error"] = \
                    f"{type(exc).__name__}: {exc}"[:256]
                errors.append(f"state rollback: {exc}")
        ctx.session = session
        return errors, material_ok

    try:
        try:
            # The single candidate tree has the preview probe installed (which
            # rewrites project.godot). Restore its pristine manifest bytes only
            # for apply_sync so the committed source gets exact manifest content
            # before install_probe(source_dir) injects the probe there; cache_new
            # and candidate_root/.godot are already built from the probed tree.
            if pristine_project is not None:
                pg = candidate_root / "project.godot"
                try:
                    current = (pg.read_bytes() if pg.is_file() and
                               not pg.is_symlink() else None)
                except OSError:
                    current = None
                if current != pristine_project:
                    write_private_file(pg, pristine_project)
            diff = apply_sync(source_dir, old_entries, manifest.entries,
                              candidate_root, backups_out=backups)
        except BaseException as apply_exc:
            if getattr(apply_exc, "partial_apply", False) or backups:
                partial_apply = True
                mutated = True
            raise
        applied = True
        mutated = True
        install_probe(source_dir)
        probe_installed = True
        # Formal yield check before touching the old runtime.
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            raise _ReloadFormal(formal)
        old_stop_attempted = True
        try:
            stop_res = stop_runtime(cfg, old_runtime, "reload",
                                    session_dir=sdir, session_id=sid,
                                    display=old_runtime.get("display"))
        except BaseException as stop_exc:
            records = [dict(p) for p in (old_runtime.get("processes") or [])
                       if isinstance(p, dict)]
            old_stop_res = {
                "stopped": False,
                "residual_processes": records,
                "residual_records": records,
                "display": _runtime_display(old_runtime),
            }
            old_stopped = False
            old_shutdown_interrupt["msg"] = (
                f"old runtime shutdown interrupted: {type(stop_exc).__name__}")
            raise
        old_stop_res = stop_res
        if not stop_res.get("stopped"):
            raise PreviewError(
                "residual_processes",
                "old runtime could not be confirmed exited before reload",
                status="failed", blocked_by="owner_lost_requires_reconciliation",
                needs_reconciliation=True,
                extra={"generation": old_gen,
                       "previous_generation_preserved": True,
                       "residual_processes": stop_res.get("residual_processes"),
                       "residual_records": stop_res.get("residual_records")})
        old_stopped = True
        source_godot = source_dir / ".godot"
        if os.path.lexists(source_godot):
            shutil.move(str(source_godot), str(old_godot_path))
            old_godot_moved = old_godot_path
        candidate_godot = candidate_root / ".godot"
        if candidate_godot.is_dir() and not candidate_godot.is_symlink():
            shutil.move(str(candidate_godot), str(source_godot))
        else:
            write_private_dir(source_godot)
        new_godot_installed = True
        cache_dir = sdir / "cache"
        if os.path.lexists(cache_dir):
            shutil.move(str(cache_dir), str(old_cache_path))
            old_cache_moved = old_cache_path
        shutil.move(str(cache_new_dir), str(cache_dir))
        new_cache_installed = True
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            raise _ReloadFormal(formal)
        try:
            new_runtime = _launch_runtime(cfg, sdir, sid, target_gen, mode)
            new_registration_deadline = new_runtime.pop(
                "_registration_deadline", None)
            new_registration_fd = new_runtime.pop("_registration_fd", None)
            new_watcher_present = any(
                isinstance(p, dict) and p.get("role") == "watcher"
                for p in (new_runtime.get("processes") or []))
            if new_watcher_present and new_registration_deadline is None:
                new_registration_deadline = \
                    time.monotonic() + float(cfg.start_wait_sec)
        except BaseException as launch_exc:
            extra = getattr(launch_exc, "extra", {}) or {}
            launch_residual_records.extend(extra.get("residual_records") or [])
            launch_residual_procs.extend(extra.get("residual_processes") or [])
            if extra.get("display"):
                launch_cleanup_display["v"] = extra.get("display")
            raise
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            raise _ReloadFormal(formal)
        manifest_digest = save_manifest_entries(sdir, manifest.entries)
        manifest_written_holder["v"] = True
        session["generation"] = target_gen
        session["source"] = manifest.source_identity()
        session["manifest_sha256"] = manifest_digest
        session["cache"] = cache_report
        session["runtime"] = new_runtime
        session.pop("rollback_reconciliation", None)
        _bump_lifecycle(session)
        save_state(sdir, session)
        if new_watcher_present:
            _confirm_watcher_registered(
                cfg, new_runtime, sdir, sid, new_registration_deadline,
                new_registration_fd)
        _verify_success_boundary(
            cfg, new_runtime, sdir, sid, mode, new_registration_deadline,
            require_watcher=new_watcher_present)
        env = base_envelope(cfg, "reload", ctx.operation_id, session=session)
        env["result"] = {
            "changed": bool(bump_generation), "restarted": True,
            "updated": diff["updated"][:64],
            "deleted": diff["deleted"][:64],
            "updated_count": len(diff["updated"]),
            "deleted_count": len(diff["deleted"]),
            "cache": cache_report,
            "previous_generation": old_gen,
        }
        _verify_success_boundary(
            cfg, new_runtime, sdir, sid, mode, new_registration_deadline,
            require_watcher=new_watcher_present)
        ctx.session = session
        return env
    except _ReloadFormal as formal_exc:
        errors, material_ok = rollback("formal_demand",
                                       formal=formal_exc.formal)
        sess_procs, sess_records = _runtime_residual_lists(
            session.get("runtime"))
        res_procs, res_records = _merge_residual_lists(
            launch_residual_procs, launch_residual_records,
            sess_procs, sess_records)
        has_residual = bool(res_procs or res_records)
        if errors:
            material_text = ("rollback material preserved" if material_ok
                             else "rollback material not preserved")
            extra = {"generation": old_gen,
                     "previous_generation_preserved": False,
                     "rollback_errors": errors[:8],
                     "rollback_material_preserved": material_ok}
            extra.update(_rollback_persist_fields())
            if has_residual:
                extra.update({
                    "residual_processes": res_procs,
                    "residual_records": res_records,
                    "cleanup_confirmed": False,
                })
            err = PreviewError(
                "reload_rollback_failed",
                "reload formal rollback had errors; " + material_text,
                status="failed", blocked_by="owner_lost_requires_reconciliation",
                needs_reconciliation=True, extra=extra)
            setattr(err, "_keep_stage", True)
            raise err from formal_exc
        err = _formal_error(formal_exc.formal)
        err.extra.setdefault("generation", old_gen)
        if has_residual:
            err.extra["residual_processes"] = res_procs
            err.extra["residual_records"] = res_records
            err.extra["cleanup_confirmed"] = False
            err.extra.update(_rollback_persist_fields())
            err.extra["previous_generation_preserved"] = False
            err.needs_reconciliation = True
        else:
            err.extra.setdefault("previous_generation_preserved", True)
        raise err from formal_exc
    except BaseException as exc:
        reason_code = getattr(exc, "code", "reload_failed")
        errors, material_ok = rollback(reason_code)
        sess_procs, sess_records = _runtime_residual_lists(
            session.get("runtime"))
        res_procs, res_records = _merge_residual_lists(
            launch_residual_procs, launch_residual_records,
            sess_procs, sess_records)
        has_residual = bool(res_procs or res_records)
        if errors:
            if isinstance(exc, PreviewError):
                exc.extra.setdefault("apply_rollback_errors",
                                     exc.extra.pop("rollback_errors", []))
                exc.extra["rollback_errors"] = errors[:8]
                exc.extra["rollback_material_preserved"] = material_ok
                exc.extra["previous_generation_preserved"] = False
                if not material_ok:
                    old_detail = getattr(exc, "detail", None) or str(exc)
                    note = "rollback material not preserved"
                    if note not in old_detail:
                        new_detail = (f"{old_detail}; {note}" if old_detail
                                      else note)
                        exc.detail = new_detail
                        exc.error = new_detail
                        exc.args = (new_detail,)
                if has_residual:
                    exc.extra["residual_records"] = res_records
                    exc.extra["residual_processes"] = res_procs
                    exc.extra["cleanup_confirmed"] = False
                exc.extra.update(_rollback_persist_fields())
                exc.needs_reconciliation = True
                exc.blocked_by = "owner_lost_requires_reconciliation"
                setattr(exc, "_keep_stage", True)
                raise
            material_text = ("rollback material preserved" if material_ok
                             else "rollback material not preserved")
            extra = {"generation": old_gen,
                     "previous_generation_preserved": False,
                     "rollback_errors": errors[:8],
                     "rollback_material_preserved": material_ok,
                     "residual_processes": res_procs,
                     "residual_records": res_records}
            extra.update(_rollback_persist_fields())
            if has_residual:
                extra["cleanup_confirmed"] = False
            wrapped = PreviewError(
                "reload_rollback_failed",
                "reload rollback had errors; " + material_text,
                status="failed", blocked_by="owner_lost_requires_reconciliation",
                needs_reconciliation=True, extra=extra)
            setattr(wrapped, "_keep_stage", True)
            raise wrapped from exc
        if isinstance(exc, PreviewError):
            exc.extra.setdefault("generation", old_gen)
            if has_residual:
                exc.extra["residual_processes"] = res_procs
                exc.extra["residual_records"] = res_records
                exc.extra["cleanup_confirmed"] = False
                exc.extra.update(_rollback_persist_fields())
                exc.extra["previous_generation_preserved"] = False
                exc.needs_reconciliation = True
                raise
            if partial_apply:
                # Caller-level restore succeeded; propagate the original
                # apply_sync rollback errors while truthfully preserving old gen.
                exc.extra["apply_rollback_errors"] = exc.extra.pop(
                    "rollback_errors", [])
                exc.extra.pop("rollback_material_preserved", None)
                exc.extra.pop("partial_apply", None)
                exc.extra["previous_generation_preserved"] = True
                exc.needs_reconciliation = False
                raise
            exc.extra.setdefault("previous_generation_preserved", True)
            raise
        if has_residual:
            persisted = (rollback_persist.get("persisted") is not False)
            _attach_reconciliation_from_session(exc, session,
                                                persisted=persisted)
            extra = getattr(exc, "extra", None)
            if isinstance(extra, dict):
                extra["residual_processes"] = res_procs
                extra["residual_records"] = res_records
                extra["cleanup_confirmed"] = False
                extra.update(_rollback_persist_fields())
                extra["previous_generation_preserved"] = False
        raise
    finally:
        _close_registration_fd(new_registration_fd)


def cmd_reload(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    reuse = bool(getattr(args, "reuse_cache", False))
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        _ensure_formal_clear(ctx, session, sdir)
        _fresh_state(sdir, session)
        ctx.session = session
        _require_residual_clear(session, "reload restart")
        old_entries = _verify_committed_source(session, sdir, "reload")
        worktree = authorize_worktree(session["worktree"], cfg)
        if str(worktree) != session["worktree"]:
            raise PreviewError("source_boundary", "session source worktree path changed",
                               blocked_by="source_boundary")
        manifest = build_manifest(worktree, session["untracked_policy"], cfg)
        mode = (session.get("runtime") or {}).get("mode") or \
            session.get("runtime_mode") or "windowed"
        target_cache = cache_identity(cfg, manifest.project_config_sha256)
        session_key = (session.get("cache") or {}).get("cache_key")
        disk_ident = read_cache_identity(sdir)
        disk_key = disk_ident.get("cache_key") if isinstance(disk_ident, dict) else None
        known_keys = [k for k in (session_key, disk_key) if k is not None]
        mismatched_keys = [k for k in known_keys
                           if k != target_cache["cache_key"]]
        if reuse and mismatched_keys:
            prev_key = mismatched_keys[0]
            raise PreviewError(
                "cache_identity_mismatch",
                "explicit cache reuse refused: cache identity mismatch",
                blocked_by="cache_identity_mismatch", status="refused",
                error="cache identity mismatch",
                extra={"identity_mismatch": True,
                       "code": "cache_identity_mismatch",
                       "cache_key": target_cache["cache_key"],
                       "previous_cache_key": prev_key,
                       "engine_version": target_cache["engine_version"],
                       "engine_digest": target_cache["engine_digest"],
                       "project_config_sha256": target_cache["project_config_sha256"],
                       "cache_format": target_cache["cache_format"]})
        changed = check_manifest_change(session, manifest)
        rt = session.get("runtime") or {}
        # Both recorded and on-disk identity must agree, and the watcher must
        # still be live; an unchanged reload may not report cache reuse
        # without verifying them.
        cache_changed = (session_key != target_cache["cache_key"] or
                         disk_key != target_cache["cache_key"])
        watcher_live = watcher_alive(rt, cfg, sdir, session["session_id"])
        needs_restart = (rt.get("state") == "parked" or
                         not runtime_alive(rt, cfg, sdir, session["session_id"]) or
                         not watcher_live or cache_changed)
        if not changed and not needs_restart:
            cache_report = dict(session.get("cache") or {})
            cache_report.update({
                "reused": True, "fresh_import": False, "import_ran": False,
                "requested_reuse": reuse,
                "identity_mismatch": False, "code": None,
                "engine_version": target_cache["engine_version"],
                "engine_digest": target_cache["engine_digest"],
                "project_config_sha256": target_cache["project_config_sha256"],
                "cache_format": target_cache["cache_format"],
            })
            session["cache"] = cache_report
            if session.pop("rollback_reconciliation", None) is not None:
                _bump_lifecycle(session)
            save_state(sdir, session)
            ctx.session = session
            env = base_envelope(cfg, "reload", ctx.operation_id, session=session)
            env["result"] = {"changed": False, "restarted": False,
                             "generation": int(session.get("generation") or 0),
                             "cache": cache_report}
            return env
        old_gen = int(session.get("generation") or 0)
        old_source_sha = (session.get("source") or {}).get("sync_manifest_sha256")
        old_revision = int(session.get("lifecycle_revision") or 0)
        stage = sdir / "tmp" / ("reload-" + uuid.uuid4().hex[:10])
        write_private_dir(stage)
        write_private_dir(stage / "tmp")

    keep_stage = False
    try:
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            with session_lock(sdir):
                _fresh_state(sdir, session)
                ctx.session = session
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
            err = _formal_error(formal)
            err.extra.setdefault("generation", old_gen)
            err.extra.setdefault("previous_generation_preserved", True)
            raise err
        # One staged candidate tree: probe installed and (on cache reuse) the
        # old sealed session cache copied into its .godot before the single
        # authoritative gating import + explicit gating reparse.
        candidate_stage = stage / "run"
        write_private_dir(candidate_stage)
        candidate_root = stage_manifest(manifest, candidate_stage)
        pristine_project = None
        pg_path = candidate_root / "project.godot"
        if pg_path.is_file() and not pg_path.is_symlink():
            pristine_project = pg_path.read_bytes()
        install_probe(candidate_root)
        try:
            cache_report = prepare_candidate_cache(
                cfg, sdir, manifest, candidate_root, stage,
                stage / "cache_new", reuse_requested=reuse)
        except PreviewError as exc:
            exc.extra.setdefault("generation", old_gen)
            exc.extra.setdefault("previous_generation_preserved", True)
            raise
        # Watcher could park the old runtime during the slow staging above
        # because we released the session lock; check formal demand again.
        formal = check_formal_demand(cfg)
        if formal.get("formal_demand"):
            with session_lock(sdir):
                _fresh_state(sdir, session)
                ctx.session = session
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
            err = _formal_error(formal)
            err.extra.setdefault("generation", old_gen)
            err.extra.setdefault("previous_generation_preserved", True)
            raise err
        with session_lock(sdir):
            _fresh_state(sdir, session)
            ctx.session = session
            if int(session.get("generation") or 0) != old_gen or \
                    (session.get("source") or {}).get("sync_manifest_sha256") != old_source_sha:
                raise PreviewError(
                    "stale_generation",
                    "session changed during reload staging",
                    blocked_by="stale_generation", status="refused",
                    error="preview session changed during staging",
                    extra={"generation": old_gen,
                           "previous_generation_preserved": True})
            formal = check_formal_demand(cfg)
            if formal.get("formal_demand"):
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
                err = _formal_error(formal)
                err.extra.setdefault("generation", old_gen)
                err.extra.setdefault("previous_generation_preserved", True)
                raise err
            if int(session.get("lifecycle_revision") or 0) != old_revision:
                raise PreviewError(
                    "stale_generation",
                    "session runtime lifecycle changed during reload staging",
                    blocked_by="stale_generation", status="refused",
                    error="preview session changed during staging",
                    extra={"generation": old_gen,
                           "previous_generation_preserved": True})
            _require_residual_clear(session, "reload restart")
            env = _perform_reload_commit(
                ctx, session, sdir, manifest, mode, old_gen=old_gen,
                target_gen=old_gen + 1 if changed else old_gen,
                bump_generation=changed, reuse_requested=reuse,
                old_entries=old_entries, candidate_root=candidate_root,
                pristine_project=pristine_project,
                cache_new_dir=stage / "cache_new", cache_report=cache_report,
                stage=stage)
        return env
    except BaseException as exc:
        keep_stage = bool(getattr(exc, "_keep_stage", False))
        raise
    finally:
        if not keep_stage:
            _unseal_and_remove(stage)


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
                  timeout, *, generation: int | None = None) -> dict:
    cfg = ctx.cfg
    formal = check_formal_demand(cfg)
    if formal.get("formal_demand"):
        park_session(cfg, ctx.ledger, session, sdir, formal)
        ctx.session = session
        raise _formal_error(formal)
    try:
        lease = ctx.ledger.acquire(
            session_id=session["session_id"],
            generation=int(session["generation"] if generation is None else generation),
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
    sid = session["session_id"]
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        if not _manifest_matches_session(session, manifest):
            raise _bound_stale_error(
                "session generation/source changed after manifest validation",
                int(session.get("generation") or 0))
        _verify_committed_source(session, sdir, "runtime restoration")
        rt = session.get("runtime") or {}
        if runtime_alive(rt, cfg, sdir, sid):
            return copy.deepcopy(rt)
        _require_residual_clear(session, "restoring the preview runtime")
        if rt.get("state") == "parked":
            # Re-check exact cache identity and a REAL source/.godot directory
            # (never a symlink) before restoring a parked runtime.
            target = cache_identity(cfg, manifest.project_config_sha256)
            recorded_key = (session.get("cache") or {}).get("cache_key")
            disk_ident = read_cache_identity(sdir)
            disk_key = disk_ident.get("cache_key") if isinstance(disk_ident, dict) else None
            godot_dir = sdir / "source" / ".godot"
            godot_real = False
            try:
                from .envelope import validate_no_symlink_ancestors
                validate_no_symlink_ancestors(godot_dir, include_self=True)
                gst = os.lstat(godot_dir)
                godot_real = (stat.S_ISDIR(gst.st_mode) and
                              not stat.S_ISLNK(gst.st_mode))
            except OSError:
                godot_real = False
            if recorded_key != target["cache_key"] or \
                    disk_key != target["cache_key"] or not godot_real:
                session["cache"] = resolve_session_cache(
                    cfg, sdir, manifest, reuse_requested=False)
                try:
                    from .envelope import validate_no_symlink_ancestors
                    validate_no_symlink_ancestors(godot_dir, include_self=True)
                    gst = os.lstat(godot_dir)
                    godot_real = (stat.S_ISDIR(gst.st_mode) and
                                  not stat.S_ISLNK(gst.st_mode))
                except OSError:
                    godot_real = False
                if not godot_real:
                    raise PreviewError(
                        "cache_invalid",
                        "source/.godot is not a real directory after cache reconciliation",
                        status="failed", blocked_by="source_boundary")
            formal = check_formal_demand(cfg)
            if formal.get("formal_demand"):
                park_session(cfg, ctx.ledger, session, sdir, formal)
                ctx.session = session
                raise _formal_error(formal)
            mode = rt.get("mode") or session.get("runtime_mode") or "windowed"
            try:
                restored = _launch_runtime(cfg, sdir, sid,
                                           int(session["generation"]), mode)
                restored_registration_deadline = restored.pop(
                    "_registration_deadline", None)
                restored_registration_fd = restored.pop(
                    "_registration_fd", None)
                restored_watcher_present = any(
                    isinstance(p, dict) and p.get("role") == "watcher"
                    for p in (restored.get("processes") or []))
                if restored_watcher_present and \
                        restored_registration_deadline is None:
                    restored_registration_deadline = \
                        time.monotonic() + float(cfg.start_wait_sec)
            except BaseException as exc:
                session["runtime"] = _failed_runtime_from_exc(exc, mode)
                _persist_failed_state_checked(sdir, session, ctx, exc,
                                              mode=mode)
                raise
            session["runtime"] = restored
            _bump_lifecycle(session)
            try:
                save_state(sdir, session)
            except BaseException as save_exc:
                _close_registration_fd(restored_registration_fd)
                restored_registration_fd = None
                display = _runtime_display(restored)
                try:
                    stop_res = stop_runtime(
                        cfg, restored, "state_save_failed", session_dir=sdir,
                        session_id=sid, display=restored.get("display"))
                except BaseException:
                    records = [dict(p) for p in (restored.get("processes") or [])
                               if isinstance(p, dict)]
                    stop_res = {"stopped": False,
                                "residual_processes": records,
                                "residual_records": records}
                if stop_res.get("display") is None and display:
                    stop_res["display"] = display
                new_rt = apply_stop_result(restored, stop_res,
                                           "state_save_failed", "failed")
                new_rt["mode"] = restored.get("mode") or mode
                if display and not new_rt.get("display"):
                    new_rt["display"] = display
                session["runtime"] = new_rt
                _bump_lifecycle(session)
                persisted, second_save_error = _save_state_checked(sdir, session)
                ctx.session = session
                procs, records = _runtime_residual_lists(new_rt)
                ep = stop_res.get("residual_processes") or []
                er = stop_res.get("residual_records") or []
                if ep or er:
                    procs, records = _merge_residual_lists(
                        procs, records, ep, er)
                save_error = second_save_error or \
                    f"{type(save_exc).__name__}: {save_exc}"
                extra = {
                    "residual_processes": procs,
                    "residual_records": records,
                    "residuals_persisted": bool(persisted),
                    "state_persisted": bool(persisted),
                    "save_error": save_error[:256],
                    "cleanup_confirmed": bool(stop_res.get("stopped") and not procs),
                }
                if procs or records:
                    extra["cleanup_confirmed"] = False
                if display:
                    extra["display"] = display
                if not stop_res.get("stopped") or not persisted:
                    raise PreviewError(
                        "state_save_failed",
                        "parked runtime restored but state save failed; cleanup/state requires reconciliation",
                        status="failed",
                        blocked_by="owner_lost_requires_reconciliation",
                        needs_reconciliation=True, extra=extra) from save_exc
                raise PreviewError(
                    "state_save_failed",
                    "parked runtime restored but state save failed; runtime cleaned up",
                    status="failed", blocked_by="runtime_absent",
                    extra=extra) from save_exc
            try:
                if restored_watcher_present:
                    _confirm_watcher_registered(
                        cfg, restored, sdir, sid,
                        restored_registration_deadline,
                        restored_registration_fd)
                _verify_success_boundary(
                    cfg, restored, sdir, sid, mode,
                    restored_registration_deadline,
                    require_watcher=restored_watcher_present)
            except BaseException as reg_exc:
                session["runtime"] = _cleanup_failed_registration(
                    cfg, restored, sdir, sid, mode, reg_exc)
                _persist_failed_state_checked(sdir, session, ctx, reg_exc,
                                              mode=mode)
                raise
            finally:
                _close_registration_fd(restored_registration_fd)
                restored_registration_fd = None
            ctx.session = session
            return copy.deepcopy(restored)
        if rt.get("state") == "running":
            stop_res = stop_runtime(cfg, rt, "runtime_absent",
                                    session_dir=sdir, session_id=sid,
                                    display=rt.get("display"))
            new_rt = apply_stop_result(rt, stop_res, "runtime_absent", "stopped")
            new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
            session["runtime"] = new_rt
            _bump_lifecycle(session)
            save_state(sdir, session)
            ctx.session = session
            raise PreviewError("runtime_absent", "session runtime process is not running",
                               status="failed", blocked_by="runtime_absent",
                               extra={"residual_processes":
                                      stop_res.get("residual_processes") or []})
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
        raise PreviewError("capture_failed", "runtime captures is not a list",
                           status="failed", blocked_by="runtime_absent")
    by_path = {}
    for cap in replies:
        if not isinstance(cap, dict) or not isinstance(cap.get("path"), str):
            raise PreviewError("capture_failed", "runtime capture entry is malformed",
                               status="failed", blocked_by="runtime_absent")
        by_path[cap["path"]] = cap
    shots: list[dict] = []
    tmp_root = os.path.realpath(sdir / "tmp")
    evidence = sdir / "evidence"
    seq = int(session.get("evidence_seq") or 0)
    op_short = re.sub(r"[^0-9a-z]", "", operation_id.lower())[-8:] or uuid.uuid4().hex[:8]
    try:
        return _collect_captures_loop(session, sdir, expected_paths, generation,
                                      reply, operation_id, by_path, shots, tmp_root,
                                      evidence, seq, op_short)
    except BaseException:
        # Any failed capture removes evidence files already written by this
        # request (e.g. the first file when a later capture fails).
        _remove_shots(shots)
        raise


def _collect_captures_loop(session, sdir, expected_paths, generation, reply,
                           operation_id, by_path, shots, tmp_root, evidence,
                           seq, op_short):
    for tmp_path in expected_paths:
            cap = by_path.get(str(tmp_path))
            if cap is None:
                raise PreviewError("capture_failed", "runtime produced no capture for expected path",
                                   status="failed", blocked_by="runtime_absent")
            if "error" in cap and cap.get("error"):
                raise PreviewError("capture_failed", "runtime capture failed",
                                   status="failed", blocked_by="runtime_absent")
            try:
                st = os.lstat(tmp_path)
            except OSError:
                raise PreviewError("capture_failed", "runtime produced no fresh screenshot",
                                   status="failed", blocked_by="runtime_absent")
            if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or \
                    st.st_nlink != 1 or st.st_size > 64 * 1024 * 1024:
                raise PreviewError("capture_failed", "capture path is not a regular file",
                                   status="failed", blocked_by="runtime_absent")
            if os.path.commonpath([tmp_root, os.path.realpath(tmp_path)]) != tmp_root:
                raise PreviewError("capture_failed", "capture escaped session tmp",
                                   status="failed", blocked_by="runtime_absent")
            try:
                fd = os.open(str(tmp_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    with os.fdopen(fd, "rb") as fh:
                        data = fh.read()
                except BaseException:
                    raise
            except OSError:
                raise PreviewError("capture_failed", "capture unreadable",
                                   status="failed", blocked_by="runtime_absent")
            if not data:
                raise PreviewError("capture_failed", "empty screenshot capture",
                                   status="failed", blocked_by="runtime_absent")
            dims = parse_png_size_bytes(data)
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


def _runtime_effective_status(session: dict, expected: dict, cfg, sdir: Path,
                              sid: str) -> tuple[str, dict]:
    """Classify current runtime vs the admitted observation identity."""
    fresh_rt = session.get("runtime") or {}
    if fresh_rt.get("state") == "parked" and \
            fresh_rt.get("parked_reason") in ("formal_render_owner",
                                              "deployment_fence"):
        return "parked_formal", fresh_rt
    if int(session.get("generation") or 0) != expected.get("generation"):
        return "stale", fresh_rt
    if not _runtime_matches_identity(fresh_rt, expected):
        return "mismatch", fresh_rt
    if not runtime_alive(fresh_rt, cfg, sdir, sid):
        return "dead", fresh_rt
    return "ok", fresh_rt


def _stop_observation_runtime(ctx: CommandContext, session: dict, sdir: Path,
                              expected: dict, reason: str,
                              expected_revision: int | None = None):
    """Stop only the admitted runtime identity; never a replacement."""
    cfg = ctx.cfg
    sid = session["session_id"]
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        fresh_rt = session.get("runtime") or {}
        if expected_revision is not None and \
                int(session.get("lifecycle_revision") or 0) != expected_revision:
            return False, None, fresh_rt
        if not _runtime_matches_identity(fresh_rt, expected):
            return False, None, fresh_rt
        stop_res = stop_runtime(cfg, fresh_rt, reason, session_dir=sdir,
                                session_id=sid, display=fresh_rt.get("display"))
        new_rt = apply_stop_result(fresh_rt, stop_res, reason, "stopped")
        new_rt["mode"] = fresh_rt.get("mode") or session.get("runtime_mode") or "windowed"
        session["runtime"] = new_rt
        _bump_lifecycle(session)
        save_state(sdir, session)
        ctx.session = session
        return True, stop_res, new_rt


def _run_observation(ctx: CommandContext, session: dict, sdir: Path, action: str,
                     timeout, runtime_actions: list[dict],
                     expected_paths: list[Path], *,
                     manifest: Manifest | None = None,
                     bound_generation: int | None = None,
                     logs_out: dict | None = None) -> tuple[dict, dict, list[dict]]:
    """Admit, execute and commit one observation tied to runtime identity+generation."""
    cfg = ctx.cfg
    sid = session["session_id"]

    def check_binding():
        if manifest is not None and (
                not _manifest_matches_session(session, manifest) or
                (bound_generation is not None and
                 int(session.get("generation") or 0) != bound_generation)):
            raise _bound_stale_error(
                "session generation/source changed after manifest validation",
                int(session.get("generation") or 0))

    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        check_binding()
        rt = session.get("runtime") or {}
        if not runtime_alive(rt, cfg, sdir, sid):
            raise PreviewError("runtime_absent", "session runtime is not running",
                               status="failed", blocked_by="runtime_absent")
        expected_gen = int(session.get("generation") or 0)
        expected = _expected_runtime_identity(rt)
        if expected is None:
            raise PreviewError("runtime_absent", "session runtime identity is missing",
                               status="failed", blocked_by="runtime_absent")
        expected["generation"] = expected_gen
        expected_revision = int(session.get("lifecycle_revision") or 0)
    lease = _acquire_slot(ctx, session, sdir, action, timeout,
                          generation=expected_gen)
    hb = None
    hb_stopped = False
    released = False
    shots: list[dict] = []
    evidence_kept = False
    new_evidence_seq = int(session.get("evidence_seq") or 0)

    def stop_heartbeat():
        nonlocal hb_stopped
        if hb is not None and not hb_stopped:
            hb_stopped = True
            hb.stop()

    def cleanup_tmp():
        for p in expected_paths:
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

    def settle_slot(reason: str):
        nonlocal released
        if released:
            return None
        try:
            outcome = ctx.ledger.release(lease, reason)
        except BaseException:
            outcome = False
        released = True
        return outcome

    try:
        with session_lock(sdir):
            _fresh_state(sdir, session)
            ctx.session = session
            check_binding()
            status, fresh_rt = _runtime_effective_status(session, expected,
                                                         cfg, sdir, sid)
            if status == "parked_formal":
                raise _parked_formal_error(fresh_rt)
            if status == "stale":
                raise PreviewError(
                    "stale_generation",
                    "session generation changed while waiting for a preview slot",
                    status="failed", blocked_by="stale_generation")
            if status == "mismatch":
                raise PreviewError(
                    "runtime_mismatch",
                    "session runtime changed while waiting for a preview slot",
                    status="failed", blocked_by="runtime_absent")
            if status == "dead":
                raise PreviewError("runtime_absent", "session runtime is not running",
                                   status="failed", blocked_by="runtime_absent")
            if not ctx.ledger.lease_owned(lease):
                raise PreviewError(
                    "slot_lost", "preview slot lease is no longer owned",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            runtime_for_request = copy.deepcopy(fresh_rt)
        hb = HeartbeatThread(ctx.ledger, lease).start()
        if hb.lost.is_set() or not ctx.ledger.lease_owned(lease):
            raise PreviewError("slot_lost", "preview slot lease is no longer owned",
                               blocked_by="preview_render_slot", status="refused",
                               error="preview slot lease lost")
        try:
            reply, req_id = make_request(
                cfg, sdir, sid, runtime_for_request, expected_gen,
                runtime_actions, ctx.cancel, lambda: check_formal_demand(cfg))
        except RequestCancelled:
            stop_heartbeat()
            _stop_observation_runtime(
                ctx, session, sdir, expected, "cancelled", expected_revision)
            settle_slot("cancelled/not rendered")
            cleanup_tmp()
            raise PreviewError(
                "cancelled",
                "cancelled/not rendered; own session process group stopped",
                blocked_by="cancelled", status="refused",
                error="preview request cancelled", exit_code=130)
        except FormalPark as exc:
            stop_heartbeat()
            settle_slot("formal_demand_parked")
            park_session(cfg, ctx.ledger, session, sdir, exc.formal,
                         reason="formal_demand_parked")
            ctx.session = session
            cleanup_tmp()
            raise _formal_error(exc.formal, exc.waited_sec, exc.wait_timeout_sec)
        except PreviewError as exc:
            stop_heartbeat()
            if exc.code in ("action_timeout", "runtime_absent"):
                parked_formal = False
                with session_lock(sdir):
                    _fresh_state(sdir, session)
                    ctx.session = session
                    parked_rt = session.get("runtime") or {}
                    parked_formal = (parked_rt.get("state") == "parked" and
                                     parked_rt.get("parked_reason") in
                                     ("formal_render_owner", "deployment_fence"))
                if parked_formal:
                    settle_slot("formal_demand_parked")
                    cleanup_tmp()
                    raise _parked_formal_error(parked_rt)
                _stop_observation_runtime(
                    ctx, session, sdir, expected, exc.code, expected_revision)
                ctx.session = session
            settle_slot(f"{exc.code}/not rendered")
            cleanup_tmp()
            raise
        if not isinstance(reply, dict):
            raise PreviewError("runtime_action_failed", "runtime reply is not an object",
                               status="failed", blocked_by="runtime_absent")
        reply_id = reply.get("reply_id")
        if not isinstance(reply_id, str) or reply_id != req_id:
            raise PreviewError("runtime_mismatch",
                               "runtime reply_id does not match request id",
                               status="failed", blocked_by="runtime_absent")
        reply_gen = reply.get("generation")
        if not isinstance(reply_gen, int) or isinstance(reply_gen, bool) or \
                reply_gen != expected_gen:
            raise PreviewError(
                "runtime_mismatch",
                "runtime reply generation does not match the session generation",
                status="failed", blocked_by="stale_generation")
        reply_pid = reply.get("pid")
        if not isinstance(reply_pid, int) or isinstance(reply_pid, bool) or \
                reply_pid != expected.get("pid"):
            raise PreviewError("runtime_mismatch",
                               "runtime reply pid does not match the session runtime pid",
                               status="failed", blocked_by="runtime_absent")
        ok_val = reply.get("ok")
        if not isinstance(ok_val, bool):
            raise PreviewError("runtime_mismatch",
                               "runtime reply ok field must be a boolean",
                               status="failed", blocked_by="runtime_absent")
        if ok_val is False:
            detail = "runtime action failed: " + sanitize_text(
                reply.get("error"), 256)
            raise PreviewError("runtime_action_failed", detail, status="failed",
                               blocked_by="runtime_absent")
        if not isinstance(reply.get("frames"), int) or \
                isinstance(reply.get("frames"), bool):
            raise PreviewError("runtime_mismatch",
                               "runtime reply frames must be an integer",
                               status="failed", blocked_by="runtime_absent")
        if not isinstance(reply.get("state"), dict):
            raise PreviewError("runtime_mismatch",
                               "runtime reply state must be an object",
                               status="failed", blocked_by="runtime_absent")
        if not isinstance(reply.get("captures"), list) or \
                not isinstance(reply.get("inputs"), list):
            raise PreviewError("runtime_mismatch",
                               "runtime reply captures/inputs must be lists",
                               status="failed", blocked_by="runtime_absent")
        seq_before = int(session.get("evidence_seq") or 0)
        with session_lock(sdir):
            _fresh_state(sdir, session)
            ctx.session = session
            check_binding()
            status, fresh_rt = _runtime_effective_status(session, expected,
                                                         cfg, sdir, sid)
            if status == "parked_formal":
                raise _parked_formal_error(fresh_rt)
            if status == "stale":
                raise PreviewError(
                    "stale_generation",
                    "runtime reply belongs to a stale generation",
                    status="failed", blocked_by="stale_generation")
            if status == "mismatch":
                raise PreviewError(
                    "runtime_mismatch",
                    "session runtime changed while the request was in flight",
                    status="failed", blocked_by="runtime_absent")
            if status == "dead":
                stop_res = stop_runtime(cfg, fresh_rt, "runtime_absent",
                                        session_dir=sdir, session_id=sid,
                                        display=fresh_rt.get("display"))
                new_rt = apply_stop_result(fresh_rt, stop_res,
                                           "runtime_absent", "stopped")
                new_rt["mode"] = fresh_rt.get("mode") or \
                    session.get("runtime_mode") or "windowed"
                session["runtime"] = new_rt
                _bump_lifecycle(session)
                save_state(sdir, session)
                ctx.session = session
                raise PreviewError(
                    "runtime_absent",
                    "runtime process exited after reply; no fresh frame",
                    status="failed", blocked_by="runtime_absent")
            if hb.lost.is_set() or not ctx.ledger.lease_owned(lease):
                raise PreviewError(
                    "slot_lost", "preview slot lease is no longer owned",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            seq_before = int(session.get("evidence_seq") or 0)

            def final_check():
                if ctx.cancel is not None and ctx.cancel.is_set():
                    _stop_observation_runtime(
                        ctx, session, sdir, expected, "cancelled",
                        expected_revision)
                    raise PreviewError(
                        "cancelled",
                        "cancelled/not rendered; observation cancelled before commit",
                        blocked_by="cancelled", status="refused",
                        error="preview request cancelled", exit_code=130)
                status2, fresh_rt2 = _runtime_effective_status(
                    session, expected, cfg, sdir, sid)
                if status2 == "parked_formal":
                    raise _parked_formal_error(fresh_rt2)
                if status2 == "stale":
                    raise PreviewError(
                        "stale_generation",
                        "session generation changed before evidence commit",
                        status="failed", blocked_by="stale_generation")
                if status2 == "mismatch":
                    raise PreviewError(
                        "runtime_mismatch",
                        "session runtime changed before evidence commit",
                        status="failed", blocked_by="runtime_absent")
                if status2 == "dead":
                    stop_res = stop_runtime(
                        cfg, fresh_rt2, "runtime_absent", session_dir=sdir,
                        session_id=sid, display=fresh_rt2.get("display"))
                    new_rt = apply_stop_result(
                        fresh_rt2, stop_res, "runtime_absent", "stopped")
                    new_rt["mode"] = fresh_rt2.get("mode") or \
                        session.get("runtime_mode") or "windowed"
                    session["runtime"] = new_rt
                    _bump_lifecycle(session)
                    save_state(sdir, session)
                    ctx.session = session
                    raise PreviewError(
                        "runtime_absent",
                        "runtime exited before evidence commit; no fresh frame",
                        status="failed", blocked_by="runtime_absent")
                if hb.lost.is_set() or not ctx.ledger.lease_owned(lease):
                    raise PreviewError(
                        "slot_lost", "preview slot lease is no longer owned",
                        blocked_by="preview_render_slot", status="refused",
                        error="preview slot lease lost")

            try:
                final_check()
                shots = _collect_captures(
                    session, sdir, expected_paths, expected_gen, reply,
                    ctx.operation_id)
                new_evidence_seq = int(session.get("evidence_seq") or seq_before)
                if logs_out is not None:
                    logs_out["entries"] = _log_entries(
                        sdir, cfg, "all", min(cfg.log_tail_bytes, 512))
                final_check()
            except BaseException:
                _remove_shots(shots)
                raise
        # Stop the heartbeat outside the session lock so a concurrent stop or
        # cancellation hook can run, then complete under the lock with fresh state.
        stop_heartbeat()
        with session_lock(sdir):
            _fresh_state(sdir, session)
            ctx.session = session

            def handle_cancel_now():
                _stop_observation_runtime(
                    ctx, session, sdir, expected, "cancelled",
                    expected_revision)
                ctx.session = session
                settle_slot("cancelled/not rendered")
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "cancelled",
                    "cancelled/not rendered; observation cancelled before completion",
                    blocked_by="cancelled", status="refused",
                    error="preview request cancelled", exit_code=130)

            if ctx.cancel is not None and ctx.cancel.is_set():
                handle_cancel_now()
            check_binding()
            if int(session.get("lifecycle_revision") or 0) != expected_revision:
                if ctx.cancel is not None and ctx.cancel.is_set():
                    handle_cancel_now()
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "slot_lost",
                    "session runtime lifecycle changed before observation completion",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            status2, fresh_rt2 = _runtime_effective_status(
                session, expected, cfg, sdir, sid)
            if status2 == "parked_formal":
                _remove_shots(shots)
                cleanup_tmp()
                raise _parked_formal_error(fresh_rt2)
            if status2 == "stale":
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "stale_generation",
                    "session generation changed before observation completion",
                    status="failed", blocked_by="stale_generation")
            if status2 == "mismatch":
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "runtime_mismatch",
                    "session runtime changed before observation completion",
                    status="failed", blocked_by="runtime_absent")
            if status2 == "dead":
                stop_res = stop_runtime(
                    cfg, fresh_rt2, "runtime_absent", session_dir=sdir,
                    session_id=sid, display=fresh_rt2.get("display"))
                new_rt = apply_stop_result(
                    fresh_rt2, stop_res, "runtime_absent", "stopped")
                new_rt["mode"] = fresh_rt2.get("mode") or \
                    session.get("runtime_mode") or "windowed"
                session["runtime"] = new_rt
                _bump_lifecycle(session)
                save_state(sdir, session)
                ctx.session = session
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "runtime_absent",
                    "runtime exited before observation completion",
                    status="failed", blocked_by="runtime_absent")
            if hb.lost.is_set():
                settle_slot("failed/not rendered")
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "slot_lost", "preview slot lease heartbeat was lost",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            if ctx.cancel is not None and ctx.cancel.is_set():
                handle_cancel_now()
            # Cancellation is checked atomically inside the final settlement
            # fence too (cancel set while acquiring the release fence).
            lease["_cancel_check"] = (ctx.cancel.is_set
                                      if ctx.cancel is not None else None)
            try:
                completed_ok = ctx.ledger.release(lease, "completed")
            except BaseException:
                released = True
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "slot_lost",
                    "preview slot lease completion could not be confirmed",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            released = True
            outcome = lease.get("_settlement") or {}
            if isinstance(outcome, dict) and outcome.get("cancelled"):
                _stop_observation_runtime(
                    ctx, session, sdir, expected, "cancelled",
                    expected_revision)
                ctx.session = session
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "cancelled",
                    "cancelled/not rendered; observation cancelled during final settlement",
                    blocked_by="cancelled", status="refused",
                    error="preview request cancelled", exit_code=130)
            if not (completed_ok and
                    (not isinstance(outcome, dict) or
                     outcome.get("completed", True))):
                _remove_shots(shots)
                cleanup_tmp()
                raise PreviewError(
                    "slot_lost",
                    "preview slot lease expired or was lost before completion",
                    blocked_by="preview_render_slot", status="refused",
                    error="preview slot lease lost")
            # Another concurrent observation may have committed evidence while
            # this request stopped its heartbeat; advance from fresh state so
            # its sequence is never overwritten by a stale local snapshot.
            fresh_seq = int(session.get("evidence_seq") or 0)
            session["evidence_seq"] = max(fresh_seq + len(shots),
                                          new_evidence_seq)
            ctx.session = session
            try:
                save_state(sdir, session)
            except BaseException:
                _remove_shots(shots)
                cleanup_tmp()
                raise
            evidence_kept = True
            return reply, lease, shots
    except PreviewError as exc:
        stop_heartbeat()
        if not released:
            settle_slot("cancelled/not rendered" if exc.code == "cancelled"
                        else "failed/not rendered")
        cleanup_tmp()
        raise
    finally:
        stop_heartbeat()
        if not released:
            settle_slot("failed/not rendered")
        if not evidence_kept:
            _remove_shots(shots)
        cleanup_tmp()


# ── look ────────────────────────────────────────────────────────────────────
def _guard_observation_success(ctx: CommandContext, env: dict,
                               shots: list[dict]) -> None:
    """Final envelope must never claim ok/fresh while runtime/cancel disagree."""
    if ctx.cancel is not None and ctx.cancel.is_set():
        _remove_shots(shots)
        raise PreviewError(
            "cancelled", "cancelled/not rendered; observation cancelled before return",
            blocked_by="cancelled", status="refused",
            error="preview request cancelled", exit_code=130)
    if (env.get("runtime") or {}).get("verified") is not True:
        _remove_shots(shots)
        raise PreviewError(
            "runtime_absent",
            "runtime verification failed before returning observation evidence",
            status="failed", blocked_by="runtime_absent")


def cmd_look(ctx: CommandContext, args) -> dict:
    cfg = ctx.cfg
    session, sdir = load_session(cfg, args.session_id)
    ctx.requested_session = args.session_id
    ctx.session = session
    timeout = args.timeout
    manifest = _current_manifest_or_stale(session, cfg)
    bound_gen = int(session.get("generation") or 0)
    _ensure_formal_clear(ctx, session, sdir)
    _ensure_runtime_for_observation(ctx, session, sdir, manifest)
    cap = sdir / "tmp" / ("capture-" + ctx.operation_id + "-0.png")
    actions = [{"type": "look", "capture_path": str(cap)}]
    logs_out: dict = {}
    reply, lease, shots = _run_observation(
        ctx, session, sdir, "look", timeout, actions, [cap],
        manifest=manifest, bound_generation=bound_gen, logs_out=logs_out)
    env = base_envelope(cfg, "look", ctx.operation_id, session=session)
    env["slot"] = _public_slot(lease)
    env["evidence"]["screenshots"] = shots
    env["evidence"]["state_snapshot"] = bounded_state(reply.get("state") or {}, 2048)
    env["evidence"]["logs"] = logs_out.get("entries", [])
    env["result"] = {
        "frames": reply.get("frames"),
        "fresh": True,
        "screenshot_count": len(shots),
        "generation": session.get("generation"),
    }
    _guard_observation_success(ctx, env, shots)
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
    bound_gen = int(session.get("generation") or 0)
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
    logs_out: dict = {}
    reply, lease, shots = _run_observation(
        ctx, session, sdir, "play", args.timeout, runtime_actions, expected,
        manifest=manifest, bound_generation=bound_gen, logs_out=logs_out)
    env = base_envelope(cfg, "play", ctx.operation_id, session=session)
    env["slot"] = _public_slot(lease)
    env["evidence"]["screenshots"] = shots
    state = bounded_state(reply.get("state") or {}, 2048)
    if isinstance(state, dict) and state.get("truncated"):
        env["limits"]["truncated"] = True
    env["evidence"]["state_snapshot"] = state
    env["evidence"]["logs"] = logs_out.get("entries", [])
    inputs = reply.get("inputs")
    env["result"] = {
        "actions_applied": len(validated),
        "frames": reply.get("frames"),
        "state": bounded_state(state, 1024),
        "inputs": inputs[:64] if isinstance(inputs, list) else [],
        "screenshot_count": len(shots),
        "generation": session.get("generation"),
    }
    _guard_observation_success(ctx, env, shots)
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
    ledger_refusal = None
    released = 0
    with session_lock(sdir):
        _fresh_state(sdir, session)
        ctx.session = session
        rt = session.get("runtime") or {}
        already_stopped = (not rt.get("processes") and
                           not has_residual_records(rt) and
                           rt.get("state") in ("stopped", "parked"))
        stop_res = stop_runtime(cfg, rt, "stopped", session_dir=sdir,
                                session_id=session["session_id"],
                                display=rt.get("display"))
        new_rt = apply_stop_result(rt, stop_res, "stopped", "stopped")
        new_rt["mode"] = rt.get("mode") or session.get("runtime_mode") or "windowed"
        session["runtime"] = new_rt
        _bump_lifecycle(session)
        ctx.session = session
        # Stop cleanup must not be blocked by an invalid/refused preview ledger;
        # process ownership and truthful persistent state come first. Attempt
        # ledger cleanup even if persisting stop state fails (original error
        # propagates).
        try:
            save_state(sdir, session)
        finally:
            cfg_refusal = getattr(cfg, "preview_isolation_refusal", None)
            if cfg_refusal is not None:
                # Stop-safe config deferred a preview/formal-path refusal:
                # owned processes and state are handled, ledger stays untouched.
                released, ledger_refusal = 0, cfg_refusal
            else:
                released, ledger_refusal = _best_effort_ledger_cleanup(
                    ctx.ledger, session["session_id"], "stopped")
    result = {
        "stopped": stop_res["stopped"],
        "already_stopped": bool(already_stopped),
        "released_slots": released,
        "residual_processes": stop_res["residual_processes"],
        "ledger_cleanup_ok": ledger_refusal is None,
    }
    if ledger_refusal is not None:
        result["ledger_refusal"] = ledger_refusal.refusal()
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
    session_sdir = None
    if requested:
        session, session_sdir = load_session(cfg, requested)
        ctx.requested_session = requested
        ctx.session = session
    ledger_error = None
    try:
        inspect = ctx.ledger.inspect()
    except PreviewError as exc:
        ledger_error = exc
        inspect = None
    if ledger_error is not None:
        env = base_envelope(
            cfg, "health", ctx.operation_id, session=session,
            requested_session=(None if session is not None else requested),
            status=ledger_error.status, ok=False)
        env["refusal"] = ledger_error.refusal()
        env["result"] = {
            "ledger_error": {
                "code": ledger_error.code,
                "blocked_by": ledger_error.blocked_by,
                "status": ledger_error.status,
                "detail": bounded_text(ledger_error.detail, 512),
            },
        }
        return env
    own_ids: set[str] = set()
    summaries: list[dict] = []
    if session:
        own_ids.add(session["session_id"])
        summaries.append(_session_summary(cfg, session_sdir, session))
    elif cfg.sessions_dir.is_dir():
        for child in sorted(cfg.sessions_dir.iterdir()):
            if not SID_RE.match(child.name):
                continue
            try:
                cst = os.lstat(child)
                if stat.S_ISLNK(cst.st_mode) or not stat.S_ISDIR(cst.st_mode):
                    continue
            except OSError:
                continue
            state_path = child / "state.json"
            try:
                st = os.lstat(state_path)
                if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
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
            summaries.append(_session_summary(cfg, child, rec))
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


def _session_summary(cfg: Config, sdir: Path, rec: dict) -> dict:
    rt = rec.get("runtime") or {}
    sid = rec.get("session_id")
    live = runtime_alive(rt, cfg, sdir, sid)
    return {
        "session_id": sid,
        "project_id": rec.get("project_id"),
        "attempt_id": rec.get("attempt_id"),
        "worker_id": rec.get("worker_id"),
        "owner": rec.get("owner"),
        "generation": rec.get("generation"),
        "runtime_state": rt.get("state"),
        "runtime_pid": rt.get("pid"),
        "runtime_live": live,
        "runtime_verified": live,
        "watcher_live": watcher_alive(rt, cfg, sdir, sid),
        "residual_unconfirmed": has_residual_records(rt),
        "residual_processes": (rt.get("residual_processes") or [])[:8],
        "created_utc": rec.get("created_utc"),
        "updated_utc": rec.get("updated_utc"),
    }


# ── resident formal-demand watcher (internal `_watch` command) ──────────────
def _watch_minimal_cfg():
    return SimpleNamespace(
        worker_id=os.environ.get("AITELIER_DEV_PREVIEW_WORKER_ID") or None,
        owner=os.environ.get("AITELIER_DEV_PREVIEW_OWNER") or None,
        attempt_id=os.environ.get("AITELIER_DEV_PREVIEW_ATTEMPT") or None,
        project_id=os.environ.get("AITELIER_DEV_PREVIEW_PROJECT") or None,
        log_tail_bytes=4096,
    )


def _watch_emit_error(code: str, detail: str, blocked_by: str,
                      *, exit_code: int = 1, status: str = "refused") -> int:
    err = PreviewError(code, detail, blocked_by=blocked_by,
                       status=status, exit_code=exit_code)
    env = base_envelope(_watch_minimal_cfg(), "_watch",
                        "preview-op-" + uuid.uuid4().hex[:16],
                        status=err.status, ok=False)
    env["refusal"] = err.refusal()
    emit_envelope(env)
    return int(exit_code)


def _watch_record_matches(rec, cfg: Config, sid: str, token: str) -> bool:
    if not isinstance(rec, dict) or rec.get("role") != "watcher":
        return False
    if rec.get("pid") != os.getpid() or rec.get("watcher_token") != token:
        return False
    b = boot_id()
    if not b or rec.get("boot_id") != b:
        return False
    info = proc_identity(os.getpid())
    if not info or rec.get("process_start_ticks") != info["start_ticks"]:
        return False
    if rec.get("pgid") != os.getpgrp():
        return False
    try:
        raw = Path("/proc/self/cmdline").read_bytes()
        cmd = [p.decode("utf-8", "replace") for p in raw.split(b"\x00") if p]
    except OSError:
        return False
    for marker in (sys.executable, "aitelier.dev_preview", "_watch", sid):
        if marker not in cmd:
            return False
    return True


def _watch_load_registered(cfg: Config, sid: str, token: str) -> dict | None:
    sdir = cfg.sessions_dir / sid
    try:
        sst = os.lstat(sdir)
        if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode):
            return None
        sp = sdir / "state.json"
        st = os.lstat(sp)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        fresh = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(fresh, dict) or fresh.get("session_id") != sid:
        return None
    if fresh.get("owner") != cfg.owner or \
            fresh.get("worker_id") != cfg.worker_id or \
            fresh.get("attempt_id") != cfg.attempt_id or \
            fresh.get("project_id") != cfg.project_id:
        return None
    rt = fresh.get("runtime") or {}
    procs = rt.get("processes") if isinstance(rt, dict) else None
    if not isinstance(procs, list):
        return None
    if not any(_watch_record_matches(p, cfg, sid, token) for p in procs):
        return None
    return fresh


def _send_watch_registration_ack(sid: str, token: str) -> bool:
    """Deliver registration proof only over the parent-inherited pipe fd."""
    raw = os.environ.get("AITELIER_DEV_PREVIEW_REGISTRATION_FD")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        fd = int(raw)
    except ValueError:
        return False
    if fd <= 2:
        return False
    payload = json_bytes({
        "registered": True,
        "session_id": sid,
        "pid": os.getpid(),
        "token": token,
    })
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                return False
            view = view[written:]
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


def _confirm_watcher_registered(cfg: Config, runtime: dict, sdir: Path,
                                sid: str, deadline: float | None,
                                fd: int | None) -> None:
    """Require pipe-delivered watcher registration and live runtime proof."""
    def _fail(detail: str) -> None:
        raise PreviewError(
            "runtime_start_failed", detail,
            status="failed", blocked_by="runtime_absent")

    def _check_deadline() -> None:
        if time.monotonic() >= deadline_value:
            _fail("watcher registration did not complete before deadline")

    watcher = next((p for p in (runtime.get("processes") or [])
                    if isinstance(p, dict) and p.get("role") == "watcher"),
                   None)
    if watcher is None:
        _fail("watcher process record is missing")
    if deadline is None:
        _fail("watcher registration deadline is missing")
    try:
        deadline_value = float(deadline)
    except (TypeError, ValueError):
        _fail("watcher registration deadline is invalid")
    if not math.isfinite(deadline_value) or \
            not math.isfinite(time.monotonic() + float(cfg.start_wait_sec)):
        _fail("watcher registration deadline is not finite")
    deadline_value = min(deadline_value,
                         time.monotonic() + float(cfg.start_wait_sec))
    if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        _fail("watcher registration handshake channel is missing")

    buffer = bytearray()
    ack = None
    while ack is None:
        _check_deadline()
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError) as exc:
            raise PreviewError(
                "runtime_start_failed",
                "watcher registration handshake read failed",
                status="failed", blocked_by="runtime_absent") from exc
        _check_deadline()
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError as exc:
                raise PreviewError(
                    "runtime_start_failed",
                    "watcher registration handshake read failed",
                    status="failed", blocked_by="runtime_absent") from exc
            _check_deadline()
            if not chunk:
                _fail("watcher closed registration channel without confirmation")
            buffer.extend(chunk)
            if len(buffer) > 4096:
                _fail("watcher registration handshake payload too large")
            try:
                parsed = json.loads(buffer.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                ack = parsed
        if ack is None:
            if not watcher_alive(runtime, cfg, sdir, sid):
                _check_deadline()
                _fail("watcher exited before registration completed")
            _check_deadline()
            if not _runtime_ready_verified(cfg, runtime, sdir, sid):
                _check_deadline()
                _fail("runtime exited before watcher registration completed")
            _check_deadline()
            now = time.monotonic()
            time.sleep(min(0.02, max(0.0, deadline_value - now)))
            _check_deadline()
            continue

        _check_deadline()
        if (ack.get("registered") is not True or
                ack.get("session_id") != sid or
                ack.get("pid") != watcher.get("pid") or
                ack.get("token") != watcher.get("watcher_token")):
            _fail("watcher registration confirmation was invalid")
        _check_deadline()
        if not watcher_alive(runtime, cfg, sdir, sid):
            _check_deadline()
            _fail("watcher exited before registration confirmation")
        _check_deadline()
        if not _runtime_ready_verified(cfg, runtime, sdir, sid):
            _check_deadline()
            _fail("runtime exited before watcher registration confirmation")
        _check_deadline()
        if (runtime.get("mode") or "windowed") == "windowed":
            procs = runtime.get("processes") or []
            xvfb = next((p for p in procs
                         if isinstance(p, dict) and p.get("role") == "xvfb"),
                        None)
            if xvfb is None or verify_process_record(
                    xvfb, cfg, sdir, sid,
                    display=runtime.get("display"))["status"] != "live":
                _check_deadline()
                _fail("display helper exited before watcher registration confirmation")
            _check_deadline()
        if not _runtime_ready_verified(cfg, runtime, sdir, sid):
            _check_deadline()
            _fail("runtime exited before watcher registration confirmation")
        _check_deadline()
        return


def _watch_registration_deadline(cfg: Config) -> float | None:
    """Required absolute deadline capped by configured child start wait."""
    raw = os.environ.get("AITELIER_DEV_PREVIEW_REGISTRATION_DEADLINE")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        deadline = float(raw)
    except ValueError:
        return None
    if not math.isfinite(deadline):
        return None
    upper = time.monotonic() + float(cfg.start_wait_sec)
    if not math.isfinite(upper):
        return None
    return min(deadline, upper)


def _await_watch_registration(cfg: Config, sid: str, token: str) -> dict | None:
    """Wait for registration using the required absolute parent deadline.

    The deadline is checked before sleeping, immediately after waking, and
    again immediately before accepting a loaded registration record so a
    delayed wakeup, slow read, or missing/invalid deadline can never
    authorize past the deadline.
    """
    deadline = _watch_registration_deadline(cfg)
    if deadline is None:
        return None
    while True:
        now = time.monotonic()
        if now >= deadline:
            return None
        fresh = _watch_load_registered(cfg, sid, token)
        if fresh is not None:
            if time.monotonic() >= deadline:
                return None
            return fresh
        now = time.monotonic()
        if now >= deadline:
            return None
        time.sleep(min(0.02, max(0.0, deadline - now)))
        if time.monotonic() >= deadline:
            return None


def watch_main(argv: list[str]) -> int:
    """Internal registered watcher: authorized, JSON on refusal, no blind paths."""
    try:
        cfg = load_config()
    except PreviewError as exc:
        err = PreviewError(exc.code, exc.detail, blocked_by=exc.blocked_by,
                           status=exc.status, exit_code=exc.exit_code)
        env = base_envelope(_watch_minimal_cfg(), "_watch",
                            "preview-op-" + uuid.uuid4().hex[:16],
                            status=err.status, ok=False)
        env["refusal"] = err.refusal()
        emit_envelope(env)
        return err.exit_code
    if len(argv) != 1:
        return _watch_emit_error(
            "invalid_argument", "invalid internal watcher arguments",
            "not_authorized", exit_code=2)
    sid = argv[0]
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return _watch_emit_error("not_authorized",
                                 "watcher session registration is invalid",
                                 "not_authorized", exit_code=1)
    token = os.environ.get("AITELIER_DEV_PREVIEW_WATCH_TOKEN") or ""
    if len(token) < 16:
        return _watch_emit_error("not_authorized",
                                 "watcher registration token is missing",
                                 "not_authorized", exit_code=1)
    # Wait for the parent to publish our registered watcher record within the
    # forwarded configured start_wait_sec deadline.
    fresh = _await_watch_registration(cfg, sid, token)
    if fresh is None:
        return _watch_emit_error(
            "not_authorized",
            "watcher process is not registered for this session",
            "not_authorized", exit_code=1)
    if not _send_watch_registration_ack(sid, token):
        return _watch_emit_error(
            "not_authorized",
            "watcher registration confirmation could not be delivered",
            "not_authorized", exit_code=1)
    sdir = cfg.sessions_dir / sid
    while True:
        try:
            formal = check_formal_demand(cfg)
            if formal.get("formal_demand"):
                with session_lock(sdir):
                    try:
                        fresh = _fresh_state(sdir)
                    except PreviewError:
                        return 0
                    if fresh.get("session_id") != sid or \
                            fresh.get("owner") != cfg.owner or \
                            fresh.get("worker_id") != cfg.worker_id or \
                            fresh.get("attempt_id") != cfg.attempt_id or \
                            fresh.get("project_id") != cfg.project_id:
                        return 0
                    rt = fresh.get("runtime") or {}
                    procs = rt.get("processes") if isinstance(rt, dict) else None
                    if not isinstance(procs, list) or \
                            not any(_watch_record_matches(p, cfg, sid, token)
                                    for p in procs):
                        return 0
                    state = rt.get("state")
                    has_moved = bool(procs) or has_residual_records(rt)
                    # Empty stopped/failed/parked sessions are never converted;
                    # failed state with moved processes still gets them stopped.
                    if state == "stopped" or (
                            state in ("failed", "parked") and not has_moved):
                        return 0
                    me = os.getpid()
                    stoppable = dict(rt)
                    stoppable["processes"] = [
                        p for p in procs
                        if not (isinstance(p, dict) and
                                (p.get("pid") == me or p.get("role") == "watcher"))]
                    if not stoppable["processes"]:
                        stoppable["processes"] = [
                            p for p in (rt.get("residual_records") or [])
                            if isinstance(p, dict) and
                            not (p.get("pid") == me or
                                 p.get("role") == "watcher")]
                    stop_res = stop_runtime(
                        cfg, stoppable, "formal_demand_parked",
                        session_dir=sdir, session_id=sid,
                        display=rt.get("display"))
                    park_reason = formal.get("blocked_by") or "formal_demand"
                    desired = "parked" if state in ("running", "parked") else "failed"
                    new_rt = apply_stop_result(rt, stop_res, park_reason, desired)
                    new_rt["mode"] = rt.get("mode") or fresh.get("runtime_mode") or "windowed"
                    if not stop_res.get("stopped") and desired == "parked":
                        new_rt["parked_reason"] = park_reason
                        new_rt["parked_owner_kind"] = formal.get("owner_kind")
                        new_rt["parked_owner_id"] = formal.get("owner_id")
                    fresh["runtime"] = new_rt
                    _bump_lifecycle(fresh)
                    # Persist confirmed process stop before best-effort ledger
                    # cleanup; a ledger refusal must never lose the stop state.
                    # Cleanup is still attempted if the first save fails, and
                    # the original save error is preserved.
                    refusal = None
                    try:
                        save_state(sdir, fresh)
                    finally:
                        ledger = SlotLedger(cfg)
                        _rel, refusal = _best_effort_ledger_cleanup(
                            ledger, sid, "formal_demand_parked")
                    fresh["ledger_cleanup_ok"] = refusal is None
                    if refusal is not None:
                        fresh["ledger_refusal"] = refusal.refusal()
                    else:
                        fresh.pop("ledger_refusal", None)
                    try:
                        save_state(sdir, fresh)
                    except OSError:
                        pass
                return 0
            if not os.path.lexists(sdir / "state.json"):
                return 0
            if _watch_load_registered(cfg, sid, token) is None:
                return 0
        except PreviewError:
            pass
        except Exception:
            pass
        time.sleep(cfg.formal_poll_sec)
