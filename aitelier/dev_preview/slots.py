"""Preview slot ledger/fence, own-process identity, formal-demand observation.

The preview slot pool lives in its own SQLite ledger and flock under the
preview state root (``preview-slots.sqlite3`` / ``preview-slots.lock``).  It is
never a row of the formal ``owners.sqlite3`` and never takes a formal lock;
formal demand is observed read-only and fail-closed.
"""
from __future__ import annotations

import fcntl
import math
import os
import select
import signal
import sqlite3
import stat
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from .config import (Config, MAX_LEASE_SEC, MAX_TIMEOUT_SEC, PreviewError,
                     validate_preview_ledger_isolation)
from .envelope import (open_private_lock_file, utc_iso,
                       validate_no_symlink_ancestors, write_private_dir)


def _safe_iso(value) -> str | None:
    if value is None:
        return None
    try:
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None
        return utc_iso(float(value))
    except (ValueError, OverflowError, OSError):
        return None


def _validate_lease_bounds(cfg) -> None:
    lease = cfg.lease_sec
    if not isinstance(lease, (int, float)) or isinstance(lease, bool) or \
            not math.isfinite(float(lease)) or not (0 < float(lease) <= MAX_LEASE_SEC):
        raise PreviewError("config_invalid",
                           f"lease must be finite in (0, {MAX_LEASE_SEC}]",
                           blocked_by="not_authorized")
    hb = getattr(cfg, "heartbeat_sec", None)
    if hb is not None:
        if not isinstance(hb, (int, float)) or isinstance(hb, bool) or \
                not math.isfinite(float(hb)) or not (0 < float(hb) < float(lease)):
            raise PreviewError("config_invalid",
                               "heartbeat must be finite and strictly < lease",
                               blocked_by="not_authorized")
    slots = cfg.slots
    if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1 or slots > 2:
        raise PreviewError("invalid_slot_capacity",
                           f"preview slot capacity must be 1..2, got {slots}",
                           blocked_by="preview_render_slot")


class FormalPark(Exception):
    """Formal render/deployment demand is present; caller must park."""

    def __init__(self, formal: dict, *, waited_sec: float = 0.0,
                 wait_timeout_sec: float = 0.0):
        super().__init__(formal.get("detail") or "formal demand present")
        self.formal = formal
        self.waited_sec = waited_sec
        self.wait_timeout_sec = wait_timeout_sec


class CancelToken:
    """Caller cancel observed via SIGINT/SIGTERM or a closed stdin pipe."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._thread: threading.Thread | None = None
        self._installed = False

    def install(self) -> None:
        if self._installed:
            return
        self._installed = True
        def handler(_signum, _frame):
            self._event.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        try:
            st = os.fstat(0)
        except OSError:
            return
        if stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
            self._thread = threading.Thread(target=self._watch_stdin, daemon=True)
            self._thread.start()

    def _watch_stdin(self) -> None:
        while not self._event.is_set():
            try:
                readable, _, _ = select.select([0], [], [], 0.1)
                if readable:
                    data = os.read(0, 1)
                    if data == b"":
                        self._event.set()
                        return
            except (OSError, ValueError):
                return

    def is_set(self) -> bool:
        return self._event.is_set()


# ── own-process identity ────────────────────────────────────────────────────
def boot_id() -> str:
    """Kernel boot id, or '' when unreadable (never a shared 'unknown' value)."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def proc_identity(pid: int) -> dict | None:
    """(state, start_ticks) from /proc/<pid>/stat, or None when unreadable."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return None
    try:
        tail = raw[raw.rindex(")") + 2:].split()
        return {"state": tail[0], "start_ticks": tail[19]}
    except (ValueError, IndexError):
        return None


def live_process_identity() -> dict:
    me = os.getpid()
    info = proc_identity(me)
    return {
        "boot_id": boot_id(),
        "pid": me,
        "process_start_ticks": info["start_ticks"] if info else None,
    }


def recorded_process_status(pid: int | None, start_ticks: str | None,
                            row_boot: str | None) -> str:
    """Classify a recorded process: 'live' (same identity), 'gone', 'unknown'.

    'gone' (the only status that permits lease reclamation) requires the SAME
    non-empty kernel boot id plus the recorded pid/start identity being absent.
    Two unavailable boot ids are both unprovable, never equal evidence.
    """
    current = boot_id()
    if not row_boot or not current or row_boot != current or row_boot == "unknown":
        return "unknown"
    if not isinstance(pid, int) or pid <= 0 or pid == 1 or pid == os.getpid() or \
            not isinstance(start_ticks, str) or not start_ticks:
        return "unknown"
    try:
        exists = os.path.exists(f"/proc/{pid}")
    except OSError:
        return "unknown"
    if not exists:
        return "gone"
    info = proc_identity(pid)
    if info is None:
        if not os.path.exists(f"/proc/{pid}"):
            return "gone"
        return "unknown"
    if info["state"] == "Z":
        return "gone"
    if info["start_ticks"] == start_ticks:
        return "live"
    return "gone"


# ── formal demand (read-only, fail-closed) ──────────────────────────────────
def check_formal_demand(cfg: Config) -> dict:
    out = {
        "formal_demand": False,
        "blocked_by": None,
        "formal_render_owner_active": False,
        "deployment_fence_held": False,
        "owners_ledger_readable": False,
        "deployment_fence_readable": False,
        "owner_id": None,
        "owner_kind": None,
        "detail": "",
        "checked_utc": utc_iso(None),
    }
    reasons: list[str] = []
    db = cfg.formal_owners_db
    try:
        validate_no_symlink_ancestors(db, include_self=False)
        st = os.stat(db)
    except OSError:
        st = None
    if st is None or not stat.S_ISREG(st.st_mode):
        reasons.append("formal owners ledger missing or unreadable (fail-closed)")
        out["detail"] = reasons[0]
    else:
        conn = None
        try:
            uri = "file:" + urllib.parse.quote(str(db)) + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM render_owners WHERE resource='render' "
                "AND status IN ('active','owner_lost') "
                "ORDER BY generation DESC LIMIT 1").fetchone()
            out["owners_ledger_readable"] = True
            if row is not None:
                out["formal_render_owner_active"] = True
                out["owner_id"] = row["owner_id"]
                out["owner_kind"] = row["status"]
                reasons.append(
                    f"formal render owner {row['owner_id']} is {row['status']}")
        except sqlite3.Error as exc:
            reasons.append(f"formal owners ledger unreadable (fail-closed): {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    lock = cfg.deployment_lock
    try:
        validate_no_symlink_ancestors(lock, include_self=False)
        lst = os.stat(lock)
    except OSError:
        lst = None
    if lst is None or not stat.S_ISREG(lst.st_mode):
        reasons.append("deployment-admission fence missing or unreadable (fail-closed)")
    else:
        fd = None
        try:
            # The formal harness opens the lexical lock endpoint, following an
            # endpoint symlink while ancestor symlinks stay refused.
            fd = os.open(str(lock), os.O_RDONLY | os.O_CLOEXEC)
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or \
                    (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                raise OSError("deployment fence changed while opening")
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                out["deployment_fence_held"] = True
                out["deployment_fence_readable"] = True
                reasons.append("deployment-admission fence is held")
            else:
                out["deployment_fence_readable"] = True
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        except OSError as exc:
            reasons.append(f"deployment-admission fence unreadable (fail-closed): {exc}")
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    out["formal_demand"] = bool(reasons)
    if out["formal_render_owner_active"] or not out["owners_ledger_readable"]:
        out["blocked_by"] = "formal_render_owner"
    elif out["deployment_fence_held"] or not out["deployment_fence_readable"]:
        out["blocked_by"] = "deployment_fence"
    out["detail"] = "; ".join(reasons)[:512]
    return out


# ── SQLite slot ledger ──────────────────────────────────────────────────────
_SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    slot_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    owner_id TEXT,
    worker_id TEXT,
    session_id TEXT,
    pid INTEGER,
    boot_id TEXT,
    process_start_ticks TEXT,
    lease_expires_at REAL,
    heartbeat_at REAL,
    generation INTEGER,
    reason TEXT,
    operation_id TEXT,
    action TEXT,
    started_at REAL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    waiter_id TEXT UNIQUE NOT NULL,
    session_id TEXT,
    owner_id TEXT,
    worker_id TEXT,
    action TEXT,
    created_at REAL,
    expires_at REAL
);
"""


def _has_formal_owners_table(conn: sqlite3.Connection) -> bool:
    """SQLite table identifiers are case-insensitive; detect any casing."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    for row in rows:
        name = row[0]
        if isinstance(name, str) and name.casefold() == "render_owners":
            return True
    return False


_SLOTS_REQUIRED_COLUMNS = frozenset({
    "slot_id", "status", "owner_id", "worker_id", "session_id", "pid",
    "boot_id", "process_start_ticks", "lease_expires_at", "heartbeat_at",
    "generation", "reason", "operation_id", "action", "started_at",
    "ended_at",
})
_QUEUE_REQUIRED_COLUMNS = frozenset({
    "id", "waiter_id", "session_id", "owner_id", "worker_id", "action",
    "created_at", "expires_at",
})


def _validate_preview_ledger_schema(conn: sqlite3.Connection) -> None:
    """Require the full preview slots/queue schema before trusting rows."""
    for table, required in (("slots", _SLOTS_REQUIRED_COLUMNS),
                            ("queue", _QUEUE_REQUIRED_COLUMNS)):
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        columns = {str(r[1]).casefold() for r in rows if len(r) > 1}
        missing = sorted(required - columns)
        if missing:
            raise PreviewError(
                "ledger_schema_invalid",
                f"preview slot ledger schema is incompatible: table {table} "
                f"missing required column(s): {', '.join(missing[:8])}",
                status="failed", blocked_by="preview_render_slot")


class SlotLedger:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _validate_ledger_isolation(self) -> None:
        validate_preview_ledger_isolation(
            self.cfg.state_root,
            getattr(self.cfg, "formal_owners_db", None),
            getattr(self.cfg, "deployment_lock", None),
            getattr(self.cfg, "render_effect_lock", None),
            fence_path=Path(self.cfg.fence_path),
            ledger_path=Path(self.cfg.ledger_path))

    def _ensure_root(self) -> None:
        self._validate_ledger_isolation()
        write_private_dir(self.cfg.state_root)

    def _reject_formal_owners_schema_file(self) -> None:
        """Read-only schema check before any rw open/chmod of the ledger."""
        ledger = Path(self.cfg.ledger_path)
        try:
            lst = os.lstat(ledger)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise PreviewError(
                "config_invalid",
                f"preview slot ledger path is unsafe: {exc.strerror or exc}",
                blocked_by="not_authorized") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or \
                lst.st_nlink != 1:
            raise PreviewError(
                "config_invalid",
                "preview slot ledger path must be a private regular file",
                blocked_by="not_authorized")
        if lst.st_size == 0:
            return
        uri = "file:" + urllib.parse.quote(str(ledger)) + "?mode=ro"
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            if _has_formal_owners_table(conn):
                raise PreviewError(
                    "config_invalid",
                    "preview slot ledger contains formal render_owners table; refusing alias",
                    blocked_by="not_authorized")
        except PreviewError:
            raise
        except sqlite3.Error as exc:
            raise PreviewError(
                "config_invalid",
                f"preview slot ledger is not a valid SQLite database: {exc}",
                blocked_by="not_authorized") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _prepare_ledger_file(self) -> None:
        ledger = Path(self.cfg.ledger_path)
        try:
            lst = os.lstat(ledger)
        except FileNotFoundError:
            lst = None
        except OSError as exc:
            raise PreviewError(
                "config_invalid",
                f"preview slot ledger path is unsafe: {exc.strerror or exc}",
                blocked_by="not_authorized") from exc
        if lst is not None:
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                raise PreviewError(
                    "config_invalid",
                    "preview slot ledger path must be a private regular file",
                    blocked_by="not_authorized")
            if lst.st_nlink != 1:
                raise PreviewError(
                    "config_invalid",
                    "hard-linked preview slot ledger refused",
                    blocked_by="not_authorized")
            try:
                fd = os.open(str(ledger),
                             os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError as exc:
                raise PreviewError(
                    "config_invalid",
                    f"preview slot ledger open refused: {exc.strerror or exc}",
                    blocked_by="not_authorized") from exc
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode) or \
                        (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                    raise PreviewError(
                        "config_invalid",
                        "preview slot ledger changed while opening",
                        blocked_by="not_authorized")
                os.fchmod(fd, 0o600)
            except PreviewError:
                raise
            except OSError as exc:
                raise PreviewError(
                    "config_invalid",
                    f"preview slot ledger validation failed: {exc.strerror or exc}",
                    blocked_by="not_authorized") from exc
            finally:
                os.close(fd)
            return
        try:
            fd = os.open(str(ledger),
                         os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                         os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise PreviewError(
                "config_invalid",
                f"preview slot ledger create refused: {exc.strerror or exc}",
                blocked_by="not_authorized") from exc
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._validate_ledger_isolation()
        self._reject_formal_owners_schema_file()
        self._prepare_ledger_file()
        try:
            conn = sqlite3.connect(self.cfg.ledger_path, timeout=5.0)
        except sqlite3.Error as exc:
            raise PreviewError(
                "config_invalid",
                f"preview slot ledger connect failed: {exc}",
                blocked_by="not_authorized") from exc
        conn.row_factory = sqlite3.Row
        return conn

    def _fence(self):
        ledger = self

        class _Fence:
            def __enter__(self_inner):
                ledger._ensure_root()
                fd = open_private_lock_file(ledger.cfg.fence_path)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self_inner.fd = fd
                return self_inner

            def __exit__(self_inner, *_exc):
                try:
                    fcntl.flock(self_inner.fd, fcntl.LOCK_UN)
                finally:
                    os.close(self_inner.fd)
                return False

        return _Fence()

    def _init_locked(self, conn: sqlite3.Connection) -> None:
        # Never create preview tables in a DB that already carries the formal
        # owners ledger schema (alias/identity safety even via hardlinks/binds).
        if _has_formal_owners_table(conn):
            raise PreviewError(
                "config_invalid",
                "preview slot ledger contains formal render_owners table; refusing alias",
                blocked_by="not_authorized")
        conn.executescript(_SCHEMA)

    @staticmethod
    def _valid_future_lease(lease, now: float) -> bool:
        return (isinstance(lease, (int, float)) and
                not isinstance(lease, bool) and
                math.isfinite(float(lease)) and
                now < float(lease) <= now + MAX_LEASE_SEC)

    def _expire_active_row_locked(self, conn: sqlite3.Connection, row,
                                  now: float) -> bool:
        """Transition an expired active row truthfully; never renew/complete it."""
        if self._valid_future_lease(row["lease_expires_at"], now):
            return False
        status = recorded_process_status(row["pid"], row["process_start_ticks"],
                                         row["boot_id"])
        if status == "gone":
            conn.execute(
                "UPDATE slots SET status='released', reason=?, ended_at=?, "
                "lease_expires_at=? WHERE slot_id=? AND status='active'",
                ("lease_expired_owner_gone", now, now, row["slot_id"]))
        else:
            conn.execute(
                "UPDATE slots SET status='owner_lost', reason=?, ended_at=?, "
                "lease_expires_at=? WHERE slot_id=? AND status='active'",
                ("lease_expired_owner_live" if status == "live"
                 else "lease_expired_owner_unknown", now, now, row["slot_id"]))
        conn.commit()
        return True

    def _reap_locked(self, conn: sqlite3.Connection, now: float) -> None:
        rows = conn.execute("SELECT * FROM slots WHERE status='active'").fetchall()
        for row in rows:
            self._expire_active_row_locked(conn, row, now)

    def _claim_locked(self, conn: sqlite3.Connection, slot_id: int, cfg: Config,
                      session_id: str, generation: int, owner_id: str,
                      operation_id: str, action: str, now: float) -> dict:
        _validate_lease_bounds(cfg)
        if not math.isfinite(now) or now > 1e12:
            raise PreviewError("config_invalid", "invalid clock value for lease",
                               blocked_by="not_authorized")
        me = live_process_identity()
        lease_expires = now + float(cfg.lease_sec)
        if not math.isfinite(lease_expires) or lease_expires > now + MAX_LEASE_SEC:
            raise PreviewError("config_invalid", "lease expiry must be finite bounded",
                               blocked_by="not_authorized")
        # Compute timestamp before inserting the row so a conversion error can
        # never commit an active row with an unusable permanent expiry.
        lease_expires_utc = utc_iso(lease_expires)
        row = {
            "slot_id": slot_id, "status": "active", "owner_id": owner_id,
            "worker_id": cfg.worker_id, "session_id": session_id,
            "pid": me["pid"], "boot_id": me["boot_id"],
            "process_start_ticks": me["process_start_ticks"],
            "lease_expires_at": lease_expires, "heartbeat_at": now,
            "generation": generation, "reason": None, "operation_id": operation_id,
            "action": action, "started_at": now, "ended_at": None,
        }
        conn.execute(
            "INSERT INTO slots (slot_id,status,owner_id,worker_id,session_id,pid,"
            "boot_id,process_start_ticks,lease_expires_at,heartbeat_at,generation,"
            "reason,operation_id,action,started_at,ended_at) "
            "VALUES (:slot_id,:status,:owner_id,:worker_id,:session_id,:pid,:boot_id,"
            ":process_start_ticks,:lease_expires_at,:heartbeat_at,:generation,"
            ":reason,:operation_id,:action,:started_at,:ended_at) "
            "ON CONFLICT(slot_id) DO UPDATE SET status=excluded.status,"
            "owner_id=excluded.owner_id,worker_id=excluded.worker_id,"
            "session_id=excluded.session_id,pid=excluded.pid,boot_id=excluded.boot_id,"
            "process_start_ticks=excluded.process_start_ticks,"
            "lease_expires_at=excluded.lease_expires_at,heartbeat_at=excluded.heartbeat_at,"
            "generation=excluded.generation,reason=excluded.reason,"
            "operation_id=excluded.operation_id,action=excluded.action,"
            "started_at=excluded.started_at,ended_at=NULL", row)
        conn.commit()
        return {
            "slot_id": slot_id, "slot_capacity": cfg.slots, "backend": "cpu",
            "lease_expires_utc": lease_expires_utc,
            "queue_position": None, "owner_id": owner_id,
            "operation_id": operation_id, "lease_expires_at": lease_expires,
            "action": action, "generation": generation,
            "session_id": session_id, "worker_id": cfg.worker_id,
            "boot_id": me["boot_id"],
            "process_start_ticks": me["process_start_ticks"],
            "pid": me["pid"],
        }

    def _owner_lost_refusal(self, rows: list, timeout: float) -> PreviewError:
        ids = [r["owner_id"] or r["operation_id"] or f"slot-{r['slot_id']}" for r in rows]
        detail = (f"preview slot owner {ids[0]} needs reconciliation "
                  f"({rows[0]['reason'] or 'expired owner identity not proven gone'}); "
                  "refusing without killing an unknown or live process")
        return PreviewError(
            "owner_lost_requires_reconciliation", detail,
            blocked_by="owner_lost_requires_reconciliation",
            owner_kind="owner_lost", owner_id=ids[0], blocking_owner_ids=ids,
            queue_allowed=False, wait_timeout_sec=timeout,
            needs_reconciliation=True)

    def _prune_queue_locked(self, conn: sqlite3.Connection, now: float) -> int:
        """Reap expired, NULL or non-finite/out-of-range queue rows."""
        cur = conn.execute(
            "DELETE FROM queue WHERE expires_at IS NULL OR expires_at <= ? "
            "OR expires_at > ? OR expires_at != expires_at",
            (now, now + MAX_TIMEOUT_SEC))
        if cur.rowcount:
            conn.commit()
        return cur.rowcount

    def _queue_timeout_refusal(self, active: list, timeout: float,
                               elapsed: float) -> PreviewError:
        active_owners = [r["owner_id"] for r in active]
        return PreviewError(
            "queue_timeout",
            "preview slot wait timed out before a slot freed",
            blocked_by="preview_queue_timeout",
            error="preview slot wait timed out",
            owner_kind="active",
            owner_id=active[0]["owner_id"] if active else None,
            blocking_owner_ids=active_owners,
            queue_allowed=True, waited_sec=elapsed,
            wait_timeout_sec=timeout)

    def acquire(self, *, session_id: str, generation: int, action: str,
                timeout: float | None, cancel_check, formal_check,
                operation_id: str | None = None) -> dict:
        cfg = self.cfg
        _validate_lease_bounds(cfg)
        try:
            timeout = cfg.queue_wait_sec if timeout is None else float(timeout)
        except (TypeError, ValueError) as exc:
            raise PreviewError(
                "invalid_argument", "timeout must be finite",
                blocked_by="not_authorized", status="refused", exit_code=2) from exc
        if not math.isfinite(timeout) or timeout > MAX_TIMEOUT_SEC:
            raise PreviewError(
                "invalid_argument",
                f"timeout must be finite and <= {int(MAX_TIMEOUT_SEC)}",
                blocked_by="not_authorized", status="refused", exit_code=2)
        if not isinstance(cfg.queue_max, int) or cfg.queue_max < 0 or cfg.queue_max > 64:
            raise PreviewError("config_invalid", "queue_max must be 0..64",
                               blocked_by="not_authorized")
        operation_id = operation_id or ("preview-op-" + uuid.uuid4().hex[:16])
        owner_id = f"dp-slot-{uuid.uuid4().hex[:16]}"
        waiter_id = f"dp-wait-{uuid.uuid4().hex[:16]}"
        my_expires_at: float | None = None
        start = time.monotonic()

        # Immediate admission attempt / enqueue under the fence.  A queued
        # (unexpired) waiter always has priority over a new arrival, even when
        # a slot is free right now: new arrivals enqueue behind it FIFO.
        with self._fence():
            conn = self._connect()
            try:
                self._init_locked(conn)
                now = time.time()
                self._prune_queue_locked(conn, now)
                self._reap_locked(conn, now)
                lost = conn.execute(
                    "SELECT * FROM slots WHERE status='owner_lost'").fetchall()
                if lost:
                    raise self._owner_lost_refusal(lost, timeout)
                active = conn.execute(
                    "SELECT * FROM slots WHERE status='active' ORDER BY slot_id").fetchall()
                queued = conn.execute(
                    "SELECT * FROM queue ORDER BY id").fetchall()
                used = {r["slot_id"] for r in active}
                free = [sid for sid in range(1, cfg.slots + 1) if sid not in used]
                if free and not queued:
                    if cancel_check():
                        raise PreviewError(
                            "cancelled",
                            "cancelled/not rendered; request cancelled before slot claim",
                            blocked_by="cancelled", status="refused",
                            error="preview request cancelled", waited_sec=0.0,
                            wait_timeout_sec=timeout, exit_code=130)
                    return self._claim_locked(conn, free[0], cfg, session_id, generation,
                                              owner_id, operation_id, action, now)
                active_owners = [r["owner_id"] for r in active]
                queued_owners = [r["owner_id"] for r in queued]
                blocking = active_owners + queued_owners
                first_owner = blocking[0] if blocking else None
                if timeout <= 0:
                    detail = ("queued preview waiters are ahead and queuing is disabled"
                              if free else
                              "all preview slots are active and queuing is disabled")
                    raise PreviewError(
                        "slot_busy", detail,
                        blocked_by="preview_render_slot", error="preview slot exists",
                        owner_kind="active", owner_id=first_owner,
                        blocking_owner_ids=blocking, queue_allowed=False,
                        waited_sec=0.0, wait_timeout_sec=timeout)
                if len(queued) >= cfg.queue_max:
                    raise PreviewError(
                        "preview_queue_full", "bounded preview queue is full",
                        blocked_by="preview_queue_full", error="preview queue full",
                        owner_kind="active", owner_id=first_owner,
                        blocking_owner_ids=blocking, queue_allowed=False,
                        waited_sec=0.0, wait_timeout_sec=timeout)
                expires_at = now + timeout
                if not math.isfinite(expires_at) or \
                        expires_at > now + MAX_TIMEOUT_SEC:
                    raise PreviewError(
                        "invalid_argument", "queue expiry must be finite bounded",
                        blocked_by="not_authorized", status="refused", exit_code=2)
                my_expires_at = expires_at
                conn.execute(
                    "INSERT INTO queue (waiter_id,session_id,owner_id,worker_id,action,"
                    "created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
                    (waiter_id, session_id, owner_id, cfg.worker_id, action,
                     now, expires_at))
                conn.commit()
            finally:
                conn.close()

        # Queued wait: poll own cancel, formal demand, queue fairness/expiry.
        while True:
            elapsed = time.monotonic() - start
            if cancel_check():
                self._drop_waiter(waiter_id)
                raise PreviewError(
                    "cancelled",
                    "cancelled/not rendered; queued request left no slot row",
                    blocked_by="cancelled", status="refused",
                    error="preview request cancelled", waited_sec=elapsed,
                    wait_timeout_sec=timeout, exit_code=130)
            formal = formal_check()
            if formal.get("formal_demand"):
                self._drop_waiter(waiter_id)
                raise FormalPark(formal, waited_sec=elapsed, wait_timeout_sec=timeout)
            with self._fence():
                conn = self._connect()
                try:
                    self._init_locked(conn)
                    now = time.time()
                    elapsed = time.monotonic() - start
                    if cancel_check():
                        conn.execute("DELETE FROM queue WHERE waiter_id=?",
                                     (waiter_id,))
                        conn.commit()
                        raise PreviewError(
                            "cancelled",
                            "cancelled/not rendered; queued request cancelled "
                            "while waiting for the slot",
                            blocked_by="cancelled", status="refused",
                            error="preview request cancelled", waited_sec=elapsed,
                            wait_timeout_sec=timeout, exit_code=130)
                    # Expired rows (including a crashed/SIGKILLed waiter's) are
                    # reaped here so they can never consume queue capacity or
                    # block later waiters through MIN(id) forever.
                    self._prune_queue_locked(conn, now)
                    own = conn.execute("SELECT * FROM queue WHERE waiter_id=?",
                                       (waiter_id,)).fetchone()
                    if own is None:
                        active = conn.execute(
                            "SELECT * FROM slots WHERE status='active' "
                            "ORDER BY slot_id").fetchall()
                        expired_self = (my_expires_at is not None and
                                        now >= my_expires_at)
                        if elapsed >= timeout or expired_self:
                            raise self._queue_timeout_refusal(active, timeout, elapsed)
                        raise PreviewError(
                            "cancelled",
                            "cancelled/not rendered; queued request left no slot row",
                            blocked_by="cancelled", status="refused",
                            error="preview request cancelled", waited_sec=elapsed,
                            wait_timeout_sec=timeout, exit_code=130)
                    if elapsed >= timeout:
                        conn.execute("DELETE FROM queue WHERE waiter_id=?", (waiter_id,))
                        conn.commit()
                        active = conn.execute(
                            "SELECT * FROM slots WHERE status='active' "
                            "ORDER BY slot_id").fetchall()
                        raise self._queue_timeout_refusal(active, timeout, elapsed)
                    self._reap_locked(conn, now)
                    lost = conn.execute(
                        "SELECT * FROM slots WHERE status='owner_lost'").fetchall()
                    if lost:
                        conn.execute("DELETE FROM queue WHERE waiter_id=?", (waiter_id,))
                        conn.commit()
                        raise self._owner_lost_refusal(lost, timeout)
                    active = conn.execute(
                        "SELECT * FROM slots WHERE status='active' ORDER BY slot_id").fetchall()
                    used = {r["slot_id"] for r in active}
                    free = [sid for sid in range(1, cfg.slots + 1) if sid not in used]
                    first = conn.execute(
                        "SELECT MIN(id) AS m FROM queue").fetchone()["m"]
                    if free and first == own["id"]:
                        if cancel_check():
                            conn.execute("DELETE FROM queue WHERE waiter_id=?",
                                         (waiter_id,))
                            conn.commit()
                            raise PreviewError(
                                "cancelled",
                                "cancelled/not rendered; queued request cancelled "
                                "before claiming the slot",
                                blocked_by="cancelled", status="refused",
                                error="preview request cancelled", waited_sec=elapsed,
                                wait_timeout_sec=timeout, exit_code=130)
                        conn.execute("DELETE FROM queue WHERE waiter_id=?", (waiter_id,))
                        lease = self._claim_locked(conn, free[0], cfg, session_id,
                                                   generation, owner_id, operation_id,
                                                   action, now)
                        lease["queue_position"] = 1
                        return lease
                    conn.commit()
                finally:
                    conn.close()
            time.sleep(cfg.slot_poll_sec)

    def _drop_waiter(self, waiter_id: str) -> None:
        with self._fence():
            conn = self._connect()
            try:
                self._init_locked(conn)
                conn.execute("DELETE FROM queue WHERE waiter_id=?", (waiter_id,))
                conn.commit()
            finally:
                conn.close()

    def _select_own_active_locked(self, conn: sqlite3.Connection, lease: dict):
        return conn.execute(
            "SELECT * FROM slots WHERE slot_id=? AND status='active' "
            "AND owner_id=? AND session_id=? AND generation=?",
            (lease.get("slot_id"), lease.get("owner_id"),
             lease.get("session_id"), lease.get("generation"))).fetchone()

    def lease_owned(self, lease: dict) -> bool:
        """True only while this exact lease owner still holds an unexpired row."""
        if not isinstance(lease, dict):
            return False
        try:
            with self._fence():
                conn = self._connect()
                try:
                    self._init_locked(conn)
                    row = self._select_own_active_locked(conn, lease)
                    if row is None:
                        return False
                    now = time.time()
                    if self._expire_active_row_locked(conn, row, now):
                        return False
                    return True
                finally:
                    conn.close()
        except (OSError, sqlite3.Error, PreviewError, ValueError, OverflowError):
            return False

    def heartbeat(self, lease: dict) -> bool:
        _validate_lease_bounds(self.cfg)
        with self._fence():
            # Sample the clock only after acquiring the fence: time spent
            # waiting here must count against lease expiry.
            now = time.time()
            conn = self._connect()
            try:
                self._init_locked(conn)
                row = self._select_own_active_locked(conn, lease)
                if row is None:
                    return False
                if self._expire_active_row_locked(conn, row, now):
                    # Expired: never renew; live/unknown holders are owner_lost.
                    return False
                lease_expires = now + float(self.cfg.lease_sec)
                if not math.isfinite(lease_expires) or \
                        lease_expires > now + MAX_LEASE_SEC:
                    raise PreviewError(
                        "config_invalid", "lease expiry must be finite bounded",
                        blocked_by="not_authorized")
                lease_expires_utc = utc_iso(lease_expires)
                cur = conn.execute(
                    "UPDATE slots SET heartbeat_at=?, lease_expires_at=? "
                    "WHERE slot_id=? AND owner_id=? AND session_id=? AND "
                    "generation=? AND status='active'",
                    (now, lease_expires, lease["slot_id"], lease["owner_id"],
                     lease.get("session_id"), lease.get("generation")))
                conn.commit()
                owned = cur.rowcount > 0
            finally:
                conn.close()
        if owned:
            lease["lease_expires_at"] = lease_expires
            lease["lease_expires_utc"] = lease_expires_utc
        return owned

    def release_checked(self, lease: dict, reason: str,
                        cancel_check=None) -> dict:
        """Atomically verify ownership/unexpired state and settle the row.

        Runs under the slot fence, samples the clock inside the fence, and
        returns the settled outcome: ``completed`` is True only when this exact
        owned, unexpired lease was transitioned to ``released`` with ``reason``.
        An expired owned row is settled truthfully to ``owner_lost`` (or
        ``lease_expired_owner_gone``) and reported as not completed. If
        ``cancel_check`` is set inside the fence (explicitly or on the lease),
        the row is settled as ``cancelled/not rendered`` instead of completed.
        """
        outcome = {"settled": False, "completed": False, "cancelled": False,
                   "status": None, "reason": None, "owner_lost": False}
        if cancel_check is None and isinstance(lease, dict):
            cancel_check = lease.get("_cancel_check")
        with self._fence():
            now = time.time()
            conn = self._connect()
            try:
                self._init_locked(conn)
                row = self._select_own_active_locked(conn, lease)
                if row is None:
                    return outcome
                if self._expire_active_row_locked(conn, row, now):
                    cur = conn.execute(
                        "SELECT status, reason FROM slots WHERE slot_id=? AND "
                        "owner_id=? AND session_id=? AND generation=?",
                        (lease["slot_id"], lease["owner_id"],
                         lease.get("session_id"), lease.get("generation"))).fetchone()
                    if cur is not None:
                        outcome.update({
                            "settled": True,
                            "completed": False,
                            "cancelled": False,
                            "status": cur["status"],
                            "reason": cur["reason"],
                            "owner_lost": cur["status"] == "owner_lost",
                        })
                    return outcome
                cancelled = False
                if cancel_check is not None:
                    try:
                        cancelled = bool(cancel_check())
                    except Exception:
                        cancelled = True
                settle_reason = "cancelled/not rendered" if cancelled else reason
                cur = conn.execute(
                    "UPDATE slots SET status='released', reason=?, ended_at=?, "
                    "lease_expires_at=? WHERE slot_id=? AND owner_id=? AND "
                    "session_id=? AND generation=? AND status='active'",
                    (settle_reason, now, now, lease["slot_id"],
                     lease["owner_id"], lease.get("session_id"),
                     lease.get("generation")))
                if cur.rowcount != 1:
                    conn.rollback()
                    return outcome
                conn.commit()
                outcome.update({"settled": True,
                                "completed": (settle_reason == "completed" and
                                              not cancelled),
                                "cancelled": cancelled,
                                "status": "released",
                                "reason": settle_reason,
                                "owner_lost": False})
                return outcome
            finally:
                conn.close()

    def release(self, lease: dict, reason: str, cancel_check=None) -> bool:
        """Checked release returning True only if settled as requested."""
        if isinstance(lease, dict):
            lease.pop("_settlement", None)
            if cancel_check is not None:
                lease["_cancel_check"] = cancel_check
        try:
            out = self.release_checked(lease, reason)
        except (OSError, sqlite3.Error, PreviewError, ValueError, OverflowError):
            return False
        if isinstance(lease, dict) and isinstance(out, dict):
            lease["_settlement"] = out
        return bool(out.get("settled") and out.get("status") == "released" and
                    out.get("reason") == reason)

    def release_session_slots(self, session_id: str, reason: str) -> int:
        self._validate_ledger_isolation()
        self._reject_formal_owners_schema_file()
        if not self.cfg.ledger_path.exists():
            return 0
        with self._fence():
            now = time.time()
            conn = self._connect()
            try:
                self._init_locked(conn)
                rows = conn.execute(
                    "SELECT * FROM slots WHERE status='active' AND session_id=?",
                    (session_id,)).fetchall()
                released = 0
                for row in rows:
                    if self._expire_active_row_locked(conn, row, now):
                        # Expired active rows settle truthfully (owner_lost or
                        # lease_expired_owner_gone), never plain released.
                        continue
                    cur = conn.execute(
                        "UPDATE slots SET status='released', reason=?, ended_at=?, "
                        "lease_expires_at=? WHERE slot_id=? AND status='active' "
                        "AND session_id=?",
                        (reason, now, now, row["slot_id"], session_id))
                    released += cur.rowcount
                conn.commit()
                return released
            finally:
                conn.close()

    def clear_session_queue(self, session_id: str) -> None:
        self._validate_ledger_isolation()
        self._reject_formal_owners_schema_file()
        if not self.cfg.ledger_path.exists():
            return
        with self._fence():
            conn = self._connect()
            try:
                self._init_locked(conn)
                conn.execute("DELETE FROM queue WHERE session_id=?", (session_id,))
                conn.commit()
            finally:
                conn.close()

    def inspect(self) -> dict:
        """Read-only snapshot for health; never creates the ledger or fence."""
        cfg = self.cfg
        out = {"capacity": cfg.slots, "used": 0, "slots": [], "queue": [],
               "queue_count": 0, "owner_lost": 0}
        self._validate_ledger_isolation()
        if not cfg.ledger_path.exists():
            return out
        uri = "file:" + urllib.parse.quote(str(cfg.ledger_path)) + "?mode=ro"
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            conn.row_factory = sqlite3.Row
            try:
                if _has_formal_owners_table(conn):
                    raise PreviewError(
                        "config_invalid",
                        "preview slot ledger contains formal render_owners table; refusing alias",
                        blocked_by="not_authorized")
                _validate_preview_ledger_schema(conn)
                rows = conn.execute(
                    "SELECT * FROM slots ORDER BY slot_id").fetchall()
                qrows = conn.execute(
                    "SELECT * FROM queue ORDER BY id").fetchall()
            except PreviewError:
                raise
            except sqlite3.Error as exc:
                raise PreviewError(
                    "ledger_unreadable",
                    f"preview slot ledger is unreadable: {exc}",
                    status="failed", blocked_by="preview_render_slot") from exc
        except PreviewError:
            raise
        except sqlite3.Error as exc:
            raise PreviewError(
                "ledger_unreadable",
                f"preview slot ledger is unreadable: {exc}",
                status="failed", blocked_by="preview_render_slot") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        now = time.time()
        for row in rows:
            entry = {
                "slot_id": row["slot_id"], "status": row["status"],
                "owner_id": row["owner_id"], "worker_id": row["worker_id"],
                "session_id": row["session_id"], "generation": row["generation"],
                "action": row["action"], "reason": row["reason"],
                "lease_expires_utc": _safe_iso(row["lease_expires_at"]),
                "lease_expired": bool(
                    row["lease_expires_at"] is None or
                    not isinstance(row["lease_expires_at"], (int, float)) or
                    not math.isfinite(float(row["lease_expires_at"])) or
                    row["lease_expires_at"] <= now),
                "heartbeat_utc": _safe_iso(row["heartbeat_at"]),
            }
            out["slots"].append(entry)
            if row["status"] == "active":
                out["used"] += 1
            if row["status"] == "owner_lost":
                out["owner_lost"] += 1
        out["queue_count"] = len(qrows)
        out["queue"] = [{"session_id": r["session_id"], "action": r["action"],
                         "created_utc": _safe_iso(r["created_at"])} for r in qrows]
        return out


class HeartbeatThread:
    def __init__(self, ledger: SlotLedger, lease: dict):
        self.ledger = ledger
        self.lease = lease
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "HeartbeatThread":
        self._thread.start()
        return self

    def _run(self) -> None:
        interval = self.ledger.cfg.heartbeat_sec
        while not self._stop.wait(interval):
            try:
                owned = self.ledger.heartbeat(self.lease)
            except Exception:
                self.lost.set()
                return
            if not owned:
                # Zero affected rows: another actor released/reclaimed the slot.
                self.lost.set()
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
