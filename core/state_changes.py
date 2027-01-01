"""Durable State event waits; notifications are hints, SQLite is authoritative."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager

_lock = threading.Lock()
_waiters = {}
# Routine execution progress does not require another model turn.
_QUIET = {"host_contract_pinned", "attempt_reserved", "external_attempt_registered",
          "attempt_launching", "attempt_bound", "prior_candidate_included"}


@contextmanager
def subscribe(db_path):
    loop, event = asyncio.get_running_loop(), asyncio.Event()
    token = (loop, event)
    with _lock:
        _waiters.setdefault(str(db_path), set()).add(token)
    try:
        yield event
    finally:
        with _lock:
            group = _waiters[str(db_path)]
            group.discard(token)
            if not group:
                del _waiters[str(db_path)]


def notify(db_path):
    with _lock:
        subscribers = list(_waiters.get(str(db_path), ()))
    for loop, event in subscribers:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass  # Closing caller loop; durable event remains replayable.


def scan(store, project_id, after, node_keys, attempt_ids, note_after_revision,
         filter_mode, actionable_only, limit, include_lease_events=True):
    # Filter in SQL so an unbounded quiet backlog never becomes an unbounded read.
    with store.transaction() as conn:
        store._project(conn, project_id)
        high = conn.execute("SELECT COALESCE(MAX(seq),0) FROM state_events WHERE project_id=?",
                            (project_id,)).fetchone()[0]
        clauses, args = ["project_id=?", "seq>?", "seq<=?"], [project_id, after, high]
        filters, filter_args = [], []
        if node_keys is not None:
            marks = ",".join("?" for _ in node_keys)
            filters.append("(node_key IS NULL OR node_key IN (WITH RECURSIVE relevant(k) AS ("
                "SELECT node_key FROM state_nodes WHERE project_id=? AND node_key IN (" + marks + ") "
                "UNION SELECT d.dependency_key FROM state_dependencies d JOIN relevant r ON d.node_key=r.k "
                "WHERE d.project_id=?) SELECT k FROM relevant) OR EXISTS "
                "(SELECT 1 FROM json_each(payload_json,'$.invalidated') WHERE value IN (" + marks + ")))")
            filter_args.extend([project_id, *node_keys, project_id, *node_keys])
        if attempt_ids is not None:
            filters.append("json_extract(payload_json,'$.attempt_id') IN (" +
                           ",".join("?" for _ in attempt_ids) + ")")
            filter_args.extend(attempt_ids)
        if note_after_revision is not None:
            filters.append("(event_type='driver_note_updated' AND "
                           "COALESCE(json_extract(payload_json,'$.revision'),0)>?)")
            filter_args.append(note_after_revision)
        if filters:
            joiner = " OR " if filter_mode == "any" else " AND "
            clauses.append("(event_type='director_message_received' OR (" +
                           joiner.join(filters) + "))")
            args.extend(filter_args)
        if not include_lease_events:
            from core.state_claims import LEASE_EVENTS
            clauses.append("event_type NOT IN (" + ",".join("?" for _ in LEASE_EVENTS) + ")")
            args.extend(LEASE_EVENTS)
        if actionable_only:
            clauses.append("event_type NOT IN (" + ",".join("?" for _ in _QUIET) + ")")
            args.extend(sorted(_QUIET))
            clauses.append("(event_type NOT IN ('attempt_observed','external_attempt_observed') "
                           "OR COALESCE(json_extract(payload_json,'$.status'),'') "
                           "NOT IN ('running','reserved','launching'))")
        rows = conn.execute("SELECT * FROM state_events WHERE " + " AND ".join(clauses) +
                            " ORDER BY seq LIMIT ?", [*args, limit + 1]).fetchall()
    events = []
    for row in rows[:limit]:
        event = dict(row)
        event["payload"] = json.loads(event.pop("payload_json"))
        events.append(event)
    cursor = events[-1]["seq"] if len(rows) > limit else max(after, high)
    return events, cursor


RIDE_ALONG = 5
# A wait read refused by a held SQLite lock is retried inside the wait's own
# deadline. The pause is short so a released lock is noticed promptly; the
# transaction itself already waited out its busy_timeout off the event loop.
_READ_LOCK_RETRY_SECONDS = 0.2


def _is_read_lock_error(error):
    """True only for SQLite's held-lock refusal, never a permanent SQL error."""
    from core.state_graph import _is_write_lock_error
    return _is_write_lock_error(error)


def _read_lock_busy():
    """The retryable refusal for a wait whose reads stayed locked through its deadline.

    Nothing was observed, so no idle/timeout decision may be returned; the same
    wait is worth repeating. ``StateWriteBusy`` is the repository's typed busy
    refusal, so every transport already answers it as 503 + Retry-After.
    """
    from core.state_graph import (STATE_WRITE_BUSY_CODE, STATE_WRITE_BUSY_RETRY_AFTER,
                                  StateWriteBusy)
    return StateWriteBusy(
        f"{STATE_WRITE_BUSY_CODE}: another writer held the State database lock "
        f"for the whole wait; nothing was observed, so retry the same wait after "
        f"{STATE_WRITE_BUSY_RETRY_AFTER} s")


def _inbox_fields(include, inbox_after, inbox, riding):
    """The private inbox part of a wait's answer: none when it is off; the cursor and the page; and,
    for a caller that did not ask for it and holds no cursor (`riding`), how many are unread in all
    (driver_inbox_unread) - the page shows at most RIDE_ALONG of them."""
    if not include:
        return {}
    page = inbox["messages"] if inbox else []
    return {"next_inbox_after": inbox_after, "driver_inbox": page,
            **({"driver_inbox_unread": inbox["matched_total"] if inbox else 0} if riding else {})}


def _wait_inbox(service, inbox_after, limit):
    """The private inbox part of one wait (owner 2026-11-29): UNREAD deliveries only - one already
    acknowledged or resolved is never handed back as news - and, for a caller with no cursor yet
    (inbox_after 0), the NEWEST `limit` of them rather than the oldest, returned oldest first, with
    the cursor at the head of the inbox so the next wait answers only what arrives after it. A caller
    with a cursor reads forward from it as before (ascending, so a burst is caught up page by page),
    the cursor moving past read rows too."""
    page = service.driver_inbox.list_driver_messages(None, inbox_after, limit, newest=inbox_after == 0, statuses=["unread"])
    if inbox_after == 0:
        page = {**page, "messages": list(reversed(page["messages"]))}
    return page


async def wait_for_state_change(service, project_id, after=0, node_keys=None, attempt_ids=None,
                                note_after_revision=None, filter_mode="all", actionable_only=True,
                                timeout_seconds=30.0, limit=100, return_when_idle=False,
                                include_lease_events=True, include_driver_inbox=None, inbox_after=0):
    # A driver blocked here is present (presence v2 wait marker, kept in the
    # database): online, and its offline declaration ends.
    from core import driver_presence
    async with driver_presence.driver_waiting(getattr(service, "db", None), getattr(service, "driver_id", None),
                                              timeout_seconds):
        return await _wait_for_state_change(
            service, project_id, after, node_keys, attempt_ids, note_after_revision, filter_mode,
            actionable_only, timeout_seconds, limit, return_when_idle,
            include_lease_events=include_lease_events, include_driver_inbox=include_driver_inbox,
            inbox_after=inbox_after)


async def _wait_for_state_change(service, project_id, after=0, node_keys=None, attempt_ids=None,
                                 note_after_revision=None, filter_mode="all", actionable_only=True,
                                 timeout_seconds=30.0, limit=100, return_when_idle=False,
                                 include_lease_events=True, include_driver_inbox=None, inbox_after=0):
    # Service callers receive the same strict contract as REST/MCP callers.
    from core.state_commands import WaitForStateChange
    from core.state_graph import StateGraphError, key
    args = WaitForStateChange(project_id=project_id, after=after, node_keys=node_keys,
        attempt_ids=attempt_ids, note_after_revision=note_after_revision, filter_mode=filter_mode,
        actionable_only=actionable_only, timeout_seconds=timeout_seconds,
        limit=limit, return_when_idle=return_when_idle, include_lease_events=include_lease_events,
        include_driver_inbox=include_driver_inbox, inbox_after=inbox_after)
    key(project_id, "project_id")
    for value in (node_keys or []) + (attempt_ids or []):
        key(value)
    # Owner 2026-11-29: the private inbox is on by default - for a caller that has one (a driver
    # identity); an owner, admin or external caller without one waits as before, unrefused.
    defaulted = include_driver_inbox is None
    initial_inbox_after, wake_floor = inbox_after, None
    # A caller that did not ask for the inbox and holds no cursor gets a SHORT ride-along page and
    # the count (platform director 199: the newest 100 rode along at 216 KB on every return).
    riding = defaulted and inbox_after == 0
    if defaulted:
        # Never the shared public reader identity (every external token waits as it): its inbox is
        # nobody's own, and a default must not start handing it out (platform director 193).
        from core.drivers import PUBLIC_DRIVER_ID
        driver_id = getattr(service, "driver_id", None)
        include_driver_inbox = bool(driver_id) and driver_id != PUBLIC_DRIVER_ID
    loop = asyncio.get_running_loop()
    deadline = loop.time() + args.timeout_seconds
    cursor = after
    recovery_after = 0
    # The first observation cycle is unconditional: the caller's deadline bounds
    # the wait for a change, not the measurement that decides whether one exists.
    observed = False
    # Subscribe BEFORE reading: a commit between the read and sleep sets this
    # event. Clear BEFORE the next read, never after it.
    with subscribe(service.db.db_path) as signal:
        while True:
            signal.clear()
            cycle_cursor = cursor
            try:
                # Lease expiry is noticed lazily: each wait iteration (about once a
                # second while idle) emits any lease_expired event that came due.
                await asyncio.to_thread(_sweep_leases, service, project_id)
                events, cursor = await asyncio.to_thread(
                    scan, service.store, project_id, cursor, node_keys, attempt_ids,
                    note_after_revision, filter_mode, actionable_only, limit, include_lease_events)
                inbox = None
                if include_driver_inbox:
                    try:
                        inbox = await asyncio.to_thread(_wait_inbox, service, 0 if riding else inbox_after, min(limit, RIDE_ALONG if riding else 100))
                    except sqlite3.OperationalError as exc:
                        if _is_read_lock_error(exc):
                            # A held lock is transient contention, not a reason to drop
                            # a real inbox wake: retry the whole cycle below.
                            raise
                        if not defaulted:
                            raise
                        # A defaulted inbox never fails a wait on a non-lock failure: a
                        # caller that cannot read one (not an active recipient, or a
                        # store without the driver registry) waits as before.
                        include_driver_inbox, inbox = False, None
                    except StateGraphError:
                        # A defaulted inbox never fails a wait: a caller that cannot read one (not an
                        # active recipient, or a store without the driver registry) waits as before.
                        if not defaulted:
                            raise
                        include_driver_inbox, inbox = False, None
                    else:
                        inbox_after = inbox["next_after"]
                        # A caller that did not ask for the inbox and holds no cursor (it never sends
                        # inbox_after back) is woken only by a letter that arrives during this wait:
                        # what was already unread rides along in the answer but does not end the wait,
                        # or every wait of such a caller would return at once until it read them all.
                        if wake_floor is None and defaulted and initial_inbox_after == 0:
                            wake_floor = inbox["next_after"]
                inbox_wakes = bool(inbox and inbox["messages"]) and (
                    wake_floor is None or any(m["seq"] > wake_floor for m in inbox["messages"]))
                if events or inbox_wakes:
                    return {"events": events, "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": False}
                recovery_ok = True
                if timeout_seconds > 0 and (service.sf is not None or service.runtime_factory is not None):
                    # One bounded page per observation cycle; rotated to prevent
                    # starvation. No executor is composed for State-only deployments.
                    recovery_ok = None  # Pending until this wait observes a recovery page.
                    if not observed:
                        # Not bounded by the deadline: a stored paused status must be
                        # refreshed before any idle decision, however small the budget.
                        recovery_after, recovery_ok = await asyncio.to_thread(
                            recover_page, service, project_id, recovery_after, node_keys,
                            attempt_ids, filter_mode)
                    else:
                        remaining = deadline - loop.time()
                        if remaining > 0:
                            try:
                                recovery_after, recovery_ok = await asyncio.wait_for(asyncio.to_thread(
                                    recover_page, service, project_id, recovery_after, node_keys,
                                    attempt_ids, filter_mode), timeout=remaining)
                            except asyncio.TimeoutError:
                                return {"events": [], "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": True}
                observed = True

                if args.return_when_idle and recovery_ok is False:
                    # Recovery failures cannot authorize a decision from cached state.
                    # Preserve actionable events committed by other rows in the page.
                    events, cursor = await asyncio.to_thread(
                        scan, service.store, project_id, cursor, node_keys, attempt_ids,
                        note_after_revision, filter_mode, actionable_only, limit, include_lease_events)
                    if events:
                        return {"events": events, "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": False}
                    return {"events": [], "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": False,
                            "reason": "observation_unavailable"}
                # Recovery may have committed an actionable event; read it before sleeping.
                if signal.is_set():
                    continue
                # Finish a bounded recovery sweep before interpreting cached status.
                # In particular a resumed checkpoint may still be projected paused.
                if recovery_after and recovery_ok is not None:
                    if loop.time() >= deadline:
                        return {"events": [], "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": True}
                    continue
                if args.return_when_idle and recovery_ok is not None:
                    outcome = await asyncio.to_thread(
                        wait_disposition, service.store, project_id, cursor, node_keys,
                        attempt_ids, note_after_revision, filter_mode, include_lease_events)
                    if outcome == "rescan":
                        continue
                    if outcome is not None:
                        return {"events": [], "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": False, **outcome}
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return {"events": [], "next_after": cursor, **_inbox_fields(include_driver_inbox, inbox_after, inbox, riding), "timed_out": True}
                try:
                    # Other processes do not share the notification registry. This
                    # bounded server-side fallback also replays commits after restart.
                    await asyncio.wait_for(signal.wait(), timeout=min(1.0, remaining))
                except asyncio.TimeoutError:
                    pass
            except sqlite3.OperationalError as exc:
                if not _is_read_lock_error(exc):
                    raise
                # A locked read observed nothing: keep the cursor where it was so
                # the retry re-reads the same window, and never decide idle/timeout
                # from a failed observation.
                cursor = cycle_cursor
                if loop.time() >= deadline:
                    raise _read_lock_busy() from exc
                remaining = deadline - loop.time()
                try:
                    await asyncio.wait_for(signal.wait(),
                                           timeout=min(_READ_LOCK_RETRY_SECONDS, remaining))
                except asyncio.TimeoutError:
                    pass
                continue


def _sweep_leases(service, project_id):
    """Best effort: a busy database must not turn a wait into an error. The
    next iteration (or a claim read) sweeps again; nothing is lost."""
    claims = getattr(service, "claims", None)
    if claims is None:
        return
    try:
        claims.sweep(project_id)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("lease sweep failed for %s", project_id, exc_info=True)


def _candidate_selection(attempt_ids=None):
    """Only current candidates affect project/node ownership snapshots.

    Match StateAttempts' latest-per-node and revision/contract eligibility;
    leave every noncandidate owner visible regardless of its node's age/hold.
    Explicit attempt watches may inspect historical candidate rows, but must
    not reconcile them merely to diagnose their retained missing artifact.
    """
    current = """(EXISTS (SELECT 1 FROM state_nodes n
        WHERE n.project_id=state_attempts.project_id AND n.node_key=state_attempts.node_key
        AND n.revision=state_attempts.node_revision AND n.contract_hash=state_attempts.contract_hash
        AND n.status!='SUPERSEDED')
        AND NOT EXISTS (SELECT 1 FROM state_attempts newer
        WHERE newer.project_id=state_attempts.project_id AND newer.node_key=state_attempts.node_key
        AND newer.seq>state_attempts.seq))"""
    args = []
    if attempt_ids:
        current = "(attempt_id IN (" + ",".join("?" for _ in attempt_ids) + ") OR " + current + ")"
        args.extend(attempt_ids)
    return "(status!='candidate' OR " + current + ")", args


def wait_disposition(store, project_id, cursor, node_keys, attempt_ids,
                     note_after_revision=None, filter_mode="all", include_lease_events=True):
    """An idle decision is a snapshot, never proof of remote quiescence."""
    with store.transaction() as conn:
        # Check event watermark and attempts in one snapshot. A commit after the
        # scan must be replayed before returning an idle/action-required result.
        high = conn.execute("SELECT COALESCE(MAX(seq),0) FROM state_events WHERE project_id=?",
                            (project_id,)).fetchone()[0]
        if high > cursor:
            return "rescan"
        note_pending = note_after_revision is not None
        if note_pending:
            row = conn.execute("SELECT revision FROM state_driver_notes WHERE project_id=?",
                               (project_id,)).fetchone()
            current = row["revision"] if row else 0
            if current > note_after_revision:
                return {"reason": "driver_note_changed", "note_revision": current}
        filters, filter_args = [], []
        if node_keys is not None:
            marks = ",".join("?" for _ in node_keys)
            filters.append("node_key IN (WITH RECURSIVE relevant(k) AS ("
                "SELECT node_key FROM state_nodes WHERE project_id=? AND node_key IN (" + marks + ") "
                "UNION SELECT d.dependency_key FROM state_dependencies d JOIN relevant r ON d.node_key=r.k "
                "WHERE d.project_id=?) SELECT k FROM relevant)")
            filter_args.extend([project_id, *node_keys, project_id])
        if attempt_ids is not None:
            filters.append("attempt_id IN (" + ",".join("?" for _ in attempt_ids) + ")")
            filter_args.extend(attempt_ids)
        candidates, candidate_args = _candidate_selection(attempt_ids)
        clauses, args = ["project_id=?", candidates], [project_id, *candidate_args]
        if filters:
            joiner = " OR " if filter_mode == "any" else " AND "
            clauses.append("(" + joiner.join(filters) + ")")
            args.extend(filter_args)
        rows = conn.execute("SELECT * FROM state_attempts WHERE " +
                            " AND ".join(clauses), args).fetchall()
        paused = [{"attempt_id": row["attempt_id"], "status": row["status"]}
                  for row in rows if row["status"] == "paused"]
        if paused:
            return {"reason": "action_required", "attempts": paused}
        # A completed workflow whose candidate artifact was never pinned (its
        # owned worktree is unavailable) is actionable, not idle work: expose
        # its exact identity and keep the artifact unset. It is never read as
        # verified, and it never silently clears the wait.
        unpinned = [{"attempt_id": row["attempt_id"], "status": row["status"],
                     "artifact_ref": None}
                    for row in rows
                    if row["status"] == "candidate" and row["artifact_ref"] is None]
        if unpinned:
            return {"reason": "action_required", "attempts": unpinned}
        # An allowlist of terminal states fails conservatively for unknown or
        # future statuses. Reservations and external registrations count as work.
        waiting = [row for row in rows if row["status"] not in {"candidate", "failed", "superseded", "abandoned"}]
        if waiting and include_lease_events:
            # Only attempts nobody renewed past their grace remain: that is work
            # to decide (design §4.5), not something to keep waiting on. The
            # attempts are reported, never changed.
            from core.state_claims import attempt_lease_view
            leases = [attempt_lease_view(row) for row in waiting]
            if all(lease["lease_state"] == "reclaimable" for lease in leases):
                return {"reason": "action_required", "attempts": [
                    {"attempt_id": row["attempt_id"], "status": row["status"], **lease}
                    for row, lease in zip(waiting, leases)]}
        if waiting:
            return None
        if note_pending:
            return None
        return {"reason": "nothing_to_wait"}


def reconcile_workflow_project(db, ws, sf, project_id):
    """Lifecycle projection only: never start, approve, or verify execution."""
    # Avoid creating State tables for legacy-only hosts.
    with db.get_connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='state_attempts'").fetchone():
            return []
        ids = [r[0] for r in conn.execute("SELECT attempt_id FROM state_attempts "
               "WHERE execution_project_id=? AND run_id IS NOT NULL AND execution_kind='skillflow'",
               (project_id,))]
    if not ids:
        return []
    from core.state_service import StateService
    # Reconciliation needs no workflow registry: the attempt pins its contract.
    service = StateService(db, ws, sf, registry={}, project_read_trusted=True)
    results = []
    for aid in ids:
        try:
            results.append(service.reconcile_attempt(aid))
        except Exception:
            import logging
            logging.getLogger(__name__).exception("State workflow reconciliation failed for %s", aid)
    return results


_recovering = set()


def recover_page(service, project_id, after, node_keys, attempt_ids, filter_mode="all"):
    identity = str(service.db.db_path)
    with _lock:
        if identity in _recovering:
            # Another observer is active; no fresh page or failure was observed.
            return after, None
        _recovering.add(identity)
    try:
        return _recover_page(service, project_id, after, node_keys, attempt_ids, filter_mode)
    finally:
        with _lock:
            _recovering.discard(identity)


def _recover_page(service, project_id, after, node_keys, attempt_ids, filter_mode="all"):
    with service.store.transaction() as conn:
        service.store._project(conn, project_id)
        clauses = ["project_id=?", "seq>?", "run_id IS NOT NULL", "execution_kind='skillflow'",
                   "(status IN ('running','paused','unknown') OR (status='candidate' AND artifact_ref IS NULL))"]
        candidates, _ = _candidate_selection()
        clauses.append(candidates)
        args = [project_id, after]
        # Node and attempt scopes form ONE OR/AND filter group, exactly as the
        # matching wait filters them. Without this a union scope required the
        # node and attempt filters to intersect, so a selected completed owner
        # could stay cached as running and merely time out.
        filters, filter_args = [], []
        if node_keys is not None:
            marks = ",".join("?" for _ in node_keys)
            filters.append("node_key IN (WITH RECURSIVE relevant(k) AS ("
                "SELECT node_key FROM state_nodes WHERE project_id=? AND node_key IN (" + marks + ") "
                "UNION SELECT d.dependency_key FROM state_dependencies d JOIN relevant r ON d.node_key=r.k "
                "WHERE d.project_id=?) SELECT k FROM relevant)")
            filter_args.extend([project_id, *node_keys, project_id])
        if attempt_ids is not None:
            filters.append("attempt_id IN (" + ",".join("?" for _ in attempt_ids) + ")")
            filter_args.extend(attempt_ids)
        if filters:
            joiner = " OR " if filter_mode == "any" else " AND "
            clauses.append("(" + joiner.join(filters) + ")")
            args.extend(filter_args)
        rows = conn.execute("SELECT seq,attempt_id FROM state_attempts WHERE " +
                            " AND ".join(clauses) + " ORDER BY seq LIMIT 10", args).fetchall()
    recovered = True
    for row in rows:
        try:
            service.reconcile_attempt(row["attempt_id"])
        except Exception:
            import logging
            logging.getLogger(__name__).exception("State wait recovery failed for %s", row["attempt_id"])
            recovered = False
    return (rows[-1]["seq"] if len(rows) == 10 else 0), recovered

