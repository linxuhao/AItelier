#!/usr/bin/env python3
"""Owner-run migration for the default-off per-project platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 6 (M0/M2/M4),
8.7 and 10. Three modes, selected by explicit flags; NO FLAG IS A READ-ONLY
INVENTORY/DRY-RUN that writes nothing to the State database or the custody
filesystem and never creates the custody root or a project repository::

    python tools/migrate_platform_custody.py DB
    python tools/migrate_platform_custody.py DB --dry-run [--sample N]
                                                   [--rehearsal-sample N]
    python tools/migrate_platform_custody.py DB --apply [--catch-up]
                                                   [--project PROJECT_ID]
                                                   [--limit N]
                                                   [--free-floor-mib N]
    python tools/migrate_platform_custody.py DB --verify

Modes
-----
* Default / ``--dry-run`` (M0 inventory): measures the actual present old
  rows at run time (no hard-coded 1,389/4,143; records ``watermark``), derives
  project ownership ONLY from State tables (attempts, evidence, acceptances,
  history links; ``run_isolation`` is never consulted), lists unowned commits
  separately, reports typed vs legacy ``retained_ref`` shapes, verifies stored
  bundle bytes/digests (all present rows by default; ``--sample N`` verifies
  the first N rows in oldest-to-newest order), checks every verified bundle
  header against the migration exportability rule, fails closed listing every
  bad row (nonzero exit, nothing written), and reports a disk/time projection
  from a sampled export rehearsal (``--rehearsal-sample N``, default 1, 0
  disables; rehearsal imports stored bytes sequentially per project into a
  throwaway empty temporary repository, never the custody root, and reports
  measured incremental unique bytes so cross-version dedup is reflected). JSON
  output goes to stdout.
* ``--apply`` (M2 export / M4 catch-up): requires the feature flag
  ``AITELIER_STATE_GIT_CUSTODY`` to be explicitly enabled (the same
  ``core.state_git_custody.enabled()`` gate every custody write uses; unset,
  empty, ``0``, ``false``, ``off`` or any unrecognized value refuses before any
  write). Per owning project, present owned rows are processed oldest to newest
  by ``state_git_artifacts.created_at`` (tie-break commit SHA). Each target
  verifies stored bytes via ``load_stored_bundle`` (never the legacy CAS path),
  imports into a per-project quarantine repository alternating its own project
  repository read-only, promotes only missing objects, creates
  ``refs/aitelier/custody/<commit>``, then commits the mapping/custody/migration
  rows in a short transaction under the exclusive project repository lock;
  objects/ref are durable before the DB commit and the quarantine directory is
  deleted immediately after each target and on failure. Legacy multi-head
  snapshot bundles (October whole-repository snapshots, no prerequisites,
  candidate commit not necessarily a head) are accepted for MIGRATION ONLY:
  they are unbundled in quarantine; the candidate commit must exist, its tree
  must match the artifact row and its closure must be complete; no refs are
  created for the other heads and only missing candidate-closure objects are
  promoted, so other branches' objects never enter the project repository. New
  custody intake keeps its strict single-head candidate rule. One failed target
  is recorded failed and the pass continues with the remaining targets,
  returning nonzero overall. Old artifact/store rows and both release ledgers
  are never modified. ``--catch-up`` runs a fresh pass over all current present
  rows (including rows created or newly owned after the earlier pass), skipping
  already-verified project+commit targets and exporting missing ones.
  ``--project`` restricts the pass to one State project id; ``--limit N`` bounds
  exports/recoveries performed this run (existing targets re-verified only do
  not count).
* ``--verify`` (M4 read-only verification): re-verifies every present row in
  both stores without writing State or old rows: old artifact store bytes and
  digests (unreleased present rows), ownership coverage, and every present
  ``state_git_custody`` row via the reader materialization
  (``materialize_platform_plan``) into a fresh temporary empty destination
  repository with closure digest comparison. Failures name the commit (and
  project where applicable); exit status is nonzero on any failure.

Disk floor
----------
``--free-floor-mib`` defaults to 5120 (5 GiB) and may not be set below 5120;
the migration checks the custody filesystem free space before each target's
writes against ``floor + 3 * bundle_size`` (quarantine copy + quarantine pack +
project pack peak, the same conservatism as intake admission) and during pack
writes through the intake helper. Crossing the floor stops the pass cleanly
with ``status="stopped_disk_floor"``, a resumable ``pending`` checkpoint whose
``last_error`` starts with ``stopped_disk_floor``, and exit status 2; re-running
after restoring free space resumes.

Switch-day runbook precondition for the migration marker: the private
``state_git_custody_migration_marker`` table is created when ``StateService``
initializes the State schema, NOT by a bare ``StateDatabase()`` connection. On
switch day restart the backend once (or initialize ``StateService`` once) so
the schema upgrade creates the marker table before running
``tools/release_bundle_store.py --set-migration-marker --actor NAME --reason
TEXT``; a bare StateDatabase opener reports the marker table missing.

Exit status: 0 healthy/success; 1 validation failure, export failure, disabled
feature flag, or failed verification; 2 stopped on the disk-free floor.

Safe choices for open points (also documented in
``core/state_git_custody_migration.py``): the external 62-commit priority list
is not fabricated (``priority`` lists validation failures); inline legacy
``bundle_bytes`` rows are reported as legacy and present inline-only rows fail
closed (no stored bundle); a pre-existing protected ref with no committed
custody row is verified and its DB rows committed as crash recovery; legacy
absolute-path CAS references are never opened as custody.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import state_git_custody as custody  # noqa: E402
from core.state_git_custody_migration import (  # noqa: E402
    DEFAULT_FREE_FLOOR_MIB, STATUS_STOPPED_DISK_FLOOR, export, inventory, verify)
from core.state_graph import StateConflict  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit status: 0 ok; 1 failure; 2 stopped on the disk-free floor. "
               "No mode flag is a read-only inventory/dry run. JSON summary on stdout. "
               "Runbook: restart the backend (or initialize StateService) once before "
               "using tools/release_bundle_store.py --set-migration-marker, because the "
               "migration marker table is created by StateService initialization, not "
               "by a bare StateDatabase() connection.")
    parser.add_argument("db", help="path of the State SQLite database")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="read-only inventory/dry run (the default; writes nothing; "
                           "checks bundle header shape against the migration "
                           "exportability rule and reports dedup-aware projection)")
    mode.add_argument("--apply", "--export", dest="apply", action="store_true",
                      help="export present rows into per-project custody repositories "
                           "(requires %s explicitly enabled; legacy multi-head "
                           "snapshot bundles accepted migration-only; one failed "
                           "target does not stop remaining targets)"
                           % custody.FEATURE_ENV)
    mode.add_argument("--verify", action="store_true",
                      help="read-only verification of every present row in both stores")
    parser.add_argument("--catch-up", action="store_true",
                        help="with --apply, run a fresh M4 catch-up pass over all current "
                             "present rows (rows created/changed since the earlier pass and "
                             "newly added owning projects); without --apply it only marks "
                             "the dry-run summary")
    parser.add_argument("--sample", type=int, default=None,
                        help="inventory only: verify stored-byte digests for the first N "
                             "present rows instead of all rows")
    parser.add_argument("--rehearsal-sample", type=int, default=None,
                        help="inventory only: number of verified present rows to import in "
                             "the projection rehearsal (default 1; 0 disables)")
    parser.add_argument("--project", default=None,
                        help="with --apply: restrict export to one State project id")
    parser.add_argument("--limit", type=int, default=None,
                        help="with --apply: export at most N (project, commit) targets this "
                             "run; existing targets only re-verified do not count")
    parser.add_argument("--free-floor-mib", type=int, default=DEFAULT_FREE_FLOOR_MIB,
                        help=f"custody free-space floor in MiB (default {DEFAULT_FREE_FLOOR_MIB}; "
                             "cannot be set below 5120)")
    args = parser.parse_args(argv)

    if args.free_floor_mib < DEFAULT_FREE_FLOOR_MIB:
        parser.error(f"--free-floor-mib cannot be below {DEFAULT_FREE_FLOOR_MIB} MiB (5 GiB)")
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be a positive integer")
    if args.rehearsal_sample is not None and args.rehearsal_sample < 0:
        parser.error("--rehearsal-sample must be >= 0")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be >= 0")
    if args.catch_up and args.verify:
        parser.error("--catch-up cannot be combined with --verify")
    if args.verify and (args.sample is not None or args.rehearsal_sample is not None):
        parser.error("--sample/--rehearsal-sample apply to the read-only inventory")
    if args.apply and (args.sample is not None or args.rehearsal_sample is not None):
        parser.error("--sample/--rehearsal-sample apply to the read-only inventory")
    if not args.apply and (args.project is not None or args.limit is not None):
        parser.error("--project/--limit apply to --apply export")
    floor = args.free_floor_mib * 1024 * 1024
    try:
        if args.verify:
            summary = verify(args.db, free_floor=floor)
        elif args.apply:
            summary = export(
                args.db, apply=True, project=args.project, limit=args.limit,
                free_floor=floor, catch_up=args.catch_up)
        else:
            summary = inventory(
                args.db, sample=args.sample,
                rehearsal_sample=(1 if args.rehearsal_sample is None
                                  else args.rehearsal_sample),
                free_floor=floor)
            if args.catch_up:
                summary["catch_up_requested"] = True
    except StateConflict as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, default=str))
    status = summary.get("status")
    if status == STATUS_STOPPED_DISK_FLOOR:
        return 2
    if status != "ok":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
