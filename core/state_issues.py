"""Project-scoped issue backlog beside the State DAG.

A node is a claim about product state with an acceptance contract; an issue is
an observation (a defect, a coverage gap, a hand-off from another project, an
open question) that has not been triaged into one. Reporting an issue never
touches nodes, revisions, readiness or the frontier. Only a resolution can
point at the DAG, and each resolution must name the State record that absorbed
it, so "fixed" is checkable rather than asserted:

- absorbed:  a revision of an existing node, created AFTER the issue was
             reported (the contract changed in response to it);
- promoted:  a node whose first revision was created after the report;
- duplicate: another issue, or an existing node that already covers it;
- fixed:     an existing verified acceptance receipt in THIS project, named with
             its exact artifact and reason; no node is created, revised or
             verified by this closure, and the receipt metadata is a structural
             reference only (semantic relevance stays the director's call);
- observed:  the fix is in a shipped artifact and was seen there, but no State
             node ever carried it, so there is no receipt to name;
- moot:      the SUBJECT OBJECT of the report (a directory, a commit, a report
             dir) is measurably absent at the named artifact: no node can absorb
             it and no shipped artifact carries a fix, so `fixed` and `observed`
             would both be false. The body is retained verbatim and the absence
             cannot be re-measured later;
- rejected:  a reason only.

An OPEN defect linked to a VERIFIED or CANDIDATE node contradicts that
acceptance; reads flag it as `contradicts_acceptance` instead of hiding it.
"""
from __future__ import annotations

import json
import uuid

from core.state_graph import StateConflict, StateGraphError, StateNotFound, canonical, digest, key, now, text
from core.state_privacy import UntrustedDatabase

KINDS = ("defect", "gap", "handoff", "question")
RESOLUTIONS = ("absorbed", "promoted", "duplicate", "fixed", "observed", "rejected", "moot")
MAX_LINKS = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS state_issues (
    issue_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('defect','gap','handoff','question')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT,
    status TEXT NOT NULL CHECK(status IN ('open','absorbed','promoted','duplicate','fixed','observed','rejected','moot')),
    version INTEGER NOT NULL CHECK(version > 0),
    resolution_json TEXT,
    reported_by_actor TEXT NOT NULL,
    reported_by_director TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, request_key),
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_issue_nodes (
    issue_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    node_key TEXT NOT NULL,
    PRIMARY KEY(issue_id, node_key),
    FOREIGN KEY(issue_id) REFERENCES state_issues(issue_id),
    FOREIGN KEY(project_id, node_key) REFERENCES state_nodes(project_id, node_key)
);
CREATE INDEX IF NOT EXISTS state_issues_project ON state_issues(project_id, status, created_at);
CREATE INDEX IF NOT EXISTS state_issue_nodes_node ON state_issue_nodes(project_id, node_key);
"""


def _issues_table_template() -> str:
    """The state_issues CREATE TABLE from SCHEMA, as a ``{name}`` rebuild template."""
    return SCHEMA.split(";", 1)[0].replace(
        "CREATE TABLE IF NOT EXISTS state_issues", "CREATE TABLE {name}")


def _widen_status_check(conn) -> None:
    """Add the newest status to an existing table's CHECK, preserving rows.

    ``observed`` (and now ``moot``) widens a CHECK constraint, which SQLite cannot
    alter in place, so a pre-existing database is rebuilt with the same preserving
    helper the attempt tables use: every row, index and trigger survives and a
    damaged table fails the copy instead of being normalized. A fresh table
    already carries the newest value and skips this.

    The restore ORDER is the whole contract: SQLite silently IGNORES
    ``PRAGMA foreign_keys`` inside a transaction, so a pragma restored while the
    rebuild's transaction is still open leaves THIS connection enforcing nothing
    after the commit — every later write on it goes unchecked. ``_rebuild``
    leaves its transaction open (it hands the commit to the caller), so commit
    first, then restore; the same shape as
    ``core/state_claims._widen_status_check``. Nothing here weakens a check: the
    rebuild is transactional and rolls back whole if it cannot preserve the table.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='state_issues'").fetchone()
    # Keyed on the NEWEST value, not on the oldest missing one: a database that
    # already carries `observed` but predates `moot` still needs this rebuild, and
    # checking for the older value would silently skip it — leaving a CHECK that
    # refuses to close a moot issue.
    if row and "'moot'" not in (row["sql"] or ""):
        from core.state_attempt_schema import _rebuild
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            _rebuild(conn, "state_issues", _issues_table_template(), ("state_issue_nodes",))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")


def initialize(db) -> None:
    """Create or migrate the issue tables on a real handle (the leaf's own, or
    the one an untrusted store runs ``initialize_state_schema`` on before
    dropping it)."""
    with db.get_connection() as conn:
        conn.executescript(SCHEMA)
        _widen_status_check(conn)
        conn.commit()


class StateIssues:
    def __init__(self, store, actor: str):
        self.store = store
        if not isinstance(store.db, UntrustedDatabase):
            # Once per process per database file (core.state_schema_setup).
            from core.state_schema_setup import once
            once(store.db, "issues", initialize, store.db)
        self.actor = text(actor, "authenticated actor", 320)

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _node_keys(conn, project_id, node_keys) -> list[str]:
        if not isinstance(node_keys, list) or len(node_keys) > MAX_LINKS:
            raise StateGraphError(f"node_keys must be a list of at most {MAX_LINKS} node keys")
        keys = sorted({key(k, "node_key") for k in node_keys})
        for k in keys:
            if conn.execute("SELECT 1 FROM state_nodes WHERE project_id=? AND node_key=?",
                            (project_id, k)).fetchone() is None:
                raise StateNotFound(f"state node {project_id}/{k} not found")
        return keys

    @staticmethod
    def _issue(conn, project_id, issue_id):
        row = conn.execute("SELECT * FROM state_issues WHERE project_id=? AND issue_id=?",
                           (project_id, key(issue_id, "issue_id"))).fetchone()
        if row is None:
            raise StateNotFound(f"issue {project_id}/{issue_id} not found")
        return row

    @staticmethod
    def _links(conn, issue_id) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT node_key FROM state_issue_nodes WHERE issue_id=? ORDER BY node_key", (issue_id,))]

    def _view(self, conn, row, *, full: bool) -> dict:
        links = self._links(conn, row["issue_id"])
        linked = [dict(r) for r in conn.execute(
            "SELECT n.node_key,n.status,n.issue_id FROM state_nodes n JOIN state_issue_nodes l "
            "ON l.project_id=n.project_id AND l.node_key=n.node_key WHERE l.issue_id=?", (row["issue_id"],))]
        statuses = {r["node_key"]: r["status"] for r in linked}
        # The issue's own work item reaching CANDIDATE is the fix under review,
        # not an acceptance the open report contradicts.
        own_work = {r["node_key"] for r in linked if r["issue_id"] == row["issue_id"]}
        item = {
            "issue_id": row["issue_id"], "project_id": row["project_id"], "kind": row["kind"],
            "title": row["title"], "status": row["status"], "version": row["version"],
            "nodes": [{"node_key": k, "status": statuses.get(k)} for k in links],
            "contradicts_acceptance": sorted(
                k for k in links if row["status"] == "open" and row["kind"] == "defect"
                and k not in own_work and statuses.get(k) in {"VERIFIED", "CANDIDATE"}),
            "work_item": next((r["node_key"] for r in linked if r["issue_id"] == row["issue_id"]
                               and r["status"] != "SUPERSEDED"), None),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        if full:
            item.update(body=row["body"], source=row["source"],
                        resolution=json.loads(row["resolution_json"]) if row["resolution_json"] else None,
                        reported_by={"actor": row["reported_by_actor"],
                                     "director_identity": row["reported_by_director"]})
        return item

    # -- reads -----------------------------------------------------------
    def get(self, project_id: str, issue_id: str) -> dict:
        project_id = key(project_id, "project_id")
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            return self._view(conn, self._issue(conn, project_id, issue_id), full=True)

    def list(self, project_id: str, statuses: list[str] | None = None, kinds: list[str] | None = None,
             node_key: str | None = None, after: int = 0, limit: int = 50) -> dict:
        """Bounded summaries (no bodies), oldest first; continue with next_after."""
        project_id = key(project_id, "project_id")
        clauses, args = ["i.project_id=?", "i.rowid>?"], [project_id, after]
        for column, values, allowed in (("status", statuses, ("open",) + RESOLUTIONS), ("kind", kinds, KINDS)):
            if values is not None:
                if set(values) - set(allowed):
                    raise StateGraphError(f"{column} filter accepts only {', '.join(allowed)}")
                clauses.append(f"i.{column} IN (" + ",".join("?" for _ in values) + ")")
                args.extend(values)
        if node_key is not None:
            clauses.append("EXISTS (SELECT 1 FROM state_issue_nodes l WHERE l.issue_id=i.issue_id AND l.node_key=?)")
            args.append(key(node_key, "node_key"))
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            rows = conn.execute("SELECT i.rowid AS seq,i.* FROM state_issues i WHERE " + " AND ".join(clauses) +
                                " ORDER BY i.rowid LIMIT ?", [*args, limit + 1]).fetchall()
            issues = [self._view(conn, r, full=False) for r in rows[:limit]]
            counts = {r["status"]: r["n"] for r in conn.execute(
                "SELECT status,COUNT(*) AS n FROM state_issues WHERE project_id=? GROUP BY status", (project_id,))}
        return {"project_id": project_id, "issues": issues, "status_counts": counts,
                "has_more": len(rows) > limit,
                "next_after": rows[limit - 1]["seq"] if len(rows) > limit else (rows[-1]["seq"] if rows else after)}

    def open_for_node(self, conn, project_id: str, node_key: str) -> list[dict]:
        rows = conn.execute("SELECT i.* FROM state_issues i JOIN state_issue_nodes l ON l.issue_id=i.issue_id "
                            "WHERE l.project_id=? AND l.node_key=? AND i.status='open' ORDER BY i.rowid",
                            (project_id, node_key)).fetchall()
        return [self._view(conn, r, full=False) for r in rows]

    # -- writes ----------------------------------------------------------
    def report(self, project_id: str, request_key: str, kind: str, title: str, body: str,
               director_identity: str, node_keys: list[str] | None = None, source: str | None = None) -> dict:
        project_id = key(project_id, "project_id")
        request_key = text(request_key, "request_key", 200)
        if kind not in KINDS:
            raise StateGraphError(f"kind must be one of {', '.join(KINDS)}")
        title = text(title, "title", 300)
        body = text(body, "body", 20000)
        director_identity = text(director_identity, "director_identity", 320)
        if source is not None:
            source = text(source, "source", 400)
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            links = self._node_keys(conn, project_id, node_keys or [])
            request_hash = digest({"kind": kind, "title": title, "body": body,
                                   "node_keys": links, "source": source})
            existing = conn.execute("SELECT * FROM state_issues WHERE project_id=? AND request_key=?",
                                    (project_id, request_key)).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise StateConflict("request_key was already used for a different issue report")
                return {**self._view(conn, existing, full=True), "created": False}
            issue_id = "iss-" + uuid.uuid4().hex[:16]
            timestamp = now()
            conn.execute("INSERT INTO state_issues VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (issue_id, project_id, request_key, request_hash, kind, title, body, source,
                          "open", 1, None, self.actor, director_identity, timestamp, timestamp))
            conn.executemany("INSERT INTO state_issue_nodes VALUES(?,?,?)",
                             [(issue_id, project_id, k) for k in links])
            self.store._event(conn, project_id, None, "issue_reported", {
                "issue_id": issue_id, "kind": kind, "title": title, "node_keys": links})
            return {**self._view(conn, self._issue(conn, project_id, issue_id), full=True), "created": True}

    @staticmethod
    def _live_work_item(conn, project_id, issue_id):
        return conn.execute("SELECT * FROM state_nodes WHERE project_id=? AND issue_id=? AND status!='SUPERSEDED'",
                            (project_id, issue_id)).fetchone()

    def start_work(self, project_id: str, issue_id: str, expected_version: int, acceptance: list[dict],
                   director_identity: str, priority: int = 0) -> dict:
        """Give an OPEN issue a work item so its fix can be dispatched without a DAG node.

        The work item is a node outside the DAG (no dependencies, nothing may
        depend on it, not on the frontier or in graph/overview counts) that runs
        the ordinary path: claim_node, start_external_attempt, todo_plan,
        report_external_attempt, record_evidence against ``acceptance``,
        verify_node. Verifying it resolves the issue as ``fixed`` with that
        receipt in the same transaction. The issue stays open until then; to
        drop the fix, supersede the work item, after which a new one may start.
        """
        project_id = key(project_id, "project_id")
        director_identity = text(director_identity, "director_identity", 320)
        with self.store.transaction(write=True) as conn:
            row = self._open_for_write(conn, project_id, issue_id, expected_version)
            live = self._live_work_item(conn, project_id, row["issue_id"])
            if live is not None:
                raise StateConflict(f"issue {row['issue_id']} already has work item {live['node_key']} "
                                    f"({live['status']}); continue it, or supersede it before starting another")
            earlier = conn.execute("SELECT COUNT(*) FROM state_nodes WHERE project_id=? AND issue_id=?",
                                   (project_id, row["issue_id"])).fetchone()[0]
            node_key = f"issue.{row['issue_id']}" + (f".r{earlier + 1}" if earlier else "")
            goal = (f"Fix issue {row['issue_id']} ({row['kind']}): {row['title']}\n\n"
                    f"The report is issue://{project_id}/{row['issue_id']}; this work item is accepted "
                    "against its own acceptance criteria and, once verified, resolves the issue as fixed.")
            node_key = self.store._add_issue_work(conn, project_id, row["issue_id"], node_key, goal,
                                                  acceptance, priority)
            conn.execute("INSERT OR IGNORE INTO state_issue_nodes VALUES(?,?,?)",
                         (row["issue_id"], project_id, node_key))
            conn.execute("UPDATE state_issues SET version=version+1,updated_at=? WHERE issue_id=?",
                         (now(), row["issue_id"]))
            self.store._event(conn, project_id, node_key, "issue_work_started", {
                "issue_id": row["issue_id"], "node_key": node_key, "director_identity": director_identity})
            from core.state_design import design_binding_view
            design = design_binding_view(conn, project_id, node_key)
            return {**self._view(conn, self._issue(conn, project_id, row["issue_id"]), full=True),
                    "work_item": node_key, "revision": 1, "design": design}

    @staticmethod
    def resolve_fixed_by_work_item(store, conn, node: dict, receipt: dict, actor: str) -> None:
        """Called by verify_node inside its transaction: the verified work item's
        receipt closes its issue as ``fixed`` (the same record shape a manual
        ``fixed`` resolution writes). An issue that is no longer open is left alone."""
        row = conn.execute("SELECT * FROM state_issues WHERE project_id=? AND issue_id=?",
                           (node["project_id"], node["issue_id"])).fetchone()
        if row is None or row["status"] != "open":
            return
        record = {"resolution": "fixed", "actor": actor, "director_identity": receipt["reviewer"],
                  "reason": f"work item {node['node_key']} verified", "receipt_id": receipt["receipt_id"],
                  "artifact_ref": receipt["artifact_ref"], "node_key": node["node_key"],
                  "node_revision": receipt["node_revision"], "via": "issue_work_item"}
        conn.execute("UPDATE state_issues SET status='fixed',version=version+1,resolution_json=?,updated_at=? "
                     "WHERE issue_id=?", (canonical(record), now(), row["issue_id"]))
        store._event(conn, node["project_id"], node["node_key"], "issue_resolved", {
            "issue_id": row["issue_id"], **{k: v for k, v in record.items() if k != "actor"}})

    def _open_for_write(self, conn, project_id, issue_id, expected_version):
        self.store._project(conn, project_id)
        row = self._issue(conn, project_id, issue_id)
        if row["version"] != expected_version:
            raise StateConflict(f"issue version conflict: expected {expected_version}, current {row['version']}; "
                                "read the issue and retry")
        if row["status"] != "open":
            raise StateConflict(f"issue is already {row['status']}; report a new issue instead of reopening")
        return row

    def link(self, project_id: str, issue_id: str, expected_version: int, node_keys: list[str],
             reason: str, replace_existing: bool = False) -> dict:
        """Link nodes to an OPEN issue. Nodes are not changed.

        By default the requested nodes are ADDED to the current links (union), so an
        incremental link can never drop prior provenance and an empty list keeps
        every link. Only an explicit ``replace_existing=True`` makes ``node_keys``
        the exact new set (an empty list then clears all links).
        """
        project_id = key(project_id, "project_id")
        reason = text(reason, "reason", 4000)
        if not isinstance(replace_existing, bool):
            raise StateGraphError("replace_existing must be a boolean (true replaces the whole link set)")
        with self.store.transaction(write=True) as conn:
            row = self._open_for_write(conn, project_id, issue_id, expected_version)
            requested = self._node_keys(conn, project_id, node_keys)
            current = self._links(conn, row["issue_id"])
            links = requested if replace_existing else sorted(set(current) | set(requested))
            if len(links) > MAX_LINKS:
                raise StateGraphError(
                    f"an issue can link at most {MAX_LINKS} nodes; the effective set would have {len(links)} "
                    "(use replace_existing=true to choose an exact smaller set)")
            removed = sorted(set(current) - set(links))
            added = sorted(set(links) - set(current))
            if removed:
                conn.executemany("DELETE FROM state_issue_nodes WHERE issue_id=? AND node_key=?",
                                 [(row["issue_id"], k) for k in removed])
            conn.executemany("INSERT INTO state_issue_nodes VALUES(?,?,?)",
                             [(row["issue_id"], project_id, k) for k in added])
            conn.execute("UPDATE state_issues SET version=version+1,updated_at=? WHERE issue_id=?",
                         (now(), row["issue_id"]))
            self.store._event(conn, project_id, None, "issue_linked", {
                "issue_id": row["issue_id"], "node_keys": links, "requested_node_keys": requested,
                "added_node_keys": added, "removed_node_keys": removed,
                "replace_existing": replace_existing, "reason": reason})
            return {**self._view(conn, self._issue(conn, project_id, issue_id), full=True),
                    "effective_node_keys": links, "added_node_keys": added,
                    "removed_node_keys": removed, "replace_existing": replace_existing}

    def resolve(self, project_id: str, issue_id: str, expected_version: int, resolution: str,
                reason: str, director_identity: str, node_key: str | None = None,
                node_revision: int | None = None, duplicate_of: str | None = None,
                receipt_id: str | None = None, artifact: str | None = None) -> dict:
        project_id = key(project_id, "project_id")
        if resolution not in RESOLUTIONS:
            raise StateGraphError(f"resolution must be one of {', '.join(RESOLUTIONS)}")
        reason = text(reason, "reason", 4000)
        director_identity = text(director_identity, "director_identity", 320)
        # receipt_id is the fixed resolution's provenance only. artifact is accepted
        # by the terminal resolutions that name a shipped artifact (fixed, observed)
        # and by moot, which names the artifact at which the subject was measured
        # absent; a resolution that accepts neither naming field is refused before
        # anything is read.
        if receipt_id is not None and resolution != "fixed":
            raise StateGraphError("receipt_id is only accepted for the fixed resolution")
        if artifact is not None and resolution not in ("fixed", "observed", "moot"):
            raise StateGraphError(
                "artifact is only accepted for the fixed, observed and moot resolutions")
        # `observed`/`moot` exist because a real fix often ships without a State node
        # (the gate-imports permission fix, a comment that named the wrong mechanism,
        # a reclaim guard), and because some subjects stop existing altogether (a
        # directory, commit or report dir that is measurably gone). Those can be
        # closed honestly against a named artifact, but they must NOT be labelled
        # `fixed`, which means "a node was accepted and here is its receipt" -
        # conflating them is how a receipt requirement turns into a list of issues
        # that can never be closed.
        shape = {"absorbed": {"node_key", "node_revision"}, "promoted": {"node_key"},
                 "fixed": {"receipt_id", "artifact"}, "observed": {"artifact"},
                 "moot": {"artifact"}, "rejected": set()}.get(resolution)
        given = {n for n, v in (("node_key", node_key), ("node_revision", node_revision),
                                ("duplicate_of", duplicate_of), ("receipt_id", receipt_id),
                                ("artifact", artifact)) if v is not None}
        if resolution == "duplicate":
            if given not in ({"duplicate_of"}, {"node_key"}):
                raise StateGraphError("duplicate takes exactly one of duplicate_of (an issue) or node_key")
        elif given != shape:
            if resolution == "moot" and artifact is None:
                # The shape check alone says "moot takes exactly: artifact" without
                # saying what the artifact IS; a moot closure without one is a claim
                # nobody can re-check, so name the requirement.
                raise StateGraphError(
                    "moot requires artifact: the exact artifact or HEAD at which the subject object "
                    "was measured absent; moot takes exactly: artifact")
            raise StateGraphError(f"{resolution} takes exactly: {', '.join(sorted(shape)) or 'reason only'}")
        with self.store.transaction(write=True) as conn:
            row = self._open_for_write(conn, project_id, issue_id, expected_version)
            live = self._live_work_item(conn, project_id, row["issue_id"])
            if live is not None:
                raise StateConflict(f"issue {row['issue_id']} has work item {live['node_key']} ({live['status']}); "
                                    "verifying it resolves the issue as fixed - supersede it first to resolve "
                                    "the issue any other way")
            record = {"resolution": resolution, "reason": reason, "actor": self.actor,
                      "director_identity": director_identity}
            if node_key is not None:
                node = self.store._node(conn, project_id, node_key)
                wanted = node_revision if resolution == "absorbed" else 1
                if resolution != "duplicate":
                    rev = conn.execute("SELECT created_at FROM state_node_revisions "
                                       "WHERE project_id=? AND node_key=? AND revision=?",
                                       (project_id, node["node_key"], wanted)).fetchone()
                    if rev is None:
                        raise StateNotFound(f"node {node['node_key']} has no revision {wanted}")
                    if rev["created_at"] < row["created_at"]:
                        what = "that revision" if resolution == "absorbed" else "that node"
                        raise StateConflict(
                            f"{what} predates the issue, so it cannot be the change made for it; "
                            "revise the contract (absorbed) or create the node (promoted) first, "
                            "or resolve as duplicate if the node already covered it")
                    record["node_revision"] = wanted
                record["node_key"] = node["node_key"]
                conn.execute("INSERT OR IGNORE INTO state_issue_nodes VALUES(?,?,?)",
                             (row["issue_id"], project_id, node["node_key"]))
            if resolution == "fixed":
                receipt = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?",
                                        (key(receipt_id, "receipt_id"),)).fetchone()
                if receipt is None:
                    raise StateNotFound(f"acceptance receipt {receipt_id!r} not found")
                if receipt["project_id"] != project_id:
                    raise StateConflict("that acceptance receipt was issued for a different project")
                if not receipt["artifact_ref"]:
                    raise StateConflict("that acceptance receipt has no artifact; its evidence is unresolved")
                if artifact != receipt["artifact_ref"]:
                    raise StateConflict("artifact must be the receipt's exact artifact")
                if not json.loads(receipt["evidence_ids"]):
                    raise StateConflict("that acceptance receipt has no resolved evidence")
                record["receipt_id"] = receipt["receipt_id"]
                record["artifact_ref"] = receipt["artifact_ref"]
                record["node_key"] = receipt["node_key"]
                record["node_revision"] = receipt["node_revision"]
                conn.execute("INSERT OR IGNORE INTO state_issue_nodes VALUES(?,?,?)",
                             (row["issue_id"], project_id, receipt["node_key"]))
            if resolution in ("observed", "moot"):
                # No node and no receipt: the artifact IS the whole claim, so it is
                # recorded verbatim and the reason has to carry the rest. For `moot`
                # the artifact is where the subject was measured ABSENT; the body is
                # never rewritten, which is the only record of what was reported.
                record["artifact_ref"] = text(artifact, "artifact", 200)
            if duplicate_of is not None:
                if duplicate_of == row["issue_id"]:
                    raise StateGraphError("an issue cannot duplicate itself")
                record["duplicate_of"] = self._issue(conn, project_id, duplicate_of)["issue_id"]
            conn.execute("UPDATE state_issues SET status=?,version=version+1,resolution_json=?,updated_at=? "
                         "WHERE issue_id=?", (resolution, canonical(record), now(), row["issue_id"]))
            self.store._event(conn, project_id, record.get("node_key"), "issue_resolved", {
                "issue_id": row["issue_id"], **{k: v for k, v in record.items() if k != "actor"}})
            return self._view(conn, self._issue(conn, project_id, issue_id), full=True)
