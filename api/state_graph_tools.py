"""MCP adapters for the same typed State DAG commands used by REST/driver."""
import inspect
import json
import os
import anyio

from core.state_driver_guide import (STATE_DRIVER_GUIDE, STATE_DRIVER_GUIDE_INDEX,
                                     guide_index_addresses)
from core.state_commands import READ_REQUESTS, describe, execute
from core.state_graph import CLOSED_STATUSES, StateGraphError, StateWriteBusy
from core.state_service import StateService

DEFAULT_MCP_MAX_RESPONSE_BYTES = 128 * 1024  # 128 KiB
MCP_MAX_RESPONSE_BYTES_ENV = "AITELIER_MCP_MAX_RESPONSE_BYTES"


def mcp_max_response_bytes() -> int:
    """Per-call MCP response byte ceiling (0 disables the cap)."""
    raw = os.getenv(MCP_MAX_RESPONSE_BYTES_ENV, "").strip()
    if not raw:
        return DEFAULT_MCP_MAX_RESPONSE_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MCP_MAX_RESPONSE_BYTES
    return value if value >= 0 else DEFAULT_MCP_MAX_RESPONSE_BYTES


def _oversized_read_hint(action: str, arguments: dict, result) -> str:
    pid = arguments.get("project_id") if isinstance(arguments, dict) else None
    pid_part = f"'project_id': {pid!r}" if isinstance(pid, str) and pid else "'project_id': '<project_id>'"
    if action == "project_overview":
        stats = ""
        if isinstance(result, dict):
            counts = result.get("counts") if isinstance(result.get("counts"), dict) else {}
            total = sum(v for v in counts.values() if isinstance(v, int))
            closed = sum(counts.get(s, 0) for s in CLOSED_STATUSES if isinstance(counts.get(s, 0), int))
            non_closed = total - closed
            if total:
                stats = f" Project has {total} DAG nodes ({closed} closed, {non_closed} non-closed)."
        return (
            f"{stats} Use state_graph_read(action='project_summary', arguments={{{pid_part}}}) for a bounded overview, "
            f"or state_graph_read(action='project_overview', arguments={{{pid_part}, 'include_closed': false, "
            "'compact': true, 'limit': 50}) (optionally filter by 'domain'/'facet', or use 'frontier', "
            "'search_nodes', 'design_catalog')."
        )
    if action == "get_graph":
        stats = ""
        if isinstance(result, dict) and isinstance(result.get("nodes"), list):
            stats = f" Graph has {len(result['nodes'])} DAG nodes."
        return (
            f"{stats} Use state_graph_read(action='project_summary', arguments={{{pid_part}}}), "
            "'frontier', 'search_nodes', or 'get_node' for individual nodes."
        )
    if action == "export_design_markdown":
        return (
            f" Use 'design_catalog', 'search_design_items', 'get_design_baseline', "
            f"and 'get_design_revision' to read specific design items instead of exporting the full baseline."
        )
    if action == "project_summary":
        return (
            f" Narrow with 'domain', 'facet', or a smaller 'limit' (e.g. limit=20) and page with 'open_after'."
        )
    return (
        " Narrow the query with a smaller 'limit', cursor ('after'/'open_after'), or filters "
        f"(or raise {MCP_MAX_RESPONSE_BYTES_ENV})."
    )


def _enforce_mcp_response_limit(action: str, arguments: dict, payload: dict) -> None:
    """Refuse oversized MCP read payloads with actionable narrowing hints instead of overflowing the host."""
    limit = mcp_max_response_bytes()
    if limit <= 0:
        return
    encoded_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
    if encoded_bytes <= limit:
        return
    from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
    hint = _oversized_read_hint(action, arguments, payload.get("result"))
    raise MCPToolError(
        f"response_too_large: state_graph_read(action={action!r}) returned {encoded_bytes} bytes "
        f"({encoded_bytes / 1024:.1f} KiB), exceeding the MCP response limit of {limit} bytes "
        f"({limit / 1024:.1f} KiB).{hint}"
    )


class StateWriteBusyRefusal(Exception):
    """A retryable `StateWriteBusy` carried out of `invoke` as typed values.

    Every other `StateGraphError` becomes an `MCPToolError` whose TEXT is the
    whole answer, which is what MCP has for a failed call. That shape loses the
    two values a busy refusal exists to deliver: the machine-readable code and
    the wait the caller should honour. So the busy refusal is handed to the tool
    body, which returns MCP's own failed-call result (`isError=True`) with both
    values in `structuredContent` — the one place over this transport where a
    client reads them without parsing prose. The message itself is unchanged.

    Deliberately NOT a `StateGraphError`: the generic clause below must not
    flatten this back into a tool error.
    """

    def __init__(self, refusal: StateWriteBusy):
        super().__init__(str(refusal))
        self.code = refusal.code
        self.retry_after = refusal.retry_after


def _busy_result(refusal: StateWriteBusyRefusal):
    """The `isError=True` CallToolResult that delivers `refusal` machine-readably."""
    from mcp.types import CallToolResult, TextContent
    return CallToolResult(
        content=[TextContent(type="text", text=str(refusal))],
        # Taken from the exception, never a constant: the wait belongs to the
        # refusal that was actually raised.
        structuredContent={"code": refusal.code, "retry_after": refusal.retry_after},
        isError=True)


# ── state_graph_read advertises the registry, it does not remember it ───────
# The registry (`core.state_commands.READ_REQUESTS`) is the only answer to
# "which actions does this tool dispatch?". The description used to be a second
# hand-typed answer and it drifted: `get_receipt`, `project_catalog`,
# `project_overview`, `project_run_summary`, `project_attempts`, `references`,
# `run_owners`, `attempt_detail`, `design_catalog`, `get_design_revision`,
# `get_design_baseline`, `get_design_bindings`, `export_design_markdown` and
# `check_design_markdown` were dispatchable and unnamed. A caller that had been
# handed a receipt id therefore had no way to learn the id could be dereferenced
# (iss-81058e51b53d46b0). The list below is DERIVED at import time, so a new
# read action is advertised the moment it is registered, and a name the registry
# does not have cannot survive in the text. The prose stays hand-written: it
# explains semantics, which a registry cannot.
UNDESCRIBED_READ_ACTIONS: dict[str, str] = {
    # name -> why it stays out of the description. EMPTY on purpose: every
    # READ_REQUESTS action is dispatchable through this tool, so hiding one is
    # the same defect in the other direction. An entry here is a recorded
    # decision and must carry its reason (e.g. "hook-internal", "mailbox-
    # internal"); tests/unit/test_state_read_description.py refuses an unknown
    # name, a reason-less entry, or an entry that is in fact still advertised.
}
DESCRIBED_READ_ACTIONS = tuple(sorted(set(READ_REQUESTS) - set(UNDESCRIBED_READ_ACTIONS)))
# Markers, not decoration: the guard test recovers the advertised set from the
# text a client really receives (between these two), so it compares the
# REGISTERED description with the registry rather than a copy of itself.
ACTION_LIST_MARKER = "Actions (generated from core.state_commands.READ_REQUESTS): "
ACTION_LIST_END = ". "
STATE_GRAPH_READ_DESCRIPTION = (
    "State query. Over MCP this whole tool requires writer authorization even though it does not mutate. "
    + ACTION_LIST_MARKER + ", ".join(DESCRIBED_READ_ACTIONS) + ACTION_LIST_END
    + "list_user_conversation reads both directions of one project's user conversation, keyset-paged. "
    "list_user_questions lists that conversation's question blocks (open, answered or all) with the "
    "replies citing each, newest first. "
    "get_driver_note returns the entry index, its counts and revision, never free text; the index "
    "(and driver_note_index) lists only current, listed entries unless "
    "include_superseded/include_delisted is set, and superseded_count/delisted_count report what it "
    "hides. search_driver_note_entries matches entry assertions and bodies (Unicode case-insensitive "
    "literal) with bounded redacted excerpts and a next_after cursor. search_driver_note_history "
    "returns bounded redacted excerpts of retired section text in revision order. Design queries "
    "return candidates/review hints, not semantic proof. Use cursor-based waits for updates. "
    "For large projects, prefer project_summary, project_overview(include_closed=false, compact=true, limit=50), "
    "frontier, search_nodes, or design_catalog rather than full project_overview/get_graph; MCP read responses "
    "exceeding AITELIER_MCP_MAX_RESPONSE_BYTES (default 128 KiB) are refused with narrowing hints. Exact "
    "arguments: state_graph_help. On the REST transport the table core.state_commands.PUBLIC_READS "
    "decides which of these an anonymous visitor may read.")


def mcp_read_trust(request) -> bool:
    """Whether the MCP caller behind ``request`` may read private State.

    The credential is the request itself, judged exactly as the MCP tool gate
    judges it (``api.mcp_router._mcp_may_read_private``: the external tunnel
    token on the tunnel, ``api.authz.may_read_private`` otherwise). NO request
    object is NO credential, so this returns False - a `_request_from` failure
    (an exception swallowed into None) must never be a way into private reads.
    """
    if request is None:
        return False
    from api.mcp_router import _mcp_may_read_private
    return _mcp_may_read_private(request)


def register_state_tools(tool, mcp, service_factory=None):
    def service():
        if service_factory is not None:
            return service_factory()
        from api.dependencies import get_db_manager, get_workspace_manager, get_skillflow, get_config_registry
        from api.mcp_router import _request_from, _start_driver
        from api.state_graph_routers import (authenticated_actor, authenticated_driver_id,
                                             authenticated_is_admin)
        request = None
        try:
            request = _request_from(mcp.get_context())
        except Exception:
            request = None
        # Trust comes from a REAL credential, never from a default and never from
        # "there was no request object". An HTTP request gets the same verdict as
        # the MCP tool gate (`_mcp_may_read_private`, external tunnel token
        # included); a transport that produced no request object carries no
        # credential at all and is UNTRUSTED, exactly like an anonymous visitor.
        return StateService(get_db_manager(), get_workspace_manager(), attach_driver=_start_driver,
                            actor=authenticated_actor(request),
                            runtime_factory=lambda: (get_skillflow(), get_config_registry()),
                            project_read_trusted=mcp_read_trust(request),
                            driver_id=authenticated_driver_id(request),
                            is_admin=authenticated_is_admin(request))

    def invoke(action, arguments, write):
        from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
        try:
            return execute(service(), action, arguments, allow_write=write)
        except StateWriteBusy as exc:
            # BEFORE the StateGraphError clause, because StateWriteBusy IS one:
            # this refusal is retryable and its code/wait must stay typed.
            raise StateWriteBusyRefusal(exc) from exc
        except StateGraphError as exc:
            # Unlike a success-shaped {error: ...}, this sets MCP isError=true.
            raise MCPToolError(str(exc)) from exc

    @tool("state_graph_help", "read", "Read the State DAG command schemas and trust boundary. State facts are separate from workflow execution. Use this before state_graph_read/write.")
    def state_graph_help() -> dict:
        # driver_guide is the INDEX, because this is the field every recovery hook
        # injects verbatim on every compaction. The full text is one fetch away.
        return {**describe(), "driver_guide": STATE_DRIVER_GUIDE_INDEX,
                "driver_guide_sections": guide_index_addresses(),
                "driver_guide_full_chars": len(STATE_DRIVER_GUIDE),
                "driver_prompt": "state_graph_driver", "driver_resource": "aitelier://state/driver-guide"}

    @tool("driver_whoami", "read", "Who this MCP credential is to AItelier: kind (driver/owner/legacy/anonymous), actor, driver_id, is_admin and, when driver identity is enabled, the driver's project memberships and capabilities. Call once at startup before waiting or dispatching (design/multi-driver-coop.md section 3.4). An unauthenticated caller gets kind=anonymous plus the onboarding doc and self-register command instead of a bare denial. Reveals no token.")
    def driver_whoami() -> dict:
        from api.mcp_router import _request_from, anonymous_driver_whoami
        request = _request_from(mcp.get_context())
        if service_factory is not None:
            # The State-only service authenticates per request itself.
            svc = service_factory()
            return {"kind": "state-only", "actor": svc.actor, "driver_id": getattr(svc, "driver_id", None)}
        from api import authz
        identity = authz.request_identity(request) if request is not None else None
        registry = authz.driver_registry()
        if identity is None:
            return anonymous_driver_whoami(registry is not None)
        out = {"enabled": registry is not None,
               "kind": identity.kind,
               "actor": identity.actor,
               "driver_id": identity.driver_id,
               "is_admin": bool(identity.is_admin)}
        if registry is not None and identity.driver_id:
            out["driver"] = registry.get(identity.driver_id)
        return out

    @tool("declare_driver_presence", "write", "Declare YOURSELF offline or back online (driver presence v2). status: offline|online; reason: optional, at most 200 characters; expected_return: optional ISO-8601 timestamp (offline only). The driver is the one whose credential makes the call - there is no driver argument. online (or any wait_for_driver_inbox / wait_for_state_change / wait_for_run, claim_node, heartbeat, start_external_attempt, report_external_attempt) ends the declaration. While you are offline - declared and not waiting, or unseen for longer than the stale bound - any other member of a project may take_over_claim your live claims there (fence +1); presence changes nothing else. Idempotent.")
    def declare_driver_presence(status: str, reason: str | None = None, expected_return: str | None = None) -> dict:
        from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
        from core.driver_presence import declare
        from core.drivers import DriverError
        svc = service()
        if not getattr(svc, "driver_id", None) or not svc.project_read_trusted:
            raise MCPToolError("driver_identity_required: presence is declared by a registered driver for itself")
        try:
            return declare(svc.db, svc.driver_id, status, reason, expected_return, actor=svc.actor)
        except DriverError as exc:
            raise MCPToolError(str(exc)) from exc

    # The description string is built at module import from READ_REQUESTS (see
    # STATE_GRAPH_READ_DESCRIPTION above) - never typed out here again.
    @tool("state_graph_read", "read", STATE_GRAPH_READ_DESCRIPTION)
    async def state_graph_read(action: str, arguments: dict) -> dict:
        from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
        try:
            result = await anyio.to_thread.run_sync(invoke, action, arguments, False)
            if inspect.isawaitable(result):
                result = await result
            payload = {"result": result}
            _enforce_mcp_response_limit(action, arguments, payload)
            return payload
        except StateWriteBusyRefusal as refusal:
            # A READ can be refused for a busy write lock: `wait_for_state_change`
            # records the driver's presence row before it waits. `invoke` raises
            # the typed refusal for it, and this surface answers it the same way
            # `state_graph_write` does - `isError` with the code and the wait in
            # `structuredContent` - instead of letting an exception that is
            # deliberately NOT a StateGraphError escape the tool as a transport
            # error. The caller retries either way; only one of the two shapes
            # tells it when.
            return _busy_result(refusal)
        except StateGraphError as exc:
            raise MCPToolError(str(exc)) from exc

    @tool("state_graph_write", "write", "Manage State facts using typed state_graph_help contracts. A registered driver may omit director_identity (its own id) and, when it is an active member of exactly one project, a required project_id; both are filled from its credential, except that a notebook write (write_driver_note_entry, supersede_driver_note_entry, delist_driver_note_entry) must name its notebook itself with project_id or driver_id. Actions include retire_context_run_protection (authenticated admin only; exact protected contextual run, node revision and original payload hash; preserves history and HOLD), archive_project / unarchive_project (authenticated admin only: hide a project from the owner's project list, or list it again; every project, node, attempt and evidence row is kept, dispatch and visibility are unchanged, and a driver credential is refused by name), report_issue, link_issue, resolve_issue, start_issue_work (an OPEN issue gets a work item outside the DAG that is claimed, attempted, evidenced and verified like a node; verifying it resolves the issue as fixed), send_director_message, acknowledge_director_message, resolve_director_message, send_driver_message, acknowledge_driver_message, resolve_driver_message, list_driver_messages (private driver inbox: a delivery there is acknowledged or resolved with acknowledge_driver_message or resolve_driver_message(delivery_id, expected_version, request_key) WITHOUT project_id - the message's project_id is context only), write_driver_note_entry, supersede_driver_note_entry, delist_driver_note_entry, create_project, add_nodes, revise_node, split_node, supersede_node, set_node_facet, start_attempt, recover_attempt, reconcile_attempt, disposition_failed_attempt, start_external_attempt, report_external_attempt, record_evidence, verify_node, import_tasks, claim_node, heartbeat, release_claim, set_claim_enforcement, set_review_independence, abandon_external_attempt, take_over_attempt, take_over_claim, register_subagent, offer_handoff, accept_handoff, decline_handoff, withdraw_handoff, send_user_message (a durable message to the project's user in the dashboard: idempotent per request_key, presentation only - it grants no permission, answers no checkpoint and is not evidence; reply_to_message_id answers one of the user's messages and is stored on the row), withdraw_user_question (take back one of YOUR unanswered questions as a record in the thread, with a reason; it leaves every open count, the question stays visible as withdrawn), send_user_conversation_message (the user's half of the same conversation: one durable row plus the inbox delivery that shows it to the addressed driver, no driver online required, presentation only), mark_user_conversation_read (advance the user's persisted read marker to a message actually shown; monotonic, idempotent, grants nothing). In a project with claim_enforcement=on, dispatch needs your live implement claim, reports need fence, and structural writes over work another driver holds are refused (design/multi-driver-coop.md section 7.3). The director notebook holds rules only (update_driver_note and force=informational are refused): in-flight state goes to the State DAG instead - attempts, set_node_hold, report_issue, set_node_priority. Retire a rule with supersede_driver_note_entry; delist only an entry that can no longer change a decision. Report observations (defects, gaps, hand-offs, questions) with report_issue, not add_nodes; nodes are acceptance-bearing goals. Fix an issue through start_issue_work rather than a new DAG node. Checkpoints stay ask; completion never implies verification. Evidence must come from an actual verifier, not invented passing results. Failed external or bound SkillFlow attempts may retain scoped evidence only after a terminal quiescent observation; they remain failed and unverifiable.")
    def state_graph_write(action: str, arguments: dict) -> dict:
        # The return annotation stays `dict` (it is the tool's published output
        # contract); a busy refusal is returned as an MCP CallToolResult instead,
        # because a tool error's text is the only place MCP would keep it as prose.
        try:
            return {"result": invoke(action, arguments, True)}
        except StateWriteBusyRefusal as refusal:
            return _busy_result(refusal)

    @mcp.prompt(name="state_graph_driver", description="State DAG protocol: register, wait by cursor, inspect evidence and accept across authorized transports")
    def state_graph_driver() -> str:
        return STATE_DRIVER_GUIDE

    @mcp.resource("aitelier://state/driver-guide", name="state_driver_guide",
                  description="Static State driver protocol; also available in state_graph_help for clients without prompts/resources",
                  mime_type="text/markdown")
    def state_driver_guide() -> str:
        return STATE_DRIVER_GUIDE
