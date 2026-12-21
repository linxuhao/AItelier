"""Private project-level queries and migration safeguards for the State DAG.

Reference links never adopt a run, claim its output, or certify a goal. Holds
prevent *new* dispatch; they do not pretend to cancel an already admitted run.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from core.state_graph import (
    ARCHIVED_PROJECT_SQL, CLOSED_STATUSES, StateConflict, StateGraphError, digest, integer, key, now,
    ready_action_counts, text,
)
from core.state_metadata import node_hold, project_policy

ATTEMPT_COLUMNS = ("seq", "attempt_id", "project_id", "node_key", "node_revision", "workflow",
                   "execution_project_id", "run_id", "status", "artifact_ref", "created_at", "updated_at",
                   "execution_kind", "harness", "external_id", "reporting_actor", "observation_version", "artifact_kind",
                   "owner_driver_id", "owner_fence", "lease_expires_at")
COMPACT_ATTEMPT_COLUMNS = ("attempt_id", "status", "execution_kind", "run_id", "artifact_ref",
                           "reporting_actor", "updated_at", "owner_driver_id", "lease_state")
COMPACT_HOLD_REASON_CHARS = 300
COMPACT_BLOCKED_BY_LIMIT = 10
SUMMARY_ISSUE_WORK_LIMIT = 50
VALID_NODE_STATUSES = frozenset({"OPEN", "CANDIDATE", "VERIFIED", "SUPERSEDED"})
VALID_NODE_FACETS = frozenset({"design", "contract", "test", "content", "integration"})


def _node_updated_at(entry: dict) -> str:
    attempt = entry.get("latest_attempt")
    if isinstance(attempt, dict) and attempt.get("updated_at"):
        return str(attempt["updated_at"])
    hold = entry.get("node_hold")
    if isinstance(hold, dict) and hold.get("updated_at"):
        return str(hold["updated_at"])
    return ""


def _compact_node_entry(entry: dict) -> dict:
    """Bounded per-node view for large projects: drops redundant hold/attempt columns."""
    out = {
        "node_key": entry["node_key"],
        "revision": entry["revision"],
        "status": entry["status"],
        "priority": entry["priority"],
        "readiness": entry["readiness"],
        "next_action": entry["next_action"],
        "facet": entry.get("facet"),
        "title": entry["title"],
        "domain": entry["domain"],
        "criteria_count": entry["criteria_count"],
        "attempt_count": entry["attempt_count"],
        "open_issue_count": entry["open_issue_count"],
    }
    if "issue_id" in entry:
        out["issue_id"] = entry["issue_id"]
    blocked = entry.get("blocked_by") or []
    if blocked:
        out["blocked_by"] = blocked[:COMPACT_BLOCKED_BY_LIMIT]
        if len(blocked) > COMPACT_BLOCKED_BY_LIMIT:
            out["blocked_by_total"] = len(blocked)
    hold = entry.get("hold")
    if isinstance(hold, dict):
        reason = str(hold.get("reason") or "")
        compact_hold = {
            "scope": hold.get("scope"),
            "held": True,
            "reason": reason[:COMPACT_HOLD_REASON_CHARS],
            "updated_at": hold.get("updated_at"),
        }
        if len(reason) > COMPACT_HOLD_REASON_CHARS:
            compact_hold["reason_truncated"] = True
            compact_hold["reason_chars"] = len(reason)
        out["hold"] = compact_hold
    attempt = entry.get("latest_attempt")
    if isinstance(attempt, dict):
        out["latest_attempt"] = {k: attempt.get(k) for k in COMPACT_ATTEMPT_COLUMNS}
    evidence = entry.get("latest_evidence")
    if evidence:
        out["latest_evidence"] = evidence
    claims = entry.get("claims")
    if claims:
        out["claims"] = [
            {k: c.get(k) for k in ("claim_id", "purpose", "driver_id", "subagent", "lease_state", "lease_expires_at")}
            for c in claims
        ]
    return out


def _recent_closed_entry(entry: dict) -> dict:
    return {
        "node_key": entry["node_key"],
        "title": entry["title"],
        "status": entry["status"],
        "facet": entry.get("facet"),
        "domain": entry["domain"],
        "updated_at": _node_updated_at(entry) or None,
    }


def _domain_counts(nodes: list[dict]) -> dict[str, dict[str, int]]:
    domains: dict[str, Counter] = {}
    for n in nodes:
        bucket = domains.setdefault(n["domain"], Counter())
        bucket["total"] += 1
        bucket[n["status"]] += 1
    return {name: dict(domains[name]) for name in sorted(domains)}


class StatePortfolio:
    def __init__(self, store, actor="authorized-state-operator", service=None):
        # The owning StateService, so the catalog can consult the caller's
        # DECLARED trust level. Fail closed: with no service attached the caller
        # is treated as anonymous.
        self.store, self.actor, self.service = store, actor, service

    def source_binding(self, project_id):
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            row = conn.execute("SELECT * FROM state_source_bindings WHERE project_id=?", (project_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _source(conn, project):
        row = conn.execute("SELECT * FROM state_source_bindings WHERE project_id=?", (project["project_id"],)).fetchone()
        if row:
            return {**dict(row), "kind": "stable_binding"}
        legacy_id = project["source_project_id"]
        legacy = conn.execute("SELECT repo_path FROM runs WHERE project_id=?", (legacy_id,)).fetchone() if legacy_id else None
        return {"kind": "legacy_binding" if legacy_id else "none", "source_project_id": legacy_id,
                "repo_path": legacy[0] if legacy else None, "common_dir": None, "revision": 0}

    def bind_source(self, project_id, repo_path, common_dir, expected_revision):
        """Inputs were checked by the service. Cannot retarget any past attempt."""
        integer(expected_revision, "expected_revision", 0)
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            prior = conn.execute("SELECT * FROM state_source_bindings WHERE project_id=?", (project_id,)).fetchone()
            actual = prior["revision"] if prior else 0
            if actual != expected_revision:
                raise StateConflict("source binding revision changed")
            if conn.execute("SELECT 1 FROM state_attempts WHERE project_id=? LIMIT 1", (project_id,)).fetchone():
                raise StateConflict("source bindings cannot be retargeted after attempts exist; preserve old provenance")
            conn.execute("INSERT INTO state_source_bindings VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "revision=excluded.revision,repo_path=excluded.repo_path,common_dir=excluded.common_dir,"
                         "actor=excluded.actor,updated_at=excluded.updated_at",
                         (project_id, actual + 1, repo_path, common_dir, self.actor, now()))
            self.store._event(conn, project_id, None, "source_bound", {"revision": actual + 1,
                              "repo_path": repo_path, "common_dir": common_dir, "actor": self.actor})
            return dict(conn.execute("SELECT * FROM state_source_bindings WHERE project_id=?", (project_id,)).fetchone())

    def _require_admin(self, action):
        """The owner door, with the SAME mechanism as `retire_context_run_protection`.

        Owner (an allowlisted Access email) or an `is_admin` driver, derived once
        per request from the raw credential by `api.authz.request_identity` and
        carried on the service (`api/state_graph_routers.authenticated_is_admin`),
        plus the trusted read level that same credential carries. A driver
        credential without `is_admin` is REFUSED by name - never a silent no-op -
        so a director cannot hide another project from its owner. Fail closed: an
        object that never declared `is_admin` is not an admin.
        """
        from core.state_claims import ClaimError
        if (getattr(self.service, "is_admin", False) is not True
                or getattr(self.service, "project_read_trusted", False) is not True):
            raise ClaimError("admin_required", f"only an authenticated admin may {action}")

    def archive_project(self, project_id, reason=None):
        """Hide ONE project from the owner's project list. Nothing is deleted.

        The write itself is `StateGraphStore.set_project_archive` (it owns the
        access row); this method is the owner door in front of it. Archiving says
        nothing about dispatch, visibility, nodes, attempts, evidence or history,
        so every one of those keeps working unchanged.
        """
        self._require_admin("archive_project")
        return self.store.set_project_archive(
            project_id, True, self.actor, "" if reason is None else text(reason, "archive reason", 4000))

    def unarchive_project(self, project_id, reason=None):
        """Reverse `archive_project`: the project is listed again, unchanged."""
        self._require_admin("unarchive_project")
        return self.store.set_project_archive(
            project_id, False, self.actor, "" if reason is None else text(reason, "archive reason", 4000))

    def set_dispatch(self, project_id, dispatch, expected_revision, reason):
        if not isinstance(dispatch, str) or dispatch not in {"active", "hold", "archive"}:
            raise StateGraphError("dispatch must be active, hold or archive")
        integer(expected_revision, "expected_revision", 0)
        reason = text(reason, "dispatch reason", 4000)
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            old = project_policy(conn, project_id)
            if old["revision"] != expected_revision:
                raise StateConflict("project policy revision changed")
            conn.execute("INSERT INTO state_project_policy(project_id,revision,dispatch,reason,actor,updated_at) "
                         "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "revision=excluded.revision,dispatch=excluded.dispatch,reason=excluded.reason,"
                         "actor=excluded.actor,updated_at=excluded.updated_at",
                         (project_id, expected_revision + 1, dispatch, reason, self.actor, now()))
            self.store._event(conn, project_id, None, "dispatch_policy_changed",
                              {"dispatch": dispatch, "reason": reason, "revision": expected_revision + 1, "actor": self.actor})
            return project_policy(conn, project_id)

    def set_claim_enforcement(self, project_id, claim_enforcement, expected_revision, reason):
        """Owner/admin switch that turns recorded claims into refusals (P3, §7.3).

        Owner decision 2026-10-09: enforcement sits behind its OWN switch, default
        off, so recorded claims alone never refuse anything.
        """
        if not getattr(self.service, "is_admin", False):
            from core.state_claims import ClaimError
            raise ClaimError("admin_required", "only the owner or an admin driver changes claim_enforcement")
        if not isinstance(claim_enforcement, str) or claim_enforcement not in {"off", "on"}:
            raise StateGraphError("claim_enforcement must be off or on")
        integer(expected_revision, "expected_revision", 0)
        reason = text(reason, "claim_enforcement reason", 4000)
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            old = project_policy(conn, project_id)
            if old["revision"] != expected_revision:
                raise StateConflict("project policy revision changed")
            conn.execute("INSERT INTO state_project_policy(project_id,revision,dispatch,reason,actor,updated_at) "
                         "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "revision=excluded.revision,reason=excluded.reason,"
                         "actor=excluded.actor,updated_at=excluded.updated_at",
                         (project_id, expected_revision + 1, old["dispatch"], reason, self.actor, now()))
            conn.execute("INSERT INTO state_project_enforcement(project_id,claim_enforcement,reason,actor,updated_at) "
                         "VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "claim_enforcement=excluded.claim_enforcement,reason=excluded.reason,actor=excluded.actor,"
                         "updated_at=excluded.updated_at", (project_id, claim_enforcement, reason, self.actor, now()))
            self.store._event(conn, project_id, None, "claim_enforcement_policy_changed",
                              {"claim_enforcement": claim_enforcement, "reason": reason,
                               "revision": expected_revision + 1, "actor": self.actor})
            return project_policy(conn, project_id)

    def set_review_independence(self, project_id, review_independence, expected_revision, reason):
        """Owner/admin switch for advisory review-independence marking (P4, §7.2).

        off (default): verify_node and its receipt are exactly as before.
        advisory: verify_node still succeeds; a review criterion whose latest
        evidence came from the attempt's current or former owner marks the
        receipt provenance self_reviewed=true, counted by project_overview.
        There is no `required` mode.
        """
        from core.state_claims import ClaimError
        if not getattr(self.service, "is_admin", False):
            raise ClaimError("admin_required", "only the owner or an admin driver changes review_independence")
        if not isinstance(review_independence, str) or review_independence not in {"off", "advisory"}:
            raise StateGraphError("review_independence must be off or advisory")
        integer(expected_revision, "expected_revision", 0)
        reason = text(reason, "review_independence reason", 4000)
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            old = project_policy(conn, project_id)
            if old["revision"] != expected_revision:
                raise StateConflict("project policy revision changed")
            conn.execute("INSERT INTO state_project_policy(project_id,revision,dispatch,reason,actor,updated_at) "
                         "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "revision=excluded.revision,reason=excluded.reason,"
                         "actor=excluded.actor,updated_at=excluded.updated_at",
                         (project_id, expected_revision + 1, old["dispatch"], reason, self.actor, now()))
            conn.execute("INSERT INTO state_project_enforcement(project_id,claim_enforcement,reason,actor,updated_at,"
                         "review_independence) VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                         "review_independence=excluded.review_independence,reason=excluded.reason,"
                         "actor=excluded.actor,updated_at=excluded.updated_at",
                         (project_id, old.get("claim_enforcement", "off"), reason, self.actor, now(),
                          review_independence))
            self.store._event(conn, project_id, None, "review_independence_policy_changed",
                              {"review_independence": review_independence, "reason": reason,
                               "revision": expected_revision + 1, "actor": self.actor})
            return project_policy(conn, project_id)

    def _hold(self, conn, project_id, node_key, held, expected_revision, reason):
        self.store._node(conn, project_id, node_key)
        if type(held) is not bool:
            raise StateGraphError("held must be a boolean")
        integer(expected_revision, "expected_revision", 0)
        reason = text(reason, "hold reason", 4000)
        old = node_hold(conn, project_id, node_key)
        if old["revision"] != expected_revision:
            raise StateConflict("node hold revision changed")
        conn.execute("INSERT INTO state_node_holds VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id,node_key) DO UPDATE SET "
                     "revision=excluded.revision,held=excluded.held,reason=excluded.reason,actor=excluded.actor,updated_at=excluded.updated_at",
                     (project_id, node_key, expected_revision + 1, int(held), reason, self.actor, now()))
        self.store._event(conn, project_id, node_key, "node_hold_changed",
                          {"held": held, "reason": reason, "revision": expected_revision + 1, "actor": self.actor})
        return node_hold(conn, project_id, node_key)

    def set_hold(self, project_id, node_key, held, expected_revision, reason):
        with self.store.transaction(write=True) as conn:
            return self._hold(conn, project_id, node_key, held, expected_revision, reason)

    def add_reference(self, project_id, node_key, reference_id, kind, ref, label, provenance_actor,
                      observed_status="historical", artifact_ref=None, report_sha256=None, protect=False):
        key(reference_id, "reference id")
        if not isinstance(kind, str) or kind not in {"run", "commit", "report", "note"}:
            raise StateGraphError("reference kind must be run, commit, report or note")
        ref = text(ref, "reference", 2000)
        label = text(label, "reference label", 2000)
        provenance_actor = text(provenance_actor, "provenance actor", 300)
        observed_status = text(observed_status, "observed status", 100)
        if type(protect) is not bool:
            raise StateGraphError("protect must be a boolean")
        for value, name, length in [(artifact_ref, "artifact_ref", (40, 64)), (report_sha256, "report_sha256", (64,))]:
            if value is not None and (not isinstance(value, str) or len(value) not in length or any(c not in "0123456789abcdef" for c in value)):
                raise StateGraphError(f"{name} must be an exact lowercase digest")
        payload = dict(node_key=node_key, kind=kind, ref=ref, label=label, provenance_actor=provenance_actor,
                       observed_status=observed_status, artifact_ref=artifact_ref, report_sha256=report_sha256, protection=int(protect))
        fingerprint = digest(payload)
        with self.store.transaction(write=True) as conn:
            node = self.store._node(conn, project_id, node_key)
            previous = conn.execute("SELECT * FROM state_history_links WHERE project_id=? AND reference_id=?", (project_id, reference_id)).fetchone()
            if previous:
                if previous["payload_hash"] != fingerprint:
                    raise StateConflict("reference id already records different history; append a new correction")
                return dict(previous)
            conn.execute("INSERT INTO state_history_links VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (project_id, reference_id, node_key, kind, ref, label, observed_status, artifact_ref,
                          report_sha256, provenance_actor, self.actor, node["revision"], int(protect), fingerprint, now()))
            if protect:
                hold = node_hold(conn, project_id, node_key)
                self._hold(conn, project_id, node_key, True, hold["revision"], "Existing external work: " + label)
            self.store._event(conn, project_id, node_key, "historical_reference_added", payload | {"reference_id": reference_id, "acceptance": False})
            return dict(conn.execute("SELECT * FROM state_history_links WHERE project_id=? AND reference_id=?", (project_id, reference_id)).fetchone())

    def retire_context_run_protection(self, project_id, node_key, reference_id, run_id,
                                      expected_revision, expected_payload_hash, request_key, reason):
        """Admin-only append-only correction of a provably foreign contextual protection."""
        from core.state_claims import ClaimError
        if (getattr(self.service, "is_admin", False) is not True
                or getattr(self.service, "project_read_trusted", False) is not True):
            raise ClaimError("admin_required", "only an authenticated admin retires context run protection")
        for value, name in ((project_id, "project_id"), (node_key, "node_key"),
                            (reference_id, "reference_id"), (run_id, "run_id"),
                            (request_key, "request_key")):
            key(value, name)
        integer(expected_revision, "expected_revision", 1)
        if (not isinstance(expected_payload_hash, str) or len(expected_payload_hash) != 64
                or any(c not in "0123456789abcdef" for c in expected_payload_hash)):
            raise StateGraphError("expected_payload_hash must be an exact lowercase sha256")
        reason = text(reason, "retirement reason", 4000)
        request_hash = digest(dict(project_id=project_id, node_key=node_key, reference_id=reference_id,
                                  run_id=run_id, expected_revision=expected_revision,
                                  expected_payload_hash=expected_payload_hash, reason=reason, actor=self.actor))
        with self.store.transaction(write=True) as conn:
            prior = conn.execute("SELECT * FROM state_context_run_protection_retirements "
                                 "WHERE project_id=? AND request_key=?", (project_id, request_key)).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise StateConflict("retirement request key already records a different correction")
                # A retry acknowledges the immutable earlier write, even after node revision changes.
                return dict(prior) | {"effective_protection": 0}
            node = self.store._node(conn, project_id, node_key)
            if node["revision"] != expected_revision:
                raise StateConflict("node revision changed")
            reference = conn.execute("SELECT * FROM state_history_links WHERE project_id=? AND reference_id=?",
                                     (project_id, reference_id)).fetchone()
            if (not reference or reference["node_key"] != node_key or reference["ref"] != run_id
                    or reference["kind"] != "run" or reference["protection"] != 1):
                raise StateConflict("correction requires this node's exact protected run reference")
            if reference["payload_hash"] != expected_payload_hash:
                raise StateConflict("reference payload hash changed")
            if conn.execute("SELECT 1 FROM state_context_run_protection_retirements "
                            "WHERE project_id=? AND reference_id=?", (project_id, reference_id)).fetchone():
                raise StateConflict("reference protection already retired by a different request")
            # Only bind_run's persisted State execution identity proves ownership.
            # History links, caller labels and legacy execution-project aliases cannot.
            bindings = conn.execute("SELECT attempt_id,project_id,execution_project_id,workflow,execution_kind "
                                    "FROM state_attempts WHERE run_id=?", (run_id,)).fetchall()
            if (len(bindings) != 1 or bindings[0]["execution_kind"] != "skillflow"
                    or not bindings[0]["execution_project_id"] or not bindings[0]["workflow"]
                    or bindings[0]["project_id"] == project_id):
                raise StateConflict("run lacks an unambiguous binding wholly to another State project")
            binding = bindings[0]
            values = (project_id, reference_id, node_key, expected_revision, expected_payload_hash,
                      run_id, binding["project_id"], binding["attempt_id"], binding["execution_project_id"],
                      request_key, request_hash, self.actor, reason, now())
            conn.execute("INSERT INTO state_context_run_protection_retirements VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         values)
            result = dict(conn.execute("SELECT * FROM state_context_run_protection_retirements "
                                      "WHERE project_id=? AND reference_id=?", (project_id, reference_id)).fetchone())
            self.store._event(conn, project_id, node_key, "context_run_protection_retired", result)
            return result | {"effective_protection": 0}

    def references(self, project_id, node_key=None, after="", limit=100):
        integer(limit, "limit", 1, 200)
        if after:
            key(after, "after")
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            where, params = "project_id=? AND reference_id>?", [project_id, after]
            if node_key is not None:
                self.store._node(conn, project_id, node_key)
                where += " AND node_key=?"
                params.append(node_key)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM state_history_links WHERE {where} ORDER BY reference_id LIMIT ?", (*params, limit + 1))]
            for row in rows[:limit]:
                retired = conn.execute("SELECT reference_id FROM state_context_run_protection_retirements "
                                       "WHERE project_id=? AND reference_id=? AND original_payload_hash=?",
                                       (project_id, row["reference_id"], row["payload_hash"])).fetchone()
                row["effective_protection"] = int(bool(row["protection"]) and not retired)
                row["protection_retired"] = bool(retired)
                if getattr(self.service, "project_read_trusted", False) is True:
                    audit = conn.execute("SELECT * FROM state_context_run_protection_retirements "
                                         "WHERE project_id=? AND reference_id=?",
                                         (project_id, row["reference_id"])).fetchone()
                    row["protection_retirement"] = dict(audit) if audit else None
            return {"references": rows[:limit], "next_after": rows[limit - 1]["reference_id"] if len(rows) > limit else None}

    def projects(self, repo_path=None, after="", limit=100, include_archived=False):
        """The paged project catalog, filtered by the caller's OWN visibility rules.

        `include_archived` is the owner asking for the rows the archive hid: the
        trusted page then returns them AND carries each row's archive fact
        (`archived`, literally true or false) so a caller can tell a hidden
        listing from a live one without another read. It changes nothing for the
        anonymous caller, whose page is the same bytes it was before archiving
        existed (archiving is not unpublishing).
        """
        integer(limit, "limit", 1, 200)
        if after:
            key(after, "after")
        if type(include_archived) is not bool:
            raise StateGraphError("include_archived must be a boolean")
        if repo_path is not None:
            repo_path = str(Path(text(repo_path, "repo_path", 4000)).expanduser().resolve())
        with self.store.transaction() as conn:
            # Visibility is pushed INTO the SQL, BEFORE the page is cut. Filtering
            # after pagination leaked the SHAPE of the page: an unopened project
            # turned a whole page empty and shifted every later cursor, which let
            # a reviewer reconstruct an unopened id character by character. Fail
            # closed: with no owning service the caller is treated as anonymous.
            #
            # The OWNER's list hides archived projects by the same rule and in the
            # same place (`ARCHIVED_PROJECT_SQL`), so a page's size and cursor stay
            # a function of the caller's own rows. It is the trusted half only:
            # the anonymous listing must behave exactly as it did before archive
            # existed (archiving is not unpublishing), and `include_archived` is
            # the owner asking for the hidden ones back - which the anonymous
            # caller cannot do, because that branch never applies the predicate.
            where, params = "p.project_id>?", [after]
            trusted = getattr(self.service, "project_read_trusted", False) is True
            # The owners' archive RECORD, read once for the page. It is what the
            # asks-for-archived answer LABELS each row with; a row whose archive
            # fact the caller cannot be told is simply not labeled (see below).
            archives = ({r["project_id"]: bool(r["archived"]) for r in conn.execute(
                "SELECT project_id,archived FROM state_project_archive")}
                if trusted and include_archived else {})
            if not trusted:
                where += (" AND EXISTS(SELECT 1 FROM state_project_access a "
                          "WHERE a.project_id=p.project_id AND a.visibility='public')")
            elif not include_archived:
                where += " AND " + ARCHIVED_PROJECT_SQL
            rows = conn.execute("SELECT p.*,COUNT(n.node_key) AS node_count,"
                                "COALESCE(SUM(n.status='VERIFIED'),0) AS verified_count "
                                "FROM state_projects p LEFT JOIN state_nodes n ON n.project_id=p.project_id AND n.issue_id IS NULL "
                                f"WHERE {where} GROUP BY p.project_id ORDER BY p.project_id", tuple(params)).fetchall()
            result = []
            for row in rows:
                p = dict(row)
                source = self._source(conn, p)
                if repo_path and source["repo_path"] != repo_path:
                    continue
                # The archive FACT, only where the archive FILTER was the caller's
                # to lift: asking for the archived rows is exactly asking which
                # rows those are, so every returned row says (false is the fact
                # too, never a missing key). A page that did not ask keeps the
                # bytes it always had, and the anonymous answer is deliberately
                # left alone - archiving is not unpublishing, and which listings
                # the owner hid is the owner's own bookkeeping.
                fact = {"archived": archives.get(p["project_id"], False)} if archives else {}
                result.append({**p, **fact, "source": source,
                               "policy": project_policy(conn, p["project_id"])})
                if len(result) > limit:
                    break
            return {"projects": result[:limit], "next_after": result[limit - 1]["project_id"] if len(result) > limit else None}

    def _load_overview_raw(self, project_id):
        from core.state_claims import attempt_lease_view, live_claims, now_stamp
        current = now_stamp()
        with self.store.transaction() as conn:
            view = self.store._graph_view(conn, project_id)
            claims = {}
            for claim in live_claims(conn, project_id, current=current):
                claims.setdefault(claim["node_key"], []).append(claim)
            latest = {r["node_key"]: dict(r) for r in conn.execute("SELECT a.* FROM state_attempts a "
                      "JOIN (SELECT node_key,MAX(seq) AS last FROM state_attempts WHERE project_id=? GROUP BY node_key) b "
                      "ON a.seq=b.last", (project_id,))}
            count = {r["node_key"]: r["n"] for r in conn.execute("SELECT node_key,COUNT(*) AS n FROM state_attempts WHERE project_id=? GROUP BY node_key", (project_id,))}
            evidence = {}
            for row in conn.execute("SELECT e.attempt_id,e.criterion_id,e.verdict FROM state_evidence e JOIN "
                                    "(SELECT e.attempt_id,e.criterion_id,MAX(e.seq) AS last FROM state_evidence e "
                                    "JOIN state_attempts a ON a.attempt_id=e.attempt_id WHERE a.project_id=? "
                                    "GROUP BY e.attempt_id,e.criterion_id) v ON e.seq=v.last", (project_id,)):
                evidence.setdefault(row["attempt_id"], Counter())[row["verdict"]] += 1
            open_issues, issue_counts = Counter(), {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_issues'").fetchone():
                open_issues.update({r["node_key"]: r["n"] for r in conn.execute(
                    "SELECT l.node_key,COUNT(*) AS n FROM state_issue_nodes l JOIN state_issues i ON i.issue_id=l.issue_id "
                    "WHERE i.project_id=? AND i.status='open' GROUP BY l.node_key", (project_id,))})
                issue_counts = {r["status"]: r["n"] for r in conn.execute(
                    "SELECT status,COUNT(*) AS n FROM state_issues WHERE project_id=? GROUP BY status", (project_id,))}
            nodes, issue_work = [], []
            for n in view["nodes"]:
                a = latest.get(n["node_key"])
                entry = {k: n[k] for k in ("node_key", "revision", "contract_hash", "status", "priority", "dependencies", "blocked_by", "readiness", "next_action", "hold", "node_hold")}
                entry["facet"] = n.get("facet")
                entry.update(title=n["goal"].splitlines()[0][:180], domain=n["node_key"].split(".")[0],
                             criteria_count=len(n["acceptance"]), attempt_count=count.get(n["node_key"], 0),
                             latest_attempt=({**{k: a[k] for k in ATTEMPT_COLUMNS},
                                              "lease_state": attempt_lease_view(a, current)["lease_state"]}
                                             if a else None),
                             latest_evidence=dict(evidence.get(a["attempt_id"], {})) if a else {},
                             open_issue_count=open_issues[n["node_key"]])
                entry["claims"] = claims.get(n["node_key"], [])
                # Issue work items are not DAG nodes: listed apart, never counted.
                if n.get("issue_id"):
                    issue_work.append({**entry, "issue_id": n["issue_id"]})
                else:
                    nodes.append(entry)
            seq = conn.execute("SELECT COALESCE(MAX(seq),0) FROM state_events WHERE project_id=?", (project_id,)).fetchone()[0]
            # P4 §7.2: receipts marked self_reviewed under review_independence=advisory.
            from core.state_review_independence import self_reviewed_count
            return {"project": view["project"], "source": self._source(conn, view["project"]),
                    "policy": project_policy(conn, project_id), "nodes": nodes,
                    "issue_work": [w for w in issue_work if w["status"] not in CLOSED_STATUSES],
                    "issue_work_counts": dict(Counter(w["status"] for w in issue_work)),
                    "self_reviewed_receipts": self_reviewed_count(conn, project_id),
                    "counts": dict(Counter(n["status"] for n in nodes)),
                    "readiness_counts": dict(Counter(n["readiness"] for n in nodes)),
                    "ready_action_counts": ready_action_counts(nodes),
                    "issue_counts": issue_counts,
                    "event_seq": seq, "observed_at": now(), "run_state_mode": "persisted; explicit refresh observes workflow outcomes"}

    @staticmethod
    def _recent_closed(nodes: list[dict], limit: int, domain: str | None = None, facet: str | None = None) -> list[dict]:
        if limit <= 0:
            return []
        closed = [n for n in nodes if n["status"] in CLOSED_STATUSES
                  and (domain is None or n["domain"] == domain)
                  and (facet is None or n.get("facet") == facet)]
        closed.sort(key=lambda n: n["node_key"])
        closed.sort(key=_node_updated_at, reverse=True)
        return [_recent_closed_entry(n) for n in closed[:limit]]

    def overview(self, project_id, include_closed=True, statuses=None, domain=None, facet=None,
                 compact=False, after="", limit=None, recent_closed_limit=0):
        if type(include_closed) is not bool:
            raise StateGraphError("include_closed must be a boolean")
        if type(compact) is not bool:
            raise StateGraphError("compact must be a boolean")
        status_set = None
        if statuses is not None:
            if not isinstance(statuses, list) or not statuses:
                raise StateGraphError("statuses must be a non-empty list")
            bad = [s for s in statuses if not isinstance(s, str) or s not in VALID_NODE_STATUSES]
            if bad:
                raise StateGraphError(f"invalid statuses: {bad}")
            status_set = set(statuses)
        if domain is not None:
            domain = text(domain, "domain", 128)
        if facet is not None:
            if not isinstance(facet, str) or facet not in VALID_NODE_FACETS:
                raise StateGraphError(f"invalid facet: {facet!r}")
        if after:
            key(after, "after")
        if limit is not None:
            integer(limit, "limit", 1, 500)
        integer(recent_closed_limit, "recent_closed_limit", 0, 50)

        raw = self._load_overview_raw(project_id)
        filtered = (
            (not include_closed) or (status_set is not None) or (domain is not None)
            or (facet is not None) or compact or bool(after) or (limit is not None)
            or (recent_closed_limit > 0)
        )
        if not filtered:
            return raw

        all_nodes = raw["nodes"]
        matched = [
            n for n in all_nodes
            if (status_set is not None and n["status"] in status_set
                or status_set is None and (include_closed or n["status"] not in CLOSED_STATUSES))
            and (domain is None or n["domain"] == domain)
            and (facet is None or n.get("facet") == facet)
        ]
        nodes_matched = len(matched)
        if after or limit is not None:
            matched.sort(key=lambda n: n["node_key"])
            if after:
                matched = [n for n in matched if n["node_key"] > after]
            if limit is not None:
                truncated = len(matched) > limit
                page = matched[:limit]
                next_after = page[-1]["node_key"] if truncated and page else None
            else:
                truncated = False
                page = matched
                next_after = None
        else:
            page = matched
            truncated = False
            next_after = None

        issue_work = raw["issue_work"]
        if compact:
            page = [_compact_node_entry(n) for n in page]
            issue_work = [_compact_node_entry(w) for w in issue_work]

        out = {
            **raw,
            "nodes": page,
            "issue_work": issue_work,
            "nodes_total": len(all_nodes),
            "nodes_matched": nodes_matched,
            "nodes_omitted": len(all_nodes) - len(page),
            "next_after": next_after,
            "truncated": truncated,
        }
        if recent_closed_limit > 0:
            out["recently_closed_nodes"] = self._recent_closed(all_nodes, recent_closed_limit, domain=domain, facet=facet)
        return out

    def summary(self, project_id, domain=None, facet=None, open_after="", limit=50, recent_closed_limit=10):
        """Bounded, compact summary safe for large State DAG projects over MCP."""
        if domain is not None:
            domain = text(domain, "domain", 128)
        if facet is not None:
            if not isinstance(facet, str) or facet not in VALID_NODE_FACETS:
                raise StateGraphError(f"invalid facet: {facet!r}")
        if open_after:
            key(open_after, "open_after")
        integer(limit, "limit", 1, 200)
        integer(recent_closed_limit, "recent_closed_limit", 0, 50)

        raw = self._load_overview_raw(project_id)
        all_nodes = raw["nodes"]
        open_all = [
            n for n in all_nodes
            if n["status"] not in CLOSED_STATUSES
            and (domain is None or n["domain"] == domain)
            and (facet is None or n.get("facet") == facet)
        ]
        open_all.sort(key=lambda n: n["node_key"])
        open_total = len(open_all)
        open_window = [n for n in open_all if n["node_key"] > open_after] if open_after else open_all
        open_truncated = len(open_window) > limit
        open_page = [_compact_node_entry(n) for n in open_window[:limit]]
        open_next_after = open_page[-1]["node_key"] if open_truncated and open_page else None

        open_issue_work = raw["issue_work"]
        issue_work_truncated = len(open_issue_work) > SUMMARY_ISSUE_WORK_LIMIT
        issue_work_page = [_compact_node_entry(w) for w in open_issue_work[:SUMMARY_ISSUE_WORK_LIMIT]]

        return {
            "project": raw["project"],
            "source": raw["source"],
            "policy": raw["policy"],
            "counts": raw["counts"],
            "readiness_counts": raw["readiness_counts"],
            "ready_action_counts": raw["ready_action_counts"],
            "issue_counts": raw["issue_counts"],
            "issue_work_counts": raw["issue_work_counts"],
            "self_reviewed_receipts": raw["self_reviewed_receipts"],
            "nodes_total": len(all_nodes),
            "domains": _domain_counts(all_nodes),
            "open_nodes": open_page,
            "open_nodes_total": open_total,
            "open_next_after": open_next_after,
            "open_truncated": open_truncated,
            "issue_work": issue_work_page,
            "issue_work_total": len(open_issue_work),
            "issue_work_truncated": issue_work_truncated,
            "recently_closed_nodes": self._recent_closed(all_nodes, recent_closed_limit, domain=domain, facet=facet),
            "event_seq": raw["event_seq"],
            "observed_at": raw["observed_at"],
            "run_state_mode": raw["run_state_mode"],
        }

    def project_attempts(self, project_id, after=0, limit=30):
        integer(after, "after", 0, 2**63-1)
        integer(limit, "limit", 1, 100)
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            cols = ",".join("a." + c for c in ATTEMPT_COLUMNS)
            rows = [dict(r) for r in conn.execute(f"SELECT {cols},n.goal FROM state_attempts a "
                    "JOIN state_nodes n ON n.project_id=a.project_id AND n.node_key=a.node_key "
                    "WHERE a.project_id=? AND (?=0 OR a.seq<?) ORDER BY a.seq DESC LIMIT ?", (project_id, after, after, limit + 1))]
            for row in rows:
                row["title"] = row.pop("goal").splitlines()[0][:180]
            return {"attempts": rows[:limit], "next_after": rows[limit - 1]["seq"] if len(rows) > limit else None}

    def run_owners(self, run_id):
        key(run_id, "run_id")
        with self.store.transaction() as conn:
            rows = [dict(r) for r in conn.execute("SELECT a.project_id,p.title,a.node_key,a.attempt_id,'attempt' AS relation "
                    "FROM state_attempts a JOIN state_projects p ON p.project_id=a.project_id WHERE a.run_id=?", (run_id,))]
            rows += [dict(r) for r in conn.execute("SELECT h.project_id,p.title,h.node_key,h.reference_id,'reference' AS relation "
                     "FROM state_history_links h JOIN state_projects p ON p.project_id=h.project_id WHERE h.kind='run' AND h.ref=?", (run_id,))]
            return {"links": rows, "run_id": run_id}

    def attempt_detail(self, attempt_id):
        with self.store.transaction() as conn:
            from core.state_attempts import StateAttempts, _public
            a = StateAttempts._attempt(conn, attempt_id)
            rows = [dict(r) for r in conn.execute("SELECT * FROM state_evidence WHERE attempt_id=? ORDER BY seq DESC LIMIT 201", (attempt_id,))]
            external = [dict(r) for r in conn.execute("SELECT * FROM state_external_observations WHERE attempt_id=? ORDER BY version DESC LIMIT 101",(attempt_id,))]
            return {"attempt": _public(a), "external_observations": list(reversed(external[:100])), "external_observations_truncated":len(external)>100,
                    "evidence": list(reversed(rows[:200])), "evidence_truncated": len(rows) > 200,
                    "receipts": [dict(r) for r in conn.execute("SELECT * FROM state_acceptances WHERE attempt_id=? ORDER BY created_at DESC LIMIT 100", (attempt_id,))]}
