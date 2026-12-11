"""The State-only bearer middleware must ask the registry OFF the event loop.

`api.state_only._BearerAuth` stands in front of every request of the State-only
deployment. When a request presents a driver token it asks the registry who the
caller is, and that lookup is not a pure read: `DriverRegistry.lookup_token` is
a SELECT **plus** a throttled session-stamp UPDATE + COMMIT, so it needs
SQLite's write lock. While another writer holds that lock, pysqlite waits for
its busy timeout (5 s on `core.db_manager`'s connections, 10 s on
`core.state_database`'s), and if the middleware makes that call inline the wait
happens ON the event loop: every other request of the deployment - including the
ones carrying the dedicated static token, which never touch the registry at all
- is served only after it.

What is measured here, on the REAL middleware, the REAL `api.authz` lookup and
the REAL `DriverRegistry` over a real SQLite file:

  1. a request whose lookup is waiting on a held write lock does not keep a
     second request (static token, no registry lookup) from being served: B
     answers 200 while that lookup is STILL waiting, and the lock is released
     only after that measurement, so A then finishes as it always did - with a
     registered driver token, ACCEPTED;
  2. a lookup the lock really refuses still answers the shared busy shape
     (503 + `Retry-After` + the body `api.state_http` owns) - no second retry,
     and the wrapped app is never entered on that refusal;
  3. an accepted driver token sets the SAME caller context the app saw before
     (`_CALLER` actor/driver_id, `_CALLER_IS_ADMIN`), for an admin driver and a
     plain one, plus the unchanged dedicated-token and refusal arms.

Timing: only ONE number is shortened - SQLite's busy wait. The wait's LENGTH is
what makes the defect expensive and a test cannot pay it, so the registry's
connections are opened with `timeout=BUSY_SECONDS` instead of 5/10 s. Same file,
same schema, same one-connection-per-operation rule, same SELECT + stamp.

A token that is NOT registered cannot block on the write lock at all: it finds
no row, so nothing is stamped, and under WAL a reader is never refused by a
writer. That is why arm 1 blocks on the STAMP (a registered token) and arm 2
blocks on the SELECT (a holder that excludes readers too).
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
import time

import httpx
import pytest
from starlette.responses import JSONResponse

import api.state_only as state_only
from core import drivers
from core.drivers import DriverRegistry
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy)

# `api.state_only.create_app` refuses anything shorter than 32 bytes.
STATIC_TOKEN = "state-only-static-bearer-" + "s" * 40
# `DriverRegistry` refuses anything shorter than 32 characters.
PEPPER = "state-only-off-loop-pepper-" * 2

# What SQLite is told to wait for a lock. `core.state_database` uses 10 s and
# `core.db_manager` pysqlite's 5 s; those seconds are the defect's cost, not
# something a unit test should spend. Everything else about the connection is
# the real one.
BUSY_SECONDS = 2.0

UNKNOWN_DRIVER_TOKEN = "not-a-registered-driver-token-" + "u" * 10


class _ShortBusyWaitDatabase:
    """The real database file, with SQLite's busy wait shortened.

    The registry only ever asks this object for `db_path` and for one fresh
    connection per operation, so this is the same pairing the deployment uses -
    `StateDatabase` with a smaller `timeout=`.
    """

    def __init__(self, db_path: str, busy_seconds: float = BUSY_SECONDS):
        self.db_path = db_path
        self.busy_seconds = busy_seconds

    @contextlib.contextmanager
    def get_connection(self):
        conn = sqlite3.connect(self.db_path, timeout=self.busy_seconds)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


class _GatedRegistry(DriverRegistry):
    """The real registry, plus two flags around its ONE lookup.

    `entered` rises the moment a lookup starts and `finished` the moment it
    returns (or is refused). They are how a test knows, instead of guessing with
    a sleep, that the request is INSIDE the blocked lookup when the second
    request is dispatched - and whether that second answer arrived while the
    lookup was still waiting or only after it had been paid for.
    """

    def __init__(self, database, pepper: str = PEPPER):
        super().__init__(database, pepper)
        self.entered = threading.Event()
        self.finished = threading.Event()
        self.lookups = 0

    def lookup_token(self, token):
        self.entered.set()
        self.lookups += 1
        try:
            return super().lookup_token(token)
        finally:
            self.finished.set()


class _HeldLock:
    """A second connection really holding SQLite's lock, and the way to drop it.

    `exclusive_readers` is the case a lookup can be REFUSED the lock in: an
    exclusive locking mode takes the lock away from readers as well, so the
    SELECT itself waits and then fails with `database is locked`. Without it the
    holder is an ordinary writer: WAL serves readers meanwhile, which is exactly
    the scenario arm 1 needs.
    """

    def __init__(self, db_path: str, *, exclusive_readers: bool = False):
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        if exclusive_readers:
            self._conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        self._conn.execute("BEGIN IMMEDIATE")
        # The lock is taken by the transaction, and this write proves it.
        self._conn.execute("UPDATE drivers SET host_label=host_label")
        self.released = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        with contextlib.suppress(sqlite3.Error):
            self._conn.execute("ROLLBACK")
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.release()


class _SpyApp:
    """A wrapped ASGI app that records the caller context set for it."""

    def __init__(self):
        self.seen = []
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        self.seen.append((state_only._CALLER.get(), state_only._CALLER_IS_ADMIN.get()))
        await JSONResponse({"dispatched": True})(scope, receive, send)


class _LockRefusingRegistry:
    """A registry whose lookup is refused the write lock, without any wait."""

    def __init__(self):
        self.calls = 0

    def lookup_token(self, token):
        self.calls += 1
        raise sqlite3.OperationalError("database is locked")


@contextlib.asynccontextmanager
async def _client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A real State-only app over a real State database, with two registered drivers."""
    drivers._REGISTRIES.clear()
    drivers._LAST_SEEN.clear()
    database = _ShortBusyWaitDatabase(str(tmp_path / "state.sqlite"))
    registry = _GatedRegistry(database)
    registry.seed(None)
    tokens = {
        "lan": registry.register("lan", "LAN driver", actor="test")["token"],
        "admin": registry.register("admin-driver", "Admin driver", actor="test",
                                   is_admin=True)["token"],
    }
    # The middleware gets the registry this test built, over the same file
    # `create_app`'s own StateDatabase manages.
    monkeypatch.setattr(drivers, "registry_for", lambda db: registry)
    app = state_only.create_app(database.db_path, STATIC_TOKEN, with_mcp=False)
    try:
        yield app, registry, tokens, database
    finally:
        drivers._REGISTRIES.clear()
        drivers._LAST_SEEN.clear()


async def _lookup_entered(registry, timeout: float = 10.0) -> bool:
    """Bounded wait until the request is INSIDE the registry lookup."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not registry.entered.is_set():
        await asyncio.sleep(0.01)
    return registry.entered.is_set()


async def _settle(task) -> None:
    """Never leave a task pending behind a failed assertion."""
    if not task.done():
        task.cancel()
    with contextlib.suppress(BaseException):
        await task


def _assert_busy_response(response) -> dict:
    """The ONE busy shape: 503 + `Retry-After` + the body `api.state_http` owns."""
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    assert int(response.headers["Retry-After"]) >= 1
    body = response.json()
    assert sorted(body) == ["code", "detail", "retry_after"]
    assert body["code"] == STATE_WRITE_BUSY_CODE
    assert body["retry_after"] == StateWriteBusy("x").retry_after
    assert STATE_WRITE_BUSY_CODE in body["detail"]
    return body


# ── 1. A blocked lookup does not park the server ────────────────────────────

async def test_a_second_request_is_served_while_a_lookup_waits_for_the_write_lock(world):
    """B is served while A's lookup waits, and A is still accepted afterwards.

    A presents a registered driver token, so its lookup must stamp the session:
    that UPDATE + COMMIT is the write the held lock refuses to let through, and
    it is what A waits for. B presents the dedicated token, which needs no
    registry lookup at all, and must be answered 200 WHILE A's lookup is still
    waiting - the moment the lookup returns is therefore asserted on, not just
    the moment A's response arrives.
    """
    app, registry, tokens, database = world
    lock = _HeldLock(database.db_path)
    a = None
    try:
        async with _client(app) as client:
            a = asyncio.create_task(client.get(
                "/api/state/projects",
                headers={"Authorization": "Bearer " + tokens["lan"]}))
            try:
                assert await _lookup_entered(registry), (
                    "the driver-token request never reached the registry lookup")

                started = time.monotonic()
                b_response = await client.get(
                    "/api/state/projects",
                    headers={"Authorization": "Bearer " + STATIC_TOKEN})
                b_elapsed = time.monotonic() - started

                assert not registry.finished.is_set(), (
                    "the request carrying the dedicated token was answered only "
                    "after the blocked registry lookup had already returned: the "
                    "lookup's wait was paid on the event loop")
                assert not a.done(), (
                    "the request carrying the dedicated token completed only "
                    "after the one whose registry lookup was waiting on the write "
                    "lock: the lookup parked the event loop")
                assert b_response.status_code == 200, b_response.text
                assert b_elapsed < BUSY_SECONDS / 2, (
                    f"the served request took {b_elapsed:.2f}s, i.e. it waited "
                    f"behind SQLite's busy wait instead of being served")
            finally:
                # The lock goes away exactly when the measurement is done, so A
                # finishes inside this test's bounded wait rather than behind a
                # second busy timeout.
                lock.release()
            response_a = await asyncio.wait_for(a, timeout=10)
    finally:
        lock.release()
        if a is not None:
            await _settle(a)

    assert response_a.status_code == 200, response_a.text
    assert registry.lookups == 1, "one request is one lookup"


# ── 2. The refusal is the shared busy answer, produced off the loop ─────────

async def test_a_locked_out_lookup_answers_the_shared_busy_body_off_the_loop(world):
    """A lookup the lock refuses answers the ONE busy shape - and still does not
    hold the loop: a second request is answered while A is inside that refusal.

    The holder excludes readers, so the lookup's own SELECT is what fails
    (`database is locked` after the busy wait); `api.authz._lookup_token` re-types
    exactly that, and the middleware answers it with the object the other doors
    use. One lookup, no second retry here.
    """
    app, registry, tokens, database = world
    lock = _HeldLock(database.db_path, exclusive_readers=True)
    a = None
    a_started = time.monotonic()
    try:
        async with _client(app) as client:
            a = asyncio.create_task(client.get(
                "/api/state/projects",
                headers={"Authorization": "Bearer " + UNKNOWN_DRIVER_TOKEN}))
            assert await _lookup_entered(registry), (
                "the unknown-token request never reached the registry lookup")
            # No route matches this path, so answering it proves the loop served
            # a request (and the middleware let a valid static token through)
            # without touching the locked database.
            b_response = await client.get(
                "/not-a-route",
                headers={"Authorization": "Bearer " + STATIC_TOKEN})
            b_status = b_response.status_code
            assert not registry.finished.is_set(), (
                "the served request was answered only after the blocked registry "
                "lookup had already returned: the refusal was written from the "
                "event loop")
            assert not a.done(), (
                "the served request completed only after the waiting lookup: "
                "the refusal was written from the event loop")
            response_a = await asyncio.wait_for(a, timeout=10)
    finally:
        lock.release()
        if a is not None:
            await _settle(a)

    assert b_status == 404, (
        "the second request must reach the app (a 404 from routing), not be "
        f"refused by the middleware; got {b_status}")
    _assert_busy_response(response_a)
    assert registry.lookups == 1, "this door retries nothing: one request, one lookup"
    assert time.monotonic() - a_started >= BUSY_SECONDS / 2, (
        "the premise of this test is a lookup that really waited on the write "
        "lock; it returned too quickly to have waited")


def test_a_refused_lookup_never_enters_the_wrapped_app():
    """The refusal is the middleware's own answer, not a status the app produced."""
    registry = _LockRefusingRegistry()
    spy = _SpyApp()
    middleware = state_only._BearerAuth(spy, STATIC_TOKEN, registry)

    async def drive():
        async with _client(middleware) as client:
            return await client.get("/probe",
                                    headers={"Authorization": "Bearer " + UNKNOWN_DRIVER_TOKEN})

    response = asyncio.run(drive())

    _assert_busy_response(response)
    assert registry.calls == 1, "one lookup per request - no second retry here"
    assert spy.calls == 0, "a refused lookup must not reach the wrapped app"


# ── 3. An accepted driver sees the same caller context ──────────────────────

async def test_an_accepted_driver_token_sets_the_same_caller_context(world):
    """The contextvars are set ON THE LOOP SIDE, after the thread returns.

    The lookup has already moved off the loop, so a contextvar written inside the
    worker would be invisible to the app; the values the app observes must be the
    ones it observed before: the driver's actor/driver_id and its admin flag, the
    unchanged dedicated-token caller, and a 401 for an unknown token.
    """
    _app, registry, tokens, _database = world
    spy = _SpyApp()
    middleware = state_only._BearerAuth(spy, STATIC_TOKEN, registry)

    async with _client(middleware) as client:
        assert (await client.get(
            "/probe", headers={"Authorization": "Bearer " + tokens["lan"]})).status_code == 200
        assert (await client.get(
            "/probe", headers={"X-AItelier-Driver-Token": tokens["admin"]})).status_code == 200
        assert (await client.get(
            "/probe", headers={"Authorization": "Bearer " + STATIC_TOKEN})).status_code == 200
        assert (await client.get(
            "/probe", headers={"Authorization": "Bearer " + UNKNOWN_DRIVER_TOKEN})).status_code == 401

    assert spy.seen == [
        (("driver:lan", "lan"), False),
        (("driver:admin-driver", "admin-driver"), True),
        ((state_only._DEDICATED_ACTOR, None), False),
    ], spy.seen
    assert spy.calls == 3, "the refused request must not reach the wrapped app"
    assert state_only._DEDICATED_ACTOR == "authenticated-state-token"
