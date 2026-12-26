"""Tokens per day over every model call this platform completes (the quota panel's table).

One row per owner-timezone day and source: `live` is written by `core.ai_router` as each
completion returns, `backfill` once by `scripts/backfill_token_usage.py` for the calls before
the first live one. Its own small database, so a model call never waits on the State lock.
`cache_covered` counts the prompt tokens of the calls whose provider reported caching at all:
the ratio is over those, never over a silence.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from core import datadir

logger = logging.getLogger("aitelier.token_usage")

DAILY_WINDOW = 30
# record() waits at most this many seconds for a transient lock on the ledger (another
# completion's single upsert); a lock that outlives the budget drops the call with the
# existing warning instead of hanging the caller. Finite and module-level so tests shrink it.
RECORD_LOCK_WAIT_SECONDS = 10.0
_RETRY_INITIAL_SECONDS = 0.05
_RETRY_MAX_SECONDS = 0.5
_COLUMNS = ("prompt", "completion", "cache_hit", "cache_covered")
_DDL = """
CREATE TABLE IF NOT EXISTS token_usage_daily (
  day TEXT NOT NULL,
  source TEXT NOT NULL,
  first_at TEXT NOT NULL,
  calls INTEGER NOT NULL,
  prompt INTEGER NOT NULL,
  completion INTEGER NOT NULL,
  cache_hit INTEGER NOT NULL,
  cache_covered INTEGER NOT NULL,
  PRIMARY KEY (day, source)
)"""


def owner_day(at: datetime) -> date:
    from core.state_steward import default_tz
    return at.astimezone(ZoneInfo(default_tz())).date()


def _connect(timeout: float = 2.0) -> sqlite3.Connection:
    conn = sqlite3.connect(datadir.token_usage_db_path(), timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")    # no fsync per model call
        conn.execute(_DDL)
    except BaseException:
        conn.close()
        raise
    return conn


def connect() -> sqlite3.Connection:
    return _connect()


def _is_lock_error(e: sqlite3.OperationalError) -> bool:
    name = getattr(e, "sqlite_errorname", "") or ""
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        return True
    text = str(e).lower()
    return "locked" in text or "busy" in text


def record(usage: dict, *, now: datetime | None = None) -> None:
    """Add one completed call (`AIGateway.last_usage`). Never raises: the answer is paid for.

    Retries the whole single-statement upsert while the ledger is locked, up to
    RECORD_LOCK_WAIT_SECONDS. A failed attempt commits nothing, so a call is counted at
    most once; if the lock outlives the budget the existing warning is logged and the
    call is dropped.
    """
    now = now or datetime.now(timezone.utc)
    try:
        hit, miss = usage.get("cache_hit_tokens"), usage.get("cache_miss_tokens")
        covered = 0 if hit is None and miss is None else (hit or 0) + (miss or 0)
        params = (owner_day(now).isoformat(), now.astimezone(timezone.utc).isoformat(),
                  usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0,
                  hit or 0, covered)
        deadline = time.monotonic() + RECORD_LOCK_WAIT_SECONDS
        delay = _RETRY_INITIAL_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            try:
                with closing(_connect(max(0.05, min(2.0, remaining)))) as conn, conn:
                    conn.execute(
                        "INSERT INTO token_usage_daily VALUES (?,'live',?,1,?,?,?,?) "
                        "ON CONFLICT(day, source) DO UPDATE SET calls=calls+1, prompt=prompt+excluded.prompt, "
                        "completion=completion+excluded.completion, cache_hit=cache_hit+excluded.cache_hit, "
                        "cache_covered=cache_covered+excluded.cache_covered",
                        params)
                return
            except sqlite3.OperationalError as e:
                if not _is_lock_error(e) or time.monotonic() >= deadline:
                    raise
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(delay * 2, _RETRY_MAX_SECONDS)
    except Exception as e:  # noqa: BLE001
        logger.warning("token_usage: a call was not recorded (%s: %s)", type(e).__name__, e)


def _figures(rows, divisor: int = 1) -> dict:
    prompt, completion, hit, covered = (sum(r[i] for r in rows) for i in range(4))
    return {"input": round(prompt / divisor), "output": round(completion / divisor),
            "cache_ratio": round(hit / covered, 4) if covered else None}


def summary(*, now: datetime | None = None) -> dict | None:
    """Today, this month, and the averages over FINISHED days and calendar months, so a day or
    month still running never pulls them down. None while nothing is recorded or readable."""
    today = owner_day(now or datetime.now(timezone.utc))
    try:
        with closing(connect()) as conn:
            found = conn.execute(f"SELECT day, {', '.join(_COLUMNS)} FROM token_usage_daily").fetchall()
    except (sqlite3.Error, OSError) as e:
        logger.warning("token_usage: not readable (%s: %s)", type(e).__name__, e)
        return None
    if not found:
        return None
    rows = [(date.fromisoformat(r[0]), r[1:]) for r in found]
    first = min(day for day, _ in rows)

    def between(start: date, end: date) -> list:
        return [r for day, r in rows if start <= day < end]

    # A day without calls counts as zero; days before the record starts do not count.
    days = min(DAILY_WINDOW, (today - first).days)
    this_month = today.replace(day=1)
    # The month the record starts in is whole only if it starts on the 1st.
    since = first if first.day == 1 else (first.replace(day=1) + timedelta(days=32)).replace(day=1)
    months = max(0, (this_month.year - since.year) * 12 + this_month.month - since.month)
    return {
        "today": _figures(between(today, today + timedelta(days=1))),
        "month": _figures(between(this_month, today + timedelta(days=1))),
        "daily_avg": _figures(between(today - timedelta(days=days), today), days) if days > 0 else None,
        "monthly_avg": _figures(between(since, this_month), months) if months else None,
        "days": max(0, days), "months": months,
    }
