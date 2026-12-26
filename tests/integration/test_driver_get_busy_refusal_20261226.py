"""A locked driver-row read refuses TYPED and retryable, never as an untyped 500.

THE INCIDENT (`iss-e1b97433fe8740a1`): `core/dsh_driver.py::DshDrivers.get()`
let `sqlite3.OperationalError('database is locked')` escape
`api/dsh_driver_routers.py::owned` / `owned_off_loop` -> `runtime.get`, so
driver HTTP routes (e.g. `POST /api/dsh-drivers/<project>/completion`) answered
an untyped HTTP 500. The repository already has the typed busy-refusal family
(`core.state_graph.StateWriteBusy` + `api/state_http.apply_state_write_busy`),
and the stamp write already joins it (`DriverStampBusy`). What is pinned here:

  * a lock error from the REAL `DshDrivers.get` SELECT becomes a typed
    `StateWriteBusy` that is still a `sqlite3.OperationalError` naming the
    locked database;
  * driver routes answer 503 + `Retry-After` + JSON
    `{detail, code: state_write_busy, retry_after}`, and neither the completion
    route's gateway nor its route resolution is reached;
  * a NON-lock `sqlite3.OperationalError` keeps its old behavior (no 503);
  * normal `get` results and the ownership 403 are unchanged.

The failing lookup is injected at the REAL database connection seam: only the
`SELECT * FROM dsh_drivers WHERE project_id=?` statement raises, so the product's
`DshDrivers.get` code path itself is exercised (never monkeypatched away).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import authz, dsh_driver_routers, state_http
from core import ai_router
from core.drivers import DriverRegistry, Identity
from core.dsh_driver import DshDrivers
from core.state_database import StateDatabase
from core.state_graph import STATE_WRITE_BUSY_RETRY_AFTER, StateWriteBusy
from core.state_service import StateService

PROJECT = "alpha"
DRIVER = "dsh-alpha-witness"
OTHER_DRIVER = "dsh-other-driver"
MISSING_PROJECT = "missing-project"
SESSION = "aitelier-" + DRIVER
COMPLETION = f"/api/dsh-drivers/{PROJECT}/completion"
ACTIVITY = f"/api/dsh-drivers/{PROJECT}/activity"
ROUTE_INPUT = f"/api/dsh-drivers/{PROJECT}/route-input"
COMPLETION_BODY = {
    "session_id": SESSION,
    "messages": [{"role": "user", "content": "hello"}],
}


class _DriverSelectFailConnection:
    """Delegates to the real sqlite connection; only the lookup SELECT raises."""

    def __init__(self, conn, failure):
        self._conn = conn
        self._failure = failure

    def execute(self, sql, *args, **kwargs):
        if "SELECT * FROM dsh_drivers" in sql:
            raise self._failure()
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _DriverLookupSeam:
    """A real StateDatabase whose driver lookup SELECT fails on demand.

    Every other statement - schema setup, seeding, updates - passes through to
    the real database untouched, so the test drives the product's own
    `DshDrivers.get` rather than a substituted lookup.
    """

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
            yield _DriverSelectFailConnection(conn, self._failure)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Real State storage, the product's `DshDrivers`, and one driver row."""
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home"))
    db = StateDatabase(str(tmp_path / "state.sqlite"))
    seed = StateService(db, actor="fixture", project_read_trusted=True)
    seed.create_project(PROJECT, "Alpha")
    registry = DriverRegistry(db, "driver-get-busy-witness-pepper-not-a-secret")
    root = tmp_path / "drivers"
    runtime = DshDrivers(db, registry, root)
    with db.get_connection() as conn:
        conn.execute("INSERT INTO dsh_drivers(project_id,driver_id,provider,model,session_id,"
                     "enabled,phase,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                     (PROJECT, DRIVER, "fixture", "driver", SESSION, 1, "running",
                      "2020-01-01T00:00:00+00:00"))
        conn.commit()
    return SimpleNamespace(db=db, runtime=runtime, registry=registry, root=root)


def identify(monkeypatch, driver_id):
    """The presented credential is this project's driver (the routes' auth seam)."""
    monkeypatch.setattr(authz, "request_identity",
                        lambda request: Identity("driver", "driver:" + driver_id,
                                                 driver_id=driver_id))


def driver_app(runtime, monkeypatch, driver_id):
    """The REAL driver router with only its auth inputs replaced.

    The app-wide busy default is registered by the SAME call `api/main.py`
    makes, so the 503 shape under test is the product's own.
    """
    app = FastAPI()
    app.include_router(dsh_driver_routers.router)
    app.dependency_overrides[dsh_driver_routers.manager] = lambda: runtime
    app.dependency_overrides[authz.require_writer] = lambda: None
    app.dependency_overrides[authz.require_reader] = lambda: None
    state_http.apply_state_write_busy(app)
    identify(monkeypatch, driver_id)
    return app


def fail_driver_lookup(world, monkeypatch, failure):
    """Install the seam on the real runtime; only the lookup SELECT fails."""
    wrapped = _DriverLookupSeam(world.db, failure)
    monkeypatch.setattr(world.runtime, "db", wrapped)
    return wrapped


def completion_spy(monkeypatch):
    """A completion gateway/route-resolution spy that fails if it is reached."""
    reached = []

    def must_not_run(*args, **kwargs):
        reached.append((args, kwargs))
        raise AssertionError("the completion model/gateway handler must not be reached")

    monkeypatch.setattr(ai_router, "AIGateway", must_not_run)
    monkeypatch.setattr(dsh_driver_routers, "completion_route", must_not_run)
    return reached


def test_a_locked_driver_lookup_is_still_an_operational_error_and_now_typed(world, monkeypatch):
    fail_driver_lookup(world, monkeypatch, lambda: sqlite3.OperationalError("database is locked"))

    with pytest.raises(StateWriteBusy) as raised:
        world.runtime.get(PROJECT)
    error = raised.value
    assert isinstance(error, sqlite3.OperationalError), type(error)
    assert "locked" in str(error), str(error)
    assert world.db.db_path in str(error), str(error)
    assert error.code == "state_write_busy"
    assert error.retry_after == STATE_WRITE_BUSY_RETRY_AFTER >= 1


def test_the_completion_route_answers_503_with_retry_after_not_an_untyped_500(world, monkeypatch):
    fail_driver_lookup(world, monkeypatch, lambda: sqlite3.OperationalError("database is locked"))
    reached = completion_spy(monkeypatch)
    app = driver_app(world.runtime, monkeypatch, DRIVER)

    with TestClient(app, raise_server_exceptions=False) as http:
        response = http.post(COMPLETION, json=COMPLETION_BODY)

    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    payload = response.json()
    assert payload["code"] == "state_write_busy"
    assert isinstance(payload["retry_after"], int)
    assert payload["retry_after"] == STATE_WRITE_BUSY_RETRY_AFTER
    assert "locked" in payload["detail"] and world.db.db_path in payload["detail"]
    assert reached == [], "the completion model/gateway handler was reached on a refused lookup"


def test_the_additional_driver_routes_also_refuse_a_locked_lookup_retryably(world, monkeypatch):
    fail_driver_lookup(world, monkeypatch, lambda: sqlite3.OperationalError("database is locked"))
    app = driver_app(world.runtime, monkeypatch, DRIVER)

    with TestClient(app, raise_server_exceptions=False) as http:
        activity = http.post(ACTIVITY, json={"phase": "running", "subagents": [], "error": ""})
        route_input = http.get(ROUTE_INPUT)

    for label, response in (("activity", activity), ("route-input", route_input)):
        assert response.status_code == 503, f"{label}: {response.text}"
        assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
        payload = response.json()
        assert payload["code"] == "state_write_busy"
        assert payload["retry_after"] == STATE_WRITE_BUSY_RETRY_AFTER
        assert "locked" in payload["detail"] and world.db.db_path in payload["detail"]


@pytest.mark.parametrize("message", [
    "no such column: driver_id",
    # `database table is locked` is deliberately NOT `locked_database`'s
    # transient write-lock condition: it names a different, longer-lived
    # refusal and must not be relabelled as the retryable busy answer.
    "database table is locked",
])
def test_a_non_lock_operational_error_is_not_converted_to_503(world, monkeypatch, message):
    fail_driver_lookup(world, monkeypatch, lambda: sqlite3.OperationalError(message))
    reached = completion_spy(monkeypatch)

    with pytest.raises(sqlite3.OperationalError) as raised:
        world.runtime.get(PROJECT)
    error = raised.value
    assert type(error) is sqlite3.OperationalError, type(error)
    assert not isinstance(error, StateWriteBusy)
    assert message in str(error)

    app = driver_app(world.runtime, monkeypatch, DRIVER)
    with TestClient(app, raise_server_exceptions=False) as http:
        response = http.post(COMPLETION, json=COMPLETION_BODY)

    assert response.status_code == 500, response.text
    assert response.status_code != 503
    assert reached == []


def test_normal_lookup_and_ownership_403_are_unchanged(world, monkeypatch):
    row = world.runtime.get(PROJECT)
    assert row is not None and row["driver_id"] == DRIVER and row["session_id"] == SESSION
    assert world.runtime.get(MISSING_PROJECT) is None

    app = driver_app(world.runtime, monkeypatch, DRIVER)
    with TestClient(app, raise_server_exceptions=False) as http:
        own = http.get(ROUTE_INPUT)
    assert own.status_code == 200, own.text
    assert {"root", "child"} <= set(own.json())

    identify(monkeypatch, OTHER_DRIVER)
    with TestClient(app, raise_server_exceptions=False) as http:
        refused_route_input = http.get(ROUTE_INPUT)
        refused_activity = http.post(ACTIVITY, json={"phase": "running", "subagents": [], "error": ""})
        refused_completion = http.post(COMPLETION, json=COMPLETION_BODY)
    for label, response in (("route-input", refused_route_input),
                            ("activity", refused_activity),
                            ("completion", refused_completion)):
        assert response.status_code == 403, f"{label}: {response.text}"
