# api/authz.py
# Single source of truth for write authorization. Used both by the write_gate
# middleware (which gates mutating *methods*) and as a FastAPI dependency
# (require_writer) to lock specific GET endpoints — e.g. the repository
# status/archive reads — to writers, since the method-based gate lets GETs pass.

import hmac
import os
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar

from fastapi import HTTPException, Request

from core import cf_access
# The busy shape's owner, imported at module level because `RegistryLookupBusy`
# below is a SUBCLASS of it and a class needs its base at import time.
# `core.state_graph` imports nothing from `api` (it reaches only
# core.state_privacy / core.state_schema_migration), so this edge cannot cycle,
# and every module that imports `api.authz` already reaches this one through
# `api.state_http` or `api.main`.
from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                              StateWriteBusy, _is_write_lock_error)

WRITERS = {
    e.strip().lower()
    for e in os.getenv("AITELIER_WRITERS", "").split(",")
    if e.strip()
}
ADMIN_TOKEN = os.getenv("AITELIER_ADMIN_TOKEN", "").strip()

# Stable machine-readable denial codes. The SPA maps them to localized text
# (web/src/lib/api.ts:errorMessageKey), so they are part of the API contract.
WRITE_DENIED_NOT_AUTHENTICATED = "write_denied_not_authenticated"
WRITE_DENIED_NOT_A_WRITER = "write_denied_not_a_writer"
WRITE_DENIED_BAD_ADMIN_TOKEN = "write_denied_bad_admin_token"
# A steward driver (plugin step 12) on a path outside its write whitelist.
STEWARD_READ_ONLY = "steward_read_only"

# Read-side siblings. A read that is still writer-only must be refused with a
# READ message: the write codes above say "to make changes", and answering a
# read request with them told the caller to ask for rights it never wanted.
READ_DENIED_NOT_AUTHENTICATED = "read_denied_not_authenticated"
READ_DENIED_NOT_A_WRITER = "read_denied_not_a_writer"
READ_DENIED_BAD_ADMIN_TOKEN = "read_denied_bad_admin_token"

# English fallback messages, for clients that don't know the codes. Kept
# deliberately generic: never echo the admin token, the writer allowlist or
# any JWT claim back to an unauthorized caller.
DENIAL_MESSAGES = {
    WRITE_DENIED_NOT_AUTHENTICATED:
        "Not signed in — sign in with an authorized account to make changes.",
    WRITE_DENIED_NOT_A_WRITER:
        "Your account has no write permission — this session is read-only.",
    WRITE_DENIED_BAD_ADMIN_TOKEN:
        "The admin token is missing or invalid.",
    STEWARD_READ_ONLY:
        "steward_read_only: the steward role may not make this request.",
    READ_DENIED_NOT_AUTHENTICATED:
        "Not signed in — this State DAG record is private; sign in with an "
        "authorized account to read it.",
    READ_DENIED_NOT_A_WRITER:
        "Your account may not read this State DAG record — it is not part of "
        "the published project state.",
    READ_DENIED_BAD_ADMIN_TOKEN:
        "The admin token is missing or invalid.",
}

# The write verdict maps to its read counterpart: WHO may read a private record
# is exactly WHO may write, so there is one identity check, not two.
_READ_DENIAL_CODES = {
    WRITE_DENIED_NOT_AUTHENTICATED: READ_DENIED_NOT_AUTHENTICATED,
    WRITE_DENIED_NOT_A_WRITER: READ_DENIED_NOT_A_WRITER,
    WRITE_DENIED_BAD_ADMIN_TOKEN: READ_DENIED_BAD_ADMIN_TOKEN,
    # Only a non-GET/HEAD request outside the steward's whitelist gets it; the
    # refusal is the same whichever guard reports it.
    STEWARD_READ_ONLY: STEWARD_READ_ONLY,
}


def gate_enabled() -> bool:
    """True when Cloudflare Access verification is configured → gate is active."""
    return cf_access.is_configured()


def is_via_cloudflare(request) -> bool:
    """True when the request arrived through Cloudflare in any form — the edge
    tunnel (`Cf-Ray`) or Access (`Cf-Access-Jwt-Assertion`). This keys the admin
    token's anti-replay rule: a leaked token must not be replayable through CF.
    """
    if request is None:
        return False
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    return bool(headers.get("Cf-Ray")
                or headers.get("Cf-Access-Jwt-Assertion"))


def is_via_tunnel(request) -> bool:
    """True when the request came through the Cloudflare TUNNEL (`Cf-Ray`).

    This is what the MCP external token gates — the public tunnel path. It is
    deliberately NARROWER than is_via_cloudflare: an Access JWT without Cf-Ray is
    Access auth, not the public tunnel, and must NOT demand the external token.
    """
    headers = getattr(request, "headers", None)
    return bool(headers and headers.get("Cf-Ray"))


# ── Driver identity (design/multi-driver-coop.md §3, P0) ─────────────────────
# A LAN driver presents its OWN token in `X-AItelier-Driver-Token`; the
# historical `X-AItelier-Admin-Token` header stays an alias so every existing
# caller keeps working. Both are honored only OFF-tunnel (the anti-replay rule
# above is unchanged). With the feature off (`core.drivers.feature_enabled()`)
# nothing below changes a verdict: the single env ADMIN_TOKEN is compared as
# before. With it on, the token is looked up in the `drivers` table, which is
# seeded from that same env token as `owner-cli`.
DRIVER_TOKEN_HEADER = "X-AItelier-Driver-Token"
ADMIN_TOKEN_HEADER = "X-AItelier-Admin-Token"
ADMIN_REQUIRED = "admin_required"


def presented_token(request) -> str:
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    return (headers.get(DRIVER_TOKEN_HEADER, "") or headers.get(ADMIN_TOKEN_HEADER, "")).strip()


def driver_registry():
    """The live DriverRegistry, or None while the feature is off.

    Resolved lazily so importing this module never opens the production
    database; tests replace this function.
    """
    from core import drivers
    if not drivers.feature_enabled():
        return None
    from api.dependencies import get_db_manager
    return drivers.registry_for(get_db_manager())


# One request's identity, resolved once (api.state_graph_routers.get_service).
# Outside `identity_resolved_once` nothing is kept and every call resolves anew.
_RESOLVED: ContextVar = ContextVar("aitelier_request_identity", default=None)


@contextmanager
def identity_resolved_once():
    """Inside this block `request_identity` and the driver-token lookups behind it
    and behind `write_denial_reason` run once and are reused: one `lookup_token`
    (one connection, one throttled `_touch`) per request instead of one per
    question. Every verdict is computed from the same answers as before."""
    token = _RESOLVED.set({})
    try:
        yield
    finally:
        _RESOLVED.reset(token)


def _resolved(key, compute):
    kept = _RESOLVED.get()
    if kept is None:
        return compute()
    if key not in kept:
        kept[key] = compute()
    return kept[key]


class RegistryLookupBusy(StateWriteBusy):
    """A driver-registry token lookup that SQLite refused the write lock for.

    A DISTINCT subclass, not `StateWriteBusy` itself, because the one retry
    (`write_verdict`) must be able to say "this is the lookup refusal, try it
    again" without GUESSING. Two other refusals in this tree are
    `StateWriteBusy`s that were already retried inside their own bounded budget,
    and they are indistinguishable from this one by base class or by cause:

    * `core.dsh_driver.DriverStampBusy` is also a `sqlite3.OperationalError`
      raised `from` a lock `OperationalError`, and SQLite's own words
      (`database is locked`) survive in its message - so it passes
      `_is_write_lock_error` AND has a lock cause;
    * `core.state_claims.WaitRegistrationBusy` is raised `from` a lock cause too.

    A predicate built on either signal would hand those a SECOND budget on top
    of the one they spent (`iss-2acb3052e3a84d6c`). Matching this type is exact.

    Every existing `except StateWriteBusy` keeps answering it identically, since
    it IS one: `api.state_http`'s `_call` clause and the app-wide handler
    (`apply_state_write_busy`), `api.main.write_gate`, `api.mcp_router._wrap`,
    and `api.state_only._BearerAuth`'s own answer.
    """


def _lookup_token(registry, token):
    """The ONE registry lookup behind every identity and every write verdict.

    `DriverRegistry.lookup_token` is a SELECT **plus** a throttled "last seen"
    timestamp UPDATE + COMMIT (`core/drivers.py`), so it needs SQLite's WRITE lock;
    under contention pysqlite raises `OperationalError: database is locked`. Nothing
    was written and the identical request is worth repeating, so the refusal is
    re-typed HERE - the one place a lookup happens - into `RegistryLookupBusy`
    (a `StateWriteBusy`), the typed refusal
    `api.state_http.state_write_busy_response` already answers with 503 +
    `Retry-After` + the shared busy body. Every caller inherits that mapping by
    construction: the `/api/state/*` routes, the
    `Depends(authz.require_writer)` / `require_reader` dependencies, the
    `write_gate` middleware, the MCP write tools (`api.mcp_router._authorize`),
    `api.state_only._BearerAuth` and `api.steward_gateway.steward_driver`. Before
    this sat here, each of those answered the bare `OperationalError` as an
    opaque 500 (`iss-2acb3052e3a84d6c`; the middleware half was
    `iss-d7efeef1c8624afd`).

    Only CONTENTION is re-typed. Any other failure of the same lookup -
    `no such table: drivers`, a `RuntimeError` - would say the same thing on a
    second attempt, so it is re-raised untouched and still answers the 500 it
    always did. How many times a WRITE verdict retries is `write_verdict`'s
    bounded budget, not this function's: one identity question is one lookup.
    """
    def compute():
        try:
            return registry.lookup_token(token)
        except sqlite3.OperationalError as error:
            if not _is_write_lock_error(error):
                raise
            raise RegistryLookupBusy(
                f"{STATE_WRITE_BUSY_CODE}: the driver registry could not be read - "
                f"another writer held SQLite's write lock; nothing was changed, so "
                f"retry the same request after {STATE_WRITE_BUSY_RETRY_AFTER} s",
                STATE_WRITE_BUSY_RETRY_AFTER) from error
    return _resolved(("token", registry, token), compute)


def lookup_driver(registry, token):
    """The public spelling of `_lookup_token`, for the doors that hold a registry
    of their own and resolve a token without going through a FastAPI verdict:
    `api.state_only._BearerAuth` (an ASGI middleware) and
    `api.steward_gateway.steward_driver`. Going through it is what gives them the
    ONE lock-refusal mapping; no module outside `api.authz` (and `core.drivers`,
    which DEFINES the method) may call `DriverRegistry.lookup_token` directly.
    """
    return _lookup_token(registry, token)


def request_identity(request):
    """WHO this request is, from the raw credential only (never from arguments).

    Returns a `core.drivers.Identity`, or None for no recognised credential.
    Feature off: the pre-P0 actors (the Access email, else the shared
    `authorized-state-operator`) as kind 'legacy'.
    Feature on: the owner's browser is 'owner', the local CLI's own env admin
    token is 'cli_owner' (the owner's terminal, minted below), and a registered
    driver token is 'driver'.
    """
    # The request is kept beside its identity, so its id cannot be reused by
    # another request object while the block lives.
    return _resolved(("identity", id(request)), lambda: (request, _request_identity(request)))[1]


def _request_identity(request):
    from core import drivers
    headers = getattr(request, "headers", None) if request is not None else None
    email = None
    if headers is not None:
        email = cf_access.email_from_request_headers(headers, getattr(request, "cookies", {}))
    registry = driver_registry()
    if registry is None:
        if email:
            return drivers.Identity("legacy", email, email=email)
        return drivers.Identity("legacy", drivers.LEGACY_ACTOR)
    if email and email in WRITERS:
        # Q1 (confirmed): the owner's browser via Cloudflare is the owner, not `public`.
        return drivers.Identity("owner", "owner:" + email, is_admin=True, email=email)
    if request is None:
        return None
    token = presented_token(request)
    if token and not is_via_cloudflare(request):
        row = _lookup_token(registry, token)
        if row is not None:
            if (row["driver_id"] == drivers.OWNER_CLI_DRIVER_ID
                    and ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN)):
                # The owner's OWN TERMINAL: the env admin token is the CLI's own
                # credential, not one more registered driver (owner ruling
                # 2026-11-18). `owner-cli`'s ROW still governs it - suspend the
                # row, or rotate its token away, and this branch stops matching -
                # but the identity is the owner at the terminal: no driver_id,
                # driver-scoped pinning does not apply, and its actor is NOT an
                # `owner:` one, so exactly the two conversation doors admit it
                # (core.driver_inbox.DriverInbox._project_user) and every other
                # owner-only surface keeps refusing this credential.
                return drivers.Identity(drivers.CLI_OWNER_KIND, drivers.CLI_OWNER_ACTOR,
                                        is_admin=bool(row["is_admin"]))
            return drivers.Identity("driver", "driver:" + row["driver_id"], row["driver_id"],
                                    is_admin=bool(row["is_admin"]))
    if is_via_tunnel(request):
        from api.mcp_router import _external_token_ok
        if _external_token_ok(request):
            row = registry.public_driver()
            if row is not None:
                return drivers.Identity("driver", "driver:" + drivers.PUBLIC_DRIVER_ID,
                                        drivers.PUBLIC_DRIVER_ID)
    return None


def request_actor(request) -> str:
    """The actor string State records for this (already authorized) request."""
    from core import drivers
    identity = request_identity(request)
    return identity.actor if identity is not None else drivers.LEGACY_ACTOR


def _token_authorizes(request, token: str) -> bool:
    registry = driver_registry()
    if registry is None:
        return bool(ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN))
    # Through `_lookup_token`, not `registry.lookup_token`: the lock-refusal
    # mapping lives there, and a second call site would be a second answer to
    # the same question ("somebody is writing, ask again") - a 500 here, a 503
    # there (`iss-2acb3052e3a84d6c`).
    return _lookup_token(registry, token) is not None


def local_admin_authority(request) -> bool:
    """An OFF-tunnel admin credential: the env admin token (feature off) or an
    active `is_admin` LAN driver token (feature on). Never a Cloudflare caller."""
    if is_via_cloudflare(request):
        return False
    token = presented_token(request)
    if not token:
        return False
    registry = driver_registry()
    if registry is None:
        return bool(ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN))
    # Same reason as `_token_authorizes`: one lookup, one lock-refusal answer.
    row = _lookup_token(registry, token)
    return bool(row and row["is_admin"])


def local_driver_authority(request) -> bool:
    """An OFF-tunnel ACTIVE driver credential — the `is_admin` role is NOT required.

    This is the authority for a READ-ONLY measurement, not for a mutation, so it
    is deliberately wider than `local_admin_authority`: the observation route
    neither starts a runtime, clears ownership nor grants a deployment
    clearance, a LAN driver token is minted only by the admin-gated driver
    routes (`api/driver_routers.py` registers/rotates under `require_admin`),
    and `lookup_token` already refuses a suspended/retired driver. An admin sees
    exactly the payload it saw before, so nothing an admin could do depends on
    this being admin-only. Requiring admin here made every ordinary driver
    unable to measure its own deployment, and reported that refusal as
    non-quiescence.
    Never a Cloudflare caller: a leaked token is not replayable through the edge.
    """
    if is_via_cloudflare(request):
        return False
    token = presented_token(request)
    if not token:
        return False
    return _token_authorizes(request, token)


def require_admin(request: Request) -> None:
    """FastAPI dependency: break-glass/admin operations (driver registry writes).

    Admin = an off-tunnel `is_admin` driver token, or the owner's allowlisted
    Access email. Test mode and an unconfigured gate behave like require_writer.
    """
    if getattr(request.app.state, "_test_mode", False) or not gate_enabled():
        return
    identity = request_identity(request)
    if (identity is not None and identity.is_admin
            and (identity.kind == "owner" or not is_via_cloudflare(request))):
        return
    raise HTTPException(status_code=403, detail="This operation needs an admin driver or the owner.",
                        headers={"X-AItelier-Denial": ADMIN_REQUIRED})


# The only non-GET/HEAD paths a steward token may use (design step 12): the State
# command and query families (core.state_commands.execute judges the command
# again against the steward's write whitelist), and its OWN project's runtime
# endpoints, which `owned()` in api/dsh_driver_routers.py also pins to its token.
_STEWARD_STATE_PREFIXES = ("/api/state/commands/", "/api/state/query/")
_STEWARD_RUNTIME_ENDPOINTS = ("completion", "heartbeat", "activity")
# Step 24.1a: the steward's MCP gateway. Its route checks who enters itself, on every
# method and whatever the gate says (api/steward_gateway.admit).
_STEWARD_GATEWAY_PATH = "/api/steward/mcp"


def _steward_denial(request, row) -> str | None:
    """STEWARD_READ_ONLY when `row` (the token's driver) is a steward and the
    request is a non-GET/HEAD one outside its whitelist; else None (unchanged)."""
    capabilities = row.get("capabilities")
    if not isinstance(capabilities, dict) or capabilities.get("role") != "steward":
        return None
    if getattr(request, "method", None) in ("GET", "HEAD"):
        return None
    path = request.url.path
    if path.startswith(_STEWARD_STATE_PREFIXES) or path == _STEWARD_GATEWAY_PATH:
        return None
    parts = path.split("/")
    if (len(parts) == 5 and parts[:3] == ["", "api", "dsh-drivers"]
            and parts[4] in _STEWARD_RUNTIME_ENDPOINTS
            and parts[3] == capabilities.get("project_id")):
        return None
    return STEWARD_READ_ONLY


def write_denial_reason(request: Request) -> str | None:
    """Why a request may NOT write — None means it may.

    Gate off → everyone. Otherwise: an off-tunnel admin token (host CLI) OR an
    allowlisted Cloudflare Access email. The admin token is honored only when
    NOT arriving via Cloudflare, so a leaked token can't be replayed through the
    public edge (which always carries Cf-Ray / the Access JWT).

    On denial the distinguishable cases are reported separately, so the caller
    learns whether to sign in, ask for write rights, or fix its admin token.

    A steward driver's token is the one narrowing: outside its whitelist a
    non-GET/HEAD request is refused with STEWARD_READ_ONLY (`_steward_denial`).
    """
    if not gate_enabled():
        return None
    via_cloudflare = is_via_cloudflare(request)
    token = presented_token(request)
    if not via_cloudflare and token:
        registry = driver_registry()
        if registry is None:
            if ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN):
                return None
        else:
            row = _lookup_token(registry, token)
            if row is not None:
                return _steward_denial(request, row)
    email = cf_access.email_from_request_headers(request.headers, request.cookies)
    if email:
        return None if email in WRITERS else WRITE_DENIED_NOT_A_WRITER
    if token:
        return WRITE_DENIED_BAD_ADMIN_TOKEN
    return WRITE_DENIED_NOT_AUTHENTICATED


def request_can_write(request: Request) -> bool:
    """Whether a request is authorized to write (the verdict alone).

    SINGLE attempt by design: this is called from `async` handlers (`/api/me`,
    `api/project_routers.py`), so it must not sleep on the loop. A registry
    lookup the write lock refuses still surfaces as `StateWriteBusy` (re-typed in
    `_lookup_token`), which the app-level handler answers 503 + `Retry-After` -
    the caller retries; this function does not.
    """
    return write_denial_reason(request) is None


# ── The ONE bounded retry of a write verdict ─────────────────────────────────
# How many times ONE write verdict re-runs its driver-registry lookup when
# SQLite refuses the lock. Deliberately BOUNDED and small: `lookup_token` opens
# its connection without `timeout=` (`core/db_manager.py`), so a single attempt
# already spends pysqlite's 5 s budget before raising, and this runs on the
# threadpool for EVERY mutating request - two attempts bound the gate's
# worst-case stall to ~2x that budget. A writer still holding the lock past both
# is contention to REPORT as retryable, not to queue the whole API behind
# (`iss-d7efeef1c8624afd`). The numbers live HERE and nowhere else: a second copy
# in a caller is a second budget (`iss-2acb3052e3a84d6c`).
_GATE_LOOKUP_ATTEMPTS = 2
# Breathe between those attempts: the holder is usually committing right then, so
# yielding briefly is cheaper than re-entering the connection's 5 s wait.
_GATE_LOOKUP_PAUSE_SECONDS = 0.25


def write_verdict(request: Request):
    """`write_denial_reason`, retried ONLY while SQLite refuses a lock.

    A WORKER-THREAD call, never the event loop: it SLEEPS between attempts, and
    the verdict itself is not free (one connection open/close plus a throttled
    "last seen" COMMIT - measured as 2.81 s of a loop stall in
    `iss-ecea53516eb543c4`). The write gate wraps it in `run_in_threadpool`;
    `require_writer` / `require_reader` are sync dependencies, which FastAPI
    already runs on the threadpool.

    WHAT IT RETRIES, exactly two shapes and nothing else:

    * `RegistryLookupBusy` - the typed refusal `_lookup_token` raises when the
      token lookup itself could not take the write lock;
    * a BARE `sqlite3.OperationalError` that `_is_write_lock_error` classifies,
      because a lock refusal can land ANYWHERE in the verdict: `driver_registry()`
      CONSTRUCTS the registry on first use per process/db (`executescript` of the
      schema plus a `BEGIN IMMEDIATE` seed), so that write can be refused before
      a lookup ever happens. The write gate's original loop wrapped the whole
      verdict in `except OperationalError` for exactly this reason, and dropping
      it turned that input from a 503 into a bare 500 (`iss-2acb3052e3a84d6c`).

    Everything else propagates untouched after ONE attempt: `no such table:
    drivers`, a `RuntimeError`, and - specifically - every OTHER
    `StateWriteBusy`, which already spent its own bounded budget. `DriverStampBusy`
    is also an `sqlite3.OperationalError` carrying SQLite's own `database is
    locked` wording and is raised `from` a lock error, so it would satisfy either
    of the naive predicates; the `isinstance(..., StateWriteBusy)` guard below is
    what keeps this loop from doubling a bounded wait.

    COST, measured by a non-author reviewer against a real lock: ONE lookup that
    waits out pysqlite's 5 s patience twice took **10.26 s for exactly 2
    lookups**, so this budget's worst case is ~2x that patience plus the 0.25 s
    pause - and a mutating request on the main app can pay it TWICE, once in the
    `write_gate` middleware and again in a route's `Depends(require_writer)`
    verdict. That is deliberate: the alternative measured worse (2.81 s of event
    loop stall per request, `iss-ecea53516eb543c4`), and a writer still holding
    the lock past the budget gets a retryable answer instead of queueing the
    whole API behind it.
    """
    last_error = None
    for attempt in range(1, _GATE_LOOKUP_ATTEMPTS + 1):
        try:
            return write_denial_reason(request)
        except RegistryLookupBusy as refusal:
            last_error = refusal
        except sqlite3.OperationalError as error:
            if isinstance(error, StateWriteBusy) or not _is_write_lock_error(error):
                # A `StateWriteBusy` subclass is not "a bare OperationalError":
                # `DriverStampBusy` was retried inside its own stamp budget, and
                # a second retry here would be a second budget for one refusal.
                raise
            last_error = error
        if attempt < _GATE_LOOKUP_ATTEMPTS:
            time.sleep(_GATE_LOOKUP_PAUSE_SECONDS)
    raise StateWriteBusy(
        f"{STATE_WRITE_BUSY_CODE}: the write gate could not read the driver "
        f"registry - another writer held SQLite's write lock for all "
        f"{_GATE_LOOKUP_ATTEMPTS} attempts and nothing was changed; retry the same "
        f"request after {STATE_WRITE_BUSY_RETRY_AFTER} s",
        STATE_WRITE_BUSY_RETRY_AFTER) from last_error


def denial_body(code: str) -> dict:
    """403 body for a denial code. `detail` keeps the flat string shape every
    other api/ error uses; `code` is the stable machine-readable sibling the
    SPA maps to localized text."""
    return {"detail": DENIAL_MESSAGES[code], "code": code}


def require_writer(request: Request) -> None:
    """FastAPI dependency: 403 unless the request may write. Locks read (GET)
    endpoints to writers. Bypassed in test mode, mirroring the write_gate
    middleware so the test suite's TestClient is unaffected.

    A sync dependency, so FastAPI runs it on the threadpool - which is why it may
    use the RETRYING verdict (`write_verdict`, which sleeps between attempts).
    """
    if getattr(request.app.state, "_test_mode", False):
        return
    code = write_verdict(request)
    if code:
        raise HTTPException(status_code=403, detail=DENIAL_MESSAGES[code])


def require_reader(request: Request) -> None:
    """FastAPI dependency: 403 unless the request may read a PRIVATE record.

    The identity verdict is IDENTICAL to `require_writer` — whoever may read the
    notebooks is whoever may write — but the wording is about reading.
    `require_writer`'s copy says "to make changes", and that copy was being sent
    to read requests; a reader who is refused must be told what was refused.

    The stable code travels in `X-AItelier-Denial` rather than in the body: the
    body keeps the flat `{"detail": "..."}` shape `require_writer` already had,
    and the header lets a client tell a read refusal from a write refusal without
    parsing prose.

    Sync, like `require_writer`, so the retrying verdict is on the threadpool.
    """
    if getattr(request.app.state, "_test_mode", False):
        return
    code = write_verdict(request)
    if code:
        read_code = _READ_DENIAL_CODES[code]
        raise HTTPException(status_code=403,
                            detail=DENIAL_MESSAGES[read_code],
                            headers={"X-AItelier-Denial": read_code})


def may_read_private(request: Request) -> bool:
    """Whether THIS request's identity may read a project nobody has opened.

    Identical verdict to `require_reader`/`require_writer` — whoever may read the
    notebooks is whoever may read an unopened project — but returned as a bool so
    the State transport can record it on the service and `core.state_commands.execute`
    can consult it WITHOUT going through the route guard. That placement is what
    makes project privacy survive the guard-shape hole: a forged route that makes
    the guard stand down cannot make this decision, because it is taken once per
    request from the raw credential and stored on the shared service. Test mode and
    an unconfigured gate mean trusted, exactly as every other verdict does.
    """
    if getattr(request.app.state, "_test_mode", False):
        return True
    if not gate_enabled():
        return True
    return write_denial_reason(request) is None


# The coarse run states an anonymous reader may see in `status`. Every one is a
# bare label: none carries the ':' narrative suffix the scheduler appends
# (`running:<step>`, `checkpoint:<label>`, `failed:<reason>`). `checkpoint` and
# `waiting_user_approval` are the two more the shipped dashboard already renders
# (web/src/lib/format.ts `statusIcon`); the rest is the run lifecycle.
PUBLIC_STATUS_LABELS = frozenset({
    "completed", "failed", "running", "pending", "planning", "paused",
    "checkpoint", "waiting_user_approval",
})


def _public_status(value):
    """Reduce a raw run status to a coarse label from PUBLIC_STATUS_LABELS.

    `status` is the run's raw operator text: a run id, a budget sentence, a
    pasted review verdict, product-decision prose. The anonymous catalog keeps
    the structural row but not that narrative, so the suffix after ':' is dropped
    and anything outside the fixed set becomes `unknown` rather than passing
    through. None and empty stay None so an unset status is still unset.
    """
    if value is None or value == "":
        return value
    label = str(value).split(":", 1)[0].strip()
    return label if label in PUBLIC_STATUS_LABELS else "unknown"


def execution_progress(request: Request, row: dict) -> dict:
    """Keep public progress separate from private source/context metadata.

    A private reader (`may_read_private`) gets the row back unchanged. Everyone
    else gets only the whitelisted structural fields, and their `status` is
    reduced to a coarse label (see `_public_status`) so the run's narrative
    never reaches an anonymous caller.
    """
    if may_read_private(request):
        return row
    fields = {"id", "project_id", "name", "status", "config_name", "config_label",
              "created_at", "updated_at", "started_at", "completed_at", "priority",
              "current_project_step", "current_node", "latest_status", "latest_step",
              "last_update", "task_count", "completed_count", "running_count",
              "failed_count", "pending_count", "task_summary", "cache_stats",
              "has_task_loop", "is_authoring", "repo_less", "step_count",
              "completed_steps", "failed_steps", "active_step",
              "idle_seconds", "liveness_from", "stalled"}
    public = {key: value for key, value in row.items() if key in fields}
    if "status" in public:
        public["status"] = _public_status(public["status"])
    return public
