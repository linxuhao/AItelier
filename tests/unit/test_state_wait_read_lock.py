"""wait_for_state_change read-lock handling (iss-fce86d0f93024d93).

On 2027-01-01 a writer holding SQLite's lock past the 5 s read busy_timeout
turned wait reads into raw ``sqlite3.OperationalError: database is locked``
HTTP 500s: a transient lock was either surfaced as a 500 or (on the defaulted
inbox) silently disabled the inbox, and a lock persisting through the wait
deadline must not look like a real idle timeout.

The tests below hold a REAL SQLite lock on a second connection (exclusive
locking mode, so WAL cannot serve the reader meanwhile) and release/keep it at
the real read's failure point - no sleeps decide the overlap.
"""
import asyncio
import contextlib
import sqlite3
import threading

import pytest

from core import state_attempt_schema, state_changes
from core.drivers import DriverRegistry
from core.state_database import StateDatabase
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy)
from core.state_service import StateService
from tests.support import state_template


PEPPER = "test-only-pepper-not-a-production-secret"


class _ExclusiveLock:
    """A real second connection holding SQLite's lock and refusing readers.

    In WAL mode a plain writer does not block readers, so the holder takes
    exclusive locking mode (as tests/unit/test_state_only_busy_off_loop.py
    does): a reader's SELECT waits out its busy_timeout and then raises the
    real ``sqlite3.OperationalError: database is locked``.
    """

    def __init__(self, db_path):
        self._guard = threading.Lock()
        self._released = False
        self._conn = sqlite3.connect(db_path, timeout=5, isolation_level=None,
                                     check_same_thread=False)
        self._conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        self._conn.execute("BEGIN IMMEDIATE")
        self._conn.execute("UPDATE state_projects SET title=title")

    def release(self):
        with self._guard:
            if self._released:
                return
            self._released = True
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            self._conn.close()


@pytest.fixture(autouse=True)
def close_kept_scan_sentinel():
    """The FK-scan memo keeps a sentinel connection open; drop it after the test."""
    yield
    state_attempt_schema._SCAN_MEMO.forget()


@pytest.fixture
def world(tmp_path, state_db_copy):
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    seed = StateService(db, actor="fixture", project_read_trusted=True)
    seed.create_project("beta", "beta")
    seed.store.add_nodes("beta", [{"key": "a", "goal": "A", "acceptance": [
        {"id": "check", "kind": "test", "description": "Test"}]}])
    registry = DriverRegistry(db, PEPPER)
    for did in ("ada", "bob"):
        registry.register(did, did, actor="test")
        registry.set_membership("beta", did, "member", 0, "fixture", actor="test")
    services = {did: StateService(db, actor="driver:" + did, driver_id=did,
                                  project_read_trusted=True) for did in ("ada", "bob")}
    return db, services


def lock_after_first_scan(db, monkeypatch):
    """Acquire a real lock right after the wait's first successful scan.

    Deterministic handshake: the scan is a real read, then the next read (inbox)
    meets the lock. Returns the holder dict whose ``lock`` is released by the
    test's own inbox wrapper.
    """
    holder = {}
    state = {"armed": False}
    real_scan = state_changes.scan

    def scan_then_lock(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        if not state["armed"]:
            state["armed"] = True
            # The per-file FK-scan sentinel holds a reader connection; closing it
            # is what lets the exclusive holder take the lock for the next read.
            state_attempt_schema._SCAN_MEMO.forget()
            holder["lock"] = _ExclusiveLock(db.db_path)
        return result

    monkeypatch.setattr(state_changes, "scan", scan_then_lock)
    return holder


def release(holder):
    lock = holder.get("lock")
    if lock is not None:
        lock.release()


@pytest.mark.asyncio
async def test_transient_read_lock_on_scan_is_retried_and_returns_real_event(world, monkeypatch):
    db, _ = world
    service = StateService(db, actor="owner:test", project_read_trusted=True)
    # A lease sweep would spend a second read busy_timeout under the same lock;
    # this test measures the scan's own lock handling.
    monkeypatch.setattr(state_changes, "_sweep_leases", lambda *args: None)
    cursor = (await asyncio.to_thread(service.store.events, "beta"))[-1]["seq"]
    await asyncio.to_thread(service.store.revise_node, "beta", "a", 1,
                            "changed while the lock was held", goal="Changed")
    await asyncio.to_thread(state_attempt_schema._SCAN_MEMO.forget)
    lock = _ExclusiveLock(db.db_path)
    real_scan = state_changes.scan
    attempts = []

    def scan_under_lock(*args, **kwargs):
        try:
            result = real_scan(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            attempts.append("locked")
            # Outlasted one real wait read attempt; release inside the wait's budget.
            lock.release()
            raise
        attempts.append("ok")
        return result

    monkeypatch.setattr(state_changes, "scan", scan_under_lock)
    try:
        result = await asyncio.wait_for(
            service.wait_for_state_change("beta", after=cursor, timeout_seconds=10), 10)
    finally:
        lock.release()
    assert attempts == ["locked", "ok"]
    assert result["timed_out"] is False
    assert [e["event_type"] for e in result["events"]] == ["node_revised"]


@pytest.mark.asyncio
async def test_transient_read_lock_on_explicit_inbox_is_retried_without_losing_events(world, monkeypatch):
    db, services = world
    bob, ada = services["bob"], services["ada"]
    cursor = (await asyncio.to_thread(bob.store.events, "beta"))[-1]["seq"]
    await asyncio.to_thread(bob.store.revise_node, "beta", "a", 1,
                            "event committed before the lock", goal="Changed")
    await asyncio.to_thread(ada.driver_inbox.send_driver_message,
                            "k1", "letter 1", "body", target_driver_id="bob")
    holder = lock_after_first_scan(db, monkeypatch)
    real_inbox = state_changes._wait_inbox
    inbox_calls = []

    def inbox_under_lock(*args, **kwargs):
        try:
            result = real_inbox(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            inbox_calls.append("locked")
            release(holder)
            raise
        inbox_calls.append("ok")
        return result

    monkeypatch.setattr(state_changes, "_wait_inbox", inbox_under_lock)
    try:
        result = await asyncio.wait_for(bob.wait_for_state_change(
            "beta", after=cursor, include_driver_inbox=True, timeout_seconds=10), 10)
    finally:
        release(holder)
    assert inbox_calls[:2] == ["locked", "ok"]
    assert result["timed_out"] is False
    # The failed cycle must not advance the event cursor and lose the wake.
    assert [e["event_type"] for e in result["events"]] == ["node_revised"]
    assert [m["subject"] for m in result["driver_inbox"]] == ["letter 1"]


@pytest.mark.asyncio
async def test_transient_read_lock_on_defaulted_inbox_is_retried_and_wakes_on_new_letter(world, monkeypatch):
    db, services = world
    bob, ada = services["bob"], services["ada"]
    after = (await asyncio.to_thread(bob.store.events, "beta"))[-1]["seq"]
    holder = lock_after_first_scan(db, monkeypatch)
    real_inbox = state_changes._wait_inbox
    inbox_calls = []
    sent = []

    def inbox_under_lock(*args, **kwargs):
        try:
            result = real_inbox(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            inbox_calls.append("locked")
            release(holder)
            raise
        inbox_calls.append("ok")
        if not sent:
            # The first successful read establishes the wake floor for a defaulted
            # wait; a letter committed after it must still wake this wait.
            ada.driver_inbox.send_driver_message("k1", "letter 1", "body", target_driver_id="bob")
            sent.append(True)
        return result

    monkeypatch.setattr(state_changes, "_wait_inbox", inbox_under_lock)
    try:
        result = await asyncio.wait_for(bob.wait_for_state_change(
            "beta", after=after, timeout_seconds=8), 8)
    finally:
        release(holder)
    assert inbox_calls[0] == "locked" and "ok" in inbox_calls
    assert result["timed_out"] is False
    assert [m["subject"] for m in result["driver_inbox"]] == ["letter 1"]


@pytest.mark.asyncio
async def test_persistent_read_lock_on_scan_answers_retryable_503(world, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from api.state_http import create_state_router
    db, _ = world
    service = StateService(db, actor="owner:test", project_read_trusted=True)
    monkeypatch.setattr(state_changes, "_sweep_leases", lambda *args: None)
    after = (await asyncio.to_thread(service.store.events, "beta"))[-1]["seq"]
    app = FastAPI()
    app.include_router(create_state_router(lambda: service, lambda: None))
    await asyncio.to_thread(state_attempt_schema._SCAN_MEMO.forget)
    lock = _ExclusiveLock(db.db_path)
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                               base_url="http://test") as client:
            response = await asyncio.wait_for(client.post(
                "/api/state/query/wait_for_state_change",
                json={"project_id": "beta", "after": after, "timeout_seconds": 0.2}), 10)
    finally:
        lock.release()
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    body = response.json()
    assert body["code"] == STATE_WRITE_BUSY_CODE
    assert body["retry_after"] == StateWriteBusy("x").retry_after
    assert STATE_WRITE_BUSY_CODE in body["detail"]


@pytest.mark.asyncio
async def test_persistent_read_lock_on_defaulted_inbox_raises_retryable_busy(world, monkeypatch):
    db, services = world
    bob = services["bob"]
    after = (await asyncio.to_thread(bob.store.events, "beta"))[-1]["seq"]
    holder = lock_after_first_scan(db, monkeypatch)
    real_inbox = state_changes._wait_inbox
    inbox_calls = []

    def inbox_under_lock(*args, **kwargs):
        try:
            return real_inbox(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            inbox_calls.append("locked")
            # The lock outlasted the 0.2 s wait deadline; release it only after
            # the real read has failed so the wait's own cleanup cannot hang.
            release(holder)
            raise

    monkeypatch.setattr(state_changes, "_wait_inbox", inbox_under_lock)
    try:
        with pytest.raises(StateWriteBusy) as raised:
            await asyncio.wait_for(bob.wait_for_state_change(
                "beta", after=after, timeout_seconds=0.2), 10)
    finally:
        release(holder)
    assert inbox_calls == ["locked"]
    assert raised.value.code == STATE_WRITE_BUSY_CODE
    assert raised.value.retry_after == STATE_WRITE_BUSY_RETRY_AFTER
    assert STATE_WRITE_BUSY_CODE in str(raised.value)


@pytest.mark.asyncio
async def test_non_lock_operational_error_still_degrades_only_a_defaulted_inbox(world, monkeypatch):
    _, services = world
    bob = services["bob"]
    after = (await asyncio.to_thread(bob.store.events, "beta"))[-1]["seq"]

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("no such table: drivers")

    monkeypatch.setattr(state_changes, "_wait_inbox", broken)
    defaulted = await bob.wait_for_state_change("beta", after=after, timeout_seconds=0)
    assert defaulted["timed_out"] is True
    assert "driver_inbox" not in defaulted
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await bob.wait_for_state_change("beta", after=after, include_driver_inbox=True,
                                        timeout_seconds=0)
