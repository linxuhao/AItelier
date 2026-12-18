"""A driver-facing boundary: choose work in StateGraph, execute in SkillFlow.

No scheduler, retry engine, implicit approval or universal status setter. Launch
uses the host's existing launcher; an interrupted launch is recovered by its
persisted execution-project identity, never by starting an uncorrelated run.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from core.state_privacy import writer_only_read

from core.state_graph import StateConflict, StateGraphError, StateGraphStore, canonical, digest, key, text
from core.state_attempts import StateAttempts, artifact_ref, evidence_director_identity
from core import state_prior_candidate as prior_candidate


# One path component an ``id`` fragment may contribute verbatim: non-empty, no
# separator, and not "." (a "." or empty fragment is a shape of its own below,
# because Path drops it as a component).
_ID_FRAGMENT = r"(?:[^/.][^/]*|\.[^/]+)"
_ID_PIECES = {"\x00": _ID_FRAGMENT, "\x02": _ID_FRAGMENT,
              "\x01": _ID_FRAGMENT + r"(?:/" + _ID_FRAGMENT + r")*"}


def _writer_published(raw: str):
    """The step-relative path the SDK writer publishes for target ``raw``: it
    writes ``Path(output_dir) / raw``, and Path drops empty and "." components.
    None when ``raw`` would leave the step directory as an absolute path."""
    from pathlib import PurePosixPath
    path = PurePosixPath(raw)
    return None if path.is_absolute() or not path.parts else str(path)


@functools.lru_cache(maxsize=256)
def _writer_shapes(pattern: str):
    """Every distinct way one ``id`` can publish under ``pattern``, as regexes.

    The SDK writer (``skillflow.write_tools.resolve_write_target`` ->
    ``execute_write``) replaces EVERY ``*`` with the SAME ``id`` and writes the
    result through ``Path``, which drops empty and "." components. Split ``id``
    on "/": a middle component stands alone at every occurrence (dropped the
    same everywhere, so WLOG absent or canonical: piece \x01), while the first
    and last fuse with the neighbouring literal text and are therefore either
    "", ".", or a fragment that is never dropped (pieces \x00, \x02). With each
    shape substituted, Path normalisation is exact on the placeholders; the
    first occurrence of a piece captures it and later ones must repeat it."""
    ends = ("", ".", "\x00")
    ids = list(ends) + [c0 + "/" + mid + ck for c0 in ends for ck in (e.replace("\x00", "\x02") for e in ends)
                        for mid in ("", "\x01/")]
    shapes = []
    for ident in ids:
        published = _writer_published(pattern.replace("*", ident))
        if published is None:
            continue
        expr, seen = "", set()
        for char in published:
            if char in _ID_PIECES:
                name = "p" + str(ord(char))
                expr += f"(?P={name})" if char in seen else f"(?P<{name}>{_ID_PIECES[char]})"
                seen.add(char)
            else:
                expr += re.escape(char)
        shapes.append((ident, re.compile(expr)))
    return shapes


def _writer_declares(filename: str, pattern: object) -> bool:
    """Whether the real SDK write tool can publish EXACTLY ``filename`` for a
    declared ``pattern``. ``filename`` is the step-relative path the relay
    inventory found on disk, so it is compared with what the writer PUBLISHES
    (``pattern.replace("*", id)`` through ``Path``), not with its raw target:
    ``deep/*-*.md`` with id ``./x`` targets ``deep/./x-./x.md`` and publishes
    ``deep/x-./x.md``; an id may contain "/" or a newline. ``?``, ``[`` and
    ``]`` are literal in that grammar, and every ``*`` is the same id, so
    ``deep/*?.md`` never admits ``deep/unadopted.md`` and ``deep/*-*.md``
    never admits ``deep/different-other.md``. A candidate id recovered from a
    shape is confirmed by running the writer's own substitution and
    normalisation forward, so an undeclared file is never admitted."""
    if not isinstance(pattern, str):
        return False
    if "*" not in pattern:
        return filename == _writer_published(pattern)
    for ident, expr in _writer_shapes(pattern):
        found = expr.fullmatch(filename)
        if found:
            ident = "".join(found.group("p" + str(ord(c))) if c in _ID_PIECES else c for c in ident)
            if _writer_published(pattern.replace("*", ident)) == filename:
                return True
    return False



SEED_HEADING = "# State goal attempt"


def state_seed_text(context: dict, dependency_receipts, relay: bool) -> str:
    """The seed file a launched attempt reads.

    FORMAT CONTRACT, and it has exactly one consumer's assumption behind it:
    ``SEED_HEADING``, then ONE JSON value, then optional trailing prose. The
    generated ``*__prepare_seed`` tool decodes that one value and hands the tail
    to the agent. It used to json.loads() the whole remainder, which meant the
    relay section added below killed every relayed attempt at its first step
    ("Extra data: line 3 column 1"; measured 2026-09-11, release.mainline-green
    r5 relay, state_seed crashed 3x and failed the run before it began).

    So: anything appended after the JSON must be prose the agent can read, and
    nothing may be inserted BETWEEN the heading and the JSON. The reader lives
    outside this repository (generated tools are not tracked), which is why the
    contract is pinned here, by test, rather than left to the two sides to
    agree on implicitly.
    """
    seed = SEED_HEADING + "\n\n" + canonical(
        context | {"accepted_dependencies": dependency_receipts}) + "\n"
    if relay:
        seed += ("\n## Relay\n\nThis attempt CONTINUES a prior attempt that ran out of budget. Its commits are "
                 "already in your repository baseline; recovered code is UNVALIDATED in that worktree, "
                 "and artifact drafts remain in artifact folders. Read `relay.code_changes`, `relay.staged_files` "
                 "and `relay.commits`, verify, finish what is missing, then `finish_step`.\n")
    return seed


_UNDECLARED_TRUST = object()


# What a post-compaction guidance block keeps: how many rows, and the character
# budget the projection must fit. The row SELECTION is core.director_messaging's
# `_newest_rows`, which drains the reader's forward pages - the same helper
# `project_active_standing` uses for the fallback projection a host renders when
# the server does not advertise this operation.
_GUIDANCE_SLICE = 8
_GUIDANCE_BUDGET = 3000


class StateService:
    def __init__(self, db, ws=None, sf=None, registry=None, attach_driver=None, actor="local-operator",
                 runtime_factory=None, project_read_trusted=_UNDECLARED_TRUST, driver_id=None,
                 is_admin=False, public_view=False):
        # Whether the caller behind THIS service may read a project nobody opened.
        # The State HTTP transport derives it from the raw request credential; the
        # internal driver, MCP and every embedder pass it EXPLICITLY. There is no
        # default on purpose: a service whose trust level was never declared fails
        # right here at construction, because "forgot to mark" must never be a
        # synonym for "trusted" — a route author who writes
        # `StateService(get_db_manager(), get_workspace_manager())` gets a
        # TypeError, not an anonymous reader of private driver notes.
        if project_read_trusted is _UNDECLARED_TRUST or not isinstance(project_read_trusted, bool):
            raise TypeError(
                "StateService requires an explicit project_read_trusted=True|False: "
                "a service that never declared its trust level must not come into existence")
        self.store = StateGraphStore(db, project_read_trusted=project_read_trusted)
        # The handle decides: a service declared trusted over an untrusted
        # handle is untrusted. An untrusted service keeps NO handle of its own -
        # its `db` is the store's path-only `UntrustedDatabase`, so the raw
        # handle it was constructed with is referenced by nothing it owns.
        self.project_read_trusted = self.store.project_read_trusted
        self.db = db if self.project_read_trusted else self.store.db
        self.ws, self.sf, self.registry = ws, sf, registry
        project_read_trusted = self.project_read_trusted
        from core.state_driver_notes import StateDriverNotes
        self.driver_notes = StateDriverNotes(self.store, actor,
                                              project_read_trusted=project_read_trusted)
        from core.state_issues import StateIssues
        self.issues = StateIssues(self.store, actor)
        self.attempts = StateAttempts(self.store)
        # Owner (Access email) or an is_admin driver, from the same raw
        # credential. Grants the admin steps of claims/policy and break-glass
        # writes around other drivers' claims (P3, Q13).
        self.is_admin = is_admin is True
        from core.state_external import ExternalAttempts
        self.external = ExternalAttempts(self.attempts, actor, driver_id=driver_id, is_admin=self.is_admin)
        self.attach_driver = attach_driver
        self.actor = actor
        # The registered driver behind this request (design/multi-driver-coop.md
        # §3), derived by the transport from the raw credential. None = feature
        # off or not a driver (owner, legacy, internal). `execute` uses it to
        # pin `director_identity` to `<driver_id>` / `<driver_id>/<label>`.
        self.driver_id = driver_id
        from core.state_claims import StateClaims
        self.claims = StateClaims(self.store, actor, driver_id=driver_id, is_admin=self.is_admin)
        from core.driver_inbox import DriverInbox
        self.driver_inbox = DriverInbox(self.store, actor, driver_id)
        # Plugin steps 13-14: the steward's proposals and the owner's memory
        # requests (after the inbox: it uses the inbox's request ledger).
        from core.state_steward import StateSteward
        self.steward = StateSteward(self.store, actor, driver_id)
        # Step 19: the owner's chat channels to the steward (after the steward: its
        # identity checks and request ledger, and the inbox: the message writer).
        from core.state_channels import StateChannels
        self.channels = StateChannels(self.store, actor, driver_id, steward=self.steward,
                                      inbox=self.driver_inbox)
        # Step 23: the request carried X-AItelier-Read-As (api.state_graph_routers.get_service):
        # a steward's group turn. It only narrows: core.state_commands.execute refuses every
        # write but the family memory's, which core.state_groups judges by the turn audience.
        self.public_view = public_view is True
        from core.state_groups import StateGroups
        self.groups = StateGroups(self.store, actor, driver_id, steward=self.steward, channels=self.channels,
                                  public_view=self.public_view)
        # Step 25 C11: a group reminder's binding and exit check are the group module's.
        self.steward.groups = self.groups
        # Step 25 C4: the two family lists (core.state_lists), written from a group turn too.
        from core.state_lists import StateLists
        self.lists = StateLists(self.store, actor, driver_id, steward=self.steward, groups=self.groups,
                                public_view=self.public_view)
        # Step 24.1a: the steward's own MCP connections (after the steward: its identity checks).
        from core.state_steward_connections import StateStewardConnections
        self.steward_connections = StateStewardConnections(self.store, actor, driver_id, steward=self.steward)
        # Step 24.4: the basic-capabilities routes the owner sets (after the steward: its owner check).
        from core.state_steward_capabilities import StewardCapabilities
        self.steward_capabilities = StewardCapabilities(self.store, actor, driver_id, steward=self.steward)
        # Step 22: the directors' questions pushed to the owner's default channel and
        # answered there (after the channels: their binding check and code guard).
        from core.state_owner_questions import StateOwnerQuestions
        self.owner_questions = StateOwnerQuestions(self.store, actor, driver_id, steward=self.steward,
                                                   inbox=self.driver_inbox, channels=self.channels)
        # Step 24.1b: outward actions confirmed by the person who asked.
        from core.state_steward_confirmations import StateStewardConfirmations
        self.steward_confirmations = StateStewardConfirmations(self.store, actor, driver_id, steward=self.steward,
                                                               groups=self.groups)
        # Multi-driver P3: reclaim (abandon / take over), the record-only
        # subagent registry and point-to-point handoffs. Each is the one writer
        # of its table (enforcement: core.state_enforcement.enforced).
        from core.state_recovery import StateRecovery
        self.recovery = StateRecovery(self.store, actor, driver_id=driver_id, is_admin=self.is_admin,
                                      claims=self.claims)
        # Presence v2: the claims of an OFFLINE owner may be taken over by a member.
        from core.state_takeover import StateTakeover
        self.takeover = StateTakeover(self.store, actor, driver_id=driver_id, claims=self.claims)
        from core.state_subagents import StateSubagents
        self.subagents = StateSubagents(self.store, actor, driver_id=driver_id)
        from core.state_handoffs import StateHandoffs
        self.handoffs = StateHandoffs(self.store, actor, driver_id=driver_id, is_admin=self.is_admin,
                                      recovery=self.recovery)
        from core.state_design import StateDesign
        self.design = StateDesign(self.store, actor)
        self.runtime_factory = runtime_factory
        from core.state_portfolio import StatePortfolio
        self.portfolio = StatePortfolio(self.store, actor, service=self)
        from core.director_messaging import SQLiteDirectorMessaging
        self.director_messages = SQLiteDirectorMessaging(self.store, actor,
                                                          project_read_trusted=project_read_trusted, driver_id=driver_id)

    @writer_only_read('driver_postcompact_guidance')
    def driver_postcompact_guidance(self, project_id, standing_only: bool = False):
        """What a driver should REMEMBER when it resumes, in bounded form.

        The block is a resume prompt, so recency is the whole point: the newest
        standing rules are the ones the driver has not worked under yet, while
        the oldest have already shaped every compaction before this one. Each
        slice is therefore selected from the NEWEST end (``_newest_rows``
        drains the forward-paged read), the union is kept in one deterministic
        ascending order, the newest ``_GUIDANCE_SLICE`` rows of it survive, and
        the character budget is spent by dropping from the OLD end. ``included``
        and ``omitted`` keep their meaning: how many rows the projection carries
        and how many matched rows it left out (a count, never a list).
        """
        from core.state_driver_notes import _redact
        from core.director_messaging import _newest_rows
        if not self.project_read_trusted or not (self.driver_id or self.actor.startswith("owner:")):
            raise StateGraphError("private_guidance")
        standing, standing_total = _newest_rows(functools.partial(
            self.director_messages.list_director_messages, project_id,
            delivery_mode="standing", statuses=["unread", "acknowledged"],
            protocol_version="v3"), slice_size=_GUIDANCE_SLICE)
        if standing_only:
            # Owner standing-only selection: skip the broadcast transient query
            # and its count entirely; only the current project standing and the
            # authenticated driver's own standing notices project. The typed
            # optional default False preserves the original aggregate exactly.
            transient, transient_total = [], 0
        else:
            transient, transient_total = _newest_rows(functools.partial(
                self.director_messages.list_director_messages, project_id,
                delivery_mode="transient", ack_mode="broadcast", needs_my_ack=True,
                statuses=["unread", "acknowledged"], protocol_version="v3"),
                slice_size=_GUIDANCE_SLICE)
        total = standing_total + transient_total
        rows = []
        for item in standing + transient:
            m, d = item["message"], item["delivery"]
            if m["delivery_mode"] == "standing" or (item.get("ack_mode")=="broadcast"
                    and self.driver_id in item.get("pending_drivers",[])):
                rows.append({"source":"project_inbox","message_id":m["message_id"],
                             "delivery_id":d["delivery_id"],"subject":_redact(m["subject"]),
                             "body_excerpt":_redact(m["body"])[:320],"created_at":m["created_at"]})
        if self.driver_id:
            inbox = self.driver_inbox.active_standing()
            total += inbox["matched_total"]
            for m in inbox["items"]:
                rows.append({"source":"driver_inbox","message_id":m["message_id"],
                             "delivery_id":m["delivery_id"],"subject":_redact(m["subject"]),
                             "body_excerpt":_redact(m["body"])[:320],"created_at":m["created_at"]})
        rows.sort(key=lambda m:(m["created_at"],m["message_id"]))
        kept=rows[-_GUIDANCE_SLICE:]
        import json
        while True:
            text="\n".join(json.dumps(m,ensure_ascii=False,sort_keys=True) for m in kept)
            if len(text)<=_GUIDANCE_BUDGET:
                break
            # Every row here is one of the newest slice; the budget gives way at
            # the OLD end, so the newest row is the last one to be dropped.
            kept.pop(0)
        return {"schema":"aitelier.driver-guidance.v1","project_id":project_id,
                "driver_id":self.driver_id,"standing_only":standing_only,
                "projection":text,"included":len(kept),
                "omitted":total-len(kept)}

    @writer_only_read('list_driver_notebooks')
    def list_driver_notebooks(self):
        if not self.project_read_trusted or not (self.driver_id or self.actor.startswith("owner:")):
            raise StateGraphError("private_notebook")
        with self.store.transaction() as conn:
            if self.driver_id and not conn.execute("SELECT 1 FROM drivers WHERE driver_id=? AND status='active'", (self.driver_id,)).fetchone():
                raise StateGraphError("private_notebook")
            if self.driver_id == "public" and not conn.execute(
                    "SELECT 1 FROM project_drivers WHERE driver_id='public' AND status='member'").fetchone():
                raise StateGraphError("private_notebook")
            entries = []
            for row in conn.execute("SELECT driver_id FROM drivers ORDER BY driver_id"):
                did = row["driver_id"]
                counts = conn.execute("SELECT COUNT(*) total,SUM(listing='listed') listed,SUM(listing='delisted') delisted,SUM(superseded_by IS NOT NULL) superseded,MAX(updated_at) updated FROM driver_note_entries WHERE driver_id=?", (did,)).fetchone()
                entries.append({"driver_id":did,"address":"dnote://"+did,
                                "entry_count":counts["total"],"listed_count":counts["listed"] or 0,
                                "delisted_count":counts["delisted"] or 0,"superseded_count":counts["superseded"] or 0,
                                "updated_at":counts["updated"]})
            return {"notebooks":entries}

    @writer_only_read("wait_for_state_change")
    async def wait_for_state_change(self, project_id, after=0, node_keys=None, attempt_ids=None,
                                    note_after_revision=None, filter_mode="all", actionable_only=True,
                                    timeout_seconds=30.0, limit=100, return_when_idle=False,
                                    include_lease_events=True, include_driver_inbox=None, inbox_after=0):
        from core.state_changes import wait_for_state_change
        if note_after_revision is not None:
            from core.state_driver_notes import NOTE_AFTER_REVISION_RETIRED
            raise StateGraphError(NOTE_AFTER_REVISION_RETIRED)
        return await wait_for_state_change(
            self, project_id, after, node_keys, attempt_ids, note_after_revision,
            filter_mode, actionable_only, timeout_seconds, limit, return_when_idle,
            include_lease_events=include_lease_events,
            include_driver_inbox=include_driver_inbox, inbox_after=inbox_after)

    def create_project(self, project_id, title, source_project_id=None):
        if source_project_id and not self.db.get_project(source_project_id):
            raise StateGraphError("source_project_id must name an existing AItelier source project")
        return self.store.create_project(project_id, title, source_project_id)

    def list_projects(self):
        """Cross-project listing. A caller that did not declare itself trusted to
        read private records gets ONLY opened projects — and the filtering happens
        INSIDE the SQL, before any pagination, so the shape of a page (its size,
        its cursor, whether it is empty) carries no information about projects
        this caller is not allowed to know exist."""
        return self.store.list_projects(public_only=not self.project_read_trusted)

    def open_project(self, project_id):
        """The recorded, writer-only decision to publish a project to anonymous
        readers. Opening happens HERE and nowhere else — no other write path
        reaches it, so creating a project, running a round, verifying a node or
        importing never opens it. It reads back state/who/when and reverses."""
        return self.store.set_project_access(project_id, "public", self.actor)

    def close_project(self, project_id):
        """The recorded decision to withdraw a project from anonymous readers."""
        return self.store.set_project_access(project_id, "private", self.actor)

    @writer_only_read("project_visibility")
    def project_visibility(self, project_id):
        """Read back the privacy record: current state, who changed it, when."""
        return self.store.get_project_access(project_id)

    def project_run_summary(self, project_id):
        from core.state_run_summary import project_run_summary
        return project_run_summary(self, project_id)

    def node_context(self, project_id, node_key):
        from core.state_claims import live_claims
        node = self.store.get_node(project_id, node_key)
        receipts = {}
        with self.store.transaction() as conn:
            claims = live_claims(conn, project_id, node_key)
            for dep in node["dependencies"]:
                d = self.store._node(conn, project_id, dep)
                r = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?", (d["verified_receipt"],)).fetchone()
                receipts[dep] = {"goal": d["goal"], "revision": d["revision"], "status": d["status"],
                                 "acceptance": dict(r) if r else None}
            open_issues = self.issues.open_for_node(conn, project_id, node_key)
        return {"node": node, "dependency_receipts": receipts, "open_issues": open_issues,
                "attempts": self.attempts.list(project_id, node_key, limit=10),
                "references": self.portfolio.references(project_id, node_key, limit=100),
                "design": self.design.node_bindings(project_id, node_key),
                "claims": claims}

    def _components(self):
        # Goal inspection/planning must survive an unavailable executor. Only
        # execution/acceptance operations ask the runtime composition root.
        if self.runtime_factory is not None and (self.sf is None or self.registry is None):
            try:
                self.sf, self.registry = self.runtime_factory()
            except Exception as exc:  # noqa: BLE001 - all probe failures must refuse launch
                raise StateConflict(f"workflow runtime is unavailable: {type(exc).__name__}") from exc
        if self.ws is None or self.sf is None or self.registry is None:
            raise StateGraphError("workflow composition is unavailable")

    def _source(self, project_id):
        binding = self.portfolio.source_binding(project_id)
        if binding:
            path = Path(binding["repo_path"])
            if not path.is_dir():
                raise StateConflict("bound source repository is missing")
            top = self._git(path, "rev-parse", "--show-toplevel")
            common = self._git(path, "rev-parse", "--git-common-dir")
            if str(Path(top).resolve()) != binding["repo_path"] or str((path / common).resolve()) != binding["common_dir"]:
                raise StateConflict("bound source identity changed; do not substitute another repository")
            return binding["repo_path"]
        project = self.store.get_project(project_id)
        source_id = project["source_project_id"]
        if not source_id:
            return None
        source = self.db.get_project(source_id)
        if not source or not source.get("repo_path"):
            raise StateConflict("registered source project no longer has a repository")
        path = Path(source["repo_path"])
        if not path.is_dir():
            raise StateConflict("source repository is missing; do not substitute another checkout")
        return str(path)

    @staticmethod
    def _git(path, *args):
        result = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=path,
                                capture_output=True, text=True, timeout=20,
                                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
        if result.returncode != 0:
            raise StateConflict("Git could not prove the requested source/artifact property")
        return result.stdout.strip()

    def _dependency_context(self, attempt, source, ref="HEAD"):
        """Pass accepted contracts/artifact references, not an entire project log.

        `ref` is the commit this attempt will actually build on. The caller
        chooses it with `_dependency_ref`: the failed attempt's branch head for
        a relay, otherwise the selected/materialized base, or HEAD when the
        attempt pinned no base."""

        out = {}
        with self.store.transaction() as conn:
            for dep, pin in attempt["dependencies"].items():
                rec = conn.execute("SELECT * FROM state_acceptances WHERE receipt_id=?", (pin["verified_receipt"],)).fetchone()
                if not rec:
                    raise StateConflict("verified dependency has no acceptance receipt")
                out[dep] = dict(rec)
        # A Git-backed dependency is useful only if this attempt's source
        # actually includes it. Output-bundle digests are non-code dependencies.
        if source:
            for rec in out.values():
                if len(rec["artifact_ref"]) == 40:
                    try:
                        self._git(source, "merge-base", "--is-ancestor", rec["artifact_ref"], ref)
                    except StateConflict as exc:
                        raise StateConflict("accepted dependency commit is not in the source; integrate it before launching") from exc
        return out

    def _dependency_ref(self, attempt, relay):
        """The commit a fresh attempt's accepted dependencies must be reachable
        from. A relay continues on its failed branch head; otherwise an explicit
        base the director chose (or one materialized for this attempt) is the
        tree this worktree will actually start from — never the shared HEAD,
        which is not necessarily the tree a fresh run builds on. Only an attempt
        with no chosen base falls back to HEAD, preserving the no-base path.

        A dependency is useful only when it is an ancestor of the commit the new
        worktree starts on, so the reference here must match that start point.
        """
        if relay is not None:
            return relay["base_sha"]
        from core import run_isolation
        requested = run_isolation.requested_base(self.db, attempt["execution_project_id"])
        if requested:
            return requested["base_sha"]
        return attempt["context"].get("base_sha") or "HEAD"

    def _preflight_review_inputs(self, attempt, source, prepared, manifest=None):
        """Refuse a false portable-input producer/receipt binding before any launch effect.

        Pure State reads plus in-memory decoding: no Git I/O, no hashing under a
        write transaction, no base import, relay or claim mutation. Returns None
        when the attempt may proceed (filling `prepared` with decoded bundles),
        otherwise the failed attempt recorded through the existing preflight path.

        The decoded identity is compared with the ACTUAL frozen check `expected`
        (producer, items and optional acceptance), never with a manifest rebuilt
        from the supplied arguments. The one-bundle limit and the receiver's
        own-seed constraint are judged here too, at the same side-effect-free
        boundary, using the existing graph predicate."""
        spec = attempt["context"].get("frozen_prerequisites")
        checks = [c for c in (spec or {}).get("checks", [])
                  if isinstance(c, dict) and c.get("probe") == "review_input_bundle"]
        if not checks:
            return None
        from core import review_input_bundle as bundle

        def refuse(check, required, actual, exc):
            # Retain precise expected/actual evidence in the existing
            # preflight failure machinery; nothing has launched.
            reason = str(exc)[:1000]
            report = {"version": 1, "passed": False, "error": f"{type(exc).__name__}: {reason}"[:1000],
                      "checks": [{"id": check.get("id"), "probe": "review_input_bundle",
                                  "required": required, "actual": actual,
                                  "passed": False, "error": reason}]}
            return self.attempts.record_preflight(
                attempt["attempt_id"], report, f"frozen prerequisite refusal: {reason}")

        if len(checks) > 1:
            return refuse(checks[1], checks[1].get("expected"), None,
                          StateConflict("an attempt may declare exactly one review input bundle"))
        if manifest is not None:
            try:
                from core.seed_publication import reads_own_seed
                # Launch preflight, reached only from the fresh-launch branch:
                # `_launch_or_recover` returns to reconcile_attempt above when the
                # attempt already carries a run, so no run exists to pin here and
                # the run this attempt creates is pinned to the graph NOW.
                # by-name-ok: no run exists yet — creation-time preflight
                own = reads_own_seed(self.sf._get_resolver(attempt["workflow"]).graph,
                                     attempt["workflow"], manifest.seed_file)
            except Exception as exc:  # unresolvable receiver graph: fail closed
                return refuse(checks[0], checks[0].get("expected"), None,
                              StateConflict(f"review input receiver graph is unavailable: {type(exc).__name__}"))
            if not own:
                return refuse(checks[0], checks[0].get("expected"), None,
                              StateConflict("review input workflows must read their published seed"))
        for check in checks:
            arguments = check.get("arguments")
            # The actual frozen required identity, retained verbatim on refusal.
            required = check.get("expected")
            actual = files = None
            try:
                actual, files = bundle.decode(arguments)
                if not isinstance(required, dict) or actual != required:
                    raise ValueError("required review input identity differs from the frozen expected identity "
                                     "or its bytes are unavailable")
                self._check_review_input_binding(attempt, required)
            except (ValueError, StateConflict, StateGraphError) as exc:
                return refuse(check, required, actual, exc)
            prepared[json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)] = (actual, files)
        return None



    def _check_review_input_binding(self, attempt, expected):
        producer = expected["producer"]
        project_id = attempt["project_id"]
        if producer["project_id"] != project_id:
            raise StateConflict("review input producer must belong to this State project")
        retained = self.attempts.retained_producer(project_id, producer["attempt_id"], producer["artifact"])
        acceptance = expected.get("acceptance")
        if acceptance is None:
            return
        receipt_id = acceptance["receipt_id"]
        pins = [(dep, pin) for dep, pin in attempt["dependencies"].items()
                if pin.get("verified_receipt") == receipt_id]
        if len(pins) != 1:
            raise StateConflict("accepted input receipt is not exactly one frozen direct dependency of this attempt")
        dep, pin = pins[0]
        row = self.attempts.acceptance_row(receipt_id)
        if row is None:
            raise StateConflict("accepted input receipt does not exist")
        if (row["project_id"] != project_id or row["node_key"] != dep
                or row["node_revision"] != pin.get("revision")
                or row["contract_hash"] != pin.get("contract_hash")
                or row["attempt_id"] != producer["attempt_id"]
                or row["artifact_ref"] != producer["artifact"]
                or retained["artifact_ref"] != row["artifact_ref"]
                or retained["node_key"] != dep):
            raise StateConflict("accepted input receipt does not match the frozen dependency and producer")
        if not re.fullmatch(r"[0-9a-f]{64}", row["artifact_ref"]):
            raise StateConflict("accepted input requires an exact SHA-256 artifact receipt")
        primary = next((i for i in expected["items"] if i["name"] == acceptance["primary_item"]), None)
        if primary is None or primary["sha256"] != row["artifact_ref"]:
            raise StateConflict("accepted input primary item does not match the accepted artifact")

    def start_external_attempt(self, project_id, node_key, expected_revision, harness, external_id,
                               request_key, instruction="", base_sha=None, claim_id=None, fence=None):
        """Register external execution scope; never compose or dispatch a workflow."""
        preflight_failure = []
        def preflight():
            try:
                self._materialize_external_base(project_id, node_key, base_sha, record_failure=False)
            except StateConflict as exc:
                preflight_failure.append(str(exc))
                raise
        def build_prior_account():
            # Visibility only, never a refusal, and built BEFORE any State write
            # transaction because it runs Git. An external attempt's base is only
            # what it declared: with none declared nothing is invented from the
            # source HEAD; the account says unknown.
            prior = self.attempts.latest_prior_candidate(project_id, node_key)
            if prior is None:
                return {"prior": None, "value": None}
            if not base_sha:
                return {"prior": prior, "value": prior_candidate.unresolved(
                    prior, "external attempt declared no base_sha; the selected base is not inferred "
                           "from the source HEAD")}
            try:
                source = self._source(project_id)
            except Exception:  # noqa: BLE001
                source = None
            return {"prior": prior, "value": prior_candidate.account(
                prior, source, base_sha, prior_candidate.REQUESTED)}
        try:
            return self.external.register(project_id, node_key, expected_revision, harness, external_id,
                request_key, instruction, base_sha=base_sha, preflight=preflight if base_sha else None,
                claim_id=claim_id, fence=fence, prior_account=build_prior_account)
        except StateConflict:
            if preflight_failure:
                self._record_artifact_refusal(project_id, node_key, base_sha, preflight_failure[0])
            raise

    def _pin_prior_candidate(self, attempt, source):
        """Make the previous same-node candidate's fate visible for a fresh
        SkillFlow attempt. A director-requested base is already an exact fact, so
        it is judged now (Git runs outside any State transaction). The ordinary
        no-base selection is resolved from HEAD only when the worktree is
        provisioned, so it is recorded as an explicit pending UNKNOWN and
        reconciled from the real isolation receipt (``_reconcile_prior_candidate``);
        HEAD is never guessed here. Observation only; see core.state_prior_candidate."""
        from core import run_isolation
        prior = self.attempts.prior_candidate_pending(attempt["attempt_id"])
        if prior is None:
            return self.attempts.get(attempt["attempt_id"])
        try:
            requested = run_isolation.requested_base(self.db, attempt["execution_project_id"])
        except Exception:  # noqa: BLE001 - unreadable selection is reported, not refused
            requested = None
        selected = (requested or {}).get("base_sha") or attempt["context"].get("base_sha")
        if selected:
            value = prior_candidate.account(prior, source, selected, prior_candidate.REQUESTED)
        else:
            value = prior_candidate.unresolved(
                prior, "ordinary default base is resolved when the worktree is provisioned; "
                       "not yet materialized, so it is not guessed from the source HEAD", pending=True)
        return self.attempts.pin_prior_candidate(attempt["attempt_id"], prior, value)

    def _reconcile_prior_candidate(self, attempt):
        """Re-judge a pinned account against the base the worktree was ACTUALLY
        provisioned at, read from the normal isolation receipt. Immutable facts
        only (the pinned prior identity + receipt); Git runs outside State
        transactions; never refuses or raises. Idempotent via compare-and-set."""
        try:
            value = attempt["context"].get("prior_candidate")
            if (value is None or not attempt.get("run_id") or attempt.get("execution_kind") != "skillflow"
                    or attempt["context"].get("relay_of")):
                return attempt
            from core import run_isolation
            rec = run_isolation.record(self.db, attempt["run_id"])
            actual = rec.get("base_sha") if rec and rec.get("mode") == run_isolation.MODE_WORKTREE else None
            if not actual or not prior_candidate.needs_receipt(value, actual):
                return attempt
            prior = {"attempt_id": value["prior_attempt_id"], "status": value["prior_attempt_status"],
                     "artifact_ref": value["prior_artifact"]}
            source = rec.get("source_repo") or (attempt["context"].get("host_contract") or {}).get("source_repo")
            fresh = prior_candidate.account(prior, source, actual, prior_candidate.PROVISIONED)
            return self.attempts.reconcile_prior_candidate(attempt["attempt_id"], value, fresh)
        except Exception:  # noqa: BLE001 - observation only
            return attempt

    def _record_artifact_refusal(self, project_id, node_key, base_sha, actual):
        with self.store.transaction(write=True) as conn:
            self.store._node(conn, project_id, node_key)
            self.store._event(conn, project_id, node_key, "artifact_preflight_failed",
                {"expected": base_sha, "actual": actual, "passed": False})

    def _materialize_external_base(self, project_id, node_key, base_sha, *, record_failure=True,
                                   candidate_only=False):
        """Refuse an unavailable exact candidate before ownership or launch writes."""
        from core.state_git_artifacts import materialize_candidate
        from core.state_git_custody_reads import (
            materialize_platform_plan, resolve_base_plan)
        from core.run_isolation import validate_base_sha
        validate_base_sha(base_sha)
        try:
            # Reader 2 authority is decided from State metadata alone.  A
            # released same-project custody row or an unassigned legacy
            # artifact therefore refuses before any Git command, destination
            # ref change or base-request write.  A commit with no same-project
            # custody row (unknown, foreign-project custody row, or owned
            # legacy artifact) keeps the legacy path: bound source-repository
            # rev-parse validation on start_external_attempt, and no source
            # check in candidate_only request_attempt_base, exactly as in a
            # no-custody project.
            plan = resolve_base_plan(self.store, project_id, base_sha)
            if plan["kind"] == "platform":
                source = self._source(project_id)
                identity = materialize_platform_plan(self.store, project_id, plan, source)
            elif plan["kind"] == "legacy":
                # A genuine legacy artifact row owned by an attempt keeps the
                # old-store/source materialize path.
                source = self._source(project_id)
                identity = materialize_candidate(self.store, base_sha, source)
            else:
                # No same-project custody row and no eligible artifact: keep
                # the existing bound source-verification behavior (and accept
                # in candidate_only request_attempt_base) exactly as before,
                # identical for foreign and random absent 40-hex commits.
                identity = None
            if identity is None and plan["kind"] != "platform" and not candidate_only:
                source = self._source(project_id)
                actual = None
                if source:
                    try:
                        actual = self._git(source, "rev-parse", "--verify", base_sha + "^{commit}")
                    except StateConflict:
                        actual = None
                if actual != base_sha:
                    raise StateConflict(f"expected Git artifact {base_sha}; actual {actual}")
            return identity
        except StateConflict as exc:
            exc.artifact_identity_refusal = True
            if record_failure:
                self._record_artifact_refusal(project_id, node_key, base_sha, str(exc))
            raise

    def request_attempt_base(self, attempt_id, base_sha):
        """Choose the commit for an unlaunched SkillFlow attempt's worktree."""
        attempt = self.attempts.get(attempt_id)
        execution_project_id = attempt["execution_project_id"]
        if attempt["execution_kind"] == "external" or execution_project_id is None:
            raise StateConflict(
                "external attempt has no execution project; a base can be chosen only for a non-external attempt")
        if attempt["status"] != "reserved" or attempt["run_id"]:
            raise StateConflict(
                "attempt is past the dispatch window; a base can be chosen only while status=reserved "
                f"with no run (status={attempt['status']}, run_id={attempt['run_id']!r})")
        self._materialize_external_base(attempt["project_id"], attempt["node_key"], base_sha,
                                         candidate_only=True)
        from core import run_isolation
        from skillflow.exceptions import IsolationUnavailable
        try:
            request = run_isolation.request_base(
                self.db, execution_project_id, base_sha,
                note=f"director-chosen base for State attempt {attempt_id}")
        except IsolationUnavailable as exc:
            raise StateConflict(str(exc)) from exc
        return {"attempt_id": attempt_id, "execution_project_id": execution_project_id,
                "status": attempt["status"], "base_sha": request["base_sha"]}

    def report_external_attempt(self, attempt_id, observation_id, expected_version, context_hash,
                                status, report_ref, report_sha256, quiescent=False,
                                artifact=None, artifact_kind=None, detail="", fence=None):
        return self.external.observe(attempt_id, observation_id, expected_version, context_hash,
                                     status, report_ref, report_sha256, quiescent=quiescent,
                                     artifact=artifact, artifact_kind=artifact_kind, detail=detail, fence=fence)

    # -- structural writes (P3, design §7.3 rule 4): owner check only, in the
    # write's own transaction. An admin writing around a holder is recorded as
    # break_glass in a claim_overridden event; nobody is notified.
    def _structural(self, action, project_id, node_key, write):
        from core.state_enforcement import structural_owner_check
        with self.store.transaction(write=True) as conn:
            held = structural_owner_check(conn, project_id, node_key, self.driver_id, self.is_admin, action)
            result = write(conn)
            if held:
                self.store._event(conn, project_id, node_key, "claim_overridden", {
                    "action": action, "actor": self.actor, "driver_id": self.driver_id, "break_glass": True,
                    "held": held})
            return result

    def revise_node(self, project_id, node_key, expected_revision, reason, goal=None, acceptance=None,
                    dependencies=None):
        return self._structural("revise_node", project_id, node_key, lambda conn: self.store._revise(
            conn, project_id, node_key, expected_revision, reason=reason, goal=goal, acceptance=acceptance,
            deps=dependencies))

    def split_node(self, project_id, node_key, expected_revision, children, reason):
        return self._structural("split_node", project_id, node_key, lambda conn: self.store._split(
            conn, project_id, node_key, expected_revision, children, reason))

    def supersede_node(self, project_id, node_key, expected_revision, reason):
        return self._structural("supersede_node", project_id, node_key, lambda conn: self.store._supersede(
            conn, project_id, node_key, expected_revision, reason))

    def set_node_facet(self, project_id, node_key, facet):
        return self._structural("set_node_facet", project_id, node_key, lambda conn: self.store._set_facet(
            conn, project_id, node_key, facet))

    def start_attempt(self, project_id, node_key, expected_revision, workflow, request_key, instruction="",
                      base_sha=None, continue_from=None, relay_digest=None, frozen_prerequisites=None,
                      claim_id=None, fence=None):
        if relay_digest is not None and continue_from is None:
            raise StateGraphError("relay_digest only accompanies continue_from")
        if continue_from is not None and relay_digest is None:
            raise StateGraphError("continue_from requires relay_digest: read the failed attempt's relay_inventory "
                                  "and pass its digest, so the relay is bound to the draft you inspected")
        if base_sha is not None:
            if continue_from is not None:
                raise StateGraphError("base_sha applies to a fresh attempt; continue_from already determines the relay base")
            from core import run_isolation
            from skillflow.exceptions import IsolationUnavailable
            try:
                run_isolation.validate_base_sha(base_sha)
            except IsolationUnavailable as exc:
                raise StateGraphError(str(exc)) from exc
        from core.state_metadata import require_dispatch
        with self.store.transaction() as conn:
            self.store._node(conn, project_id, node_key)
            require_dispatch(conn, project_id, node_key)
        self._components()
        manifest = self.registry.get(key(workflow, "workflow"))
        if manifest is None:
            raise StateGraphError("unknown workflow; use list_pipelines")
        if not manifest.seed_file:
            raise StateGraphError("this workflow has no seed-file contract; use a seeded node workflow")
        source = self._source(project_id)
        if manifest.repo_mode == "code" and not source:
            raise StateGraphError("code-producing attempts require a registered source_project_id")
        if base_sha is not None and manifest.repo_mode != "code":
            raise StateGraphError("base_sha requires a code-producing workflow with an isolated worktree")
        # All state writes below use a separate intent identity. No old DPE rows
        # are reused as the long-lived state project.
        if continue_from is not None and manifest.repo_mode != "code":
            raise StateGraphError("continue_from needs a code-producing workflow; only a worktree can carry a draft forward")
        attempt = self.attempts.reserve(project_id, node_key, expected_revision, workflow, request_key, instruction,
                                        continue_from=continue_from, relay_digest=relay_digest,
                                        frozen_prerequisites=frozen_prerequisites, base_sha=base_sha,
                                        owner_driver_id=self.driver_id, claim_id=claim_id, fence=fence,
                                        is_admin=self.is_admin)
        return self._launch_or_recover(attempt, manifest, source, claim_id=claim_id, fence=fence)

    def _launch_or_recover(self, attempt, manifest, source, claim_id=None, fence=None):
        aid = attempt["attempt_id"]
        if attempt["run_id"]:
            return self.reconcile_attempt(aid)
        # The standard launcher can finish after its HTTP caller disappears.
        # One durable execution project identifies that run on a later request.
        matches = self.sf.list_runs(project_id=attempt["execution_project_id"])
        if len(matches) > 1:
            raise StateConflict("multiple runs occupy this attempt's execution project; operator reconciliation required")
        if matches:
            self.attempts.bind_run(aid, matches[0]["id"], self.sf)
            return self._attach_and_observe(aid, manifest)
        if attempt["status"] in {"launching", "unknown"}:
            return {**attempt, "recovery_required": True,
                    "note": "Launch outcome is unknown. No duplicate run was started; retain and inspect the execution project."}
        if attempt["status"] != "reserved":
            return attempt
        # Portable review inputs are refused here, on the new-launch branch and
        # before any base import, relay mutation or execution claim. The decoded
        # bytes are reused by the normal frozen-prerequisite materialization.
        prepared_inputs = {}
        early = self._preflight_review_inputs(attempt, source, prepared_inputs, manifest)

        if early is not None:
            return early
        from core import run_isolation

        # The supported request is the current selection; context preserves the
        # original intent and must not reset a later director override on recovery.
        selected = self._dependency_ref(attempt, None)
        base_sha = None if selected == "HEAD" else selected
        if base_sha:
            try:
                self.request_attempt_base(aid, base_sha)
            except StateConflict as exc:
                if not getattr(exc, "artifact_identity_refusal", False):
                    raise
                return self.attempts.record_preflight(aid,
                    {"passed": False, "expected": base_sha, "actual": str(exc)}, str(exc))
        if not attempt["context"].get("relay_of"):
            # A relay deliberately continues the failed branch; only a FRESH
            # attempt can silently leave its predecessor's candidate behind.
            self._pin_prior_candidate(attempt, source)
        attempt = self.attempts.pin_host_contract(aid, {
            "source_repo": source, "seed_file": manifest.seed_file, "output_step": manifest.output_step,
            "scheduler_owned": bool(manifest.scheduler_owned), "repo_mode": manifest.repo_mode})
        review_inputs = []
        prerequisites = attempt["context"].get("frozen_prerequisites")
        if prerequisites is not None:
            trace = []
            try:
                from core.frozen_attempt import materialize
                report = materialize(prerequisites, source=source, sf=self.sf,
                                     trace=trace.append, review_inputs=review_inputs,
                                     prepared_review_inputs=prepared_inputs)
                if len(review_inputs) > 1:
                    raise StateConflict("an attempt may declare exactly one review input bundle")
                if review_inputs:
                    from core.seed_publication import reads_own_seed
                    # Same launch preflight as _preflight_review_inputs: this
                    # attempt has not launched, so the run it will create is the
                    # one pinned to the graph registered NOW.
                    # by-name-ok: no run exists yet — creation-time preflight
                    if not reads_own_seed(self.sf._get_resolver(attempt["workflow"]).graph,
                                          attempt["workflow"], manifest.seed_file):
                        raise StateConflict("review input workflows must read their published seed")
                if review_inputs and review_inputs[0][0]["producer"]["project_id"] != attempt["project_id"]:
                    raise StateConflict("review input producer must belong to this State project")
                # A successful source identity check must also pin the future
                # worktree. Comparing HEAD and then launching from a moving HEAD
                # would leave a time-of-check/time-of-use gap.
                source_checks = [c for c in report["checks"]
                                 if c.get("probe") == "source_head"]
                if (source_checks and manifest.repo_mode == "code"
                        and not base_sha):
                    if len(source_checks) != 1:
                        raise StateConflict("a code attempt may freeze exactly one source_head")
                    from core import run_isolation
                    run_isolation.request_base(
                        self.db, attempt["execution_project_id"],
                        source_checks[0]["actual"],
                        note=f"frozen State attempt {aid}",
                    )
            except Exception as exc:
                report = getattr(exc, "report", None) or {
                    "version": 1, "checks": trace, "passed": False,
                    "error": f"{type(exc).__name__}: {exc}"[:1000],
                }
                return self.attempts.record_preflight(
                    aid, report, f"frozen prerequisite refusal: {exc}")
            attempt = self.attempts.record_preflight(aid, report)
        relay = None
        if attempt["context"].get("relay_of"):
            try:
                relay = self._prepare_relay(attempt, source)
            except StateConflict as e:
                # A refused relay must not strand the node behind a reserved
                # attempt: retire the intent so the director can re-read the
                # inventory and start again under a new request key.
                self.attempts.retire_reservation(aid, f"relay refused: {e}")
                raise StateConflict(f"{e}; this reservation was retired, start a new attempt") from e
            attempt = self.attempts.pin_relay(aid, relay)
        dependency_receipts = self._dependency_context(attempt, source, ref=self._dependency_ref(attempt, relay))
        from core.run_launcher import missing_cross_config_inputs, start_config_run
        missing = missing_cross_config_inputs(self.sf, attempt["workflow"], attempt["execution_project_id"])
        if missing:
            raise StateConflict("workflow requires producer outputs not present for this attempt; use a self-contained "
                                "node workflow or prepare its prerequisites through the standard producer: " + canonical(missing))
        # The claim/fence the CALLER named travel into the launch transaction: a
        # replay with a stale fence, or a reservation whose claim was replaced
        # during preflight, is judged there, not at reservation time only.
        if not self.attempts.claim_launch(aid, self.driver_id, self.is_admin, self.actor, claim_id=claim_id, fence=fence):
            return self.attempts.get(aid)
        # Do not duplicate portable base64 bytes in the model's goal seed.
        seed_context = dict(attempt["context"])
        if review_inputs:
            seed_context["frozen_prerequisites"] = {"version": 1, "checks": [
                {**c, "arguments": review_inputs[0][0]} if c["probe"] == "review_input_bundle" else c
                for c in prerequisites["checks"]]}
        seed = state_seed_text(seed_context, dependency_receipts, bool(relay))
        review_context = ({"_review_input_bundle": review_inputs[0][0],
                           "_review_input_config": attempt["workflow"]} if review_inputs else {})
        try:
            result = start_config_run(self.db, self.ws, attempt["workflow"], attempt["execution_project_id"],
                                      seed_text=seed, seed_inputs=review_inputs[0][1] if review_inputs else None,
                                      review_input_context=review_context, name=f"State {attempt['project_id']}/{attempt['node_key']}",
                                      owner_email=self.actor, repo_type="existing" if source else "none", repo_path=source)
        except Exception as exc:
            return self.attempts.launch_uncertain(aid, f"launcher raised {type(exc).__name__}; recover by execution_project_id")
        if result.get("status") == "error":
            return self.attempts.launch_uncertain(aid, str(result.get("message") or "launcher reported an error")[:4000])
        if not result.get("run_id"):
            return self.attempts.launch_uncertain(aid, "launcher returned no run identity")
        self.attempts.bind_run(aid, result["run_id"], self.sf)
        return self._attach_and_observe(aid, manifest)

    def _attach_and_observe(self, attempt_id, manifest):
        attempt = self.attempts.get(attempt_id)
        # The run is bound, so its normal isolation receipt exists: replace any
        # pending/unmatched prior-candidate account with one judged against the
        # base the worktree was actually provisioned at (idempotent, observation only).
        attempt = self._reconcile_prior_candidate(attempt)
        attached = False
        host = attempt["context"].get("host_contract")
        if host is None:
            raise StateConflict("attempt lacks its host contract pin")
        owned = host["scheduler_owned"]
        if self.attach_driver and attempt["status"] in {"running", "paused"}:
            # Reuse the existing driver, with review gates always enabled.
            attached = bool(self.attach_driver(attempt["run_id"], scheduler_owned=owned, auto_approve=False))
        return {**self.reconcile_attempt(attempt_id), "checkpoints": "ask", "driver_attached": attached,
                "scheduler_owned": owned}

    def _relay_inventory(self, attempt):
        """What a failed SkillFlow attempt left behind, as a director-readable
        inventory: the run branch and its commits beyond base, and every staged
        (unpromoted) regular file per step with its sha256 — complete, never
        truncated. `digest` binds branch head + manifest so the director can
        pass it back as `relay_digest` and have the relay refused if either
        moved between reading and copying. Read-only; None when nothing is
        recoverable."""
        from core import run_isolation
        rec = run_isolation.record(self.db, attempt["run_id"]) if attempt.get("run_id") else None
        if not rec or rec["mode"] != run_isolation.MODE_WORKTREE or not rec.get("branch"):
            return None
        source = rec["source_repo"]
        try:
            head = self._git(source, "rev-parse", "--verify", rec["branch"] + "^{commit}")
            log = self._git(source, "log", "--format=%H %s", f"{rec['base_sha']}..{head}")
            behind = int(self._git(source, "rev-list", "--count", f"{head}..HEAD") or 0)
        except StateConflict:
            return None
        commits = [line.split(" ", 1) for line in log.splitlines() if line]
        staged = {}
        published = {}
        pid = attempt["execution_project_id"]
        try:
            config_dir = self.ws._get_secure_path(pid) / attempt["workflow"]
        except Exception:
            config_dir = None
        if config_dir and config_dir.is_dir():
            for tmp in sorted(config_dir.glob("*.tmp")):
                if tmp.is_symlink() or not tmp.is_dir():
                    continue
                manifest = self.ws.relay_manifest(tmp)
                if manifest:
                    staged[tmp.name[:-4]] = manifest
            # Fresh relay runs rewalk the graph. Give each artifact step its
            # prior published bytes as input, rather than only its unfinished
            # draft; a prose instruction cannot make another workspace readable.
            from skillflow.output_targets import target_for
            from skillflow.write_tools import _get_pattern
            graph = self.sf._get_resolver_for_run(attempt["run_id"]).graph
            for node in graph.steps:
                directory = config_dir / node.id
                if not directory.is_dir() or directory.is_symlink():
                    continue
                files = {}
                for filename, sha in self.ws.relay_manifest(directory).items():
                    # Only declared artifact outputs belong to this step. Do
                    # not carry old version siblings or unrelated project files.
                    for slot in (node.output_fixed or {}):
                        pattern = _get_pattern(slot, node.output_fixed)
                        declared = _writer_declares(filename, pattern)
                        if declared and target_for(node, slot) == "artifact":
                            path = directory / filename
                            if path.suffix.lower() not in {".md", ".json", ".txt", ".yaml", ".yml"}:
                                raise StateConflict(f"unsupported published relay input: {node.id}/{filename}")
                            try:
                                path.read_text(encoding="utf-8")
                            except (UnicodeError, OSError) as e:
                                raise StateConflict(f"unreadable UTF-8 relay input: {node.id}/{filename}") from e
                            files[filename] = sha
                            break
                if files:
                    published[node.id] = files
        from core.code_relay import inventory as code_inventory
        code = {"files": {}, "steps": {}, "unowned": []}
        code_error = ""
        tree = Path(rec.get("worktree_path") or "")
        if config_dir and rec.get("worktree_path") and tree.is_dir():
            try:
                code = code_inventory(tree, config_dir, attempt["run_id"])
            except (ValueError, RuntimeError, OSError) as exc:
                code_error = str(exc)
        result = {"run_id": attempt["run_id"], "branch": rec["branch"], "base_sha": rec["base_sha"],
                "head_sha": head, "commits": [{"sha": c[0], "subject": c[1] if len(c) > 1 else ""} for c in commits],
                "mainline_ahead_by": behind, "staged_files": staged, "published_files": published,
                "code_changes": code, "code_error": code_error,
                "digest": digest({"head_sha": head, "staged_files": staged,
                                  "published_files": published, "code_changes": code}),
                "error": attempt.get("error")}
        result.update(self._relay_failure_metadata(attempt))
        return result

    def _trace_rows(self, run_id):
        """Read the bounded failure tail through SkillFlow's public trace API."""
        try:
            return self.sf.get_trace(run_id, order="desc", limit=500)
        except TypeError:  # compatible with a host one release behind
            return list(reversed(self.sf.get_trace(run_id)[-500:]))
        except Exception:
            return []

    def _attempt_for_run(self, run_id):
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM state_attempts WHERE run_id=?", (run_id,)).fetchone()
            attempt_id = row["attempt_id"] if row else None
        return self.attempts.get(attempt_id) if attempt_id else None

    def _relay_failure_metadata(self, attempt):
        """Keep the exact unfinished-work report and original failure visible.

        A later relay may fail with a smaller remainder than its origin. The
        handoff needs both facts: the latest run's exact remaining delivery and
        the first failed run in the relay chain. Trace rows remain owned by
        SkillFlow; this view only references/copies their bounded failure event
        into the already-frozen attempt context when a handoff is chosen.
        """
        rows = self._trace_rows(attempt["run_id"])
        latest_budget = next((r for r in rows if r.get("event") == "turn_budget_exhausted"), None)
        payload = latest_budget.get("payload") if latest_budget else {}
        remaining = payload.get("remaining_delivery") if isinstance(payload, dict) else None
        if not isinstance(remaining, list) or any(not isinstance(v, str) for v in remaining):
            remaining = []
        relay_of = attempt.get("context", {}).get("relay_of")
        if not isinstance(relay_of, dict):
            relay_of = {}
        first_run_id = (relay_of.get("first_failure_run_id")
                        or relay_of.get("run_id") or attempt["run_id"])
        original = self._attempt_for_run(first_run_id)
        first_rows = rows if first_run_id == attempt["run_id"] else self._trace_rows(first_run_id)
        first_budget = next((r for r in reversed(first_rows)
                             if r.get("event") == "turn_budget_exhausted"), None)
        first_failure = None
        try:
            from core.run_driver import summarise_run
            first_failure = summarise_run(self.sf, self.ws, self.registry, first_run_id).get("first_failure")
        except Exception:
            pass
        return {
            "remaining_delivery": remaining,
            "remaining_delivery_trace": self._failure_trace_ref(latest_budget, include_payload=True),
            "original_first_failure": {
                "attempt_id": original["attempt_id"] if original else None,
                "run_id": first_run_id,
                "error": original.get("error") if original else None,
                "first_failure": first_failure,
                "trace": self._failure_trace_ref(first_budget, include_payload=True),
            },
        }

    @staticmethod
    def _failure_trace_ref(row, include_payload=False):
        if not isinstance(row, dict):
            return None
        fields = ("seq", "step_id", "step_instance_id", "category", "event", "created_at")
        result = {name: row.get(name) for name in fields}
        if include_payload:
            result["payload"] = row.get("payload")
        return result

    @staticmethod
    def _disposition_result(disposition, source, attempt=None, *, idempotent=False,
                            dispatchable=False, handoff=None):
        result = {
            "disposition": disposition,
            "source_attempt_id": source["attempt_id"],
            "source_status": source["status"],
            "automatic_retry": False,
            "dispatchable": dispatchable,
            "idempotent": idempotent,
            "attempt": attempt,
            "checkpoints": "ask",
            "later_gates": ["report completion", "record criterion evidence", "verify_node"],
        }
        if handoff is not None:
            result["handoff"] = handoff
        return result

    def _existing_disposition(self, source, request_key, disposition, relay_digest,
                              instruction, harness=None, external_id=None):
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM state_attempts WHERE project_id=? AND node_key=? AND request_key=?",
                (source["project_id"], source["node_key"], request_key),
            ).fetchone()
        if row is None:
            return None
        existing = self.attempts.get(row["attempt_id"])
        context = existing["context"]
        if disposition == "continue-workflow":
            relay = context.get("relay_of") or {}
            matches = (existing["execution_kind"] == "skillflow"
                       and existing["workflow"] == source["workflow"]
                       and context.get("instruction") == instruction
                       and relay.get("attempt_id") == source["attempt_id"]
                       and relay.get("expected_digest") == relay_digest)
            if not matches:
                raise StateConflict("request key already used by a different disposition")
            return self.reconcile_attempt(existing["attempt_id"]), None
        handoff = context.get("relay_handoff") or {}
        matches = (existing["execution_kind"] == "external"
                   and existing.get("harness") == harness
                   and existing.get("external_id") == external_id
                   and context.get("instruction") == instruction
                   and handoff.get("source_attempt_id") == source["attempt_id"]
                   and handoff.get("relay_digest") == relay_digest)
        if not matches:
            raise StateConflict("request key already used by a different disposition")
        return self.external.inspect(existing["attempt_id"]), handoff

    def disposition_failed_attempt(self, attempt_id, disposition, request_key=None,
                                   relay_digest=None, instruction="", harness=None,
                                   external_id=None):
        """Make one explicit director choice after a failed workflow attempt."""
        if disposition not in {"continue-workflow", "handoff-external", "leave-stopped"}:
            raise StateGraphError("unknown failed-attempt disposition")
        if disposition == "leave-stopped":
            if any(value is not None for value in (request_key, relay_digest, harness, external_id)):
                raise StateGraphError("leave-stopped cannot carry dispatch arguments")
        elif request_key is None or relay_digest is None:
            raise StateGraphError("dispatch disposition requires request_key and relay_digest")
        if disposition == "continue-workflow" and (harness is not None or external_id is not None):
            raise StateGraphError("continue-workflow cannot carry external harness identity")
        if disposition == "handoff-external" and (harness is None or external_id is None):
            raise StateGraphError("handoff-external requires harness and external_id")
        source = self.attempts.get(attempt_id)
        if source["execution_kind"] != "skillflow" or source["status"] != "failed":
            raise StateConflict("director disposition requires a FAILED SkillFlow attempt")
        if disposition == "leave-stopped":
            return self._disposition_result(disposition, source)

        self._components()
        existing = self._existing_disposition(
            source, request_key, disposition, relay_digest, instruction,
            harness=harness, external_id=external_id)
        if existing is not None:
            attempt, handoff = existing
            return self._disposition_result(
                disposition, source, attempt, idempotent=True,
                dispatchable=True, handoff=handoff)

        source = self.reconcile_attempt(attempt_id)
        inventory = source.get("relay_inventory")
        if inventory is None:
            raise StateConflict("failed attempt has no crash-safe relay inventory; leave it stopped or start fresh")
        if relay_digest != inventory["digest"]:
            raise StateConflict("failed attempt relay changed since it was read; reconcile_attempt and choose again")

        if disposition == "continue-workflow":
            successor = self.start_attempt(
                source["project_id"], source["node_key"], source["node_revision"],
                source["workflow"], request_key, instruction,
                continue_from=attempt_id, relay_digest=relay_digest)
            return self._disposition_result(
                disposition, source, successor, dispatchable=True)

        handoff = {
            "version": 1,
            "source_attempt_id": source["attempt_id"],
            "source_run_id": source["run_id"],
            "source_execution_project_id": source["execution_project_id"],
            "source_context_hash": source["context_hash"],
            "workflow": source["workflow"],
            "relay_digest": inventory["digest"],
            "relay_inventory": inventory,
            "remaining_delivery": inventory["remaining_delivery"],
            "original_first_failure": inventory["original_first_failure"],
            "authority": {
                "scope": "execute the frozen node contract and retained delivery only",
                "state_acceptance": "record_evidence and verify_node remain separate authorized gates",
                "checkpoint_policy": "ask",
            },
        }
        # Re-read immediately before admitting an external owner. A changed
        # branch, staged byte or pending code byte never becomes dispatchable.
        current = self._relay_inventory(source)
        if current is None or current["digest"] != relay_digest:
            raise StateConflict("failed attempt relay drifted before external handoff admission")
        successor = self.external.register_relay_handoff(
            source["project_id"], source["node_key"], source["node_revision"],
            harness, external_id, request_key, instruction, handoff)
        return self._disposition_result(
            disposition, source, successor, dispatchable=True, handoff=handoff)

    def _prepare_relay(self, attempt, source):
        """Make the failed attempt's work physically reachable by the new run:
        request its branch head as the new worktree's base and park its staged
        drafts where the engine seeds them into the new staging. The failed
        attempt's own worktree and staging are never modified."""
        prior = self.attempts.get(attempt["context"]["relay_of"]["attempt_id"])
        if not source:
            raise StateConflict("a relay needs a registered source repository")
        inventory = self._relay_inventory(prior)
        if inventory is None:
            raise StateConflict("the failed attempt has no run branch to continue from; start a fresh attempt")
        expected = attempt["context"]["relay_of"].get("expected_digest")
        if expected and expected != inventory["digest"]:
            raise StateConflict("the failed attempt's branch or staged draft changed since it was read "
                                f"(relay_digest {expected} != {inventory['digest']}); read relay_inventory again")
        from core import run_isolation
        from core.workspace_manager import RelayDraftChanged
        # Artifact drafts remain relayable. Old CODE drafts cannot be copied
        # into a new direct-code attempt and then silently ignored by its runner.
        from skillflow.output_targets import target_for
        from skillflow.write_tools import _get_pattern
        # by-name-ok: creation-time relay admission; the new attempt has no run/pin yet.
        current_graph = getattr(self.sf, "_graphs", {}).get(attempt["workflow"])
        current_nodes = {n.id: n for n in getattr(current_graph, "steps", [])}
        for prior_step, files in inventory.get("staged_files", {}).items():
            node = current_nodes.get(prior_step)
            for filename in files:
                target = target_for(node)
                for slot in (getattr(node, "output_fixed", {}) or {}):
                    if _writer_declares(filename, _get_pattern(slot, node.output_fixed)):
                        target = target_for(node, slot)
                        break
                if target == "code":
                    raise StateConflict("Legacy code draft retained at " + prior_step + "/" + filename
                        + "; explicitly recover it into a code worktree before relaying to the new output target.")
        base = inventory["head_sha"]
        code = inventory.get("code_changes") or {"files": {}, "steps": {}, "unowned": []}
        if inventory.get("code_error"):
            raise StateConflict("Cannot inventory failed code: " + inventory["code_error"])
        if code["files"]:
            from core.code_relay import recovery_commit, require_quiet
            from skillflow.output_targets import atomic_json
            rec = run_isolation.record(self.db, prior["run_id"])
            prior_dir = self.ws._get_secure_path(prior["execution_project_id"]) / prior["workflow"]
            try:
                require_quiet(self.sf, prior["run_id"])
                base = recovery_commit(Path(rec["worktree_path"]), prior_dir, prior["run_id"],
                                       inventory["head_sha"], code, attempt["attempt_id"])
            except (ValueError, RuntimeError, OSError) as exc:
                raise StateConflict(str(exc)) from exc
            target_dir = self.ws._get_secure_path(attempt["execution_project_id"]) / attempt["workflow"]
            atomic_json(target_dir / ".code-output-relay.json", {
                "recovery_commit": base, "base_commit": inventory["head_sha"],
                "steps": code["steps"], "validated": False})
        run_isolation.request_base(self.db, attempt["execution_project_id"], base,
                                   note=f"relay of {prior['attempt_id']} (run {prior['run_id']}); code remains unvalidated")
        parked = {}
        prior_config = self.ws._get_secure_path(prior["execution_project_id"]) / prior["workflow"]
        for step, manifest in inventory["published_files"].items():
            if step in inventory["staged_files"]:
                # A newer unfinished revision has the existing recovery semantics.
                continue
            try:
                copied = self.ws.stage_relay_draft(prior_config / step, attempt["execution_project_id"],
                                                   step, attempt["workflow"], manifest=manifest)
            except RelayDraftChanged as e:
                raise StateConflict(f"published relay input changed while being copied ({e}); "
                                    "read relay_inventory again") from e
            if copied:
                parked[step] = copied
        for step, manifest in inventory["staged_files"].items():
            try:
                copied = self.ws.stage_relay_draft(prior_config / f"{step}.tmp", attempt["execution_project_id"],
                                                   step, attempt["workflow"], manifest=manifest)
            except RelayDraftChanged as e:
                raise StateConflict(f"the failed attempt's staged draft changed while being copied ({e}); "
                                    "read relay_inventory again") from e
            if copied:
                parked[step] = copied
        return {"attempt_id": prior["attempt_id"], "run_id": inventory["run_id"], "branch": inventory["branch"],
                "base_sha": base, "commits": inventory["commits"],
                "code_changes": code, "code_recovery_validated": False,
                "mainline_ahead_by": inventory["mainline_ahead_by"], "staged_files": parked,
                "published_files": inventory["published_files"],
                "digest": inventory["digest"], "error": inventory["error"]}

    # An attempt in one of these states has stopped producing work, so what it
    # did and did not do is now the whole record.
    _TERMINAL = ("candidate", "failed", "superseded", "abandoned")

    def get_receipt(self, project_id, receipt_id):
        """The acceptance a published receipt_id names, inside the project that
        issued it.

        The receipt id is what a caller is HANDED (a public transport publishes
        receipts, not attempts), so it has to be dereferenceable on its own:
        accepting a later revision clears the node's ``verified_receipt``, and
        the current node then cannot recover the real earlier acceptance. The
        receipt itself is append-only, so this reads it by identity.

        The project half of the read verdict is applied HERE too, not only at
        ``core.state_commands.execute``: ``refuse_unopened_project`` is the same
        predicate every other state read uses (``store.is_project_public``), so
        a forged route that bypasses `execute` still cannot hand an anonymous
        caller a project nobody opened — and the refusal is identical for a
        project that does not exist."""
        from core import state_privacy
        if state_privacy.trust_of(self) is not True:
            state_privacy.refuse_unopened_project(self.store, project_id)
        return self.attempts.receipt(project_id, receipt_id)

    def get_attempt(self, attempt_id):
        """The read surface's view of one attempt; a failed SkillFlow attempt
        carries its relay_inventory so the director can inspect the retained
        draft without a write call."""
        attempt = self.attempts.get(attempt_id)
        if attempt["status"] == "failed" and attempt["execution_kind"] == "skillflow":
            # Transport services bind the existing host runtime lazily; the
            # retained-output inventory needs it before reading the run graph.
            self._components()
            return self._with_refusals({**attempt, "relay_inventory": self._relay_inventory(attempt)})
        if attempt["execution_kind"] == "external" and attempt["artifact_kind"] == "git-sha1":
            from core import state_privacy
            from core.state_git_custody_reads import git_artifact_metadata
            # One answer for both trust levels. ``trusted`` is the declared
            # verdict (core.state_privacy.trust_of), and it decides exactly one
            # thing: whether the release record's ACTOR - who retired the bytes -
            # is disclosed. ``released_at`` and ``rule`` are answered to anyone
            # who may read the attempt, so a candidate whose bytes State
            # deliberately released is never reported as one still held (the
            # pre-fix answer) nor as a missing/legacy bundle. Metadata only: no
            # Git command, no payload read; old and new custody/release ledgers
            # are read through one lookup with C1 present-custody precedence.
            trusted = state_privacy.trust_of(self) is True
            with self.store.transaction() as conn:
                metadata = git_artifact_metadata(
                    conn, attempt["project_id"], attempt["artifact_ref"], trusted=trusted)
            # Derived from the already-visible columns only (no bytes); a
            # malformed reserved reference fails closed.
            attempt["git_artifact"] = metadata
        return self._with_refusals(attempt)

    @writer_only_read("bundle_bases")
    def bundle_bases(self, project_id, limit=40):
        """Project-scoped base discovery for platform Git custody deliveries.

        Returns ONLY the requesting project's present custody commits, newest
        first, bounded to 40 entries, with commit_sha, tree_sha, created_at and
        parent edges (empty when none exist). It never lists another project's
        commits and is a private authenticated State read.
        """
        from core.state_git_custody_reads import project_bases
        return project_bases(self.store, project_id, limit)

    def _with_refusals(self, envelope):
        """Carry the run's refused-call count into a TERMINAL attempt envelope.

        A refused call produced no output at all, so the only place its absence
        can still be noticed is the report that closes the attempt. Leaving it
        in ``get_run_summary`` meant the director had to already suspect it to
        go looking — which is the failure mode: run 0cf3c10b's review shipped
        without its commit history because two ``git_history`` calls never ran,
        and nothing in the attempt's terminal report said so.

        It stays its OWN field. Folding it into any failure count would erase
        the distinction the count exists to carry: a failed call left a result
        to read, a refused one left a hole. ``None`` for ``total`` means the
        count could not be taken and must never be read as "nothing was
        refused".
        """
        if (not isinstance(envelope, dict)
                or envelope.get("execution_kind") != "skillflow"
                or envelope.get("status") not in self._TERMINAL
                or not envelope.get("run_id")):
            return envelope
        from core.run_driver import refused_tool_calls
        try:
            self._components()
            refused = refused_tool_calls(self.sf, envelope["run_id"])
        except Exception as exc:  # noqa: BLE001
            refused = {"total": None, "unreadable": f"{type(exc).__name__}: {str(exc)[:160]}"}
        return {**envelope, "refused_tool_calls": refused}

    def recover_attempt(self, attempt_id, claim_id=None, fence=None):
        attempt = self.attempts.get(attempt_id)
        if attempt["execution_kind"] == "external":
            return self.external.inspect(attempt_id)
        self._components()
        manifest = self.registry.get(attempt["workflow"])
        if manifest is None:
            raise StateConflict("workflow registration unavailable; preserve the attempt")
        if attempt["run_id"]:
            return self._attach_and_observe(attempt_id, manifest)
        return self._launch_or_recover(attempt, manifest, self._source(attempt["project_id"]),
                                       claim_id=claim_id, fence=fence)

    def _artifact(self, attempt):
        from core import run_isolation
        rec = run_isolation.record(self.db, attempt["run_id"])
        if not rec:
            raise StateConflict("candidate lacks its run-isolation provenance")
        if rec["mode"] == run_isolation.MODE_READ_SNAPSHOT:
            # A read snapshot is handed to a run that owns NO repository: it
            # cannot commit, so the commit it was pinned to READ is provably not
            # its output. Pinning that commit as the artifact is the
            # pass-on-absence shape: record_evidence binds a verdict to
            # (attempt, artifact_ref), so the reviewer would be attesting about
            # a tree containing none of the attempt's work. What such a run
            # delivers is its promoted output step, so hash that.
            path = run_isolation.resolve_for_resolver(self.db, attempt["run_id"])
            if not isinstance(path, str):
                raise StateConflict("candidate source root is not an isolated tree")
            # Still prove the accepted dependencies are in the tree it read.
            self._dependency_context(attempt, path)
            return self._output_digest(attempt)
        if rec["mode"] == run_isolation.MODE_WORKTREE:
            path = run_isolation.resolve_for_resolver(self.db, attempt["run_id"])
            if not isinstance(path, str):
                raise StateConflict("candidate source root is not an isolated tree")
            if self._git(path, "status", "--porcelain=v1", "--untracked-files=all"):
                raise StateConflict("candidate has uncommitted source; commit before reporting an artifact")
            # The source could have changed between preflight and isolation.
            # Check actual candidate ancestry as well, before it can be certified.
            self._dependency_context(attempt, path)
            commit = self._git(path, "rev-parse", "HEAD")
            # v1 uses 40-hex Git commits and 64-hex output-bundle digests.
            # Do not mistake a SHA-256-format Git commit for a non-code bundle
            # and thereby bypass downstream code-ancestry checks.
            if len(commit) != 40:
                raise StateConflict("this version requires SHA-1-format Git repositories; candidate retained")
            if rec.get("base_sha") and commit == rec["base_sha"]:
                # FAIL LOUD, do not pin the base commit. A code-declared run
                # whose worktree HEAD never moved committed nothing: that sha
                # holds none of this attempt's bytes, and every downstream
                # reader (evidence, acceptance receipt, dependency ancestry)
                # would treat an unrelated commit as the delivery.
                raise StateConflict(
                    "this attempt committed nothing: its worktree HEAD is still the commit it "
                    "started from, which contains none of its own output, so there is no code "
                    "artifact to pin. If this workflow delivers findings/analysis rather than "
                    "code, declare x-aitelier.repo_mode: none on its config so its output step "
                    "is hashed as the artifact instead")
            return artifact_ref(commit)
        if rec["mode"] != run_isolation.MODE_NONE:
            raise StateConflict("direct-mode source cannot be silently used as an isolated state artifact")
        return self._output_digest(attempt)

    def _output_digest(self, attempt):
        """Hash what the attempt actually produced: its promoted output step.

        The artifact of a run that owns no repository is its own deliverable,
        never a commit it merely read. Absence is an error here, never an
        empty pass: no declared output_step, a missing directory or an empty
        one all raise, so a bytes-less attempt cannot acquire an artifact for
        evidence to bind to.
        """
        host = attempt["context"].get("host_contract") or {}
        output_step = host.get("output_step")
        if not output_step:
            raise StateConflict("output-only workflow must declare an output_step for artifact hashing")
        base = self.ws.get_final_path(attempt["execution_project_id"], output_step, attempt["workflow"])
        workspace_root = self.ws.base_path.resolve()
        if (not base.is_dir() or base.is_symlink() or not base.resolve().is_relative_to(workspace_root)
                or any(parent.is_symlink() for parent in base.parents if parent != workspace_root)):
            raise StateConflict("final artifact directory is absent or outside the workspace")
        manifest_hashes = {}
        total = 0
        # Only hash files produced at this registered output location. Never
        # follow symlinks to secrets or other workspaces.
        for directory, dirs, files in os.walk(base, followlinks=False):
            for name in dirs:
                if (Path(directory) / name).is_symlink():
                    raise StateConflict("output contains a symlink; artifact scope is ambiguous")
            for name in files:
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    raise StateConflict("output contains a non-regular file")
                total += path.stat().st_size
                if total > 32 * 1024 * 1024 or len(manifest_hashes) >= 1000:
                    raise StateConflict("output exceeds the bounded artifact hashing budget")
                size = path.stat().st_size
                with path.open("rb") as stream:
                    body = stream.read(size + 1)
                if len(body) != size:
                    raise StateConflict("artifact changed during hashing; retry after the output settles")
                manifest_hashes[str(path.relative_to(base))] = hashlib.sha256(body).hexdigest()
        if not manifest_hashes:
            raise StateConflict("an empty output directory is not an artifact")
        return digest(manifest_hashes)

    def reconcile_attempt(self, attempt_id):
        attempt = self.attempts.get(attempt_id)
        if attempt["execution_kind"] == "external":
            return self.external.inspect(attempt_id)
        self._components()
        if not attempt["run_id"]:
            return {**attempt, "note": "No bound run; recover_attempt may bind an existing launch."}
        # A run bound after a lost launch response is reconciled against its real
        # isolation receipt here too (compare-and-set; a no-op once judged).
        attempt = self._reconcile_prior_candidate(attempt)
        observed = self.attempts.reconcile(attempt_id, self.sf, actor=self.actor)
        if observed["status"] == "failed":
            # What the director needs to choose between continue_from and a
            # fresh attempt: the retained commits and staged files, by step.
            return self._with_refusals({**observed, "relay_inventory": self._relay_inventory(observed)})
        if observed["status"] == "candidate" and not observed["artifact_ref"]:
            # The workflow SDK's precise isolation exception is imported only on
            # this workflow-artifact reconciliation path, which already needs the
            # SDK. The pure-State surface keeps no module-level workflow import,
            # and this branch never catches a generic Exception as success.
            from skillflow.exceptions import IsolationUnavailable
            try:
                artifact = self._artifact(observed)

            except StateConflict as exc:
                return self._with_refusals({**observed, "artifact_pending": True, "note": str(exc)})
            except IsolationUnavailable as exc:
                # The run's OWN isolated tree cannot be observed, so its
                # candidate artifact cannot be pinned. This is a specific,
                # recoverable artifact-pending condition — not a generic
                # recovery failure and not a programming error. Ownership,
                # refusal and candidate state are unchanged: the artifact stays
                # unset, nothing is verified, and no idle clearance follows.
                # The exact attempt identity is exposed so a director can act.
                return self._with_refusals({
                    **observed,
                    "artifact_pending": True,
                    "artifact_ref": None,
                    "artifact_pending_reason": "owned_worktree_unavailable",
                    "note": str(exc),
                    "action_required": {
                        "reason": "candidate_artifact_unavailable",
                        "attempt_id": attempt_id,
                        "attempt_status": observed["status"],
                        "node_key": observed.get("node_key"),
                        "run_id": observed.get("run_id"),
                        "artifact_ref": None,
                        "detail": str(exc),
                    },
                })
            observed = self.attempts.reconcile(attempt_id, self.sf, artifact, actor=self.actor)
        return self._with_refusals(observed)

    def record_evidence(self, attempt_id, evidence_id, criterion_id, verdict, artifact, report_ref, report_sha256, detail="",
                        director_identity=None):
        director_identity = evidence_director_identity(director_identity)
        self.reconcile_attempt(attempt_id)
        from core.state_report_integrity import retain_report, validate_evidence_semantics
        report_ref, report_bytes = retain_report(report_ref, report_sha256, completed=True)
        validate_evidence_semantics(report_bytes, criterion_id, verdict, artifact)
        return self.attempts.record_evidence(attempt_id, evidence_id, criterion_id, verdict, artifact,
                                             report_ref, report_sha256, self.actor, detail,
                                             report_bytes=report_bytes, director_identity=director_identity, sf=self.sf)

    def verify_node(self, project_id, node_key, expected_revision, attempt_id):
        self.reconcile_attempt(attempt_id)
        return self.attempts.verify(project_id, node_key, expected_revision, attempt_id, self.actor,
                                    require_report_bytes=True)

    def import_tasks(self, project_id, source_project_id):
        """Explicit legacy snapshot; completed tasks never become verified facts."""
        key(source_project_id, "source project")
        with self.store.transaction(write=True) as conn:
            self.store._project(conn, project_id)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
                raise StateGraphError("legacy task import is unavailable in a State-only database")
            if not conn.execute("SELECT 1 FROM runs WHERE project_id=?", (source_project_id,)).fetchone():
                raise StateGraphError("unknown legacy source project")
            rows = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY id", (source_project_id,))]
            if not rows:
                raise StateGraphError("legacy source has no tasks")
            specs, statuses = [], {}
            ids = {r["id"]: "legacy-" + str(r["id"]) for r in rows}
            for row in rows:
                try:
                    deps = json.loads(row["dependencies"] or "[]")
                except (TypeError, ValueError) as exc:
                    raise StateGraphError("legacy dependencies are malformed") from exc
                if not isinstance(deps, list) or any(type(d) is not int or d not in ids for d in deps):
                    raise StateGraphError("legacy task has a dangling or cross-project dependency")
                nk = ids[row["id"]]
                specs.append({"key": nk, "goal": text(row["prompt"], "legacy task goal"),
                              "dependencies": [ids[d] for d in deps],
                              "acceptance": [{"id": "legacy-revalidation", "kind": "review",
                                              "description": "Replace this import contract with explicit criteria and revalidate the historical result"}]})
                statuses[nk] = row["status"]
            created = self.store._add(conn, project_id, specs)
            for nk, status in statuses.items():
                if status in {"completed", "superseded"}:
                    imported = "CANDIDATE" if status == "completed" else "SUPERSEDED"
                    conn.execute("UPDATE state_nodes SET status=? WHERE project_id=? AND node_key=?", (imported, project_id, nk))
                self.store._event(conn, project_id, nk, "legacy_task_imported", {"source_project_id": source_project_id,
                                  "legacy_status": status, "requires_new_contract_and_validation": True})
            return {"created": created, "verified": 0, "note": "Legacy completion is historical, not acceptance."}


    def bind_source(self, project_id, repo_path, expected_revision=0):
        path = Path(text(repo_path, "repo_path", 4000)).expanduser().resolve()
        if not path.is_dir():
            raise StateGraphError("source repository must already exist")
        top = Path(self._git(path, "rev-parse", "--show-toplevel")).resolve()
        if top != path:
            raise StateGraphError("bind the repository root, not a subdirectory")
        common = str((path / self._git(path, "rev-parse", "--git-common-dir")).resolve())
        return self.portfolio.bind_source(project_id, str(path), common, expected_revision)

    def set_node_hold(self, project_id, node_key, held, expected_revision, reason, override_reason=None):
        from core.state_enforcement import hold_release_check, override_reason_text
        override_reason = override_reason_text(override_reason)
        from core.state_metadata import effective_run_references
        if held is False:
            # Protected references may be legacy runs, never reparented attempts.
            with self.store.transaction() as conn:
                refs = effective_run_references(conn, project_id, node_key)
            if refs:
                self._components()
                for _, _, rid in refs:
                    row = self.sf.get_run(rid)
                    if not row or row.get("id") != rid or row.get("status") not in {"completed", "failed"}:
                        raise StateConflict("protected external run is active or unknown; retain its hold")
                    audit = self.sf.audit_operation_owners(rid)
                    if (not isinstance(audit, dict) or audit.get("lost") != [] or audit.get("unknown") != []
                            or type(audit.get("alive")) is not int or audit["alive"] != 0):
                        raise StateConflict("protected external run has unretired/unknown operations")
        with self.store.transaction(write=True) as conn:
            override = None
            if held is False:
                if effective_run_references(conn, project_id, node_key) != refs:
                    raise StateConflict("protected references changed; reload before releasing the hold")
                override = hold_release_check(conn, project_id, node_key, self.actor, self.driver_id,
                                              self.is_admin, override_reason)
            result = self.portfolio._hold(conn, project_id, node_key, held, expected_revision, reason)
            if override:
                self.store._event(conn, project_id, node_key, "claim_overridden", {
                    "action": "set_node_hold", "actor": self.actor, "driver_id": self.driver_id,
                    "placer": override["placer"], "override_reason": override["override_reason"],
                    "break_glass": override["break_glass"]})
            if override and override["placer_driver"] and not override["break_glass"]:
                from core import driver_notices
                driver_notices.notify(
                    conn, target_driver_id=override["placer_driver"], kind="override_notice", project_id=project_id,
                    subject=f"your hold on {node_key} was released by {self.actor}",
                    body=f"Reason: {reason}. override_reason: {override['override_reason']}",
                    refs={"node_key": node_key})
        return result

    def retire_context_run_protection(self, project_id, node_key, reference_id, run_id,
                                      expected_revision, expected_payload_hash, request_key, reason):
        return self.portfolio.retire_context_run_protection(
            project_id, node_key, reference_id, run_id, expected_revision,
            expected_payload_hash, request_key, reason)

    def add_reference(self, project_id, node_key, reference_id, kind, ref, label, provenance_actor,
                      artifact_ref=None, report_sha256=None, protect=False):

        status = "historical"
        if kind == "run":
            key(ref, "run id")
            self._components()
            row = self.sf.get_run(ref)
            if not row or row.get("id") != ref:
                raise StateConflict("historical run identity is unknown")
            status = row["status"]
            protect = protect or status not in {"completed", "failed"}
        return self.portfolio.add_reference(project_id, node_key, reference_id, kind, ref, label,
                    provenance_actor, status, artifact_ref, report_sha256, protect)


    def set_node_priority(self, project_id, node_key, priority, expected_priority, reason,
                          director_identity=None):
        """Director-only scheduling change; never an acceptance write.

        The authenticated transport actor is the authority; ``director_identity``
        is validated self-declared provenance only. The store applies the
        compare-and-swap and writes the audit event.
        """
        from core.state_attempts import evidence_director_identity
        director_identity = evidence_director_identity(director_identity)
        return self.store.set_node_priority(project_id, node_key, priority, expected_priority, reason,
                                            actor=self.actor, director_identity=director_identity)


    def refresh_project(self, project_id, after=0, limit=20):
        from core.state_graph import integer
        integer(after, "after", 0, 2**63-1)
        integer(limit, "limit", 1, 50)
        with self.store.transaction() as conn:
            self.store._project(conn, project_id)
            rows = [dict(r) for r in conn.execute("SELECT seq,attempt_id,run_id FROM state_attempts "
                    "WHERE project_id=? AND seq>? AND (run_id IS NOT NULL OR execution_kind='external') ORDER BY seq LIMIT ?", (project_id, after, limit + 1))]
        results = []
        for row in rows[:limit]:
            try:
                updated = self.reconcile_attempt(row["attempt_id"])
                results.append({"attempt_id": row["attempt_id"], "status": updated["status"],
                                "artifact_pending": updated.get("artifact_pending", False)})
            except Exception as exc:
                # Observation failure retains state; one broken run must not hide
                # all others. No attempt is launched, stopped, or approved here.
                results.append({"attempt_id": row["attempt_id"], "error": type(exc).__name__})
        return {"results": results, "next_after": rows[limit-1]["seq"] if len(rows)>limit else None,
                "effects": "observations only; no launch, approval or acceptance"}
