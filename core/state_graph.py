"""Persistent project facts, not workflow execution state.

A state node is a revisioned goal with a contract. SkillFlow owns attempts and
steps; this store owns dependency validity. All writes are serialized SQLite
transactions. Revisions and events are append-only, including after supersession.
No default database, agent calls, Git mutations or production imports live here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from core.state_privacy import UntrustedDatabase, writer_only_read
from core.state_schema_migration import add_column_if_missing
from typing import Any

KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
KINDS = frozenset({"test", "review", "human", "artifact", "integration"})
# A facet says what a node IS, so the graph can say what may be built on it.
# Only contracts and design facts may be depended upon; an implementation is
# nobody else's business until an integration node composes it. NULL = legacy,
# exempt, so a graph migrates one chain at a time. See design/state_facets.md.
FACETS = frozenset({"design", "contract", "test", "content", "integration"})
BUILDABLE = frozenset({"design", "contract"})
FACET_SUFFIXES = {".contract": "contract", ".test": "test"}
# The per-project budget is spent by ACTIVE nodes. Closed nodes are history:
# they stay readable through get_node, findable through search_nodes and
# drawable in the dashboard, but they must not stop a project from recording
# new goals. Counting every row made the cap permanent once enough goals had
# been accepted: on 2026-11-15 project aitelier held 1009 rows (962 VERIFIED,
# 37 SUPERSEDED, 3 STALE, 6 CANDIDATE, 1 OPEN), so both add_nodes and
# revise_node refused with the size message — a measured defect could not get
# a node, and one OPEN goal could not be re-worded. Issue work was the one
# path the old check never covered (it bypassed _validate_dag entirely), so
# _check_active_capacity ADDS a refusal there: start_issue_work now spends the
# same budget instead of inserting rows past it. See CLOSED_STATUSES for what
# "closed" means here.
MAX_NODES = 1000
CLOSED_STATUSES = frozenset({"VERIFIED", "SUPERSEDED"})
READY_ACTIONS = ("candidate_review", "new_attempt")

# A State WRITE blocks on SQLite's write lock only for a bounded time, and then
# refuses with a typed, retryable error instead of letting
# ``sqlite3.OperationalError('database is locked')`` escape the command path as a
# 500 the caller cannot act on. ONE constant bounds the whole wait; the
# environment variable may only SHORTEN it, so no deployment outlives the bound
# and a test shrinks it instead of really waiting ten seconds.
STATE_WRITE_LOCK_SECONDS = 10.0
STATE_WRITE_LOCK_SECONDS_ENV = "AITELIER_STATE_WRITE_LOCK_SECONDS"
# Patience for ONE ``BEGIN IMMEDIATE``: never above the 5000 ms this transaction
# always used, and recomputed from the remaining budget on every attempt (the
# repository's precedent is core/driver_presence.py:296 - a connection that
# already spent its patience would retry with none left).
STATE_WRITE_LOCK_ATTEMPT_MS = 5000
# The pause between two attempts: short on purpose, so the retry is not a spin
# and not a second budget.
STATE_WRITE_LOCK_PAUSE_SECONDS = 0.2
# What a busy write is CALLED on the wire, and how soon a caller may retry.
STATE_WRITE_BUSY_CODE = "state_write_busy"
STATE_WRITE_BUSY_RETRY_AFTER = 1
# Attribution has a fixed cost ceiling: one bounded WARNING line when a write is
# slow or refused as busy. A write is SLOW when its total duration - or any
# measured phase (acquire, body, commit, rollback) - reaches this threshold; the
# default is 1.0 s and the value is read per call, not snapshotted at import, so
# a test can shrink it for one transaction.
STATE_WRITE_SLOW_SECONDS = 1.0

logger = logging.getLogger(__name__)
_MAX_LOG_FIELD = 120
_WRITE_ACTION: ContextVar[str | None] = ContextVar("state_write_action", default=None)


@contextmanager
def write_action_context(action):
    """Name the command action in effect for State writes in this context only."""
    token = _WRITE_ACTION.set(action if isinstance(action, str) else "")
    try:
        yield
    finally:
        _WRITE_ACTION.reset(token)


def _log_value(value, fallback: str = "unknown") -> str:
    """One bounded, single-line, separator-free field value (never a payload)."""
    raw = "" if value is None else str(value)
    cleaned = "".join(ch if ch.isprintable() and not ch.isspace() else "_" for ch in raw)
    if not cleaned:
        cleaned = fallback
    return cleaned[:_MAX_LOG_FIELD]


def _write_action() -> str:
    action = _WRITE_ACTION.get()
    if isinstance(action, str) and action.strip():
        return _log_value(action)
    return "direct"


def _caller_site() -> str:
    """module.function of the first frame outside this module and contextlib.

    Names only: no arguments, locals, SQL or values can reach a log record.
    """
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module not in {__name__, "contextlib"}:
            function = frame.f_code.co_name or "unknown"
            return _log_value(f"{module}.{function}" if module else function, "unknown")
        frame = frame.f_back
    return "unknown"


def _conn_label(conn) -> str:
    """Process-local connection identity, not a path or any connection content."""
    return f"0x{id(conn):x}"


def _maybe_log_slow_write(conn, acquire_ms: float, body_ms: float, commit_ms: float,
                          rollback_ms: float, total_ms: float) -> None:
    threshold_ms = float(STATE_WRITE_SLOW_SECONDS) * 1000.0
    if max(acquire_ms, body_ms, commit_ms, rollback_ms, total_ms) < threshold_ms:
        return
    logger.warning(
        "state_write_slow action=%s site=%s acquire_ms=%.3f body_ms=%.3f "
        "commit_ms=%.3f rollback_ms=%.3f total_ms=%.3f thread=%s conn=%s",
        _write_action(), _caller_site(), acquire_ms, body_ms, commit_ms,
        rollback_ms, total_ms,
        _log_value(threading.current_thread().name, "unknown"), _conn_label(conn))


def _log_write_busy(conn, waited_ms: float, budget_s: float) -> None:
    logger.warning(
        "state_write_busy action=%s site=%s waited_ms=%.3f budget_s=%.3f thread=%s conn=%s",
        _write_action(), _caller_site(), waited_ms, budget_s,
        _log_value(threading.current_thread().name, "unknown"), _conn_label(conn))


def ready_next_action(status: str, readiness: str) -> str | None:
    if readiness != "ready":
        return None
    if status == "CANDIDATE":
        return "candidate_review"
    if status in {"OPEN", "STALE"}:
        return "new_attempt"
    return None


def ready_action_counts(nodes: list[dict]) -> dict[str, int]:
    counts = {action: 0 for action in READY_ACTIONS}
    for node in nodes:
        action = node.get("next_action")
        if action in counts:
            counts[action] += 1
    return counts


class StateGraphError(ValueError):
    """Invalid graph operation; callers must not treat it as a successful write."""


class StateConflict(StateGraphError):
    """Stale revision or an operation incompatible with current project facts."""


class StateNotFound(StateGraphError):
    """An exact project/node/attempt identity does not exist."""


class StateWriteBusy(StateGraphError):
    """A State write could not take SQLite's write lock within its budget.

    RETRYABLE, and safe to replay: the bounded wait covers ONLY
    ``BEGIN IMMEDIATE``, which fails before any statement of the transaction body
    runs, so a busy write wrote nothing and left nothing half-done. ``retry_after``
    is the number of whole seconds a transport should advertise before the same
    request is worth repeating. It subclasses ``StateGraphError`` so every
    transport that already refuses a graph error refuses this one too, rather
    than crashing; the HTTP command path names it specifically, as a 503.
    """

    code = STATE_WRITE_BUSY_CODE

    def __init__(self, message: str, retry_after: int = STATE_WRITE_BUSY_RETRY_AFTER):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _write_lock_budget() -> float:
    """The bound, in seconds, on ONE writer's wait for SQLite's write lock.

    ``STATE_WRITE_LOCK_SECONDS`` unless ``AITELIER_STATE_WRITE_LOCK_SECONDS``
    names a positive, finite, SMALLER value - an override can shorten the wait
    (tests do), never lengthen it past the constant. Read per call, not at
    import, so a test can shrink the budget for one request.
    """
    raw = os.getenv(STATE_WRITE_LOCK_SECONDS_ENV)
    if raw is None or not raw.strip():
        return STATE_WRITE_LOCK_SECONDS
    try:
        shortened = float(raw)
    except ValueError:
        return STATE_WRITE_LOCK_SECONDS
    if shortened != shortened or shortened <= 0:  # NaN, zero, negative
        return STATE_WRITE_LOCK_SECONDS
    return min(shortened, STATE_WRITE_LOCK_SECONDS)


def _is_write_lock_error(error: Exception) -> bool:
    """True only for the two texts SQLite uses to mean "somebody else is writing".

    Anything else arriving as ``OperationalError`` - a malformed statement, a
    missing column - would not become true on a second look, so it is re-raised
    untouched rather than retried and relabelled as contention.
    """
    return isinstance(error, sqlite3.OperationalError) and any(
        text in str(error) for text in ("database is locked", "database table is locked"))


def _begin_write(conn) -> None:
    """Take SQLite's write lock, retrying ONLY the ``BEGIN IMMEDIATE`` statement.

    ``BEGIN IMMEDIATE`` fails BEFORE any statement of the transaction body runs,
    so a failed attempt wrote nothing and is safe to repeat; the body itself is
    never retried (see ``StateGraphStore.transaction``), so a constraint
    violation inside it fires exactly once. Every attempt recomputes
    ``PRAGMA busy_timeout`` from the budget that is left. When the budget runs
    out the caller gets ``StateWriteBusy`` - never a bare
    ``sqlite3.OperationalError`` escaping the command path.
    """
    budget = _write_lock_budget()
    started = time.monotonic()
    deadline = started + budget
    while True:
        remaining = deadline - time.monotonic()
        attempt_ms = max(1, int(min(STATE_WRITE_LOCK_ATTEMPT_MS, remaining * 1000)))
        conn.execute(f"PRAGMA busy_timeout={attempt_ms}")
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as error:
            if not _is_write_lock_error(error):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log_write_busy(conn, (time.monotonic() - started) * 1000.0, budget)
                # The retry hint is IN THE MESSAGE as well as in `retry_after`:
                # the MCP tool surface has no status codes and no headers, so a
                # text-only transport still learns the code and the wait.
                raise StateWriteBusy(
                    f"{STATE_WRITE_BUSY_CODE}: another writer held the State write lock "
                    f"for the whole {budget:g} s budget; nothing was written, so retry the "
                    f"same request after {STATE_WRITE_BUSY_RETRY_AFTER} s") from error
        time.sleep(min(STATE_WRITE_LOCK_PAUSE_SECONDS, remaining))


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def key(value: str, label: str = "key") -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise StateGraphError(f"{label} must be 1-128 letters/digits/._-, starting with a letter or digit")
    return value


def text(value: str, label: str, maximum: int = 20000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise StateGraphError(f"{label} must be nonempty text of at most {maximum} characters")
    return value.strip()


def integer(value: int, label: str, low: int = 0, high: int = 1000000) -> int:
    if type(value) is not int or not low <= value <= high:
        raise StateGraphError(f"{label} must be an integer between {low} and {high}")
    return value


def contract(value: list[dict]) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        raise StateGraphError("acceptance requires 1-64 explicit checks; an empty contract cannot pass")
    checks, seen = [], set()
    for check in value:
        if not isinstance(check, dict) or set(check) - {"id", "kind", "description"}:
            raise StateGraphError("each check must contain only id, kind, description")
        cid = key(check.get("id"), "check id")
        kind = check.get("kind")
        if not isinstance(kind, str) or kind not in KINDS or cid in seen:
            raise StateGraphError("check kinds must be supported and IDs unique")
        seen.add(cid)
        checks.append({"id": cid, "kind": kind,
                       "description": text(check.get("description"), "check description", 2000)})
    return sorted(checks, key=lambda check: check["id"])


def dependencies(value: list[str]) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_NODES:
        raise StateGraphError("dependencies must be a bounded list")
    result = [key(v, "dependency") for v in value]
    if len(set(result)) != len(result):
        raise StateGraphError("duplicate dependencies")
    return sorted(result)


def _validate_dag(graph: dict[str, list[str]]) -> None:
    """Kahn traversal avoids recursion limits and rejects dangling references.

    Capacity is deliberately NOT checked here: MAX_NODES bounds ACTIVE nodes,
    this function sees only keys and edges, and a revise on a project whose
    closed rows exceed the budget must still be possible.
    """
    degree, children = {}, {k: [] for k in graph}
    for node, deps in graph.items():
        if node in deps:
            raise StateGraphError("a node cannot depend on itself")
        for dep in deps:
            if dep not in graph:
                raise StateGraphError(f"unknown dependency {dep!r} in this project")
            children[dep].append(node)
        degree[node] = len(deps)
    queue = deque(k for k, count in degree.items() if not count)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for child in children[node]:
            degree[child] -= 1
            if degree[child] == 0:
                queue.append(child)
    if visited != len(graph):
        raise StateGraphError("dependency cycle; use a workflow loop, not a cyclic state dependency")


def check_facet(value, label: str = "facet"):
    if value is None:
        return None
    if not isinstance(value, str) or value not in FACETS:
        raise StateGraphError(f"{label} must be one of {sorted(FACETS)}")
    return value


def facet_violations(facets: dict[str, str | None], graph: dict[str, list[str]]) -> list[str]:
    """Every rule about facets, as messages that name the fix.

    A rule the director cannot repair from its error text costs one rework
    round per violation forever, so each message says what to create or
    re-point. Pure: the store calls it inside a transaction, `facet_lint`
    calls it on a snapshot, and the migration dry-run calls it on a plan.
    """
    problems = []
    for node, own in facets.items():
        for suffix, expected in FACET_SUFFIXES.items():
            if node.endswith(suffix) and own is not None and own != expected:
                problems.append(f"`{node}` ends with {suffix} so its facet must be {expected}, not {own}")
        if own is None:
            continue
        stem = node[:-5] if node.endswith(".test") else node
        deps = set(graph.get(node, ()))
        for dep in sorted(deps):
            target = facets.get(dep)
            if target is None:
                problems.append(f"`{node}` ({own}) depends on `{dep}`, which has no facet yet; "
                                f"set_node_facet on `{dep}` first — dependencies are faceted bottom-up")
            elif own == "integration" or target in BUILDABLE:
                continue
            elif dep in (node + ".test", node + ".contract") or (node.endswith(".test") and dep == stem + ".contract"):
                continue
            else:
                problems.append(f"`{node}` ({own}) cannot depend on `{dep}` ({target}): only contract/design nodes may be "
                                f"built on. Create `{dep}.contract` (facet contract) holding {dep}'s interface + stub/fake and "
                                f"point this edge at it, or make `{node}` facet integration if it truly needs {dep}'s implementation")
        if own in {"content", "test"}:
            for sibling in (stem + ".contract",) + ((node + ".test",) if own == "content" else ()):
                if sibling in facets and sibling != node and sibling not in deps:
                    problems.append(f"`{node}` has `{sibling}` but does not depend on it; add the dependency so "
                                    f"contract → test → implementation is the accepted order")
    return problems


def facet_stem(node_key: str, facets: dict[str, str | None]) -> str:
    """`x.contract` / `x.test` belong to `x`; everything else is its own goal."""
    if facets.get(node_key) == "contract" and node_key.endswith(".contract"):
        return node_key[:-len(".contract")]
    if facets.get(node_key) == "test" and node_key.endswith(".test"):
        return node_key[:-len(".test")]
    return node_key


def shipping_gaps(facets: dict[str, str | None], graph: dict[str, list[str]]) -> dict[str, list[str]]:
    """R3 — what each integration node composes but forgot to depend on.

    R1 turns `B → A` into `B → A.contract`, and with it the old transitive
    "everything below must be built" property disappears: a release gate that
    used to reach twelve implementations through implementation chains now
    reaches their contracts and nothing else, and R1/R2 cannot see it (found by
    the director's review, 2026-09-09). The rule that restores it: an
    integration node depends directly on the implementation of every contract
    in its transitive closure. Reported as a warning, not a rejection — an
    integration node is edited one edge at a time, and a rule that cannot be
    satisfied incrementally is a rule that gets worked around.
    """
    gaps = {}
    for node, own in facets.items():
        if own != "integration":
            continue
        seen, stack = set(), list(graph.get(node, ()))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(graph.get(current, ()))
        direct = set(graph.get(node, ()))
        missing = sorted({facet_stem(c, facets) for c in seen if facets.get(c) == "contract"
                          and facet_stem(c, facets) in facets and facets.get(facet_stem(c, facets)) != "contract"
                          and facet_stem(c, facets) != node and facet_stem(c, facets) not in direct})
        if missing:
            gaps[node] = missing
    return gaps


def facet_warnings(facets: dict[str, str | None], graph: dict[str, list[str]]) -> list[str]:
    return [f"`{node}` (integration) builds on the contracts of {', '.join('`' + m + '`' for m in missing)} but does not "
            f"depend on their implementations; add those edges or the release closure silently drops them"
            for node, missing in shipping_gaps(facets, graph).items()]


SCHEMA = """
CREATE TABLE IF NOT EXISTS state_projects (
    project_id TEXT PRIMARY KEY, title TEXT NOT NULL,
    source_project_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state_nodes (
    project_id TEXT NOT NULL, node_key TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision > 0),
    goal TEXT NOT NULL, contract_json TEXT NOT NULL, contract_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('OPEN','CANDIDATE','VERIFIED','STALE','SUPERSEDED')),
    priority INTEGER NOT NULL DEFAULT 0, verified_receipt TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id,node_key),
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE TABLE IF NOT EXISTS state_dependencies (
    project_id TEXT NOT NULL, node_key TEXT NOT NULL, dependency_key TEXT NOT NULL,
    PRIMARY KEY(project_id,node_key,dependency_key),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key),
    FOREIGN KEY(project_id,dependency_key) REFERENCES state_nodes(project_id,node_key),
    CHECK(node_key != dependency_key)
);
CREATE TABLE IF NOT EXISTS state_node_revisions (
    project_id TEXT NOT NULL, node_key TEXT NOT NULL, revision INTEGER NOT NULL,
    goal TEXT NOT NULL, contract_json TEXT NOT NULL, contract_hash TEXT NOT NULL,
    dependencies_json TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(project_id,node_key,revision),
    FOREIGN KEY(project_id,node_key) REFERENCES state_nodes(project_id,node_key)
);
CREATE TABLE IF NOT EXISTS state_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
    node_key TEXT, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
CREATE INDEX IF NOT EXISTS state_events_project ON state_events(project_id,seq);
CREATE INDEX IF NOT EXISTS state_dependencies_reverse ON state_dependencies(project_id,dependency_key);
CREATE TRIGGER IF NOT EXISTS state_events_no_update BEFORE UPDATE ON state_events
BEGIN SELECT RAISE(ABORT,'state events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_events_no_delete BEFORE DELETE ON state_events
BEGIN SELECT RAISE(ABORT,'state events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_revisions_no_update BEFORE UPDATE ON state_node_revisions
BEGIN SELECT RAISE(ABORT,'state revisions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS state_revisions_no_delete BEFORE DELETE ON state_node_revisions
BEGIN SELECT RAISE(ABORT,'state revisions are append-only'); END;
CREATE TABLE IF NOT EXISTS state_project_access (
    project_id TEXT PRIMARY KEY,
    visibility TEXT NOT NULL CHECK(visibility IN ('private','public')),
    opened_by TEXT, opened_at TEXT, changed_by TEXT NOT NULL, changed_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
-- The owner's ARCHIVE of one project's listing (ARCHIVED_PROJECT_SQL). A single
-- row per project: `archived` is the state, the rest is who decided it, when and
-- why. Unarchiving flips the flag back and keeps the row, so neither direction
-- deletes anything - absence of a row is simply "not archived", the same
-- default-by-absence the access table above uses. Created additively: a database
-- written by the previous code gains an EMPTY table and therefore an identical
-- project list.
CREATE TABLE IF NOT EXISTS state_project_archive (
    project_id TEXT PRIMARY KEY,
    archived INTEGER NOT NULL CHECK(archived IN (0,1)),
    reason TEXT NOT NULL, actor TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES state_projects(project_id)
);
"""

# A project is ARCHIVED while its `state_project_archive` row says so. The row
# is the owner's LISTING decision - recorded with who decided, when and why, like
# `state_project_access` beside it - and nothing else in the database moves: every
# state_projects, state_nodes, state_attempts, state_evidence and access row stays
# exactly where it is, and get_project / get_graph / project_overview keep
# resolving. It is deliberately NOT a third visibility: archiving is not
# unpublishing (`close_project` is), which is why the predicate below is applied
# by the TRUSTED listing only and the public listing keeps its untouched SQL. And
# it is its own table rather than a column, so the one-writer rule the access
# table is tested for ("only set_project_access writes it") still holds.
ARCHIVED_PROJECT_SQL = ("NOT EXISTS(SELECT 1 FROM state_project_archive a "
                        "WHERE a.project_id=p.project_id AND a.archived=1)")


def _refuse_issue_work_edges(nodes: dict, deps) -> None:
    """An issue work item is outside the DAG: nothing may be built on it."""
    for dep in deps:
        if (nodes.get(dep) or {}).get("issue_id"):
            raise StateConflict(f"{dep} is the work item of issue {nodes[dep]['issue_id']}, not a DAG node; "
                                "nothing can depend on it")


def issue_work_entry(node: dict) -> dict:
    """The compact listing of one issue work item beside the DAG."""
    return {k: node.get(k) for k in ("node_key", "issue_id", "revision", "status", "priority",
                                     "readiness", "next_action", "verified_receipt", "updated_at")}


def initialize_graph_schema(db) -> None:
    """Create or migrate the graph and metadata tables on ``db``."""
    with db.get_connection() as conn:
        from core.state_metadata import SCHEMA as METADATA_SCHEMA
        conn.executescript(SCHEMA + METADATA_SCHEMA)
        # Additive: existing rows stay NULL (legacy, exempt from facet rules).
        # Each add tolerates a concurrent writer that already added the column
        # (core/state_schema_migration.py); nothing else is absorbed.
        add_column_if_missing(conn, "state_nodes", "facet", "TEXT "
                              "CHECK(facet IN ('design','contract','test','content','integration'))")
        # Legacy column (design/multi-driver-coop.md §9.1), kept so old and fresh
        # databases share one shape; ignored since multi_driver is always on.
        add_column_if_missing(conn, "state_project_policy", "multi_driver", "TEXT NOT NULL "
                              "DEFAULT 'off' CHECK(multi_driver IN ('off','on'))")
        # Additive (design §7.2, P4): every existing project keeps review_independence=off.
        add_column_if_missing(conn, "state_project_enforcement", "review_independence", "TEXT NOT NULL "
                              "DEFAULT 'off' CHECK(review_independence IN ('off','advisory'))")
        # Additive: an issue work item is a node that carries one issue's fix
        # through the ordinary claim/attempt/evidence/receipt path but is not part
        # of the DAG (no edges, not on the frontier or in graph/overview counts).
        # Existing rows stay NULL = an ordinary DAG node.
        add_column_if_missing(conn, "state_nodes", "issue_id", "TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS state_nodes_one_live_issue_work "
                     "ON state_nodes(project_id,issue_id) WHERE issue_id IS NOT NULL AND status!='SUPERSEDED'")
        conn.commit()


def initialize_state_schema(db, once=None) -> bool:
    """Create or migrate EVERY State table on ``db``, the caller's own handle.

    A leaf built on a store with a real handle creates its own tables, as it
    always has (so a leaf's migration still runs when that leaf is built). A
    store that is NOT trusted runs this instead, on the handle it was given and
    before it drops it: an ``UntrustedDatabase`` refuses schema changes, so the
    leaves built on it could not, and no untrusted object carries a way to run
    DDL.

    With ``once`` (``core.state_schema_setup.once``) each part runs once per
    process per database file, under the name its leaf uses for the same setup.
    Returns whether the attempt part ran in this call.
    """
    run = once or (lambda _db, _name, setup, *args: setup(*args) or True)
    run(db, "graph", initialize_graph_schema, db)
    from core.state_attempts import SCHEMA as ATTEMPT_SCHEMA
    from core.state_attempt_schema import initialize as initialize_attempts
    attempts_ran = run(db, "attempts", initialize_attempts, db, ATTEMPT_SCHEMA)
    from core.state_design import initialize as initialize_design
    run(db, "design", initialize_design, db)
    from core.state_driver_notes import initialize as initialize_notes
    run(db, "driver_notes", initialize_notes, db)
    from core.state_issues import initialize as initialize_issues
    run(db, "issues", initialize_issues, db)
    from core.director_messaging import initialize as initialize_messaging
    run(db, "director_messaging", initialize_messaging, db)
    from core.state_claims import initialize as initialize_claims
    run(db, "claims", initialize_claims, db)
    from core.state_subagents import initialize as initialize_subagents
    run(db, "subagents", initialize_subagents, db)
    from core.state_handoffs import initialize as initialize_handoffs
    run(db, "handoffs", initialize_handoffs, db)
    return attempts_ran


class StateGraphStore:
    """One database handle over the State DAG tables.

    Which rows exist for this store is decided by its HANDLE. A store that
    declared ``project_read_trusted=True`` on a real handle keeps that handle.
    Every other store - one that declared nothing, declared False, or was
    built on an ``UntrustedDatabase`` - holds only an ``UntrustedDatabase``
    (``core.state_privacy``), whose connections read public tables, the public
    part of private ones, and nothing else, and which cannot write.
    """
    def __init__(self, db, project_read_trusted: bool = False):
        """Use an explicitly supplied DBManager; never resolve a production path."""
        if isinstance(db, UntrustedDatabase):
            # Already untrusted: a declaration cannot turn a path-only handle
            # back into a real one, and the schema was made when it was.
            self.project_read_trusted = False
            self.db = db
            return
        # Only an explicit True is trusted; silence is not trust.
        self.project_read_trusted = project_read_trusted is True
        # Schema setup runs once per process per database file (core.state_schema_setup).
        from core.state_schema_setup import once
        if self.project_read_trusted:
            once(db, "graph", initialize_graph_schema, db)
            self.db = db
        else:
            if not initialize_state_schema(db, once):
                # The attempt foreign-key verification stays per request (iss-5de9f15b64f54027).
                from core.state_attempts import SCHEMA as ATTEMPT_SCHEMA
                from core.state_attempt_schema import initialize as initialize_attempts
                initialize_attempts(db, ATTEMPT_SCHEMA, references_only=True)
            self.db = UntrustedDatabase(db.db_path)

    @contextmanager
    def transaction(self, *, write: bool = False, notebook: str | None = None):
        """One SQLite transaction on this store's handle.

        ``notebook`` names the project whose notebook a notebook read needs; on
        an untrusted handle those rows exist only when that project is opened.
        An untrusted store cannot open a write transaction: every transport
        writer-gates writes before a service exists, and an untrusted object
        must carry no write path.

        A WRITE takes its lock through ``_begin_write``, which retries only
        ``BEGIN IMMEDIATE`` within a bounded budget and raises ``StateWriteBusy``
        when it expires. The ``try`` that rolls back and the body itself start
        AFTER that call on purpose: a failure inside the body - a constraint
        violation, a refusal - propagates untouched and fires exactly once, and
        the lock wait is never repeated around it.
        """
        untrusted = isinstance(self.db, UntrustedDatabase)
        if write and untrusted:
            from core.state_commands import ProjectPrivate
            raise ProjectPrivate()
        with (self.db.get_connection(notebook=notebook) if untrusted
              else self.db.get_connection()) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            if not write:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("BEGIN")
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                return
            started = time.monotonic()
            _begin_write(conn)
            acquire_ms = (time.monotonic() - started) * 1000.0
            body_started = time.monotonic()
            body_ms = commit_ms = rollback_ms = 0.0
            try:
                try:
                    before_event = conn.execute(
                        "SELECT COALESCE(MAX(seq),0) FROM state_events").fetchone()[0]
                    yield conn
                    after_event = conn.execute(
                        "SELECT COALESCE(MAX(seq),0) FROM state_events").fetchone()[0]
                finally:
                    body_ms = (time.monotonic() - body_started) * 1000.0
                commit_started = time.monotonic()
                try:
                    conn.commit()
                finally:
                    commit_ms = (time.monotonic() - commit_started) * 1000.0
                if after_event != before_event:
                    from core.state_changes import notify
                    notify(self.db.db_path)
            except BaseException:
                rollback_started = time.monotonic()
                try:
                    conn.rollback()
                finally:
                    rollback_ms = (time.monotonic() - rollback_started) * 1000.0
                    _maybe_log_slow_write(
                        conn, acquire_ms, body_ms, commit_ms, rollback_ms,
                        (time.monotonic() - started) * 1000.0)
                raise
            _maybe_log_slow_write(
                conn, acquire_ms, body_ms, commit_ms, rollback_ms,
                (time.monotonic() - started) * 1000.0)

    @staticmethod
    def _project(conn, project_id):
        row = conn.execute("SELECT * FROM state_projects WHERE project_id=?", (key(project_id),)).fetchone()
        if row is None:
            raise StateNotFound(f"state project {project_id!r} not found")
        return dict(row)

    @staticmethod
    def _node(conn, project_id, node_key):
        row = conn.execute("SELECT * FROM state_nodes WHERE project_id=? AND node_key=?",
                           (key(project_id), key(node_key))).fetchone()
        if row is None:
            raise StateNotFound(f"state node {project_id}/{node_key} not found")
        return dict(row)

    @staticmethod
    def _event(conn, project_id, node_key, event_type, payload):
        conn.execute("INSERT INTO state_events(project_id,node_key,event_type,payload_json,created_at) "
                     "VALUES(?,?,?,?,?)", (project_id, node_key, event_type, canonical(payload), now()))

    @staticmethod
    def _graph(conn, project_id):
        nodes = {r["node_key"]: dict(r) for r in conn.execute(
            "SELECT * FROM state_nodes WHERE project_id=?", (project_id,))}
        edges = {k: [] for k in nodes}
        for row in conn.execute("SELECT node_key,dependency_key FROM state_dependencies WHERE project_id=? "
                                "ORDER BY dependency_key", (project_id,)):
            edges[row["node_key"]].append(row["dependency_key"])
        return nodes, edges

    @staticmethod
    def _snapshot_revision(conn, node, deps):
        conn.execute("INSERT INTO state_node_revisions VALUES(?,?,?,?,?,?,?,?)",
                     (node["project_id"], node["node_key"], node["revision"], node["goal"],
                      node["contract_json"], node["contract_hash"], canonical(deps), now()))

    def create_project(self, project_id: str, title: str, source_project_id: str | None = None) -> dict:
        key(project_id)
        title = text(title, "title", 400)
        if source_project_id is not None:
            key(source_project_id, "source project")
        with self.transaction(write=True) as conn:
            return self._create_project(conn, project_id, title, source_project_id)

    def _create_project(self, conn, project_id, title, source_project_id):
        """`create_project` on the caller's connection (its transaction), so a
        caller can create a project and its first nodes in ONE transaction
        (an approved steward proposal, core/state_steward.py)."""
        existing = conn.execute("SELECT * FROM state_projects WHERE project_id=?", (project_id,)).fetchone()
        if existing:
            if existing["title"] != title or existing["source_project_id"] != source_project_id:
                raise StateConflict("project identity already exists with different settings")
            return dict(existing)
        conn.execute("INSERT INTO state_projects VALUES(?,?,?,?)", (project_id, title, source_project_id, now()))
        self._event(conn, project_id, None, "project_created", {"title": title, "source_project_id": source_project_id})
        return self._project(conn, project_id)

    def list_projects(self, public_only: bool | None = None) -> list[dict]:
        """A store that is not trusted lists only opened projects.

        On an untrusted store ``public_only`` is always on, whatever the caller
        passes: silence is not trust, and an undeclared store - the one a
        rebuilt leaf would hand out - cannot name a project nobody opened. A
        trusted store lists everything it has not been asked to hide: an
        ARCHIVED project (``ARCHIVED_PROJECT_SQL``) is left out of the TRUSTED
        answer, because hiding it from the owner's own list is the whole point of
        archiving. With ``public_only``, visibility is part of the SQL itself:
        the rows an anonymous caller must not know about are excluded BEFORE any
        caller pages or counts, so a page's size, cursor and emptiness are
        byte-identical whether or not private projects exist in this database.
        The PUBLIC answer is deliberately the same SQL it was before archiving
        existed: archiving is not unpublishing.
        """
        if not self.project_read_trusted:
            public_only = True
        elif public_only is None:
            public_only = False
        where = ("WHERE EXISTS(SELECT 1 FROM state_project_access a "
                 "WHERE a.project_id=p.project_id AND a.visibility='public')") if public_only \
            else f"WHERE {ARCHIVED_PROJECT_SQL}"
        with self.transaction() as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM state_projects p {where} ORDER BY p.project_id")]

    def get_project(self, project_id: str) -> dict:
        with self.transaction() as conn:
            return self._project(conn, project_id)

    @writer_only_read("project_visibility")
    def get_project_access(self, project_id: str) -> dict:
        """Current visibility and the record of who changed it and when.

        Private is the DEFAULT, expressed as the ABSENCE of a row — not a value
        somebody must remember to write and not a list of ids in a config file.
        The mechanism decides, so a project created a minute ago is private the
        instant it exists, and `list_projects`/aggregates can ask this to filter.
        """
        with self.transaction() as conn:
            self._project(conn, project_id)
            return self._access(conn, project_id)

    @staticmethod
    def _access(conn, project_id) -> dict:
        row = conn.execute("SELECT * FROM state_project_access WHERE project_id=?",
                           (key(project_id),)).fetchone()
        if row is None:
            return {"project_id": key(project_id), "visibility": "private",
                    "opened_by": None, "opened_at": None,
                    "changed_by": None, "changed_at": None}
        return dict(row)

    @staticmethod
    def _visibility(conn, project_id) -> str:
        row = conn.execute("SELECT visibility FROM state_project_access WHERE project_id=?",
                           (key(project_id),)).fetchone()
        return row["visibility"] if row else "private"

    def is_project_public(self, project_id: str) -> bool:
        with self.transaction() as conn:
            return self._visibility(conn, project_id) == "public"

    def public_project_ids(self) -> set:
        """The set of explicitly-opened projects. No row means private."""
        with self.transaction() as conn:
            return {r["project_id"] for r in conn.execute(
                "SELECT project_id FROM state_project_access WHERE visibility='public'")}

    def set_project_access(self, project_id: str, visibility: str, actor: str) -> dict:
        """The ONLY writer of the visibility table, so no other action can open a
        project as a side effect. Recording who and when makes it a decision,
        not a flag; closing is the same kind of recorded write.

        Archiving is the other listing decision and deliberately does NOT share
        this table: `set_project_archive` writes `state_project_archive`, so this
        rule keeps holding and an archive can never open or close a project."""
        if visibility not in {"private", "public"}:
            raise StateGraphError("visibility must be 'private' or 'public'")
        pid = key(project_id)
        stamp = now()
        with self.transaction(write=True) as conn:
            self._project(conn, pid)
            row = conn.execute("SELECT * FROM state_project_access WHERE project_id=?",
                               (pid,)).fetchone()
            opened_by = row["opened_by"] if row else None
            opened_at = row["opened_at"] if row else None
            if visibility == "public" and (row is None or row["visibility"] != "public"):
                opened_by, opened_at = actor, stamp
            conn.execute(
                "INSERT INTO state_project_access(project_id,visibility,opened_by,opened_at,"
                "changed_by,changed_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET visibility=excluded.visibility,"
                "opened_by=excluded.opened_by,opened_at=excluded.opened_at,"
                "changed_by=excluded.changed_by,changed_at=excluded.changed_at",
                (pid, visibility, opened_by, opened_at, actor, stamp))
            self._event(conn, pid, None,
                        "project_opened" if visibility == "public" else "project_closed",
                        {"visibility": visibility, "actor": actor})
            return self._access(conn, pid)

    def is_project_archived(self, project_id: str) -> bool:
        """Whether the owner has archived this project's listing entry."""
        with self.transaction() as conn:
            return self._archived(conn, project_id)

    @staticmethod
    def _archived(conn, project_id) -> bool:
        row = conn.execute("SELECT archived FROM state_project_archive WHERE project_id=?",
                           (key(project_id),)).fetchone()
        return bool(row and row["archived"])

    def _archive_record(self, conn, project_id, changed: bool) -> dict:
        row = conn.execute("SELECT * FROM state_project_archive WHERE project_id=?",
                           (key(project_id),)).fetchone()
        record = {} if row is None else {key_: row[key_] for key_ in
                                         ("project_id", "reason", "actor", "updated_at")}
        return {**record, "project_id": key(project_id),
                "archived": bool(row and row["archived"]), "changed": changed}

    def set_project_archive(self, project_id: str, archived: bool, actor: str, reason: str = "") -> dict:
        """Record (or clear) the owner's ARCHIVE of one project's listing.

        The sibling of ``set_project_access`` - a recorded LISTING decision, not a
        change to any project fact: the node, attempt, evidence, dependency and
        access rows are untouched, so an archived project keeps resolving through
        ``get_project``/``get_graph``/``project_overview`` and is simply not
        returned by ``list_projects`` (or, with the same predicate, the trusted
        paged catalog). Unarchiving flips the flag back; the row records who
        decided last, when and why, and the event log keeps every decision, so
        neither direction deletes anything.

        A decision that changes nothing is a no-op: the row and the event log are
        left exactly as they were. It cannot open or close a project - this is a
        different table from ``state_project_access``, whose visibility this write
        never touches.
        """
        with self.transaction(write=True) as conn:
            return self._set_project_archive(conn, project_id, archived, actor, reason)

    def _set_project_archive(self, conn, project_id: str, archived: bool, actor: str, reason: str = "") -> dict:
        """`set_project_archive` on the caller's write transaction: the steward's
        approved archive proposal writes it together with the proposal's result."""
        if type(archived) is not bool:
            raise StateGraphError("archived must be a boolean")
        actor = text(actor, "actor", 320)
        pid = key(project_id)
        stamp = now()
        self._project(conn, pid)
        if self._archived(conn, pid) == archived:
            return self._archive_record(conn, pid, changed=False)
        conn.execute(
            "INSERT INTO state_project_archive(project_id,archived,reason,actor,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET archived=excluded.archived,"
            "reason=excluded.reason,actor=excluded.actor,updated_at=excluded.updated_at",
            (pid, int(archived), reason, actor, stamp))
        self._event(conn, pid, None,
                    "project_archived" if archived else "project_unarchived",
                    {"archived": archived, "reason": reason, "actor": actor})
        return self._archive_record(conn, pid, changed=True)

    def project_for_attempt(self, attempt_id: str):
        with self.transaction() as conn:
            row = conn.execute("SELECT project_id FROM state_attempts WHERE attempt_id=?",
                               (key(attempt_id),)).fetchone()
        return row["project_id"] if row else None

    def projects_for_run(self, run_id: str) -> set:
        rid = key(run_id)
        with self.transaction() as conn:
            ids = {r["project_id"] for r in conn.execute(
                "SELECT project_id FROM state_attempts WHERE run_id=?", (rid,))}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='state_history_links'").fetchone():
                ids |= {r["project_id"] for r in conn.execute(
                    "SELECT project_id FROM state_history_links WHERE kind='run' AND ref=?", (rid,))}
        return ids

    def _add(self, conn, project_id, specs):
        self._project(conn, project_id)
        if not isinstance(specs, list) or not 1 <= len(specs) <= 200:
            raise StateGraphError("add_nodes requires 1-200 nodes per transaction")
        old, graph = self._graph(conn, project_id)
        facets = {k: n.get("facet") for k, n in old.items()}
        prepared = []
        for spec in specs:
            if not isinstance(spec, dict) or set(spec) - {"key", "goal", "acceptance", "dependencies", "priority", "facet"}:
                raise StateGraphError("unknown node fields; workflow progress is not a state-node property")
            nk = key(spec.get("key"), "node key")
            if nk in graph:
                raise StateConflict(f"duplicate node key {nk!r}")
            goal = text(spec.get("goal"), "goal")
            checks = contract(spec.get("acceptance"))
            deps = dependencies(spec.get("dependencies", []))
            priority = integer(spec.get("priority", 0), "priority", -100000, 100000)
            own = check_facet(spec.get("facet"))
            if any(old.get(d, {}).get("status") == "SUPERSEDED" for d in deps):
                raise StateConflict("cannot depend on a superseded node")
            _refuse_issue_work_edges(old, deps)
            graph[nk] = deps
            facets[nk] = own
            prepared.append((nk, goal, checks, deps, priority, own))
        _validate_dag(graph)
        self._check_active_capacity(conn, project_id, len(prepared))
        self._check_facets(facets, graph)
        # All nodes first: forward references in a batch are legitimate.
        for nk, goal, checks, deps, priority, own in prepared:
            stamp = now()
            conn.execute("INSERT INTO state_nodes(project_id,node_key,revision,goal,contract_json,contract_hash,status,"
                         "priority,verified_receipt,created_at,updated_at,facet) VALUES(?,?,?,?,?,?,'OPEN',?,NULL,?,?,?)",
                         (project_id, nk, 1, goal, canonical(checks), digest(checks), priority, stamp, stamp, own))
        for nk, goal, checks, deps, priority, own in prepared:
            conn.executemany("INSERT INTO state_dependencies VALUES(?,?,?)", [(project_id, nk, dep) for dep in deps])
            self._snapshot_revision(conn, self._node(conn, project_id, nk), deps)
            self._event(conn, project_id, nk, "node_created", {"revision": 1, "dependencies": deps,
                                                                "contract_hash": digest(checks), "facet": own})
        return [nk for nk, *_ in prepared]

    def _check_active_capacity(self, conn, project_id, adding: int = 1) -> None:
        """Refuse creating nodes when the ACTIVE budget would be exceeded.

        The cap is a budget on work in flight and outstanding, so a closed node
        (CLOSED_STATUSES) costs nothing: otherwise a project that has delivered
        MAX_NODES goals can never record another one. The refusal names both
        sides so the reader can tell "the project is genuinely full" from "the
        history is long".
        """
        if adding <= 0:
            return
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM state_nodes WHERE project_id=? GROUP BY status",
            (project_id,))}
        active = sum(n for status, n in counts.items() if status not in CLOSED_STATUSES)
        closed = sum(n for status, n in counts.items() if status in CLOSED_STATUSES)
        if active + adding > MAX_NODES:
            raise StateGraphError(
                f"a project supports at most {MAX_NODES} active nodes: {active} active now, "
                f"creating {adding} more would exceed it ({closed} closed nodes are history and do "
                "not count; they stay readable through get_node and searchable through search_nodes)")

    def _add_issue_work(self, conn, project_id, issue_id, node_key, goal, checks, priority):
        """Insert one issue work item: an OPEN node with no edges and no facet,
        marked with the issue it fixes. The caller (StateIssues.start_work)
        owns the issue-side checks and links."""
        nk = key(node_key, "node key")
        if conn.execute("SELECT 1 FROM state_nodes WHERE project_id=? AND node_key=?",
                        (project_id, nk)).fetchone():
            raise StateConflict(f"duplicate node key {nk!r}")
        self._check_active_capacity(conn, project_id, 1)
        checks = contract(checks)
        stamp = now()
        conn.execute("INSERT INTO state_nodes(project_id,node_key,revision,goal,contract_json,contract_hash,status,"
                     "priority,verified_receipt,created_at,updated_at,facet,issue_id) "
                     "VALUES(?,?,?,?,?,?,'OPEN',?,NULL,?,?,NULL,?)",
                     (project_id, nk, 1, text(goal, "goal"), canonical(checks), digest(checks),
                      integer(priority, "priority", -100000, 100000), stamp, stamp, issue_id))
        self._snapshot_revision(conn, self._node(conn, project_id, nk), [])
        self._event(conn, project_id, nk, "node_created", {"revision": 1, "dependencies": [],
                                                            "contract_hash": digest(checks), "facet": None,
                                                            "issue_id": issue_id})
        return nk

    @staticmethod
    def _check_facets(facets, graph):
        problems = facet_violations(facets, graph)
        if problems:
            raise StateGraphError("facet rules: " + " | ".join(problems[:5]) +
                                  (f" | (+{len(problems) - 5} more; see facet_lint)" if len(problems) > 5 else ""))

    def set_node_facet(self, project_id: str, node_key: str, facet: str) -> dict:
        """Label a node. No revision: a label is not a contract change.

        NULL → value is the migration path. Re-labelling is allowed only while
        nothing has been ACCEPTED under the old label — a verified receipt was
        granted against what the node was, and re-judging that is a new node's
        job — and only if every edge in the graph is still legal afterwards,
        so a node others already build on cannot quietly become `content`.
        (The first version refused any re-label; the director's review then
        found a package gate migrated as `content`, and superseding a node to
        fix a label is the wrong size of correction.)
        """
        with self.transaction(write=True) as conn:
            return self._set_facet(conn, project_id, node_key, facet)

    def _set_facet(self, conn, project_id, node_key, facet) -> dict:
        own = check_facet(facet)
        if own is None:
            raise StateGraphError("facet is required")
        node = self._node(conn, project_id, node_key)
        previous = node.get("facet")
        if previous == own:
            return {"key": node_key, "facet": own, "changed": False}
        if previous is not None and node.get("verified_receipt"):
            raise StateConflict(f"`{node_key}` was accepted as {previous}; a verified node keeps its facet — "
                                f"supersede it and create the {own} node")
        nodes, graph = self._graph(conn, project_id)
        facets = {k: n.get("facet") for k, n in nodes.items()}
        facets[node_key] = own
        # Dependents were accepted against the old label (or none); every
        # edge must still be legal under the new one.
        self._check_facets(facets, graph)
        conn.execute("UPDATE state_nodes SET facet=?,updated_at=? WHERE project_id=? AND node_key=?",
                     (own, now(), project_id, node_key))
        self._event(conn, project_id, node_key, "node_facet_set",
                    {"facet": own, "previous": previous, "revision": node["revision"]})
        return {"key": node_key, "facet": own, "previous": previous, "changed": True}

    def set_node_priority(self, project_id: str, node_key: str, priority: int, expected_priority: int,
                          reason: str, actor: str | None = None,
                          director_identity: str | None = None) -> dict:
        """Change ONLY scheduling priority, under a compare-and-swap on the current value.

        ``priority`` orders the selection surfaces (frontier, overview); it is
        not part of a node's acceptance contract. The write is a CAS: a stale
        ``expected_priority`` refuses with nothing written, and re-setting the
        current value is a no-op that obeys the CAS but emits no change event.
        A real change updates ``priority`` and ``updated_at`` only and appends
        one ``node_priority_set`` event. Identity, revision, contract hash,
        status, dependencies, acceptance, evidence, receipts and every running
        attempt are untouched; a SUPERSEDED node stays superseded and is never
        resurrected by a scheduling change.
        """
        priority = integer(priority, "priority", -100000, 100000)
        expected = integer(expected_priority, "expected_priority", -100000, 100000)
        reason = text(reason, "priority reason", 4000)
        with self.transaction(write=True) as conn:
            node = self._node(conn, project_id, node_key)
            current = node["priority"]
            if current != expected:
                raise StateConflict("node priority changed; reload before reprioritizing")
            if current == priority:
                return {"key": node_key, "priority": priority, "previous": current,
                        "revision": node["revision"], "changed": False}
            conn.execute("UPDATE state_nodes SET priority=?,updated_at=? WHERE project_id=? AND node_key=?",
                         (priority, now(), project_id, node_key))
            payload = {"previous": current, "current": priority, "revision": node["revision"],
                       "reason": reason}
            if actor is not None:
                payload["actor"] = actor
            if director_identity is not None:
                payload["director_identity"] = director_identity
            self._event(conn, project_id, node_key, "node_priority_set", payload)
            return {"key": node_key, "priority": priority, "previous": current,
                    "revision": node["revision"], "changed": True}

    def facet_lint(self, project_id: str) -> dict:
        """The same rules, read-only, over the whole project including legacy nodes."""

        with self.transaction() as conn:
            self._project(conn, project_id)
            nodes, graph = self._graph(conn, project_id)
        facets = {k: n.get("facet") for k, n in nodes.items()}
        return {"violations": facet_violations(facets, graph), "warnings": facet_warnings(facets, graph),
                "shipping_gaps": shipping_gaps(facets, graph),
                "faceted": sum(1 for f in facets.values() if f), "legacy": sum(1 for f in facets.values() if not f),
                "facets": {k: f for k, f in sorted(facets.items()) if f}}

    def add_nodes(self, project_id: str, nodes: list[dict]) -> dict:
        with self.transaction(write=True) as conn:
            keys = self._add(conn, project_id, nodes)
        return {"created": keys}

    @staticmethod
    def _invalidate(conn, project_id, node_key):
        rows = conn.execute("WITH RECURSIVE affected(k) AS (SELECT ? UNION "
                            "SELECT d.node_key FROM state_dependencies d JOIN affected a ON d.dependency_key=a.k "
                            "WHERE d.project_id=?) SELECT k FROM affected", (node_key, project_id)).fetchall()
        keys = sorted(r[0] for r in rows)
        conn.executemany("UPDATE state_nodes SET status='STALE',verified_receipt=NULL,updated_at=? "
                         "WHERE project_id=? AND node_key=? AND status!='SUPERSEDED'",
                         [(now(), project_id, k) for k in keys])
        return keys

    def _revise(self, conn, project_id, node_key, expected_revision, *, reason, goal=None, acceptance=None, deps=None):
        old = self._node(conn, project_id, node_key)
        integer(expected_revision, "expected_revision", 1)
        reason = text(reason, "revision reason", 4000)
        if old["revision"] != expected_revision:
            raise StateConflict("node revision changed; reload before editing")
        if old["status"] == "SUPERSEDED":
            raise StateConflict("a superseded node cannot be revised")
        nodes, graph = self._graph(conn, project_id)
        if deps is not None:
            graph[node_key] = dependencies(deps)
        if any(nodes[d]["status"] == "SUPERSEDED" for d in graph[node_key] if d in nodes):
            raise StateConflict("cannot depend on a superseded node")
        if old.get("issue_id") and graph[node_key]:
            raise StateConflict(f"{node_key} is the work item of issue {old['issue_id']}; "
                                "an issue work item has no dependencies")
        _refuse_issue_work_edges(nodes, graph[node_key])
        _validate_dag(graph)
        self._check_facets({k: n.get("facet") for k, n in nodes.items()}, graph)
        new_goal = text(goal, "goal") if goal is not None else old["goal"]
        checks = contract(acceptance) if acceptance is not None else json.loads(old["contract_json"])
        revision = expected_revision + 1
        affected = self._invalidate(conn, project_id, node_key)
        conn.execute("UPDATE state_nodes SET revision=?,goal=?,contract_json=?,contract_hash=?,updated_at=? "
                     "WHERE project_id=? AND node_key=?",
                     (revision, new_goal, canonical(checks), digest(checks), now(), project_id, node_key))
        conn.execute("DELETE FROM state_dependencies WHERE project_id=? AND node_key=?", (project_id, node_key))
        conn.executemany("INSERT INTO state_dependencies VALUES(?,?,?)", [(project_id, node_key, dep) for dep in graph[node_key]])
        self._snapshot_revision(conn, self._node(conn, project_id, node_key), graph[node_key])
        self._event(conn, project_id, node_key, "node_revised", {"revision": revision, "reason": reason, "invalidated": affected})
        return {"key": node_key, "revision": revision, "invalidated": affected}

    def revise_node(self, project_id: str, node_key: str, expected_revision: int, reason: str,
                    *, goal: str | None = None, acceptance: list[dict] | None = None,
                    dependencies: list[str] | None = None) -> dict:
        with self.transaction(write=True) as conn:
            return self._revise(conn, project_id, node_key, expected_revision, reason=reason,
                                goal=goal, acceptance=acceptance, deps=dependencies)

    def split_node(self, project_id: str, node_key: str, expected_revision: int,
                   children: list[dict], reason: str) -> dict:
        """Add child goals and make the parent depend on them, atomically."""
        with self.transaction(write=True) as conn:
            return self._split(conn, project_id, node_key, expected_revision, children, reason)

    def _split(self, conn, project_id, node_key, expected_revision, children, reason) -> dict:
        if self._node(conn, project_id, node_key).get("issue_id"):
            raise StateConflict(f"{node_key} is an issue work item; it cannot be split into DAG nodes "
                                "(report the extra findings as issues instead)")
        new_keys = self._add(conn, project_id, children)
        _, graph = self._graph(conn, project_id)
        result = self._revise(conn, project_id, node_key, expected_revision, reason=reason,
                              deps=sorted(set(graph[node_key]) | set(new_keys)))
        return {**result, "children": new_keys}

    def supersede_node(self, project_id: str, node_key: str, expected_revision: int, reason: str) -> dict:
        with self.transaction(write=True) as conn:
            return self._supersede(conn, project_id, node_key, expected_revision, reason)

    def _supersede(self, conn, project_id, node_key, expected_revision, reason) -> dict:
        old = self._node(conn, project_id, node_key)
        integer(expected_revision, "expected_revision", 1)
        reason = text(reason, "supersession reason", 4000)
        if old["revision"] != expected_revision:
            raise StateConflict("node revision changed")
        if old["status"] == "SUPERSEDED":
            return {"key": node_key, "status": "SUPERSEDED", "changed": False}
        affected = self._invalidate(conn, project_id, node_key)
        conn.execute("UPDATE state_nodes SET status='SUPERSEDED',updated_at=? WHERE project_id=? AND node_key=?",
                     (now(), project_id, node_key))
        self._event(conn, project_id, node_key, "node_superseded", {"reason": reason, "invalidated": affected})
        return {"key": node_key, "status": "SUPERSEDED", "invalidated": affected}

    @staticmethod
    def dependency_snapshot(conn, project_id, node_key) -> dict:
        rows = conn.execute("SELECT n.node_key,n.revision,n.contract_hash,n.status,n.verified_receipt "
                            "FROM state_nodes n JOIN state_dependencies d "
                            "ON n.project_id=d.project_id AND n.node_key=d.dependency_key "
                            "WHERE d.project_id=? AND d.node_key=? ORDER BY n.node_key",
                            (project_id, node_key)).fetchall()
        return {r["node_key"]: dict(r) for r in rows}

    def _graph_view(self, conn, project_id):
        from core.state_metadata import project_policy
        project = self._project(conn, project_id)
        nodes, graph = self._graph(conn, project_id)
        policy = project_policy(conn, project_id)
        holds = {r["node_key"]: dict(r) for r in conn.execute(
            "SELECT * FROM state_node_holds WHERE project_id=?", (project_id,))}
        active, lapsed = set(), set()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_attempts'").fetchone():
            from core.state_claims import now_stamp
            current = now_stamp()
            for r in conn.execute("SELECT * FROM state_attempts WHERE project_id=? "
                                  "AND status IN ('reserved','launching','running','paused','unknown')", (project_id,)):
                active.add(r["node_key"])
                # A leased attempt whose lease ran out is still in progress (State
                # never infers the worker stopped); readiness only says so.
                expires = dict(r).get("lease_expires_at")
                if expires is not None and current >= expires:
                    lapsed.add(r["node_key"])
        result = []
        for nk, node in nodes.items():
            blocked_by = [d for d in graph[nk] if nodes[d]["status"] != "VERIFIED" or not nodes[d]["verified_receipt"]]
            own_hold = holds.get(nk, {"revision": 0, "held": 0, "reason": ""})
            hold = ({"scope": "project", **policy} if policy["dispatch"] != "active" else
                    {"scope": "node", **own_hold} if own_hold["held"] else None)
            item = dict(node)
            item["acceptance"] = json.loads(item.pop("contract_json"))
            item["dependencies"] = graph[nk]
            item["blocked_by"] = blocked_by
            item["hold"], item["node_hold"] = hold, own_hold
            item["readiness"] = ("closed" if node["status"] in CLOSED_STATUSES
                                 else "in_progress_lease_expired" if nk in lapsed
                                 else "in_progress" if nk in active else "held" if hold
                                 else "blocked" if blocked_by else "ready")
            item["next_action"] = ready_next_action(node["status"], item["readiness"])
            result.append(item)
        return {"project": project, "nodes": sorted(result, key=lambda n: (-n["priority"], n["node_key"]))}

    def search_nodes(self, project_id: str, query: str, limit: int = 20) -> dict:
        """Full-text lookup over a project's nodes: key, goal, every acceptance
        criterion, and the evidence detail recorded against the node's attempts.

        Case-insensitive substring match; several whitespace-separated terms must
        each hit somewhere in the same node. Returns the matching nodes with one
        snippet per hit and where it came from, so a director can find "which
        node owns the map facility cap" without paging through get_graph."""
        integer(limit, "limit", 1, 200)
        terms = [t.lower() for t in str(query).split() if t.strip()]
        if not terms:
            raise StateGraphError("search_nodes needs a non-empty query")
        with self.transaction() as conn:
            self._project(conn, project_id)
            evidence: dict[str, list[tuple[str, str]]] = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_evidence'").fetchone():
                for r in conn.execute(
                        "SELECT a.node_key, a.node_revision, a.status, e.attempt_id, e.criterion_id, e.verdict, e.detail "
                        "FROM state_evidence e JOIN state_attempts a ON a.attempt_id=e.attempt_id "
                        "WHERE a.project_id=?", (project_id,)):
                    # Evidence on an older revision or a superseded attempt is still
                    # searchable (it may be the ruling being looked for), but the label
                    # says so, so a hit never masquerades as current.
                    evidence.setdefault(r["node_key"], []).append(
                        ("evidence:r%d:%s:%s:%s:%s" % (r["node_revision"], r["status"], r["attempt_id"],
                                                       r["criterion_id"], r["verdict"]), r["detail"]))
            results = []
            for row in conn.execute("SELECT * FROM state_nodes WHERE project_id=?", (project_id,)):
                fields = [("key", row["node_key"]), ("goal", row["goal"])]
                for c in json.loads(row["contract_json"]):
                    fields.append(("acceptance:%s" % c.get("id", ""), "%s %s" % (c.get("id", ""), c.get("description", ""))))
                fields.extend(evidence.get(row["node_key"], []))
                hits = []
                matched_terms = set()
                for where, text in fields:
                    text = str(text)
                    for t in terms:
                        # Locate in the ORIGINAL string: lower() can change length
                        # (İ, ﬁ), so an offset found in the lowered copy is not an
                        # offset into the text the snippet is cut from.
                        m = re.search(re.escape(t), text, re.IGNORECASE)
                        if m is None:
                            continue
                        matched_terms.add(t)
                        start, end = max(0, m.start() - 60), min(len(text), m.end() + 60)
                        hits.append({"where": where, "term": t, "snippet": text[start:end]})
                if matched_terms == set(terms):
                    results.append({"node_key": row["node_key"], "status": row["status"], "facet": row["facet"],
                                    "revision": row["revision"], "hit_count": len(hits), "hits": hits[:8]})
            results.sort(key=lambda n: (-n["hit_count"], n["node_key"]))
            return {"query": query, "total": len(results), "nodes": results[:limit]}

    def get_graph(self, project_id: str) -> dict:
        """The DAG. Live issue work items are not part of it and are listed apart;
        closed ones (VERIFIED/SUPERSEDED) are read through get_node/get_issue."""
        with self.transaction() as conn:
            view = self._graph_view(conn, project_id)
        return {**view, "nodes": [n for n in view["nodes"] if not n.get("issue_id")],
                "issue_work": [issue_work_entry(n) for n in view["nodes"]
                               if n.get("issue_id") and n["status"] not in CLOSED_STATUSES]}

    def get_node(self, project_id: str, node_key: str) -> dict:
        key(node_key)
        with self.transaction() as conn:
            nodes = self._graph_view(conn, project_id)["nodes"]
        for node in nodes:
            if node["node_key"] == node_key:
                return node
        raise StateNotFound(f"state node {project_id}/{node_key} not found")

    def frontier(self, project_id: str, limit: int = 30) -> dict:
        integer(limit, "limit", 1, 200)
        ready = [n for n in self.get_graph(project_id)["nodes"] if n["readiness"] == "ready"]  # DAG only
        # Frontier is a selection surface, not a dump of every acceptance
        # document. Pull get_node only for the goal the driver chooses.
        summary = []
        for node in ready[:limit]:
            entry = {field: node[field] for field in ("node_key", "revision", "status", "priority",
                                                     "contract_hash", "dependencies", "readiness", "next_action")}
            entry["goal"] = node["goal"][:1200]
            entry["goal_truncated"] = len(node["goal"]) > 1200
            summary.append(entry)
        return {"nodes": summary, "total": len(ready), "truncated": len(ready) > limit,
                "ready_action_counts": ready_action_counts(ready)}

    @writer_only_read("events")
    def events(self, project_id: str, after: int = 0, limit: int = 100) -> list[dict]:
        integer(after, "after", 0, 2**63-1)
        integer(limit, "limit", 1, 500)
        with self.transaction() as conn:
            self._project(conn, project_id)
            result = []
            for row in conn.execute("SELECT * FROM state_events WHERE project_id=? AND seq>? ORDER BY seq LIMIT ?",
                                    (project_id, after, limit)):
                item = dict(row)
                item["payload"] = json.loads(item.pop("payload_json"))
                result.append(item)
            return result
