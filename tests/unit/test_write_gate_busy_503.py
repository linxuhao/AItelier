"""A write gate that cannot take SQLite's lock must say so, retryably.

The gate resolves every MUTATING request's credential through
`DriverRegistry.lookup_token` (`api/authz.write_denial_reason` ->
`api/authz._lookup_token` -> `core/drivers.DriverRegistry.lookup_token`), which
is a SELECT **plus** a throttled `last_seen_at` UPDATE + COMMIT — a write. Under
contention pysqlite raises `sqlite3.OperationalError: database is locked`, and
`write_gate` being a `@app.middleware("http")` runs OUTSIDE `ExceptionMiddleware`
(the stack is ServerErrorMiddleware -> user middlewares -> ExceptionMiddleware ->
router), so the 503 mapping `api.state_http.apply_state_write_busy` installs on
the app can never see that exception: it reached ServerErrorMiddleware and
became an opaque 500, no `Retry-After`, no code. Measured on a real request
2026-12-10 (a peer runtime's POST /api/dsh-drivers/<peer>/completion), and
`/api/state/*` is exempt from this middleware, which is why the sibling State fix
did not cover these routes (`iss-d7efeef1c8624afd`).

Guarded here, through the REAL middleware and the REAL `api.authz` functions, on
a small app whose only middleware is `api.main.write_gate` (the product app would
drag a database and thirty routes in for what these arms are about):

a. locked on every attempt -> 503 + `Retry-After` + the shared busy body shape,
   the route behind the gate never ran, and the retries stopped at the bounded
   budget;
b. locked once, then the token resolves -> the route runs exactly once and the
   answer is the ordinary 200 with no `Retry-After`;
c. any OTHER failure of the same lookup -> still 500, and not retried.

The refusal is TYPED in `api.authz._lookup_token` (the one place a registry
lookup happens) and RETRIED in `api.authz.write_verdict`, which owns the ONE
budget these arms count; `api.main` keeps neither the mapping nor the numbers
(`iss-2acb3052e3a84d6c`).

Do not edit `tests/unit/test_write_gate_denial.py`: every existing 403 verdict
and denial code must stay byte-identical, and it passes untouched.
"""
from __future__ import annotations

import sqlite3

import pytest
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import api.main as main
from api import authz
from core import cf_access
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy)

TOKEN = "lan-driver-token-deadbeef"

# The row `lookup_token` returns for a live LAN driver (`public_view`).
ROW = {"driver_id": "drv-1", "display_name": "box", "status": "active",
       "is_admin": True, "capabilities": None}


def _locked() -> sqlite3.OperationalError:
    """The exact text pysqlite raises when somebody else holds the write lock."""
    return sqlite3.OperationalError("database is locked")


class _ScriptedRegistry:
    """The one `DriverRegistry` method the gate reaches, scripted per call.

    Each answer is either an exception instance to raise or the value to return.
    The script must be exhausted EXACTLY: an unscripted lookup fails the test
    instead of quietly answering something plausible, so "how many times did the
    gate retry" is measured rather than assumed.
    """

    def __init__(self, *answers):
        self._answers = list(answers)
        self.calls = 0

    def lookup_token(self, token):
        assert token == TOKEN, token
        self.calls += 1
        assert self.calls <= len(self._answers), (
            f"lookup #{self.calls} was not scripted - the gate retried past the "
            f"budget it declares ({authz._GATE_LOOKUP_ATTEMPTS})")
        answer = self._answers[self.calls - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def armed(monkeypatch):
    """Cloudflare verification configured -> the gate is actually active."""
    monkeypatch.setattr(cf_access, "_TEAM_DOMAIN", "team.cloudflareaccess.com")
    monkeypatch.setattr(cf_access, "_AUD", "test-aud")


def _gate_only_app(seen):
    """A Starlette app whose ONLY middleware is the real `api.main.write_gate`.

    `seen` records the wrapped route's calls, which is how "the route behind the
    gate never ran" is measured. `@app.middleware("http")` hands back the
    dispatch function unchanged, so this is the very same object the product app
    runs, not a reimplementation of it.
    """

    async def counting_route(request):
        seen.append(f"{request.method} {request.url.path}")
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/api/projects", counting_route, methods=["POST"])])
    app.add_middleware(BaseHTTPMiddleware, dispatch=main.write_gate)
    return app


def _driver_headers():
    """A LAN driver's token, OFF-tunnel (no `Cf-Ray`): the path that looks it up."""
    return {"X-AItelier-Driver-Token": TOKEN}


def _retry_after_headers(response):
    return {k.lower() for k in response.headers}


def test_locked_on_every_attempt_answers_the_retryable_busy_shape(armed, monkeypatch):
    """Arm a: nothing was written, so a 500 is the wrong answer and a 403 is not
    the truth either - the caller could not be identified, not denied."""
    registry = _ScriptedRegistry(*[_locked() for _ in range(authz._GATE_LOOKUP_ATTEMPTS)])
    monkeypatch.setattr(authz, "driver_registry", lambda: registry)
    seen = []

    with TestClient(_gate_only_app(seen)) as client:
        response = client.post("/api/projects", json={"name": "x"}, headers=_driver_headers())

    assert response.status_code == 503
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    assert int(response.headers["Retry-After"]) >= 1
    body = response.json()
    # The ONE busy body this tree already answers with (api.state_http), not a
    # second shape: same three keys, same code, same advertised wait.
    assert sorted(body) == ["code", "detail", "retry_after"]
    assert body["code"] == STATE_WRITE_BUSY_CODE
    assert body["code"] == StateWriteBusy("x").code
    assert body["retry_after"] == StateWriteBusy("x").retry_after
    assert STATE_WRITE_BUSY_CODE in body["detail"]
    # Bounded, not one shot and not unbounded.
    assert registry.calls == authz._GATE_LOOKUP_ATTEMPTS
    # And the armed gate answered INSTEAD of the route.
    assert seen == []


def test_one_locked_attempt_then_the_token_resolves_passes_the_route(armed, monkeypatch):
    """Arm b: the retry is real work, not decoration - the second attempt's row
    authorizes the request and the ordinary answer comes back unchanged."""
    registry = _ScriptedRegistry(_locked(), ROW)
    monkeypatch.setattr(authz, "driver_registry", lambda: registry)
    seen = []

    with TestClient(_gate_only_app(seen)) as client:
        response = client.post("/api/projects", json={"name": "x"}, headers=_driver_headers())

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert "retry-after" not in _retry_after_headers(response)
    assert registry.calls == 2
    assert seen == ["POST /api/projects"]


@pytest.mark.parametrize("fault", [
    sqlite3.OperationalError("no such table: drivers"),
    RuntimeError("the registry itself broke"),
], ids=["sqlite-not-lock", "runtime-error"])
def test_any_other_lookup_failure_keeps_its_500(armed, monkeypatch, fault):
    """Arm c: only lock contention may become the retryable 503. A failure that
    would say the same thing on a second attempt stays what it always was - the
    app's unhandled-fault answer, with no state to retry."""
    registry = _ScriptedRegistry(fault)
    monkeypatch.setattr(authz, "driver_registry", lambda: registry)
    seen = []

    with TestClient(_gate_only_app(seen), raise_server_exceptions=False) as client:
        response = client.post("/api/projects", json={"name": "x"}, headers=_driver_headers())

    assert response.status_code == 500
    assert "retry-after" not in _retry_after_headers(response)
    assert STATE_WRITE_BUSY_CODE not in response.text
    assert registry.calls == 1, "a non-lock failure must not be retried"
    assert seen == []
