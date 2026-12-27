"""Typed, finite command vocabulary shared by REST, MCP and the driver agent.

This is not reflection RPC: only the handlers enumerated below can be called.
Extra fields (including status=VERIFIED and spoofed reviewer identity) fail.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal

from pydantic import (BaseModel, ConfigDict, Field, ValidationError, field_serializer, field_validator,
                      model_validator)
from starlette.exceptions import HTTPException

from core.state_driver_guide import guide_section
from core.state_driver_index import (MAX_ASSERTION_CHARS, MAX_ENTRY_BODY_CHARS,
                                     MAX_INDEX_LIMIT, MAX_LANDED_CHARS, MAX_REASON_CHARS,
                                     SOFT_ASSERTION_CHARS)
from core.state_driver_notes import FREE_TEXT_CLOSED
from core.state_graph import StateGraphError, write_action_context

# A read the caller is not entitled to make about a project, raised from
# `execute` itself — the one chokepoint every transport (REST, MCP, driver, and a
# forged route a route author bolts a stolen guard onto) must pass through to
# obtain any project body. It is deliberately NOT a StateGraphError/NotFound/Conflict
# so the HTTP layer maps it to its own status rather than the 404/409/422 those
# carry. Its message is identical whether the project does not exist or exists but
# was never opened: a refusal that reads differently for the two is itself an
# existence oracle.
PROJECT_UNAVAILABLE = "This State DAG record is not available."


class ProjectPrivate(HTTPException):
    """Anonymous read of a project nobody has opened (or of a project that does
    not exist) — one indistinguishable refusal for both.

    It IS a Starlette `HTTPException` carrying status 403, not merely an
    `Exception` that some layer must remember to map: FastAPI's built-in
    handler turns every `HTTPException` into a JSON 403 on ANY app, including
    an embedder that mounts the state router with `FastAPI()` +
    `include_router(...)` and registers nothing. The 403 therefore does not
    depend on `apply_project_privacy` being called at every assembly point —
    it is a property of the exception itself."""

    def __init__(self) -> None:
        super().__init__(status_code=403, detail=PROJECT_UNAVAILABLE)

    def __str__(self) -> str:
        return PROJECT_UNAVAILABLE

class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Empty(Request):
    pass


class Project(Request):
    project_id: str


class CreateProject(Project):
    title: str
    source_project_id: str | None = None

class OpenProject(Project):
    pass


class CloseProject(Project):
    pass


class ArchiveProject(Project):
    """Hide ONE project from the owner's project list; every row is kept.

    The OWNER's door (`archive-is-an-owner-door`): it is accepted only with the
    credential the dashboard/owner path uses, i.e. the same admin verdict
    `retire_context_run_protection` is documented with, and a driver credential
    is refused BY NAME rather than silently doing nothing.
    """

    reason: str | None = Field(default=None, max_length=4000, description=(
        "Why this project is being hidden, recorded on the access row and in the "
        "project_archived event. Presentation/history only; it grants nothing."))


class UnarchiveProject(Project):
    """The counterpart of `ArchiveProject`: list the project again, unchanged."""

    reason: str | None = Field(default=None, max_length=4000, description=(
        "Optional note for the project_unarchived event; it grants nothing."))


class ProjectVisibility(Project):
    pass


class BundleBases(Project):
    """Project-scoped base discovery: newest 40 present custody commits."""
    limit: int = Field(default=40, ge=1, le=40)


class Node(Project):
    node_key: str


_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"


def _omit_default(schema: dict) -> None:
    schema.pop("default", None)


class NewNodeCriterion(BaseModel):
    """One acceptance check of a node being created. Mirrors core.state_graph.contract:
    exactly id, kind and description, each required."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=128, pattern=_KEY_PATTERN,
                    description="Unique within the node; letters/digits/._- starting with a letter or digit.")
    kind: Literal["test", "review", "human", "artifact", "integration"]
    description: str = Field(min_length=1, max_length=2000)


class NewNode(BaseModel):
    """One node for add_nodes. Mirrors core.state_graph.StateGraphStore._add: the
    creation key is `key` (read records call it node_key; that name is refused
    here), plus goal and acceptance, and optionally dependencies, priority, facet.
    Anything else, including status or workflow progress, is refused."""

    model_config = ConfigDict(extra="forbid", strict=True)

    key: str = Field(min_length=1, max_length=128, pattern=_KEY_PATTERN,
                     description="New node key (not node_key); unique in the project.")
    goal: str = Field(min_length=1, max_length=20000)
    acceptance: list[NewNodeCriterion] = Field(min_length=1, max_length=64, description=(
        "1-64 explicit checks with unique ids; an empty contract cannot pass."))
    dependencies: list[str] = Field(
        default=None, max_length=1000, json_schema_extra=_omit_default,
        description="Optional node keys this node depends on (default none); nodes in the same batch may be referenced.")
    priority: int = Field(default=0, ge=-100000, le=100000)
    facet: Literal["design", "contract", "test", "content", "integration"] | None = Field(
        default=None, json_schema_extra=_omit_default,
        description="Optional: design | contract | test | content | integration.")

    @field_validator("dependencies")
    @classmethod
    def _dependency_keys(cls, value):
        import re
        for dep in value:
            if not re.fullmatch(_KEY_PATTERN, dep):
                raise ValueError("dependency must be 1-128 letters/digits/._-, starting with a letter or digit")
        return value


class AddNodes(Project):
    nodes: list[NewNode] = Field(min_length=1, max_length=200)

    @field_serializer("nodes")
    def _sent_fields_only(self, nodes: list[NewNode]) -> list[dict]:
        # The graph still receives plain dicts holding only the fields sent.
        return [node.model_dump(exclude_unset=True) for node in nodes]



class ReviseNode(Node):
    expected_revision: int
    reason: str
    goal: str | None = None
    acceptance: list[dict] | None = None
    dependencies: list[str] | None = None


class SplitNode(Node):
    expected_revision: int
    children: list[dict]
    reason: str


class SupersedeNode(Node):
    expected_revision: int
    reason: str


class SetNodeFacet(Node):
    facet: str


class SetNodePriority(Node):
    priority: int
    expected_priority: int
    reason: str
    director_identity: str | None = None



class Frontier(Project):
    limit: int = 30


class Events(Project):
    after: int = 0
    limit: int = 100


class WaitForStateChange(Project):
    # Owner 2026-11-29: a driver's private inbox is part of every wait unless the caller turns it
    # off; None (the default) means "on for a caller that has a driver identity" (core/state_changes.py).
    include_driver_inbox: bool | None = None
    inbox_after: int = Field(default=0, ge=0)
    after: int = Field(default=0, ge=0, le=2**63-1)
    node_keys: list[str] | None = Field(default=None, min_length=1, max_length=100)
    attempt_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    note_after_revision: int | None = Field(
        default=None, ge=0, le=2**63-1,
        description="Retired 2026-10-06: the notebook revision no longer advances; any value "
                    "is refused with an explicit error.")
    filter_mode: Literal["all", "any"] = "all"
    actionable_only: bool = True
    return_when_idle: bool = False
    timeout_seconds: float = Field(default=30.0, ge=0, le=900)
    limit: int = Field(default=100, ge=1, le=500)
    include_lease_events: bool = Field(default=True, description=(
        "Wake on claim_acquired, claim_released and lease_expired (multi-driver leases), and let "
        "return_when_idle report attempts nobody renewed past their grace as action_required."))


# -- Multi-driver claims and leases (design/multi-driver-coop.md §4, P1) -----
class ClaimNode(Node):
    purpose: Literal["implement", "review", "investigate", "plan"]
    expected_revision: int
    request_key: str = Field(min_length=1, max_length=200)
    lease_seconds: int = Field(default=7200, ge=60, le=86400, description=(
        "Lease length; renew with heartbeat well before it runs out. Expiry plus 900 seconds of "
        "grace makes the claim reclaimable; nothing is cancelled."))
    workspace: str = Field(default="", max_length=500, description="Declared checkout, host:path#branch.")
    subagent: str | None = Field(default=None, max_length=320, description=(
        "Optional '<your driver_id>/<label>': the subagent this claim is held for, so one heartbeat "
        "item can renew all of that subagent's claims."))


class ReleaseClaim(Project):
    claim_id: str
    fence: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


class ClaimFence(Request):
    claim_id: str
    fence: int = Field(ge=1)


class AttemptFence(Request):
    attempt_id: str
    fence: int = Field(ge=0)


class SubagentRenewal(Request):
    subagent_id: str = Field(min_length=3, max_length=320)


class Heartbeat(Project):
    claims: list[ClaimFence] = Field(default_factory=list, max_length=100)
    attempts: list[AttemptFence] = Field(default_factory=list, max_length=100)
    subagents: list[SubagentRenewal] = Field(default_factory=list, max_length=100, description=(
        "Renews every live claim you hold for each '<your driver_id>/<label>'."))

    @model_validator(mode="after")
    def bounded_batch(self):
        if not 1 <= len(self.claims) + len(self.attempts) + len(self.subagents) <= 100:
            raise ValueError("heartbeat takes 1 to 100 items in total")
        return self


class ListClaims(Project):
    node_keys: list[str] | None = Field(default=None, min_length=1, max_length=100)
    statuses: list[Literal["live", "released", "expired", "transferred", "revoked", "taken_over"]] | None = Field(
        default=None, min_length=1, description="Defaults to live claims only.")
    driver_id: str | None = None
    limit: int = Field(default=100, ge=1, le=500)


class ClaimRef(Project):
    claim_id: str


class TakeOverClaim(Project):
    claim_id: str
    expected_fence: int = Field(ge=1)
    reason: str = Field(min_length=20, max_length=300, description=(
        "Why you take it over (recorded in history, the claim_taken_over event and the owner's notice)."))
    request_key: str = Field(min_length=1, max_length=200, description="Idempotent per (you, request_key).")


def _omit_null_default(schema: dict) -> None:
    schema.pop("default", None)


class MessageRefs(BaseModel):
    """The `refs` keys core/driver_inbox.py resolves for send_driver_message, each
    an existing record id; the service refuses any other key. Typed `str` with an
    unvalidated None default: an omitted key stays absent, while an explicit null
    (or bytes, under strict) is refused rather than silently dropped or coerced."""

    model_config = ConfigDict(extra="forbid", strict=True)

    node_key: str = Field(default=None, min_length=1, json_schema_extra=_omit_null_default,
                          description="Existing node in project_id (requires project_id).")
    attempt_id: str = Field(default=None, min_length=1, json_schema_extra=_omit_null_default)
    issue_id: str = Field(default=None, min_length=1, json_schema_extra=_omit_null_default)
    claim_id: str = Field(default=None, min_length=1, json_schema_extra=_omit_null_default)
    subagent_id: str = Field(default=None, min_length=1, json_schema_extra=_omit_null_default)


class SendDriverMessage(Request):
    request_key: str = Field(min_length=1, max_length=320)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(max_length=8000)
    target_driver_id: str | None = None
    project_members: str | None = None
    project_id: str | None = None
    kind: Literal["note", "request", "review_request", "handoff_offer", "handoff_reply"] = "note"
    delivery_mode: Literal["transient", "standing"] = "transient"
    refs: MessageRefs = Field(default_factory=MessageRefs, description=(
        "Optional: node_key (requires project_id), attempt_id, issue_id, claim_id, "
        "subagent_id, each a nonempty string naming an existing record."))
    reply_to_message_id: str | None = None
    reply_to_delivery_id: str | None = Field(default=None, max_length=200, description=(
        "A delivery addressed to THIS driver, from list_driver_messages or "
        "wait_for_driver_inbox (its delivery_id). The reply threads onto that message's "
        "thread. Name exactly one of reply_to_delivery_id or reply_to_message_id, not both."))

    @field_serializer("refs")
    def _set_refs_only(self, refs: MessageRefs) -> dict:
        # The service still receives a plain dict holding only the keys sent.
        return refs.model_dump(exclude_none=True)

    @model_validator(mode="after")
    def node_key_needs_project(self):
        if self.refs.node_key is not None and not self.project_id:
            raise ValueError("refs.node_key requires project_id")
        return self

class ListDriverMessages(Request):
    driver_id: str | None = None
    after: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=100)
    newest: bool = Field(default=False, description=(
        "Answer the NEWEST `limit` deliveries (descending seq, newest first) instead of the "
        "oldest `limit` above `after` (ascending). False keeps the forward keyset page. "
        "`after` still bounds the window; matched_total/has_more describe the same filtered set."))
    statuses: list[Literal["unread", "acknowledged", "resolved"]] | None = Field(
        default=None, min_length=1, description=(
            "Optional delivery-status filter. The page, matched_total and has_more all "
            "count only deliveries carrying one of these statuses."))

    @model_validator(mode="after")
    def statuses_are_unique(self):
        if self.statuses is not None and len(set(self.statuses)) != len(self.statuses):
            raise ValueError("statuses must be duplicate-free")
        return self


class MessageSegment(BaseModel):
    """One tagged block inside a message.

    The tag exists so the user can see, without opening the message, that some of
    it is a QUESTION they owe an answer to. It is presentation only: a `question`
    segment asks; it does not become a checkpoint and grants nothing.

    `id` names the block so a reply can cite exactly the question it answers. A
    caller may supply one; when it does not, the service assigns a stable one.
    Its shape is checked by `DriverInbox._segments`, the single refusal path.
    """

    kind: Literal["info", "question"]
    text: str = Field(min_length=1, max_length=2000)
    id: str | None = Field(default=None, description=(
        "Optional stable id for this block (1-64 of A-Z a-z 0-9 . _ : -), so a reply can "
        "cite it. Assigned by the service when omitted."))


class MessageAnswerRef(BaseModel):
    """One question a reply answers: the message that asked, and the block in it."""

    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: str = Field(min_length=1, max_length=200)
    segment_id: str = Field(min_length=1, max_length=64)


class SendUserMessage(Project):
    """Driver -> user: a durable dashboard message, never a State fact."""

    request_key: str = Field(min_length=1, max_length=320)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(max_length=8000)
    segments: list[MessageSegment] = Field(default_factory=list, max_length=20, description=(
        "Optional tagged blocks, kind info or question. One message may hold several "
        "info and several question blocks. A question block's id is what a reply cites: "
        "the user's answer returns as answers [{message_id, segment_id}]. Presentation "
        "only: a question asks; it answers no checkpoint."))
    refs: MessageRefs = Field(default_factory=MessageRefs, description=(
        "Optional: node_key (requires project_id), attempt_id, issue_id, claim_id, "
        "subagent_id, each a nonempty string naming an existing record. Context only: "
        "a ref never becomes evidence or acceptance."))
    reply_to_message_id: str | None = Field(default=None, max_length=200, description=(
        "The id of one of the USER's messages in this project, from "
        "list_user_conversation. The link is stored on the message; it grants nothing."))
    attachments: list[str] = Field(default_factory=list, max_length=10, description=(
        "Optional: up to 10 m_ refs from YOUR OWN media library (a director's, for this "
        "project's readers; the steward's, for the owner), each with its file still there; one "
        "that is not refuses the whole message (invalid_attachment). Shown in the dashboard "
        "conversation only."))

    @field_serializer("refs")
    def _set_refs_only(self, refs: MessageRefs) -> dict:
        return refs.model_dump(exclude_none=True)


class WithdrawUserQuestion(Project):
    """Driver -> user: take back one of YOUR open questions, as a record."""

    request_key: str = Field(min_length=1, max_length=320)
    message_id: str = Field(min_length=1, max_length=200, description=(
        "The message that asked: your send_user_message's message_id."))
    segment_id: str = Field(min_length=1, max_length=64, description=(
        "The question block's id in that message."))
    reason: str = Field(min_length=1, max_length=2000, description=(
        "Why it no longer needs an answer (resolved another way, overtaken, asked wrongly). "
        "The user reads it in the thread; the question itself stays visible as withdrawn."))


class ListUserMessages(Project):
    limit: int = Field(default=50, ge=1, le=200)


class SendUserConversationMessage(Project):
    """User -> driver: the other half of one project conversation.

    Needs no driver online, and is presentation only: the row - and the inbox
    delivery that shows it to the driver - grants nothing and answers nothing.
    """

    request_key: str = Field(min_length=1, max_length=320)
    body: str = Field(max_length=8000)
    subject: str | None = Field(default=None, min_length=1, max_length=200, description=(
        "Optional heading; defaults to a fixed label rather than a copy of the body."))
    reply_to_message_id: str | None = Field(default=None, max_length=200, description=(
        "The id of one message the DRIVER sent this project's user, from "
        "list_user_conversation. Persisted on the row and shown on read-back; a "
        "reply to an id that is not in this project's conversation is refused."))
    target_driver_id: str | None = Field(default=None, max_length=200, description=(
        "Who to address. Defaulted from the replied-to message's sender, or to this "
        "project's member drivers when this is not a reply."))
    answers: list[MessageAnswerRef] = Field(default_factory=list, max_length=20, description=(
        "Optional: the question blocks this reply answers, each as {message_id, segment_id} "
        "naming a `question` block of a driver message in this project. Each named question "
        "is closed for the user's rail; the answered message itself is not changed. A ref to "
        "anything else (another project, a missing block, an info block) or a repeated ref "
        "refuses the whole reply."))
    attachments: list[str] = Field(default_factory=list, max_length=10, description=(
        "Optional: up to 10 upload_ids from the conversation upload route, each an upload of "
        "yours in this project that no message carries yet; one that is not refuses the whole "
        "message (invalid_attachment). With attachments the body may be empty."))


class AckConversationUpload(Project):
    """A delivery target's host stored one dashboard upload or refused it (step 24.2b,
    design-steward 7.8.12a "宿主入库"). Which library subdirectory it went into is taken from
    the caller's driver token, never from the request: the request has no such field."""

    upload_id: str = Field(pattern=r"^u_[0-9a-f]{16}$", description=(
        "The upload_id from the message's attachments."))
    ref: str | None = Field(default=None, pattern=r"^m_[0-9a-f]{16}$", description=(
        "The m_ ref the host's own media library gave the stored file."))
    refused: Literal["too_large", "type", "unsupported", "gone"] | None = Field(default=None, description=(
        "The library's refusal instead of a ref; gone when the staged bytes could no longer be fetched."))

    @model_validator(mode="after")
    def _ref_or_refused(self):
        if (self.ref is None) == (self.refused is None):
            raise ValueError("exactly one of ref and refused")
        return self


class ListUserConversation(Project):
    limit: int = Field(default=30, ge=1, le=200)
    cursor: str | None = Field(default=None, max_length=1000, description=(
        "`next_cursor` from the previous page. Keyset on (created_at, message_id), "
        "strictly older, so walking every page returns each message exactly once. "
        "Omit for the newest page; `next_cursor: null` is the end of history."))


class ListUserQuestions(Project):
    status: Literal["open", "answered", "withdrawn", "all"] = Field(default="open", description=(
        "Which question blocks: `open` (no reply cites it and its asker has not withdrawn it), "
        "`answered`, `withdrawn`, or `all`."))
    limit: int = Field(default=50, ge=1, le=200)


class MarkUserConversationRead(Project):
    """Move the user's persisted read marker to a message they were shown."""

    message_id: str = Field(min_length=1, max_length=200, description=(
        "The newest message the user actually SAW (a message_id from "
        "list_user_conversation), never 'now': a message that arrives while the "
        "page is open stays unread until the page shows it. Monotonic and "
        "idempotent - the marker never moves backwards and marking the same "
        "position twice changes nothing."))


class UserConversationUnread(Request):
    project_id: str | None = Field(default=None, description=(
        "Limit the count to one project. Omit for every project with driver messages."))


class WaitForDriverInbox(Request):
    driver_id: str | None = None
    after: int = Field(default=0, ge=0)
    timeout_seconds: float = Field(default=30, ge=0, le=900)
    return_when_idle: bool = False

class DriverDeliveryTransition(Request):
    delivery_id: str
    expected_version: int = Field(ge=1)
    request_key: str = Field(min_length=1, max_length=320)
    break_glass_reason: str | None = Field(default=None, min_length=1, max_length=500)


# -- Multi-driver P3: enforcement, reclaim, subagents, handoffs (design §4.4, §4.6, §6, §7.3)
class SetClaimEnforcement(Project):
    claim_enforcement: Literal["off", "on"] = Field(description=(
        "on: start_attempt/start_external_attempt need your live implement claim, reports need the owner "
        "fence, structural writes over work another driver holds are refused (not_owner), checkpoints are "
        "answered by the attempt owner. The only enforcement switch; default off."))
    expected_revision: int
    reason: str = Field(min_length=1, max_length=4000)


class SetReviewIndependence(Project):
    review_independence: Literal["off", "advisory"] = Field(description=(
        "advisory: verify_node still succeeds, but a review criterion whose latest evidence came from the "
        "attempt's current or former owner marks the receipt provenance self_reviewed=true and counts in "
        "project_overview.self_reviewed_receipts. Visibility only; there is no required mode. "
        "Default off."))
    expected_revision: int
    reason: str = Field(min_length=1, max_length=4000)


class AbandonExternalAttempt(Request):
    attempt_id: str
    expected_owner_fence: int = Field(ge=0)
    abandon_kind: Literal["confirmed_stopped", "unknown"] = Field(description=(
        "confirmed_stopped: you attest the old worker is quiescent (report_ref/report_sha256 required). "
        "unknown: you do not know; the node's next attempt must declare base_sha and another workspace."))
    reason: str = Field(min_length=1, max_length=4000)
    report_ref: str | None = None
    report_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    override_reason: str | None = Field(default=None, max_length=2000, description=(
        "Required to reclaim a legacy_unleased attempt (no lease); never shortens a live lease."))


class TakeOverAttempt(Request):
    attempt_id: str
    expected_owner_fence: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=4000)
    override_reason: str | None = Field(default=None, max_length=2000)


class RegisterSubagent(Project):
    attempt_id: str
    label: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$",
                       description="subagent_id becomes '<your driver_id>/<label>'.")
    workspace: str = Field(min_length=1, max_length=500, description="The checkout it writes, host:path#branch.")


class ListSubagents(Project):
    attempt_id: str | None = None
    parent_driver_id: str | None = None
    limit: int = Field(default=100, ge=1, le=500)


class OfferHandoff(Project):
    request_key: str = Field(min_length=1, max_length=200)
    expected_owner_fence: int = Field(ge=0)
    package: dict = Field(description=(
        "Bounded (16 KiB) structured references: context_hash, observation_version, event_cursor, source, "
        "workspace, workers{quiescent,detail,host}, pending_checkpoint, reports[{ref,sha256}], open_issue_ids, "
        "note_entries, private_notes, subagents, next_step (<=2000 chars). Stored on the handoff, never in "
        "the notebook. workers.quiescent other than true makes accept warn (quiescence_warning), not refuse."))
    attempt_id: str | None = None
    claim_id: str | None = None
    to_driver_id: str = Field(min_length=1, max_length=320, description="The one driver you offer it to.")

    @model_validator(mode="after")
    def one_subject(self):
        if (self.attempt_id is None) == (self.claim_id is None):
            raise ValueError("offer exactly one of attempt_id or claim_id")
        return self


class HandoffRef(Project):
    handoff_id: str


class AcceptHandoff(HandoffRef):
    expected_owner_fence: int = Field(ge=0)


class DeclineHandoff(HandoffRef):
    reason: str = Field(min_length=1, max_length=2000)


class WithdrawHandoff(HandoffRef):
    reason: str = Field(default="", max_length=2000)


class ListHandoffs(Project):
    statuses: list[Literal["offered", "accepted", "declined", "withdrawn", "expired"]] | None = Field(
        default=None, min_length=1)
    limit: int = Field(default=100, ge=1, le=500)


class SendDirectorMessage(Request):
    protocol_version: Literal["v2","v3"] = "v2"
    sender_project_id: str
    director_identity: str
    request_key: str
    subject: str
    body: str
    target_project_id: str | None = None
    broadcast: bool = False
    reply_to_delivery_id: str | None = None
    delivery_mode: Literal["transient", "standing"] = "transient"
    ack_mode: Literal["at_least_n","broadcast"] | None = None
    ack_quorum: int | None = Field(default=None, ge=1)
    # Step 24.1c (design-steward 7.8.10a): the steward's handoff names the owner message
    # it passes on; the backend checks it is one (anyone else: refused).
    cites_owner_message_id: str | None = Field(default=None, min_length=1, max_length=320, description=(
        "the steward only: the owner's message in its conversation that this letter passes on"))


class ListDirectorMessages(Project):
    ack_mode: Literal["at_least_n","broadcast"] | None = None
    protocol_version: Literal["v2","v3"] = "v2"
    needs_my_ack: bool = False
    after: int = 0
    limit: int = 100
    delivery_mode: Literal["transient", "standing"] | None = None
    statuses: list[Literal["unread", "acknowledged", "resolved"]] | None = Field(
        default=None, min_length=1)

    @model_validator(mode="after")
    def statuses_are_unique(self):
        if self.statuses is not None and len(set(self.statuses)) != len(self.statuses):
            raise ValueError("statuses must be duplicate-free")
        return self


class TransitionDirectorMessage(Project):
    protocol_version: Literal["v2","v3"] = "v2"
    delivery_id: str
    expected_version: int
    request_key: str


class DriverNote(Project):
    pass


class DriverNoteHistory(Project):
    after_revision: int = Field(default=0, ge=0, le=2**63-1)
    limit: int = Field(default=100, ge=1, le=500)


class SearchDriverNoteHistory(Project):
    query: str = Field(default="", max_length=500,
                       description="Unicode case-insensitive literal text; empty lists filtered revisions.")
    section: Literal["permanent", "temporary"] | None = Field(
        default=None, description="Exact changed-section filter.")
    actor: str | None = Field(
        default=None, min_length=1, max_length=320,
        description="Exact authenticated actor filter; returned metadata is redacted.")
    director_identity: str | None = Field(
        default=None, min_length=1, max_length=320,
        description="Exact recorded director identity filter; returned metadata is redacted.")
    after_revision: int = Field(default=0, ge=0, le=2**63-1,
                                description="Exclusive stable pagination cursor.")
    min_revision: int | None = Field(
        default=None, ge=1, le=2**63-1, description="Inclusive minimum revision.")
    max_revision: int | None = Field(
        default=None, ge=1, le=2**63-1, description="Inclusive maximum revision.")
    created_after: str | None = Field(default=None, max_length=64,
                                       description="Exclusive timezone-aware ISO-8601 lower bound.",
                                       json_schema_extra={"format": "date-time"})
    created_before: str | None = Field(default=None, max_length=64,
                                        description="Exclusive timezone-aware ISO-8601 upper bound.",
                                        json_schema_extra={"format": "date-time"})
    limit: int = Field(default=20, ge=1, le=100,
                       description="Maximum entries returned per page, ordered by revision ascending.")
    excerpt_chars: int = Field(default=320, ge=64, le=1000,
                               description="Maximum characters in each redacted excerpt.")


class NotebookScopeRequest(Request):
    project_id: str | None = None
    driver_id: str | None = None
    break_glass_reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def one_notebook_scope(self):
        if bool(self.project_id) == bool(self.driver_id):
            if self.project_id:
                raise ValueError(
                    "project_id and driver_id both name a notebook, so send only one of them.")
            raise ValueError(
                "name the notebook with project_id (the project's public notebook) or driver_id "
                "(your private notebook); nothing is defaulted, because a default would publish "
                "text you may have meant for your private notebook.")
        return self

class DriverNoteEntry(NotebookScopeRequest):
    entry_id: str = Field(min_length=12, max_length=12,
                          description="The 12-hex address suffix returned by write_driver_note_entry.")


class GetDriverNote(NotebookScopeRequest):
    include_superseded: bool = Field(
        default=False, description=(
            "Include superseded entries (with superseded_by). By default the index holds only "
            "current entries; superseded_count reports how many it hides."))
    include_delisted: bool = Field(
        default=False, description="Include entries evicted from the index; their bodies stay readable.")


class ProjectDriverNote(Project):
    include_superseded: bool = False
    include_delisted: bool = False


class DriverNoteIndex(GetDriverNote):
    limit: int = Field(default=100, ge=1, le=MAX_INDEX_LIMIT)
    force: Literal["in_force", "informational"] | None = Field(
        default=None, description=(
            "Only entries of this force. Omitted, every force is listed. The startup snapshot "
            "lists only the newest informational entries; this reads the others."))


class SearchDriverNoteEntries(GetDriverNote):
    query: str = Field(default="", max_length=500, description=(
        "Unicode case-insensitive literal text matched against each entry's assertion AND "
        "body; empty lists every entry the filters admit."))
    after: str | None = Field(default=None, min_length=12, max_length=12, description=(
        "Exclusive stable cursor: the entry_id returned as next_after. Results are ordered "
        "by (created_at, entry_id) ascending."))
    limit: int = Field(default=20, ge=1, le=100, description="Maximum hits returned per page.")
    excerpt_chars: int = Field(default=320, ge=64, le=1000,
                               description="Maximum characters in each redacted excerpt.")


class WriteDriverNoteEntry(NotebookScopeRequest):
    assertion: str = Field(
        min_length=1, max_length=MAX_ASSERTION_CHARS, description=(
            f"One line a reader cannot violate, WITH its status, not a topic. Keep at or under "
            f"{SOFT_ASSERTION_CHARS} characters when possible (longer assertions up to the "
            f"{MAX_ASSERTION_CHARS}-character cap are accepted with soft advice). Over the cap the "
            "write is refused; it is never truncated and never silently dropped."))
    body: str = Field(min_length=1, max_length=MAX_ENTRY_BODY_CHARS, description=(
        "The narrative, fetched by address with get_driver_note_entry. Never injected."))
    director_identity: str = Field(min_length=1, max_length=320)
    # A plain string so that "informational" reaches the core refusal and its
    # verbatim message instead of a generic enum validation error. The schema
    # advertises in_force only.
    force: str = Field(default="in_force", max_length=32, json_schema_extra={"enum":["in_force"]})

    @model_validator(mode="after")
    def driver_default_force(self):
        if self.driver_id and "force" not in self.model_fields_set:
            self.force = "informational"
        return self
    landed: str = Field(default="", max_length=MAX_LANDED_CHARS, description=(
        "Landed status, e.g. 'three places VERIFIED'. Landed is NOT expired: a landed rule "
        "stays in force."))


class SupersedeDriverNoteEntry(WriteDriverNoteEntry):
    entry_id: str = Field(min_length=12, max_length=12, description="The address being retired.")
    reason: str = Field(min_length=1, max_length=MAX_REASON_CHARS)


class DelistDriverNoteEntry(NotebookScopeRequest):
    entry_id: str = Field(min_length=12, max_length=12)
    reason: str = Field(min_length=1, max_length=MAX_REASON_CHARS, description=(
        "Kept with the entry, not a one-shot command-line argument."))
    director_identity: str = Field(min_length=1, max_length=320)


class DriverGuideSection(Request):
    address: str = Field(min_length=1, max_length=200,
                         description="guide://<slug> from the injected guide index.")


def _driver_guide_section(address: str) -> dict:
    try:
        return guide_section(address)
    except KeyError as exc:
        raise StateGraphError(str(exc.args[0])) from exc


class ReportIssue(Project):
    request_key: str = Field(min_length=1, max_length=200)
    kind: Literal["defect", "gap", "handoff", "question"]
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    director_identity: str = Field(min_length=1, max_length=320)
    node_keys: list[str] = Field(default_factory=list, max_length=20, description=(
        "Optional related nodes. Linking never changes a node's status, revision or readiness."))
    source: str | None = Field(default=None, max_length=400, description=(
        "Provenance reference, e.g. a director-message delivery_id, attempt_id or report path."))


class IssueRef(Project):
    issue_id: str


class ListIssues(Project):
    statuses: list[Literal["open", "absorbed", "promoted", "duplicate", "fixed", "observed", "rejected", "moot"]] | None = Field(
        default=None, min_length=1)
    kinds: list[Literal["defect", "gap", "handoff", "question"]] | None = Field(default=None, min_length=1)
    node_key: str | None = None
    after: int = Field(default=0, ge=0, le=2**63-1)
    limit: int = Field(default=50, ge=1, le=200)


class LinkIssue(IssueRef):
    expected_version: int = Field(ge=1)
    node_keys: list[str] = Field(max_length=20, description=(
        "Nodes to link. By default they are ADDED to the issue's current links (an empty list keeps "
        "them all); the effective set may hold at most 20 nodes."))
    reason: str = Field(min_length=1, max_length=4000)
    replace_existing: bool = Field(default=False, description=(
        "Optional strict boolean, default false. true is DESTRUCTIVE: node_keys becomes the exact new "
        "link set, so every other current link is removed (an empty node_keys clears all links)."))


class ResolveIssue(IssueRef):
    expected_version: int = Field(ge=1)
    resolution: Literal["absorbed", "promoted", "duplicate", "fixed", "observed", "rejected", "moot"] = Field(description=(
        "absorbed: node_key+node_revision of a revision created after the report; "
        "promoted: node_key of a node created after the report; "
        "duplicate: exactly one of duplicate_of (issue) or node_key; "
        "fixed: receipt_id+artifact of an existing verified acceptance receipt in this "
        "project (the issue was already fixed under an existing contract; no node is "
        "created, revised or verified by this closure); "
        "observed: artifact only - the fix is present in a shipped artifact and was observed "
        "directly, but no State node ever carried it (use this instead of fixed, which would "
        "claim a receipt that does not exist); "
        "rejected: reason only; "
        "moot: artifact only - the subject object was measurably absent at the named artifact; "
        "the observation is retained verbatim and cannot be re-measured (a report about a "
        "directory, commit or report dir that is gone: no node can absorb it and no shipped "
        "artifact carries a fix, so fixed and observed would both be false). Requires the "
        "artifact at which the absence was measured; refuses node_key, node_revision, "
        "duplicate_of and receipt_id."))
    reason: str = Field(min_length=1, max_length=4000)
    director_identity: str = Field(min_length=1, max_length=320)
    node_key: str | None = None
    node_revision: int | None = Field(default=None, ge=1)
    duplicate_of: str | None = None
    receipt_id: str | None = Field(default=None, max_length=128, description=(
        "fixed only: an existing acceptance receipt (state_acceptances.receipt_id) in this project."))
    artifact: str | None = Field(default=None, max_length=128, description=(
        "fixed: the receipt's exact artifact_ref; observed: the shipped artifact the fix was seen in; "
        "moot: the exact artifact or HEAD at which the subject object was measured absent."))


class StartIssueWork(IssueRef):
    """Give an OPEN issue a work item, so its fix is dispatched without adding a DAG node."""
    expected_version: int = Field(ge=1)
    acceptance: list[NewNodeCriterion] = Field(min_length=1, max_length=64, description=(
        "1-64 explicit checks the fix is accepted against, exactly as add_nodes takes them."))
    director_identity: str = Field(min_length=1, max_length=320)
    priority: int = Field(default=0, ge=-100000, le=100000)


class Attempt(Request):
    attempt_id: str


class Receipt(Project):
    """One published acceptance receipt, read back by the id a caller holds.

    `project_id` is not decoration: it SCOPES the read, so a receipt of another
    project is refused exactly like one that does not exist."""
    receipt_id: str


class RequestAttemptBase(Attempt):
    base_sha: str


class RecoverAttempt(Attempt):
    # P3: a recovery that launches a still-reserved attempt in an enforced
    # project rides the owner's live implement claim; name it (and its fence)
    # to launch deliberately on a claim that replaced the one the attempt was
    # reserved on.
    claim_id: str | None = None
    fence: int | None = Field(default=None, ge=1)


class RetireReservation(Attempt):
    reason: str


class ListAttempts(Node):
    limit: int = 100


class FrozenPrerequisiteCheck(Request):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    probe: Literal["source_head", "sha256_file", "runtime_capability", "review_input_bundle"]
    arguments: dict
    expected: Any


class FrozenPrerequisites(Request):
    version: Literal[1]
    checks: list[FrozenPrerequisiteCheck] = Field(min_length=1, max_length=64)


class StartAttempt(Node):
    expected_revision: int
    workflow: str
    request_key: str
    instruction: str = ""
    base_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    # P3: in an enforced project the dispatch rides your live implement claim;
    # naming it pins the fence you believe you hold (stale_fence otherwise).
    claim_id: str | None = None
    fence: int | None = Field(default=None, ge=1)
    # Continue a FAILED SkillFlow attempt of this node: its branch head becomes
    # the new run's base and its staged draft is seeded into the new staging.
    # Explicit, so a relay is a recorded decision taken after inspecting the
    # draft (relay_inventory on the failed attempt), never a blind retry.
    continue_from: str | None = None
    # The `digest` read from that attempt's relay_inventory; REQUIRED with
    # continue_from. The relay is refused if the branch head or any staged
    # file differs from what the director read — the copy is bound to the
    # inspected draft.
    relay_digest: str | None = None
    # Exact, executor-neutral checks interpreted by SkillFlow before launch.
    # The descriptor is frozen into the attempt and validated fail-closed by
    # the framework; AItelier supplies only read-only host probes.
    frozen_prerequisites: FrozenPrerequisites | None = None


class StartExternalAttempt(Node):
    expected_revision: int
    harness: str
    external_id: str
    request_key: str
    instruction: str = ""
    base_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    claim_id: str | None = None
    fence: int | None = Field(default=None, ge=1)


class DispositionFailedAttempt(Attempt):
    disposition: Literal["continue-workflow", "handoff-external", "leave-stopped"]
    request_key: str | None = None
    relay_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    instruction: str = ""
    harness: str | None = None
    external_id: str | None = None

    @model_validator(mode="after")
    def exact_disposition_shape(self):
        launch = self.disposition != "leave-stopped"
        if launch and (self.request_key is None or self.relay_digest is None):
            raise ValueError("continue-workflow and handoff-external require request_key and relay_digest")
        if not launch and any(v is not None for v in (
                self.request_key, self.relay_digest, self.harness, self.external_id)):
            raise ValueError("leave-stopped takes only attempt_id, disposition and optional instruction")
        if self.disposition == "continue-workflow" and (self.harness is not None or self.external_id is not None):
            raise ValueError("continue-workflow does not accept external harness identity")
        if self.disposition == "handoff-external" and (self.harness is None or self.external_id is None):
            raise ValueError("handoff-external requires harness and external_id")
        return self


class ExternalObservation(Attempt):
    observation_id: str
    expected_version: int
    context_hash: str
    status: str
    report_ref: str = Field(description=(
        "For ordinary running, paused and unknown observations, a bounded text reference and "
        "report_sha256 are recorded without inspecting bytes; the reference may be relative or unavailable. "
        "Terminal candidate/failed reports and quiescent late reports on abandoned attempts require an "
        "absolute local path, or a file:// URL with an empty or localhost host, to a regular file whose "
        "bytes hash to report_sha256. Terminal reports require structured JSON with settled=true and "
        "usable=true, and status candidate/completed for candidate or failed for failed. Quiescent late "
        "reports are hash-verified without the terminal envelope check. A candidate whose report_sha256 is "
        "already bound to an observation with a different attempt_id or observation_id is refused (candidate "
        "report digest was already bound to an earlier observation): each separately registered attempt needs "
        "its own terminal JSON envelope bound to its attempt/context, which may reference a shared bundle or "
        "raw evidence file. Resending the same attempt_id and observation_id with an identical payload is an "
        "idempotent retry (idempotent=true), not a new candidate; a changed payload is refused."))
    report_sha256: str
    quiescent: bool = False
    artifact: str | None = None
    artifact_kind: str | None = Field(default=None, description=(
        "Only a candidate report may declare the artifact. 'git-sha1' means a 40-hex "
        "commit (no branch/tag/path alias) and requires a self-contained git_bundle "
        "in the report carrying exactly its absolute local path and sha256; 'sha256' "
        "means a 64-hex artifact or bundle digest. Omit for running/paused/unknown/failed."))
    detail: str = ""
    fence: int | None = Field(default=None, ge=0, description=(
        "The attempt's owner_fence you hold. Required in an enforced project (fence_required); a fence "
        "that ownership moved past is stale_fence. A report on an abandoned attempt is recorded as "
        "late_after_abandon/superseded."))


class Evidence(Attempt):
    evidence_id: str
    criterion_id: str
    verdict: str = Field(description=(
        "Evidence verdict. Failed attempts accept only pass or fail; "
        "candidate evidence retains the general pass/fail/skip contract."))
    artifact: str = Field(description=(
        "Exact artifact reviewed. Candidate evidence must match the attempt artifact. "
        "A terminal quiescent failed external or bound SkillFlow attempt may retain criterion evidence "
        "against one shared artifact, exactly once per criterion, but this never promotes "
        "the attempt or permits verification."))
    report_ref: str = Field(description=(
        "Absolute local path (or file:// URL) to a structured JSON criterion report. "
        "Require status=completed, settled=true and usable=true; status=candidate is "
        "valid for an external candidate observation but refused for criterion evidence. "
        "Include the exact criterion_id, artifact and verdict matching this evidence row. "
        "Completed describes the scoped check, not node acceptance; State retains immutable bytes."))
    report_sha256: str = Field(description="SHA-256 of the exact report_ref bytes.")
    detail: str = ""
    director_identity: str | None = Field(default=None, min_length=1, max_length=320,
        description="Optional self-declared recording director, separate from authenticated actor/reviewer. "
                    "Omission preserves legacy evidence and idempotency; this never grants authority.")

    @model_validator(mode="after")
    def attribution(self):
        from core.state_attempts import evidence_director_identity
        self.director_identity = evidence_director_identity(self.director_identity)
        return self


class Verify(Node):
    expected_revision: int
    attempt_id: str


class ImportTasks(Project):
    source_project_id: str


class ProjectCatalog(Request):
    repo_path: str | None = None
    after: str = ""
    limit: int = 100
    include_archived: bool = Field(default=False, description=(
        "Owner listing only: include projects the owner archived. The anonymous "
        "listing never applies the archive filter, so this changes nothing there."))


class ProjectOverview(Project):
    include_closed: bool = Field(default=True, description=(
        "Include closed nodes (VERIFIED, SUPERSEDED) in `nodes`. Set false on large projects to return only non-closed nodes while keeping full project counts."))
    statuses: list[Literal["OPEN", "CANDIDATE", "VERIFIED", "SUPERSEDED"]] | None = Field(default=None, min_length=1, max_length=4, description=(
        "Optional explicit status filter on `nodes`; takes precedence over include_closed."))
    domain: str | None = Field(default=None, min_length=1, max_length=128, description=(
        "Optional domain prefix filter (the segment before the first '.' in node_key)."))
    facet: Literal["design", "contract", "test", "content", "integration"] | None = Field(default=None, description=(
        "Optional node facet filter."))
    compact: bool = Field(default=False, description=(
        "Return slimmed node entries (drops redundant node_hold and verbose attempt columns)."))
    after: str = Field(default="", description=(
        "Keyset cursor (last returned node_key) for paging through `nodes` in node_key order."))
    limit: int | None = Field(default=None, ge=1, le=500, description=(
        "Optional page size for `nodes` (1-500). Returns `next_after` and `truncated`."))
    recent_closed_limit: int = Field(default=0, ge=0, le=50, description=(
        "Optional count (0-50) of most recently closed nodes to include in `recently_closed_nodes`."))


class ProjectSummary(Project):
    domain: str | None = Field(default=None, min_length=1, max_length=128, description=(
        "Optional domain prefix filter for `open_nodes` and `recently_closed_nodes`."))
    facet: Literal["design", "contract", "test", "content", "integration"] | None = Field(default=None, description=(
        "Optional node facet filter for `open_nodes` and `recently_closed_nodes`."))
    open_after: str = Field(default="", description=(
        "Keyset cursor (last returned node_key in `open_nodes`) for paging open work."))
    limit: int = Field(default=50, ge=1, le=200, description=(
        "Maximum compact open DAG nodes returned per page (1-200, default 50)."))
    recent_closed_limit: int = Field(default=10, ge=0, le=50, description=(
        "Maximum most recently closed nodes to include (0-50, default 10)."))


class ProjectAttempts(Project):
    after: int = 0
    limit: int = 30


class References(Project):
    node_key: str | None = None
    after: str = ""
    limit: int = 100


class RunOwner(Request):
    run_id: str


class BindSource(Project):
    repo_path: str
    expected_revision: int = 0


class DispatchPolicy(Project):
    dispatch: str
    expected_revision: int
    reason: str


class NodeHold(Node):
    held: bool
    expected_revision: int
    reason: str
    override_reason: str | None = Field(default=None, max_length=2000, description=(
        "P3: releasing a hold another driver placed, in an enforced project; the placer is notified."))


class HistoricalReference(Node):
    reference_id: str
    kind: str
    ref: str
    label: str
    provenance_actor: str
    artifact_ref: str | None = None
    report_sha256: str | None = None
    protect: bool = False


class RetireContextRunProtection(Node):
    reference_id: str
    run_id: str
    expected_revision: int = Field(ge=1, description="Current node contract revision, not hold revision.")
    expected_payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_key: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=4000, description=(
        "Admin correction of a known cross-project contextual protection; never releases HOLD."))


class RefreshProject(Project):
    after: int = 0
    limit: int = 20


class DesignRevision(Project):
    design_id: str
    revision: int


class SearchNodes(Project):
    query: str
    limit: int = 20


class SearchDesignItems(Project):
    query: str
    baseline_id: str | None = None
    scope: dict[str, str] | None = None
    limit: int = 20
    offset: int = 0


class DesignImpact(DesignRevision):
    baseline_id: str | None = None
    limit: int = 50
    max_visits: int = 1000


class CreateDesignRevision(Project):
    design_id: str
    expected_revision: int
    title: str
    statement: str
    rationale: str
    open_questions: list[str]
    scope: dict[str, str]
    lifecycle_status: str = "draft"
    kind: str = "rule"
    relations: list[dict] = Field(default_factory=list)


class DesignBaseline(Project):
    baseline_id: str


class CreateDesignBaseline(DesignBaseline):
    selected_revisions: list[dict]
    expected_baseline_id: str | None = None


class BindDesign(Node):
    expected_revision: int
    baseline_id: str
    bindings: list[dict]
    reason: str


class CheckDesignMarkdown(DesignBaseline):
    markdown: str


class DriverPostcompactGuidance(Project):
    # Owner standing-only selector (2026-10-15): True skips the broadcast
    # transient query and its count and returns only the current project
    # standing plus the authenticated driver's own standing notices. The typed
    # optional default False preserves the original aggregate behavior, bounds
    # and authorization exactly.
    standing_only: bool = False


class CreateStewardProposal(Project):
    """The steward proposes; only its owner can approve (plugin step 13).

    `project_id` is the steward's own project (filled from its credential), where
    its proposals and the owner's memory requests live; it is not the target."""

    request_key: str = Field(min_length=1, max_length=320)
    kind: Literal["create_project", "start_driver", "stop_driver", "archive_project", "unarchive_project",
                  "connection_change", "capability_route"]
    payload: dict[str, Any] = Field(description=(
        "create_project {project_id, title, goal, seed_nodes: [add_nodes node: {key, goal, acceptance, ...}]}; "
        "start_driver {project_id}; stop_driver {project_id} (what it would interrupt is recorded by the server); "
        "archive_project / unarchive_project {project_id, reason?} (hide a project from the owner's list, or "
        "list it again; never the steward's own project; the project must currently be listed / archived); "
        "connection_change {op: add|update|remove|reenable, conn_id, source: {kind: owner_message|director_letter, "
        "ref}, add: label, url, transport: streamable-http, auth_kind: none|header|oauth, header_name?, "
        "visibility: private|public; update: conn_uid, expect_config_version and at least one of label, "
        "visibility, enabled, tools; remove: conn_uid, expect_config_version; reenable: conn_uid, "
        "expect_config_version, tools; tools: [{raw_name, schema_sha256, allowed?, outward?, egress?, "
        "blocked_args?, daily_cap?}] (at most 64; a field left out is unchanged); never a secret} - the steward's "
        "own MCP connections (design-steward 7.8.10a); a widening change is approved on the dashboard only. "
        "capability_route {cap_id, route: [\"native\" | \"missing\" | a host tool name | a connection tool's exact "
        "name from search_tools] (1-8, first = main), source: {kind: owner_message, ref} | {kind: tool_search}} - "
        "which tools do one job of your basic capabilities (design-steward 7.8.24); a tool_search one is approved "
        "on the dashboard only."))
    reason: str = Field(min_length=1, max_length=4000)
    supersedes: str | None = Field(default=None, min_length=1, max_length=200, description=(
        "One of your OPEN proposals that this one replaces; it becomes superseded."))


class WithdrawStewardProposal(Project):
    request_key: str = Field(min_length=1, max_length=320)
    proposal_id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)


class ListStewardProposals(Request):
    status: Literal["open", "all"] = "open"
    limit: int = Field(default=50, ge=1, le=200)


class ListStewardMemoryRequests(Request):
    status: Literal["pending"] = "pending"
    limit: int = Field(default=50, ge=1, le=200)


class CompleteStewardMemoryRequest(Project):
    request_key: str = Field(min_length=1, max_length=320)
    request_id: str = Field(min_length=1, max_length=200)
    result: dict[str, Any]


# The steward's HOST takes the owner's media_clear the moment it starts the clear (the
# dashboard's 清空媒体, design-steward 7.8.12): within two minutes of the click, once
# (core.state_steward.take_media_clear).
class TakeStewardMediaClear(Project):
    request_key: str = Field(min_length=1, max_length=320)
    request_id: str = Field(min_length=1, max_length=200)


# Step 16: the steward's scheduled reminders (core.state_steward, design-steward 7.4).
_SCHEDULE = ("{kind: 'once', at: ISO time} or {kind: 'cron', expr: 5-field cron 'min hour day month weekday'}; "
             "runs at least 15 minutes apart")
_TZ = "IANA time zone; default Europe/Paris (AITELIER_OWNER_TZ)"


class ListStewardSchedules(Request):
    include_disabled: bool = True


class CreateStewardSchedule(Project):
    request_key: str = Field(min_length=1, max_length=320)
    title: str = Field(min_length=1, max_length=200)
    instruction: str = Field(min_length=1, max_length=2000)
    schedule: dict[str, Any] = Field(description=_SCHEDULE)
    tz: str | None = Field(default=None, min_length=1, max_length=64, description=_TZ)
    enabled: bool = True
    # Step 25 C11 (design-steward 7.9.4): family_group posts the instruction - then the exact
    # words for the group, at most 500 characters - into a bound family group; group names it
    # (its name or group_ref) when several are bound (step 23.1); channel may narrow it.
    target: Literal["owner", "family_group"] = "owner"
    channel: Literal["slack", "wechat"] | None = None
    group: str | None = Field(default=None, min_length=1, max_length=200)


class UpdateStewardSchedule(Project):
    request_key: str = Field(min_length=1, max_length=320)
    schedule_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    instruction: str | None = Field(default=None, min_length=1, max_length=2000)
    schedule: dict[str, Any] | None = Field(default=None, description=_SCHEDULE)
    tz: str | None = Field(default=None, min_length=1, max_length=64, description=_TZ)
    enabled: bool | None = None
    target: Literal["owner", "family_group"] | None = None
    channel: Literal["slack", "wechat"] | None = None
    group: str | None = Field(default=None, min_length=1, max_length=200)


class DeleteStewardSchedule(Project):
    request_key: str = Field(min_length=1, max_length=320)
    schedule_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)


class FireStewardSchedule(Project):
    request_key: str = Field(min_length=1, max_length=320)
    schedule_id: str = Field(min_length=1, max_length=64)
    expected_next_run_at: str = Field(min_length=1, max_length=64)


# Step 19: the owner's chat channels (core.state_channels, design-steward 7.2). The
# three writes are the steward's HOST's (its runtime code relays what a channel
# received); `project_id` is the steward's own project, filled from its credential.
_CHANNEL = Literal["slack", "wechat"]


class RelayOwnerMessage(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    sender_ref: str = Field(min_length=1, max_length=200)
    channel_message_ref: str = Field(min_length=1, max_length=200)
    # Bounded by the service in UTF-8 bytes (body_too_long), never truncated.
    body: str
    # When the channel says the message was written (ISO 8601); dates an approval phrase.
    channel_at: str | None = Field(default=None, min_length=1, max_length=64)
    # The channel client's question, not a relay: may this text be kept in its durable owed
    # store? Answered {store_text} and nothing is relayed, recorded or decided.
    precheck: bool = False
    # Step 24.2 (design-steward 7.8.12): the files' METADATA (kind, ref | refused, mime?, size?,
    # durationMs?), checked by core.media_types.normalise_attachments; no byte, no name.
    attachments: list[dict[str, Any]] | None = Field(default=None, max_length=10)


class BindOwnerChannel(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    sender_ref: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=32)
    # The channel message the code came in: a redelivery of it is answered once.
    channel_message_ref: str | None = Field(default=None, min_length=1, max_length=200)


class RecordChannelDelivery(Project):
    request_key: str = Field(min_length=1, max_length=320)
    message_id: str = Field(min_length=1, max_length=200)
    channel: _CHANNEL
    channel_message_ref: str | None = Field(default=None, min_length=1, max_length=200)
    error: str | None = Field(default=None, min_length=1, max_length=2000)


class PausedGroup(BaseModel):
    """One row of a channel's authoritative pause snapshot (a bound group's ref, a short
    reason code and the moment it was suspended)."""
    model_config = ConfigDict(extra="forbid", strict=True)
    group_ref: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=40)
    at: str = Field(min_length=1, max_length=64)

    @field_validator("at")
    @classmethod
    def _iso_at(cls, value):
        from datetime import datetime
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("at must be an ISO-8601 timestamp") from None
        return value


class ReportChannelStatus(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    connected: bool = Field(strict=True)
    # Bounded and checked by the service (detail_too_long, qr_svg_too_large, qr_svg_refused).
    detail: str | None = None
    qr_svg: str | None = None
    # The whole snapshot, empty when nothing is paused. Omitted means "leave group pauses as
    # they were" (older callers); a present list replaces them for this channel's bound groups.
    paused_groups: list[PausedGroup] | None = Field(default=None, max_length=20, json_schema_extra=_omit_default)


class ClaimChannelAlert(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    kind: Literal["down", "up"]
    down_since: str = Field(min_length=1, max_length=64)
    attempt: int = Field(strict=True, ge=1, le=2)
    # The channels the host cannot send through now; never the `via`. Not in the request digest.
    exclude: list[_CHANNEL] = Field(default_factory=list, max_length=2)


class RecordChannelAlert(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    kind: Literal["down", "up"]
    down_since: str = Field(min_length=1, max_length=64)
    attempt: int = Field(strict=True, ge=1, le=2)
    ok: bool = Field(strict=True)
    # Cut to core.state_channels.ALERT_ERROR_MAX by the service.
    error: str | None = Field(default=None, min_length=1, max_length=2000)


class CompleteOwnerChannelLoginRequest(Project):
    request_key: str = Field(min_length=1, max_length=320)
    request_id: str = Field(min_length=1, max_length=200)
    # {requested: true} or {refused, retry_after_s?}: checked by the service.
    result: dict[str, Any]


# Step 24.1a: the steward's own MCP connections (core.state_steward_connections,
# design-steward 7.8.4). The five steward_connection_* writes are the owner session's
# alone (the service checks); the steward's host writes the resync marker, and the
# steward may re-read a registered connection (refresh). The turn audience the gateway
# judges a private connection by is step 23's (set_steward_turn_audience, below).
class StewardConnectionUpsert(Request):
    conn_id: str = Field(min_length=1, max_length=40, description="^[a-z][a-z0-9]{1,19}$; fixed once added")
    label: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=1, max_length=500)
    auth_kind: Literal["none", "header", "oauth"] = "none"
    header_name: str | None = Field(default=None, min_length=1, max_length=64)
    visibility: Literal["private", "public"] = "private"
    enabled: bool = False


class StewardConnectionRef(Request):
    conn_id: str = Field(min_length=1, max_length=40)


class StewardConnectionToolsSet(Request):
    conn_id: str = Field(min_length=1, max_length=40)
    tools: list[dict[str, Any]] = Field(min_length=1, max_length=500, description=(
        "[{raw_name, allowed?, outward?, egress?, blocked_args?, daily_cap?, schema_sha256?}]; a field left out "
        "is unchanged; allowed=true needs the schema_sha256 that was shown (else definition_changed)"))


class StewardConnectionSecretSet(Request):
    conn_id: str = Field(min_length=1, max_length=40)
    # Written to the connection's secret file, never to State; null or "" clears it.
    value: str | None = Field(default=None, max_length=8192)


class StewardToolsResyncDue(Request):
    effective_hash: str = Field(min_length=64, max_length=64)


# Step 24.4: the basic-capabilities routes (core.state_steward_capabilities, design-steward
# 7.8.24). Both writes are the owner session's alone (the service checks); never the steward's.
class StewardCapabilitySet(Request):
    request_key: str = Field(min_length=1, max_length=320)
    cap_id: str = Field(min_length=1, max_length=40)
    expect_version: int = Field(ge=0, description="the row version read (0: not set)")
    route: list[dict[str, Any]] | None = Field(default=None, max_length=64, description=(
        "ordered, first = main: {kind: native} | {kind: missing} | {kind: host, tool} | "
        "{kind: conn, conn_id, raw_name}"))
    unset: bool = False


class StewardCapabilitiesClear(Request):
    request_key: str = Field(min_length=1, max_length=320)


# The dashboard's 清空媒体 (design-steward 7.8.12 "保留 30 天"): the owner session's alone (the
# service checks; never the steward's - not in STEWARD_WRITE_ACTIONS). It records one pending
# media_clear request the steward's HOST runs in code (core.state_steward.request_media_clear).
class StewardMediaClear(Request):
    request_key: str = Field(min_length=1, max_length=320)


# Step 24.1b (design-steward 7.8.9): outward actions confirmed by the person who asked.
# Both are the steward HOST's (code, never the model): the requester and the conversation
# come from the owner message named, and the text the person reads is written by code.
class CreateStewardConfirmation(Request):
    name: str = Field(min_length=1, max_length=100, description="the tool's public name mcp__sw__<conn_id>__<gw_name>")
    arguments: dict[str, Any] = Field(description="the exact arguments the tool will run with")
    requester_message_id: str = Field(min_length=1, max_length=100, description=(
        "the newest owner message of this turn (a chat channel's or the dashboard's); in a group turn the "
        "newest question of the turn"))
    audience: str = Field(default="owner", min_length=1, max_length=260)
    question_ids: list[str] | None = Field(default=None, max_length=20, description=(
        "a group turn: every question the turn took (its requester is their one sender)"))
    file_name: str | None = Field(default=None, max_length=200, description=(
        "send_media into a group only: the file's name the confirmation text shows (not part of the call)"))


class GetStewardConfirmation(Request):
    code: str = Field(min_length=5, max_length=5)
    # Step 23.1 (7.8.9 step 5): the turn run_confirmed runs in (the plugin's open turn); it arms
    # the record for that turn. Without it (director 602 defect 8): the read-only read of before.
    turn: str | None = Field(default=None, min_length=1, max_length=64)


class CancelStewardConfirmation(Request):
    code: str = Field(min_length=5, max_length=5)


class MessageSources(Request):
    message_ids: list[str] = Field(max_length=200)


class OwnerChannelSenderBound(Request):
    channel: _CHANNEL
    sender_ref: str = Field(min_length=1, max_length=200)


# Step 23: the steward in the owner's family group (core.state_groups, design-steward 7.7).
# The first four writes are the steward's HOST's, called in code with what the bridge
# received or what a group turn ended with; note_family_memory is the steward's family
# memory tool, accepted only from a group turn (public-read header + recorded audience).
class BindOwnerGroup(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    group_ref: str = Field(min_length=1, max_length=200)
    sender_ref: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=40)
    mention_prefix: str = Field(min_length=1, max_length=100)
    channel_message_ref: str | None = Field(default=None, min_length=1, max_length=200)


class RelayGroupMessage(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    group_ref: str = Field(min_length=1, max_length=200)
    sender_ref: str = Field(min_length=1, max_length=200)
    # The name the channel carried for this sender (its group event's `sender_name`), which
    # core.state_groups.relay_group_message records as the member's label so the group's
    # recent/kept rows name the person (owner's ruling of 2026-11-23). Blank is refused here
    # rather than stored: an empty string is not a name, and "no name" has one meaning only -
    # the caller that has none omits the field, and the member keeps the 成员X alias.
    sender_name: str | None = Field(default=None, min_length=1, max_length=200)
    channel_message_ref: str = Field(min_length=1, max_length=200)
    body: str
    channel_at: str | None = Field(default=None, min_length=1, max_length=64)
    attachments: list[dict[str, Any]] | None = Field(default=None, max_length=10)
    # design/steward-group-media.md section 3: a message that did not call the steward, kept
    # (one day) only while the group's media switch is on.
    kept: bool = False


# design/steward-group-media.md sections 2, 4 and 6 (owner 2026-11-23): the HOST's media-switch
# commands - a notice's check / sent / failed, the purge receipt, the hourly expiry of kept rows.
class GroupMediaNotice(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    group_ref: str = Field(min_length=1, max_length=200)
    epoch: str = Field(min_length=1, max_length=64)
    notice: Literal["on", "off"]
    phase: Literal["check", "sent", "failed"]
    channel_down: bool = False
    reason: str | None = Field(
        default=None, max_length=64, json_schema_extra=_omit_default,
        description="Optional: the failed send's own short code (for example room_not_bound), never "
                    "free text from the room.")


class GroupMediaPurgeReceipt(Request):
    rows_before: int = Field(ge=0, le=10 ** 9)
    rows_after: int = Field(ge=0, le=10 ** 9)
    files_unlinked: int = Field(ge=0, le=10 ** 9)
    files_shared: int = Field(ge=0, le=10 ** 9)
    bytes_freed: int = Field(ge=0, le=2 ** 53)


class RecordGroupMediaPurge(Project):
    request_key: str = Field(min_length=1, max_length=320)
    channel: _CHANNEL
    group_ref: str = Field(min_length=1, max_length=200)
    epoch: str = Field(min_length=1, max_length=64)
    receipt: GroupMediaPurgeReceipt


class ExpireGroupMedia(Project):
    pass


class PostGroupMedia(Project):
    request_key: str = Field(min_length=1, max_length=320)
    turn: str = Field(min_length=1, max_length=64)
    kind: Literal["image", "voice", "file"] | None = None
    caption: str | None = Field(default=None, max_length=1000)
    check_only: bool = False
    # Step 24.2d (7.8.12c "九"): a document's title and body, exit-checked with check_only only.
    text: str | None = Field(default=None, max_length=262144)


class PostOwnerGroupMedia(Project):
    # Owner 2026-11-29 (design owner-group-send r3): the HOST's record of one owner-confirmed file
    # into a bound group, from an owner turn.
    request_key: str = Field(min_length=1, max_length=320)
    turn: str = Field(min_length=1, max_length=64)
    kind: Literal["image", "voice", "file"]
    group: str = Field(min_length=1, max_length=120)
    ref: str = Field(min_length=1, max_length=64)
    caption: str | None = Field(default=None, max_length=1000)


class PostGroupReply(Project):
    request_key: str = Field(min_length=1, max_length=320)
    question_id: str = Field(min_length=1, max_length=64)
    body: str = Field(min_length=1, max_length=8000)
    also_answers: list[str] | None = Field(default=None, max_length=10)
    # Step 23.1 (7.7.7, review P3): the group turn that ends; the question must be its own.
    turn: str = Field(min_length=1, max_length=64)


class SetStewardTurnAudience(Project):
    turn: str = Field(min_length=1, max_length=64)
    audience: Literal["owner", "group"]
    group: dict[str, Any] | None = None
    sender_refs: list[str] | None = Field(default=None, max_length=10)
    # Step 23.1: the group questions this turn took (stamped with the turn, 7.7.7).
    question_ids: list[str] | None = Field(default=None, max_length=20)


class CreateGroupReminder(Project):
    """Step 23.1 (design-steward 7.9.4): a family member's one-time reminder to the group of the
    recorded group turn (the steward's group_reminder_set; public-read header + `turn`)."""
    request_key: str = Field(min_length=1, max_length=320)
    at: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    turn: str = Field(min_length=1, max_length=64)


class NoteFamilyMemory(Project):
    request_key: str = Field(min_length=1, max_length=320)
    text: str = Field(min_length=1, max_length=1000)
    # The turn the request is made in (the plugin's open turn); it must be the recorded one.
    turn: str = Field(min_length=1, max_length=64)


class ListFamilyMemory(Request):
    turn: str = Field(min_length=1, max_length=64)


class PostGroupNotice(Project):
    """Step 25 C11: the steward's HOST posts a group reminder that fired (text and group from
    the schedule row)."""
    request_key: str = Field(min_length=1, max_length=320)
    schedule_id: str = Field(min_length=1, max_length=64)
    due_at: str = Field(min_length=1, max_length=64)


# Step 25 C4: the family lists (core.state_lists, design-steward 7.9.5). `turn` is the turn a
# group turn's tool request is made in; with the public-read header it is required and must be
# the recorded turn of a bound group's audience (it is ignored without the header).
_LIST = Literal["shopping", "todo"]


# Step 23.1 (7.9.5): `group` (a bound group's name or group_ref) names whose lists in an owner
# turn - required when several groups are bound; a group turn's lists are its own (ignored).
class ListListItems(Request):
    list: _LIST | None = None
    include_done: bool = True
    turn: str | None = Field(default=None, min_length=1, max_length=64)
    group: str | None = Field(default=None, min_length=1, max_length=200)


class AddListItems(Project):
    request_key: str = Field(min_length=1, max_length=320)
    list: _LIST
    items: list[str] = Field(min_length=1, max_length=10)
    turn: str | None = Field(default=None, min_length=1, max_length=64)
    group: str | None = Field(default=None, min_length=1, max_length=200)


class CheckListItems(Project):
    request_key: str = Field(min_length=1, max_length=320)
    item_ids: list[str] = Field(min_length=1, max_length=50)
    done: bool = True
    turn: str | None = Field(default=None, min_length=1, max_length=64)
    group: str | None = Field(default=None, min_length=1, max_length=200)


class RemoveListItems(Project):
    request_key: str = Field(min_length=1, max_length=320)
    item_ids: list[str] = Field(min_length=1, max_length=50)
    group: str | None = Field(default=None, min_length=1, max_length=200)


class ListGroupRecent(Request):
    channel: _CHANNEL
    group_ref: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=6, ge=1, le=20)


# Step 22 (core.state_owner_questions, design-steward 7.6): the steward's HOST pushes the
# directors' open questions to the owner's default channel, and relays an owner channel
# message as the answer to the pushed questions it names (the model passes one message id).
class SyncOwnerQuestions(Project):
    pass


class RelayOwnerAnswer(Project):
    request_key: str = Field(min_length=1, max_length=320)
    source_message_id: str = Field(min_length=1, max_length=200)


READ_REQUESTS = {
    "driver_postcompact_guidance": DriverPostcompactGuidance,
    "list_driver_notebooks": Request,
    "list_driver_messages": ListDriverMessages, "wait_for_driver_inbox": WaitForDriverInbox,
    "list_user_messages": ListUserMessages, "list_user_conversation": ListUserConversation,
    "user_conversation_unread": UserConversationUnread, "list_user_questions": ListUserQuestions,
    "design_catalog": Project, "get_design_revision": DesignRevision,
    "search_design_items": SearchDesignItems, "design_impact": DesignImpact,
    "get_design_baseline": DesignBaseline, "get_design_bindings": Node,
    "export_design_markdown": DesignBaseline, "check_design_markdown": CheckDesignMarkdown,
    "list_projects": Empty, "get_graph": Project, "get_node": Node, "search_nodes": SearchNodes, "facet_lint": Project,
    "frontier": Frontier, "events": Events, "wait_for_state_change": WaitForStateChange,
    "get_driver_note": GetDriverNote, "driver_note_history": DriverNoteHistory,
    "search_driver_note_history": SearchDriverNoteHistory, "get_attempt": Attempt,
    "driver_note_index": DriverNoteIndex, "get_driver_note_entry": DriverNoteEntry,
    "search_driver_note_entries": SearchDriverNoteEntries,
    "check_driver_note_index": NotebookScopeRequest, "get_driver_guide_section": DriverGuideSection,
    "list_attempts": ListAttempts, "evidence": Attempt,
    # The receipt a published acceptance hands out; the id is the only handle a
    # reader has after a later revision clears the node's verified_receipt.
    "get_receipt": Receipt,
    "project_catalog": ProjectCatalog, "project_overview": ProjectOverview,
    "project_summary": ProjectSummary,
    "project_run_summary": Project,
    "bundle_bases": BundleBases,
    "project_attempts": ProjectAttempts, "references": References,
    "run_owners": RunOwner, "attempt_detail": Attempt,
    "list_director_messages": ListDirectorMessages,
    "list_issues": ListIssues, "get_issue": IssueRef,
    "project_visibility": ProjectVisibility,
    "list_claims": ListClaims, "get_claim": ClaimRef,
    "list_subagents": ListSubagents, "list_handoffs": ListHandoffs, "get_handoff": HandoffRef,
    "list_steward_proposals": ListStewardProposals,
    "list_steward_memory_requests": ListStewardMemoryRequests,
    "list_steward_schedules": ListStewardSchedules,
    "list_owner_channels": Empty, "message_sources": MessageSources,
    "owner_channel_sender_bound": OwnerChannelSenderBound,
    "list_owner_channel_login_requests": Empty,
    "due_channel_alerts": Empty,
    "list_owner_groups": Empty, "list_group_recent": ListGroupRecent, "list_family_memory": ListFamilyMemory,
    "list_list_items": ListListItems,
    "list_steward_connections": Empty, "list_steward_connection_tools": StewardConnectionRef,
    "list_pushed_owner_questions": Empty,
}
# ── Read visibility: public or writer-only ─────────────────────────────────
# ONE table, one writer. `READ_REQUESTS` answers "can this mutate?" — no. This
# answers "may an UNSIGNED internet visitor run it?". Publishing is irreversible
# (it gets cached and indexed), so the default is DENY: an action missing from
# `PUBLIC_READS` is private, and that includes a read action added LATER, which
# nobody will remember to classify. The owner's ruling of 2026-09-22 opens the
# graph AND the driver's working notes for a project that has been opened.
# The ruling is recorded at note://aitelier/546f3b521eca. The owner's words,
# verbatim and translated: "public的 project的working note也可以public，
# private project的working note继续private" — the working note of a public
# project may be public too, the working note of a private project stays
# private — also stated in English as "let's open up the working note for
# public projects too". It REPLACES the
# half-sentence in the 2026-09-21 ruling that "keeps the working notes shut";
# that claim is no longer true of this table. The ruling named the WORKING NOTE
# only: the director mailbox and the event/long-poll plumbing stay writer-only
# (below); the driver guide is public text (above). A note read is still ANDed
# with project privacy - the note of a project nobody opened is refused exactly
# like a project that does not exist, because `_refuse_if_project_not_public`
# runs at `execute`.
PUBLIC_READS = frozenset({
    # Projects, graph, node context, frontier.
    "list_projects", "get_graph", "get_node", "search_nodes", "facet_lint",
    "frontier", "project_catalog", "project_overview", "project_summary", "project_run_summary",
    # Attempts and evidence.
    "get_attempt", "list_attempts", "evidence", "project_attempts",
    "attempt_detail", "run_owners", "references",
    # A receipt names one acceptance of the graph above, so it is exactly as
    # public as the attempt/evidence reads it summarises — and no more: the
    # project half below still refuses a project nobody opened, which is what
    # keeps a private project's acceptance unreachable by receipt id.
    "get_receipt",
    # Issues.
    "list_issues", "get_issue",
    # Design records.
    "design_catalog", "get_design_revision", "search_design_items",
    "design_impact", "get_design_baseline", "get_design_bindings",
    "export_design_markdown", "check_design_markdown",
    # The driver guide. Its text is `core/state_driver_guide.py` in a PUBLIC
    # repository, and the MCP prompt and resource already serve it publicly; a
    # read the transport already publishes is not a private record.
    "get_driver_guide_section",
    # The driver's working notebook and its revision/entry history, for a project
    # that has been opened (2026-09-22 ruling). Every one of these takes a
    # `project_id`, so the project half of the verdict decides them here exactly
    # as it does for the graph: an unopened project's notes are refused, and the
    # refusal is byte-identical to a project that does not exist.
    "get_driver_note", "driver_note_history", "search_driver_note_history",
    "get_driver_note_entry", "check_driver_note_index", "driver_note_index",
    "search_driver_note_entries",
})
WRITER_ONLY_READS = frozenset({
    # The director mailbox. The 2026-09-22 ruling named the working notes, not
    # the mailbox, so this stays writer-only.
    "list_director_messages",
    # The event/long-poll plumbing is NOT on the opened list, so it stays shut
    # rather than being assumed harmless.
    "events", "wait_for_state_change",
    # The privacy record itself: who opened a project and when. Private by
    # default like every unclassified read; the writer verdict reads it back.
    "project_visibility",
    # Multi-driver claims: who works on what, in which workspace (P1).
    "list_claims", "get_claim",
    # Driver -> user messages: the user's own dashboard feed. Private like the
    # driver inbox it shares storage with, and readable only through a credential.
    "list_user_messages",
    # The same conversation, both directions: the user's own thread. Private
    # for exactly the same reason as the feed above.
    "list_user_conversation", "user_conversation_unread", "list_user_questions",
    # P3: subagent registry (workspaces) and handoff packages. Both private.
    "list_subagents", "list_handoffs", "get_handoff",
    # The owner's steward (plugin steps 13-14): its proposals and the owner's
    # memory requests. Private tables (core.state_privacy).
    "list_steward_proposals", "list_steward_memory_requests",
    # Step 16: the steward's scheduled reminders. A private table.
    "list_steward_schedules",
    # Step 19: the owner's channel bindings and the messages' sources. Private tables.
    "list_owner_channels", "message_sources",
    # Step 24.2: whether a sender is a channel's current binding (storeMedia's check). A private table.
    "owner_channel_sender_bound",
    # Step 19: the owner's pending requests for a new WeChat login QR. A private table.
    "list_owner_channel_login_requests",
    # Step 25: the channel alerts due now, from the channel status and the alert ledger. Private tables.
    "due_channel_alerts",
    # Step 23: the bound family groups, a group's recent exchanges and the family memory.
    # Private tables.
    "list_owner_groups", "list_group_recent", "list_family_memory",
    # Step 25 C4: the family lists. A private table.
    "list_list_items",
    # Step 24.1a: the steward's connections and their tools. Private tables.
    "list_steward_connections", "list_steward_connection_tools",
    # Step 22: the questions pushed to the owner's channel and still waiting. A private table.
    "list_pushed_owner_questions",
    # Per-project platform Git custody base discovery: private project-scoped
    # custody metadata (commit/tree/parent edges of one project's present
    # commits) for authenticated producers only.
    "bundle_bases",
})


def read_visibility(action: str) -> str:
    """`public` or `private` for a read action. Unknown → private (fail closed)."""
    if action in WRITER_ONLY_READS:
        return "private"
    if action in PUBLIC_READS:
        return "public"
    return "private"


def is_public_read(action: str) -> bool:
    """Whether an unauthenticated caller may execute this read action."""
    return read_visibility(action) == "public"


WRITE_REQUESTS = {
    "send_driver_message": SendDriverMessage,
    "send_user_message": SendUserMessage,
    "withdraw_user_question": WithdrawUserQuestion,
    "send_user_conversation_message": SendUserConversationMessage,
    "mark_user_conversation_read": MarkUserConversationRead,
    "acknowledge_driver_message": DriverDeliveryTransition, "resolve_driver_message": DriverDeliveryTransition,
    "create_design_revision": CreateDesignRevision, "create_design_baseline": CreateDesignBaseline,
    "bind_node_design": BindDesign,
    "create_project": CreateProject, "add_nodes": AddNodes, "revise_node": ReviseNode,
    "open_project": OpenProject, "close_project": CloseProject,
    "archive_project": ArchiveProject, "unarchive_project": UnarchiveProject,
    "split_node": SplitNode, "supersede_node": SupersedeNode, "set_node_facet": SetNodeFacet,
    "set_node_priority": SetNodePriority,
    "start_attempt": StartAttempt, "request_attempt_base": RequestAttemptBase,
    "recover_attempt": RecoverAttempt, "reconcile_attempt": Attempt,
    "disposition_failed_attempt": DispositionFailedAttempt,
    "retire_reservation": RetireReservation, "record_evidence": Evidence,
    "verify_node": Verify, "import_tasks": ImportTasks,
    "bind_source": BindSource, "set_dispatch": DispatchPolicy, "set_node_hold": NodeHold,
    "add_reference": HistoricalReference, "refresh_project": RefreshProject,
    "retire_context_run_protection": RetireContextRunProtection,
    "start_external_attempt": StartExternalAttempt, "report_external_attempt": ExternalObservation,
    "write_driver_note_entry": WriteDriverNoteEntry,
    "supersede_driver_note_entry": SupersedeDriverNoteEntry,
    "delist_driver_note_entry": DelistDriverNoteEntry,
    "send_director_message": SendDirectorMessage,
    "acknowledge_director_message": TransitionDirectorMessage,
    "resolve_director_message": TransitionDirectorMessage,
    "report_issue": ReportIssue, "link_issue": LinkIssue, "resolve_issue": ResolveIssue,
    "start_issue_work": StartIssueWork,
    "claim_node": ClaimNode, "release_claim": ReleaseClaim, "heartbeat": Heartbeat,
    "set_claim_enforcement": SetClaimEnforcement,
    "set_review_independence": SetReviewIndependence,
    "abandon_external_attempt": AbandonExternalAttempt, "take_over_attempt": TakeOverAttempt,
    "take_over_claim": TakeOverClaim,
    "register_subagent": RegisterSubagent,
    "offer_handoff": OfferHandoff, "accept_handoff": AcceptHandoff,
    "decline_handoff": DeclineHandoff, "withdraw_handoff": WithdrawHandoff,
    "create_steward_proposal": CreateStewardProposal,
    "withdraw_steward_proposal": WithdrawStewardProposal,
    "complete_steward_memory_request": CompleteStewardMemoryRequest,
    "take_steward_media_clear": TakeStewardMediaClear,
    "create_steward_schedule": CreateStewardSchedule,
    "update_steward_schedule": UpdateStewardSchedule,
    "delete_steward_schedule": DeleteStewardSchedule,
    "fire_steward_schedule": FireStewardSchedule,
    "relay_owner_message": RelayOwnerMessage, "bind_owner_channel": BindOwnerChannel,
    "record_channel_delivery": RecordChannelDelivery, "report_channel_status": ReportChannelStatus,
    "complete_owner_channel_login_request": CompleteOwnerChannelLoginRequest,
    "claim_channel_alert": ClaimChannelAlert, "record_channel_alert": RecordChannelAlert,
    "bind_owner_group": BindOwnerGroup, "relay_group_message": RelayGroupMessage,
    "post_group_reply": PostGroupReply, "set_steward_turn_audience": SetStewardTurnAudience,
    "post_group_media": PostGroupMedia, "post_owner_group_media": PostOwnerGroupMedia,
    "create_group_reminder": CreateGroupReminder,
    "group_media_notice": GroupMediaNotice, "record_group_media_purge": RecordGroupMediaPurge,
    "expire_group_media": ExpireGroupMedia,
    "note_family_memory": NoteFamilyMemory,
    "post_group_notice": PostGroupNotice,
    "add_list_items": AddListItems, "check_list_items": CheckListItems, "remove_list_items": RemoveListItems,
    "steward_connection_upsert": StewardConnectionUpsert, "steward_connection_delete": StewardConnectionRef,
    "steward_connection_tools_set": StewardConnectionToolsSet,
    "steward_connection_secret_set": StewardConnectionSecretSet,
    "steward_connection_probe": StewardConnectionRef, "steward_connection_refresh": StewardConnectionRef,
    "steward_tools_resync_due": StewardToolsResyncDue,
    "steward_capability_set": StewardCapabilitySet, "steward_capabilities_clear": StewardCapabilitiesClear,
    "steward_media_clear": StewardMediaClear,
    "sync_owner_questions": SyncOwnerQuestions, "relay_owner_answer": RelayOwnerAnswer,
    "create_steward_confirmation": CreateStewardConfirmation, "get_steward_confirmation": GetStewardConfirmation,
    "cancel_steward_confirmation": CancelStewardConfirmation,
    "ack_conversation_upload": AckConversationUpload,
}
REQUESTS = READ_REQUESTS | WRITE_REQUESTS
# Actions that no longer exist but are refused LOUDLY, with the error naming what
# to call instead, rather than answered "unknown action". Not in REQUESTS, so no
# schema, enum or handler advertises them.
RETIRED_ACTIONS = {"update_driver_note": FREE_TEXT_CLOSED}


def _operation_schema(name, model):
    item = {"mutates":name in WRITE_REQUESTS,"arguments":model.model_json_schema()}
    if issubclass(model, NotebookScopeRequest):
        from copy import deepcopy
        item["arguments"]["required"] = sorted(set(item["arguments"].get("required",[])) | {"project_id"})
        item["arguments"]["properties"]["project_id"] = {"type":"string","minLength":1,"maxLength":128}
        # The project variant is not the project SCOPE: `execute` pops driver_id
        # and a truthy one routes the write to that driver's PRIVATE notebook,
        # and the request model accepts the string (`NotebookScopeRequest.driver_id`
        # is `str | None`). Pinning the property to `null` advertised less than
        # the input reaches, in the one direction that costs a caller its target:
        # a client validating against this schema can only drop the key, and its
        # write then lands in the PUBLIC project notebook, silently, instead of
        # the one it meant. So publish the model's own union. Two scopes at once
        # stay refused - by the model's one-scope validator, which is where that
        # rule lives, not by an advertisement that also hides the valid single
        # private scope from the same variant.
        item["arguments"]["properties"]["driver_id"] = {
            "anyOf":[{"type":"string","minLength":1,"maxLength":64},{"type":"null"}],
            "default":None}
        private = deepcopy(item["arguments"])
        private["required"] = [k for k in private["required"] if k!="project_id"]
        private["required"] = sorted(set(private.get("required",[])) | {"driver_id"})
        private["properties"]["project_id"] = {"type":"null","default":None}
        private["properties"]["driver_id"] = {"type":"string","minLength":1,"maxLength":64}
        if "force" in private["properties"]:
            private["properties"]["force"] = {"type":"string","enum":["informational","in_force"],"default":"informational"}
        item["driver_arguments"] = private
        item["scope_selection"] = "Use driver_arguments for driver_id; arguments preserves the project notebook contract."
    return item


def describe() -> dict:
    return {"architecture": "State DAG owns facts; a separately authorized execution transport owns execution. Completion is only a candidate.",
            "trust": "Evidence is an authorized verifier attestation, not an automatic guarantee of truth.",
            "operations": {name: _operation_schema(name, model) for name, model in REQUESTS.items()}}


# The reads whose ANSWER can name an unopened project even though no single
# project_id was supplied: the project list and the project catalog. An anonymous
# caller gets these filtered down to opened projects only — the listing must not
# name what the doors themselves refuse.
_CATALOG_READS = frozenset({"list_projects", "project_catalog"})


def _anonymous(service) -> bool:
    """True unless the caller EXPLICITLY declared itself trusted to read private
    records. An unauthenticated HTTP visitor is anonymous, and so is any object
    that never declared a level at all: silence must not be trusted, or a leaf
    rebuilt from an untrusted store would become readable by staying silent.
    Trust only comes from an explicit ``project_read_trusted=True`` at a real
    construction point (the internal driver, MCP, a test fixture)."""
    return getattr(service, "project_read_trusted", False) is not True


def _refuse_if_project_not_public(service, action, args) -> None:
    """Raise `ProjectPrivate` for an anonymous read that touches a project nobody
    opened. A project that does not exist is refused identically, so a refusal is
    never an existence oracle. The single-project half is the SAME helper the
    notebook readers call at the read (`state_privacy.refuse_unopened_project`)."""
    from core import state_privacy
    store = service.store
    if "project_id" in args:
        state_privacy.refuse_unopened_project(store, args["project_id"])
        return
    if "attempt_id" in args:
        pid = store.project_for_attempt(args["attempt_id"])
        if pid is None or not store.is_project_public(pid):
            raise ProjectPrivate()
        return
    if "run_id" in args:
        pids = store.projects_for_run(args["run_id"])
        if not pids or not all(store.is_project_public(p) for p in pids):
            raise ProjectPrivate()
        return


# A source binding's repo_path and common_dir name a directory on THIS host. The
# anonymous catalog keeps the source block's shape but blanks those two values:
# the repository tree they name is refused to an anonymous caller, so the path
# string must not be more visible than the tree it points at.
_HOST_PATH_KEYS = frozenset({"repo_path", "common_dir"})


def _without_host_paths(project):
    source = project.get("source")
    if not isinstance(source, dict):
        return project
    return {**project, "source": {k: (None if k in _HOST_PATH_KEYS else v) for k, v in source.items()}}


# An attempt's pinned launch descriptor (`context.host_contract`) names the host
# repository it launches from in `source_repo`: an absolute path on THIS host. The
# attempt-bearing reads embed attempts at unknown depth (`get_node` and
# `list_attempts` nest them), so the anonymous answer is walked, not hand-picked.
_ATTEMPT_READS = frozenset({"get_attempt", "attempt_detail", "list_attempts", "get_node"})

# The reads whose answer can carry an evidence row (`state_evidence` or the
# external observation it was recorded from), and so a `report_ref`:
# - `evidence` returns the attempt's `state_evidence` rows;
# - `attempt_detail` returns its `evidence` rows and its `external_observations`;
# - `get_node` / `node_context` embed the node's acceptance rows, whose
#   `provenance_json` names the external report; the walk covers both.
# `get_receipt` returns RECEIPT_EVIDENCE columns only (no report_ref), and the
# other attempt reads return attempt rows without evidence, so neither is listed.
_REPORT_REF_READS = frozenset({"evidence", "attempt_detail", "get_node"})


def _without_host_contract_paths(value):
    """Copy of a JSON-like answer where every `host_contract.source_repo` is None
    and every attempt digest is None; every other key and value is kept as it is.

    The digest is a `context_hash` = sha256 of the attempt's PRE-redaction context.
    An anonymous caller holds every other byte of that context, so a published
    digest lets them confirm a guessed `source_repo` by hashing the guess. It is
    therefore withheld wherever an attempt or observation is embedded, and the
    receipt `provenance_json` string (which carries the same digest for an
    external acceptance) is rewritten the same way."""
    if isinstance(value, dict):
        out = {k: _without_host_contract_paths(v) for k, v in value.items()}
        contract = out.get("host_contract")
        if isinstance(contract, dict):
            out["host_contract"] = {**contract, "source_repo": None}
        if "context_hash" in out:
            out["context_hash"] = None
        if isinstance(out.get("provenance_json"), str):
            out["provenance_json"] = _without_provenance_digest(out["provenance_json"])
        return out
    if isinstance(value, list):
        return [_without_host_contract_paths(v) for v in value]
    return value


def _without_provenance_digest(text: str) -> str:
    """The `provenance_json` text with its `context_hash` nulled. A string that is
    not a JSON object, or carries no `context_hash`, comes back byte-identical:
    nothing is dropped and nothing raises."""
    try:
        provenance = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(provenance, dict) or "context_hash" not in provenance:
        return text
    provenance["context_hash"] = None
    return json.dumps(provenance, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# An evidence row's `report_ref` is the host path of the retained report.
# `retain_report` stores the caller's recorded reference and the row keeps it, and
# the report store lives under the host's AItelier home, so an anonymous answer
# must not carry that absolute prefix. An anonymous caller can still tell rows
# apart from the tail (`<sha[:2]>/<sha>`), which is the report's own identity in
# the store. A trusted caller keeps the recorded value byte for byte, and
# `report_sha256` is never changed: it carries no path.
_REPORT_STORE_DIR = "state-report-evidence"


def _relative_report_ref(ref):
    """The report reference an anonymous caller may see: the components after the
    report store directory (`<sha[:2]>/<sha>`) when the absolute path runs through
    it, otherwise the basename. Never a host-absolute prefix, and never empty: a
    reference with no usable tail keeps the store directory name as its handle."""
    parts = [p for p in ref.replace("\\", "/").split("/") if p]
    if _REPORT_STORE_DIR in parts:
        index = len(parts) - 1 - parts[::-1].index(_REPORT_STORE_DIR)
        tail = parts[index + 1:]
        return "/".join(tail) if tail else _REPORT_STORE_DIR
    return parts[-1] if parts else _REPORT_STORE_DIR


def _local_file_path(ref):
    """The host path a `file://` reference names, or None when it is not one.

    `report_external_attempt` accepts a `file://` URL whose host is empty or
    `localhost` (any case of the scheme) as a report reference, and a non-terminal
    observation keeps it verbatim. Its path is a host path, so the anonymous
    projection treats it as one: the scheme and host are stripped and the path is
    returned percent-decoded, so the store-relative rewrite sees the real parts."""
    from urllib.parse import unquote, urlparse
    parsed = urlparse(ref)
    if parsed.scheme.lower() != "file" or parsed.netloc.lower() not in {"", "localhost"}:
        return None
    return unquote(parsed.path)


def _is_host_path(ref) -> bool:
    return isinstance(ref, str) and (ref.startswith("/") or ref.startswith("\\")
                                     or ":" in ref[:3] or _local_file_path(ref) is not None)


def _host_report_relative(ref: str) -> str:
    """The anonymous form of one host report reference: a `file://` URL is reduced
    to its path first, then the same store-relative rewrite applies to both."""
    path = _local_file_path(ref)
    return _relative_report_ref(path if path is not None else ref)


def _provenance_without_host_report_refs(text):
    """An acceptance's `provenance_json` (a canonical JSON string) carries the
    external report reference of its terminal observation. Rewrite only that
    field; any other JSON content is kept, re-serialised canonically."""
    try:
        provenance = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(provenance, dict) or not _is_host_path(provenance.get("report_ref")):
        return text
    provenance["report_ref"] = _host_report_relative(provenance["report_ref"])
    return json.dumps(provenance, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _without_host_report_refs(value):
    """Copy of a JSON-like answer where every `report_ref` that is an ABSOLUTE host
    path is replaced by its relative reference, and every acceptance's
    `provenance_json` has the same field rewritten. Every other key and value is
    kept, the key stays present, and a relative reference is left as it is."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == "report_ref" and _is_host_path(v):
                out[k] = _host_report_relative(v)
            elif k == "provenance_json" and isinstance(v, str):
                out[k] = _provenance_without_host_report_refs(v)
            else:
                out[k] = _without_host_report_refs(v)
        return out
    if isinstance(value, list):
        return [_without_host_report_refs(v) for v in value]
    return value


def _filter_catalog(service, action, result):
    """Drop every project an anonymous caller has not been allowed to see from a
    cross-project read, so the aggregate carries no id, title or count for it,
    and blank the host paths of the projects it does keep."""
    public = service.store.public_project_ids()
    if action == "list_projects" and isinstance(result, list):
        return [p for p in result if p.get("project_id") in public]
    if action == "project_catalog" and isinstance(result, dict) \
            and isinstance(result.get("projects"), list):
        kept = [_without_host_paths(p) for p in result["projects"] if p.get("project_id") in public]
        out = {**result, "projects": kept}
        # The SQL page already carries the right cursor (the last id of the page
        # iff more rows follow, else None). Rewrite it ONLY when this filter
        # actually dropped a row from a page that has a cursor, so the cursor can
        # never be an id this caller may not see; a page the filter left whole
        # keeps the SQL page's own next_after (None on the last page).
        if len(kept) != len(result["projects"]) and result.get("next_after") is not None:
            out["next_after"] = kept[-1].get("project_id") if kept else None
        return out
    return result


def _conversation_uploads(service):
    from core.state_conversation_uploads import ConversationUploads
    return ConversationUploads(service.store, getattr(service, "driver_id", None))


def _handlers(service) -> dict:
    """The ONE authoritative action -> implementation table. `execute` uses it
    to dispatch; the write-opening mutation gate (tests/unit/
    test_write_opening_coverage.py) uses it to DERIVE, for every write action in
    WRITE_REQUESTS, the exact callable a "this action opens the project"
    mutation must infect. A new action lands in WRITE_REQUESTS and its handler
    here, and the gate covers it automatically — no second handwritten list."""
    return {
        "driver_postcompact_guidance": service.driver_postcompact_guidance,
        "list_driver_notebooks": service.list_driver_notebooks,
        "send_driver_message": service.driver_inbox.send_driver_message,
        "send_user_message": service.driver_inbox.send_user_message,
        "withdraw_user_question": service.driver_inbox.withdraw_user_question,
        # The inbox writes it; an owner's exact approval phrase in the steward's
        # conversation then decides a proposal (core.state_channels).
        "send_user_conversation_message": service.channels.send_owner_message,
        # Step 24.2b: a delivery target's host acknowledges one dashboard upload; the store is
        # derived from this service's authenticated driver (core.state_conversation_uploads).
        "ack_conversation_upload": _conversation_uploads(service).ack_conversation_upload,
        "mark_user_conversation_read": service.driver_inbox.mark_user_conversation_read,
        "list_driver_messages": service.driver_inbox.list_driver_messages,
        "list_user_messages": service.driver_inbox.list_user_messages,
        "list_user_conversation": service.driver_inbox.list_user_conversation,
        "user_conversation_unread": service.driver_inbox.user_conversation_unread,
        "list_user_questions": service.driver_inbox.list_user_questions,
        "wait_for_driver_inbox": service.driver_inbox.wait_for_driver_inbox,
        "acknowledge_driver_message": service.driver_inbox.acknowledge_driver_message,
        "resolve_driver_message": service.driver_inbox.resolve_driver_message,
        "design_catalog": service.design.catalog, "get_design_revision": service.design.get_revision,
        "search_design_items": service.design.search, "design_impact": service.design.impact,
        "get_design_baseline": service.design.get_baseline, "get_design_bindings": service.design.node_bindings,
        "export_design_markdown": service.design.export_markdown, "check_design_markdown": service.design.check_markdown,
        "create_design_revision": service.design.create_revision, "create_design_baseline": service.design.create_baseline,
        "bind_node_design": service.design.bind_node,
        "list_projects": service.list_projects, "get_graph": service.store.get_graph,
        "get_node": service.node_context, "search_nodes": service.store.search_nodes, "frontier": service.store.frontier, "facet_lint": service.store.facet_lint,
        "wait_for_state_change": service.wait_for_state_change, "events": service.store.events,
        "get_driver_note": service.driver_notes.get, "driver_note_history": service.driver_notes.history,
        "search_driver_note_history": service.driver_notes.search,
        "driver_note_index": service.driver_notes.entry_index,
        "search_driver_note_entries": service.driver_notes.search_entries,
        "get_driver_note_entry": service.driver_notes.get_entry,
        "check_driver_note_index": service.driver_notes.check_index,
        "get_driver_guide_section": _driver_guide_section,
        "get_attempt": service.get_attempt,
        "get_receipt": service.get_receipt,
        "list_attempts": service.attempts.list, "evidence": service.attempts.evidence,
        "create_project": service.create_project, "add_nodes": service.store.add_nodes,
        "open_project": service.open_project, "close_project": service.close_project,
        "archive_project": service.portfolio.archive_project,
        "unarchive_project": service.portfolio.unarchive_project,
        "project_visibility": service.project_visibility,
        "revise_node": service.revise_node, "split_node": service.split_node,
        "supersede_node": service.supersede_node, "set_node_facet": service.set_node_facet,
        "set_node_priority": service.set_node_priority,
        "start_attempt": service.start_attempt,
        "request_attempt_base": service.request_attempt_base,
        "recover_attempt": service.recover_attempt, "reconcile_attempt": service.reconcile_attempt,
        "disposition_failed_attempt": service.disposition_failed_attempt,
        "retire_reservation": service.attempts.retire_reservation,
        "record_evidence": service.record_evidence, "verify_node": service.verify_node,
        "import_tasks": service.import_tasks,
        "project_catalog": service.portfolio.projects, "project_overview": service.portfolio.overview,
        "project_summary": service.portfolio.summary,
        "project_run_summary": service.project_run_summary,
        "bundle_bases": service.bundle_bases,
        "project_attempts": service.portfolio.project_attempts, "references": service.portfolio.references,
        "run_owners": service.portfolio.run_owners, "attempt_detail": service.portfolio.attempt_detail,
        "bind_source": service.bind_source, "set_dispatch": service.portfolio.set_dispatch,
        "set_node_hold": service.set_node_hold, "add_reference": service.add_reference,
        "retire_context_run_protection": service.retire_context_run_protection,
        "refresh_project": service.refresh_project,
        "start_external_attempt": service.start_external_attempt, "report_external_attempt": service.report_external_attempt,
        "write_driver_note_entry": service.driver_notes.write_entry,
        "supersede_driver_note_entry": service.driver_notes.supersede_entry,
        "delist_driver_note_entry": service.driver_notes.delist_entry,
        "send_director_message": service.director_messages.send_director_message,
        "list_director_messages": service.director_messages.list_director_messages,
        "acknowledge_director_message": service.director_messages.acknowledge_director_message,
        "resolve_director_message": service.director_messages.resolve_director_message,
        "report_issue": service.issues.report, "list_issues": service.issues.list,
        "get_issue": service.issues.get, "link_issue": service.issues.link,
        "resolve_issue": service.issues.resolve, "start_issue_work": service.issues.start_work,
        "claim_node": service.claims.claim_node, "release_claim": service.claims.release_claim,
        "heartbeat": service.claims.heartbeat, "list_claims": service.claims.list_claims,
        "get_claim": service.claims.get_claim,
        "set_claim_enforcement": service.portfolio.set_claim_enforcement,
        "set_review_independence": service.portfolio.set_review_independence,
        "abandon_external_attempt": service.recovery.abandon_external_attempt,
        "take_over_attempt": service.recovery.take_over_attempt,
        "take_over_claim": service.takeover.take_over_claim,
        "register_subagent": service.subagents.register_subagent,
        "list_subagents": service.subagents.list_subagents,
        "offer_handoff": service.handoffs.offer_handoff, "accept_handoff": service.handoffs.accept_handoff,
        "decline_handoff": service.handoffs.decline_handoff, "withdraw_handoff": service.handoffs.withdraw_handoff,
        "list_handoffs": service.handoffs.list_handoffs, "get_handoff": service.handoffs.get_handoff,
        "create_steward_proposal": service.steward.create_proposal,
        "withdraw_steward_proposal": service.steward.withdraw_proposal,
        "list_steward_proposals": service.steward.list_proposals,
        "list_steward_memory_requests": service.steward.list_memory_requests,
        "complete_steward_memory_request": service.steward.complete_memory_request,
        "take_steward_media_clear": service.steward.take_media_clear,
        "list_steward_schedules": service.steward.list_schedules,
        "create_steward_schedule": service.steward.create_schedule,
        "update_steward_schedule": service.steward.update_schedule,
        "delete_steward_schedule": service.steward.delete_schedule,
        "fire_steward_schedule": service.steward.fire_schedule,
        "relay_owner_message": service.channels.relay_owner_message,
        "bind_owner_channel": service.channels.bind_owner_channel,
        "record_channel_delivery": service.channels.record_channel_delivery,
        "report_channel_status": service.channels.report_channel_status,
        "list_owner_channels": service.channels.list_owner_channels,
        "message_sources": service.channels.message_sources,
        "owner_channel_sender_bound": service.channels.owner_channel_sender_bound,
        "list_owner_channel_login_requests": service.channels.list_login_requests,
        "due_channel_alerts": service.channels.due_channel_alerts,
        "complete_owner_channel_login_request": service.channels.complete_login_request,
        "claim_channel_alert": service.channels.claim_channel_alert,
        "record_channel_alert": service.channels.record_channel_alert,
        "bind_owner_group": service.groups.bind_owner_group,
        "relay_group_message": service.groups.relay_group_message,
        "post_group_reply": service.groups.post_group_reply,
        "post_group_media": service.groups.post_group_media,
        "post_owner_group_media": service.groups.post_owner_group_media,
        "group_media_notice": service.groups.group_media_notice,
        "record_group_media_purge": service.groups.record_group_media_purge,
        "expire_group_media": service.groups.expire_group_media,
        "create_group_reminder": service.groups.create_group_reminder,
        "set_steward_turn_audience": service.groups.set_steward_turn_audience,
        "note_family_memory": service.groups.note_family_memory,
        "list_owner_groups": service.groups.list_owner_groups,
        "list_group_recent": service.groups.list_group_recent,
        "list_family_memory": service.groups.list_family_memory,
        "post_group_notice": service.groups.post_group_notice,
        "list_list_items": service.lists.list_items,
        "add_list_items": service.lists.add_items,
        "check_list_items": service.lists.check_items,
        "remove_list_items": service.lists.remove_items,
        "list_steward_connections": service.steward_connections.list_connections,
        "list_steward_connection_tools": service.steward_connections.list_connection_tools,
        "steward_connection_upsert": service.steward_connections.upsert,
        "steward_connection_delete": service.steward_connections.delete,
        "steward_connection_tools_set": service.steward_connections.tools_set,
        "steward_connection_secret_set": service.steward_connections.secret_set,
        "steward_connection_probe": service.steward_connections.probe,
        "steward_connection_refresh": service.steward_connections.refresh,
        "steward_tools_resync_due": service.steward_connections.tools_resync_due,
        "steward_capability_set": service.steward_capabilities.set,
        "steward_capabilities_clear": service.steward_capabilities.clear,
        "steward_media_clear": service.steward.request_media_clear,
        "sync_owner_questions": service.owner_questions.sync,
        "relay_owner_answer": service.owner_questions.relay_answer,
        "list_pushed_owner_questions": service.owner_questions.list_pushed,
        "create_steward_confirmation": service.steward_confirmations.create,
        "get_steward_confirmation": service.steward_confirmations.get,
        "cancel_steward_confirmation": service.steward_confirmations.cancel,
    }


def _director_schema(service):
    from core.director_messaging_protocol import SCHEMA_ID, V3_SCHEMA_ID
    return getattr(getattr(service, "director_messages", None), "reply_schema", SCHEMA_ID)


# Actions whose project_id is never filled in: project lifecycle and
# project-level administration must name the project they act on.
_NO_PROJECT_DEFAULT = frozenset({
    "create_project", "open_project", "close_project", "refresh_project",
    "archive_project", "unarchive_project",
    "retire_context_run_protection", "set_dispatch", "bind_source", "import_tasks"})


def _sole_project(service, driver_id):
    try:
        with service.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT m.project_id FROM project_drivers m JOIN drivers d ON d.driver_id = m.driver_id "
                "WHERE m.driver_id=? AND m.status='member' AND d.status='active'", (driver_id,)).fetchall()
    except sqlite3.Error:
        return None
    return rows[0][0] if len(rows) == 1 else None


def _driver_defaults(service, action, arguments):
    """Fill the arguments a registered driver's credential already answers.

    director_identity defaults to the driver id. A REQUIRED project_id defaults
    to the driver's project when it is an active member of exactly one. An
    optional project_id is left alone, because omitting it has its own meaning
    there. A notebook READ with no scope named (no project_id, no driver_id)
    also defaults to that project, so reads keep their convenience. A notebook
    WRITE is never defaulted: it must name its notebook, because a default would
    publish text the caller may have meant for its private notebook (the
    measured defect: a write whose driver_id was lost was completed as a public
    project-notebook write). Explicit values are kept and checked as before;
    this grants nothing.
    """
    driver_id = getattr(service, "driver_id", None)
    if not driver_id or _anonymous(service):
        return arguments
    model = REQUESTS[action]
    fields = model.model_fields
    out = dict(arguments)
    if "director_identity" in fields and out.get("director_identity") is None:
        out["director_identity"] = driver_id
    field = fields.get("project_id")
    notebook = issubclass(model, NotebookScopeRequest)
    if notebook and action in WRITE_REQUESTS:
        wanted = False  # a notebook write names its notebook; it is never defaulted
    else:
        wanted = field is not None and action not in _NO_PROJECT_DEFAULT and (
            field.is_required() or (notebook and not out.get("driver_id")))
    if wanted and out.get("project_id") is None:
        sole = _sole_project(service, driver_id)
        if sole is not None:
            out["project_id"] = sole
    return out


# The steward's write whitelist (plugin step 12; design "管家只读"). Everything
# else a steward-role driver writes is refused. create_steward_proposal and
# withdraw_steward_proposal are step 13's; complete_steward_memory_request is
# step 14's, called by the steward's runtime code, never by its model.
# acknowledge_director_message is the one project-inbox delivery write: a wake
# re-injects every unread delivery of its own inbox, so the steward's acknowledgement
# is what stops the same letters coming back. It is NOT a grant to the project mailbox
# at large: _STEWARD_OWN_INBOX_WRITES bounds it to the project the steward is bound to.
# acknowledge_driver_message is the same acknowledgement for a letter delivered to the
# steward's PRIVATE driver inbox (owner 2026-11-17: the steward settles both inboxes),
# acknowledgement only - never resolve (_STEWARD_PRIVATE_INBOX_WRITES).
# The four *_steward_schedule actions are step 16's: they write only the steward's
# own schedule table (the service checks the steward and its project again).
# The three channel actions are step 19's, called by the steward's HOST code with what
# a chat channel received, never by its model: relay_owner_message writes an owner
# message only from the channel's bound account (and an exact approval phrase in it is
# decided by code, core.state_channels), bind_owner_channel binds only with a code the
# owner issued on the dashboard, record_channel_delivery only notes where the steward's
# own message went. None of them approves or declines on the steward's say.
# report_channel_status (also the host's) only replaces a channel's status row
# (connected, a detail line, the WeChat login QR as a checked SVG) for the dashboard.
# complete_owner_channel_login_request (also the host's, run in code) only records what
# the WeChat bridge answered to the owner's request for a new login QR: {requested} or
# {refused, retry_after_s?}, never the QR.
# claim_channel_alert and record_channel_alert (design-steward 7.9.2) are called only by
# the host's code after its status poll and its read of due_channel_alerts, never by the
# model (no steward tool maps onto them): the backend judges again whether a channel alert
# is due and through which bound, connected channel; the host sends its fixed text and
# records how that went.
# Step 23 (design-steward 7.7): bind_owner_group, relay_group_message, post_group_reply and
# set_steward_turn_audience are the steward's HOST's, called in code (the model has no tool
# for them): a group code posted by the bound account, a group @-message the bridge passed,
# the reply a group turn ended with (exit-checked, to the question's own group) and whose turn
# this is. note_family_memory is the model's family memory tool, accepted only from a group
# turn: the public-read header plus a recorded group audience of the turn the request names
# (core.state_groups).
# Step 24.1a (design-steward 7.8.5): steward_tools_resync_due is called by the steward's
# HOST code, never its model - a fallback-restart marker when the host's registry still
# lacks effective tools a minute later. The gateway judges a private connection's call by
# the turn audience step 23's set_steward_turn_audience recorded. steward_connection_refresh
# re-reads one REGISTERED connection's tool list (discovery fields only: never allowed,
# outward, visibility or enabled); the steward cannot change its connections otherwise.
# The two step 22 actions (design-steward 7.6) are called by the steward's HOST code, never
# by its model directly: sync_owner_questions writes the push of the directors' open
# questions as the steward's own message and its ledger rows, and relay_owner_answer writes
# an owner channel message, byte for byte, as the owner's answer to the pushed questions it
# names. relay_owner_answer is triggered by the model through the host's relay_answer tool,
# which passes ONE message id: the codes are read by code, the words copied by code, and the
# sender's binding checked again by the command.
# Step 24.1b (design-steward 7.8.9): create_steward_confirmation and get_steward_confirmation
# are the HOST's too: the first stores the exact call and writes, by code, the text the
# requester reads (the requester derived from the owner message it names); the second
# hands run_confirmed the STORED name and arguments; cancel_steward_confirmation voids a
# PENDING record whose text did not reach the requester. None confirms anything: only the
# requester's own exact reply does (core.state_channels), and the gateway consumes it.
# Step 24.4 (design-steward 7.8.24): steward_capability_set and steward_capabilities_clear are
# deliberately absent - the basic-capabilities table is the owner's; the steward only proposes
# a capability_route (create_steward_proposal), which the owner approves.
# steward_media_clear (the dashboard's 清空媒体, design-steward 7.8.12) is deliberately absent too:
# the steward's host only runs the owner's request - take_steward_media_clear, in code, the
# moment it starts the clear (within two minutes of the click, once) - and writes the result
# back (complete_steward_memory_request).
STEWARD_WRITE_ACTIONS = frozenset({
    "send_user_message", "withdraw_user_question", "send_director_message",
    "write_driver_note_entry", "supersede_driver_note_entry", "delist_driver_note_entry",
    "create_steward_proposal", "withdraw_steward_proposal", "complete_steward_memory_request",
    "take_steward_media_clear",
    "acknowledge_director_message",
    # Owner 2026-11-17 ("state dag的inbox和导演的私人inbox都要能回复"): the steward may answer a
    # letter in its private inbox - only as a reply, to that letter's sender (below).
    "send_driver_message",
    # Owner 2026-11-17: and it MARKs a private letter read, so a settled delivery is
    # not re-injected on every wake. Acknowledgement only; resolve stays closed.
    "acknowledge_driver_message",
    "create_steward_schedule", "update_steward_schedule", "delete_steward_schedule", "fire_steward_schedule",
    "relay_owner_message", "bind_owner_channel", "record_channel_delivery", "report_channel_status",
    "complete_owner_channel_login_request", "claim_channel_alert", "record_channel_alert",
    "bind_owner_group", "relay_group_message", "post_group_reply", "set_steward_turn_audience",
    "note_family_memory",
    "steward_tools_resync_due", "steward_connection_refresh",
    "create_steward_confirmation", "get_steward_confirmation", "cancel_steward_confirmation",
    # Step 25 (design-steward 7.9.4, 7.9.5): post_group_notice is the HOST's, called in code
    # with the schedule row that fired (the model has no tool for it); the three list writes are
    # the family list tools (add and check from a group turn too, remove in an owner turn only).
    "post_group_notice", "add_list_items", "check_list_items", "remove_list_items",
    # Step 23.1 (design-steward 7.9.4): the family's one-time reminder to their own group, the
    # steward's group_reminder_set - accepted only from a group turn (public-read header and the
    # recorded turn of a bound group's audience), its group and maker taken from that record.
    "create_group_reminder",
    # Step 22 (design-steward 7.6): the HOST's push of the open questions and its relay of an
    # owner channel answer (the model passes one message id through relay_answer).
    "sync_owner_questions", "relay_owner_answer",
    # Step 24.2 (design-steward 7.8.12): the HOST's record of one send_media file into the group of
    # the turn it recorded (budgeted with the confirmations, caption exit-checked); the file
    # itself goes out through the channel, never through State.
    "post_group_media",
    # Owner 2026-11-29 (design owner-group-send r3): the HOST's record of one owner-confirmed file
    # into a bound group from an owner turn (confirmation consumed, caption exit-checked).
    "post_owner_group_media",
    # Step 24.2b (design-steward 7.8.12a "宿主入库"): the HOST's ack of one dashboard upload it
    # fetched with its token and stored (or refused); the store is derived from the token.
    "ack_conversation_upload",
    # design/steward-group-media.md (owner 2026-11-23): the HOST's media-switch commands, called in
    # code (no steward tool maps onto them): a notice's check/sent/failed, a purge's receipt and
    # the hourly expiry of kept media rows.
    "group_media_notice", "record_group_media_purge", "expire_group_media"})
# Step 23: the writes a public-view service (a group turn's tool request, carrying
# X-AItelier-Read-As) may make; every other write is public_view_read_only. Each handler
# judges the recorded turn audience (core.state_groups.StateGroups.group_turn). Step 25 C4 adds
# the family lists' add and check (owner 2026-11-21: lists are edited in the group).
# Step 23.1 adds a family member's reminder to their own group (create_group_reminder, 7.9.4).
PUBLIC_VIEW_WRITES = frozenset({"note_family_memory", "add_list_items", "check_list_items", "create_group_reminder"})
# ... and the actions it is made trusted for (api.state_graph_routers.get_service): the family
# memory pair and the lists' read and two writes, each refused without a group audience of the
# turn the request names.
FAMILY_MEMORY_ACTIONS = frozenset({"note_family_memory", "list_family_memory"})
GROUP_TURN_ACTIONS = FAMILY_MEMORY_ACTIONS | {"list_list_items", "add_list_items", "check_list_items",
                                              "create_group_reminder"}
_STEWARD_NOTEBOOK_WRITES = frozenset({
    "write_driver_note_entry", "supersede_driver_note_entry", "delist_driver_note_entry"})
# Settling a delivery in the PROJECT inbox. A delivery's target is
# its project (state_director_deliveries.target_project_id, which the transition
# itself checks against the named project), so requiring the named project to be
# the steward's bound project keeps every other inbox out of reach. resolve is
# deliberately absent: an acknowledgement already withholds the body from later
# wakes, and dismissing standing guidance stays the project's decision.
_STEWARD_OWN_INBOX_WRITES = frozenset({"acknowledge_director_message"})
# Settling a delivery in the PRIVATE driver inbox. Its recipient is the delivery's
# target_driver_id, not a project, and that restriction already lives in the command:
# core.driver_inbox.transition authorizes the WRITE against row["target_driver_id"], so
# a delivery addressed to another driver is `not_inbox_recipient` there. Nothing about
# the recipient is duplicated here; what this set adds is the field the command would
# otherwise honour - break_glass_reason is the one argument that widens that check to an
# owner/admin caller, and the steward never escalates into another driver's delivery.
# resolve is deliberately absent for the same reason as above: dismissing standing
# guidance is not the steward's call, and no consumer needs it.
_STEWARD_PRIVATE_INBOX_WRITES = frozenset({"acknowledge_driver_message"})


def _refuse_steward_write(service, action, arguments) -> None:
    """The server-side steward restriction on a WRITE by a registered driver.

    Fails closed: capabilities that cannot be read or parsed refuse the write
    (`driver_capabilities_unreadable`); a driver bound to a reserved project
    (core.dsh_driver.RESERVED_ROLES) whose capabilities do not carry that role
    is refused (`steward_role_missing`), so a registration that lost its role
    never makes the steward an ordinary writer. A steward may write only the
    whitelist above, its notebook writes only into its OWN notebooks (its private
    one, or its bound project's), its project-inbox delivery write only into its OWN
    project's inbox, and its private-inbox acknowledgement only without break-glass
    (the recipient restriction is the command's own, see _STEWARD_PRIVATE_INBOX_WRITES).
    Any other driver is unchanged.
    """
    driver_id = getattr(service, "driver_id", None)
    if not driver_id:
        return
    from core.dsh_driver import RESERVED_ROLES
    try:
        with service.db.get_connection() as conn:
            # A database with no driver registry (or no DSH runtime) has no
            # capabilities (or binding) to read: nothing there can be a steward.
            # Every deployment that authenticates a driver id has the registry.
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('drivers','dsh_drivers')")}
            row = bound = None
            if "drivers" in tables:
                # Read the same way driver_inbox._authorize reads the drivers table.
                row = conn.execute("SELECT capabilities_json FROM drivers WHERE driver_id=?",
                                   (driver_id,)).fetchone()
            if "dsh_drivers" in tables:
                hit = conn.execute("SELECT project_id FROM dsh_drivers WHERE driver_id=?",
                                   (driver_id,)).fetchone()
                bound = hit[0] if hit is not None else None
        capabilities = json.loads(row[0]) if row is not None else {}
    except (sqlite3.Error, ValueError, TypeError):
        raise StateGraphError("driver_capabilities_unreadable") from None
    if not isinstance(capabilities, dict):
        raise StateGraphError("driver_capabilities_unreadable")
    role = capabilities.get("role")
    if bound in RESERVED_ROLES and role != RESERVED_ROLES[bound]:
        raise StateGraphError("steward_role_missing")
    if role != "steward":
        return
    allowed = action in STEWARD_WRITE_ACTIONS
    if allowed and action in _STEWARD_NOTEBOOK_WRITES:
        target = arguments if isinstance(arguments, dict) else {}
        allowed = ((target.get("driver_id") == driver_id and not target.get("project_id"))
                   or (bound is not None and target.get("project_id") == bound and not target.get("driver_id")))
    if allowed and action in _STEWARD_OWN_INBOX_WRITES:
        # The project named here IS the delivery's target: the transition refuses a
        # delivery whose row targets another project (unknown_delivery). A missing
        # project_id is not defaulted into a write here, so nothing ambient widens it.
        target = arguments if isinstance(arguments, dict) else {}
        if bound is None or target.get("project_id") != bound:
            raise StateGraphError(
                f"steward_read_only: {action} may only settle a delivery addressed to "
                "this steward's own project")
    if allowed and action in _STEWARD_PRIVATE_INBOX_WRITES:
        # Which delivery it may settle is the command's own check (the transition
        # authorizes against the row's target_driver_id), so nothing is duplicated
        # here. break_glass_reason is refused outright: it is the one argument that
        # would let this acknowledgement reach another driver's delivery.
        target = arguments if isinstance(arguments, dict) else {}
        if target.get("break_glass_reason") is not None:
            raise StateGraphError(
                f"steward_read_only: {action} may only settle a delivery addressed to this "
                "steward's own inbox, and never with break_glass_reason")
    if allowed and action == "send_driver_message":
        # Only an answer to a delivery addressed to the steward, to one driver: never a
        # message of its own, never to a whole project's members.
        # The reply goes back to whoever sent the cited delivery to the steward.
        target = arguments if isinstance(arguments, dict) else {}
        cited = target.get("reply_to_delivery_id")
        sender = None
        if isinstance(cited, str) and cited and not target.get("project_members"):
            try:
                with service.db.get_connection() as conn:
                    hit = conn.execute(
                        "SELECT m.sender_driver_id FROM driver_inbox_deliveries d JOIN driver_inbox_messages m "
                        "USING(message_id) WHERE d.delivery_id=? AND d.target_driver_id=?", (cited, driver_id)).fetchone()
            except sqlite3.Error:
                hit = None
            sender = hit[0] if hit is not None else None
        allowed = sender is not None and target.get("target_driver_id") == sender
    if not allowed:
        raise StateGraphError(f"steward_read_only: {action} is not available to the steward role")


def execute(service, action: str, arguments: dict, *, allow_write: bool = False):
    if isinstance(action, str) and action in RETIRED_ACTIONS:
        raise StateGraphError(RETIRED_ACTIONS[action])
    if not isinstance(action, str) or action not in REQUESTS:
        raise StateGraphError("unknown state graph action; use state_graph_help")
    if action in WRITE_REQUESTS and not allow_write:
        raise StateGraphError("mutating action is not available on the read surface")
    if getattr(service, "public_view", False) is True:
        # Step 23: X-AItelier-Read-As narrows the request to an anonymous reader. A service
        # made trusted for it (the family memory pair and the family lists only) serves
        # nothing else.
        if action in WRITE_REQUESTS and action not in PUBLIC_VIEW_WRITES:
            raise StateGraphError(f"public_view_read_only: {action} is not available to a public-view request")
        if not _anonymous(service) and action not in GROUP_TURN_ACTIONS:
            raise ProjectPrivate()
    if action in WRITE_REQUESTS:
        # Write allowed; before validation and dispatch, the steward restriction.
        _refuse_steward_write(service, action, arguments)
    director_action = action in {
        "send_director_message", "list_director_messages",
        "acknowledge_director_message", "resolve_director_message"}
    if not isinstance(arguments, dict):
        if director_action:
            from core.director_messaging_protocol import DirectorMessageError
            return DirectorMessageError("invalid_request", _director_schema(service),
                                        message="arguments: must be an object").as_dict()
        raise StateGraphError("arguments must be an object")
    if director_action:
        setter = getattr(getattr(service,"director_messages",None),"_set_reply_schema",None)
        if setter:
            try:
                setter(arguments.get("protocol_version","v2"),
                       any(arguments.get(k) is not None for k in ("ack_mode","ack_quorum")) or arguments.get("needs_my_ack",False))
            except Exception as exc:
                from core.director_messaging_protocol import DirectorMessageError
                if isinstance(exc,DirectorMessageError):
                    return exc.as_dict()
                raise
    # Confidentiality is decided by the ACTION that is being read, at the
    # moment the private read EXECUTES, and by the PROJECT's own privacy, from
    # the trust level the transport derived from the raw credential. Neither
    # decision is taken from a route's or a handler's shape:
    #
    # * the ACTION's privacy (`read_visibility`, the one table, where an action
    #   nobody classified stays private) is judged HERE and in every leaf
    #   service method a route could reach without calling `execute`
    #   (`core.state_privacy.writer_only_read`). A route that bypasses `execute`
    #   is refused by the very same function.
    # * the PROJECT's privacy (opened or not) is judged HERE from
    #   `service.project_read_trusted`, which `api.authz.may_read_private`
    #   derives from the raw credential once per request; a forged route
    #   declaration cannot change it.
    #
    # Beneath both, the ROWS are judged by the connection: an untrusted
    # service holds only a `core.state_privacy.UntrustedDatabase`, whose every
    # connection is armed with a default-deny authorizer before anyone sees it,
    # so a reader that reaches a private table without going through `execute`
    # and without any decoration is refused there, and no list of readers -
    # hand-written or derived - has to be complete.
    #
    # The action and project verdicts run BEFORE argument validation, so an
    # anonymous probe is refused as private, never bounced with a structural
    # error that itself leaks the project's request shape.

    anonymous = _anonymous(service)
    if anonymous and action in READ_REQUESTS:
        from core import state_privacy
        state_privacy.refuse_private_read(not anonymous, action)
        _refuse_if_project_not_public(service, action, arguments)

    arguments = _driver_defaults(service, action, arguments)
    try:
        args = REQUESTS[action].model_validate(arguments).model_dump()
    except ValidationError as exc:
        if director_action:
            from core.director_messaging_protocol import DirectorMessageError
            # Locations are limited to declared fields: extra keys, input values
            # and validator messages/context can contain caller secrets.
            fields = REQUESTS[action].model_fields
            reasons = []
            for error in exc.errors(include_input=False, include_context=False)[:10]:
                location = error["loc"]
                field = location[0] if location and location[0] in fields else "unexpected field"
                reasons.append(f"{field}: {error['type']}")
            return DirectorMessageError("invalid_request", _director_schema(service),
                                        message="; ".join(reasons)).as_dict()
        # Bounded validation errors without echoing whole inputs into logs.
        details = [{"field": ".".join(map(str, e["loc"])), "error": e["msg"]} for e in exc.errors(include_input=False)[:10]]
        advice = ""
        if not anonymous:
            # iss-55b24e9f3bdb4d5a: the refusal named the field the caller got WRONG
            # and never the vocabulary that would have been ACCEPTED, so a caller who
            # meant `statuses` and typed `status` had to reconstruct the action's
            # schema by hand. The names come from the request MODEL at call time, not
            # from a list typed here, so a field added to, renamed in or removed from
            # the model cannot leave this sentence stale. They are SCHEMA names only:
            # nothing from `arguments` reaches this text (that is why the details above
            # use include_input=False), and the count/required subset are the model's
            # own. Only a TRUSTED caller sees it - an anonymous probe must never be
            # bounced with a structural error that leaks the project's request shape
            # (see the comment above `anonymous`).
            vocabulary = REQUESTS[action].model_fields
            required = sorted(name for name, field in vocabulary.items() if field.is_required())
            advice = (f" Accepted arguments for {action!r} ({len(vocabulary)}): "
                      f"{', '.join(sorted(vocabulary))}. "
                      f"Required: {', '.join(required) or 'none'}.")
        raise StateGraphError(str(details) + advice) from exc
    driver_id = getattr(service, "driver_id", None)
    if driver_id and "director_identity" in REQUESTS[action].model_fields:
        # A registered driver's self-declared identity is its id or a subagent
        # label under it (design/multi-driver-coop.md §3.2). Provenance only -
        # it still grants nothing.
        from core.drivers import DriverError, check_director_identity
        try:
            args["director_identity"] = check_director_identity(driver_id, args.get("director_identity"))
        except DriverError as exc:
            if director_action:
                from core.director_messaging_protocol import DirectorMessageError
                return DirectorMessageError("invalid_request", _director_schema(service),
                                            message="director_identity: use the authenticated driver id or its <id>/<label>").as_dict()
            raise StateGraphError(str(exc)) from exc
    if args.get("driver_id") and not service.project_read_trusted:
        raise ProjectPrivate()
    handlers = _handlers(service)
    handler = handlers[action]
    notes = None
    if issubclass(REQUESTS[action],NotebookScopeRequest):
        target_driver = args.pop("driver_id",None)
        reason = args.pop("break_glass_reason",None)
        if target_driver:
            notes = service.driver_notes.for_driver(target_driver,service.driver_id,reason)
            args["project_id"] = target_driver
            handler = handler.__func__.__get__(notes,type(notes))
    try:
        with write_action_context(action):
            result = handler(**args)
            if notes is not None:
                result = notes._presentation(result)
    except Exception as exc:
        if director_action:
            from core.director_messaging_protocol import DirectorMessageError
            if isinstance(exc, DirectorMessageError):
                result = exc.as_dict()
                result["schema"] = _director_schema(service)
                return result
        raise
    if anonymous and action in _CATALOG_READS:
        result = _filter_catalog(service, action, result)
    if anonymous and action in {"project_overview", "project_summary"} and isinstance(result, dict):
        # The overview's `source` block is the same binding the catalog blanks:
        # the anonymous answer keeps its shape and blanks the two host paths.
        result = _without_host_paths(result)
    if anonymous and action in _ATTEMPT_READS:
        # An attempt's pinned launch descriptor names its host source repository,
        # and the attempt's context digest (context_hash, including the one inside
        # an acceptance's provenance_json) would let a caller confirm a guess at
        # it. Both are blanked wherever the attempt is embedded; a trusted caller
        # keeps the recorded values.
        result = _without_host_contract_paths(result)
    if anonymous and action in _REPORT_REF_READS:
        # An evidence row's report_ref is a host path to the retained report. The
        # anonymous answer keeps the row and its key but names the report by its
        # store-relative reference; a trusted caller keeps the recorded value.
        result = _without_host_report_refs(result)
    return result



# Compact entry points for the internal driver. Exact operation schemas are
# available on demand rather than expanding every schema into every prompt.
DRIVER_TOOL_DEFINITIONS = [
    {"type": "function", "function": {"name": "state_graph_help", "description": "Read the typed State DAG operation contracts before planning or modifying persistent project goals.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
    {"type": "function", "function": {"name": "state_graph_read", "description": "Read persistent state projects, node context, dependency frontier, attempts or evidence. This does not start workflows or certify completion.",
     "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": list(READ_REQUESTS)}, "arguments": {"type": "object"}},
                    "required": ["action", "arguments"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "state_graph_write", "description": "Manage State DAG goals and workflow-backed or externally observed attempts using state_graph_help contracts. Start only ready nodes, preserve checkpoints, and never invent passing evidence. Workflow completion is not verification.",
     "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": list(WRITE_REQUESTS)}, "arguments": {"type": "object"}},
                    "required": ["action", "arguments"], "additionalProperties": False}}},
]
