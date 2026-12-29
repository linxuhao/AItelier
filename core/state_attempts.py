"""Executor-neutral attempts and acceptance receipts for persistent state goals.

The workflow engine is observed through its public API, never by writing its
SQLite tables. Completion produces a candidate, not a verified fact. Evidence
is an explicit trusted-verifier attestation; this module checks its scope and
completeness, not the honesty of the person or test runner that produced it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
import unicodedata

from core.state_graph import (StateConflict, StateGraphError, StateGraphStore,
                              StateNotFound, canonical, digest, integer, key, now, text)
from core.state_privacy import UntrustedDatabase
from core import state_prior_candidate as prior_candidate

ACTIVE = ("reserved", "launching", "running", "paused", "unknown")
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
SCHEMA = """
CREATE TABLE IF NOT EXISTS state_attempts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL, node_key TEXT NOT NULL, node_revision INTEGER NOT NULL,
    contract_hash TEXT NOT NULL, dependency_snapshot TEXT NOT NULL, context_json TEXT NOT NULL,
    request_key TEXT NOT NULL, request_hash TEXT NOT NULL, workflow TEXT NOT NULL,
    execution_project_id TEXT NOT NULL UNIQUE, run_id TEXT UNIQUE,
    graph_version INTEGER, graph_digest TEXT,
    status TEXT NOT NULL CHECK(status IN ('reserved','launching','running','paused','unknown','candidate','failed','superseded')),
    artifact_ref TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(project_id,node_key,request_key),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS state_attempts_one_active ON state_attempts(project_id,node_key)
WHERE status IN ('reserved','launching','running','paused','unknown');
CREATE TABLE IF NOT EXISTS state_evidence (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, evidence_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT NOT NULL, criterion_id TEXT NOT NULL, kind TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','skip')),
    artifact_ref TEXT NOT NULL, report_ref TEXT NOT NULL, report_sha256 TEXT NOT NULL,
    reviewer TEXT NOT NULL, detail TEXT NOT NULL, payload_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    director_identity TEXT,
    FOREIGN KEY(attempt_id) REFERENCES state_attempts(attempt_id)
);
CREATE TABLE IF NOT EXISTS state_acceptances (
    receipt_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, node_key TEXT NOT NULL,
    node_revision INTEGER NOT NULL, attempt_id TEXT NOT NULL,
    artifact_ref TEXT NOT NULL, contract_hash TEXT NOT NULL, dependency_snapshot TEXT NOT NULL,
    evidence_ids TEXT NOT NULL, reviewer TEXT NOT NULL, created_at TEXT NOT NULL,
    FOREIGN KEY(attempt_id) REFERENCES state_attempts(attempt_id)
);
CREATE INDEX IF NOT EXISTS state_attempts_node ON state_attempts(project_id,node_key,seq);
CREATE INDEX IF NOT EXISTS state_evidence_attempt ON state_evidence(attempt_id,seq);
CREATE TRIGGER IF NOT EXISTS state_evidence_no_update BEFORE UPDATE ON state_evidence
BEGIN SELECT RAISE(ABORT,'state evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_evidence_no_delete BEFORE DELETE ON state_evidence
BEGIN SELECT RAISE(ABORT,'state evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_acceptance_no_update BEFORE UPDATE ON state_acceptances
BEGIN SELECT RAISE(ABORT,'acceptance receipts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_acceptance_no_delete BEFORE DELETE ON state_acceptances
BEGIN SELECT RAISE(ABORT,'acceptance receipts are append-only'); END;
"""


class StateRecoveryRefused(ValueError):
    """Generic recovery cannot preserve a persisted State execution lineage."""


def guard_generic_recovery(db, *, project_id=None, run_id=None, allow_active=False):
    """Read existing bindings without initializing or reconciling State.

    No table means State has not been initialized on this handle. Detection
    or binding-read errors mean unknown scope and refuse recovery. Binding is
    independent of claim enforcement, owner presence and reconciliation lag.
    Only ordinary pause/resume of an active execution may keep its binding.
    """
    try:
        with db.get_connection() as conn:
            conn.execute("BEGIN")
            table = conn.execute(
                "SELECT type FROM sqlite_master WHERE name='state_attempts'").fetchone()
            if table is None:
                return
            if table["type"] != "table":
                raise StateRecoveryRefused("Cannot establish recovery scope; recovery refused.")
            rows = conn.execute(
                "SELECT status FROM state_attempts WHERE execution_project_id=? OR run_id=?",
                (project_id, run_id)).fetchall()
    except (sqlite3.Error, OSError):
        raise StateRecoveryRefused("Cannot establish recovery scope; recovery refused.") from None
    if rows and (not allow_active or any(row["status"] not in ACTIVE for row in rows)):
        raise StateRecoveryRefused(
            "Generic recovery is unavailable; use an explicit State successor disposition.")


def artifact_ref(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise StateGraphError("artifact_ref must be an exact lowercase Git SHA or SHA-256 digest")
    return value


def evidence_director_identity(value: str | None) -> str | None:
    """Validate self-declared attribution; it never authenticates the reviewer."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip() or len(value) > 320
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)):
        raise StateGraphError("director_identity must be nonempty text of at most 320 characters without controls")
    return value.strip()


def _public(row: dict) -> dict:
    result = dict(row)
    result["context"] = json.loads(result.pop("context_json"))
    result["dependencies"] = json.loads(result.pop("dependency_snapshot"))
    result["context_hash"] = digest(result["context"])
    if result.get("status") in ACTIVE:
        from core.state_claims import lease_state
        result["lease_state"] = lease_state(result.get("lease_expires_at"))
    else:
        result["lease_state"] = None
    return result


def release_bound_claims(store, conn, attempt: dict, actor: str, result_status: str) -> int:
    """Release the live claims still bound to this exact attempt (design 4.3).

    Runs inside the caller's terminal-settlement transaction. Only claims whose
    ``attempt_id`` is this attempt are touched, so unbound or newer-attempt
    claims keep their ownership and fence. Each release writes one normal claim
    history row and one ``claim_released`` event; a later call finds nothing live.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_node_claims'").fetchone() is None:
        # The claims subsystem is optional: without its table no claim can be bound.
        return 0
    released = 0
    for claim in conn.execute("SELECT * FROM state_node_claims WHERE attempt_id=? AND project_id=? "
                              "AND node_key=? AND status='live'",
                              (attempt["attempt_id"], attempt["project_id"], attempt["node_key"])).fetchall():
        reason = f"attempt settled as {result_status}"
        updated = conn.execute("UPDATE state_node_claims SET status='released',updated_at=? "
                               "WHERE claim_id=? AND attempt_id=? AND status='live'",
                               (now(), claim["claim_id"], attempt["attempt_id"]))
        if updated.rowcount != 1:
            continue
        conn.execute("INSERT INTO state_claim_history(claim_id,project_id,node_key,driver_id,purpose,status,"
                     "fence,lease_expires_at,actor,reason,created_at) VALUES(?,?,?,?,?,'released',?,?,?,?,?)",
                     (claim["claim_id"], claim["project_id"], claim["node_key"], claim["driver_id"],
                      claim["purpose"], claim["fence"], claim["lease_expires_at"], actor, reason, now()))
        store._event(conn, attempt["project_id"], attempt["node_key"], "claim_released", {
            "claim_id": claim["claim_id"], "driver_id": claim["driver_id"], "purpose": claim["purpose"],
            "fence": claim["fence"], "reason": reason,
            "attempt_id": attempt["attempt_id"], "actor": actor, "break_glass": False})
        released += 1
    return released


class StateAttempts:

    def __init__(self, store: StateGraphStore):
        self.store = store
        if not isinstance(store.db, UntrustedDatabase):
            # A real handle: create or migrate the attempt tables now. An
            # untrusted store made them before it dropped its real handle.
            # Once per process per file (core.state_schema_setup); after that
            # only the foreign-key verification runs per request (iss-5de9f15b64f54027).
            from core.state_attempt_schema import initialize
            from core.state_schema_setup import once
            if not once(store.db, "attempts", initialize, store.db, SCHEMA):
                initialize(store.db, SCHEMA, references_only=True)
            from core.state_design import initialize as initialize_design
            once(store.db, "design", initialize_design, store.db)

    @staticmethod
    def _attempt(conn, attempt_id):
        row = conn.execute("SELECT * FROM state_attempts WHERE attempt_id=?", (key(attempt_id, "attempt id"),)).fetchone()
        if row is None:
            raise StateNotFound(f"attempt {attempt_id!r} not found")
        return dict(row)

    def get(self, attempt_id: str) -> dict:
        with self.store.transaction() as conn:
            return _public(self._attempt(conn, attempt_id))

    def retained_producer(self, project_id: str, attempt_id: str, artifact: str) -> dict:
        """Resolve a portable input's claimed producer to its retained terminal
        record in THIS project. Reference integrity only: a historical candidate
        is fine (its review supersedes its author); nothing here promotes it.
        Foreign or unknown attempts are indistinguishable to the caller."""
        missing = StateConflict("review input producer attempt is not a retained terminal candidate of this State project")
        with self.store.transaction() as conn:
            found = conn.execute("SELECT * FROM state_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if found is None or found["project_id"] != project_id:
                raise missing
            row = dict(found)
            retained = row.get("artifact_ref")
            if (row["status"] != "candidate" or not isinstance(retained, str)
                    or not SHA.fullmatch(retained) or retained != artifact):
                raise StateConflict("review input producer has no matching retained terminal candidate artifact")

            if row.get("execution_kind") == "external":
                report = conn.execute("SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?",
                                      (attempt_id, row.get("terminal_observation_id"))).fetchone()
                if (not report or report["status"] != "candidate" or not report["quiescent"]
                        or report["artifact_ref"] != retained):
                    raise StateConflict("review input producer lacks a quiescent terminal observation")
            result = {k: row[k] for k in ("attempt_id", "project_id", "node_key", "node_revision",
                                          "contract_hash", "artifact_ref")}
            # Reference integrity only: a 40-hex Git artifact resolves its
            # metadata/closure identity from the project's present platform
            # custody row first, then the legacy artifact row, reading no
            # bundle or object bytes. A 64-hex output digest has no Git
            # custody identity. Artifact identity stays the commit SHA.
            result["tree_sha"] = result["closure_sha256"] = None
            result["retained_ref"] = result["custody"] = None
            if len(retained) == 40:
                from core.state_git_custody_reads import producer_artifact_identity
                trusted = getattr(self.store, "project_read_trusted", False) is True
                external_git = (row.get("execution_kind") == "external"
                                and row.get("artifact_kind") == "git-sha1")
                identity = producer_artifact_identity(
                    conn, project_id, retained, trusted=trusted,
                    require_reference=external_git)
                if identity is not None:
                    result["tree_sha"] = identity["tree_sha"]
                    result["closure_sha256"] = identity["closure_sha256"]
                    result["retained_ref"] = identity["retained_ref"]
                    result["custody"] = identity["custody"]
            return result

    def acceptance_row(self, receipt_id: str) -> dict | None:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?", (receipt_id,)).fetchone()
            return dict(row) if row else None

    def list(self, project_id: str, node_key: str, limit: int = 100) -> list[dict]:
        integer(limit, "limit", 1, 500)
        with self.store.transaction() as conn:
            self.store._node(conn, project_id, node_key)
            return [_public(dict(r)) for r in conn.execute("SELECT * FROM state_attempts "
                    "WHERE project_id=? AND node_key=? ORDER BY seq DESC LIMIT ?", (project_id, node_key, limit))]

    def _pins_current(self, conn, attempt):
        node = self.store._node(conn, attempt["project_id"], attempt["node_key"])
        if (node["revision"] != attempt["node_revision"] or node["contract_hash"] != attempt["contract_hash"]
                or node["status"] == "SUPERSEDED"):
            return False
        snapshot = self.store.dependency_snapshot(conn, attempt["project_id"], attempt["node_key"])
        return (canonical(snapshot) == attempt["dependency_snapshot"]
                and all(d["status"] == "VERIFIED" and d["verified_receipt"] for d in snapshot.values()))

    def reserve(self, project_id: str, node_key: str, expected_revision: int,
                workflow: str, request_key: str, instruction: str = "",
                continue_from: str | None = None, relay_digest: str | None = None,
                frozen_prerequisites: dict | None = None,
                base_sha: str | None = None, owner_driver_id: str | None = None,
                claim_id: str | None = None, fence: int | None = None, is_admin: bool = False) -> dict:
        """Idempotent intent, persisted before a workflow can be launched."""
        key(workflow, "workflow")
        return self._reserve(project_id, node_key, expected_revision, workflow, request_key, instruction,
                             continue_from=continue_from, relay_digest=relay_digest,
                             frozen_prerequisites=frozen_prerequisites, base_sha=base_sha,
                             owner_driver_id=owner_driver_id, claim_id=claim_id, fence=fence, is_admin=is_admin)

    @staticmethod
    def _relay_source(conn, prior_id, project_id, node_key, workflow, node, deps):
        """The failed attempt a relay continues — same node, revision, contract,
        dependency snapshot and workflow, or the retained draft targets a goal
        that no longer exists. A relay is a continuation, not a second engine."""
        prior = conn.execute("SELECT * FROM state_attempts WHERE attempt_id=?",
                             (key(prior_id, "continue_from"),)).fetchone()
        if prior is None or prior["project_id"] != project_id or prior["node_key"] != node_key:
            raise StateConflict("continue_from must name an attempt of this node")
        if prior["status"] != "failed" or prior["execution_kind"] != "skillflow" or not prior["run_id"]:
            raise StateConflict("continue_from must name a FAILED SkillFlow attempt with a bound run")
        if prior["workflow"] != workflow:
            raise StateConflict("a relay must reuse the failed attempt's workflow; its draft is keyed by that workflow's steps")
        if (prior["node_revision"] != node["revision"] or prior["contract_hash"] != node["contract_hash"]
                or prior["dependency_snapshot"] != canonical(deps)):
            raise StateConflict("the failed attempt targeted a different revision, contract or dependency snapshot; "
                                "its draft cannot be continued — start a fresh attempt")
        prior_context = json.loads(prior["context_json"])
        prior_relay = prior_context.get("relay_of")
        if not isinstance(prior_relay, dict):
            prior_relay = {}
        # Preserve the origin across any number of relay hops. Without this a
        # 6e4 -> 642 -> next continuation reports 642 as its first failure and
        # hides that the same delivery has exhausted twice already.
        first_failure_run_id = (
            prior_relay.get("first_failure_run_id")
            or prior_relay.get("run_id")
            or prior["run_id"]
        )
        return {
            "attempt_id": prior["attempt_id"],
            "run_id": prior["run_id"],
            "first_failure_run_id": first_failure_run_id,
            "execution_project_id": prior["execution_project_id"],
            "error": prior["error"],
        }

    def _reserve(self, project_id, node_key, expected_revision, workflow, request_key, instruction, *,
                 preflight=None, prior_account=None, **kwargs):
        # Check admission before touching Git, then repeat the same guards in
        # the committing transaction. Git may wait on the repository lock and
        # must never hold the State writer while doing so.
        preflight_source = None
        if preflight is not None:
            checked = self._reserve_once(project_id, node_key, expected_revision, workflow,
                request_key, instruction, preflight=preflight, _check_only=True, **kwargs)
            if "attempt_id" in checked:
                return checked  # Replay keeps its original context and performs no import.
            preflight_source = checked
            preflight()
        if callable(prior_account):
            try:
                prior_account = prior_account()
            except Exception:  # Observation cannot refuse admission.
                prior_account = {"prior": None, "value": None}
        return self._reserve_once(project_id, node_key, expected_revision, workflow,
            request_key, instruction, preflight=preflight, prior_account=prior_account,
            _preflight_source=preflight_source, **kwargs)

    def _reserve_once(self, project_id, node_key, expected_revision, workflow, request_key, instruction, *,
                 external=None, continue_from=None, relay_digest=None,
                 frozen_prerequisites=None, base_sha=None, relay_handoff=None, preflight=None,
                 owner_driver_id=None, claim_id=None, fence=None, is_admin=False, prior_account=None,
                 _check_only=False, _preflight_source=None):
        """Common atomic ownership/pin guard for every execution adapter.

        ``owner_driver_id`` is the registered driver behind the request; the new
        attempt records it with fence 1 and a default lease (design §4.2). In a
        project that has
        claim_enforcement=on (P3, design §7.3 rule 1) the caller must hold the
        node's live implement claim (``claim_required``); a supplied
        ``claim_id``/``fence`` must name it (``stale_fence``), and the claim is
        bound to the new attempt. External review of a CANDIDATE may instead
        explicitly name an own live review claim and fence, frozen in context.
        An admin passes without a claim; the event
        then carries ``break_glass``. After an ``abandon_kind=unknown`` the
        node's next attempt must declare ``base_sha`` and ride a claim whose
        workspace differs from the abandoned attempt's (two possibly live
        workers never share a checkout).
        """
        key(request_key, "request key")
        integer(expected_revision, "expected_revision", 1)
        if not isinstance(instruction, str) or len(instruction) > 20000:
            raise StateGraphError("instruction must be text of at most 20000 characters")
        request = {"revision": expected_revision, "workflow": workflow, "instruction": instruction}
        if base_sha is not None:
            request["base_sha"] = base_sha
        if frozen_prerequisites is not None:
            if external is not None:
                raise StateGraphError("frozen_prerequisites apply to SkillFlow attempts only")
            if not isinstance(frozen_prerequisites, dict):
                raise StateGraphError("frozen_prerequisites must be an object")
            # SkillFlow performs the strict versioned shape validation before
            # any host probe. Canonicalization here proves it can be frozen.
            canonical(frozen_prerequisites)
            request["frozen_prerequisites"] = frozen_prerequisites
        if external is not None:
            request["external"] = external
        if relay_handoff is not None:
            if external is None:
                raise StateGraphError("relay_handoff applies to external attempts only")
            if not isinstance(relay_handoff, dict):
                raise StateGraphError("relay_handoff must be an object")
            canonical(relay_handoff)
            request["relay_handoff"] = relay_handoff
        if continue_from is not None:
            if external is not None:
                raise StateGraphError("continue_from applies to SkillFlow attempts only")
            request["continue_from"] = continue_from
            if relay_digest is not None:
                if not isinstance(relay_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", relay_digest):
                    raise StateGraphError("relay_digest must be the 64-hex digest from relay_inventory")
                request["relay_digest"] = relay_digest
        request_hash = digest(request)
        with self.store.transaction(write=True) as conn:
            if external is not None and owner_driver_id:
                # start_external_attempt: the driver is back, in this very transaction.
                from core import driver_presence
                driver_presence.mark_back(conn, owner_driver_id, "start_external_attempt")
            node = self.store._node(conn, project_id, node_key)
            old = conn.execute("SELECT * FROM state_attempts WHERE project_id=? AND node_key=? AND request_key=?",
                               (project_id, node_key, request_key)).fetchone()
            if old:
                if old["request_hash"] != request_hash:
                    raise StateConflict("request key already used with a different launch request")
                from core.state_enforcement import enforced
                if (old["owner_driver_id"] and old["owner_driver_id"] != owner_driver_id and not is_admin
                        and enforced(conn, project_id)):
                    # A replay is idempotent for the driver that made the request;
                    # another driver replaying the same key does not inherit it.
                    from core.state_claims import ClaimError
                    raise ClaimError("not_attempt_owner", f"attempt {old['attempt_id']} belongs to driver "
                                     f"{old['owner_driver_id']}", owner_driver_id=old["owner_driver_id"])
                review_pin = json.loads(old["context_json"]).get("review_claim")
                if review_pin is not None:
                    from core.state_claims import ClaimError
                    if claim_id != review_pin["claim_id"] or fence != review_pin["fence"]:
                        raise ClaimError("stale_fence", "review replay must name its original claim and fence")
                    if old["status"] not in ACTIVE:
                        # Returning a settled receipt authorizes no new work;
                        # its original claim was released by terminal reporting.
                        return _public(dict(old))
                if claim_id is not None or fence is not None:
                    # A replay that names a claim OR a fence is judged on the live
                    # claim now: a released or lapsed one is stale, whatever the
                    # row remembers. The named live claim is bound to the attempt
                    # it replays (so a terminal report releases it).
                    from core.state_enforcement import dispatch_claim
                    from core import state_claims
                    named, _ = dispatch_claim(conn, project_id, node_key, owner_driver_id, is_admin, claim_id=claim_id,
                                              fence=fence, current=state_claims.now_stamp(),
                                              allow_review=external is not None and review_pin is not None)
                    if named is not None and old["status"] in ACTIVE and named["attempt_id"] in (None, old["attempt_id"]):
                        conn.execute("UPDATE state_node_claims SET attempt_id=?,updated_at=? WHERE claim_id=?",
                                     (old["attempt_id"], now(), named["claim_id"]))
                return _public(dict(old))
            from core.state_metadata import require_dispatch
            require_dispatch(conn, project_id, node_key)
            if node["revision"] != expected_revision or node["status"] in {"VERIFIED", "SUPERSEDED"}:
                raise StateConflict("node is closed or revision changed; revise/reload before attempting it")
            deps = self.store.dependency_snapshot(conn, project_id, node_key)
            if not all(d["status"] == "VERIFIED" and d["verified_receipt"] for d in deps.values()):
                raise StateConflict("dependencies are not verified")
            from core.state_enforcement import dispatch_claim, enforced
            from core import state_claims
            current = state_claims.now_stamp()
            claim, break_glass = dispatch_claim(conn, project_id, node_key, owner_driver_id, is_admin,
                                                claim_id=claim_id, fence=fence, current=current,
                                                allow_review=external is not None and node["status"] == "CANDIDATE")
            if enforced(conn, project_id):
                self._after_unknown_abandon(conn, project_id, node_key, claim, base_sha, is_admin)
            ctx = {"state_project_id": project_id, "node_key": node_key, "revision": expected_revision,
                   "goal": node["goal"], "acceptance": json.loads(node["contract_json"]),
                   "contract_hash": node["contract_hash"], "dependencies": deps, "instruction": instruction}
            if claim is not None and claim["purpose"] == "review":
                ctx["review_claim"] = {"claim_id": claim["claim_id"], "fence": claim["fence"], "purpose": "review"}
            if base_sha is not None:
                ctx["base_sha"] = base_sha
            if frozen_prerequisites is not None:
                ctx["frozen_prerequisites"] = frozen_prerequisites
            if continue_from is not None:
                ctx["relay_of"] = self._relay_source(conn, continue_from, project_id, node_key, workflow, node, deps)
                if relay_digest is not None:
                    ctx["relay_of"]["expected_digest"] = relay_digest
            if relay_handoff is not None:
                ctx["relay_handoff"] = relay_handoff

            from core.state_design import binding_snapshot, design_binding_view
            design_view = design_binding_view(conn, project_id, node_key)
            if design_view['node_bound']:
                design = binding_snapshot(conn, project_id, node_key)
                ctx["design_context"] = design
                ctx["binding_snapshot_hash"] = digest(design)
            elif design_view['project_design_present']:
                ctx["design_binding_state"] = "unbound"
            if preflight is not None:
                # Both passes use these guards. Only the first pass yields to
                # the outside-transaction import; the final pass admits atomically.
                if conn.execute("SELECT 1 FROM state_attempts WHERE project_id=? AND node_key=? "
                    "AND status IN ('reserved','launching','running','paused','unknown') LIMIT 1",
                    (project_id, node_key)).fetchone():
                    raise StateConflict("node has an active attempt")
                if external and conn.execute("SELECT 1 FROM state_attempts WHERE project_id=? AND node_key=? "
                    "AND harness=? AND external_id=? LIMIT 1",
                    (project_id, node_key, external["harness"], external["external_id"])).fetchone():
                    raise StateConflict("external execution identity was already registered")
                from core.state_portfolio import StatePortfolio
                current_source = StatePortfolio._source(conn, self.store._project(conn, project_id))
                if _check_only:
                    return current_source
                if current_source != _preflight_source:
                    raise StateConflict("source binding changed during artifact preflight; reload before admission")
            if prior_account is not None:
                # Observability only; never refuses. ``prior_account`` was built
                # BEFORE this write transaction (it runs Git) from the same
                # immutable facts; here only a cheap SQL identity check remains.
                # A stale pairing (the node's latest candidate changed meanwhile)
                # degrades to an explicit unknown, never to a wrong judgement.
                # An idempotent replay returned above, so it can neither
                # duplicate nor alter the account.
                prior = prior_candidate.latest_prior(conn, project_id, node_key)
                if prior is not None:
                    seen = prior_account.get("prior")
                    if (seen is not None and seen["attempt_id"] == prior["attempt_id"]
                            and seen["artifact_ref"] == prior["artifact_ref"]):
                        ctx["prior_candidate"] = prior_account["value"]
                    else:
                        ctx["prior_candidate"] = prior_candidate.unresolved(
                            prior, "the previous candidate changed while admission was judged; not evaluated",
                            base=base_sha, origin=prior_candidate.REQUESTED if base_sha else prior_candidate.UNRESOLVED)
            uid = uuid.uuid4().hex
            aid = "attempt-" + uid
            execution = None if external else "sg-" + uid
            kind = "external" if external else "skillflow"
            if external:
                ctx["executor"] = {"kind": kind, **external}
            record = {"attempt_id": aid, "project_id": project_id, "node_key": node_key,
                      "node_revision": expected_revision, "contract_hash": node["contract_hash"],
                      "dependency_snapshot": canonical(deps), "context_json": canonical(ctx),
                      "request_key": request_key, "request_hash": request_hash, "workflow": workflow,
                      "execution_project_id": execution, "execution_kind": kind,
                      "harness": external["harness"] if external else None,
                      "external_id": external["external_id"] if external else None,
                      "reporting_actor": external["reporting_actor"] if external else None,
                      "status": "running" if external else "reserved", "created_at": now(), "updated_at": now()}
            lease = None
            if owner_driver_id:
                from core import state_claims
                current = state_claims.now_stamp()
                lease = {"owner_driver_id": owner_driver_id, "owner_fence": 1,
                         "lease_expires_at": state_claims.add_seconds(
                             current, state_claims.DEFAULT_LEASE_SECONDS),
                         "last_heartbeat_at": current}
                record.update(lease)
            try:
                conn.execute("INSERT INTO state_attempts(" + ",".join(record) + ") VALUES(" +
                             ",".join("?" for _ in record) + ")", tuple(record.values()))
            except sqlite3.IntegrityError as exc:
                raise StateConflict("node has an active attempt or this external execution identity was already registered") from exc
            if claim is not None:
                conn.execute("UPDATE state_node_claims SET attempt_id=?,updated_at=? WHERE claim_id=?",
                             (aid, now(), claim["claim_id"]))
            if external:
                conn.execute(
                    "INSERT INTO state_external_owners("
                    "attempt_id,project_id,node_key,harness,external_id,status,admitted_at,updated_at) "
                    "VALUES(?,?,?,?,?,'active',?,?)",
                    (aid, project_id, node_key, external["harness"],
                     external["external_id"], record["created_at"], record["updated_at"]),
                )
            conn.execute("UPDATE state_nodes SET status='OPEN',updated_at=? WHERE project_id=? AND node_key=?",
                         (now(), project_id, node_key))
            payload = {"attempt_id": aid, "execution_project_id": execution, "execution_kind": kind,
                       "workflow": workflow, "revision": expected_revision, "external": external,
                       "relay_of": ctx.get("relay_of")}
            if lease is not None:
                payload.update(owner_driver_id=owner_driver_id, owner_fence=1,
                               lease_expires_at=lease["lease_expires_at"])
            if claim is not None:
                payload["claim_id"] = claim["claim_id"]
            if break_glass:
                # Q13: an admin dispatched without the claim; the audit flag is the record.
                payload["break_glass"] = True
            self.store._event(conn, project_id, node_key,
                              "external_attempt_registered" if external else "attempt_reserved", payload)
            if ctx.get("prior_candidate") is not None:
                prior_candidate.emit(self.store, conn, project_id, node_key, aid, ctx["prior_candidate"])
            return _public(self._attempt(conn, aid))

    @staticmethod
    def _after_unknown_abandon(conn, project_id, node_key, claim, base_sha, is_admin):
        """§4.4: after abandon_kind=unknown the old worker MAY still be writing its
        checkout, so the next attempt pins its base and declares another one."""
        last = conn.execute("SELECT attempt_id,abandon_kind FROM state_attempts WHERE project_id=? AND node_key=? "
                            "ORDER BY seq DESC LIMIT 1", (project_id, node_key)).fetchone()
        if last is None or last["abandon_kind"] != "unknown" or is_admin:
            return
        def checkout_of(workspace):          # host:path#branch -> host:path, the one writer's tree
            return (workspace or "").split("#", 1)[0]
        old = conn.execute("SELECT workspace FROM state_node_claims WHERE attempt_id=? AND workspace!='' "
                           "ORDER BY created_at DESC LIMIT 1", (last["attempt_id"],)).fetchone()
        old_workspace = old["workspace"] if old else None
        problems = []
        if base_sha is None:
            problems.append("declare base_sha")
        if claim is None or not claim["workspace"]:
            problems.append("claim with a declared workspace")
        elif old_workspace and checkout_of(claim["workspace"]) == checkout_of(old_workspace):
            problems.append(f"claim a checkout other than {checkout_of(old_workspace)} (a different branch in the "
                            "same checkout is the same writer)")
        if problems:
            from core.state_claims import ClaimError
            raise ClaimError("workspace_in_use", f"the previous attempt {last['attempt_id']} was abandoned with "
                             f"quiescence unknown; its worker may still write its checkout: {'; '.join(problems)}",
                             abandoned_attempt_id=last["attempt_id"], old_workspace=old_workspace)

    def record_preflight(self, attempt_id: str, report: dict, error: str | None = None) -> dict:
        """Durably trace required/actual identities before launch admission."""
        if not isinstance(report, dict):
            raise StateGraphError("preflight report must be an object")
        canonical(report)
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["status"] != "reserved" or attempt["run_id"]:
                raise StateConflict("preflight belongs to an unlaunched reserved attempt")
            payload = {"attempt_id": attempt_id, "report": report}
            if error is not None:
                error = text(error, "preflight failure", 4000)
                payload["error"] = error
                conn.execute(
                    "UPDATE state_attempts SET status='failed',error=?,updated_at=? WHERE attempt_id=?",
                    (error, now(), attempt_id),
                )
            self.store._event(
                conn, attempt["project_id"], attempt["node_key"],
                "attempt_preflight_failed" if error is not None else "attempt_preflight_passed",
                payload,
            )
            return _public(self._attempt(conn, attempt_id))

    def pin_relay(self, attempt_id: str, relay: dict) -> dict:
        """Freeze what the relay actually inherited (base, commits, staged
        files) before dispatch, next to the host contract; seed and get_attempt
        both read it, so the agent and the director see the same inventory."""
        if not isinstance(relay, dict) or not relay.get("base_sha"):
            raise StateGraphError("invalid relay descriptor")
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            context = json.loads(attempt["context_json"])
            if "relay_of" not in context:
                raise StateConflict("attempt was not reserved with continue_from")
            if context.get("relay") is not None:
                # mainline_ahead_by is advice for the director, not part of
                # what the relay inherits; mainline may move between two
                # preparations without changing the draft.
                _bound = lambda r: {k: v for k, v in r.items() if k != "mainline_ahead_by"}
                if _bound(context["relay"]) != _bound(relay):
                    raise StateConflict("relay inventory changed between preparation and dispatch")
                return _public(attempt)
            if attempt["status"] != "reserved":
                raise StateConflict("relay must be pinned before dispatch")
            context["relay"] = relay
            conn.execute("UPDATE state_attempts SET context_json=?,updated_at=? WHERE attempt_id=?",
                         (canonical(context), now(), attempt_id))
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "attempt_relay_prepared",
                              {"attempt_id": attempt_id, "relay_of": context["relay_of"]["attempt_id"], "relay": relay})
            return _public(self._attempt(conn, attempt_id))


    def latest_prior_candidate(self, project_id: str, node_key: str):
        """Read-only: the node's most recent Git-commit candidate row, or None."""
        with self.store.transaction() as conn:
            return prior_candidate.latest_prior(conn, project_id, node_key)

    def prior_candidate_pending(self, attempt_id: str):
        """Read-only. The node's previous Git candidate (a row) when this fresh,
        still-reserved attempt has no account yet; else None. Runs no Git."""
        with self.store.transaction() as conn:
            attempt = self._attempt(conn, attempt_id)
            if "prior_candidate" in json.loads(attempt["context_json"]) or attempt["status"] != "reserved":
                return None
            return prior_candidate.latest_prior(conn, attempt["project_id"], attempt["node_key"],
                                                before_attempt_id=attempt_id)

    def pin_prior_candidate(self, attempt_id: str, prior: dict, value: dict) -> dict:
        """Freeze, once and before dispatch, the account ``value`` that was built
        (outside any State transaction) for ``prior``. Never refuses and runs no
        Git here: with no previous Git candidate nothing is written, and an
        attempt already past reservation or already carrying an account is
        returned unchanged, so a retry duplicates neither the context entry nor
        its event. If the latest candidate is no longer ``prior``, the account
        becomes an explicit pending unknown."""
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            context = json.loads(attempt["context_json"])
            if "prior_candidate" in context or attempt["status"] != "reserved":
                return _public(attempt)
            current = prior_candidate.latest_prior(conn, attempt["project_id"], attempt["node_key"],
                                                   before_attempt_id=attempt_id)
            if current is None:
                return _public(attempt)
            if current["attempt_id"] != prior["attempt_id"] or current["artifact_ref"] != prior["artifact_ref"]:
                value = prior_candidate.unresolved(
                    current, "the previous candidate changed while admission was judged; not evaluated",
                    pending=True)
            context["prior_candidate"] = value
            conn.execute("UPDATE state_attempts SET context_json=?,updated_at=? WHERE attempt_id=?",
                         (canonical(context), now(), attempt_id))
            prior_candidate.emit(self.store, conn, attempt["project_id"], attempt["node_key"], attempt_id, value)
            return _public(self._attempt(conn, attempt_id))

    def reconcile_prior_candidate(self, attempt_id: str, expected: dict, value: dict) -> dict:
        """Replace the pinned account ``expected`` with ``value`` judged against
        the base the worktree was ACTUALLY provisioned at. Compare-and-set on the
        stored account, so a concurrent or repeated reconciliation changes and
        emits nothing twice. Runs no Git; never refuses."""
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            context = json.loads(attempt["context_json"])
            if context.get("prior_candidate") != expected:
                return _public(attempt)
            context["prior_candidate"] = value
            conn.execute("UPDATE state_attempts SET context_json=?,updated_at=? WHERE attempt_id=?",
                         (canonical(context), now(), attempt_id))
            prior_candidate.emit(self.store, conn, attempt["project_id"], attempt["node_key"], attempt_id, value,
                                 reconciled=True)
            return _public(self._attempt(conn, attempt_id))

    def pin_host_contract(self, attempt_id: str, descriptor: dict) -> dict:
        """Freeze host output/source metadata before dispatch; not workflow state."""
        fields = {"source_repo", "seed_file", "output_step", "scheduler_owned", "repo_mode"}
        if (not isinstance(descriptor, dict) or set(descriptor) != fields
                or type(descriptor["scheduler_owned"]) is not bool
                or descriptor["repo_mode"] not in {"code", "none"}):
            raise StateGraphError("invalid host launch descriptor")
        for field in fields - {"scheduler_owned"}:
            value = descriptor[field]
            if value is not None:
                text(value, field, 4000)
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            binding = conn.execute("SELECT repo_path FROM state_source_bindings WHERE project_id=?",
                                   (attempt["project_id"],)).fetchone()
            if binding and binding["repo_path"] != descriptor["source_repo"]:
                raise StateConflict("source binding changed between planning and reservation")
            context = json.loads(attempt["context_json"])
            old = context.get("host_contract")
            if old is not None:
                if old != descriptor:
                    raise StateConflict("host launch contract changed; retire the unlaunched intent and choose a new request")
                return _public(attempt)
            if attempt["status"] != "reserved":
                raise StateConflict("host contract must be pinned before dispatch")
            context["host_contract"] = descriptor
            conn.execute("UPDATE state_attempts SET context_json=?,updated_at=? WHERE attempt_id=?",
                         (canonical(context), now(), attempt_id))
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "host_contract_pinned",
                              {"attempt_id": attempt_id, "descriptor": descriptor})
            return _public(self._attempt(conn, attempt_id))

    def claim_launch(self, attempt_id: str, driver_id: str | None = None, is_admin: bool = False,
                     actor: str | None = None, claim_id: str | None = None, fence: int | None = None) -> bool:
        """Only the first caller dispatches. Uncertain launches are not retried.

        P3: the ``reserved -> launching`` transition is the one place every
        launch passes (first start, replayed start, recover_attempt), so this is
        where an enforced project checks that the launcher owns the attempt and
        holds the node's live implement claim (core.state_enforcement.
        launch_authorization). An admin launches as break_glass: the event says
        so.
        """
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["status"] != "reserved":
                return False
            from core.state_enforcement import launch_authorization
            break_glass, rebind = launch_authorization(conn, attempt, driver_id, is_admin, claim_id=claim_id,
                                                       fence=fence)
            from core.state_metadata import require_dispatch
            require_dispatch(conn, attempt["project_id"], attempt["node_key"])
            if not self._pins_current(conn, attempt):
                # No dispatch occurred: retiring this intent cannot abandon a
                # running worker. Otherwise a spec edit strands a node forever.
                conn.execute("UPDATE state_attempts SET status='superseded',updated_at=? WHERE attempt_id=?",
                             (now(), attempt_id))
                self.store._event(conn, attempt["project_id"], attempt["node_key"], "reservation_superseded",
                                  {"attempt_id": attempt_id})
                return False
            conn.execute("UPDATE state_attempts SET status='launching',updated_at=? WHERE attempt_id=?", (now(), attempt_id))
            payload = {"attempt_id": attempt_id}
            if rebind is not None:
                # The owner's CURRENT live claim carries this launch; bind it so
                # the reservation the attempt rides on is the one that exists.
                conn.execute("UPDATE state_node_claims SET attempt_id=?,updated_at=? WHERE claim_id=?",
                             (attempt_id, now(), rebind["claim_id"]))
                payload["claim_id"] = rebind["claim_id"]
            if break_glass:
                payload.update(break_glass=True, launched_by=driver_id, actor=actor,
                               owner_driver_id=attempt["owner_driver_id"])
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "attempt_launching", payload)
            return True

    def retire_reservation(self, attempt_id: str, reason: str) -> dict:
        """Cancel only an undispatched intent; never infer a worker has stopped."""
        reason = text(reason, "reservation retirement reason", 4000)
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["status"] == "superseded" and not attempt["run_id"]:
                return _public(attempt)
            if attempt["status"] != "reserved" or attempt["run_id"]:
                raise StateConflict("only an unlaunched reservation can be retired; recover/stop the actual run first")
            conn.execute("UPDATE state_attempts SET status='superseded',error=?,updated_at=? WHERE attempt_id=?",
                         (reason, now(), attempt_id))
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "reservation_retired",
                              {"attempt_id": attempt_id, "reason": reason})
            return _public(self._attempt(conn, attempt_id))

    def launch_uncertain(self, attempt_id: str, reason: str) -> dict:
        reason = text(reason, "launch uncertainty", 4000)
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["run_id"] or attempt["status"] not in {"launching", "unknown"}:
                return _public(attempt)
            conn.execute("UPDATE state_attempts SET status='unknown',error=?,updated_at=? WHERE attempt_id=?",
                         (reason, now(), attempt_id))
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "launch_uncertain",
                              {"attempt_id": attempt_id, "reason": reason})
            return _public(self._attempt(conn, attempt_id))

    @staticmethod
    def _engine_row(sf, run_id, attempt):
        try:
            row = sf.get_run(run_id)
        except Exception as exc:
            raise StateConflict(f"cannot observe workflow: {type(exc).__name__}") from exc
        if not isinstance(row, dict) or row.get("id") != run_id:
            raise StateConflict("workflow run is unknown; a missing run is not successful")
        if row.get("project_id") != attempt["execution_project_id"] or row.get("graph_name") != attempt["workflow"]:
            raise StateConflict("run belongs to a different execution project or workflow")
        if row.get("status") not in {"pending", "running", "paused", "completed", "failed", "cancelled", "canceled"}:
            raise StateConflict("unsupported workflow status; retain the attempt")
        if (type(row.get("graph_version")) is not int or row["graph_version"] < 1
                or not isinstance(row.get("graph_digest"), str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", row["graph_digest"])):
            raise StateConflict("workflow has no valid version/digest pin")
        # SkillFlow can warn and fall back to a current graph if its historical
        # version vanished. A state acceptance must not quietly inherit that
        # fallback: validate the actual pinned version through the public API.
        try:
            from skillflow.core import graph_digest
            version = sf.get_graph_version(row["graph_name"], row["graph_version"])
            valid = (isinstance(version, dict) and version.get("digest") == row["graph_digest"]
                     and graph_digest(version["graph"]) == row["graph_digest"])
        except Exception as exc:
            raise StateConflict("cannot verify workflow graph version history") from exc
        if not valid:
            raise StateConflict("pinned workflow graph version is missing or inconsistent")
        return row

    def bind_run(self, attempt_id: str, run_id: str, sf) -> dict:
        key(run_id, "run id")
        attempt = self.get(attempt_id)
        if attempt["execution_kind"] != "skillflow":
            raise StateConflict("an external attempt cannot be bound to a SkillFlow run")
        row = self._engine_row(sf, run_id, attempt)
        with self.store.transaction(write=True) as conn:
            current = self._attempt(conn, attempt_id)
            if current["run_id"]:
                if current["run_id"] != run_id:
                    raise StateConflict("attempt is already bound to another run")
                return _public(current)
            if current["status"] not in ACTIVE:
                raise StateConflict("terminal attempt cannot be rebound")
            try:
                conn.execute("UPDATE state_attempts SET run_id=?,graph_version=?,graph_digest=?,status=?,error=NULL,updated_at=? "
                             "WHERE attempt_id=?", (run_id, row.get("graph_version"), row.get("graph_digest"),
                             "paused" if row["status"] == "paused" else "running", now(), attempt_id))
            except sqlite3.IntegrityError as exc:
                raise StateConflict("run is already assigned to an attempt") from exc
            self.store._event(conn, current["project_id"], current["node_key"], "attempt_bound",
                              {"attempt_id": attempt_id, "run_id": run_id, "graph_version": row.get("graph_version"),
                               "graph_digest": row.get("graph_digest")})
            return _public(self._attempt(conn, attempt_id))

    def _reconcile_decision(self, conn, attempt_id, attempt, row, outcome, candidate_artifact):
        """Project one engine observation onto the stored attempt, on ``conn``.

        The ONE computation behind both reconcile phases: the read phase asks it
        whether a write transaction is needed at all, and the write phase calls
        it again on that transaction's own connection so it re-reads the row it
        is about to write. It also holds every refusal, so a refusal is raised
        before — and independently of — whether a write would have followed.
        """
        current = self._attempt(conn, attempt_id)
        if current["run_id"] != row["id"]:
            raise StateConflict("attempt binding changed")
        fresh = self._pins_current(conn, current)
        status = {"pending": "running", "running": "running", "paused": "paused",
                  "completed": "candidate", "failed": "failed", "cancelled": "failed",
                  "canceled": "failed", "unknown": "unknown"}[outcome]
        # Quiescence was proved above (complete zero-alive/lost/unknown audit);
        # stale inputs change the recorded status, not that proof.
        quiescent = status in {"candidate", "failed"}
        if quiescent and not fresh:
            status = "superseded"
        if current["status"] in {"candidate", "failed", "superseded", "abandoned"} and status in ACTIVE:
            raise StateConflict("terminal attempt's run was revived; use a new attempt")
        if current["status"] == "abandoned":
            # The controller was declared gone and the slot released; the
            # engine's later word about the run is recorded as a terminal
            # observation, never as a resurrection or a candidate.
            raise StateConflict("attempt was abandoned; its run outcome is historical - use a new attempt")
        artifact = current["artifact_ref"]
        if candidate_artifact is not None and status == "candidate":
            if artifact and artifact != candidate_artifact:
                raise StateConflict("candidate artifact is immutable; create another attempt")
            artifact = candidate_artifact
        observation = {"workflow_status": row["status"],
                       "current_node": row.get("current_node"),
                       "error_reason": row.get("error_reason")}
        last = conn.execute("SELECT payload_json FROM state_events WHERE project_id=? "
                            "AND node_key=? AND event_type='attempt_observed' "
                            "AND json_extract(payload_json,'$.attempt_id')=? ORDER BY seq DESC LIMIT 1",
                            (current["project_id"], current["node_key"], attempt_id)).fetchone()
        prior = json.loads(last[0]).get("workflow_observation") if last else None
        attention_changed = status in {"paused", "unknown", "failed"} and prior != observation
        changed = current["status"] != status or artifact != current["artifact_ref"] or attention_changed
        # For an UNCHANGED quiescent attempt the write path's only possible
        # effect is settling the claims bound to this exact attempt; an
        # artifact-pending candidate stays in the wait-recovery selection and
        # is observed every second. Ask the predicate release_bound_claims
        # selects on, on this connection, so that settlement is never skipped
        # and an empty write transaction is never paid for. No claims table
        # (the subsystem is optional) means no claim can be bound.
        claims_live = False
        if quiescent and not changed and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_node_claims'").fetchone() is not None:
            claims_live = conn.execute(
                "SELECT 1 FROM state_node_claims WHERE attempt_id=? AND project_id=? "
                "AND node_key=? AND status='live'",
                (attempt_id, current["project_id"], current["node_key"])).fetchone() is not None
        return {"current": current, "status": status, "quiescent": quiescent, "fresh": fresh,
                "artifact": artifact, "observation": observation, "changed": changed,
                "claims_live": claims_live}

    def reconcile(self, attempt_id: str, sf, candidate_artifact: str | None = None,
                  actor: str | None = None) -> dict:
        """Observe a real run; never modify its graph, checkpoints or status."""
        attempt = self.get(attempt_id)
        if attempt["execution_kind"] != "skillflow":
            raise StateConflict("use the external observation adapter, not SkillFlow reconciliation")
        if not attempt["run_id"]:
            raise StateConflict("attempt has no run; recover its launch first")
        row = self._engine_row(sf, attempt["run_id"], attempt)
        if (row.get("graph_version") != attempt["graph_version"]
                or row.get("graph_digest") != attempt["graph_digest"]):
            raise StateConflict("workflow definition pin changed")
        if candidate_artifact is not None:
            artifact_ref(candidate_artifact)
        outcome = row["status"]
        if outcome in {"completed", "failed", "cancelled", "canceled"}:
            try:
                audit = sf.audit_operation_owners(attempt["run_id"])
            except Exception as exc:
                raise StateConflict(f"cannot audit operation quiescence: {type(exc).__name__}") from exc
            if (not isinstance(audit, dict) or not isinstance(audit.get("lost"), list)
                    or not isinstance(audit.get("unknown"), list) or type(audit.get("alive")) is not int
                    or audit["alive"] < 0):
                raise StateConflict("operation audit is incomplete; quiescence is unknown")
            if audit["lost"] or audit["unknown"] or audit["alive"]:
                outcome = "unknown"
        # A State wait's recovery page reconciles every in-scope attempt once a
        # second, and most of those observations change nothing. Deciding that
        # needs a read of the stored row, not a committed write on the one shared
        # sqlite, so the decision is taken under a READ transaction and a write
        # transaction is opened only when the write would have an effect: a
        # changed status/artifact, a changed attention observation, or a
        # quiescent outcome holding at least one live bound claim to settle. An
        # unchanged quiescent attempt with no live bound claim — the
        # artifact-pending candidate is the common one — writes nothing.
        with self.store.transaction() as conn:
            decision = self._reconcile_decision(conn, attempt_id, attempt, row, outcome, candidate_artifact)
        if not decision["changed"] and not decision["claims_live"]:
            return {**_public(decision["current"]), "stale_inputs": not decision["fresh"]}
        with self.store.transaction(write=True) as conn:
            # The decision above is never carried across the gap: re-read the row
            # inside this transaction exactly as reconcile always has, so the
            # race window between observing and writing does not widen.
            decision = self._reconcile_decision(conn, attempt_id, attempt, row, outcome, candidate_artifact)
            current = decision["current"]
            status, fresh, artifact = decision["status"], decision["fresh"], decision["artifact"]
            observation, quiescent = decision["observation"], decision["quiescent"]
            if decision["changed"]:
                if status != "candidate":
                    node = self.store._node(conn, current["project_id"], current["node_key"])
                    receipt = conn.execute("SELECT attempt_id FROM state_acceptances WHERE receipt_id=?",
                                           (node["verified_receipt"],)).fetchone()
                    if receipt and receipt[0] == attempt_id:
                        affected = self.store._invalidate(conn, current["project_id"], current["node_key"])
                        self.store._event(conn, current["project_id"], current["node_key"], "acceptance_invalidated",
                                          {"reason": "accepted workflow no longer has a valid candidate outcome",
                                           "invalidated": affected, "attempt_id": attempt_id})
                conn.execute("UPDATE state_attempts SET status=?,artifact_ref=?,error=?,updated_at=? WHERE attempt_id=?",
                             (status, artifact, row.get("error_reason"), now(), attempt_id))
                if status == "candidate":
                    conn.execute("UPDATE state_nodes SET status='CANDIDATE',updated_at=? "
                                 "WHERE project_id=? AND node_key=? AND status!='VERIFIED'",
                                 (now(), current["project_id"], current["node_key"]))
                self.store._event(conn, current["project_id"], current["node_key"], "attempt_observed",
                                  {"attempt_id": attempt_id, "status": status, "artifact_ref": artifact,
                                   "stale_inputs": not fresh, "workflow_observation": observation})
            if quiescent:
                # Complete zero-alive/lost/unknown quiescence was proved above, and the
                # revival/abandon guards have passed: settle only this attempt's claims.
                release_bound_claims(self.store, conn, current, actor or "workflow-reconcile", status)
            return {**_public(self._attempt(conn, attempt_id)), "stale_inputs": not fresh}

    def _eligible_candidate(self, conn, attempt):
        if attempt["execution_kind"] == "external":
            report = conn.execute("SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?",
                                  (attempt["attempt_id"], attempt["terminal_observation_id"])).fetchone()
            if (not report or report["status"] != "candidate" or not report["quiescent"]
                    or report["artifact_ref"] != attempt["artifact_ref"] or report["artifact_kind"] != attempt["artifact_kind"]):
                raise StateConflict("external candidate lacks a complete scoped quiescent observation")
            retained = conn.execute(
                "SELECT report_bytes,retained_ref FROM state_external_report_blobs "
                "WHERE report_sha256=?", (report["report_sha256"],)).fetchone()
            report_bytes = bytes(retained["report_bytes"] if retained else b"")
            if (not report_bytes
                    or hashlib.sha256(report_bytes).hexdigest() != report["report_sha256"]
                    or retained["retained_ref"] != report["report_ref"]):
                raise StateConflict("external candidate lacks immutable validated report bytes")
        if attempt["status"] != "candidate" or not attempt["artifact_ref"]:
            raise StateConflict("a completed candidate with a pinned artifact is required")
        if not self._pins_current(conn, attempt):
            raise StateConflict("candidate inputs are stale; re-run/re-validate against current dependencies")
        latest = conn.execute("SELECT attempt_id FROM state_attempts WHERE project_id=? AND node_key=? ORDER BY seq DESC LIMIT 1",
                              (attempt["project_id"], attempt["node_key"])).fetchone()
        if not latest or latest[0] != attempt["attempt_id"]:
            raise StateConflict("a newer attempt supersedes this candidate")

    def _eligible_failed_evidence(self, conn, attempt, artifact, sf=None):
        """Validate diagnostic scope without turning failure into a candidate."""
        if attempt["status"] != "failed":
            raise StateConflict("a completed candidate with a pinned artifact is required")
        if attempt["execution_kind"] == "skillflow":
            if sf is None or not attempt["run_id"]:
                raise StateConflict("failed workflow evidence requires its bound execution runtime")
            row = self._engine_row(sf, attempt["run_id"], attempt)
            if (row["status"] != "failed"
                    or row["graph_version"] != attempt["graph_version"]
                    or row["graph_digest"] != attempt["graph_digest"]):
                raise StateConflict("failed workflow outcome or definition pin changed")
            try:
                audit = sf.audit_operation_owners(attempt["run_id"])
            except Exception as exc:
                raise StateConflict("cannot confirm failed workflow operation quiescence") from exc
            if (not isinstance(audit, dict) or audit.get("lost") != []
                    or audit.get("unknown") != [] or type(audit.get("alive")) is not int
                    or audit["alive"] != 0):
                raise StateConflict("failed workflow has unretired or unknown operations")
        elif attempt["execution_kind"] == "external":
            report = conn.execute(
                "SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?",
                (attempt["attempt_id"], attempt["terminal_observation_id"]),
            ).fetchone()
            owner = conn.execute(
                "SELECT status,settled_at FROM state_external_owners WHERE attempt_id=?",
                (attempt["attempt_id"],),
            ).fetchone()
            if (not report or report["status"] != "failed"
                    or report["resulting_status"] != "failed" or not report["quiescent"]
                    or not owner or owner["status"] != "settled" or not owner["settled_at"]):
                raise StateConflict(
                    "failed external attempt lacks a complete scoped quiescent observation")
            retained = conn.execute(
                "SELECT report_bytes,retained_ref FROM state_external_report_blobs "
                "WHERE report_sha256=?", (report["report_sha256"],),
            ).fetchone()
            report_bytes = bytes(retained["report_bytes"] if retained else b"")
            if (not report_bytes
                    or hashlib.sha256(report_bytes).hexdigest() != report["report_sha256"]
                    or retained["retained_ref"] != report["report_ref"]):
                raise StateConflict(
                    "failed external attempt lacks immutable validated report bytes")
        else:
            raise StateConflict("unsupported failed attempt execution kind")
        if not self._pins_current(conn, attempt):
            raise StateConflict(
                "failed attempt inputs are stale; evidence must match the current contract")
        latest = conn.execute(
            "SELECT attempt_id FROM state_attempts WHERE project_id=? AND node_key=? "
            "ORDER BY seq DESC LIMIT 1",
            (attempt["project_id"], attempt["node_key"]),
        ).fetchone()
        if not latest or latest[0] != attempt["attempt_id"]:
            raise StateConflict("a newer attempt supersedes this failed attempt")
        scoped = attempt["artifact_ref"]
        if not scoped:
            row = conn.execute(
                "SELECT artifact_ref FROM state_evidence WHERE attempt_id=? "
                "ORDER BY seq LIMIT 1", (attempt["attempt_id"],),
            ).fetchone()
            scoped = row["artifact_ref"] if row else None
        if scoped and scoped != artifact:
            raise StateConflict(
                "failed-attempt criterion evidence must describe the same artifact")

    def record_evidence(self, attempt_id: str, evidence_id: str, criterion_id: str, verdict: str,
                        artifact: str, report_ref: str, report_sha256: str, reviewer: str,
                        detail: str = "", *, report_bytes: bytes | None = None,
                        director_identity: str | None = None, sf=None) -> dict:
        """Append a scoped verifier attestation, never infer it from agent prose."""
        director_identity = evidence_director_identity(director_identity)
        key(evidence_id, "evidence id")
        key(criterion_id, "criterion id")
        artifact_ref(artifact)
        if not isinstance(verdict, str) or verdict not in {"pass", "fail", "skip"}:
            raise StateGraphError("verdict must be pass, fail or skip")
        if not isinstance(report_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", report_sha256):
            raise StateGraphError("report_sha256 must pin the complete report bytes")
        report_ref = text(report_ref, "report reference", 2000)
        reviewer = text(reviewer, "verifier identity", 300)
        if not isinstance(detail, str) or len(detail) > 8000:
            raise StateGraphError("evidence detail must be bounded text")
        payload = {"attempt_id": attempt_id, "criterion_id": criterion_id, "verdict": verdict, "artifact_ref": artifact,
                   "report_ref": report_ref, "report_sha256": report_sha256, "reviewer": reviewer, "detail": detail}
        # Keep legacy hashes stable when optional attribution is absent.
        if director_identity is not None:
            payload["director_identity"] = director_identity
        payload_hash = digest(payload)
        with self.store.transaction(write=True) as conn:
            attempt = self._attempt(conn, attempt_id)
            prior = conn.execute("SELECT * FROM state_evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
            if prior:
                if prior["payload_hash"] != payload_hash:
                    raise StateConflict("evidence id already used with different content")
                if report_bytes is not None:
                    from core.state_report_integrity import store_report_blob
                    store_report_blob(conn, report_ref, report_sha256, report_bytes)
                return dict(prior)
            failed_attempt = attempt["status"] == "failed"
            if failed_attempt:
                if verdict not in {"pass", "fail"}:
                    raise StateGraphError(
                        "failed-attempt criterion evidence verdict must be pass or fail")
                self._eligible_failed_evidence(conn, attempt, artifact, sf)
                duplicate = conn.execute(
                    "SELECT evidence_id FROM state_evidence WHERE attempt_id=? AND criterion_id=? LIMIT 1",
                    (attempt_id, criterion_id),
                ).fetchone()
                if duplicate:
                    raise StateConflict(
                        "failed attempt already has evidence for this criterion; exactly one row is permitted")
            else:
                self._eligible_candidate(conn, attempt)
                if attempt["artifact_ref"] != artifact:
                    raise StateConflict("evidence describes a different artifact")
            candidate_report = conn.execute(
                "SELECT attempt_id,observation_id FROM state_external_observations "
                "WHERE report_sha256=? LIMIT 1", (report_sha256,)).fetchone()
            if candidate_report:
                raise StateConflict(
                    "verifier evidence must have a report independent of every external "
                    "candidate observation; produce a fresh review report")
            if report_bytes is not None:
                from core.state_report_integrity import store_report_blob
                store_report_blob(conn, report_ref, report_sha256, report_bytes)
            ctx = json.loads(attempt["context_json"])
            checks = {c["id"]: c for c in ctx["acceptance"]}
            if criterion_id not in checks:
                raise StateGraphError("evidence criterion is not in the pinned acceptance contract")
            conn.execute("INSERT INTO state_evidence(evidence_id,attempt_id,criterion_id,kind,verdict,artifact_ref,"
                         "report_ref,report_sha256,reviewer,detail,payload_hash,created_at,director_identity) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (evidence_id, attempt_id, criterion_id, checks[criterion_id]["kind"], verdict, artifact,
                          report_ref, report_sha256, reviewer, detail, payload_hash, now(), director_identity))
            node = self.store._node(conn, attempt["project_id"], attempt["node_key"])
            if node["verified_receipt"] and not failed_attempt:
                affected = self.store._invalidate(conn, attempt["project_id"], attempt["node_key"])
                self.store._event(conn, attempt["project_id"], attempt["node_key"], "acceptance_invalidated",
                                  {"reason": "new evidence supersedes an accepted observation", "invalidated": affected})
            self.store._event(conn, attempt["project_id"], attempt["node_key"], "evidence_recorded", payload | {"evidence_id": evidence_id, "actor": reviewer})
            return dict(conn.execute("SELECT * FROM state_evidence WHERE evidence_id=?", (evidence_id,)).fetchone())

    def verify(self, project_id: str, node_key: str, expected_revision: int,
               attempt_id: str, reviewer: str, *, require_report_bytes: bool = False) -> dict:
        integer(expected_revision, "expected_revision", 1)
        reviewer = text(reviewer, "acceptance reviewer", 300)
        with self.store.transaction(write=True) as conn:
            node = self.store._node(conn, project_id, node_key)
            attempt = self._attempt(conn, attempt_id)
            if (attempt["project_id"] != project_id or attempt["node_key"] != node_key
                    or node["revision"] != expected_revision):
                raise StateConflict("acceptance target or revision mismatch")
            self._eligible_candidate(conn, attempt)
            latest = {r["criterion_id"]: dict(r) for r in conn.execute(
                "SELECT * FROM state_evidence WHERE attempt_id=? ORDER BY seq", (attempt_id,))}
            required = json.loads(node["contract_json"])
            failed = [c["id"] for c in required if c["id"] not in latest or latest[c["id"]]["verdict"] != "pass"]
            if failed:
                raise StateConflict("missing/failed/skipped acceptance evidence: " + ", ".join(failed))
            if require_report_bytes:
                for evidence in latest.values():
                    retained = conn.execute(
                        "SELECT report_bytes,retained_ref FROM state_external_report_blobs "
                        "WHERE report_sha256=?", (evidence["report_sha256"],),
                    ).fetchone()
                    report_bytes = bytes(retained["report_bytes"] if retained else b"")
                    if (not report_bytes
                            or hashlib.sha256(report_bytes).hexdigest() != evidence["report_sha256"]
                            or retained["retained_ref"] != evidence["report_ref"]):
                        raise StateConflict("acceptance evidence lacks immutable validated report bytes")
            evidence_ids = canonical([latest[c["id"]]["evidence_id"] for c in required])
            if node["verified_receipt"]:
                receipt = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?", (node["verified_receipt"],)).fetchone()
                if receipt and receipt["attempt_id"] == attempt_id and receipt["evidence_ids"] == evidence_ids:
                    return dict(receipt)
                raise StateConflict("different acceptance already exists; revise or record correcting evidence first")
            rid = "receipt-" + uuid.uuid4().hex
            provenance = {"execution_kind": attempt["execution_kind"]}
            context = json.loads(attempt["context_json"])
            if "design_context" in context:
                design = context["design_context"]
                provenance["design"] = {"baseline_id": design["baseline_id"],
                                        "manifest_hash": design["manifest_hash"],
                                        "binding_snapshot_hash": context["binding_snapshot_hash"]}
            if attempt["execution_kind"] == "external":
                observation = conn.execute("SELECT * FROM state_external_observations WHERE attempt_id=? AND observation_id=?",
                                           (attempt_id, attempt["terminal_observation_id"])).fetchone()
                provenance.update(harness=attempt["harness"], external_id=attempt["external_id"],
                                  reporting_actor=attempt["reporting_actor"], artifact_kind=attempt["artifact_kind"],
                                  context_hash=digest(json.loads(attempt["context_json"])),
                                  observation_id=observation["observation_id"], report_ref=observation["report_ref"],
                                  report_sha256=observation["report_sha256"], quiescent=True)
            else:
                provenance.update(run_id=attempt["run_id"], workflow=attempt["workflow"],
                                  graph_version=attempt["graph_version"], graph_digest=attempt["graph_digest"])
            # P4 §7.2: advisory only; None (project off) leaves the receipt untouched.
            from core.state_review_independence import review_marking
            marking = review_marking(conn, attempt, latest, required)
            if marking is not None:
                provenance.update(marking)
            conn.execute("INSERT INTO state_acceptances(receipt_id,project_id,node_key,node_revision,attempt_id,"
                         "artifact_ref,contract_hash,dependency_snapshot,evidence_ids,reviewer,created_at,provenance_json) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (rid, project_id, node_key, expected_revision, attempt_id, attempt["artifact_ref"],
                          node["contract_hash"], attempt["dependency_snapshot"], evidence_ids, reviewer, now(), canonical(provenance)))
            conn.execute("UPDATE state_nodes SET status='VERIFIED',verified_receipt=?,updated_at=? "
                         "WHERE project_id=? AND node_key=?", (rid, now(), project_id, node_key))
            self.store._event(conn, project_id, node_key, "node_verified",
                              {"receipt_id": rid, "attempt_id": attempt_id, "revision": expected_revision,
                               "artifact_ref": attempt["artifact_ref"], "reviewer": reviewer})
            receipt = dict(conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?", (rid,)).fetchone())
            if node.get("issue_id"):
                # An issue work item's acceptance IS the fix of its issue.
                from core.state_issues import StateIssues
                StateIssues.resolve_fixed_by_work_item(self.store, conn, node, receipt, reviewer)
            return receipt

    def evidence(self, attempt_id: str) -> list[dict]:
        with self.store.transaction() as conn:
            self._attempt(conn, attempt_id)
            return [dict(r) for r in conn.execute("SELECT * FROM state_evidence WHERE attempt_id=? ORDER BY seq", (attempt_id,))]

    # What one receipt's evidence row says. Identifiers and verdicts only: the
    # report body itself (`detail`, retained bytes) is never part of this read.
    RECEIPT_EVIDENCE = ("evidence_id", "criterion_id", "kind", "verdict", "artifact_ref",
                        "report_sha256")

    def receipt(self, project_id: str, receipt_id: str) -> dict:
        """The acceptance a published receipt_id names, for the project holding it.

        A receipt is the HANDLE a caller is given for one acceptance (a public
        transport publishes that id, never the attempt it came from), so it must
        also be a handle they can dereference. Reading it back through the NODE
        cannot do that: accepting a later revision CLEARS
        ``state_nodes.verified_receipt``, and the node then names no earlier
        acceptance at all. The receipt row is append-only and immutable, so this
        reads it by its own identity.

        ``project_id`` SCOPES the answer. A receipt that exists in another
        project and a receipt that does not exist get the SAME refusal, so this
        is never an oracle for another project's receipts and never returns
        another project's facts. The evidence returned is exactly what the
        receipt attests (its own ``evidence_ids``, in contract order, pinned
        when it was issued) — not whatever was recorded against the attempt
        afterwards.
        """
        project_id = key(project_id, "project_id")
        receipt_id = key(receipt_id, "receipt id")
        missing = StateNotFound(
            f"acceptance receipt {receipt_id!r} not found in project {project_id!r}")
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=? AND project_id=?",
                               (receipt_id, project_id)).fetchone()
            if row is None:
                raise missing
            recorded = conn.execute("SELECT * FROM state_evidence WHERE attempt_id=? ORDER BY seq",
                                    (row["attempt_id"],)).fetchall()
            by_id = {r["evidence_id"]: r for r in recorded}
            evidence = []
            for evidence_id in json.loads(row["evidence_ids"]):
                found = by_id.get(evidence_id)
                if found is None:
                    raise StateNotFound(
                        f"acceptance receipt {receipt_id!r} names evidence {evidence_id!r} that does not exist")
                evidence.append({name: found[name] for name in self.RECEIPT_EVIDENCE})
            receipt = {"receipt_id": row["receipt_id"], "project_id": row["project_id"],
                       "node_key": row["node_key"], "node_revision": row["node_revision"],
                       "attempt_id": row["attempt_id"], "artifact_ref": row["artifact_ref"],
                       "contract_hash": row["contract_hash"], "reviewer": row["reviewer"],
                       "created_at": row["created_at"], "evidence": evidence}
        return receipt
