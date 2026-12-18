#!/usr/bin/env python3
"""Owner-run backup/restore tool for the default-off platform Git custody store.

Design authority: design/state_platform_git_custody.md sections 7, 8.9 and 10.

Modes (exactly one mode flag is required):

    python tools/backup_platform_custody.py DB --backup-dir DIR
        [--custody-root ROOT] [--actor NAME] [--reason TEXT]
        Acquire the durable maintenance/backup gate (pausing release and GC;
        intake and materialization keep running), take a WAL-safe State DB
        snapshot with sqlite3.Connection.backup, then snapshot every
        per-project platform repository with ``git bundle create --all`` into
        DIR/repos, release the gate, and write DIR/manifest.json recording the
        DB snapshot time, per-repository snapshot times, refs and SHA-256
        digests.

    python tools/backup_platform_custody.py --restore DIR --restore-db PATH
        --restore-custody-root PATH [--overwrite]
        Verify the backup set digests, copy the static DB snapshot to PATH,
        clear the backup's own active maintenance gate row inside that snapshot,
        restore every project repository from its bundle into PATH, and verify
        the restored pair (every present custody row's repo/ref/commit/tree/
        closure/closure digest).  Exit 1 if any present commit is refused.

    python tools/backup_platform_custody.py --verify-restore DIR --restore-db
        PATH --restore-custody-root PATH
        Read-only verification of an already restored DB + custody root against
        the backup manifest.

    python tools/backup_platform_custody.py DB --gate-status
    python tools/backup_platform_custody.py DB --clear-gate --actor NAME

RUNBOOK NOTE: replacing the State SQLite database file IN PLACE requires a
backend restart.  core.state_schema_setup caches schema setup per file identity
(realpath, st_dev, st_ino), so overwriting or sqlite3 .restore-ing the live
path is not re-initialized until the backend restarts.  Restore into a fresh
path and point the backend at it, or replace the file and restart the backend.
The maintenance/backup gate table is created by State schema initialization
(StateService); on an old database start the server once before taking a backup
so the durable gate exists.

Exit status: 0 ok/no refusals; 1 validation failure, refusal, or missing table.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import state_git_custody_backup as backup  # noqa: E402
from core.state_graph import StateConflict  # noqa: E402


def _connect(path, *, readonly=False):
    target = Path(str(path))
    if not target.exists():
        raise StateConflict(f"State database does not exist: {target}")
    if readonly:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=60,
                               isolation_level=None)
    else:
        conn = sqlite3.connect(str(target), timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def _clear_gate(args) -> int:
    if not args.actor:
        raise StateConflict("--clear-gate requires --actor NAME")
    conn = _connect(args.database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = backup.clear_maintenance_gate(conn, actor=args.actor)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    print(json.dumps({"database": str(args.database), "action": "clear", **result},
                     indent=2, sort_keys=True))
    return 0


def _gate_status(args) -> int:
    conn = _connect(args.database, readonly=True)
    try:
        pause = backup.release_gc_pause(conn)
    finally:
        conn.close()
    print(json.dumps({"database": str(args.database), **pause}, indent=2, sort_keys=True))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Platform Git custody backup pair, restore verification and pause gate.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=backup.RESTORE_RESTART_NOTE)
    parser.add_argument("database", nargs="?",
                        help="path of the State SQLite database (backup/gate modes)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--backup-dir", metavar="DIR",
                      help="create the DB + repository backup pair in DIR")
    mode.add_argument("--restore", metavar="DIR",
                      help="restore and verify the backup pair in DIR")
    mode.add_argument("--verify-restore", metavar="DIR",
                      help="verify an already restored pair against DIR's manifest")
    mode.add_argument("--gate-status", action="store_true",
                      help="report whether release/GC is paused and by which gate")
    mode.add_argument("--clear-gate", action="store_true",
                      help="clear an active maintenance/backup gate (crash recovery)")
    parser.add_argument("--custody-root", metavar="ROOT",
                        help="custody root to snapshot (default: AItelier home custody root)")
    parser.add_argument("--actor", help="actor recorded in the maintenance gate")
    parser.add_argument("--reason", default=backup.DEFAULT_REASON,
                        help="reason recorded in the maintenance gate")
    parser.add_argument("--restore-db", metavar="PATH",
                        help="destination State DB path for --restore, or restored DB for "
                             "--verify-restore")
    parser.add_argument("--restore-custody-root", metavar="PATH",
                        help="destination custody root for --restore, or restored root for "
                             "--verify-restore")
    parser.add_argument("--overwrite", action="store_true",
                        help="allow --restore to replace an existing destination DB file")
    args = parser.parse_args(argv)

    try:
        if args.backup_dir:
            if not args.database:
                raise StateConflict("--backup-dir requires the State database path")
            result = backup.create_backup_pair(
                args.database, args.backup_dir, custody_root=args.custody_root,
                actor=args.actor or backup.DEFAULT_ACTOR, reason=args.reason)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.restore or args.verify_restore:
            if not args.restore_db or not args.restore_custody_root:
                raise StateConflict(
                    "restore/verify modes require --restore-db and --restore-custody-root")
            if args.restore:
                report = backup.restore_backup_pair(
                    args.restore, args.restore_db, args.restore_custody_root,
                    overwrite=args.overwrite)
            else:
                report = backup.verify_restored_pair(
                    args.verify_restore, args.restore_db, args.restore_custody_root)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0 if report.get("ok") else 1
        if args.clear_gate:
            if not args.database:
                raise StateConflict("--clear-gate requires the State database path")
            return _clear_gate(args)
        if args.gate_status:
            if not args.database:
                raise StateConflict("--gate-status requires the State database path")
            return _gate_status(args)
        raise StateConflict("no mode selected")
    except StateConflict as exc:
        print(f"backup_platform_custody: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
