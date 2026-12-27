"""A locked driver-registry list refuses TYPED and retryable, never as an untyped 500.

THE INCIDENT (`iss-dd8d25cd53904c79`): `GET /api/dsh-drivers` ->
`DshDrivers.status()` -> `DriverRegistry.list()` let
`sqlite3.OperationalError('database is locked')` from
`SELECT * FROM drivers ORDER BY driver_id` escape as an untyped HTTP 500.
The repository already has the typed busy-refusal family
(`core.state_graph.StateWriteBusy` + `api.state_http.apply_state_write_busy`),
and the driver-row read joins it (`core.dsh_driver.DriverReadBusy`). What is
pinned here:

  * a lock error from the REAL `DriverRegistry.list` SELECT, caused by another
    connection really excluding readers, becomes a typed `StateWriteBusy` that
    is still a `sqlite3.OperationalError` naming the locked database;
  * `GET /api/dsh-drivers` answers 503 + `Retry-After` + JSON
    `{detail, code: state_write_busy, retry_after}` instead of 500;
  * a NON-lock `sqlite3.OperationalError` keeps its previous behavior (no 503);
  * normal `list` results and the route's reader-auth 403 / normal 200 behavior
    are unchanged.

Only SQLite's busy wait is shortened in this test (to a fraction of a second)
so the real lock refusal does not spend the product's 10 s timeout; no product
code or timeout is changed by the test.
"""
from __future__ import annotations

import contextlib
from contextlib import contextmanager
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import authz, dsh_driver_routers, state_http
from core.drivers import DriverRegistry
from core.dsh_driver import DshDrivers
from core.state_database import StateDatabase
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy)
from core.state_service import StateService

PROJECT = "alpha"
DRIVER = "dsh-alpha-witness"
SESSION = "aitelier-" + DRIVER
PEPPER = "driver-list-busy-witness-pepper-not-a-secret"
LEGACY_TOKEN = "legacy-admin-token-0123456789abcdef"
DRIVERS_ROUTE = "/api/dsh-drivers"
# Shortened ONLY on this test's database handles, so the real lock refusal is
# observed quickly instead of waiting out the product's 10 s busy timeout.
BUSY_TIMEOUT_MS = 100


class _ShortBusyDatabase:
    """The real StateDatabase, with SQLite's busy wait shortened for this test."""

    def __init__(self, db, busy_ms: int = BUSY_TIMEOUT_MS):
        self._db = db
        self._busy_ms = busy_ms

    @property
    def db_path(self):
        return self._db.db_path

    def __getattr__(self, name):
        return getattr(self._db, name)

    @contextmanager
    def get_connection(self):
        with self._db.get_connection() as conn:
            conn.execute(f"PRAGMA busy_timeout={int(self._busy_ms)}")
            yield conn


class _ExclusiveReadersLock:
    """Another connection really holds SQLite's lock and excludes readers.

    `PRAGMA locking_mode=EXCLUSIVE` plus `BEGIN IMMEDIATE` takes the write lock
    away from readers too, so the list SELECT itself is refused with SQLite's
    own `database is locked`. The holder rolls back and changes NO data.
    """

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            self._conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("UPDATE drivers SET host_label=host_label")
        except Exception:
            self._conn.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        with contextlib.suppress(sqlite3.Error):
            self._conn.execute("ROLLBACK")
        self._conn.close()
        return False


class _TargetSelectFailConnection:
    """Delegates to the real connection; only the list SELECT raises."""

    def __init__(self, conn, failure):
        self._conn = conn
        self._failure = failure

    def execute(self, sql, *args, **kwargs):
        if sql.strip() == "SELECT * FROM drivers ORDER BY driver_id":
            raise self._failure()
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _RegistryDbSeam:
    """The real database, with only the list SELECT failing on demand."""

    def __init__(self, db, failure):
        self._db = db
        self._failure = failure

    @property
    def db_path(self):
        return self._db.db_path

    def __getattr__(self, name):
        return getattr(self._db, name)

    @contextmanager
    def get_connection(self):
        with self._db.get_connection() as conn:
            yield _TargetSelectFailConnection(conn, self._failure)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Real State storage, the product's `DriverRegistry`/`DshDrivers`, one row."""
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home"))
    raw_db = StateDatabase(str(tmp_path / "state.sqlite"))
    seed = StateService(raw_db, actor="fixture", project_read_trusted=True)
    seed.create_project(PROJECT, "Alpha")
    db = _ShortBusyDatabase(raw_db)
    registry = DriverRegistry(db, PEPPER)
    registry.seed(LEGACY_TOKEN)
    root = tmp_path / "drivers"
    runtime = DshDrivers(db, registry, root)
    with db.get_connection() as conn:
        conn.execute("INSERT INTO dsh_drivers(project_id,driver_id,provider,model,session_id,"
                     "enabled,phase,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                     (PROJECT, DRIVER, "fixture", "driver", SESSION, 1, "running",
                      "2020-01-01T00:00:00+00:00"))
        conn.commit()
    return SimpleNamespace(db=db, registry=registry, runtime=runtime, root=root)


def driver_app(runtime, *, reader=True):
    """The REAL GET /api/dsh-drivers route with the product's busy handler.

    The app-wide busy default is registered by the SAME call `api/main.py`
    makes, so the 503 shape under test is the product's own. When `reader` is
    False the real `require_reader` guard stays in place.
    """
    app = FastAPI()
    app.include_router(dsh_driver_routers.router)
    app.dependency_overrides[dsh_driver_routers.manager] = lambda: runtime
    if reader:
        app.dependency_overrides[authz.require_reader] = lambda: None
    state_http.apply_state_write_busy(app)
    return app


def test_a_locked_registry_list_is_still_an_operational_error_and_now_typed(world):
    with _ExclusiveReadersLock(world.db.db_path):
        with pytest.raises(StateWriteBusy) as raised:
            world.registry.list()

    error = raised.value
    assert isinstance(error, sqlite3.OperationalError), type(error)
    assert "locked" in str(error), str(error)
    assert world.db.db_path in str(error), str(error)
    assert error.code == STATE_WRITE_BUSY_CODE == "state_write_busy"
    assert error.retry_after == STATE_WRITE_BUSY_RETRY_AFTER >= 1


def test_the_driver_list_route_answers_503_with_retry_after_not_an_untyped_500(world):
    app = driver_app(world.runtime)
    with _ExclusiveReadersLock(world.db.db_path):
        with TestClient(app, raise_server_exceptions=False) as http:
            response = http.get(DRIVERS_ROUTE)

    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    payload = response.json()
    assert payload["code"] == STATE_WRITE_BUSY_CODE
    assert isinstance(payload["retry_after"], int)
    assert payload["retry_after"] == STATE_WRITE_BUSY_RETRY_AFTER
    assert "locked" in payload["detail"] and world.db.db_path in payload["detail"]


@pytest.mark.parametrize("message", [
    "no such column: driver_id",
    # `database table is locked` is deliberately NOT `locked_database`'s
    # transient write-lock condition and must not be relabelled as the
    # retryable busy answer.
    "database table is locked",
])
def test_a_non_lock_operational_error_is_not_converted_to_503(world, monkeypatch, message):
    monkeypatch.setattr(world.registry, "db",
                        _RegistryDbSeam(world.db, lambda: sqlite3.OperationalError(message)))

    with pytest.raises(sqlite3.OperationalError) as raised:
        world.registry.list()
    error = raised.value
    assert type(error) is sqlite3.OperationalError, type(error)
    assert not isinstance(error, StateWriteBusy)
    assert message in str(error)

    app = driver_app(world.runtime)
    with TestClient(app, raise_server_exceptions=False) as http:
        response = http.get(DRIVERS_ROUTE)

    assert response.status_code == 500, response.text
    assert response.status_code != 503


def test_normal_list_and_reader_refusal_are_unchanged(world, monkeypatch):
    listed = world.registry.list()
    assert {"public", "owner-cli"} <= {d["driver_id"] for d in listed}

    app = driver_app(world.runtime)
    with TestClient(app, raise_server_exceptions=False) as http:
        response = http.get(DRIVERS_ROUTE)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 2
    assert PROJECT in payload["projects"]

    monkeypatch.setattr(authz, "write_denial_reason",
                        lambda _: authz.WRITE_DENIED_NOT_AUTHENTICATED)
    denied = driver_app(world.runtime, reader=False)
    with TestClient(denied, raise_server_exceptions=False) as http:
        refused = http.get(DRIVERS_ROUTE)
    assert refused.status_code == 403, refused.text
    assert refused.headers["X-AItelier-Denial"] == authz.READ_DENIED_NOT_AUTHENTICATED
