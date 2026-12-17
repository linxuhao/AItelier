"""Additive State Project metadata, independent of workflow-engine tables."""
SCHEMA = """
CREATE TABLE IF NOT EXISTS state_project_policy (
    project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
    dispatch TEXT NOT NULL CHECK(dispatch IN ('active','hold','archive')),
    reason TEXT NOT NULL, actor TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
-- Multi-driver P3 (design §7.3): claims are ENFORCED only behind this switch
-- (owner decision 2026-10-09: claims are record-only by default; multi_driver
-- is always on since 2026-10-10). Its own row, so the policy table keeps its shape;
-- it shares the policy revision for the CAS. No row = off.
-- Multi-driver P4 (design §7.2): review_independence off|advisory lives on
-- the same row; advisory only MARKS a receipt whose review evidence came from
-- the attempt's owner, it never refuses.
CREATE TABLE IF NOT EXISTS state_project_enforcement (
    project_id TEXT PRIMARY KEY,
    claim_enforcement TEXT NOT NULL CHECK(claim_enforcement IN ('off','on')),
    reason TEXT NOT NULL, actor TEXT NOT NULL, updated_at TEXT NOT NULL,
    review_independence TEXT NOT NULL DEFAULT 'off' CHECK(review_independence IN ('off','advisory')),
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_node_holds (
    project_id TEXT NOT NULL, node_key TEXT NOT NULL, revision INTEGER NOT NULL,
    held INTEGER NOT NULL CHECK(held IN (0,1)), reason TEXT NOT NULL,
    actor TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id,node_key),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key)
);
CREATE TABLE IF NOT EXISTS state_source_bindings (
    project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
    repo_path TEXT NOT NULL, common_dir TEXT NOT NULL,
    actor TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_history_links (
    project_id TEXT NOT NULL, reference_id TEXT NOT NULL, node_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('run','commit','report','note')),
    ref TEXT NOT NULL, label TEXT NOT NULL, observed_status TEXT NOT NULL,
    artifact_ref TEXT, report_sha256 TEXT, provenance_actor TEXT NOT NULL,
    recorded_by TEXT NOT NULL, node_revision INTEGER NOT NULL,
    protection INTEGER NOT NULL CHECK(protection IN (0,1)),
    payload_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(project_id,reference_id),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key)
);
CREATE INDEX IF NOT EXISTS state_history_by_run ON state_history_links(kind,ref);
-- The release rule asks per artifact whether a protected link names its commit,
-- either through artifact_ref or through (kind='commit', ref); state_history_by_run
-- covers the latter and this index covers the former without scanning the table.
CREATE INDEX IF NOT EXISTS state_history_links_artifact_ref ON state_history_links(artifact_ref,protection);
-- A correction changes only scheduling protection, never the original history.
CREATE TABLE IF NOT EXISTS state_context_run_protection_retirements (
    project_id TEXT NOT NULL, reference_id TEXT NOT NULL, node_key TEXT NOT NULL,
    node_revision INTEGER NOT NULL, original_payload_hash TEXT NOT NULL,
    run_id TEXT NOT NULL, foreign_project_id TEXT NOT NULL,
    foreign_attempt_id TEXT NOT NULL, foreign_execution_project_id TEXT NOT NULL,
    request_key TEXT NOT NULL, request_hash TEXT NOT NULL,
    actor TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(project_id,reference_id), UNIQUE(project_id,request_key),
    CHECK(project_id != foreign_project_id),
    FOREIGN KEY(project_id,reference_id) REFERENCES state_history_links(project_id,reference_id),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key)
);
CREATE TRIGGER IF NOT EXISTS state_context_protection_no_update
BEFORE UPDATE ON state_context_run_protection_retirements
BEGIN SELECT RAISE(ABORT,'context protection retirements are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_context_protection_no_delete
BEFORE DELETE ON state_context_run_protection_retirements
BEGIN SELECT RAISE(ABORT,'context protection retirements are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_history_no_update BEFORE UPDATE ON state_history_links
BEGIN SELECT RAISE(ABORT,'historical references are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_history_no_delete BEFORE DELETE ON state_history_links
BEGIN SELECT RAISE(ABORT,'historical references are append-only'); END;
"""


def effective_run_references(conn, project_id, node_key):
    """Exact remaining scheduling protections, excluding only their typed correction."""
    return [tuple(row) for row in conn.execute(
        "SELECT h.reference_id,h.payload_hash,h.ref FROM state_history_links h "
        "WHERE h.project_id=? AND h.node_key=? AND h.kind='run' AND h.protection=1 "
        "AND NOT EXISTS(SELECT 1 FROM state_context_run_protection_retirements r "
        "WHERE r.project_id=h.project_id AND r.reference_id=h.reference_id "
        "AND r.original_payload_hash=h.payload_hash) ORDER BY h.reference_id",
        (project_id, node_key))]


def project_policy(conn, project_id):
    row = conn.execute("SELECT * FROM state_project_policy WHERE project_id=?", (project_id,)).fetchone()
    policy = dict(row) if row else {"project_id": project_id, "revision": 0,
                                    "dispatch": "active", "reason": "", "actor": "", "updated_at": None}
    # Always on (owner decision 2026-10-10); reported as a constant for
    # compatibility. The legacy state_project_policy.multi_driver column is ignored.
    policy["multi_driver"] = "on"
    policy["claim_enforcement"] = claim_enforcement(conn, project_id)
    policy["review_independence"] = review_independence(conn, project_id)
    return policy


def claim_enforcement(conn, project_id) -> str:
    """off | on: THE enforcement switch (P3; core.state_enforcement.enforced)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_project_enforcement'").fetchone():
        return "off"
    row = conn.execute("SELECT claim_enforcement FROM state_project_enforcement WHERE project_id=?",
                       (project_id,)).fetchone()
    return row[0] if row else "off"


def review_independence(conn, project_id) -> str:
    """off | advisory (P4, design §7.2; there is no `required` mode)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_project_enforcement'").fetchone():
        return "off"
    row = conn.execute("SELECT review_independence FROM state_project_enforcement WHERE project_id=?",
                       (project_id,)).fetchone()
    return row[0] if row else "off"


def node_hold(conn, project_id, node_key):
    row = conn.execute("SELECT * FROM state_node_holds WHERE project_id=? AND node_key=?",
                       (project_id, node_key)).fetchone()
    return dict(row) if row else {"project_id": project_id, "node_key": node_key, "revision": 0,
                                 "held": 0, "reason": "", "actor": "", "updated_at": None}


def dispatch_block(conn, project_id, node_key):
    policy = project_policy(conn, project_id)
    if policy["dispatch"] != "active":
        return {"scope": "project", **policy}
    hold = node_hold(conn, project_id, node_key)
    if hold["held"]:
        return {"scope": "node", **hold}
    return None


def require_dispatch(conn, project_id, node_key):
    from core.state_graph import StateConflict
    block = dispatch_block(conn, project_id, node_key)
    if block:
        raise StateConflict(f"dispatch is held at {block['scope']} level: {block['reason']}")
