"""The commits of a wait's bookkeeping do not hold the write lock for an fsync.

``synchronous`` is read back from the very connection that committed: 1 (NORMAL)
commits in WAL without an fsync, 2 (FULL) syncs while it holds the write lock.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager

import pytest

from core import driver_presence, drivers
from core.drivers import DriverRegistry
from core.state_database import StateDatabase
from core.state_service import StateService

NORMAL, FULL = 1, 2


@pytest.fixture
def world(tmp_path):
    """(db, registry, bob's token, bob's service, commits); ``commits`` lists
    (synchronous, tables written) for every writing commit made through ``db``."""
    drivers._LAST_SEEN.clear()
    db = StateDatabase(str(tmp_path / "state.sqlite"))
    owner = StateService(db, actor="fixture", project_read_trusted=True)
    owner.create_project("alpha", "alpha")
    registry = DriverRegistry(db, "wait-commit-pepper-" * 3)
    token = registry.register("bob", "bob", actor="test")["token"]
    registry.set_membership("alpha", "bob", "member", 0, "fixture", actor="test")
    bob = StateService(db, actor="driver:bob", driver_id="bob", project_read_trusted=True)
    asyncio.run(bob.wait_for_state_change("alpha", timeout_seconds=0))   # creates the wait table
    drivers._LAST_SEEN.clear()                                           # the next stamp is due
    commits, plain = [], db.get_connection

    @contextmanager
    def recorded():
        with plain() as conn:
            sql = []
            conn.set_trace_callback(sql.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)
                words = [s.split() for s in sql]
                tables = {w[1] if w[0] == "UPDATE" else w[2].split("(")[0]
                          for w in words if w and w[0] in ("INSERT", "UPDATE", "DELETE")}
                if tables and ["COMMIT"] in words:
                    commits.append((conn.execute("PRAGMA synchronous").fetchone()[0], tables))

    db.get_connection = recorded
    yield db, registry, token, bob, commits
    drivers._LAST_SEEN.clear()


def test_one_wait_is_three_commits_and_none_waits_for_the_disk(world):
    _, registry, token, bob, commits = world
    assert registry.lookup_token(token)["driver_id"] == "bob"
    asyncio.run(bob.wait_for_state_change("alpha", timeout_seconds=0))
    assert commits == [(NORMAL, {"drivers"}),
                       (NORMAL, {"driver_presence_waits", "driver_presence_declarations"}),
                       (NORMAL, {"driver_presence_waits"})]


def test_a_wait_that_ends_an_offline_declaration_commits_that_with_an_fsync(world):
    db, _, _, bob, commits = world
    driver_presence.declare(db, "bob", "offline", "away")
    commits.clear()
    drivers._LAST_SEEN[(db.db_path, "bob")] = drivers._mono()            # no stamp in this one
    asyncio.run(bob.wait_for_state_change("alpha", timeout_seconds=0))
    assert [level for level, _ in commits] == [FULL, NORMAL]
    assert "driver_audit" in commits[0][1]
    assert driver_presence.presence_for(db, "bob")["declared"] is False


def test_a_declaration_made_just_before_the_waits_transaction_is_ended_with_an_fsync(world, monkeypatch):
    db, _, _, _, commits = world
    read, calls = driver_presence._declaration, []

    def declared_right_after_the_first_look(conn, driver_id):
        found = read(conn, driver_id)
        calls.append(found)
        if len(calls) == 1:
            driver_presence.declare(db, "bob", "offline", "away")
        return found

    monkeypatch.setattr(driver_presence, "_declaration", declared_right_after_the_first_look)
    driver_presence._wait_begin(db, "bob", 0)
    assert calls[0] is None
    assert [level for level, tables in commits if "driver_presence_waits" in tables] == [FULL]
    assert driver_presence.presence_for(db, "bob")["declared"] is False
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM driver_presence_waits WHERE ended_at IS NULL").fetchone()[0] == 1


def test_task_data_written_during_and_after_a_wait_keeps_its_fsync(world):
    db, _, _, bob, commits = world
    owner = StateService(db, actor="fixture", project_read_trusted=True)

    async def write_while_waiting():
        async with driver_presence.driver_waiting(db, "bob", 5):
            commits.clear()
            await asyncio.to_thread(owner.create_project, "beta", "beta")
            during = list(commits)
        return during

    during = asyncio.run(write_while_waiting())
    commits.clear()
    owner.create_project("gamma", "gamma")
    for written in (during, commits):
        assert any("state_projects" in tables for _, tables in written)
        assert {level for level, _ in written} == {FULL}
