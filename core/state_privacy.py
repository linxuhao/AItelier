"""The confidentiality verdicts for State reads: the ACTION, and the ROWS.

1. The ACTION verdict. Confidentiality of a read is decided by the action being
   read, at the moment the read EXECUTES - never by inspecting a route's or a
   handler's source. The single classification table is
   ``core.state_commands.read_visibility`` (unknown action -> private, so it
   fails closed); ``refuse_private_read`` turns it into one refusal, applied at
   ``core.state_commands.execute`` and inside the service methods themselves
   (``@writer_only_read("<action>")``).

2. The ROW verdict. An untrusted caller's objects hold exactly one kind of
   database handle, ``UntrustedDatabase``: a PATH and the rules below, and no
   other handle. Every connection it opens is armed before anyone sees it, so a
   reader written later - registered nowhere, decorated by nobody, named in no
   table - that reaches a private table through ``svc``, ``svc.store``,
   ``svc.db`` or anything rebuilt from them reads through such a connection:

   * a PUBLIC state table is readable;
   * a PRIVATE state table - and the host's ``run_isolation`` - is never read
     from the database itself. Where a public read needs part of one, the
     connection carries a copy made before
     it was armed that holds only that part: the visibility of opened projects
     (``state_project_access``), the event watermark of opened projects
     (``state_events``), the provenance rows of opened projects' runs
     (``run_isolation``), the identity of retained candidate Git artifacts
     referenced by opened projects' runs, with ``bundle_bytes`` replaced by
     NULL (``state_git_artifacts``), and - only when a notebook read asks for
     one project's notebook - that project's notebook rows if and only if the
     project is opened. Columns outside that part are refused;
   * every other table, every write, every schema change, ATTACH and every
     pragma except ``foreign_keys``/``busy_timeout`` are refused (default deny).

   The decision data (which projects are opened) is therefore computed on a
   connection nobody else holds, before the authorizer is installed, and
   handed to the caller as rows - never as a channel. There is no privacy
   decision method, unrestricted handle or write path on an untrusted object.

   NOT guaranteed by this verdict (director's scope ruling, 2026-09-23): code
   holding an armed connection can call that connection's own methods -
   ``set_authorizer(None)``, ``backup(...)``, ``blobopen(...)`` - and any code
   in the process can reopen the database file by its path or declare trust
   at a construction point. Closing those needs a process or file boundary.
   PUBLIC state tables are judged by table, not by project: an armed
   connection reads their rows for unopened projects too.

The trust level comes from the credential at a real construction point:
``StateService`` derives it once per request from the raw credential
(``api.authz.may_read_private``). An owner that never declared a level is
UNTRUSTED, and a store built on an ``UntrustedDatabase`` is untrusted whatever
it declares, because the handle - not the flag - decides which rows exist.
"""
from __future__ import annotations

from contextlib import contextmanager
import functools
import inspect
import sqlite3

# THE one classification of State tables. Every ``state_*`` table in the schema
# must appear in exactly one of these sets: a table added to the schema and left
# unclassified fails `tests/unit/test_undeclared_reader_is_untrusted.py`, so
# ``nobody decided`` can never silently mean ``public``. The private set is the
# data whose reads must pass the execution-point verdict AND the connection
# verdict.
PRIVATE_STATE_TABLES = frozenset({
    "state_driver_notes", "state_driver_note_revisions", "state_driver_note_entries",
    "state_events", "state_project_access",
    "state_director_messages", "state_director_deliveries",
    "state_director_inbox_sequences", "state_director_idempotency",
    "state_director_delivery_acks", "state_director_legacy_acks",
    # A retained candidate's ``bundle_bytes`` are the exact private Git bytes
    # that would reconstruct the candidate. The commit/tree identity is public
    # (an opened project's attempt names it); the bytes must never be read
    # through an untrusted connection, so this table is classified here and the
    # identity is projected with ``bundle_bytes`` replaced by NULL below.
    "state_git_artifacts",
    # The same private Git bytes, held content-addressed (raw keyframes and
    # zstd deltas against them) for rows whose ``bundle_bytes`` is empty. No
    # projection: an untrusted connection cannot read any of its rows.
    "state_git_bundle_store",
    # Which candidates' bytes State released, when, by whom and under which
    # rule. Private for the same reason the store is: the digest IS the identity
    # of the private bundle and the row names the commit it came from, so an
    # untrusted read would hand out the release history of candidates in
    # projects the caller cannot open. The ACTOR - who retired the bytes - stays
    # private. What an untrusted read of an OPENED project's attempt may answer
    # is the disclosure the reader needs and nothing more: WHEN the bytes left
    # and under which RULE (``PROJECTIONS`` below, scoped to artifacts the
    # opened projects' attempts name), so a released candidate can never be
    # reported as one whose bytes State still holds. The
    # ``state_git_bundle_custody`` view over these two tables is refused by the
    # same verdict, because SQLite expands it into reads of the tables
    # themselves.
    "state_git_bundle_releases",
    # Which old-store bundles were dropped because per-project platform custody
    # holds their commit (migration step M5), with the holding projects and the
    # actor. Private on the same terms as the release ledger. No projection.
    "state_git_bundle_retirements",
    # Per-project platform Git custody (design/state_platform_git_custody.md
    # section 2.2): the project-to-repository mapping, every custody row (which
    # project holds which commit's objects and its closure digest), the intake
    # and pin rows, the migration checkpoint, the append-only custody release
    # ledger, and the GC/fsck accounting. All of them name a project, a commit
    # and/or private filesystem paths, and the release actor is private for the
    # same reason the old ledger's is. No projection: an untrusted connection
    # cannot read any row of these tables until a reader adds the one public
    # projection it needs (the new release ledger's four public columns).
    "state_git_projects", "state_git_custody", "state_git_custody_intake",
    "state_git_custody_pins", "state_git_custody_migration",
    # The single-row migration safety brake: who set/cleared it and why are
    # private audit text (and its active state pauses old-store release). No
    # projection: an untrusted connection cannot read any row of it.
    "state_git_custody_migration_marker",
    # The durable maintenance/backup gate: while active it pauses old-store
    # release and project repository GC while custody intake and materialization
    # continue. Its holder/reason/timestamps are private audit text and it has
    # no public projection; an untrusted connection cannot read any row.
    "state_git_custody_maintenance_gate",
    "state_git_custody_releases", "state_git_gc_runs", "state_git_fsck_runs",
    # Who is working on what (design/multi-driver-coop.md §4.2). The declared
    # workspace, request key and every history row (release reasons) are
    # private; a public read of an OPENED project sees only the projected
    # columns below, the same subset a writer's public read shows.
    "state_node_claims", "state_claim_history",
    # Handoff packages (design §6.2): references into a driver's in-flight work
    # (report refs, private note addresses, next steps). Never public.
    "state_handoffs",
    "state_context_run_protection_retirements",
    # The owner's steward (plugin steps 13-14): proposals awaiting the owner's
    # decision and their results, and the owner's memory requests, whose results
    # can carry the owner's profile text. No projection: never public.
    "state_steward_proposals", "state_steward_memory_requests",
    # Step 16: the steward's scheduled reminders. A row's instruction is the
    # owner's (or the steward's) standing order. No projection: never public.
    "state_steward_schedules",
    # Step 19: the owner's chat channels. The bound account per channel (the
    # steward's trust anchor), the hashed one-time binding codes, and the side
    # table naming which channel each owner/steward message came from or went to.
    # No projection: never public.
    "state_owner_channels", "state_owner_channel_codes", "state_message_sources",
    # The channels' status as the steward's host reports it; the WeChat row can hold
    # the login QR (a live login token while it is shown). No projection.
    "state_owner_channel_status",
    # Each binding attempt by its channel message (who sent it, bound or refused), so
    # a redelivered attempt is answered once. No projection.
    "state_owner_channel_bind_attempts",
    # The owner's requests for a new WeChat login QR and what the bridge answered (never
    # the QR itself). No projection.
    "state_owner_channel_login_requests",
    # Step 25: the channel-down alert ledger, one row per outage and kind (which channel
    # carried it, how it went, the channel's error). No projection.
    "state_channel_alerts",
    # Step 23: the family group (core.state_groups): the bound group per channel, its
    # @-messages and the steward's replies (withheld originals included), its members'
    # dashboard names, the family memory and the owner's note to the family, whose turn the
    # steward is in, and the groups awaiting the owner's pick. No projection: never public.
    "state_owner_groups", "state_group_messages", "state_group_members", "state_family_memory",
    "state_family_note", "state_steward_turn_audience", "state_pending_groups",
    # design/steward-group-media.md section 6: the ledger of purges of a group's kept media
    # (counts and the reason only, never a ref or a name). No projection.
    "state_group_media_purges",
    # Step 25 C4: the family lists (core.state_lists): shopping and to-do items, who added and
    # checked them. No projection: never public (a group turn reads them only through
    # list_list_items with the recorded group audience).
    "state_steward_list_items",
    # Step 24.1a: the steward's own MCP connections (addresses, the owner's ticks, the
    # tools' definitions), the served hash, the fallback-restart markers and their record,
    # and the call ledger. No projection. (The turn audience the gateway judges by is step
    # 23's state_steward_turn_audience, above.)
    "state_steward_connections", "state_steward_connection_tools",
    "state_steward_tools_served", "state_steward_restart_due", "state_steward_restart_done",
    "state_steward_tool_calls",
    # Step 24.4: the basic-capabilities routes the owner set (which connection tool does which
    # job). No projection.
    "state_steward_capabilities",
    # Step 22: the questions pushed to the owner's chat channel (code, when pushed and
    # reminded, how closed) and each answer relayed from it. No projection.
    "state_owner_question_pushes", "state_owner_question_answers",
    # Step 24.1b: confirmations of outward actions (the exact arguments - a mail's text - and
    # the text the requester read) and the marks of the owner's dashboard messages.
    "state_steward_confirmations", "state_steward_dashboard_messages",
    # Step 24.2b: the dashboard's conversation uploads (core.state_conversation_uploads): which
    # user uploaded which file (its name) into which project, and where the hosts stored it.
    # No projection: never public.
    "state_conversation_uploads",
})

PUBLIC_STATE_TABLES = frozenset({
    "state_projects", "state_nodes", "state_dependencies", "state_node_revisions",
    "state_attempts", "state_evidence", "state_acceptances",
    "state_external_observations", "state_external_report_blobs", "state_external_owners",
    "state_design_revisions", "state_design_baselines", "state_design_heads",
    "state_design_bindings", "state_issues", "state_issue_nodes",
    "state_project_policy", "state_project_enforcement", "state_node_holds", "state_source_bindings",
    "state_history_links",
    # The owner's ARCHIVE of a project's listing (iss-174f3100129b457f): one row
    # saying the owner hid this project from their own project list, with the
    # reason, the actor and the time. It is the same KIND of record as
    # `state_project_policy` beside it - project-level administrative policy,
    # owner-supplied text included - and it is public for the same measured
    # reason: no read ever surfaces it to an anonymous caller (the anonymous
    # project listing deliberately does not apply the archive predicate), so it
    # holds no row a public read can return and needs no projection of its own.
    "state_project_archive",
})


def is_private_table(name: str) -> bool:
    """True only for a table the one classification calls private."""
    return name in PRIVATE_STATE_TABLES


def _read_visibility(action: str) -> str:
    from core.state_commands import read_visibility
    return read_visibility(action)


def refuse_private_read(trusted, action: str) -> None:
    """Raise the ONE refusal when an untrusted caller reads ``action``.

    ``trusted is False`` is the only value that refuses, matching
    ``core.state_commands._anonymous`` and ``trust_of`` below: only an explicit
    ``True`` is trusted, and an owner that never declared a level reads as
    False. The refusal is raised for any action the table does not call
    ``public``, including one nobody classified.
    """
    if trusted is False and _read_visibility(action) != "public":
        from core.state_commands import ProjectPrivate
        raise ProjectPrivate()


def refuse_unopened_project(store, project_id: str) -> None:
    """Raise the ONE refusal when ``project_id`` is not an opened project.

    The project half of the anonymous verdict, shared by
    ``core.state_commands._refuse_if_project_not_public`` (the ``execute``
    chokepoint) and the notebook readers' scoped transaction
    (``core.state_driver_notes.StateDriverNotes._transaction``). The predicate
    is ``store.is_project_public``, which is False for a project nobody opened
    AND for a project that does not exist, so both are refused with the same
    ``ProjectPrivate`` (status, detail and str) and the refusal is never an
    existence oracle. The caller decides whether the owner is untrusted; this
    function judges only the project.
    """
    if not store.is_project_public(project_id):
        from core.state_commands import ProjectPrivate
        raise ProjectPrivate()



def trust_of(owner) -> bool:
    """The declared trust level of the object that owns a read.

    Only an explicit ``True`` is trusted. An object that never declared a level
    is UNTRUSTED, so a leaf reconstructed from an untrusted store or db cannot
    become trusted by staying silent - the same rule ``StateService`` applies to
    its own construction.
    """
    trust = getattr(owner, "project_read_trusted", None)
    if isinstance(trust, bool):
        return trust
    service = getattr(owner, "service", None)
    trust = getattr(service, "project_read_trusted", None)
    if isinstance(trust, bool):
        return trust
    return False


def writer_only_read(action: str):
    """Mark a method as EXECUTING the writer-only read ``action``.

    The refusal is raised inside the method, from the owning object's own trust
    level, so it does not depend on how - or whether - a route reaches it. It is
    the same ``refuse_private_read`` call ``execute`` makes, which is what makes
    the verdict one function rather than one per call site.
    """
    def decorate(function):
        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def wrapper(self, *args, **kwargs):
                refuse_private_read(trust_of(self), action)
                return await function(self, *args, **kwargs)
        else:
            @functools.wraps(function)
            def wrapper(self, *args, **kwargs):
                refuse_private_read(trust_of(self), action)
                return function(self, *args, **kwargs)
        wrapper.__state_read_action__ = action
        # `functools.wraps` copies `__wrapped__`, which would expose the
        # undecorated body - a bypass around the verdict. Drop it and preserve the
        # signature explicitly so introspection still reports the real parameters.
        try:
            del wrapper.__wrapped__
        except AttributeError:  # pragma: no cover - wraps always sets it
            pass
        try:
            wrapper.__signature__ = inspect.signature(function)
        except (TypeError, ValueError):  # pragma: no cover - builtins only
            pass
        return wrapper
    return decorate


class UntrustedDatabase:
    """The database handle of a caller that did not prove it may read private
    records. It holds the database path and nothing else.

    There is no attribute that returns another handle, no privacy-decision
    channel and no write path: every connection comes from ``get_connection``
    and is armed (see ``_arm``) before it is yielded.
    """

    __slots__ = ("_path",)

    def __init__(self, db_path):
        self._path = str(db_path)

    @property
    def db_path(self) -> str:
        return self._path

    @contextmanager
    def get_connection(self, notebook: str | None = None):
        """An armed connection. ``notebook`` names the one project whose
        notebook rows a notebook read needs; they are present only when that
        project is opened."""
        connection = sqlite3.connect(self._path, timeout=10)
        try:
            connection.row_factory = sqlite3.Row
            verdict = _arm(connection, notebook)
            try:
                yield connection
            except sqlite3.DatabaseError:
                # sqlite3 reports a denying authorizer as "not authorized",
                # losing which denial it was. The verdict remembers its own
                # refusal, so it leaves here as the one refusal every other
                # layer raises; an unrelated database error is re-raised.
                if verdict.denied:
                    from core.state_commands import ProjectPrivate
                    raise ProjectPrivate() from None
                raise
        finally:
            connection.close()


_OPENED = "SELECT project_id FROM main.state_project_access WHERE visibility='public'"

# The public part of each private (or host) table an untrusted connection may
# read: the rows a public read needs, and the columns that may be read. Each is
# COPIED into a temp table of the same name before the connection is armed, so
# the unqualified name resolves to the copy and the database's own table is
# never readable on that connection.
PROJECTIONS = {
    # Public references distinguish original and effective protection. The reason,
    # request identity and foreign binding witness remain private audit fields.
    "state_context_run_protection_retirements": (
        "SELECT project_id,reference_id,original_payload_hash "
        "FROM main.state_context_run_protection_retirements "
        f"WHERE project_id IN ({_OPENED})",
        frozenset({"project_id", "reference_id", "original_payload_hash"})),
    "state_project_access": (
        "SELECT project_id, visibility, NULL AS opened_by, NULL AS opened_at, "
        "NULL AS changed_by, NULL AS changed_at FROM main.state_project_access "
        "WHERE visibility='public'",
        frozenset({"project_id", "visibility"})),
    "state_events": (
        "SELECT MAX(seq) AS seq, project_id, NULL AS node_key, NULL AS event_type, "
        "NULL AS payload_json, NULL AS created_at FROM main.state_events "
        f"WHERE project_id IN ({_OPENED}) GROUP BY project_id",
        frozenset({"seq", "project_id"})),
    "run_isolation": (
        "SELECT * FROM main.run_isolation WHERE run_id IN (SELECT run_id FROM "
        f"main.state_attempts WHERE project_id IN ({_OPENED}))",
        None),
    # The identity of retained candidate Git artifacts referenced by opened
    # projects' attempts is readable; ``bundle_bytes`` is NOT. The projection
    # replaces the private bytes with NULL, so a public read of an artifact's
    # commit/tree/sha256 can never deliver the candidate bytes. The filter keeps
    # unopened projects' artifact rows out of an untrusted connection entirely.
    "state_git_artifacts": (
        "SELECT commit_sha, tree_sha, bundle_sha256, retained_ref, "
        "NULL AS bundle_bytes, NULL AS created_at FROM main.state_git_artifacts "
        "WHERE commit_sha IN (SELECT artifact_ref FROM main.state_attempts "
        f"WHERE project_id IN ({_OPENED}))",
        None),
    # The release record of an artifact an OPENED project's attempt names:
    # WHEN State stopped holding the bytes and under which RULE - and never the
    # actor, which is who retired them (core.state_git_artifacts
    # RELEASE_PUBLIC_COLUMNS is this same subset). Every other column is NULL
    # here and REFUSED by the column verdict, so ``SELECT *`` over this copy is
    # still denied: the sizes and the counter chain stay private. The filter is
    # the artifact projection's own - a candidate of a project the caller cannot
    # open contributes no release row - so the two projections agree row for row.
    "state_git_bundle_releases": (
        "SELECT bundle_sha256, commit_sha, NULL AS codec, NULL AS base_sha256, "
        "NULL AS raw_size, NULL AS payload_bytes, released_at, NULL AS actor, rule, "
        "NULL AS rows_before, NULL AS payload_before, NULL AS rows_after, "
        "NULL AS payload_after FROM main.state_git_bundle_releases "
        "WHERE commit_sha IN (SELECT artifact_ref FROM main.state_attempts "
        f"WHERE project_id IN ({_OPENED}))",
        frozenset({"bundle_sha256", "commit_sha", "released_at", "rule"})),
    # Claims of opened projects: holder, purpose, fence and lease only
    # (core.state_claims.PUBLIC_CLAIM_COLUMNS); never workspace or request key.
    "state_node_claims": (
        ("SELECT claim_id, project_id, node_key, driver_id, subagent, purpose, status, fence, "
         "node_revision, NULL AS attempt_id, NULL AS workspace, lease_seconds, lease_expires_at, "
         "last_heartbeat_at, NULL AS request_key, NULL AS request_hash, created_at, NULL AS updated_at "
         f"FROM main.state_node_claims WHERE project_id IN ({_OPENED})"),
        frozenset({"claim_id", "project_id", "node_key", "driver_id", "subagent", "purpose", "status",
                   "fence", "node_revision", "lease_seconds", "lease_expires_at", "last_heartbeat_at",
                   "created_at"})),
}

# The notebook, copied for ONE project and only when that project is opened
# (owner ruling 2026-09-22, note://aitelier/546f3b521eca).
NOTEBOOK_TABLES = ("state_driver_notes", "state_driver_note_revisions",
                   "state_driver_note_entries")

# The per-project platform custody release ledger stays a private table refused
# by its own name on untrusted connections (all new custody/intake/pin/
# maintenance tables have no public projection there). Artifact release lookup
# nevertheless has to read BOTH ledgers for an opened project's attempt, and
# design section 2.2/5.1 exposes exactly four public release columns
# (bundle_sha256, commit_sha, released_at, rule) - never the actor or tree id.
# That four-column projection lives on its own temp name, so
# `state_git_custody_releases` itself remains refused by direct name.
CUSTODY_RELEASE_PUBLIC_PROJECTION = "state_git_custody_releases_public"
CUSTODY_RELEASE_PUBLIC_COLUMNS = frozenset({
    "bundle_sha256", "commit_sha", "released_at", "rule",
})

# The project-scoped effective artifact metadata an untrusted read of an
# OPENED project's attempt needs to apply C1 present-custody precedence and
# answer the new platform custody label/typed closure reference. It carries
# only information that is already public for such an artifact/release: the
# project id (the attempt's own opened project), commit and tree ids, the
# closure digest exposed through bundle_sha256/retained_ref and the release
# time exposed through `released` - never the actor, repository mapping,
# custody ref name, intake details, base edge or stored historical bundle
# digest. The underlying `state_git_custody` table remains refused by its own
# name, and CUSTODY_TABLES stays disjoint from PROJECTIONS.
ARTIFACT_EFFECTIVE_PROJECTION = "state_git_artifact_effective"
ARTIFACT_EFFECTIVE_COLUMNS = frozenset({
    "project_id", "commit_sha", "tree_sha", "closure_sha256", "released_at",
})

# sqlite's own schema tables and the pure JSON table-valued functions.
_SCHEMA_TABLES = frozenset({"sqlite_master", "sqlite_schema"})
_PURE_FUNCTIONS = frozenset({"json_each", "json_tree"})
_ALLOWED_PRAGMAS = frozenset({"foreign_keys", "busy_timeout"})
_ALLOWED_ACTIONS = frozenset({
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT, getattr(sqlite3, "SQLITE_RECURSIVE", 33)})


def _arm(connection, notebook):
    """Copy the public parts in, then install the verdict. Nothing is yielded
    to a caller before the verdict is installed."""
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA foreign_keys=ON")
    present = {row[0] for row in connection.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table'")}
    readable = {}
    for table, (select, columns) in PROJECTIONS.items():
        # run_isolation is a host table: a State-only database has none.
        if table in present:
            connection.execute(f"CREATE TEMP TABLE {table} AS {select}")
            readable[table] = columns
    if "state_git_custody_releases" in present:
        connection.execute(
            f"CREATE TEMP TABLE {CUSTODY_RELEASE_PUBLIC_PROJECTION} AS "
            "SELECT bundle_sha256, commit_sha, released_at, rule "
            "FROM main.state_git_custody_releases "
            "WHERE commit_sha IN (SELECT artifact_ref FROM main.state_attempts "
            f"WHERE project_id IN ({_OPENED}))")
        readable[CUSTODY_RELEASE_PUBLIC_PROJECTION] = CUSTODY_RELEASE_PUBLIC_COLUMNS
    if "state_git_custody" in present:
        # EXISTS resolves each custody row's same-project attempt through
        # state_attempts_artifact_ref (artifact_ref=?), instead of rescanning
        # every attempt of the project per custody row with a correlated IN.
        connection.execute(
            f"CREATE TEMP TABLE {ARTIFACT_EFFECTIVE_PROJECTION} AS "
            "SELECT c.project_id, c.commit_sha, c.tree_sha, c.closure_sha256, "
            "c.released_at FROM main.state_git_custody c "
            f"WHERE c.project_id IN ({_OPENED}) AND EXISTS ("
            "SELECT 1 FROM main.state_attempts a "
            "WHERE a.artifact_ref=c.commit_sha AND a.project_id=c.project_id)")
        readable[ARTIFACT_EFFECTIVE_PROJECTION] = ARTIFACT_EFFECTIVE_COLUMNS
    if notebook is not None:
        opened = connection.execute(
            "SELECT 1 FROM main.state_project_access WHERE project_id=? "
            "AND visibility='public'", (notebook,)).fetchone() is not None
        for table in NOTEBOOK_TABLES:
            connection.execute(
                f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table} WHERE 0")
            if opened:
                connection.execute(
                    f"INSERT INTO temp.{table} SELECT * FROM main.{table} WHERE project_id=?",
                    (notebook,))
            readable[table] = None
    connection.commit()
    verdict = ReadVerdict(readable)
    connection.set_authorizer(verdict)
    return verdict


class ReadVerdict:
    """The authorizer of an untrusted connection: default deny.

    ``readable`` maps each temp copy on this connection to the columns that may
    be read from it (None: every column). The verdict remembers that it denied,
    so the handle can raise the one refusal instead of a database error.
    """

    def __init__(self, readable: dict):
        self.readable = readable
        self.denied = False

    def _deny(self):
        self.denied = True
        return sqlite3.SQLITE_DENY

    def __call__(self, action, arg1, arg2, db_name, _source):
        if action == sqlite3.SQLITE_READ:
            table, column = arg1, arg2
            if table in self.readable:
                # An unqualified name (db_name None) resolves to the temp copy,
                # which shadows the database's table; "main" is the table itself.
                columns = self.readable[table]
                if db_name in ("temp", None) and (columns is None or column in columns
                                                  or column == ""):
                    return sqlite3.SQLITE_OK
                return self._deny()
            if table in PUBLIC_STATE_TABLES and db_name in ("main", None):
                return sqlite3.SQLITE_OK
            if table in _SCHEMA_TABLES and db_name in ("main", None):
                return sqlite3.SQLITE_OK
            if table in _PURE_FUNCTIONS:
                return sqlite3.SQLITE_OK
            return self._deny()
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and arg1 in _ALLOWED_PRAGMAS:
            return sqlite3.SQLITE_OK
        return self._deny()
