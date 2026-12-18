#!/usr/bin/env python3
"""Owner-run per-project maintenance for the default-off platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 5.2 and 8.8
and the owner's 2026-12-17 S6 ruling.

Modes (no action flag is a READ-ONLY inventory/plan that writes nothing to the
State database or custody filesystem, runs no Git command and never creates the
custody root or a project repository)::

    python tools/maintain_platform_custody.py DB
    python tools/maintain_platform_custody.py DB --fsck [--project PROJECT_ID]
    python tools/maintain_platform_custody.py DB --repack [--project PROJECT_ID]
    python tools/maintain_platform_custody.py DB --fsck --apply [--project PROJECT_ID]
    python tools/maintain_platform_custody.py DB --repack --apply [--project PROJECT_ID]
    python tools/maintain_platform_custody.py DB --fsck --repack --apply

Actions
-------
* ``--fsck``: per project, under the project repository lock, runs
  ``git fsck --strict --no-reflogs`` and records ``state_git_fsck_runs``
  (``checked_at``, ``ok``, ``errors``, ``object_count``, ``object_bytes``).
  A corrupt repository records ``ok=0`` with ``errors>=1`` and logs an ERROR
  naming the project.
* ``--repack``: first-launch pack consolidation.  Per project, under the
  exclusive repository lock, runs ONLY ``git repack -a -d`` -- no ref deletion,
  no ``git prune`` and no new-store 30-day release/ref-deletion/GC path (deferred
  by the S6 ruling).  Records before/after pack/object counts and bytes,
  ``reclaimed_bytes`` and ``result`` in ``state_git_gc_runs``; all refs and
  present custody closures are verified to survive.

Without ``--apply`` the selected action flags only print the read-only plan.
``--apply`` requires ``AITELIER_STATE_GIT_CUSTODY`` to be explicitly enabled
(the feature stays default-off); with the flag unset or disabled the tool
refuses before opening a write connection or running Git.

Exit status: 0 ok / read-only plan; 1 mutation failure, fsck failure detected
during ``--apply``, disabled flag, or invalid State database.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import state_git_custody as custody  # noqa: E402
from core import state_git_custody_maintenance as maintenance  # noqa: E402
from core.state_database import StateDatabase  # noqa: E402
from core.state_graph import StateConflict, StateGraphStore  # noqa: E402


def _store(db_path):
    path = Path(db_path)
    if not path.is_file():
        raise StateConflict(f"State database {db_path} does not exist")
    return StateGraphStore(
        StateDatabase(str(path.resolve())), project_read_trusted=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="No action flag is a read-only inventory/plan (no writes, no Git). "
               "Explicit actions --fsck/--repack only write when combined with "
               "--apply, which requires %s explicitly enabled. Exit status: 0 ok or "
               "read-only plan; 1 failure or disabled flag. JSON summary on stdout."
               % custody.FEATURE_ENV)
    parser.add_argument("db", help="path of the State SQLite database")
    parser.add_argument("--fsck", action="store_true",
                        help="run git fsck --strict --no-reflogs per project and "
                             "record state_git_fsck_runs")
    parser.add_argument("--repack", "--consolidate-packs", "--pack-consolidation",
                        dest="repack", action="store_true",
                        help="first-launch pack consolidation per project: ONLY "
                             "git repack -a -d (no ref deletion, no prune, no "
                             "release) and record state_git_gc_runs "
                             "(aliases: --consolidate-packs, --pack-consolidation)")
    parser.add_argument("--apply", action="store_true",
                        help="actually execute the selected --fsck/--repack "
                             "actions and write run accounting; without --apply "
                             "they are read-only plans")
    parser.add_argument("--project", default=None,
                        help="restrict the inventory or action(s) to one State "
                             "project id")
    args = parser.parse_args(argv)

    selected = []
    if args.fsck:
        selected.append("fsck")
    if args.repack:
        selected.append("repack")

    if not selected:
        if args.apply:
            parser.error("--apply requires --fsck and/or --repack")
        try:
            summary = maintenance.inventory(args.db, project_id=args.project)
        except StateConflict as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2, default=str))
        return 0

    if not args.apply:
        try:
            summary = maintenance.inventory(args.db, project_id=args.project)
        except StateConflict as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
            print(f"error: {exc}", file=sys.stderr)
            return 1
        summary["mode"] = "plan"
        summary["planned_actions"] = selected
        summary["writes_performed"] = 0
        print(json.dumps(summary, indent=2, default=str))
        return 0

    if not custody.enabled():
        message = (f"platform Git custody is disabled ({custody.FEATURE_ENV} unset "
                   "or disabled); maintenance --apply refused")
        print(json.dumps({"status": "error", "error": message}, indent=2))
        print(f"error: {message}", file=sys.stderr)
        return 1

    try:
        store = _store(args.db)
        summary = {
            "status": "ok",
            "mode": "apply",
            "actions": selected,
            "writes_performed": 0,
        }
        failed = False
        if args.fsck:
            results = maintenance.run_fsck(store, project_id=args.project)
            summary["fsck"] = results
            summary["writes_performed"] += len(results)
            if any(not item["ok"] for item in results):
                failed = True
        if args.repack:
            results = maintenance.run_repack(store, project_id=args.project)
            summary["repack"] = results
            summary["writes_performed"] += len(results)
            if any(item["result"] != maintenance.GC_RESULT_OK for item in results):
                failed = True
        if failed:
            summary["status"] = "failed"
    except StateConflict as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
