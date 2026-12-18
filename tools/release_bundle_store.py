#!/usr/bin/env python3
"""Release retained Git bundle bytes that no LIVE consumer can still ask for.

Two shapes are sanctioned, and what separates them is whether the database is
QUIET. The attended, whole-pass shape belongs inside the compaction window (see
"Space" below)::

    python tools/release_bundle_store.py DB                       # projection only
    python tools/release_bundle_store.py DB --dry-run [--limit N] # same, explicit
    python tools/release_bundle_store.py DB --apply --actor NAME [--window-days N]
                                                 [--retention-days N]
                                                 [--batch-size N] [--limit N]

The unattended, LIVE shape is one batch at a time, with a pause so a waiting
writer can take the lock in the gap (``deploy/aitelier-retention-reaper.service``
runs exactly this)::

    python tools/release_bundle_store.py DB --apply --actor NAME --pause-seconds 5

Which shape is safe where is not a matter of taste: "Cost" below carries the
measured per-batch lock hold and the server's own writer budget.

NO ARGUMENT IS A DRY RUN. Without ``--apply`` this tool writes NOTHING: it walks
the SAME batch loop the release would take, and reports the digests the rule
selects, the keyframes a surviving delta pins, the number of batches the pass
takes, and the row count and byte totals of the WHOLE pass - every batch, not the
first payload-capped one. ``--apply`` is the only way to write, and it needs
``--actor`` because every release row names who decided it.

What a release IS (owner rulings 2026-11-20 and 2026-12-09; measured in
``evidence/bundle-store-release-20261120/``): the bytes have no live consumer any
more - no acceptance receipt, no in-flight attempt, no unretired protected
reference, no open worktree base, no base request that can still take effect.
It is NOT "nothing names the commit": every attempt, observation, evidence,
history link and event keeps naming the commit after the release, and the
unchanged ``state_git_artifacts`` row keeps its commit, tree, digest and
reference. What leaves is the payload; what stays is the identity and one
append-only ``state_git_bundle_releases`` row per digest saying when, by whom,
under which rule and how many bytes - so the ledger can subtract them and a
reader can tell "released" from "missing" (``state_git_bundle_custody``).

``--retention-days`` (default 30) is how long an ACCEPTANCE RECEIPT still pins a
bundle's bytes: an accepted candidate is re-examinable while its receipt is
younger than the window, and the receipt is not a promise to keep the bytes for
the life of the ledger. ``0`` is no age bound at all and reproduces the
unbounded selection; the summary's ``rule`` carries the window the pass actually
ran under (``no-live-consumer@2/retention=30d``, or ``...=unbounded`` for 0).

The durable migration marker is a safety brake: ``--set-migration-marker
--actor NAME --reason TEXT`` and ``--clear-migration-marker --actor NAME``
update the private single-row State marker (no feature flag needed). While the
marker is active, projection and ``--apply`` both select nothing, write nothing
and report ``paused_by_migration: true`` with the marker's audit fields.

Space: a delete moves bytes into free pages; SQLite cannot return them to the
filesystem while ``PRAGMA auto_vacuum`` is 0, and the release forces
``PRAGMA secure_delete=OFF`` for its DELETE on the connection it uses (some
SQLite builds compile with ``SQLITE_SECURE_DELETE`` and default it to 1), so a
released payload is NOT zeroed. The caller's pragma value is restored when the
release returns. The file only shrinks after an offline compaction, exactly as
``tools/migrate_bundle_store.py`` documents:

    1. python tools/release_bundle_store.py DB            (projection; writes nothing)
    2. stop the server and everything else that opens DB
    3. python tools/release_bundle_store.py DB --apply --actor NAME
    4. sqlite3 DB "PRAGMA wal_checkpoint(TRUNCATE);"
    5. sqlite3 DB "VACUUM INTO '/path/with/room/new.db'"
    6. Verify the copy: sqlite3 new.db "PRAGMA integrity_check; PRAGMA foreign_key_check;"
       and python tools/migrate_bundle_store.py /path/with/room/new.db --verify --dry-run
    7. Swap: mv DB DB.pre-release (with any DB-wal / DB-shm), move new.db to DB,
       start the server, materialize one surviving candidate, check one released
       commit is REFUSED as released (not as corrupt), then remove the old file.

``--apply`` is step 3, AFTER the server stops, and for a COMPACTION that order is
not stylistic: every batch runs the rule's whole-store selection inside its own
``BEGIN IMMEDIATE`` (``core/state_git_artifacts.release_bundles`` opens the
transaction before calling ``release_plan``), and while a server is up that is
the one SQLite write lock every driver's State write waits on. The projection in
step 1 writes nothing, so it may run against a live database.

A LIVE release is a different shape, and it is bounded by the server's own
budget rather than by hope. The backend gives up on a State write after
``core/state_graph.STATE_WRITE_LOCK_SECONDS`` (10 s) of waiting and raises the
typed, retryable ``StateWriteBusy``; one batch of this tool holds the lock for
the rule's whole-store selection, measured 2026-12-09 on the live 2,700-row /
86.6 GB store as 4.7-6.7 s for that selection and ~8 s per batch end to end (a
ten-batch projection at ``--batch-size 200 --max-payload-mib 1024`` took 81.8 s).
ONE batch therefore fits inside a waiter's budget while
a back-to-back loop does not: ``--pause-seconds`` sleeps between batches, so a
writer waiting out one batch takes the lock in the gap and its worst case stays
one batch instead of the whole pass. That is why the daily unit runs
``--batch-size 32 --pause-seconds 5``; the pause is part of the safety argument,
not a throttle - re-measure the batch hold against the 10 s budget before
removing it or raising ``--batch-size``.

Two terms that made that hold scale with the database were fixed on 2026-12-17:
each correlated consumer lookup of the release rule is now an index search
(created by normal State/host schema initialization, including on existing
databases), and ``release_bundles`` forces ``PRAGMA secure_delete=OFF`` for its
DELETE even on SQLite builds whose default is 1. Measured in the throwaway
container on the 4,000-artifact fixture in
``tests/integration/test_bundle_release_hold_bounds.py``: ``release_plan``
0.0086 s cold / 0.0080 s warm (was 0.405 / 0.407 s before the indexes), and a
384 MiB release transaction 0.33 s (was 5.22 s with ``secure_delete=1``).
``--pause-seconds`` and ``--batch-size`` still bound a live database; re-measure
against the live store before removing the pause or raising the batch size.

Cost, measured on this host 2026-11-26 (2,109 rows, an 18.4 GB database): one
batch's ``release_plan`` is the expensive term at a few seconds warm (3.1 s,
measured twice), the whole two-batch projection measured 24.46 s at 13:26Z and
12.42 s at 14:41Z on a store that grew between those two runs, and the
store-wide counter ``store_totals`` is milliseconds (``length(blob)`` reads the
record header, not the payload). Counts and times both grow with the store, so
re-project before quoting any of these. Re-measured 2026-12-09 (2,700 rows, an
86.6 GB database, ``--retention-days 30``): the ten-batch projection of 1,215
rows / 10,012,470,260 payload bytes ran 81.8 s end to end, i.e. ~8 s per batch,
and the rule's own selection alone 4.7-6.7 s. Re-measured 2026-12-17 after the
release-rule indexes and forced ``secure_delete=OFF`` on a scratch 4,000-row
fixture: selection ~8 ms, 384 MiB release transaction 0.33 s. ``--batch-size``
and ``--max-payload-mib`` bound one transaction's work; the WAL is truncated
after each batch.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.state_git_artifacts import (  # noqa: E402
    BUNDLE_STORE, CUSTODY_VIEW, MAX_BUNDLE_BYTES, RELEASE_TABLE, RETENTION_DAYS,
    recorded_rule, release_bundles, release_plan, store_totals)
from core.state_graph import StateConflict  # noqa: E402

ARTIFACTS = "state_git_artifacts"
NO_DELETE = "state_git_bundle_store_no_delete"
REQUIRED = (ARTIFACTS, BUNDLE_STORE, RELEASE_TABLE)


def _connect(path, readonly):
    if readonly:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True,
                               isolation_level=None)
    else:
        conn = sqlite3.connect(path, isolation_level=None)
        # Match the documented contract on every SQLite build; release_bundles
        # also forces this for its own DELETE and restores the caller's value.
        conn.execute("PRAGMA secure_delete=OFF")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _has(conn, kind, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                        (kind, name)).fetchone() is not None


def _require_schema(conn, path):
    """Refuse on a database the release cannot be correct on.

    A database that predates the release ledger still carries the OLD
    unconditional ``state_git_bundle_store_no_delete`` guard. Every DELETE would
    be refused, and widening that guard here would be the tool editing its own
    permission; the in-place upgrade belongs to
    ``core/state_attempt_schema.initialize`` (any server start runs it), so the
    tool names it instead.
    """
    for table in REQUIRED:
        if not _has(conn, "table", table):
            raise SystemExit(f"{path}: no {table} table; start the server once so the "
                             "State schema upgrade runs, then retry")
    guard = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                         (NO_DELETE,)).fetchone()
    if guard is None or RELEASE_TABLE not in (guard[0] or ""):
        raise SystemExit(f"{path}: {NO_DELETE} is not the narrowed guard (no {RELEASE_TABLE} "
                         "predicate); start the server once so core/state_attempt_schema "
                         "upgrades it in place, then retry")
    if not _has(conn, "view", CUSTODY_VIEW):
        raise SystemExit(f"{path}: no {CUSTODY_VIEW} view; start the server once so the "
                         "State schema upgrade runs, then retry")


def _change_marker(args):
    """Set or clear the durable migration marker in one write transaction."""
    from core import state_git_custody as custody
    conn = _connect(args.db, readonly=False)
    try:
        if not _has(conn, "table", custody.MIGRATION_MARKER_TABLE):
            raise SystemExit(
                f"{args.db}: no {custody.MIGRATION_MARKER_TABLE} table; start the server "
                "once so the State schema upgrade creates it, then retry")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if args.set_migration_marker:
                action = "set"
                result = custody.set_migration_marker(conn, actor=args.actor,
                                                      reason=args.reason)
            else:
                action = "clear"
                result = custody.clear_migration_marker(conn, actor=args.actor)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    except StateConflict:
        # Let main turn validation refusals into a clean nonzero CLI exit.
        raise
    finally:
        conn.close()
    summary = {"database": str(args.db), "action": action,
               "changed": result["changed"], "marker": result["marker"]}
    print(json.dumps(summary, indent=2))
    return 0


def _counted_batches_leave_the_store(conn):
    """Let the projection's next batch see the store the apply loop would see.

    An apply pass is not one batch: it loops until the rule's set is exhausted,
    and batch ``k+1`` reads a store that batch ``k``'s DELETE already changed. A
    projection may not write, so the digests it has counted so far are hidden
    from the next plan by a TEMP view of the same name - SQLite resolves an
    unqualified table name to TEMP before main, so ``release_plan`` (the one
    deciding statement, unmodified) judges the remaining store and the loop
    below is the apply loop too. Nothing is deleted and the file is untouched.
    """
    conn.execute("CREATE TEMP TABLE release_projection_taken(bundle_sha256 TEXT PRIMARY KEY)")
    conn.execute(f"CREATE TEMP VIEW {BUNDLE_STORE} AS SELECT * FROM main.{BUNDLE_STORE} "
                 "WHERE bundle_sha256 NOT IN "
                 "(SELECT bundle_sha256 FROM temp.release_projection_taken)")


def _pinned_rows(pinned):
    """The pinned keyframes as the summary reports them (one shape, both modes)."""
    return [{"bundle_sha256": row["bundle_sha256"],
             "commit_sha": row["commit_sha"],
             "payload_bytes": int(row["payload_bytes"]),
             "raw_size": int(row["raw_size"])} for row in pinned]


def release(path, *, actor=None, apply=False, window_days=0, retention_days=RETENTION_DAYS,
            batch_size=32, limit=None, max_payload_bytes=MAX_BUNDLE_BYTES, pause_seconds=0,
            log=print):
    """Project (``apply=False``) or perform the release, one batch per transaction.

    ONE batch loop serves both modes, so the projection describes the pass it
    would actually take instead of the first batch the payload cap allows:
    ``summary["batches"]`` is how many batches that pass is, and
    ``summary["rows"]`` / ``payload_bytes`` / ``raw_size`` are its cumulative
    totals - the same numbers ``--apply`` then reports. ``eligible_rows`` /
    ``eligible_payload_bytes`` are NOT those totals: they stay the rule's
    whole-store reach, read before any row is taken.

    ``retention_days`` is the window that bounds an acceptance receipt (``0`` is
    no age bound); the summary carries both it and the ``rule`` label the pass
    ran under, so an operator quoting the projection is quoting the decision.

    ``pause_seconds`` sleeps between batches, holding no lock, so a live
    database's other writers get the write lock in the gap: it is what bounds a
    waiting writer's worst case at one batch. ``0`` (the default) keeps the
    attended, quiet-database pass back-to-back.

    While the durable migration marker is active, both modes select, write and
    delete nothing and report ``paused_by_migration: true`` with the marker.
    """
    if apply and not actor:
        raise SystemExit("--apply needs --actor NAME: every release row names who decided it")
    rule = recorded_rule(retention_days)
    conn = _connect(path, readonly=not apply)
    try:
        _require_schema(conn, path)
        summary = {"database": str(path), "dry_run": not apply, "rule": rule,
                   "actor": actor, "window_days": window_days,
                   "retention_days": retention_days,
                   "released_rows": 0, "released_payload_bytes": 0, "released_raw_size": 0,
                   "batches": 0, "rows": 0, "payload_bytes": 0, "raw_size": 0,
                   "digests": [], "pinned": [],
                   "paused_by_migration": False, "migration_marker": None,
                   "store_rows_before": None, "store_payload_before": None,
                   "store_rows_after": None, "store_payload_after": None}
        if not apply:
            # What the RULE allows over the whole store, which is what
            # eligible_rows/eligible_payload_bytes have always meant. limit=0
            # selects nothing, so this is the reach read before any batch.
            reach = release_plan(conn, window_days=window_days, retention_days=retention_days,
                                 limit=0, max_payload_bytes=max_payload_bytes)
            summary.update(eligible_rows=reach["eligible_rows"],
                           eligible_payload_bytes=reach["eligible_payload_bytes"],
                           deltas=0, keyframes=0, pinned=_pinned_rows(reach["pinned"]),
                           paused_by_migration=bool(reach.get("paused_by_migration")),
                           migration_marker=reach.get("migration_marker"))
            if summary["paused_by_migration"]:
                marker = summary["migration_marker"] or {}
                log(f"... release is paused by the migration marker set by "
                    f"{marker.get('set_by')}; nothing selected or deleted", file=sys.stderr)
                return summary
            _counted_batches_leave_the_store(conn)
        elif limit == 0:
            # No batch loop runs for limit=0, so read the marker honestly here.
            probe = release_plan(conn, window_days=window_days,
                                 retention_days=retention_days, limit=0,
                                 max_payload_bytes=max_payload_bytes)
            summary["paused_by_migration"] = bool(probe.get("paused_by_migration"))
            summary["migration_marker"] = probe.get("migration_marker")
        wal = apply and conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        remaining = limit
        last = None
        while remaining is None or remaining > 0:
            if summary["batches"] and pause_seconds > 0:
                # No transaction is open here, so this gap is where a waiting
                # writer takes the lock; it bounds that writer at one batch.
                time.sleep(pause_seconds)
            size = batch_size if remaining is None else min(batch_size, remaining)
            if apply:
                result = release_bundles(conn, actor=actor, admin=True, window_days=window_days,
                                         retention_days=retention_days, limit=size,
                                         max_payload_bytes=max_payload_bytes)
                taken, payload, raw = (result["released_rows"], result["released_payload_bytes"],
                                       result["released_raw_size"])
            else:
                # The same decision release_bundles makes, without its writes.
                result = release_plan(conn, window_days=window_days, retention_days=retention_days,
                                      limit=size, max_payload_bytes=max_payload_bytes)
                taken, payload, raw = result["rows"], result["payload_bytes"], result["raw_size"]
            summary["paused_by_migration"] = bool(result.get("paused_by_migration"))
            summary["migration_marker"] = result.get("migration_marker")
            summary["pinned"] = _pinned_rows(result["pinned"])
            if not taken:
                break
            last = result
            if apply:
                summary["store_rows_before"] = result["rows_before"]
                summary["store_payload_before"] = result["payload_before"]
                summary["store_rows_after"] = result["rows_after"]
                summary["store_payload_after"] = result["payload_after"]
                summary["released_at"] = result["released_at"]
                summary["released_rows"] += taken
                summary["released_payload_bytes"] += payload
                summary["released_raw_size"] += raw
            else:
                summary["deltas"] += result["deltas"]
                summary["keyframes"] += result["keyframes"]
                conn.executemany("INSERT INTO temp.release_projection_taken(bundle_sha256) "
                                 "VALUES(?)", [(digest,) for digest in result["digests"]])
            summary["batches"] += 1
            summary["rows"] += taken
            summary["payload_bytes"] += payload
            summary["raw_size"] += raw
            summary["digests"].extend(result["digests"])
            if remaining is not None:
                remaining -= taken
            if apply:
                log(f"... batch {summary['batches']}: released {summary['released_rows']} "
                    f"({summary['released_payload_bytes']} bytes)", file=sys.stderr)
            else:
                log(f"... batch {summary['batches']}: would release {summary['rows']} "
                    f"({summary['payload_bytes']} bytes)", file=sys.stderr)
            if wal:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if apply and summary["paused_by_migration"]:
            marker = summary["migration_marker"] or {}
            log(f"... release is paused by the migration marker set by "
                f"{marker.get('set_by')}; nothing released", file=sys.stderr)
        if not apply:
            # The PASS, not batch one: an operator announcing this number must be
            # announcing what --apply will take.
            log(f"... projection: {summary['batches']} batch(es) cover {summary['rows']} rows / "
                f"{summary['payload_bytes']} payload bytes / {summary['raw_size']} raw bytes",
                file=sys.stderr)
            return summary
        summary["rows"] = summary["released_rows"]
        summary["payload_bytes"] = summary["released_payload_bytes"]
        summary["raw_size"] = summary["released_raw_size"]
        if last is None:
            # Nothing was releasable: say what the store holds instead of
            # repeating the rule's zero, so an operator can tell "nothing to do"
            # from "the rule matched nothing I expected".
            summary["store_rows_before"], summary["store_payload_before"] = store_totals(conn)
        return summary
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("db", help="path of the State SQLite database")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="write nothing; report the projection (the default)")
    mode.add_argument("--apply", action="store_true", help="release the selected bundles")
    mode.add_argument("--set-migration-marker", action="store_true",
                      help="set the durable migration marker (needs --actor and --reason)")
    mode.add_argument("--clear-migration-marker", action="store_true",
                      help="clear the durable migration marker (needs --actor)")
    parser.add_argument("--actor", help="who decided the release or marker change "
                                        "(required with --apply, --set-migration-marker "
                                        "and --clear-migration-marker)")
    parser.add_argument("--reason", help="why the migration marker is being set "
                                         "(required with --set-migration-marker)")
    parser.add_argument("--window-days", type=int, default=0,
                        help="only release candidates older than N days (0: no window)")
    parser.add_argument("--retention-days", type=int, default=RETENTION_DAYS,
                        help="how long an acceptance receipt still pins its bundle's bytes "
                             "(0: no age bound, the unbounded selection; "
                             f"default {RETENTION_DAYS})")
    parser.add_argument("--batch-size", type=int, default=32,
                        help="rows per write transaction (default 32)")
    parser.add_argument("--limit", type=int, help="release at most N rows this run")
    parser.add_argument("--max-payload-mib", type=int, default=MAX_BUNDLE_BYTES >> 20,
                        help="bound one transaction by stored bytes (default 256)")
    parser.add_argument("--pause-seconds", type=float, default=0.0,
                        help="sleep this long between batches, holding no lock, so a live "
                             "database's other writers get the write lock in the gap "
                             "(default 0: back-to-back, for a quiet database)")
    args = parser.parse_args(argv)
    if args.batch_size < 1 or args.max_payload_mib < 1 or args.window_days < 0 \
            or args.retention_days < 0 or args.pause_seconds < 0 \
            or (args.limit is not None and args.limit < 0):
        parser.error("--batch-size/--max-payload-mib must be >= 1, "
                     "--window-days/--retention-days/--limit/--pause-seconds >= 0")
    if args.apply and not args.actor:
        parser.error("--apply needs --actor NAME")
    if args.set_migration_marker or args.clear_migration_marker:
        if args.set_migration_marker:
            if not args.actor or not args.actor.strip():
                parser.error("--set-migration-marker needs --actor NAME")
            if not args.reason or not args.reason.strip():
                parser.error("--set-migration-marker needs --reason TEXT")
        elif not args.actor or not args.actor.strip():
            parser.error("--clear-migration-marker needs --actor NAME")
        try:
            return _change_marker(args)
        except StateConflict as exc:
            raise SystemExit(f"{args.db}: {exc}") from None
    summary = release(args.db, actor=args.actor, apply=args.apply, window_days=args.window_days,
                      retention_days=args.retention_days, batch_size=args.batch_size,
                      limit=args.limit, max_payload_bytes=args.max_payload_mib << 20,
                      pause_seconds=args.pause_seconds)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
