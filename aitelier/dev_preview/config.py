"""Call-time environment configuration and refusal/error vocabulary."""
from __future__ import annotations

import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from . import DEFAULT_ACTION_MAX, DEFAULT_LOG_TAIL_BYTES

# Safe finite upper bounds validated before any effect.
MAX_LEASE_SEC = 3600.0
MAX_TIMEOUT_SEC = 3600.0
MAX_POLL_SEC = 60.0


class PreviewError(Exception):
    """A structured refusal/failure carrying the preview refusal fields."""

    def __init__(self, code: str, detail: str, *, blocked_by: str | None = None,
                 status: str = "refused", error: str | None = None,
                 owner_kind: str = "active", owner_id: str | None = None,
                 blocking_owner_ids: list | None = None,
                 queue_allowed: bool = False,
                 queued_for_owner_ids: list | None = None,
                 waited_sec: float = 0.0, wait_timeout_sec: float = 0.0,
                 needs_reconciliation: bool = False,
                 exit_code: int = 1, extra: dict | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.blocked_by = blocked_by or code
        self.status = status
        self.error = error or detail
        self.owner_kind = owner_kind
        self.owner_id = owner_id
        self.blocking_owner_ids = list(blocking_owner_ids or [])
        self.queue_allowed = queue_allowed
        self.queued_for_owner_ids = list(queued_for_owner_ids or [])
        self.waited_sec = float(waited_sec)
        self.wait_timeout_sec = float(wait_timeout_sec)
        self.needs_reconciliation = needs_reconciliation
        self.exit_code = exit_code
        self.extra = dict(extra or {})

    def refusal(self) -> dict:
        # `extra` is the bounded result payload, never duplicated into refusal.
        def _s(v, n):
            if v is None:
                return None
            t = str(v).encode("utf-8", "replace").decode("utf-8")
            return t[:n]
        return {
            "error": _s(self.error, 256),
            "code": self.code,
            "owner_kind": self.owner_kind,
            "owner_id": _s(self.owner_id, 128),
            "blocking_owner_ids": [_s(v, 128) for v in self.blocking_owner_ids[:16]],
            "queue_allowed": self.queue_allowed,
            "queued_for_owner_ids": [_s(v, 128) for v in self.queued_for_owner_ids[:16]],
            "waited_sec": round(self.waited_sec, 3),
            "wait_timeout_sec": round(self.wait_timeout_sec, 3),
            "needs_reconciliation": self.needs_reconciliation,
            "blocked_by": self.blocked_by,
            "detail": _s(self.detail, 512),
        }


def _env_float(name: str, default: float, *, minimum: float | None = None,
               maximum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = float(default)
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise PreviewError("config_invalid", f"{name} must be a number",
                               blocked_by="not_authorized") from exc
    if not math.isfinite(value):
        raise PreviewError("config_invalid", f"{name} must be finite",
                           blocked_by="not_authorized")
    if minimum is not None and value < minimum:
        raise PreviewError("config_invalid",
                           f"{name} must be >= {minimum}",
                           blocked_by="not_authorized")
    if maximum is not None and value > maximum:
        raise PreviewError("config_invalid",
                           f"{name} must be <= {maximum}",
                           blocked_by="not_authorized")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise PreviewError("config_invalid", f"{name} must be an integer",
                           blocked_by="not_authorized") from exc


def _split_env_list(raw: str) -> list[str]:
    return [p.strip() for p in re.split(r"[:;,\n]", raw or "") if p.strip()]


def data_home() -> Path:
    """AItelier data home without touching Path.home()."""
    raw = os.environ.get("AITELIER_HOME")
    if raw:
        return Path(raw)
    home = os.environ.get("HOME") or "/tmp"
    return Path(home) / ".AItelier"


def _canonical_path(raw) -> Path:
    """Resolve an absolute physical path like open()/flock() would."""
    return Path(os.path.realpath(os.fspath(raw), strict=False))


def _strip_trailing_dot_components(text: str) -> str:
    """Drop trailing '/.' equivalents so they cannot hide an endpoint symlink."""
    current = text
    while True:
        stripped = current.rstrip("/")
        if not stripped:
            return "/" if current.startswith("/") else "."
        if stripped == ".":
            return "."
        if stripped.endswith("/."):
            parent_part = stripped[:-2]
            current = parent_part if parent_part else "/"
            continue
        return stripped


def _path_with_physical_parent(raw) -> Path:
    """Resolve symlink/.. ancestors physically, keeping the final component.

    The parent chain follows existing symlinks and ``..`` exactly as kernel
    path resolution does, while the final component stays visible to endpoint
    O_NOFOLLOW/lstat checks (e.g. refusal of a symlinked state root/fence).
    Trailing '/.' components are stripped first so they cannot hide a final
    symlink or turn a refused symlink root into its target directory.
    """
    text = os.fspath(raw)
    stripped = _strip_trailing_dot_components(text)
    if stripped == ".":
        return _canonical_path(".")
    if stripped == "/":
        return Path("/")
    parent, name = os.path.split(stripped)
    if name in ("", ".", ".."):
        return _canonical_path(stripped)
    return Path(os.path.join(os.path.realpath(parent or ".", strict=False), name))


def _path_alias_forms(raw) -> set[Path]:
    """All canonical/lexical endpoint forms a configured path can denote."""
    forms: set[Path] = set()
    try:
        forms.add(_path_with_physical_parent(raw))
    except (OSError, ValueError):
        pass
    try:
        forms.add(_canonical_path(raw))
    except (OSError, ValueError):
        pass
    return forms


@dataclass(frozen=True)
class Config:
    state_root: Path
    authorized_roots: list[Path]
    worker_id: str
    owner: str
    attempt_id: str
    project_id: str
    formal_owners_db: Path
    deployment_lock: Path
    godot_bin: str
    xvfb_bin: str
    engine_image_digest: str | None
    secret_patterns: list[str]
    slots: int
    lease_sec: float
    heartbeat_sec: float
    queue_max: int
    queue_wait_sec: float
    slot_poll_sec: float
    formal_poll_sec: float
    action_timeout_sec: float
    import_timeout_sec: float
    web_timeout_sec: float
    start_wait_sec: float
    display_ready_sec: float
    stop_wait_sec: float
    resolution: str
    render_backend: str
    log_tail_bytes: int
    action_max: int
    export_templates_dir: str | None
    render_effect_lock: Path | None = None
    preview_isolation_refusal: PreviewError | None = None

    @property
    def sessions_dir(self) -> Path:
        return self.state_root / "sessions"

    @property
    def ledger_path(self) -> Path:
        return self.state_root / "preview-slots.sqlite3"

    @property
    def fence_path(self) -> Path:
        return self.state_root / "preview-slots.lock"

    @property
    def preview_cache_root(self) -> Path:
        return self.state_root / "cache"


def preview_ledger_path(state_root: Path) -> Path:
    return Path(state_root) / "preview-slots.sqlite3"


def preview_fence_path(state_root: Path) -> Path:
    return Path(state_root) / "preview-slots.lock"


def _preview_alias_error(preview_path: Path, formals: list[tuple[str, Path]],
                         preview_label: str) -> None:
    """Refuse preview path aliases of formal files by canonical/lexical path or inode."""
    preview_forms = _path_alias_forms(preview_path)
    try:
        pst = os.stat(preview_path)
    except OSError:
        pst = None
    for formal_label, formal_path in formals:
        formal = Path(formal_path)
        formal_forms = _path_alias_forms(formal)
        if preview_forms & formal_forms or \
                _canonical_path(preview_path) == _canonical_path(formal):
            raise PreviewError(
                "config_invalid",
                f"preview {preview_label} path aliases {formal_label}",
                blocked_by="not_authorized")
        if pst is not None:
            try:
                fst = os.stat(formal)
            except OSError:
                fst = None
            if fst is not None and (fst.st_dev, fst.st_ino) == \
                    (pst.st_dev, pst.st_ino):
                raise PreviewError(
                    "config_invalid",
                    f"preview {preview_label} aliases {formal_label} by identity",
                    blocked_by="not_authorized")


def _preview_path_entries(ledger: Path, fence: Path) -> list[tuple[str, Path]]:
    """All preview paths SQLite/fence may create/write/open, including aux."""
    entries: list[tuple[str, Path]] = [("slot ledger", ledger),
                                       ("slot fence", fence)]
    for label, base in (("slot ledger", ledger), ("slot fence", fence)):
        for suffix in ("-journal", "-wal", "-shm"):
            entries.append((f"{label} auxiliary ({suffix})",
                            Path(str(base) + suffix)))
    return entries


def _same_parent_sidecar(preview_base: Path, formal: Path) -> bool:
    """True if formal is in the preview dir and named like its sidecar."""
    try:
        preview_forms = _path_alias_forms(preview_base)
        formal_forms = _path_alias_forms(formal)
        for preview_form in preview_forms:
            for formal_form in formal_forms:
                if preview_form.parent != formal_form.parent:
                    continue
                base = preview_form.name
                name = formal_form.name
                if (name == base or name.startswith(base + "-") or
                        name.startswith(base + ".")):
                    return True
        return False
    except OSError:
        return False


def validate_preview_ledger_isolation(state_root: Path,
                                      formal_owners_db: Path | None,
                                      deployment_lock: Path | None = None,
                                      render_effect_lock: Path | None = None,
                                      fence_path: Path | None = None,
                                      ledger_path: Path | None = None) -> Path:
    """Validate preview ledger/fence/aux paths before any preview open/lock."""
    ledger = (Path(ledger_path) if ledger_path is not None
              else preview_ledger_path(state_root))
    fence = (Path(fence_path) if fence_path is not None
             else preview_fence_path(state_root))
    formals: list[tuple[str, Path]] = []
    if formal_owners_db is not None:
        formals.append(("formal owners database", Path(formal_owners_db)))
    if deployment_lock is not None:
        formals.append(("formal deployment lock", Path(deployment_lock)))
    if render_effect_lock is None and formal_owners_db is not None:
        try:
            render_effect_lock = Path(formal_owners_db).with_name(
                "render-effect.lock")
        except ValueError as exc:
            raise PreviewError(
                "config_invalid",
                "derived render-effect lock path is invalid for formal ledger path",
                blocked_by="not_authorized") from exc
    if render_effect_lock is not None:
        formals.append(("formal render-effect lock", Path(render_effect_lock)))
    entries = _preview_path_entries(ledger, fence)
    try:
        from .envelope import validate_no_symlink_ancestors
        validate_no_symlink_ancestors(ledger, include_self=False)
        validate_no_symlink_ancestors(fence, include_self=False)
        for preview_label, preview_path in entries:
            _preview_alias_error(preview_path, formals, preview_label)
        # Catch any configured formal path named like a sidecar in the
        # preview directory even if it is not one of the explicit suffixes.
        for formal_label, formal_path in formals:
            for base_label, base_path in (("slot ledger", ledger),
                                          ("slot fence", fence)):
                if _same_parent_sidecar(base_path, Path(formal_path)):
                    raise PreviewError(
                        "config_invalid",
                        f"preview {base_label} auxiliary path aliases "
                        f"{formal_label}",
                        blocked_by="not_authorized")
        # Existing auxiliary paths must be private regular files (no symlink
        # or hardlink target redirection before SQLite can touch them).
        for preview_label, preview_path in entries[2:]:
            try:
                ast = os.lstat(preview_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise PreviewError(
                    "config_invalid",
                    f"preview {preview_label} path is unsafe: "
                    f"{exc.strerror or exc}",
                    blocked_by="not_authorized") from exc
            if stat.S_ISLNK(ast.st_mode) or not stat.S_ISREG(ast.st_mode) or \
                    ast.st_nlink != 1:
                raise PreviewError(
                    "config_invalid",
                    f"preview {preview_label} path must be a private regular file",
                    blocked_by="not_authorized")
        try:
            lst = os.lstat(ledger)
        except FileNotFoundError:
            lst = None
        if lst is not None:
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or \
                    lst.st_nlink != 1:
                raise PreviewError(
                    "config_invalid",
                    "preview slot ledger path must be a private regular file",
                    blocked_by="not_authorized")
            if formal_owners_db is not None:
                try:
                    fst = os.stat(Path(formal_owners_db))
                except OSError:
                    fst = None
                if fst is not None and (fst.st_dev, fst.st_ino) == \
                        (lst.st_dev, lst.st_ino):
                    raise PreviewError(
                        "config_invalid",
                        "preview slot ledger aliases formal owners database by identity",
                        blocked_by="not_authorized")
    except PreviewError:
        raise
    except OSError as exc:
        raise PreviewError(
            "config_invalid",
            f"preview slot ledger path is unsafe: {exc.strerror or exc}",
            blocked_by="not_authorized") from exc
    return ledger


def load_config(*, allow_invalid_preview: bool = False) -> Config:
    # Verified caller identity is mandatory for every command: absent values
    # never mean "skip the check".  All four come from configuration, not from
    # request flags/body.
    worker_id = (os.environ.get("AITELIER_DEV_PREVIEW_WORKER_ID") or "").strip()
    owner = (os.environ.get("AITELIER_DEV_PREVIEW_OWNER") or "").strip()
    attempt_id = (os.environ.get("AITELIER_DEV_PREVIEW_ATTEMPT") or "").strip()
    project_id = (os.environ.get("AITELIER_DEV_PREVIEW_PROJECT") or "").strip()
    missing = [name for name, value in (
        ("AITELIER_DEV_PREVIEW_OWNER", owner),
        ("AITELIER_DEV_PREVIEW_WORKER_ID", worker_id),
        ("AITELIER_DEV_PREVIEW_PROJECT", project_id),
        ("AITELIER_DEV_PREVIEW_ATTEMPT", attempt_id)) if not value]
    if missing:
        raise PreviewError(
            "not_authorized",
            "missing verified caller identity configuration: " + ", ".join(missing),
            blocked_by="not_authorized")
    home = _canonical_path(data_home())
    state_raw = os.environ.get("AITELIER_DEV_PREVIEW_STATE_ROOT")
    state_root = _path_with_physical_parent(
        state_raw if state_raw else str(home / "dev-preview"))
    roots = [_canonical_path(p) for p in
             _split_env_list(os.environ.get("AITELIER_DEV_PREVIEW_AUTHORIZED_ROOTS", ""))]
    owners_db = os.environ.get("AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB") or \
        os.environ.get("GODOT_LIFECYCLE_DB") or str(home / "godot-control" / "owners.sqlite3")

    def _formal_path(raw, name: str) -> Path:
        text = str(raw)
        if not text.strip() or text.endswith("/") or "\x00" in text:
            raise PreviewError("config_invalid",
                               f"{name} must be a valid file path",
                               blocked_by="not_authorized")
        try:
            # Keep the lexical endpoint (e.g. owners.sqlite3 symlink) so
            # default sibling lock derivation matches the formal harness, while
            # resolving symlink/.. ancestors physically.
            p = _path_with_physical_parent(text)
            from .envelope import validate_no_symlink_ancestors
            validate_no_symlink_ancestors(p, include_self=False)
            try:
                st = os.stat(p)
            except FileNotFoundError:
                st = None
            if st is not None and not stat.S_ISREG(st.st_mode):
                raise PreviewError("config_invalid",
                                   f"{name} must be a regular file path",
                                   blocked_by="not_authorized")
        except PreviewError:
            raise
        except OSError as exc:
            raise PreviewError("config_invalid",
                               f"{name} is not a valid or safe path: "
                               f"{exc.strerror or exc}",
                               blocked_by="not_authorized") from exc
        return p

    deferred_refusal: PreviewError | None = None

    def _defer_preview_refusal(exc: PreviewError) -> None:
        nonlocal deferred_refusal
        if deferred_refusal is None:
            deferred_refusal = exc

    def _formal_path_or_defer(raw, name: str) -> Path:
        try:
            return _formal_path(raw, name)
        except PreviewError as exc:
            if not allow_invalid_preview:
                raise
            _defer_preview_refusal(exc)
            text = str(raw)
            if text.strip() and "\x00" not in text:
                try:
                    return _path_with_physical_parent(text)
                except (TypeError, ValueError, OSError):
                    pass
            return Path("/nonexistent-preview-formal-path")

    # State-root safety remains mandatory even for stop-safe config loading.
    try:
        from .envelope import validate_no_symlink_ancestors
        validate_no_symlink_ancestors(preview_ledger_path(state_root),
                                      include_self=False)
    except OSError as exc:
        raise PreviewError(
            "config_invalid",
            f"preview state root path is unsafe: {exc.strerror or exc}",
            blocked_by="not_authorized") from exc
    formal_owners_db = _formal_path_or_defer(
        owners_db, "AITELIER_DEV_PREVIEW_FORMAL_OWNERS_DB")
    explicit_lock = os.environ.get("AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK") or \
        os.environ.get("GODOT_DEPLOYMENT_LOCK")
    if explicit_lock:
        lock = explicit_lock
    else:
        try:
            lock = str(formal_owners_db.with_name("deployment-admission.lock"))
        except ValueError as exc:
            err = PreviewError(
                "config_invalid",
                "derived deployment lock path is invalid for formal ledger path",
                blocked_by="not_authorized")
            if not allow_invalid_preview:
                raise err from exc
            _defer_preview_refusal(err)
            lock = "/nonexistent-preview-deployment-admission.lock"
    explicit_render_lock = os.environ.get("GODOT_RENDER_EFFECT_LOCK")
    if explicit_render_lock:
        render_lock = explicit_render_lock
    else:
        try:
            render_lock = str(formal_owners_db.with_name("render-effect.lock"))
        except ValueError as exc:
            err = PreviewError(
                "config_invalid",
                "derived render-effect lock path is invalid for formal ledger path",
                blocked_by="not_authorized")
            if not allow_invalid_preview:
                raise err from exc
            _defer_preview_refusal(err)
            render_lock = "/nonexistent-preview-render-effect.lock"
    slots = _env_int("AITELIER_PREVIEW_SLOTS", 1)
    if slots < 1 or slots > 2:
        raise PreviewError(
            "invalid_slot_capacity",
            f"preview slot capacity must be 1..2, got {slots}",
            blocked_by="preview_render_slot")
    lease = _env_float("AITELIER_PREVIEW_LEASE_SEC", 30.0,
                       minimum=0.0, maximum=MAX_LEASE_SEC)
    if lease <= 0:
        raise PreviewError("config_invalid", "AITELIER_PREVIEW_LEASE_SEC must be > 0",
                           blocked_by="not_authorized")
    hb_default = min(5.0, lease / 3.0)
    heartbeat = _env_float("AITELIER_PREVIEW_HEARTBEAT_SEC", hb_default,
                           minimum=0.0, maximum=min(lease, MAX_LEASE_SEC))
    if heartbeat <= 0:
        raise PreviewError("config_invalid", "AITELIER_PREVIEW_HEARTBEAT_SEC must be > 0",
                           blocked_by="not_authorized")
    if heartbeat >= lease:
        raise PreviewError("config_invalid",
                           "AITELIER_PREVIEW_HEARTBEAT_SEC must be < lease",
                           blocked_by="not_authorized")
    queue_max = _env_int("AITELIER_PREVIEW_QUEUE_MAX", 4)
    if queue_max < 0 or queue_max > 64:
        raise PreviewError("config_invalid", "AITELIER_PREVIEW_QUEUE_MAX must be 0..64",
                           blocked_by="not_authorized")
    wait = _env_float("AITELIER_PREVIEW_QUEUE_WAIT_SEC", 10.0,
                      minimum=None, maximum=MAX_TIMEOUT_SEC)
    if wait <= 0:
        # Documented <= 0 semantics: disabled queue wait (immediate slot_busy).
        wait = 0.0
    action_timeout = _env_float("AITELIER_DEV_PREVIEW_ACTION_TIMEOUT_SEC", 30.0,
                                minimum=0.0, maximum=MAX_TIMEOUT_SEC)
    if action_timeout <= 0:
        raise PreviewError("config_invalid", "action timeout must be > 0",
                           blocked_by="not_authorized")
    import_timeout = _env_float("AITELIER_DEV_PREVIEW_IMPORT_TIMEOUT_SEC", 120.0,
                                minimum=0.0, maximum=MAX_TIMEOUT_SEC)
    if import_timeout <= 0:
        raise PreviewError("config_invalid", "import timeout must be > 0",
                           blocked_by="not_authorized")
    web_timeout = _env_float("AITELIER_DEV_PREVIEW_WEB_TIMEOUT_SEC", 180.0,
                             minimum=0.0, maximum=MAX_TIMEOUT_SEC)
    if web_timeout <= 0:
        raise PreviewError("config_invalid", "web timeout must be > 0",
                           blocked_by="not_authorized")
    slot_poll = _env_float("AITELIER_DEV_PREVIEW_SLOT_POLL_SEC", 0.1,
                           minimum=0.01, maximum=MAX_POLL_SEC)
    formal_poll = _env_float("AITELIER_DEV_PREVIEW_FORMAL_POLL_SEC", 0.25,
                             minimum=0.02, maximum=MAX_POLL_SEC)
    start_wait = _env_float("AITELIER_DEV_PREVIEW_START_WAIT_SEC", 15.0,
                            minimum=0.1, maximum=MAX_TIMEOUT_SEC)
    display_ready = _env_float("AITELIER_DEV_PREVIEW_DISPLAY_READY_SEC", 5.0,
                               minimum=0.0, maximum=MAX_POLL_SEC)
    stop_wait = _env_float("AITELIER_DEV_PREVIEW_STOP_WAIT_SEC", 5.0,
                           minimum=0.05, maximum=MAX_TIMEOUT_SEC)
    backend = (os.environ.get("AITELIER_DEV_PREVIEW_RENDER_BACKEND") or "cpu").strip().lower()
    if backend not in ("cpu", "gpu"):
        raise PreviewError("config_invalid",
                           "AITELIER_DEV_PREVIEW_RENDER_BACKEND must be cpu or gpu",
                           blocked_by="not_authorized")
    patterns = list(_split_env_list(os.environ.get("AITELIER_DEV_PREVIEW_SECRET_PATTERNS", "")))
    log_tail = _env_int("AITELIER_DEV_PREVIEW_LOG_TAIL_BYTES", DEFAULT_LOG_TAIL_BYTES)
    if log_tail < 0:
        raise PreviewError("config_invalid", "log tail bytes must be >= 0",
                           blocked_by="not_authorized")
    deployment_lock = _formal_path_or_defer(
        lock, "AITELIER_DEV_PREVIEW_DEPLOYMENT_LOCK")
    render_effect_lock = _formal_path_or_defer(
        render_lock, "GODOT_RENDER_EFFECT_LOCK")
    def _exec_value(raw: str | None, default: str) -> str:
        text = raw or default
        if os.path.isabs(text) or "/" in text or os.sep in text:
            return str(_canonical_path(text))
        return text
    export_templates_dir = str(_path_with_physical_parent(
        os.environ.get("AITELIER_DEV_PREVIEW_EXPORT_TEMPLATES_DIR")
        or "/tmp/godot-home/.local/share/godot/export_templates"))
    try:
        validate_preview_ledger_isolation(
            state_root, formal_owners_db, deployment_lock, render_effect_lock)
    except PreviewError as exc:
        if not allow_invalid_preview:
            raise
        _defer_preview_refusal(exc)
    return Config(
        state_root=state_root,
        authorized_roots=roots,
        worker_id=worker_id,
        owner=owner,
        attempt_id=attempt_id,
        project_id=project_id,
        formal_owners_db=formal_owners_db,
        deployment_lock=deployment_lock,
        render_effect_lock=render_effect_lock,
        preview_isolation_refusal=deferred_refusal,
        godot_bin=_exec_value(os.environ.get("GODOT_BIN"), "godot"),
        xvfb_bin=_exec_value(os.environ.get("AITELIER_DEV_PREVIEW_XVFB_BIN"), "Xvfb"),
        engine_image_digest=(os.environ.get("AITELIER_DEV_PREVIEW_ENGINE_IMAGE_DIGEST") or None),
        secret_patterns=patterns,
        slots=slots,
        lease_sec=lease,
        heartbeat_sec=heartbeat,
        queue_max=queue_max,
        queue_wait_sec=wait,
        slot_poll_sec=slot_poll,
        formal_poll_sec=formal_poll,
        action_timeout_sec=action_timeout,
        import_timeout_sec=import_timeout,
        web_timeout_sec=web_timeout,
        start_wait_sec=start_wait,
        display_ready_sec=display_ready,
        stop_wait_sec=stop_wait,
        resolution=os.environ.get("AITELIER_DEV_PREVIEW_RES") or "1280x720",
        render_backend=backend,
        log_tail_bytes=log_tail,
        action_max=max(1, _env_int("AITELIER_DEV_PREVIEW_ACTION_MAX", DEFAULT_ACTION_MAX)),
        export_templates_dir=export_templates_dir,
    )
