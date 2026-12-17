"""MCP endpoint — expose AItelier's pipeline surface to any MCP-speaking host.

Mounted at `/mcp` on the same FastAPI app as the rest of the control plane, so it
inherits the container's live singletons (SkillFlow, ToolLoader, AgentConfigs, the
config registry) instead of reconstructing them. That is the whole reason it lives
in-process: a host-side proxy would have to re-expose every one of these through
HTTP first.

Consumed by DeepSeek Harness through `@deepseek-ai/dsh-mcp-client`:

    - id: mcp-aitelier
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: aitelier
        transport: streamable-http
        url: http://aitelier:4444/mcp

…and by anything else that speaks streamable-HTTP MCP.

── AUTHORIZATION: WHY THIS FILE HAS ITS OWN GATE ────────────────────────────────

`api/main.py:write_gate` decides by HTTP METHOD — `{GET, HEAD, OPTIONS}` pass, the
rest need a writer. MCP streamable-HTTP sends EVERY tool call, read or write, as
`POST /mcp`. The method carries no information here, so a path-level gate has only
two settings and both are wrong:

  - leave `/mcp` gated  → `list_pipelines` demands a writer token
  - exempt `/mcp`       → `edit_pipeline` runs with NO authorization at all

So the gate moves to the tool. Every tool declares `kind="read"` or `kind="write"`,
and `_authorize` re-applies exactly the same `authz` verdict the middleware would
have. The middleware exemption for this path (in `api/main.py`) is what makes reads
work; this function is what keeps writes closed. Those two changes only make sense
together — neither is safe alone.

It fails CLOSED: `_TOOL_KIND` has no default, and `test_mcp_router.py` asserts every
registered tool appears in it. A tool added without a declaration cannot quietly
become world-writable; it raises at import.
"""

from __future__ import annotations

import functools
import hmac
import inspect
import logging
import os
from typing import Callable

from typing import Annotated

import anyio.to_thread

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from api import authz
from core.state_graph import StateWriteBusy
from core.tool_guards import (bad_config_name, bad_tool_name,
                              tool_source_error)

# Every tool's authorization class. No default on purpose — see the module
# docstring. `read` answers questions; `write` changes state on disk, in the
# registry, or in the run table.
_TOOL_KIND: dict[str, str] = {}
# State goals/evidence may contain private product plans: reads require a writer.
_PRIVATE_READ_TOOLS = frozenset({
    "state_graph_read", "trace_list", "trace_search", "trace_read", "get_step_output",
    "novel_ledger_query",   # novel content is private (commercial source)
})
_DIRECTOR_ACTIONS = frozenset({
    "send_director_message", "list_director_messages",
    "acknowledge_director_message", "resolve_director_message",
})

# The event loop the endpoint runs on, captured at lifespan open so a tool
# body executing in a worker thread can still schedule background work.
_MAIN_LOOP = None
# Strong refs to in-flight background drivers: asyncio keeps only a weak
# reference to a bare task, so one dropped here would be garbage-collected
# mid-run and the pipeline would stop moving for no visible reason.
_DRIVERS: set = set()
# One process-local driver attachment per run, including reconnects.
import threading as _threading
_DRIVER_GUARD = _threading.RLock()
_DRIVERS_BY_RUN: dict = {}


# Published parameter descriptions. Not applied wholesale — these three are where
# guessing wrong costs a round trip: WHICH id a run-taking tool wants, WHICH
# spelling of a pipeline's name, and WHICH of a graph's step ids. `Annotated` +
# `Field` is how FastMCP gets a description into the JSON schema; a bare `str`
# publishes a typed field with nothing in it, which is what all ~40 parameters
# were.
RunId = Annotated[str, Field(description=(
    "A skillflow run_id, or a project_id. A project id resolves to that "
    "project's NEWEST run and the answer echoes which run it used. list_runs "
    "returns both."))]
ConfigName = Annotated[str, Field(description=(
    "A pipeline name exactly as list_pipelines returns it. That is the graph's "
    "DECLARED name, which is not always its file name — configs/dpe_default.yaml "
    "declares 'dpe_default_v2', and dpe_game has no file at all."))]
ConfigFilter = Annotated[str, Field(description=(
    "Optional filter: only runs of this pipeline (a name from list_pipelines). "
    "Empty means every pipeline."))]
StepId = Annotated[str, Field(description=(
    "A step id from this run's graph — the `steps` list of get_run_summary or of "
    "get_pipeline. The graph's id ('t_impl', '5_review'), not a display label."))]
StepFilter = Annotated[str, Field(description=(
    "Optional filter: only rows from this step id (see get_run_summary's "
    "`steps`). Empty means every step."))]


class ToolDenied(Exception):
    """The caller may not run this tool. Surfaces to the model as a tool error."""


class TunnelDenied(ToolDenied):
    """The public tunnel route refused the caller for lack of its external token.

    Distinct from the other denials because `_wrap` renders it for the one
    onboarding probe (`driver_whoami`) as an anonymous answer instead of a bare
    denial; every other tool still receives the denial text.
    """


# What an unauthenticated MCP caller needs to know to get a credential. Both
# the denial texts and `driver_whoami`'s anonymous answer point here, so a
# caller can find the onboarding path from the error itself. None of these
# strings says whether a token is configured or whether a presented token
# matched: the same text is returned for every denial of a given route.
DRIVER_IDENTITY_DOC = "docs/driver-identity.md"
DRIVER_SELF_REGISTER_COMMAND = (
    'python3 scripts/driver_token.py self-register <id> --display-name "<name>"')
EXTERNAL_TOKEN_HEADER = "X-AItelier-MCP-External-Token"
ONBOARDING_TOOLS = frozenset({"driver_whoami"})


def _tunnel_denial_message(name: str) -> str:
    """Generic denial for the public tunnel route, independent of token state."""
    return (
        f"unauthorized: tool '{name}' over the public tunnel requires the "
        f"external token in the {EXTERNAL_TOKEN_HEADER} header. For a registered "
        f"driver credential see {DRIVER_IDENTITY_DOC} and run "
        f"`{DRIVER_SELF_REGISTER_COMMAND}`.")


def _credential_guidance(request=None) -> str:
    """Credential kinds accepted on the caller's route, with the doc/command.

    A Cloudflare request (`Cf-Ray` or an Access JWT) rejects driver/admin token
    headers outright, so name the one credential that can pass there instead
    of suggesting a header accepted off-tunnel only.
    """
    if authz.is_via_cloudflare(request):
        kinds = (
            f"an allowlisted Cloudflare Access login on this Cloudflare route "
            f"(registered driver tokens in {authz.DRIVER_TOKEN_HEADER} and the "
            f"owner CLI admin token in {authz.ADMIN_TOKEN_HEADER} are accepted "
            f"off-tunnel only)")
    else:
        kinds = (
            f"a registered driver token in {authz.DRIVER_TOKEN_HEADER}, the "
            f"owner CLI admin token in {authz.ADMIN_TOKEN_HEADER} (off-tunnel "
            f"only), or an allowlisted Cloudflare Access login")
    return (
        f"Expected credential: {kinds}. Driver setup: {DRIVER_IDENTITY_DOC} and "
        f"`{DRIVER_SELF_REGISTER_COMMAND}`.")


def driver_onboarding() -> dict:
    """Public onboarding hint attached to an anonymous `driver_whoami` answer."""
    return {
        "summary": (
            "No credential was recognized on this call. To act as a registered "
            f"driver, read {DRIVER_IDENTITY_DOC} and run "
            f"`{DRIVER_SELF_REGISTER_COMMAND}`."),
        "doc": DRIVER_IDENTITY_DOC,
        "command": DRIVER_SELF_REGISTER_COMMAND,
        "expected_credentials": {
            "registered_driver": authz.DRIVER_TOKEN_HEADER,
            "owner_cli_off_tunnel": authz.ADMIN_TOKEN_HEADER,
            "public_tunnel": EXTERNAL_TOKEN_HEADER,
        },
    }


def anonymous_driver_whoami(enabled=None) -> dict:
    """What `driver_whoami` answers when the call carries no verifiable identity."""
    return {
        "enabled": enabled,
        "kind": "anonymous",
        "actor": None,
        "driver_id": None,
        "is_admin": False,
        "onboarding": driver_onboarding(),
    }


def _driver_identity_enabled():
    try:
        return authz.driver_registry() is not None
    except Exception:
        return None


class ToolError(Exception):
    """A tool cannot answer, for a reason the caller can act on.

    Caught centrally in `_wrap`. Deep helpers used to signal failure by RETURNING a
    sentinel (`_load_roles` answered `{"__error__": "<msg>"}` on unreadable JSON) —
    which no caller checked, so `list_roles` called `.get()` on the message string
    and the AttributeError escaped as a raw traceback, delivering neither the
    diagnosis nor a usable error. A raise cannot be ignored by omission.
    """


def _request_from(ctx: Context):
    """The live Starlette request behind this MCP call, when there is one.

    stateless_http mode hands the request through the session context. A missing
    request means the call did not arrive over HTTP (a direct unit-test call), and
    the caller decides what that means — this function never guesses.
    """
    try:
        return ctx.request_context.request
    except Exception:
        # No request object is NO CREDENTIAL. Every caller must read this as
        # untrusted; anything else turns "could not acquire the credential" into
        # a way of being trusted.
        return None


# A DISTINCT credential for remote agents that reach us over the PUBLIC edge
# (the Cloudflare tunnel). The admin token is deliberately rejected when a
# request carries `Cf-Ray` / an Access JWT (see `api/authz.py`), so a leaked
# token cannot be replayed through the public edge — right for the host CLI,
# which reaches the origin off-tunnel. But a remote agent has no other way to
# prove authority, and this endpoint is already on the public internet. So an
# operator who wants one sets this token; when set, it gates the PUBLIC MCP
# surface — reads included, since pipeline source, prompts and the trace are
# not safe open — while the loopback path (dsh, the CLI) keeps its ordinary
# verdict. Strong-random + revocable (clear the env var); it is not rotated.
_EXTERNAL_TOKEN = os.getenv("AITELIER_MCP_EXTERNAL_TOKEN", "").strip()


def _external_token_ok(request) -> bool:
    headers = getattr(request, "headers", None)
    token = (headers.get(EXTERNAL_TOKEN_HEADER, "")
             if headers is not None else "")
    return bool(_EXTERNAL_TOKEN and token
                and hmac.compare_digest(token, _EXTERNAL_TOKEN))


def _mcp_may_read_private(request) -> bool:
    """Use the same credential for State visibility that authorized this MCP call."""
    if _EXTERNAL_TOKEN and authz.is_via_tunnel(request):
        return _external_token_ok(request)
    return authz.may_read_private(request)


def _authorize(name: str, ctx: Context | None) -> None:
    """Apply the same verdict `write_gate` would have, per tool rather than per path."""
    kind = _TOOL_KIND.get(name)
    if kind is None:
        # Unreachable through `tool()`, which registers the kind. Belt and braces:
        # an unknown tool is never a read.
        raise ToolDenied(f"tool '{name}' declares no authorization class")
    request = None if ctx is None else _request_from(ctx)
    if _EXTERNAL_TOKEN and authz.is_via_tunnel(request):
        # A configured external token gates the public TUNNEL (Cf-Ray) — reads
        # included: pipeline source, prompts and the trace are not safe open on
        # the public internet. An Access JWT (Cf-Access-Jwt-Assertion) without
        # Cf-Ray is Access auth, not the tunnel, and falls through to the
        # ordinary write gate below.
        if not _external_token_ok(request):
            _h = getattr(request, "headers", None) or {}
            logging.getLogger("aitelier.mcp_auth").warning(
                "deny '%s': host=%r cf_ray=%r access_jwt=%r ext_token=%r",
                name, _h.get("host"), _h.get("cf-ray"),
                _h.get("cf-access-jwt-assertion") is not None,
                _h.get("x-aitelier-mcp-external-token") is not None)
            raise TunnelDenied(_tunnel_denial_message(name))
        return
    if kind == "read" and name not in _PRIVATE_READ_TOOLS:
        return
    if not authz.gate_enabled():
        return          # local dev: the gate is inactive for the whole app
    if request is None:
        # No request object means NO CREDENTIAL, whatever this tool does. A read
        # that stayed private is refused here exactly like a write: "there was no
        # request to check" must never be a reason to proceed.
        if kind == "write":
            raise ToolDenied(
                f"'{name}' changes state and this call carries no verifiable "
                f"identity; {_credential_guidance()}")
        raise ToolDenied(
            f"'{name}' reads private state and this call carries no verifiable "
            f"identity; {_credential_guidance()}")
    if not authz.request_can_write(request):
        code = authz.write_denial_reason(request)
        # `detail` is denial_body's human-message key ("message" was a guess, and
        # the .get fallback silently shipped the bare code to the model — live DSH
        # run 2026-08-24 showed `denied: write_denied_not_authenticated`). Keep the
        # code too: the message alone doesn't grep. The credential guidance names
        # the accepted credential kinds and the onboarding doc/command.
        body = authz.denial_body(code)
        raise ToolDenied(
            f"{body.get('detail', code)} ({code}); "
            f"{_credential_guidance(request)}")


def _wrap(mcp: FastMCP, fn: Callable, name: str) -> Callable:
    """Authorize, then run. Errors come back as text the model can act on.

    The context is taken from the server's per-request contextvar, NOT from a `ctx`
    parameter. Both routes were tried and the parameter one is a trap twice over:
    `functools.wraps` makes `inspect.signature` report the WRAPPED function's
    params, so FastMCP never saw a `ctx` to inject and every write was denied the
    moment the gate came on — and publishing a corrected signature then leaked
    `ctx` into the tool's input schema, inviting the model to pass a value for it.
    `get_context()` reads the same request without touching the tool's contract.
    """
    @functools.wraps(fn)
    async def _inner(*args, **kwargs):
        try:
            await anyio.to_thread.run_sync(
                _authorize, name, mcp.get_context())
        except ToolDenied as e:
            if name in ONBOARDING_TOOLS and isinstance(e, TunnelDenied):
                # The onboarding probe answers an unauthenticated tunnel caller
                # usefully (kind=anonymous plus how to self-register), without
                # running the tool body or weakening the gate for every other
                # tool. The credential-guidance text is in the payload too.
                # Read the feature flag off the loop like `_authorize`: the
                # registry lookup touches the secret file and SQLite.
                enabled = await anyio.to_thread.run_sync(_driver_identity_enabled)
                return anonymous_driver_whoami(enabled)
            action = kwargs.get("action")
            if action is None and args:
                action = args[0]
            if name in {"state_graph_read", "state_graph_write"} and action in {
                    "send_director_message", "list_director_messages",
                    "acknowledge_director_message", "resolve_director_message"}:
                from core.director_messaging_protocol import DirectorMessageError
                return {"result": DirectorMessageError("unauthorized").as_dict()}
            if name in {"state_graph_read", "state_graph_write"}:
                from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
                raise MCPToolError(f"denied: {e}") from e
            return {"error": f"denied: {e}"}
        except StateWriteBusy as busy:
            # The authorization verdict could not READ the driver registry:
            # another writer held SQLite's write lock, so this call was never
            # authorized (or denied) and nothing ran. `api.authz._lookup_token`
            # re-typed the refusal, and on an HTTP route
            # `api.state_http.apply_state_write_busy` would answer it 503 +
            # `Retry-After` with the shared busy body - but FastMCP returns a
            # tool FAILURE as a result, so there is no status line and no
            # header to carry any of it (`iss-2acb3052e3a84d6c`). The same
            # machine-readable fields ride in the result instead, alongside the
            # message, which names the code and the wait in prose too.
            return {"error": str(busy), "code": busy.code,
                    "retry_after": busy.retry_after}
        try:
            # Every tool body but `wait_for_run` is SYNCHRONOUS, and some of them are
            # slow: run_pipeline shells out to git (workspace setup), the edit tools
            # re-register a graph, export reads every tool file. Awaiting those
            # inline pinned the uvicorn loop for their whole duration — SSE streams
            # stopped flushing, the web UI hung, and the scheduler's cross-thread
            # notification callbacks queued unexecuted. One MCP call could freeze the
            # entire control plane. Auth also runs off-loop above: credential lookup
            # may write SQLite diagnostics. Capture the request context before dispatch;
            # AnyIO propagates contextvars to both authorization and body workers.
            if inspect.iscoroutinefunction(fn):
                return await fn(*args, **kwargs)
            return await anyio.to_thread.run_sync(
                functools.partial(fn, *args, **kwargs))
        except ToolError as e:
            return {"error": str(e)}
    return _inner


def _install_director_call_guard(mcp: FastMCP) -> None:
    """Authorize director actions before FastMCP validates nested arguments."""
    manager = mcp._tool_manager
    call_tool = manager.call_tool

    async def guarded_call_tool(name, arguments, context=None, convert_result=False):
        if name in {"state_graph_read", "state_graph_write"} and isinstance(arguments, dict):
            action = arguments.get("action")
            if action in _DIRECTOR_ACTIONS:
                try:
                    await anyio.to_thread.run_sync(_authorize, name, context)
                except ToolDenied:
                    code = "unauthorized"
                else:
                    if isinstance(arguments.get("arguments"), dict):
                        return await call_tool(name, arguments, context=context,
                                               convert_result=convert_result)
                    code = "invalid_request"
                from core.director_messaging_protocol import DirectorMessageError
                result = {"result": DirectorMessageError(
                    code, message="arguments: must be an object" if code == "invalid_request" else None).as_dict()}
                if convert_result:
                    tool = manager.get_tool(name)
                    return tool.fn_metadata.convert_result(result)
                return result
        return await call_tool(name, arguments, context=context,
                               convert_result=convert_result)

    manager.call_tool = guarded_call_tool


# Hosts this endpoint will answer to. The SDK enforces DNS-rebinding protection by
# rejecting an unexpected `Host` header with 421 — worth keeping, because the port
# is published on the host's loopback and a browser tricked into posting there
# would otherwise reach the read tools. But the default list knows nothing about
# this deployment, so a correct `url:` in cordis.yml would 421 with a message the
# operator sees only in the container log. Name the real hosts instead:
#   - aitelier:*     the docker service name DSH connects to over the shared network
#   - localhost:* / 127.0.0.1:*   the published loopback port (CLI, local clients)
#   - testserver     Starlette's TestClient
# `:*` is the SDK's wildcard-port form. Extend with AITELIER_MCP_ALLOWED_HOSTS
# (comma-separated) for a tunnel hostname.
_DEFAULT_ALLOWED_HOSTS = ["aitelier:*", "localhost:*", "127.0.0.1:*",
                          "localhost", "127.0.0.1", "aitelier", "testserver"]


def _allowed_hosts() -> list[str]:
    extra = [h.strip() for h in
             os.getenv("AITELIER_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return _DEFAULT_ALLOWED_HOSTS + extra


def build_mcp() -> FastMCP:
    """Construct the MCP server with every AItelier tool registered.

    Stateless + JSON responses: the endpoint holds no per-client session, so a DSH
    restart, a second client, or an interleaved CLI call all behave identically —
    the same property `skillflow-mcp` gets from reconnecting by `run_id`.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    # streamable_http_path="/" because the caller mounts the BARE ASGI app at
    # "/mcp" (see api/main.py). It is unused in that path but keeps a standalone
    # `streamable_http_app()` — used by tests and by anyone serving this directly
    # — from composing to "/mcp/mcp".
    mcp = FastMCP("aitelier", stateless_http=True, json_response=True,
                  streamable_http_path="/",
                  transport_security=TransportSecuritySettings(
                      enable_dns_rebinding_protection=True,
                      allowed_hosts=_allowed_hosts(),
                      allowed_origins=_allowed_hosts()))

    def tool(name: str, kind: str, description: str):
        def deco(fn):
            _TOOL_KIND[name] = kind
            mcp.add_tool(_wrap(mcp, fn, name), name=name,
                         description=description)
            return fn
        return deco

    _register_read_tools(tool)
    _register_bundle_tools(tool)
    _register_edit_tools(tool)
    _register_run_tools(tool, mcp)
    _register_wait_tool(tool, mcp)
    _register_trace_tools(tool)
    _register_lifecycle_tools(tool)
    _register_model_tools(tool)
    _register_novel_tools(tool)
    from api.state_graph_tools import register_state_tools
    register_state_tools(tool, mcp)
    _install_director_call_guard(mcp)

    @mcp.prompt(name="pipeline_workflow",
                description="How and when to use AItelier's pipeline engine")
    def _pipeline_workflow_prompt() -> str:
        return (
            "AItelier runs deterministic, auditable multi-step pipelines. Use it when you need a "
            "reproducible workflow (research → architect → plan → implement → verify), not a quick "
            "one-off edit.\n"
            "Generate a pipeline: generate_pipeline(description) → wait_for_run → answer_checkpoint "
            "at its design review; on completion list_pipelines shows it as gen_<slug>.\n"
            "Run: list_pipelines → run_pipeline(config) → wait_for_run(run_id).\n"
            "Checkpoints: when a run pauses, answer_checkpoint(run_id, 'approve'|'reject', feedback).\n"
            "Inspect: get_run_summary / get_run_status / trace_list / trace_read / get_step_output.\n"
            "Edit a generated pipeline: edit_pipeline / edit_role / edit_template / edit_tool, then "
            "run_pipeline + wait_for_run to test-drive it before relying on it."
        )

    return mcp


# ── Novel ledger (history lookup) ───────────────────────────────────────────
# Bible cards are CURRENT STATE (in the state_probe context pack); per-chapter
# history is the append-only novel/ledger/. Same query as the HTTP route
# GET /api/projects/{id}/novel/ledger and the internal `ledger_query` tool.

def _register_novel_tools(tool):
    @tool("novel_ledger_query", "read",
          "Look up a novel project's per-chapter HISTORY (append-only ledger) - "
          "e.g. what a character's injury was in chapter 8, which hints a thread "
          "got, when someone last appeared. Current state is already in the "
          "chapter context pack (step `probe`, novel_context.md); use this for "
          "history only, never by reading old bible history blocks. Filters: "
          "kind (characters|factions|settings|threads|arcs), name (canonical "
          "entity name), chapter / chapter_from / chapter_to, field (substring "
          "of a changed key, e.g. 右臂), entry_type (event|create|appearance|"
          "register|hint|resolve|abandon|node_completed|note), limit (newest "
          "rows kept; default 50, max 200). Private read.")
    def novel_ledger_query(project_id: str, kind: str = "", name: str = "",
                           chapter: int | None = None,
                           chapter_from: int | None = None,
                           chapter_to: int | None = None, field: str = "",
                           entry_type: str = "", limit: int = 50) -> dict:
        import api.dependencies as deps
        from api.novel_routers import LedgerLookupError, ledger_lookup
        try:
            return ledger_lookup(
                project_id, db=deps.get_db_manager(),
                ws=deps.get_workspace_manager(), kind=kind, name=name,
                chapter=chapter, chapter_from=chapter_from,
                chapter_to=chapter_to, field=field, entry_type=entry_type,
                limit=limit)
        except LedgerLookupError as e:
            return {"error": str(e)}


# ── Model routing tools ──────────────────────────────────────────────────────
# The same operations api/model_routers.py exposes over REST, because a rule
# only one surface enforces is not a rule: both call core/model_registry, which
# is where the refusals live.

def _register_model_tools(tool):
    from core import model_registry as reg

    def _guard(fn, *args, **kwargs):
        # Refusals come back as `error` text rather than raising: the registry's
        # messages say what to do instead ("unmap it from those models first"),
        # and that sentence is the part a model can act on.
        try:
            return fn(*args, **kwargs)
        except reg.RegistryError as e:
            return {"error": str(e)}

    @tool("get_available_models", "read",
          "Every MODEL this deployment serves, its ordered ENDPOINTS, and "
          "whether each can actually serve right now (provider registered / "
          "key present / usage window parked). Three levels: a provider is a "
          "host ('ark'), an endpoint is one place to call "
          "('ark/deepseek-v4-flash'), a model is an ordered list of endpoints "
          "('flash'). agent_configs name MODELS, never endpoints — start here "
          "before editing a role's model.")
    def get_available_models() -> dict:
        return reg.list_models()

    @tool("list_providers", "read",
          "The registered endpoints: name, base URL, the NAME of the secret "
          "each reads, and which models it currently serves.")
    def list_providers() -> dict:
        return reg.list_providers()

    @tool("add_provider", "write",
          "Register a provider (a host: base URL + the NAME of the secret it "
          "reads). `api_key_env` is a NAME, not the key — keys are never set "
          "through this API. Registering a provider routes nothing to it; "
          "follow with map_model.")
    def add_provider(name: str, base_url: str, api_key_env: str = "") -> dict:
        return _guard(reg.add_provider, name, base_url, api_key_env)

    @tool("update_provider", "write",
          "Change a registered endpoint's base URL or the name of the secret "
          "it reads. Omitted fields are left alone.")
    def update_provider(name: str, base_url: str = "",
                        api_key_env: str | None = None) -> dict:
        return _guard(reg.update_provider, name, base_url, api_key_env)

    @tool("delete_provider", "write",
          "Remove a provider. Refused while any model still has an endpoint "
          "served by it — an unregistered provider reaches litellm as a bare "
          "provider/model-id it cannot place, and that error does NOT fail "
          "over.")
    def delete_provider(name: str) -> dict:
        return _guard(reg.delete_provider, name)

    @tool("add_model", "write",
          "Create a MODEL with its ordered endpoints. ORDER IS POLICY: calls "
          "bind to the first, the rest are tried only when one fails, so put a "
          "pay-as-you-go endpoint LAST — it is what makes a spent token plan a "
          "slowdown rather than a stop.")
    def add_model(name: str, endpoints: list[str]) -> dict:
        return _guard(reg.add_model, name, endpoints)

    @tool("map_model", "write",
          "Point an existing model at one more endpoint ('provider/model-id'). "
          "`position` inserts rather than appends; leave it out to append. The "
          "provider must already be registered.")
    def map_model(model: str, endpoint: str,
                  position: int | None = None) -> dict:
        return _guard(reg.map_model, model, endpoint, position)

    @tool("unmap_model", "write",
          "Remove one endpoint from a model. Refused when it is the last one — "
          "a model that resolves to nothing fails at its first call.")
    def unmap_model(model: str, endpoint: str) -> dict:
        return _guard(reg.unmap_model, model, endpoint)

    @tool("delete_model", "write",
          "Remove a model entirely. Refused while any agent_config "
          "or tool still references it, because that breakage would surface at "
          "the first LLM call with an error pointing at the route table rather "
          "than at the config that still names it.")
    def delete_model(name: str) -> dict:
        return _guard(reg.delete_model, name)


# ── Read tools ───────────────────────────────────────────────────────────────

def _register_read_tools(tool):

    @tool("list_pipelines", "read",
          "List every registered pipeline (config) with its repo mode, whether the "
          "scheduler drives it, and whether it was generated by pipeline_forge. "
          "Start here — the names it returns are the `config` argument everywhere else.")
    def list_pipelines() -> dict:
        from api.dependencies import get_config_registry
        out = []
        for m in get_config_registry().list():
            out.append({
                "config": m.config_name,
                "generated": m.config_name.startswith("gen_"),
                "scheduler_owned": bool(getattr(m, "scheduler_owned", False)),
                "repo_mode": getattr(m, "repo_mode", None),
                "description": getattr(m, "description", "") or "",
                "input_hint": getattr(m, "input_hint", "") or "",
            })
        return {"pipelines": sorted(out, key=lambda p: p["config"])}

    @tool("get_pipeline", "read",
          "Read one pipeline's graph YAML plus the names of its roles, templates and "
          "tools. This is the source of truth for `edit_pipeline`.")
    def get_pipeline(config: ConfigName) -> dict:
        src = _config_source(config)
        if src is None:
            return {"error": f"no pipeline '{config}' — call list_pipelines"}
        if src["kind"] == "misnamed":
            return {"error": src["origin"] + "."}
        import yaml
        path = src["path"]
        if path is not None:
            text = path.read_text(encoding="utf-8")
            data = yaml.safe_load(text) or {}
        else:
            # Nothing on disk declares this graph — it is composed at boot, or it
            # ships inside skillflow. The LIVE graph is then the only artefact, so
            # serialise the one that actually runs rather than refusing.
            data = _live_graph_dict(config)
            if data is None:
                return {"error": f"'{config}' is registered but its graph could not "
                                 f"be read back ({src['origin']})"}
            text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        steps = data.get("steps") or []
        return {
            "config": config,
            "path": str(path) if path is not None else None,
            "source": src["origin"],
            "editable": path is not None and not _is_builtin(path),
            "graph_yaml": text,
            "steps": [{"id": s.get("id"), "type": s.get("step_type"),
                       "agent_config": s.get("agent_config"),
                       "tool_name": s.get("tool_name")}
                      for s in steps if isinstance(s, dict)],
        }

    @tool("list_roles", "read",
          "List the agent roles (model + template + tools) a pipeline's agent steps "
          "use. For a generated pipeline these live in <slug>.roles.json.")
    def list_roles(config: ConfigName) -> dict:
        roles, err = _roles_or_error(config)
        if err:
            return err
        return {"config": config,
                "roles": [{"role": k,
                           "model": (v or {}).get("model"),
                           "template": (v or {}).get("template"),
                           "tools": (v or {}).get("tools") or []}
                          for k, v in sorted(roles.items())]}

    @tool("get_role", "read",
          "Read one role's full config, including its system prompt.")
    def get_role(config: ConfigName, role: str) -> dict:
        roles, err = _roles_or_error(config)
        if err:
            return err
        if role not in roles:
            return {"error": f"no role '{role}' in '{config}'. "
                             f"Have: {', '.join(sorted(roles))}"}
        return {"config": config, "role": role, "value": roles[role]}


# ── Shared helpers ───────────────────────────────────────────────────────────

def _repo_configs_dir():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "configs"


def _builtin_stem(config: str) -> str | None:
    """The `configs/` file stem whose graph DECLARES `config` as its name.

    The registry keys pipelines by the graph's `name:` field, not by filename, and
    for the flagship pipeline the two differ: `configs/dpe_default.yaml` declares
    `name: "dpe_default_v2"`. Resolving by filename made every read tool answer
    "no pipeline 'dpe_default_v2' — call list_pipelines" for a name `list_pipelines`
    had just returned — a loop with no exit, on the most important config there is.
    """
    if bad_config_name(config):
        return None
    d = _repo_configs_dir()
    if (d / f"{config}.yaml").exists():
        return config
    import yaml
    for p in sorted(d.glob("*.yaml")):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            continue          # a malformed sibling must not hide the match
        if isinstance(data, dict) and data.get("name") == config:
            return p.stem
    return None


def _builtin_config_path(config: str):
    stem = _builtin_stem(config)
    if not stem:
        return None
    p = _repo_configs_dir() / f"{stem}.yaml"
    return p if p.exists() else None


def _agent_configs_dir():
    return _repo_configs_dir().parent / "agent_configs"


def _live_graph_dict(config: str) -> dict | None:
    """The registered graph, serialised — for a config with no file behind it."""
    from api.dependencies import get_config_registry
    mf = get_config_registry().get(config)
    if mf is None:
        return None
    try:
        return mf.graph_provider().to_dict()
    except Exception:
        return None


def _config_source(config: str) -> dict | None:
    """Where a REGISTERED config's graph and roles actually live.

    `list_pipelines` enumerates the LIVE registry, which holds two kinds of config
    that `configs/*.yaml` does not: one composed at boot (`dpe_game` is
    `dpe_default_v2` + `configs/addons/game_harness.yaml`, assembled by
    `core/addon_registry.py` and never written to a file) and one registered from
    the skillflow package (`addon_converter`). Resolving by file alone made six
    read tools answer "no pipeline 'dpe_game' — call list_pipelines" for a name
    list_pipelines had just returned, on 18 of the 30 runs in the DB — the same
    dead end `_builtin_stem` closed for `dpe_default_v2`, one config short.

    Returns None only when the registry does not know `config` at all. That, and
    only that, is when "call list_pipelines" is advice rather than a loop.
    """
    from core import pipeline_registry as pr
    if bad_config_name(config):
        return None
    gen = pr.generated_configs_dir() / f"{config}.yaml"
    if gen.exists():
        return {"kind": "generated", "path": gen, "role_stems": [],
                "origin": f"generated pipeline, {gen}"}
    from api.dependencies import get_config_registry
    registered = get_config_registry().get(config) is not None
    stem = _builtin_stem(config)
    if stem and registered:
        return {"kind": "builtin", "path": _repo_configs_dir() / f"{stem}.yaml",
                "role_stems": [stem], "origin": f"built-in, configs/{stem}.yaml"}
    if stem and not registered:
        # A FILE stem that is not a registered name. `configs/dpe_default.yaml`
        # declares `name: "dpe_default_v2"`, so `get_pipeline("dpe_default")`
        # used to answer with a full happy payload for a name `list_pipelines`
        # never returns and `run_pipeline` rejects — confirming a guess instead
        # of correcting it. Resolve the file, then say what it is actually called.
        import yaml as _y
        try:
            declared = ((_y.safe_load(
                (_repo_configs_dir() / f"{stem}.yaml").read_text(encoding="utf-8"))
                or {}).get("name") or "")
        except Exception:
            declared = ""
        return {"kind": "misnamed", "path": None, "role_stems": [],
                "declared": declared,
                "origin": (f"'{config}' is a FILE name, not a pipeline name: "
                           f"configs/{stem}.yaml declares "
                           f"'{declared or 'a different name'}'. Use that")}
    if not registered:
        return None
    addons: list = []
    base = config
    try:
        from core.addon_registry import describe_config
        d = describe_config(config) or {}
        base, addons = d.get("base") or config, list(d.get("addons") or [])
    except Exception:
        pass
    if addons:
        base_stem = _builtin_stem(base) or base
        # Addon roles live in `agent_configs/<addon>.yaml` beside the base's own —
        # role names are flat across those files, so a plain merge is the same
        # table the runner resolves against.
        stems = [base_stem] + [a for a in addons
                               if (_agent_configs_dir() / f"{a}.yaml").exists()]
        return {"kind": "composed", "path": None, "role_stems": stems,
                "base": base, "addons": addons,
                "origin": ("composed at boot from configs/%s.yaml (%s) + %s"
                           % (base_stem, base,
                              " + ".join(f"configs/addons/{a}.yaml"
                                         for a in addons)))}
    return {"kind": "external", "path": None, "role_stems": [],
            "origin": "registered from the skillflow package — its graph and roles "
                      "ship with the engine, not with this repo"}


def _roles_or_error(config: str):
    """(roles, error-dict). Splits "no such pipeline" from "no roles HERE".

    The four role/template tools all answered "no roles for 'X'" for both, which
    for a composed config meant an unregistered name and a perfectly registered
    one were indistinguishable.
    """
    roles = _load_roles(config)
    if roles:
        return roles, None
    src = _config_source(config)
    if src is None:
        return None, {"error": f"no pipeline '{config}' — call list_pipelines"}
    return None, {"error": f"'{config}' has no roles readable here — {src['origin']}. "
                           f"get_pipeline('{config}') reads its graph."}


def _is_builtin(path) -> bool:
    try:
        return _repo_configs_dir() in path.resolve().parents
    except Exception:
        return False


def _load_roles(config: str) -> dict | None:
    """Roles for a generated pipeline (<slug>.roles.json) or a built-in one."""
    import json
    from core import pipeline_registry as pr
    bad = bad_config_name(config)
    if bad:
        raise ToolError(bad)
    rj = pr.generated_configs_dir() / f"{config}.roles.json"
    if rj.exists():
        try:
            return json.loads(rj.read_text(encoding="utf-8")) or {}
        except Exception as e:
            raise ToolError(f"{config}.roles.json is not valid JSON: {e}")
    import yaml
    # Built-in roles live beside the graph and share its FILE stem, not its
    # declared name — see _builtin_stem. A COMPOSED config draws on more than one
    # such file (base + one per addon), so this is a list, not a stem.
    src = _config_source(config)
    if src is None:
        return None
    roles: dict = {}
    for stem in src.get("role_stems") or []:
        ac = _agent_configs_dir() / f"{stem}.yaml"
        if ac.exists():
            roles.update(yaml.safe_load(ac.read_text(encoding="utf-8")) or {})
    return roles or None


def mcp_asgi_app(mcp: FastMCP):
    """The bare streamable-HTTP ASGI app, with no Starlette router in front.

    `FastMCP.streamable_http_app()` returns a Starlette app whose single Route sits
    at `streamable_http_path`. Mounting THAT at "/mcp" makes Starlette redirect
    `POST /mcp` → `307 /mcp/` (the mount strips the prefix, leaving "", and the
    inner router wants "/"). A 307 on a POST is a coin flip across clients, and the
    one that follows it arrives with the body re-sent to a URL the operator never
    configured. Mounting the bare ASGI app removes the inner router entirely, so
    "/mcp" is the whole story.

    Calling this also forces lazy session-manager creation, so `session_manager`
    is available to the caller's lifespan.
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.fastmcp.server import StreamableHTTPASGIApp

    mcp.streamable_http_app()          # side effect: builds the session manager
    assert isinstance(mcp.session_manager, StreamableHTTPSessionManager)
    return StreamableHTTPASGIApp(mcp.session_manager)


class MCPEndpoint:
    """A stable ASGI object whose backing MCP server is swapped by the lifespan.

    `StreamableHTTPSessionManager.run()` refuses a second call on the same
    instance, so a server built at import time can be started exactly once for the
    life of the process. That is invisible until something enters the lifespan
    twice — a test client per test, `uvicorn --reload`, any in-process restart —
    and then every later entry dies at startup rather than at the call site.

    So the route is registered against THIS object once, and the lifespan builds a
    fresh FastMCP each time it opens. Before startup and after shutdown there is
    nothing to serve, and saying so beats a traceback from inside the SDK.
    """

    def __init__(self) -> None:
        self.app = None
        self.server: FastMCP | None = None

    def open(self) -> FastMCP:
        """Build a fresh server + ASGI app. The caller runs its session manager."""
        # Tool bodies run in a worker thread (see `_wrap`), so a background driver
        # started from one cannot use `get_running_loop`. Capture the loop here,
        # where the lifespan IS the loop.
        import asyncio
        global _MAIN_LOOP
        try:
            _MAIN_LOOP = asyncio.get_running_loop()
        except RuntimeError:
            _MAIN_LOOP = None
        self.server = build_mcp()
        self.app = mcp_asgi_app(self.server)
        return self.server

    def close(self) -> None:
        self.app = None
        self.server = None

    async def __call__(self, scope, receive, send):
        if self.app is None:
            from starlette.responses import JSONResponse
            await JSONResponse(
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32603,
                           "message": "AItelier MCP endpoint is not running"}},
                status_code=503)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ── Move: export / import ────────────────────────────────────────────────────

def _register_bundle_tools(tool):

    @tool("export_pipeline", "read",
          "Export a generated pipeline as one self-contained JSON bundle: its graph, "
          "its roles WITH their prompts, and any custom tool it needs. Hand the "
          "bundle to another AItelier and `import_pipeline` reproduces it there. "
          "Only generated (gen_*) pipelines can be exported — a built-in config "
          "travels with the repo.")
    def export_pipeline(config: ConfigName) -> dict:
        from core.pipeline_bundle import BundleError, export_pipeline as _exp
        # Resolve first, so a registered-but-unexportable config is told what it IS
        # and where to read it — the bundle layer only knows "no <config>.yaml",
        # which for dpe_game reads as "unknown pipeline".
        src = _config_source(config)
        if src is None:
            return {"error": f"no pipeline '{config}' — call list_pipelines"}
        if src["kind"] != "generated":
            return {"error": f"'{config}' cannot be exported: a bundle is only "
                             f"self-contained for a gen_* pipeline. This one is "
                             f"{src['origin']} — it travels with the repo. Read it "
                             f"with get_pipeline / get_template instead."}
        try:
            bundle = _exp(config)
        except BundleError as e:
            return {"error": str(e)}
        note = None
        if bundle.get("unresolved_tools"):
            note = ("This pipeline names tools that are neither built-in nor "
                    "generated here, so they are NOT in the bundle and it will not "
                    "run after import until they exist: "
                    + ", ".join(bundle["unresolved_tools"]))
        return {"bundle": bundle, "warning": note}

    @tool("import_pipeline", "write",
          "Install a pipeline from an `export_pipeline` bundle: writes the graph, "
          "roles and any bundled tools, then registers it live. `name` renames it on "
          "the way in. Refuses if a bundled tool already exists here with different "
          "content (tools are global, so overwriting would change them for every "
          "pipeline using them) — pass overwrite_tools=true only if you mean it.")
    def import_pipeline(bundle: dict, name: str = "",
                        overwrite_tools: bool = False) -> dict:
        from api.dependencies import get_config_registry, get_skillflow
        from core.pipeline_bundle import BundleError, import_pipeline as _imp
        # Accept the whole export result or just its `bundle` field — a model that
        # round-trips export→import will hand back whichever it kept.
        if isinstance(bundle, dict) and _is_wrapped_bundle(bundle):
            bundle = bundle["bundle"]
        try:
            result = _imp(get_skillflow(), get_config_registry(), bundle,
                          name=name or None, overwrite_tools=bool(overwrite_tools))
        except BundleError as e:
            return {"error": str(e)}
        # Same stale-cache hole as edit_tool: overwriting a tool the loader has
        # already invoked leaves the old function live until restart, so the
        # imported pipeline would run the PREVIOUS machine's implementation.
        if result.get("tools_installed"):
            _reload_tools()
        return result


def _is_wrapped_bundle(obj: dict) -> bool:
    """True for `export_pipeline`'s envelope rather than a bare bundle.

    export returns {bundle, warning}; a model that round-trips export→import hands
    back whichever half it kept. Rejecting the envelope teaches nothing — accept
    both, but only when the outer object is not itself a bundle.
    """
    from core.pipeline_bundle import BUNDLE_KEY
    return "bundle" in obj and BUNDLE_KEY not in obj


# ── Edit: the four artefact kinds ────────────────────────────────────────────

def _register_edit_tools(tool):

    @tool("edit_pipeline", "write",
          "Replace a generated pipeline's graph YAML and re-register it. The new "
          "graph is parsed and validated BEFORE anything is written; on failure "
          "nothing changes and the error explains why. Read it with get_pipeline "
          "first — this replaces the whole file, it does not patch.")
    def edit_pipeline(config: ConfigName, graph_yaml: str) -> dict:
        import yaml as _yaml
        from api.dependencies import get_config_registry, get_skillflow
        from core import pipeline_registry as pr
        bad = bad_config_name(config)
        if bad:
            return {"error": bad}
        path = pr.generated_configs_dir() / f"{config}.yaml"
        if not path.is_file():
            return {"error": f"'{config}' is not a generated pipeline — only "
                             f"gen_* pipelines are editable here."}
        try:
            from skillflow.graph import PipelineGraph
            data = _yaml.safe_load(graph_yaml)
            if not isinstance(data, dict) or not data.get("steps"):
                return {"error": "graph_yaml is not a pipeline (no steps)"}
            data["name"] = config          # the file name is the identity
            PipelineGraph._from_dict(data)
        except Exception as e:
            return {"error": f"rejected, nothing written: {e}"}

        prior = path.read_text(encoding="utf-8")
        path.write_text(_yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                        encoding="utf-8")
        try:
            result = pr.reload_generated_pipeline(
                get_skillflow(), get_config_registry(), config)
        except Exception as e:
            path.write_text(prior, encoding="utf-8")   # put it back
            return {"error": f"reload failed, reverted: {e}"}
        if isinstance(result, dict) and result.get("error"):
            path.write_text(prior, encoding="utf-8")
            return {"error": f"reload failed, reverted: {result['error']}"}
        return {"config": config, "reloaded": True, "path": str(path)}

    def _write_roles(config: str, roles: dict) -> dict:
        import json as _json
        from api.dependencies import get_config_registry, get_skillflow
        from core import pipeline_registry as pr
        bad = bad_config_name(config)
        if bad:
            return {"error": bad}
        rj = pr.generated_configs_dir() / f"{config}.roles.json"
        prior = rj.read_text(encoding="utf-8") if rj.exists() else None
        rj.write_text(_json.dumps(roles, ensure_ascii=False, indent=2),
                      encoding="utf-8")
        def _revert():
            if prior is None:
                rj.unlink(missing_ok=True)
            else:
                rj.write_text(prior, encoding="utf-8")

        # `reload_generated_pipeline` NEVER raises — its whole body is wrapped and it
        # RETURNS {"error": ...}. Catching only an exception meant the revert was
        # dead code and edit_role/edit_template reported success on a failed reload:
        # roles.json held the new prompt, the live registry held the old one, and
        # nothing said so. Worse for a built-in config, where reload always fails
        # ("no persisted config"): the stray roles.json then SHADOWS the built-in
        # agent_configs yaml in every later _load_roles read, so the edit looked
        # applied forever while every run used the untouched original.
        try:
            result = pr.reload_generated_pipeline(
                get_skillflow(), get_config_registry(), config)
        except Exception as e:
            _revert()
            return {"error": f"reload failed, reverted: {e}"}
        if isinstance(result, dict) and result.get("error"):
            _revert()
            return {"error": f"reload failed, reverted: {result['error']}"}
        return {}

    @tool("edit_role", "write",
          "Change a role's model, tools, temperature or thinking settings. To change "
          "its PROMPT use edit_template — the prompt is the role's template. Only the "
          "fields you pass are changed.")
    def edit_role(config: ConfigName, role: str, model: str = "",
                  tools: list = None,
                  temperature: float = None, thinking: dict = None) -> dict:
        roles, err = _roles_or_error(config)
        if err:
            return err
        # Separate name: assigning back to `role` made the failure message
        # interpolate the RESOLUTION (None) instead of what the caller typed —
        # "no role like 'None'" — destroying the input exactly where it is the
        # whole diagnostic. get_template/edit_template already do it this way.
        resolved = _resolve_role(config, role, roles)
        if resolved is None:
            return {"error": f"no role like '{role}' in '{config}'. "
                             f"Have: {', '.join(sorted(roles))}"}
        role = resolved
        cfg = dict(roles.get(role) or {})
        if model:
            cfg["model"] = model
        if tools is not None:
            cfg["tools"] = list(tools)
        if temperature is not None:
            cfg["temperature"] = float(temperature)
        if thinking is not None:
            cfg["thinking"] = thinking
        roles[role] = cfg
        err = _write_roles(config, roles)
        return err or {"config": config, "role": role, "value": cfg}

    @tool("list_templates", "read",
          "List a pipeline's templates with the real size of each. A prompt is "
          "stored one of two ways and `source` says which per role: INLINE on the "
          "role (`system_prompt`, how a generated pipeline does it) or in a "
          "templates/*.md file the role names (`template: step1_5_researcher.md`, "
          "how every built-in role does it).")
    def list_templates(config: ConfigName) -> dict:
        roles, err = _roles_or_error(config)
        if err:
            return err
        out = []
        for r, c in sorted(roles.items()):
            text, source = _role_prompt(c)
            out.append({"role": r, "chars": len(text), "source": source})
        return {"config": config, "templates": out}

    @tool("get_template", "read",
          "Read one role's prompt template in full, wherever it is kept — inline on "
          "the role, or in the templates/*.md file the role names. `source` says "
          "which, so a caller can tell an empty prompt from one it failed to find.")
    def get_template(config: ConfigName, role: str) -> dict:
        roles, err = _roles_or_error(config)
        if err:
            return err
        resolved = _resolve_role(config, role, roles)
        if resolved is None:
            return {"error": f"no role like '{role}' in '{config}'. "
                             f"Have: {', '.join(sorted(roles))}"}
        text, source = _role_prompt(roles[resolved])
        return {"config": config, "role": resolved, "template": text,
                "chars": len(text), "source": source}

    @tool("edit_template", "write",
          "Replace one role's prompt template. This is the main way to change what a "
          "generated pipeline's agent actually does. Replaces the whole prompt — read "
          "it with get_template first. Only a GENERATED pipeline can be changed "
          "here: a built-in role's prompt is a repo file (get_template's `source` "
          "names it), so changing it is a repo edit, not an API call.")
    def edit_template(config: ConfigName, role: str, template: str) -> dict:
        if not (template or "").strip():
            return {"error": "template is empty — a role with no prompt falls back "
                             "to a generic one, which is almost never what you want"}
        roles, err = _roles_or_error(config)
        if err:
            return err
        resolved = _resolve_role(config, role, roles)
        if resolved is None:
            return {"error": f"no role like '{role}' in '{config}'. "
                             f"Have: {', '.join(sorted(roles))}"}
        cfg = dict(roles.get(resolved) or {})
        cfg["system_prompt"] = template
        roles[resolved] = cfg
        err = _write_roles(config, roles)
        return err or {"config": config, "role": resolved, "chars": len(template)}

    @tool("list_tools", "read",
          "List every tool the host can run, marking which are GENERATED (editable "
          "here, live in ~/.AItelier/tools) versus built-in (shipped with AItelier or "
          "skillflow, not editable).")
    def list_tools(pipeline: str = "") -> dict:
        from api.dependencies import get_tool_loader
        from core.pipeline_bundle import _generated_tools_dir, referenced_tool_names
        try:
            names = sorted(get_tool_loader().list_tools())
        except Exception as e:
            return {"error": f"tool registry unavailable: {e}"}
        gen = {p.name for p in _generated_tools_dir().iterdir() if p.is_dir()} \
            if _generated_tools_dir().is_dir() else set()
        wanted = None
        if pipeline:
            import yaml as _yaml
            from core import pipeline_registry as pr
            bad = bad_config_name(pipeline)
            if bad:
                return {"error": bad}
            gp = pr.generated_configs_dir() / f"{pipeline}.yaml"
            if not gp.is_file():
                return {"error": f"no generated pipeline '{pipeline}'"}
            wanted = referenced_tool_names(_yaml.safe_load(gp.read_text(encoding="utf-8")) or {},
                                           _load_roles(pipeline) or {})
        return {"tools": [{"name": n, "generated": n in gen}
                          for n in names if wanted is None or n in wanted]}

    @tool("get_tool", "read",
          "Read a generated tool's source (tool.yaml + impl.py). Built-in tools are "
          "not readable here — they live in the AItelier or skillflow repo.")
    def get_tool(name: str) -> dict:
        from core.pipeline_bundle import _read_tool
        bad = bad_tool_name(name)
        if bad:
            return {"error": bad}
        files = _read_tool(name)
        if files is None:
            return {"error": f"'{name}' is not a generated tool (nothing under the "
                             f"generated-tools directory). Built-in tools live in the "
                             f"repo."}
        return {"tool": name, "files": files}

    @tool("edit_tool", "write",
          "Replace a generated tool's files. The implementation must import and "
          "expose a callable named after the tool, checked BEFORE anything is "
          "written. Creates the tool when it does not exist yet.")
    def edit_tool(name: str, impl_py: str = "", tool_yaml: str = "") -> dict:
        from core.pipeline_bundle import _TOOL_FILES, _generated_tools_dir, _read_tool
        bad = bad_tool_name(name)
        if bad:
            return {"error": bad}
        current = _read_tool(name) or {}
        files = dict(current)
        if impl_py:
            files["impl.py"] = impl_py
        if tool_yaml:
            files["tool.yaml"] = tool_yaml
        if "impl.py" not in files or "tool.yaml" not in files:
            return {"error": "a tool needs both impl.py and tool_yaml; this one would "
                             f"have {sorted(files) or 'nothing'}"}
        err = tool_source_error(name, files["impl.py"])
        if err:
            return {"error": f"rejected, nothing written: {err}"}
        d = _generated_tools_dir() / name
        d.mkdir(parents=True, exist_ok=True)
        for fname, text in files.items():
            if fname in _TOOL_FILES:
                (d / fname).write_text(text, encoding="utf-8")
        _reload_tools()
        return {"tool": name, "created": not current, "path": str(d)}


def _templates_dir():
    return _repo_configs_dir().parent / "templates"


def _role_prompt(cfg: dict) -> tuple[str, str]:
    """One role's actual prompt, and where it came from.

    There are two shapes and the read path only ever knew one. A GENERATED
    pipeline keeps the prompt inline as `system_prompt`; a BUILT-IN role NAMES a
    file — `researcher` carries `template: step1_5_researcher.md` and the prompt
    lives in `templates/`. Reading `system_prompt` alone reported a 0-char prompt,
    with no error, for every role of 10 of the 12 built-in configs; only
    coding_task looked right, and only because its prompts really are inline. The
    write path already knew built-ins were a different animal (see _write_roles);
    the read path did not.

    Returns ("", "<why>") rather than raising: one unreadable role must not take
    down a list_templates over the other twelve.
    """
    cfg = cfg or {}
    inline = cfg.get("system_prompt") or ""
    if inline:
        return inline, "inline (system_prompt)"
    name = (cfg.get("template") or "").strip()
    if not name:
        return "", "none — this role declares neither system_prompt nor template"
    # The name comes from repo YAML, not from the caller, but it is joined onto a
    # path: refuse anything that is not a plain file name.
    p = _templates_dir() / name
    if "/" in name or "\\" in name or not p.is_file():
        return "", f"templates/{name} (NOT FOUND)"
    try:
        return p.read_text(encoding="utf-8"), f"templates/{name}"
    except OSError as e:
        return "", f"templates/{name} (unreadable: {e})"


def _resolve_role(config: str, role: str, roles: dict) -> str | None:
    """Accept a role by its bare name or its namespaced one.

    Roles are stored as `<config>__<role>`, but that prefix is host bookkeeping —
    an agent reading the graph or a human reading a report says `author`. Making
    the caller guess which spelling this tool wants is a needless failure.
    """
    if role in roles:
        return role
    from core.pipeline_registry import _ROLE_SEP
    qualified = f"{config}{_ROLE_SEP}{role}"
    if qualified in roles:
        return qualified
    matches = [r for r in roles if r.rsplit(_ROLE_SEP, 1)[-1] == role]
    return matches[0] if len(matches) == 1 else None


def _reload_tools() -> None:
    """Make the loader forget its cached tools so an edit takes effect now.

    `ToolLoader` has no reload/rescan/refresh — the earlier probe for one of those
    was a silent no-op — and `load_fn` returns `self._cache[name][1]` forever once
    a tool has been invoked. So an `edit_tool` that reported success left the OLD
    implementation live until the process restarted: the agent re-ran the pipeline
    to verify its fix and watched the code it had just replaced run again.
    `add_tools_dir` is the loader's own cache-clearing entry point and is
    idempotent about the directory, so it is the public way to say "re-read".
    """
    from core import datadir
    from api.dependencies import get_tool_loader
    get_tool_loader().add_tools_dir(datadir.tools_dir())


# ── Run ──────────────────────────────────────────────────────────────────────

# Every run-taking tool says this, because every run-taking tool now DOES this.
# The endpoint used to publish two spellings — `run_id` on five tools, `run` on
# four — and, worse, two behaviours behind them: the `run`-named tools resolved a
# run id OR a project id, the `run_id`-named ones only a run id (except
# stop_pipeline, which was named `run_id` and resolved permissively anyway). A
# caller who learned that `trace_list(run="jinyong-jianghu")` works then got
# "no run 'jinyong-jianghu'" from get_run_summary on the same string. Renaming
# alone would have been worse than the split: the strict tools would merely LOOK
# like they take a project id.
_EITHER = ("Accepts a run_id OR a project_id; a project id takes that project's "
           "NEWEST run and the answer echoes which one it used.")


def _register_run_tools(tool, mcp=None):

    @tool("run_pipeline", "write",
          "Start a run and return its run_id immediately. NOTE THE DEFAULT: "
          "checkpoints='auto' ANSWERS every human-approval gate for you, which is "
          "what a test-drive wants but BYPASSES review gates a production run is "
          "meant to stop at (a design review, a chapter sign-off). Pass "
          "checkpoints='ask' to have the run pause instead and answer each one "
          "deliberately with answer_checkpoint — that is the mode to use when a "
          "person is meant to look. Runs are LONG so this never blocks: use "
          "wait_for_run, then get_run_summary to see what happened. `seed_text` is "
          "the input; list_pipelines' input_hint says what each pipeline expects. "
          "`against_project` runs it against an existing project's repo. For an "
          "exact butler-driven readonly review also supply `against_run` (the completed producer "
          "run, not a project alias) and `against_commit` (its immutable 40-hex "
          "State candidate). Producers without that retained declaration cannot "
          "use exact binding. A missing/conflicting identity refuses before execution; "
          "omitting both keeps the legacy source-HEAD snapshot.")
    def run_pipeline(config: ConfigName, seed_text: str = "", name: str = "",
                     against_project: str = "", checkpoints: str = "auto",
                     against_run: str = "", against_commit: str = "") -> dict:
        from api.dependencies import (db_instance, get_config_registry,
                                      get_workspace_manager)
        from core.run_launcher import generate_run_id, start_config_run
        if checkpoints not in ("auto", "ask"):
            # Checked before anything starts: validating after start_config_run
            # left an orphan run behind for a typo.
            return {"error": f"invalid checkpoints={checkpoints!r} — must be 'auto' "
                             f"(answer them for you) or 'ask' (pause for "
                             f"answer_checkpoint)"}
        manifest = get_config_registry().get(config)
        if not manifest:
            avail = ", ".join(sorted(m.config_name
                                     for m in get_config_registry().list()))
            return {"error": f"unknown pipeline '{config}'. Available: {avail}"}
        exact_review = against_run != "" or against_commit != ""
        if exact_review and not (against_project and against_run and against_commit):
            return {"error": "an exact review requires against_project, against_run and against_commit"}
        ws = get_workspace_manager()
        repo_type, repo_path = "new", None
        if against_project:
            proj = db_instance.get_project(against_project)
            if not proj:
                # State project ids are not pipeline run ids. Resolve the same
                # authenticated State source binding that resident drivers use.
                from api.state_graph_routers import get_service
                from core.dsh_work import pipeline_source
                try:
                    request = _request_from(mcp.get_context())
                    repo_path = pipeline_source(get_service(request, db_instance, ws), against_project)
                except Exception as exc:
                    return {"error": f"against_project '{against_project}' unavailable: {exc}"}
                if exact_review:
                    return {"error": "exact review requires its retained execution project id"}
                proj = {"repo_path": repo_path}
            repo_path = proj.get("repo_path")
            if not repo_path and not exact_review:
                try:
                    # `str(None)` is the truthy relative path "None"; a project
                    # that declares no repository must fall to the error below.
                    _cp = ws.get_code_path(against_project)
                    repo_path = str(_cp) if _cp else None
                except Exception:
                    repo_path = None
            if not repo_path:
                return {"error": f"no repo_path for project '{against_project}'"}
            repo_type = "existing"
        pid = generate_run_id(config)
        result = start_config_run(db_instance, ws, config, pid,
                                  seed_text=seed_text or None,
                                  name=name or config, repo_type=repo_type,
                                  repo_path=repo_path,
                                  **({"against_project": against_project,
                                      "against_run": against_run,
                                      "against_commit": against_commit}
                                     if exact_review else {}))
        if result.get("status") == "error":
            return {"error": result.get("message")}
        run_id = result.get("run_id")
        owned = bool(getattr(manifest, "scheduler_owned", False))
        # Attach a driver. For a scheduler-owned config the poller advances the run
        # and this only answers checkpoints; for a butler-owned one (code_review,
        # coding_task, …) NOTHING else would advance it at all — that is the bug
        # this fixes: such a run used to sit at `running` forever while
        # wait_for_run truthfully reported "still running".
        _start_driver(run_id, scheduler_owned=owned,
                      auto_approve=(checkpoints == "auto"))
        return {"run_id": run_id, "project_id": pid, "config": config,
                "scheduler_owned": owned, "checkpoints": checkpoints,
                **({"review_candidate": result["review_candidate"]}
                   if "review_candidate" in result else {}),
                "note": ("Started. wait_for_run(run_id), then get_run_summary(run_id). "
                         + ("Checkpoints are being answered automatically."
                            if checkpoints == "auto" else
                            "It will PAUSE at each checkpoint for answer_checkpoint."))}

    @tool("answer_checkpoint", "write",
          "Approve or reject a run paused at a checkpoint. `feedback` belongs to "
          "REJECT and only to reject: it is what the step redoes the work against. "
          "An APPROVAL carries no feedback channel at all — skillflow's "
          "approve_checkpoint(run_id) takes none — so approve+feedback is REFUSED "
          "here rather than accepted and dropped. To attach binding instructions to "
          "work already done, reject with them; the step comes back changed. Only a "
          "run whose status is 'paused' has anything to answer — check with "
          "get_run_status first, review its checkpoint outputs, and pass its "
          "expected_checkpoint plus decision_id unchanged with the exact run_id. " + _EITHER +
          " This one MUTATES, so when a project id has several runs the reply also "
          "lists the siblings: a wrong target is visible in the answer rather than "
          "only in what happens next.")
    def answer_checkpoint(run_id: RunId, decision: str = "approve",
                          feedback: str = "", expected_checkpoint: dict | None = None,
                          decision_id: str = "") -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import resolve_run_ref
        sf = get_skillflow()
        original_run_id = run_id
        run, resolved = resolve_run_ref(sf, run_id)
        if not run:
            return {"error": f"no run '{run_id}'"}
        echo = {"resolved": resolved} if resolved else {}
        run_id = run["id"]
        # The ARGUMENTS are checked before the run's state: a call that could not
        # be honoured on any run must be told so, not shadowed by "not paused".
        decision = (decision or "").strip().lower()
        if decision not in ("approve", "reject"):
            return {**echo, "error": f"decision must be 'approve' or 'reject', not "
                                     f"{decision!r}"}
        if decision == "reject" and not (feedback or "").strip():
            return {**echo,
                    "error": "a rejection needs feedback — the step it goes back "
                             "to has nothing to act on otherwise"}
        # skillflow's approve_checkpoint(run_id) has NO feedback parameter;
        # reject_checkpoint(run_id, step_id, feedback) does. So an approval has
        # nowhere to put this text, and accepting it was a promise the endpoint
        # could not keep: an architecture checkpoint on run c6dce51c was approved
        # with three binding amendments in `feedback`, the call returned a normal
        # success payload, and the next agent copied the architecture verbatim with
        # none of the three. The run's trace shows why — the checkpoint_approved
        # payload is `{"step_id": "2", "next_node": "2_review"}` and the feedback
        # text is not recorded anywhere, let alone delivered. Cost: a full re-run of
        # that step to get the instructions in through a rejection. Refusing is the
        # only honest answer; logging-and-continuing would keep the same lie.
        if decision == "approve" and (feedback or "").strip():
            return {**echo,
                    "error": (
                        f"an approval carries NO feedback channel — skillflow's "
                        f"approve_checkpoint(run_id) takes no feedback, so these "
                        f"{len(feedback.strip())} characters would be dropped and "
                        f"the next step would never see them. What actually "
                        f"delivers them: decision='reject' with the same text sends "
                        f"the step back to redo the work against it; or put the "
                        f"requirement in the run's seed before launching. Re-send "
                        f"as a rejection, or drop `feedback` if you really do mean "
                        f"'approve as-is'.")}
        # Multi-driver P3 (design §7.3 rule 9): a run bound to a State attempt in
        # an enforcing project is answered by the attempt's owner driver only;
        # one check here, the same function as the REST doors.
        from api.dependencies import get_db_manager
        from api.meta_routers import state_checkpoint_controller
        from fastapi import HTTPException as _HTTPException
        try:
            _request = _request_from(mcp.get_context()) if mcp is not None else None
        except Exception:
            _request = None
        try:
            controller = state_checkpoint_controller(_request, run_id, get_db_manager())
        except _HTTPException as exc:
            return {**echo, "error": exc.detail}
        if controller.get("break_glass"):
            echo = {**echo, "break_glass": True, "attempt_id": controller.get("attempt_id")}
        if decision == "approve" and run_id != str(original_run_id):
            return {**echo, "error": "Approval requires the exact observed run_id"}
        if decision != "approve" and run.get("status") != "paused":
            # A project id takes the NEWEST run, which is not always the one with
            # the checkpoint: a project can acquire a meta_conversation run AFTER
            # its build (jinyong-turn has exactly that shape), and then the newest
            # is terminal while an older sibling waits at a checkpoint. Say so
            # instead of reporting "no checkpoint to answer" for a project that
            # has one.
            paused = [r for r in (resolved.get("other_runs") or [])
                      if r.get("status") == "paused"]
            extra = ("" if not paused else
                     " — but this PROJECT has a paused run: "
                     + ", ".join(f"{r['run_id']} ({r['config']})" for r in paused)
                     + ". Pass that run_id.")
            return {**echo,
                    "error": f"run '{run_id}' is {run.get('status')}, not paused — "
                             f"there is no checkpoint to answer{extra}"}
        try:
            if decision == "approve":
                sf.approve_checkpoint(run_id, expected_checkpoint=expected_checkpoint,
                                      decision_id=decision_id)
            else:
                # `reject_checkpoint` needs the STEP the run is paused at, and
                # resolving that from a run is exactly what the web/CLI path
                # already does — reuse its resolver instead of re-deriving it,
                # so a rejection over MCP and one from the dashboard cannot
                # disagree about which checkpoint they answered.
                from api.meta_routers import _get_checkpoint_info
                # BY RUN. This tool is given a run_id precisely because a
                # project can have several; resolving from the project instead
                # is what made it answer about a different one.
                step_id, _label, _rid, _graph, _inst = _get_checkpoint_info(
                    run.get("project_id") or "", run_id)
                if not step_id:
                    return {**echo,
                            "error": f"run '{run_id}' is paused but no checkpoint "
                                     f"step could be resolved for it"}
                from core.run_driver import checkpoint_reject_target
                sf.reject_checkpoint(
                    run_id, step_id, feedback,
                    redirect_to=checkpoint_reject_target(
                        sf, run.get("graph_name") or _graph, step_id, run_id))
        except Exception as e:
            # Global run status cannot prove THIS decision landed. In particular
            # a stale/colliding retry against a running run is still refused.
            #
            # So the message stops at "not confirmed" - but it must also say what
            # to do next, because the honest answer ("we do not know") is otherwise
            # indistinguishable from "it failed" and invites a blind second answer.
            # The engine makes the safe retry definite: an exact replay of the same
            # decision_id returns the recorded next node, and a different decision
            # against the same checkpoint is refused as a stale identity.
            return {**echo, "error": (
                f"{decision} not confirmed: {e}. Re-send the SAME decision_id to "
                f"settle it: an exact replay returns the recorded decision, and a "
                f"different answer to that checkpoint is refused as stale.")}
        # Answering releases the run; whoever was driving it keeps going.
        after = sf.get_run(run_id) or {}
        return {**echo, "run_id": run_id, "decision": decision,
                "decision_id": decision_id,
                "status": after.get("status"), "current_node": after.get("current_node")}

    @tool("get_run_summary", "read",
          "What a run actually did, small enough to read: per-step status, the FIRST "
          "failure with its error, `refused_tool_calls` (calls rejected BEFORE the "
          "tool body ran, counted per tool — they produced no output at all, so read "
          "them as missing evidence rather than as failed work; they are deliberately "
          "not in any failure count; `total: null` with `unreadable` means the count "
          "could NOT be taken and never that none was refused), and the final "
          "outputs truncated. This is what to "
          "read after wait_for_run — `get_run_status` gives only a status and a node "
          "name, which names neither what broke nor why. Use it to decide whether to "
          "fix the pipeline (edit_template / edit_pipeline / edit_tool) and run it "
          "again. " + _EITHER)
    def get_run_summary(run_id: RunId) -> dict:
        from api.dependencies import (get_config_registry, get_skillflow,
                                      get_workspace_manager)
        from core.run_driver import summarise_run
        from core.trace_reader import resolve_run_ref
        sf = get_skillflow()
        row, resolved = resolve_run_ref(sf, run_id)
        if not row:
            return {"error": f"no run '{run_id}'"}
        request = _request_from(mcp.get_context()) if mcp is not None else None
        if request is None or not _mcp_may_read_private(request):
            # Progress is public; output bodies and raw failures may contain source.
            return {"run_id": row["id"], "project_id": row.get("project_id"),
                    "config": row.get("graph_name"), "status": row.get("status"),
                    "steps": [{"step": s["step_id"], "status": s["status"]}
                              for s in sf.get_steps(row["id"])]}
        out = summarise_run(sf, get_workspace_manager(), get_config_registry(),
                            row["id"])
        if resolved:
            out["resolved"] = resolved
        return out

    @tool("get_run_status", "read",
          "Current status of a run: running / paused-at-checkpoint / completed / "
          "failed, with the step it is on. A paused run needs answer_checkpoint "
          "before it moves. " + _EITHER)
    def get_run_status(run_id: RunId) -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import resolve_run_ref
        run, resolved = resolve_run_ref(get_skillflow(), run_id)
        if not run:
            return {"error": f"no run '{run_id}'"}
        out = {"run_id": run["id"], "status": run.get("status"),
               "config": run.get("graph_name"), "project_id": run.get("project_id"),
               "current_node": run.get("current_node"),
               "paused": run.get("status") == "paused"}
        if out["paused"]:
            try:
                request = _request_from(mcp.get_context()) if mcp is not None else None
            except Exception:
                request = None
            if request is not None and _mcp_may_read_private(request):
                from core.checkpoint_protocol import checkpoint_view
                try:
                    out["checkpoint"] = checkpoint_view(get_skillflow(), run["id"])
                except Exception as exc:
                    out["checkpoint_error"] = str(exc)
        if resolved:
            out["resolved"] = resolved
        return out


# Terminal + paused are both "stop waiting": a caller that watches only for the
# happy ending sits through a failure, and silence is indistinguishable from
# still-running. Same reasoning as debugctl's `await`.
_WAIT_EVENTS = frozenset({"checkpoint_paused", "run_completed", "run_failed",
                          "pipeline_failed"})
_SETTLED_STATUSES = frozenset({"paused", "completed", "failed"})

# dsh-mcp-client's DEFAULT_TOOL_CALL_TIMEOUT_MS is 60s, and other MCP hosts are in
# the same range. A wait longer than the CLIENT's timeout does not wait longer —
# the client hangs up and the model sees a transport error instead of "still
# running", which reads as a broken tool rather than a long job. So the default
# sits under that, and the ceiling is stated rather than silently exceeded.
_WAIT_DEFAULT_S = 45
_WAIT_MAX_S = 3600


def _register_wait_tool(tool, mcp=None):

    def _waiting_driver():
        """(database, driver_id) of the registered driver making this call, for the
        presence v2 wait marker; (None, None) when there is none."""
        if mcp is None:
            return None, None
        try:
            request = _request_from(mcp.get_context())
            from api.state_graph_routers import authenticated_driver_id
            driver = authenticated_driver_id(request) if request is not None else None
            if not driver:
                return None, None
            from api.dependencies import get_db_manager
            return get_db_manager(), driver
        except Exception:  # noqa: BLE001 - no identity means no marker; say why
            logging.getLogger("aitelier.mcp_wait").warning(
                "wait_for_run: could not resolve the waiting driver; no presence marker", exc_info=True)
            return None, None

    @tool("wait_for_run", "read",
          "Block until a run pauses at a checkpoint or finishes, then return why. "
          "This is the tool to use after run_pipeline — it is push-based, so it "
          "returns the instant the run settles instead of polling. It waits at most "
          "`timeout_seconds` (default 45) and then returns status 'waiting' with "
          "timed_out=true; this never means failure or permission to restart. Prefer "
          "600–900 seconds for director work once the client timeout exceeds the wait "
          "with margin (for example 960 seconds for a 900-second wait). Maximum 3600. "
          "Keep 45 seconds as a short-client compatibility fallback, not a polling cadence. "
          "Waiting longer than "
          "your MCP client's per-call timeout (60s by default) does NOT work — the "
          "client hangs up first. Raise Codex tool_timeout_sec or dsh toolCallTimeoutMs "
          "(milliseconds) before raising this. "
          "timeout_seconds=0 checks and returns without waiting. " + _EITHER)
    async def wait_for_run(run_id: RunId, timeout_seconds: int = None) -> dict:
        import asyncio
        from api.dependencies import get_skillflow
        from core.trace_reader import resolve_run_ref

        sf = get_skillflow()
        # Resolve BEFORE subscribing, because the event carries the real run id and
        # a project id would match none of them — every event would be discarded as
        # "someone else's" and the wait would time out on a run that had settled.
        # The status re-read below still happens after the subscribe, so the hole
        # that ordering closes stays closed.
        row, resolved = resolve_run_ref(sf, run_id)
        if not row:
            return {"error": f"no run '{run_id}'"}
        run_id = row["id"]
        # `or` would make 0 mean "the default", i.e. a caller asking for one look
        # and no wait would block for 45 seconds. 0 is a real request — check now,
        # return now — so only an ABSENT value means default.
        requested = _WAIT_DEFAULT_S if timeout_seconds is None else int(timeout_seconds)
        timeout = max(0, min(requested, _WAIT_MAX_S))

        settled = asyncio.Event()
        seen: dict = {}

        async def _on_event(notification):
            if notification.event_type not in _WAIT_EVENTS:
                return
            rid = notification.run_id or (notification.payload or {}).get("run_id")
            # `if rid and rid != run_id` short-circuits when rid is missing, so an
            # event nobody could attribute woke EVERY concurrent waiter — each then
            # reports a settle-shaped answer for a run that did not settle. No
            # current emitter drops the run_id (pipeline_failed has none at all yet),
            # so this is the guard matching its own stated intent before something
            # grows one.
            if not rid or rid != run_id:
                return
            seen.update({"event": notification.event_type,
                         "payload": notification.payload or {}})
            settled.set()

        # SUBSCRIBE BEFORE READING THE STATUS. The other order has a hole exactly
        # one status-read wide: the run settles in the gap, its event fires with
        # nobody listening, and the wait then blocks for the full timeout on a run
        # that already stopped — reported as "still running", which is a lie.
        sf.notifications.subscribe(_on_event)
        try:
            run = sf.get_run(run_id)
            if not run:
                return {"error": f"no run '{run_id}'"}
            if run.get("status") in _SETTLED_STATUSES:
                return _wait_result(run_id, run, timed_out=False, event=None,
                                    resolved=resolved)
            if timeout == 0:
                timed_out = True          # asked for a look, not a wait
            else:
                try:
                    # A driver blocked here is present (presence v2 wait marker).
                    from core import driver_presence
                    async with driver_presence.driver_waiting(*_waiting_driver(), timeout):
                        await asyncio.wait_for(settled.wait(), timeout)
                    timed_out = False
                except asyncio.TimeoutError:
                    timed_out = True
        finally:
            try:
                sf.notifications.unsubscribe(_on_event)
            except ValueError:
                pass          # already gone; nothing to undo

        # Re-read rather than trusting the event payload: the DB is what every
        # other reader will see, and an event describes one moment.
        return _wait_result(run_id, sf.get_run(run_id) or {}, timed_out,
                            seen.get("event"), resolved)


def _wait_result(run_id: str, run: dict, timed_out: bool, event: str | None,
                 resolved: dict | None = None) -> dict:
    status = run.get("status")
    out = {
        "run_id": run_id,
        "status": "waiting" if (timed_out and status not in _SETTLED_STATUSES)
                  else status,
        "run_status": status,
        "config": run.get("graph_name"),
        "project_id": run.get("project_id"),
        "current_node": run.get("current_node"),
        "timed_out": bool(timed_out),
        "settled_on": event,
    }
    if resolved:
        out["resolved"] = resolved
    if status == "paused":
        # It CAN: `answer_checkpoint` is registered on this same endpoint, and
        # run_pipeline's own note already tells the caller a run pauses "for
        # answer_checkpoint". Sending them to the UI instead denied a capability
        # they were holding — measured against a live checkpoint approved through
        # this endpoint minutes after the message claimed it was impossible.
        out["next"] = ("Read get_run_status(run_id) for the retained checkpoint review "
                       "and pass its expected_checkpoint and decision_id unchanged to "
                       "answer_checkpoint with the exact run_id. Reject uses feedback.")
    elif status == "failed":
        out["error_reason"] = run.get("error_reason") or ""
    elif timed_out:
        out["next"] = ("Still running — this is not an error. Call wait_for_run "
                       "again to keep waiting.")
    return out


def _start_driver(run_id: str, *, scheduler_owned: bool, auto_approve: bool) -> bool:
    """Attach a background driver to a run just started over MCP.

    Scheduled onto the endpoint's own loop rather than awaited: `run_pipeline` must
    return the run_id immediately (a run takes minutes to hours), and the tool body
    is executing in a worker thread by then, so `get_running_loop` is not available
    here — `_MAIN_LOOP` is captured at lifespan open for exactly this.

    The task is kept in `_DRIVERS` because asyncio holds only a WEAK reference to a
    bare task: dropped, it would be collected mid-run and the pipeline would stop
    advancing with nothing logged and nothing to see.
    """
    import asyncio

    from api.dependencies import db_instance, get_skillflow, get_workspace_manager
    from core.run_driver import drive_run

    if not run_id or _MAIN_LOOP is None:
        return False

    async def _run():
        try:
            await drive_run(get_skillflow(), db_instance, get_workspace_manager(),
                            run_id, scheduler_owned=scheduler_owned,
                            auto_approve=auto_approve)
        except Exception:
            import logging
            logging.getLogger("aitelier.mcp").warning(
                "background driver for run %s died", run_id, exc_info=True)
        finally:
            # Whoever drove it, the project row must reflect the outcome or the
            # dashboard shows a finished run as still starting up.
            try:
                from core.scheduler import _sync_project_status_to_db
                run = get_skillflow().get_run(run_id) or {}
                if run.get("project_id"):
                    _sync_project_status_to_db(run["project_id"])
            except Exception:
                pass

    with _DRIVER_GUARD:
        prior = _DRIVERS_BY_RUN.get(run_id)
        if prior is not None and not prior.done():
            return True
        fut = asyncio.run_coroutine_threadsafe(_run(), _MAIN_LOOP)
        _DRIVERS.add(fut)
        _DRIVERS_BY_RUN[run_id] = fut

        def finished(done):
            with _DRIVER_GUARD:
                _DRIVERS.discard(done)
                if _DRIVERS_BY_RUN.get(run_id) is done:
                    _DRIVERS_BY_RUN.pop(run_id, None)

        fut.add_done_callback(finished)
    return True


# ── Trace: why did it do that ────────────────────────────────────────────────

def _register_trace_tools(tool):
    """The durable trace, in three shapes plus a way to find a run at all.

    A summary says a step failed; the trace says WHY — it holds every prompt,
    model response, tool call and review verdict. It is also far too large to
    return whole (1000+ rows for one DPE run), which is why this is list → search
    → read rather than one dump: find where to look, then read only that.
    """

    @tool("list_runs", "read",
          "Recent runs, newest first — the entry point when you hold no run_id. "
          "Filter by `config`, `status` ('running' / 'paused' / 'completed' / "
          "'failed') or `project_id`. A 'paused' run is waiting for "
          "answer_checkpoint.")
    def list_runs(config: ConfigFilter = "", status: str = "",
                  project_id: str = "",
                  limit: int = 30) -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import list_runs as _ls
        return _ls(get_skillflow(), config=config, status=status,
                   project_id=project_id, limit=limit)

    @tool("trace_list", "read",
          "Compact trace lines for a run (seq, step, category, one-line summary) — "
          "this is where a failed run's actual reason lives, which get_run_summary "
          "only points at. Use errors_only=true to go straight to what broke, then "
          "trace_read(seq) for the full payload. " + _EITHER)
    def trace_list(run_id: RunId, step: StepFilter = "", category: str = "",
                   errors_only: bool = False, limit: int = 50,
                   order: str = "desc") -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import trace_list as _tl
        return _tl(get_skillflow(), run_id, step=step, category=category,
                   errors_only=errors_only, limit=limit, order=order)

    @tool("trace_search", "read",
          "Substring search across a run's trace payloads — for when you know what "
          "went wrong but not which step did it (an error message, a file name, a "
          "phrase from a prompt). Returns the same compact lines as trace_list. "
          + _EITHER)
    def trace_search(run_id: RunId, query: str, step: StepFilter = "",
                     limit: int = 30) -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import trace_search as _ts
        return _ts(get_skillflow(), run_id, query, step=step, limit=limit)

    @tool("trace_read", "read",
          "Full trace payloads for an explicit seq range (max 20 rows) — the actual "
          "prompt, the actual model response, the actual tool result. Get the seq "
          "from trace_list or trace_search first; this is deliberately not a way to "
          "dump a whole run. " + _EITHER)
    def trace_read(run_id: RunId, seq: int, seq_end: int = None) -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import trace_read as _tr
        return _tr(get_skillflow(), run_id, seq, seq_end)


# ── The rest of the drive / test / fix loop ──────────────────────────────────

def _register_lifecycle_tools(tool):
    """What the loop needs beyond run + watch + edit.

    Compared against the chat butler's own toolset, these are the ones that are
    load-bearing for generate → drive → observe → fix and had no MCP equivalent:
    a way to WRITE a pipeline in the first place, a way to STOP a bad drive, a way
    to RETIRE the ones the loop leaves behind, a way to see a middle step's output,
    and the skillflow spec — because the fix half means editing a graph, and an
    agent editing a graph without the schema is guessing.
    """

    @tool("observe_deployment_quiescence", "write",
          "Explicit management observation using the already initialized live "
          "SkillFlow and DB. Owner audits may record observed-lost ownership; "
          "this is a WRITE action. Returns every measured blocker/error category "
          "with a redacted transport projection and the ORIGINAL inventory digest. "
          "The projection is not an authorization input. Never initializes a runtime "
          "or authorizes, reconciles, clears owners, or deploys.")
    def observe_deployment_quiescence() -> dict:
        import sys

        # Importing this composition root creates DB/workspace objects. Only
        # inspect a module already present in the live process; never get_skillflow().
        dependencies = sys.modules.get("api.dependencies")
        sf = getattr(dependencies, "_skillflow_instance", None)
        db = getattr(dependencies, "db_instance", None)
        if sf is None or db is None:
            return {"error": "observation_unavailable",
                    "reason": "already initialized SkillFlow and DB are required"}

        from core import datadir, deployment_quiescence
        try:
            observation = deployment_quiescence.measure(
                skillflow=sf, db=db,
                sidecar_db=datadir.semantic_index_control_dir() / "control.sqlite3")
        except Exception as exc:
            # Unhandled failures are unavailable, never a fabricated quiet inventory.
            return {"error": "observation_unavailable",
                    "reason": "measurement failed", "exception_type": type(exc).__name__}
        return {"status": "observed",
                "original_observation_digest": observation["digest"],
                "observation": _quiescence_transport_projection(observation),
                "transport_projection": {
                    "digest_scope": "original_unprojected_observation",
                    "authorization_input": False,
                    "omitted_fields": ["command", "detail", "error", "reason"],
                    "audit_owner_details": "lost/unknown retain kind and count; details omitted",
                    "error_details": "category retained; text after ': ' omitted",
                    "reason_details": "free text omitted; known semantic blocker reasons retained",
                    "text_redaction": "existing State text redaction"}}

    @tool("generate_pipeline", "write",
          "Generate a NEW pipeline from a plain-language description by running "
          "AItelier's grounded generator (pipeline_forge): it surveys the real tool "
          "registry, designs the graph, builds any missing tools, and gates the "
          "result. Returns a run_id immediately — the generator PAUSES at a design "
          "review, so wait_for_run then answer_checkpoint. On completion the "
          "pipeline registers itself as `gen_<slug>` and list_pipelines shows it. "
          "Pass `edit_target=gen_<slug>` to re-generate an existing pipeline with a "
          "change instead of designing from scratch — that is the surgical path; "
          "edit_template / edit_pipeline are for small hand fixes.")
    def generate_pipeline(description: str, name: str = "",
                          edit_target: str = "") -> dict:
        from api.dependencies import db_instance, get_workspace_manager
        from core.run_launcher import generate_run_id, start_config_run
        description = (description or "").strip()
        if not description:
            return {"error": "description is required — what the pipeline should do "
                             "(or, with edit_target, the change to make)."}
        seed_inputs = None
        if edit_target:
            bad = bad_config_name(edit_target)
            if bad:
                return {"error": bad}
            seed_inputs = _forge_baseline(edit_target)
            if isinstance(seed_inputs, dict) and seed_inputs.get("error"):
                return seed_inputs
        pid = generate_run_id("forge-" + (name or description)[:40])
        result = start_config_run(db_instance, get_workspace_manager(),
                                  "pipeline_forge", pid, seed_text=description,
                                  seed_inputs=seed_inputs or None,
                                  name=name or f"forge {description[:40]}")
        if result.get("status") == "error":
            return {"error": result.get("message")}
        return {"run_id": result.get("run_id"), "project_id": pid,
                "config": "pipeline_forge", "edit_target": edit_target or None,
                "note": "The generator is scheduler-driven. wait_for_run(run_id) → "
                        "it pauses at the design review → answer_checkpoint → on "
                        "completion the new gen_<slug> appears in list_pipelines."}

    @tool("stop_pipeline", "write",
          "Cancel a run that is going nowhere — an unbounded loop, a wrong seed, a "
          "drive you no longer want. Marks it failed so the poller skips it. A run "
          "left spinning holds the scheduler's one-project-per-tick slot against "
          "every other project. " + _EITHER + " This one MUTATES, so when a project "
          "id has several runs the reply also lists the siblings.")
    def stop_pipeline(run_id: RunId, reason: str = "") -> dict:
        from api.dependencies import get_skillflow
        from core.trace_reader import resolve_run_ref
        sf = get_skillflow()
        run, resolved = resolve_run_ref(sf, run_id)
        if not run:
            return {"error": f"no run '{run_id}'"}
        echo = {"resolved": resolved} if resolved else {}
        # A read tool can afford to guess which run a project id meant; fail_run
        # cannot. `jinyong-winnable` holds two runs created 6 SECONDS apart, and
        # the one an operator would want to kill is the OLDER of them (the newer
        # one is the intended build; the older says "superseded: poller
        # auto-created this dpe_default_v2 run 6s before the intended dpe_game
        # run"). Newest-wins would fail the build and leave the run that is
        # actually holding the scheduler slot alive — the exact opposite of what
        # this tool is for, reported as {"status": "stopped"}. The disclosure in
        # `resolved` arrives after the mutation, which is too late to help.
        if resolved.get("other_runs"):
            return {**echo,
                    "error": (f"'{run_id}' is a project id with "
                              f"{len(resolved['other_runs']) + 1} runs, and this "
                              f"tool FAILS a run — it will not choose for you. "
                              f"Pass the run_id you mean. Candidates: "
                              + ", ".join(
                                  f"{r['run_id']} ({r['config']}, {r['status']})"
                                  for r in [{"run_id": resolved["run_id"],
                                             "config": resolved.get("config"),
                                             "status": run.get("status")}]
                                  + resolved["other_runs"]))}
        if run["status"] in ("completed", "failed"):
            return {**echo, "run_id": run["id"], "status": run["status"],
                    "message": f"already {run['status']}; nothing to stop"}
        try:
            report = sf.stop_run(run["id"],
                                 reason or "stopped via the MCP endpoint")
        except Exception as e:
            return {**echo, "error": f"could not stop it: {e}"}
        # A run that ended releases its checkout, a run that is draining keeps
        # it, and the reconciler decides which by re-reading the engine rather
        # than by trusting the outcome above.
        try:
            from core.run_isolation import reconcile_lease_after_stop
            reconcile_lease_after_stop(None, run["id"])
        except Exception:
            pass
        # This hard-coded {"status": "stopped"} and threw the report away. It is
        # the path the production driver actually uses (~/.AItelier/bin/mcp.py
        # stop_pipeline), and on 2026-09-05 it answered "stopped" over a step
        # that committed forty seconds later. A stop has two outcomes:
        #   stopped   the run is terminal, nothing is admitted, nothing further
        #             can be — no new effect starts;
        #   draining  operations admitted before the stop cannot be called off;
        #             the run ends when the last retires. NOT complete.
        # `recovery_required` means it will not end on its own: an admitted
        # operation's owner is gone or unobservable, which does NOT prove its
        # effects stopped, so nothing is retired automatically.
        report = report if isinstance(report, dict) else {}
        outcome = report.get("outcome") or "stopped"
        return {**echo, "run_id": run["id"],
                "status": {"draining": "draining",
                           "already_terminal": "already_terminal"}.get(
                               outcome, "stopped"),
                "outcome": outcome,
                "steps_closed": report.get("steps_closed") or [],
                "admitted_operations": report.get("admitted_operations") or [],
                "admitted_owner_state": report.get("admitted_owner_state") or {},
                "recovery_required": bool(report.get("recovery_required")),
                "recovery_hint": report.get("recovery_hint") or ""}

    @tool("archive_pipeline", "write",
          "Retire a generated pipeline. A generate → drive → fix loop leaves failed "
          "attempts behind, and deleting the files alone is NOT enough — the graph "
          "row keeps it runnable, so an archived-by-hand pipeline comes back as a "
          "zombie. This moves the files aside and records the name so the boot scan "
          "skips it; `purge=true` deletes the graph row too and cannot be undone.")
    def archive_pipeline(config: ConfigName, purge: bool = False) -> dict:
        from api.dependencies import get_config_registry, get_skillflow
        from core.pipeline_registry import archive_generated_pipeline
        bad = bad_config_name(config)
        if bad:
            return {"error": bad}
        try:
            return archive_generated_pipeline(get_skillflow(), get_config_registry(),
                                              config, purge=bool(purge))
        except Exception as e:
            return {"error": f"archive failed: {e}"}

    @tool("get_step_output", "read",
          "The files ONE step produced. get_run_summary returns only the final "
          "outputs, truncated — when a middle step is the suspect, this is how to "
          "read what it actually wrote. Each file is capped at 20000 chars; a file "
          "that was cut says so IN the text and appears in the `truncated` map with "
          "its real size, so a cut is never mistaken for the end of the file. Pass "
          "`file=<a key from the files map>` to read that one file alone at a "
          "200000-char cap — a whole step can be ~100 KB, so the cap stays and the "
          "way past it is per file. " + _EITHER)
    def get_step_output(run_id: RunId, step: StepId, file: str = "") -> dict:
        from api.dependencies import get_skillflow, get_workspace_manager
        from core.trace_reader import resolve_run_ref
        sf = get_skillflow()
        row, resolved = resolve_run_ref(sf, run_id)
        if not row:
            return {"error": f"no run '{run_id}'"}
        if bad_config_name(step):
            return {"error": f"invalid step id {step!r}"}
        # Which run a project id landed on, and what else it could have landed on.
        head = {"run_id": row["id"], "config": row.get("graph_name"), "step": step}
        if resolved:
            head["resolved"] = resolved
        # `run_id` above names the run ASKED FOR, but the files come from
        # get_final_path(project_id, step, graph_name) — a path with no run in it.
        # Two runs of the same config on one project therefore promote into the
        # same directory, the later overwriting the earlier, and asking for the
        # older run's id would hand back the newer run's files under the older
        # id. Say so instead of letting the label pass for provenance.
        share = _runs_sharing_step_dir(sf, row)
        if share:
            head["shared_step_dir"] = {
                "runs_of_this_config": [r["id"] for r in share],
                "note": ("this step directory is keyed by project+config, not by "
                         "run, so these runs share it and the files below are the "
                         "LAST promotion into it — not necessarily run "
                         f"{row['id']}'s. Check the run order before attributing "
                         "them."),
            }
        try:
            d = get_workspace_manager().get_final_path(
                row.get("project_id") or "", step, row.get("graph_name") or "")
        except Exception as e:
            return {**head, "error": f"could not resolve step '{step}': {e}"}
        if not d.exists():
            return {**head, "error": _no_step_output_reason(sf, row, step)}
        wanted = (file or "").strip()
        if wanted:
            target = (d / wanted).resolve()
            if not str(target).startswith(str(d.resolve()) + "/") \
                    or not target.is_file():
                return {**head, "error": f"no file '{wanted}' in step '{step}'. "
                                         f"Call it without `file` for the list."}
            paths, cap = [target], _ONE_FILE_CAP
        else:
            paths = [i for i in sorted(d.rglob("*"))
                     if i.is_file() and i.name != "_snapshot.json"]
            cap = _STEP_FILE_CAP
        files, truncated = {}, {}
        for item in paths:
            rel = str(item.relative_to(d))
            try:
                text = item.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            total = len(text)
            if total > cap:
                truncated[rel] = {"total_chars": total, "returned_chars": cap}
                more = "" if wanted else (
                    f" Read this file alone at the higher cap with "
                    f"get_step_output(run_id, step, file='{rel}').")
                text = text[:cap] + (
                    f"\n\n[TRUNCATED by get_step_output: {total} chars total, "
                    f"first {cap} returned.{more}]")
            files[rel] = text
        out = {**head, "files": files}
        if truncated:
            out["truncated"] = truncated
        return out

    # The skillflow docs tools, with their REAL parameters spelled out. Wrapping
    # them as `**kwargs` published a schema with one required field called
    # `kwargs`, so every call failed validation before reaching the tool — the
    # model could see them and could not use them (caught live, not in tests:
    # nothing asserted the published SCHEMA was callable).
    _SPEC = "This is the authoritative spec for the graph YAML edit_pipeline " \
            "accepts — read it before inventing a field."

    @tool("skillflow_docs_list", "read",
          "List skillflow's own documentation pages and schema sources. " + _SPEC)
    def skillflow_docs_list() -> dict:
        return _native_docs("skillflow_docs_list")

    @tool("skillflow_docs_search", "read",
          "Search skillflow's docs AND its authoritative schema source (graph.py / "
          "core.py) for a term — the fastest way to settle what a graph field "
          "actually means. " + _SPEC)
    def skillflow_docs_search(query: str) -> dict:
        return _native_docs("skillflow_docs_search", query=query)

    @tool("skillflow_docs_read", "read",
          "Read one skillflow doc or schema source, line-numbered, optionally a "
          "line range. Pair it with skillflow_docs_search's hits. " + _SPEC)
    def skillflow_docs_read(topic: str, start_line: int = None,
                            end_line: int = None) -> dict:
        kw = {"topic": topic}
        if start_line is not None:
            kw["start_line"] = start_line
        if end_line is not None:
            kw["end_line"] = end_line
        return _native_docs("skillflow_docs_read", **kw)


# get_step_output hands back a whole step directory, so the per-file cap is what
# keeps one call bounded — t_impl on a finished dpe_game run is 10 files and
# ~95 KB with the cap ALREADY applied. Raising it blindly is not the fix; the
# defect was that the cut was invisible. Three files there were sliced
# mid-sentence with nothing saying so, under a description promising "in full".
_STEP_FILE_CAP = 20000
# One named file, at ten times the cap. A step is many files; a file is one.
_ONE_FILE_CAP = 200000


def _quiescence_transport_projection(observation: dict) -> dict:
    """Keep inventory shape and decisions while withholding command/free text.

    The original digest belongs to the producer's unprojected observation,
    not these redacted bytes. Every blocker row and error entry remains present.
    """
    from core.state_driver_notes import _redact

    def project(value, field=""):
        if isinstance(value, dict):
            return {key: project(child, key) for key, child in value.items()}
        if isinstance(value, list):
            return [project(child, field) for child in value]
        if isinstance(value, str):
            if field in {"command", "detail", "error"} and value:
                return "[REDACTED DETAIL]"
            if field in {"lost", "unknown"} and ":" in value:
                value = value.partition(":")[0] + ":[REDACTED DETAIL]"
            # Ledger reasons are caller-supplied; even a colon prefix can be argv.
            if field == "reason" and value and value != "blocker inventory is malformed":
                return "[REDACTED DETAIL]"
            if field == "errors" and ": " in value:
                value = value.partition(": ")[0] + ": [REDACTED DETAIL]"
            return _redact(value)
        return value

    return project({key: value for key, value in observation.items() if key != "digest"})


def _runs_sharing_step_dir(sf, row: dict) -> list[dict]:
    """Other runs whose promoted output lands in the same directory as this one.

    Empty in the ordinary case (one run per project+config), which is why this
    stays a disclosure rather than a refusal.
    """
    pid, cfg = row.get("project_id"), row.get("graph_name")
    if not pid or not cfg:
        return []
    try:
        runs = [dict(r) for r in (sf.list_runs(project_id=pid) or [])]
    except Exception:
        return []
    same = [r for r in runs if r.get("graph_name") == cfg]
    return same if len(same) > 1 else []


def _no_step_output_reason(sf, row: dict, step: str) -> str:
    """Why a step directory is missing — three separate facts under one old message.

    "it may not have run yet" was asserted for `git_sync_pre` on a run whose own
    summary listed that step `completed`: it ran, and it writes no files. The same
    sentence also covered a step that is not in this config's graph at all. A
    caller cannot act on any of the three without being told which one it is.
    """
    try:
        steps = {s["step_id"]: s["status"] for s in sf.get_steps(row["id"])}
    except Exception:
        steps = {}
    config = row.get("graph_name") or "?"
    if steps and step not in steps:
        return (f"no step '{step}' in config '{config}' (run {row['id']}). "
                f"Steps: {', '.join(sorted(steps))}")
    status = steps.get(step)
    if status in (None, "pending"):
        return (f"step '{step}' has NOT run — status "
                f"{status or 'unknown (no step row)'} on run {row['id']}. "
                f"trace_list(run_id) shows what did.")
    return (f"step '{step}' RAN (status '{status}') and promoted no files — its "
            f"step directory does not exist. That is what a step writing nothing "
            f"into the step dir looks like; it is not missing output to hunt for. "
            f"trace_list(run_id, step='{step}') has what it did do.")


def _native_docs(name: str, **kwargs):
    """Call skillflow's OWN docs tool through the live loader.

    Not reimplemented: these read the engine's docs and schema source, so a copy
    would describe a skillflow other than the one actually running.
    """
    from api.dependencies import get_skillflow
    try:
        fn = get_skillflow()._tool_loader.load_fn(name)
    except Exception as e:
        return {"error": f"{name} is unavailable in this skillflow build: {e}"}
    try:
        return fn(**kwargs)
    except Exception as e:
        return {"error": f"{name} failed: {e}"}


def _forge_baseline(edit_target: str):
    """Seed the generator with an existing pipeline so it edits instead of designs.

    De-namespaces the role names first: the host re-applies the `<config>__` prefix
    exactly once at registration, so feeding namespaced names back in makes the
    emitter echo them and registration double-prefixes — `gen_x__gen_x__role` —
    which no longer matches the graph, and every step then silently falls back to
    a generic prompt. Same defence as the butler's own edit mode.
    """
    import json as _json

    import yaml as _yaml

    from core.pipeline_registry import _ROLE_SEP, generated_configs_dir
    gy = generated_configs_dir() / f"{edit_target}.yaml"
    if not gy.exists():
        return {"error": f"edit_target '{edit_target}' not found (no "
                         f"{edit_target}.yaml). Call list_pipelines."}
    prefix = edit_target + _ROLE_SEP
    graph = _yaml.safe_load(gy.read_text(encoding="utf-8")) or {}
    for step in graph.get("steps", []) if isinstance(graph, dict) else []:
        if isinstance(step, dict) and isinstance(step.get("agent_config"), str):
            if step["agent_config"].startswith(prefix):
                step["agent_config"] = step["agent_config"][len(prefix):]
    seeds = {"baseline_graph.yaml": _yaml.safe_dump(graph, sort_keys=False,
                                                    allow_unicode=True)}
    rj = gy.with_suffix(".roles.json")
    if rj.exists():
        try:
            roles = _json.loads(rj.read_text(encoding="utf-8")) or {}
            seeds["baseline_roles.json"] = _json.dumps(
                {(r[len(prefix):] if r.startswith(prefix) else r): v
                 for r, v in roles.items()}, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return seeds
