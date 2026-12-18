"""The release rule is EXECUTABLE SQL, and its version string is pinned to it.

Criterion W7 of ``evidence/bundle-store-release-20261120/report.json``: a test
asserts the SQL that decides releasability still equals the text carrying the
version string ``no-live-consumer@2``, so a semantic edit MUST bump the version
the ledger records. A release row says which rule decided it; if the rule can
change silently, every record already written becomes a false statement about
the decision that was actually taken.

``@2`` is the owner's ruling of 2026-12-09 (option (a)): an acceptance receipt
pins a bundle's bytes only while the receipt ITSELF is younger than the
retention window (30 days in the daily pass), because re-examining accepted work
needs its bytes and the receipt is not a promise to keep them for the life of
the ledger. The other four live classes keep their @1 predicates, and
``retention_days=0`` is NO age bound - the @1 selection exactly.

Four teeth, each aimed at a different way the rule can drift:

* the frozen digest of the statement text - ANY edit reds this test, which is
  the point: an edit to the recorded meaning has to be accompanied by a new
  ``RELEASE_RULE`` (the C1 coexistence skip narrows old-store selection only,
  so its clause updates the digest while the old-store live-consumer rule
  recorded on a release row stays ``no-live-consumer@2``);
* the five live classes named individually, so a removal says which one went;
* the C1 coexistence clause skips present platform custody commits by commit
  in any project;
* the statement is really prepared and executed against the shipped schema and
  selects the expected row - a text that no longer parses is not a rule;
* BOTH arms of the acceptance-receipt boundary, on ONE bundle: a receipt
  younger than the window holds the bytes, and the same bundle is released once
  that receipt is older than the window, while ``retention_days=0`` releases
  neither.
"""
from __future__ import annotations

import hashlib
import random
import sqlite3

import pytest

from core.db_manager import DBManager
from core.state_git_artifacts import (
    BUNDLE_STORE, RELEASE_RULE, RELEASE_RULE_SQL, RELEASE_TABLE, release_bundles, release_plan,
    store_candidate, typed_ref)
from core.state_service import StateService

# sha256 of RELEASE_RULE_SQL as shipped. Any edit to the statement changes it;
# a change to the recorded meaning also bumps RELEASE_RULE.
RULE_SQL_DIGEST = "46525917ab0466f665336da7fb3cb4e2b49863aed277049e0059e91e05ce4cb5"

# The consumer classes the rule must decide on, with the tables each one reads.
LIVE_CLASSES = {
    "acceptance receipt": "FROM state_acceptances",
    "in-flight attempt": "FROM state_attempts",
    "protected history link": "FROM state_history_links",
    "retirement of that protection": "FROM state_context_run_protection_retirements",
    "open worktree base": "FROM run_isolation i",
    "base request": "FROM run_isolation_requests",
}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path / "home"))


def state_db(tmp_path):
    """A host+State database: the shipped schema, host worktree tables included."""
    path = tmp_path / "state.db"
    StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
    return path


def state_db_with_node(tmp_path, project="window"):
    """A host+State database with one project and one node.

    ``state_attempts`` carries ``FOREIGN KEY(project_id,node_key) REFERENCES
    state_nodes``, so a fixture that plants an attempt and its acceptance receipt
    needs both rows to exist first - through the service, not by hand.
    """
    path = tmp_path / "window.db"
    service = StateService(DBManager(str(path)), actor="fixture", project_read_trusted=True)
    service.create_project(project, "Window")
    service.store.add_nodes(project, [{"key": "n", "goal": "Goal n",
                                       "acceptance": [{"id": "a", "kind": "test",
                                                       "description": "d"}]}])
    return path


def test_the_deciding_sql_is_frozen_under_the_rule_it_implements():
    assert RELEASE_RULE == "no-live-consumer@2"
    # The version string travels WITH the statement, so the text and the label
    # cannot be edited apart.
    assert RELEASE_RULE in RELEASE_RULE_SQL
    digest = hashlib.sha256(RELEASE_RULE_SQL.encode()).hexdigest()
    assert digest == RULE_SQL_DIGEST, (
        "the release rule text changed. If the MEANING changed, bump RELEASE_RULE "
        "(the ledger records it on every release row) and this digest together; if "
        "it did not, revert the edit.")


def test_every_live_consumer_class_is_still_a_predicate():
    normalized = " ".join(RELEASE_RULE_SQL.split())
    for consumer, table in LIVE_CLASSES.items():
        assert table in normalized, f"{consumer} no longer reads {table}"
        assert normalized.count("NOT EXISTS") >= 5, "the rule lost a live-class predicate"
    # The five live attempt statuses are named, not implied: a non-terminal
    # attempt can still be relayed, so the set may not shrink silently.
    for status in ("reserved", "launching", "running", "paused", "unknown"):
        assert f"'{status}'" in normalized
    # An honoured base request never blocks, and the rule says so.
    assert "h2.base_sha = q.base_sha" in normalized


def test_c1_coexistence_skips_present_platform_custody_rows():
    normalized = " ".join(RELEASE_RULE_SQL.split())
    assert "NOT EXISTS (SELECT 1 FROM state_git_custody c" in normalized
    assert "WHERE c.commit_sha = a.commit_sha AND c.state = 'present'" in normalized


def test_the_deciding_sql_prepares_and_selects_on_the_shipped_schema(tmp_path):
    path = state_db(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        data = random.Random(7).randbytes(256 * 1024)
        digest = hashlib.sha256(data).hexdigest()
        store_candidate(conn, {"commit_sha": "a" * 40, "tree_sha": "e" * 40,
                               "bundle_sha256": digest, "retained_ref": typed_ref(digest),
                               "bundle_bytes": data})
        rows = [dict(row) for row in conn.execute(RELEASE_RULE_SQL, (0, "-0 days", 0, "-0 days"))]
        assert [row["bundle_sha256"] for row in rows] == [digest]
        assert set(rows[0]) == {"commit_sha", "bundle_sha256", "artifact_created_at", "codec",
                                "base_sha256", "raw_size", "payload_bytes"}
        assert rows[0]["codec"] == "raw" and rows[0]["payload_bytes"] == len(data)
        # The retention parameters bound the RECEIPT, not the artifact: this
        # bundle has no receipt at all, so a 30-day window still selects it.
        assert [row["bundle_sha256"] for row in conn.execute(
            RELEASE_RULE_SQL, (0, "-0 days", 30, "-30 days"))] == [digest]
        # The AGE window is part of the statement, not a later filter: the
        # artifact written a moment ago is inside a 30-day window, so the SQL
        # itself selects nothing - and the same row with no window is selected.
        assert conn.execute(RELEASE_RULE_SQL, (30, "-30 days", 0, "-0 days")).fetchall() == []
        assert release_plan(conn, window_days=30)["rows"] == 0
        assert release_plan(conn, window_days=0)["rows"] == 1
    finally:
        conn.close()


class _Recorder:
    """A connection proxy that remembers every statement executed through it."""

    def __init__(self, conn):
        self.conn = conn
        self.statements = []

    def execute(self, sql, parameters=()):
        self.statements.append(sql)
        return self.conn.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self.conn, name)


def test_the_pinned_text_is_the_statement_the_planner_executes(tmp_path):
    """Not "a constant exists": THIS text is what decides.

    A pinned copy that the planner no longer runs would pass the digest test and
    decide nothing, which is the failure the criterion is about. So the plan is
    taken through a recording connection and the deciding statement must be
    there, verbatim.
    """
    path = state_db(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        data = random.Random(11).randbytes(128 * 1024)
        digest = hashlib.sha256(data).hexdigest()
        store_candidate(conn, {"commit_sha": "b" * 40, "tree_sha": "e" * 40,
                               "bundle_sha256": digest, "retained_ref": typed_ref(digest),
                               "bundle_bytes": data})
        recorder = _Recorder(conn)
        plan = release_plan(recorder)
        assert plan["digests"] == [digest]
    finally:
        conn.close()
    assert RELEASE_RULE_SQL in recorder.statements, (
        "the release planner did not execute RELEASE_RULE_SQL; the pinned text is not "
        "the statement that decides releasability")


def plant_receipt(conn, commit, project="window"):
    """One TERMINAL attempt and the acceptance receipt that names ``commit``.

    The attempt is terminal (``candidate``) on purpose: class 2 of the rule must
    not be what holds these bytes, so the receipt is the only live consumer under
    measurement. The receipt's ``created_at`` is written by SQL from now - an
    artifact or receipt dated by a constant slowly stops being what it says.
    """
    conn.execute(
        "INSERT INTO state_attempts(attempt_id,project_id,node_key,node_revision,contract_hash,"
        "dependency_snapshot,context_json,request_key,request_hash,workflow,"
        "execution_project_id,status,artifact_ref,created_at,updated_at) "
        "VALUES('attempt-window',?,'n',1,'c','{}','{}','rk-window','h','dsh','sg-window',"
        "'candidate',?,datetime('now'),datetime('now'))", (project, commit))
    conn.execute(
        "INSERT INTO state_acceptances(receipt_id,project_id,node_key,node_revision,attempt_id,"
        "artifact_ref,contract_hash,dependency_snapshot,evidence_ids,reviewer,created_at) "
        "VALUES('receipt-window',?,'n',1,'attempt-window',?,'c','{}','[]','reviewer',"
        "datetime('now'))", (project, commit))


def age_receipt(conn, days=31):
    """Make the receipt older than the window, in SQL, on a disposable fixture.

    The receipt table is append-only by trigger; this is a scratch database, so
    the guard is dropped for the one edit that ages the receipt under
    measurement - nothing else about the row or the bundle changes. The date is
    computed by SQL relative to now, never a fixed constant.
    """
    conn.execute("DROP TRIGGER state_acceptance_no_update")
    conn.execute("UPDATE state_acceptances SET created_at=datetime('now', ?)",
                 (f"-{days} days",))


def test_a_receipt_pins_the_bytes_only_while_it_is_younger_than_the_window(tmp_path):
    """Both arms of the boundary, on ONE bundle (owner ruling 2026-12-09, option (a)).

    A receipt is a live consumer while the work it accepted can still be
    re-examined; past the retention window it is not, and the same bytes become
    releasable. ``retention_days=0`` is NO age bound, so it releases neither arm
    - which is exactly what makes 0 reproduce ``no-live-consumer@1``.
    """
    path = state_db_with_node(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        data = random.Random(13).randbytes(96 * 1024)
        digest = hashlib.sha256(data).hexdigest()
        commit = "c" * 40
        store_candidate(conn, {"commit_sha": commit, "tree_sha": "e" * 40,
                               "bundle_sha256": digest, "retained_ref": typed_ref(digest),
                               "bundle_bytes": data})
        plant_receipt(conn, commit)
        # YOUNG receipt: inside the window it holds the bytes, so nothing is
        # selected - and the unbounded rule agrees (this arm is the @1 answer).
        assert release_plan(conn, retention_days=30)["rows"] == 0
        assert release_plan(conn, retention_days=0)["rows"] == 0
        age_receipt(conn)
        # The SAME bundle, the same store row, only the receipt's age moved.
        assert release_plan(conn, retention_days=0)["rows"] == 0, \
            "retention_days=0 must still reproduce the unbounded @1 selection"
        plan = release_plan(conn, retention_days=30)
        assert plan["digests"] == [digest]
        assert plan["retention_days"] == 30
        assert plan["rule"] == "no-live-consumer@2/retention=30d"
        released = release_bundles(conn, actor="fixture:release", admin=True, retention_days=30)
        assert released["released_rows"] == 1
        assert released["rule"] == "no-live-consumer@2/retention=30d"
        assert conn.execute(f"SELECT rule FROM {RELEASE_TABLE} WHERE bundle_sha256=?",
                            (digest,)).fetchone()[0] == "no-live-consumer@2/retention=30d"
        # What the release left alone: the identity row and the accepted work
        # both still name the commit, and only the store's copy is gone.
        assert conn.execute(f"SELECT count(*) FROM {BUNDLE_STORE} WHERE bundle_sha256=?",
                            (digest,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM state_git_artifacts WHERE commit_sha=?",
                            (commit,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM state_acceptances WHERE artifact_ref=?",
                            (commit,)).fetchone()[0] == 1
    finally:
        conn.close()
