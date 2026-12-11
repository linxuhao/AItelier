"""One registry lookup, refused the lock, must answer ONE retryable busy shape.

`api/authz._lookup_token` is where a presented driver token becomes an identity
and a write verdict (`DriverRegistry.lookup_token`: a SELECT plus a throttled
`last_seen_at` UPDATE whose COMMIT needs SQLite's write lock). When another
writer holds that lock, pysqlite raises `sqlite3.OperationalError: database is
locked`, and before this change that bare SQLite error escaped EVERY writer path
whose verdict does not run inside `write_gate`:

  * a route guarded by `Depends(authz.require_writer)` / `require_reader`,
  * the `/api/state/*` writes, whose verdict runs in the router-wide guard
    (`api.state_http.create_state_router`),
  * the MCP write tools, which re-apply the verdict per tool in
    `api.mcp_router._authorize`,

and each answered an opaque 500 even though nothing failed and the identical
request was worth repeating. `write_gate` itself had been fixed one step earlier
(`iss-d7efeef1c8624afd`); this is the residual, `iss-2acb3052e3a84d6c`.

What is measured here, on the REAL functions, the REAL router guard and the REAL
app-level handler:

  1. the mapping sits at `api.authz._lookup_token`, and no sibling grows a
     second `registry.lookup_token` call that could answer 500 again;
  2. every arm answers 503 + `Retry-After` + the shared `state_write_busy` body
     (the exact object `api.state_http.state_write_busy_response` returns) - with
     a NEGATIVE CONTROL proving the 503 is really the app-level handler: the same
     refusal on an app without `apply_state_write_busy` is the opaque 500 this
     change removes, so the arm cannot pass by accident;
  3. the MCP arm carries the same code and retry-after in its tool RESULT, since
     FastMCP returns tool failures as results and has no status line;
  4. the retry budget exists exactly ONCE (in `api/authz`), is spent exactly once
     per verdict (not budget-squared), and `api/main` keeps no copy of it;
  5. in every arm the body behind the verdict never runs, and a NON-lock failure
     of the same lookup still answers the 500 it always did.

`tests/unit/test_write_gate_denial.py` stays byte-identical: no denial code or
403 wording moves here.
"""
from __future__ import annotations

import asyncio
import inspect
import sqlite3
import types

import pytest
from fastapi import Depends, FastAPI
from starlette.requests import Request
from starlette.testclient import TestClient

import api.main as main
from api import authz, mcp_router, state_http
from core import cf_access
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy)

TOKEN = "lan-driver-token-registry-busy"

# A registered write action of the `/api/state` command family, so the arm drives
# a route the product really serves rather than an invented path.
STATE_WRITE_ACTION = "add_nodes"


def _locked() -> sqlite3.OperationalError:
    """The exact text pysqlite raises when somebody else holds the write lock."""
    return sqlite3.OperationalError("database is locked")


class _ScriptedRegistry:
    """The one `DriverRegistry` method every verdict reaches, scripted per call.

    Each answer is either an exception instance to raise or the value to return.
    Asking for more answers than were scripted FAILS the test instead of quietly
    answering something plausible, so "how many times did this path retry" is
    measured rather than assumed.
    """

    def __init__(self, *answers):
        self._answers = list(answers)
        self.calls = 0

    def lookup_token(self, token):
        assert token == TOKEN, token
        self.calls += 1
        assert self.calls <= len(self._answers), (
            f"lookup #{self.calls} was not scripted - something retried past the "
            f"budget api.authz declares ({authz._GATE_LOOKUP_ATTEMPTS})")
        answer = self._answers[self.calls - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def armed(monkeypatch):
    """Cloudflare verification configured -> the gate (and its verdict) is live."""
    monkeypatch.setattr(cf_access, "_TEAM_DOMAIN", "team.cloudflareaccess.com")
    monkeypatch.setattr(cf_access, "_AUD", "test-aud")


def _lock_refused(monkeypatch, attempts):
    """Every one of `attempts` lookups is refused the write lock."""
    registry = _ScriptedRegistry(*[_locked() for _ in range(attempts)])
    monkeypatch.setattr(authz, "driver_registry", lambda: registry)
    return registry


def _driver_headers():
    """A LAN driver's token, OFF-tunnel (no `Cf-Ray`): the path that looks it up."""
    return {"X-AItelier-Driver-Token": TOKEN}


def _request(method="POST", path="/mcp"):
    """A real Starlette request carrying a driver token, for the direct calls."""
    return Request({
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "scheme": "http", "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "headers": [(b"x-aitelier-driver-token", TOKEN.encode())],
    })


def _assert_busy_response(response) -> dict:
    """503 + `Retry-After` + the ONE busy body shape this tree already answers."""
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(STATE_WRITE_BUSY_RETRY_AFTER)
    assert int(response.headers["Retry-After"]) >= 1
    body = response.json()
    assert sorted(body) == ["code", "detail", "retry_after"]
    assert body["code"] == STATE_WRITE_BUSY_CODE
    assert body["code"] == StateWriteBusy("x").code
    assert body["retry_after"] == StateWriteBusy("x").retry_after
    assert STATE_WRITE_BUSY_CODE in body["detail"]
    return body


def _writer_only_app(seen, *, with_handler=True):
    """A route that a writer-gated read must reach, and that records it if it does."""
    app = FastAPI()
    if with_handler:
        state_http.apply_state_write_busy(app)

    @app.get("/writer-only", dependencies=[Depends(authz.require_writer)])
    def writer_only():
        seen.append("writer-only")
        return {"ok": True}

    return app


def _state_app(reachable, *, with_handler=True):
    """The product `/api/state` router, guard and all, with a service that refuses
    to be constructed: reaching the handler at all is a failure of the arm."""
    app = FastAPI()
    if with_handler:
        state_http.apply_state_write_busy(app)

    def service():
        reachable.append("service")
        raise AssertionError("a refused guard must never reach the state handler")

    app.include_router(state_http.create_state_router(service, authz.require_writer))
    return app


# ── 1. Where the mapping lives ───────────────────────────────────────────────

def test_the_lock_mapping_sits_at_the_one_lookup():
    """The re-typing has ONE home, the one function every verdict reaches first."""
    mapping = inspect.getsource(authz._lookup_token)
    for required in ("sqlite3.OperationalError", "_is_write_lock_error",
                     "StateWriteBusy"):
        assert required in mapping, (
            f"`_lookup_token` is where a lock refusal becomes StateWriteBusy; "
            f"{required!r} is missing from it")
    # No sibling keeps a second registry lookup: a second call site would be a
    # second answer to the same question, i.e. a 500 next to this 503. Comments
    # are stripped first - a comment may NAME the call it explains avoiding.
    for function in (authz.write_denial_reason, authz.request_can_write,
                     authz._request_identity, authz._token_authorizes,
                     authz.local_admin_authority):
        code = "\n".join(line.split("#", 1)[0]
                         for line in inspect.getsource(function).splitlines())
        assert "registry.lookup_token" not in code, (
            f"{function.__name__} must reach the registry through _lookup_token")


# ── 2. Every writer path answers the shared body ────────────────────────────

def test_a_require_writer_route_answers_the_shared_busy_body(armed, monkeypatch):
    """The dependency path: FastAPI runs the sync verdict on the threadpool, the
    lock refusal travels out of dependency solving, and the app-level handler -
    not this route, not a middleware - answers it."""
    registry = _lock_refused(monkeypatch, authz._GATE_LOOKUP_ATTEMPTS)
    seen = []

    with TestClient(_writer_only_app(seen)) as client:
        response = client.get("/writer-only", headers=_driver_headers())

    _assert_busy_response(response)
    # Exactly the declared budget - not squared, not unbounded.
    assert registry.calls == authz._GATE_LOOKUP_ATTEMPTS
    assert registry.calls < authz._GATE_LOOKUP_ATTEMPTS ** 2
    # Zero handler side effects: the verdict refused before the route ran.
    assert seen == []


def test_an_api_state_write_answers_the_shared_busy_body(armed, monkeypatch):
    """The `/api/state` path: the writer verdict runs inside the router-wide guard
    (`api.state_http`), which raises while applying it through FastAPI's own
    dependency machinery. That refusal must reach the app-level handler."""
    registry = _lock_refused(monkeypatch, authz._GATE_LOOKUP_ATTEMPTS)
    reachable = []

    with TestClient(_state_app(reachable)) as client:
        response = client.post(f"/api/state/commands/{STATE_WRITE_ACTION}",
                               json={}, headers=_driver_headers())

    _assert_busy_response(response)
    assert registry.calls == authz._GATE_LOOKUP_ATTEMPTS
    assert reachable == []


@pytest.mark.parametrize("arm", ["require_writer", "api_state"])
def test_the_503_is_the_app_level_handler_not_a_coincidence(armed, monkeypatch, arm):
    """NEGATIVE CONTROL for the two HTTP arms: the SAME registry refusal on the
    SAME app with `apply_state_write_busy` missing is the opaque 500 - so the
    503 above is provably the handler catching a `StateWriteBusy`, not a status
    some other layer arrived at."""
    _lock_refused(monkeypatch, authz._GATE_LOOKUP_ATTEMPTS)
    reachable = []
    if arm == "require_writer":
        app, request = _writer_only_app(reachable, with_handler=False), (
            lambda client: client.get("/writer-only", headers=_driver_headers()))
    else:
        app, request = _state_app(reachable, with_handler=False), (
            lambda client: client.post(f"/api/state/commands/{STATE_WRITE_ACTION}",
                                       json={}, headers=_driver_headers()))

    with TestClient(app, raise_server_exceptions=False) as client:
        response = request(client)

    assert response.status_code == 500, (
        "with no app-level handler the typed refusal is the opaque 500 this "
        "change removes; a 503 here would mean something else answered")
    assert "retry-after" not in {key.lower() for key in response.headers}
    assert STATE_WRITE_BUSY_CODE not in response.text
    assert reachable == []


# ── 3. The MCP arm: a tool RESULT, not a status line ────────────────────────

def test_an_mcp_write_tool_answers_the_busy_code_in_its_result(armed, monkeypatch):
    """FastMCP returns tool failures as results, so this path has no HTTP status
    and no header to carry any of it: the same machine-readable fields ride in
    the result, and the wrapped body never runs."""
    registry = _lock_refused(monkeypatch, 1)   # one verdict, one lookup
    monkeypatch.setitem(mcp_router._TOOL_KIND, "edit_pipeline", "write")
    seen = []

    def edit_pipeline(**kwargs):
        seen.append("edit_pipeline")
        return {"ok": True}

    ctx = types.SimpleNamespace(
        request_context=types.SimpleNamespace(request=_request()))
    inner = mcp_router._wrap(
        types.SimpleNamespace(get_context=lambda: ctx), edit_pipeline, "edit_pipeline")

    result = asyncio.run(inner(config="gen_x", graph_yaml="steps: []"))

    assert result["code"] == STATE_WRITE_BUSY_CODE
    assert result["retry_after"] == StateWriteBusy("x").retry_after
    assert STATE_WRITE_BUSY_CODE in result["error"]
    assert registry.calls == 1, "the tool path is single-attempt by design"
    assert seen == []


# ── 4. One budget, spent once, declared with its reason ─────────────────────

def test_the_retry_budget_is_declared_once_with_its_reason():
    """`api/authz` owns the numbers and the loop; `api/main` owns neither."""
    assert isinstance(authz._GATE_LOOKUP_ATTEMPTS, int)
    assert authz._GATE_LOOKUP_ATTEMPTS >= 2, "one attempt is not a retry budget"
    assert authz._GATE_LOOKUP_PAUSE_SECONDS >= 0

    lines = inspect.getsource(authz).splitlines()
    declared_at = next(index for index, line in enumerate(lines)
                       if line.startswith("_GATE_LOOKUP_ATTEMPTS = "))
    comment = "\n".join(lines[max(0, declared_at - 12):declared_at])
    assert "bounded" in comment.lower(), (
        "the budget's comment must say WHY it is bounded (the per-attempt 5 s "
        "pysqlite wait times the number of attempts, on every mutating request):\n"
        + comment)

    verdict = inspect.getsource(authz.write_verdict)
    assert "for attempt in range" in verdict
    assert "_GATE_LOOKUP_ATTEMPTS" in verdict

    main_source = inspect.getsource(main)
    for gone in ("_GATE_LOOKUP_ATTEMPTS", "_GATE_LOOKUP_PAUSE_SECONDS",
                 "def _write_verdict", "for attempt in range"):
        assert gone not in main_source, (
            f"api/main.py must not keep its own copy of {gone!r}")
    assert not hasattr(main, "_write_verdict")
    assert not hasattr(main, "_GATE_LOOKUP_ATTEMPTS")

    # ...and its verdict IS the authz one, on a worker thread (it sleeps).
    gate_source = inspect.getsource(main._write_denial_reason)
    assert "authz.write_verdict" in gate_source
    assert "run_in_threadpool" in gate_source

    # The dependencies take the retrying verdict; the async-handler verdict does not.
    for dependency in (authz.require_writer, authz.require_reader):
        assert "write_verdict(request)" in inspect.getsource(dependency), (
            f"{dependency.__name__} is a sync dependency: it must use the "
            f"retrying verdict")
    assert "write_verdict" not in inspect.getsource(authz.request_can_write)


def test_the_verdict_spends_the_budget_exactly_once(armed, monkeypatch):
    """The write-gate/`require_writer` verdict (one function, called by both)
    spends the budget exactly once - a retry wrapped around a retry would spend
    it squared, and the scripted registry fails on the extra lookup."""
    registry = _lock_refused(monkeypatch, authz._GATE_LOOKUP_ATTEMPTS)

    with pytest.raises(StateWriteBusy) as refusal:
        authz.write_verdict(_request())

    assert registry.calls == authz._GATE_LOOKUP_ATTEMPTS
    assert refusal.value.code == STATE_WRITE_BUSY_CODE
    assert refusal.value.retry_after == STATE_WRITE_BUSY_RETRY_AFTER


def test_the_identity_path_spends_exactly_one_lookup(armed, monkeypatch):
    """`request_identity` / `request_can_write` answer a single question from an
    async handler, so they must not sleep or retry: one attempt, and the typed
    refusal (not a 500) goes to whoever called them."""
    registry = _lock_refused(monkeypatch, 2)
    request = _request()

    with pytest.raises(StateWriteBusy):
        authz.request_identity(request)
    assert registry.calls == 1, (
        "an identity question is one lookup; a budget here would sleep on the "
        "event loop")

    with pytest.raises(StateWriteBusy):
        authz.request_can_write(request)
    assert registry.calls == 2, "`request_can_write` is single-attempt by design"


# ── 5. Only contention is re-typed ──────────────────────────────────────────

@pytest.mark.parametrize("fault", [
    sqlite3.OperationalError("no such table: drivers"),
    RuntimeError("the registry itself broke"),
], ids=["sqlite-not-lock", "runtime-error"])
def test_a_non_lock_failure_through_require_writer_keeps_its_500(armed, monkeypatch, fault):
    """Arm c's sibling on the dependency door: a failure that would say the same
    thing on a second attempt stays the app's unhandled-fault answer, is not
    retried and is never relabelled as retryable contention."""
    registry = _ScriptedRegistry(fault)
    monkeypatch.setattr(authz, "driver_registry", lambda: registry)
    seen = []

    with TestClient(_writer_only_app(seen), raise_server_exceptions=False) as client:
        response = client.get("/writer-only", headers=_driver_headers())

    assert response.status_code == 500
    assert "retry-after" not in {key.lower() for key in response.headers}
    assert STATE_WRITE_BUSY_CODE not in response.text
    assert registry.calls == 1, "a non-lock failure must not be retried"
    assert seen == []
