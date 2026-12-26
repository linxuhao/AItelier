"""Bounded attribution for slow and busy State writes.

THE DEFECT (`iss-aa31bf0ffca64680`): a State write that held SQLite's write lock
for a long time, or that exhausted its lock budget and refused as
`StateWriteBusy`, left no attribution at all.  Both events are real and
retryable, and neither said WHICH action/site was responsible, how long each
phase took, on which thread, or on which connection.

What is pinned here, through the real State write path (real SQLite database in
`tmp_path`, real `StateGraphStore.transaction` / `_begin_write`, and `execute`'s
real action context):

Slow write - a write at or above `core.state_graph.STATE_WRITE_SLOW_SECONDS`
            (default 1.0 s) emits exactly ONE bounded WARNING line after
            commit/rollback, with action, site, acquire_ms, body_ms, commit_ms,
            rollback_ms (0 without rollback), total_ms, thread and conn.  A
            fast write logs nothing.  The threshold is read on each call.
Phases  - latency injected into body, acquire or commit shows up in that
            phase's field and not in the others.
Busy    - exhausting the lock budget raises the same `StateWriteBusy` contract
            and emits exactly ONE bounded WARNING naming action (from `execute`)
            or `direct` for a direct store caller, site, waited_ms, budget_s,
            thread and conn.
Safety  - no SQL, bind parameters, request/State bodies, tokens or secrets can
            reach a record; lock constants stay unchanged; no schema object is
            added or altered.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core import state_graph
from core.state_commands import execute
from core.state_database import StateDatabase
from core.state_graph import StateGraphError, StateWriteBusy
from core.state_service import StateService

SENTINEL_PAYLOAD = "SENTINEL_BODY_should-never-be-logged-9f4c2e"
SENTINEL_SECRET = "SENTINEL_SECRET_token-should-never-be-logged-71ab"
SLOW_FIELDS = {"action", "site", "acquire_ms", "body_ms", "commit_ms",
               "rollback_ms", "total_ms", "thread", "conn"}
BUSY_FIELDS = {"action", "site", "waited_ms", "budget_s", "thread", "conn"}
_FIELD = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(\S+)")


@pytest.fixture
def world(tmp_path):
    db = StateDatabase(str(tmp_path / "state.sqlite"))
    service = StateService(db, actor="witness:attribution", project_read_trusted=True)
    service.create_project("alpha", "Alpha")
    return SimpleNamespace(db=db, service=service, store=service.store)


@contextmanager
def capture_state_warnings(on_record=None):
    """Collect every WARNING emitted by core.state_graph, in order."""
    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record)
            if on_record is not None:
                on_record(record)

    logger = logging.getLogger(state_graph.__name__)
    handler = Handler(level=logging.WARNING)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def parse_record(record, expected_fields):
    """One bounded single-line structured record -> (fields, message)."""
    assert record.levelno == logging.WARNING, record.levelname
    message = record.getMessage()
    assert "\n" not in message and "\r" not in message, message
    assert len(message) <= 512, f"record is not bounded to one short line: {len(message)} chars"
    fields = dict(_FIELD.findall(message))
    assert set(fields) == expected_fields, (set(fields), expected_fields, message)
    return fields, message


def write_transaction(world, delay=0.0, *, title="Alpha"):
    with world.store.transaction(write=True) as conn:
        if delay:
            time.sleep(delay)
        conn.execute("UPDATE state_projects SET title=? WHERE project_id='alpha'", (title,))


def stored_title(world):
    with world.db.get_connection() as conn:
        return conn.execute("SELECT title FROM state_projects WHERE project_id='alpha'").fetchone()[0]


def hold_write_lock(world):
    holder = sqlite3.connect(world.db.db_path, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def lock_is_free(world):
    """True when a foreign connection can take SQLite's write lock right now."""
    probe = sqlite3.connect(world.db.db_path, timeout=0.05)
    try:
        probe.execute("PRAGMA busy_timeout=50")
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


class _SlowCommitConnection:
    """Delegate to the real sqlite3 connection, sleeping inside commit()."""

    def __init__(self, conn, delay):
        self._conn = conn
        self._delay = delay

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def commit(self):
        time.sleep(self._delay)
        return self._conn.commit()


def test_default_slow_threshold_is_one_second_and_fast_write_logs_nothing(world):
    assert state_graph.STATE_WRITE_SLOW_SECONDS == 1.0
    with capture_state_warnings() as records:
        write_transaction(world)
    assert records == [], [record.getMessage() for record in records]


def test_below_threshold_logs_nothing_and_above_logs_exactly_one(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.15)

    with capture_state_warnings() as records:
        write_transaction(world, delay=0.005)
    assert records == [], [record.getMessage() for record in records]

    with capture_state_warnings() as records:
        write_transaction(world, delay=0.25)
    assert len(records) == 1, [record.getMessage() for record in records]
    fields, message = parse_record(records[0], SLOW_FIELDS)
    assert message.startswith("state_write_slow "), message
    assert fields["action"] == "direct"
    assert fields["site"]
    assert float(fields["body_ms"]) >= 170.0, fields
    assert float(fields["rollback_ms"]) == 0.0, fields


def test_threshold_is_read_per_call_not_snapshotted_at_import(world, monkeypatch):
    # Same process, same delayed body: a high threshold stays quiet ...
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 10.0)
    with capture_state_warnings() as records:
        write_transaction(world, delay=0.03)
    assert records == [], [record.getMessage() for record in records]

    # ... and shrinking the module value changes the very next call.
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.01)
    with capture_state_warnings() as records:
        write_transaction(world, delay=0.06)
    assert len(records) == 1, [record.getMessage() for record in records]
    fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert float(fields["body_ms"]) >= 30.0, fields


def test_slow_commit_warning_is_after_commit_with_all_fields(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.02)
    lock_at_log = []
    with capture_state_warnings(on_record=lambda record: lock_at_log.append(lock_is_free(world))) as records:
        with world.store.transaction(write=True) as conn:
            time.sleep(0.15)
            conn.execute("UPDATE state_projects SET title=? WHERE project_id='alpha'", ("Committed",))

    assert lock_at_log == [True], "slow write logged while the write lock was still held"
    assert stored_title(world) == "Committed"
    assert len(records) == 1, [record.getMessage() for record in records]
    fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert fields["action"] == "direct"
    assert fields["site"].endswith("test_slow_commit_warning_is_after_commit_with_all_fields"), fields["site"]
    assert float(fields["body_ms"]) >= 100.0, fields
    assert float(fields["acquire_ms"]) < 75.0, fields
    assert float(fields["commit_ms"]) < 75.0, fields
    assert float(fields["rollback_ms"]) == 0.0, fields
    assert float(fields["total_ms"]) >= float(fields["body_ms"]), fields
    assert fields["thread"] == threading.current_thread().name
    assert fields["conn"].startswith("0x"), fields["conn"]


def test_injected_latency_is_attributed_to_its_own_phase(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.02)

    # body phase
    with capture_state_warnings() as records:
        write_transaction(world, delay=0.2)
    assert len(records) == 1
    body_fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert float(body_fields["body_ms"]) >= 140.0, body_fields
    assert float(body_fields["acquire_ms"]) < 75.0, body_fields
    assert float(body_fields["commit_ms"]) < 75.0, body_fields

    # acquire phase: a monkeypatched _begin_write sleeps before taking the lock
    real_begin = state_graph._begin_write

    def delayed_begin(conn):
        time.sleep(0.2)
        return real_begin(conn)

    monkeypatch.setattr(state_graph, "_begin_write", delayed_begin)
    with capture_state_warnings() as records:
        write_transaction(world)
    monkeypatch.setattr(state_graph, "_begin_write", real_begin)
    assert len(records) == 1
    acquire_fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert float(acquire_fields["acquire_ms"]) >= 140.0, acquire_fields
    assert float(acquire_fields["body_ms"]) < 75.0, acquire_fields
    assert float(acquire_fields["commit_ms"]) < 75.0, acquire_fields

    # commit phase: the real connection commits slowly
    real_get_connection = world.db.get_connection

    @contextmanager
    def slow_commit_connection(*args, **kwargs):
        with real_get_connection(*args, **kwargs) as conn:
            yield _SlowCommitConnection(conn, 0.2)

    monkeypatch.setattr(world.db, "get_connection", slow_commit_connection)
    with capture_state_warnings() as records:
        write_transaction(world)
    monkeypatch.setattr(world.db, "get_connection", real_get_connection)
    assert len(records) == 1
    commit_fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert float(commit_fields["commit_ms"]) >= 140.0, commit_fields
    assert float(commit_fields["body_ms"]) < 75.0, commit_fields
    assert float(commit_fields["acquire_ms"]) < 75.0, commit_fields


def test_slow_rollback_logs_once_releases_lock_and_propagates_unchanged(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.02)
    failure = ValueError(SENTINEL_PAYLOAD)
    lock_at_log = []

    with capture_state_warnings(on_record=lambda record: lock_at_log.append(lock_is_free(world))) as records:
        with pytest.raises(ValueError) as caught:
            with world.store.transaction(write=True) as conn:
                time.sleep(0.08)
                conn.execute("UPDATE state_projects SET title=? WHERE project_id='alpha'",
                             (SENTINEL_PAYLOAD,))
                raise failure

    assert caught.value is failure, "the body failure did not propagate unchanged"
    assert lock_at_log == [True], "slow rollback logged while the write lock was still held"
    assert stored_title(world) == "Alpha", "rolled-back write left a change behind"
    assert len(records) == 1, [record.getMessage() for record in records]
    fields, _ = parse_record(records[0], SLOW_FIELDS)
    assert fields["action"] == "direct"
    assert fields["site"]
    assert float(fields["body_ms"]) >= 55.0, fields
    assert float(fields["commit_ms"]) == 0.0, fields
    assert float(fields["rollback_ms"]) >= 0.0, fields
    assert float(fields["total_ms"]) >= float(fields["body_ms"]), fields

    # A fast body failure still emits nothing and propagates unchanged.
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 10.0)
    quick = ValueError("fast failure")
    with capture_state_warnings() as records:
        with pytest.raises(ValueError) as caught:
            with world.store.transaction(write=True):
                raise quick
    assert caught.value is quick
    assert records == [], [record.getMessage() for record in records]


def test_execute_busy_emits_one_warning_naming_action_and_preserves_refusal(world, monkeypatch):
    monkeypatch.setenv(state_graph.STATE_WRITE_LOCK_SECONDS_ENV, "0.15")
    holder = hold_write_lock(world)
    try:
        with capture_state_warnings() as records:
            with pytest.raises(StateWriteBusy) as caught:
                execute(world.service, "create_project",
                        {"project_id": "busy-one", "title": SENTINEL_PAYLOAD},
                        allow_write=True)
    finally:
        holder.rollback()
        holder.close()

    busy = caught.value
    assert isinstance(busy, StateGraphError)
    assert busy.code == state_graph.STATE_WRITE_BUSY_CODE == "state_write_busy"
    assert busy.retry_after == state_graph.STATE_WRITE_BUSY_RETRY_AFTER == 1
    assert str(busy).startswith("state_write_busy"), str(busy)

    assert len(records) == 1, [record.getMessage() for record in records]
    fields, message = parse_record(records[0], BUSY_FIELDS)
    assert message.startswith("state_write_busy "), message
    assert fields["action"] == "create_project"
    assert fields["site"]
    assert float(fields["waited_ms"]) >= 100.0, fields
    assert float(fields["budget_s"]) == pytest.approx(0.15), fields
    assert fields["thread"] == threading.current_thread().name
    assert fields["conn"].startswith("0x"), fields["conn"]
    with sqlite3.connect(world.db.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM state_projects WHERE project_id='busy-one'").fetchone()[0] == 0


def test_direct_store_busy_logs_direct_action_and_nonempty_site(world, monkeypatch):
    monkeypatch.setenv(state_graph.STATE_WRITE_LOCK_SECONDS_ENV, "0.15")
    holder = hold_write_lock(world)
    try:
        with capture_state_warnings() as records:
            with pytest.raises(StateWriteBusy):
                with world.store.transaction(write=True):
                    raise AssertionError("body must not run while the lock is held")
    finally:
        holder.rollback()
        holder.close()

    assert len(records) == 1, [record.getMessage() for record in records]
    fields, _ = parse_record(records[0], BUSY_FIELDS)
    assert fields["action"] == "direct"
    assert fields["site"].endswith("test_direct_store_busy_logs_direct_action_and_nonempty_site"), fields["site"]
    assert float(fields["waited_ms"]) >= 100.0, fields
    assert float(fields["budget_s"]) == pytest.approx(0.15), fields
    assert fields["thread"] == threading.current_thread().name
    assert fields["conn"].startswith("0x"), fields["conn"]


def test_slow_execute_warning_uses_action_and_never_leaks_payload_sql_or_secret(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.02)
    monkeypatch.setenv("AITELIER_SECRET_TOKEN", SENTINEL_SECRET)
    real_begin = state_graph._begin_write

    def delayed_begin(conn):
        time.sleep(0.08)
        return real_begin(conn)

    monkeypatch.setattr(state_graph, "_begin_write", delayed_begin)
    with capture_state_warnings() as records:
        execute(world.service, "create_project",
                {"project_id": "slow-one", "title": SENTINEL_PAYLOAD},
                allow_write=True)

    assert len(records) == 1, [record.getMessage() for record in records]
    fields, message = parse_record(records[0], SLOW_FIELDS)
    assert fields["action"] == "create_project"
    assert fields["site"]
    assert float(fields["acquire_ms"]) >= 55.0, fields
    for forbidden in (SENTINEL_PAYLOAD, SENTINEL_SECRET, "slow-one", "INSERT", "SELECT",
                      "UPDATE", "PRAGMA", "BEGIN", "state_projects", "token"):
        assert forbidden not in message, f"{forbidden!r} leaked into {message!r}"


def test_busy_warning_never_leaks_payload_sql_or_secret(world, monkeypatch):
    monkeypatch.setenv(state_graph.STATE_WRITE_LOCK_SECONDS_ENV, "0.12")
    monkeypatch.setenv("AITELIER_SECRET_TOKEN", SENTINEL_SECRET)
    holder = hold_write_lock(world)
    try:
        with capture_state_warnings() as records:
            with pytest.raises(StateWriteBusy):
                execute(world.service, "create_project",
                        {"project_id": "busy-secret", "title": SENTINEL_PAYLOAD},
                        allow_write=True)
    finally:
        holder.rollback()
        holder.close()

    assert len(records) == 1, [record.getMessage() for record in records]
    _, message = parse_record(records[0], BUSY_FIELDS)
    for forbidden in (SENTINEL_PAYLOAD, SENTINEL_SECRET, "busy-secret", "INSERT", "SELECT",
                      "UPDATE", "PRAGMA", "BEGIN", "state_projects", "token"):
        assert forbidden not in message, f"{forbidden!r} leaked into {message!r}"


def test_action_context_is_reset_after_execute_so_direct_callers_stay_direct(world, monkeypatch):
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.02)
    real_begin = state_graph._begin_write

    def delayed_begin(conn):
        time.sleep(0.05)
        return real_begin(conn)

    monkeypatch.setattr(state_graph, "_begin_write", delayed_begin)
    with capture_state_warnings() as records:
        execute(world.service, "create_project",
                {"project_id": "action-bound", "title": "Bound"}, allow_write=True)
        write_transaction(world)
    assert len(records) == 2, [record.getMessage() for record in records]
    first, _ = parse_record(records[0], SLOW_FIELDS)
    second, _ = parse_record(records[1], SLOW_FIELDS)
    assert first["action"] == "create_project", first
    assert second["action"] == "direct", second


def test_lock_constants_remain_unchanged():
    assert state_graph.STATE_WRITE_LOCK_SECONDS == 10.0
    assert state_graph.STATE_WRITE_LOCK_ATTEMPT_MS == 5000
    assert state_graph.STATE_WRITE_LOCK_PAUSE_SECONDS == 0.2
    assert state_graph.STATE_WRITE_BUSY_RETRY_AFTER == 1
    assert state_graph.STATE_WRITE_BUSY_CODE == "state_write_busy"


def schema_objects(db_path):
    with sqlite3.connect(db_path) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]


def test_attribution_adds_no_schema_object_or_ddl(world, monkeypatch):
    before = schema_objects(world.db.db_path)
    monkeypatch.setattr(state_graph, "STATE_WRITE_SLOW_SECONDS", 0.01)
    with capture_state_warnings() as records:
        write_transaction(world, delay=0.05)
        execute(world.service, "create_project",
                {"project_id": "schema-check", "title": "Schema"}, allow_write=True)
    assert records and records[0].getMessage().startswith("state_write_slow "), [r.getMessage() for r in records]
    after = schema_objects(world.db.db_path)
    assert after == before
    names = [row[1] for row in after]
    assert not any(name and ("slow" in name.lower() or "attribut" in name.lower()) for name in names), names
