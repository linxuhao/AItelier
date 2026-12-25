#!/usr/bin/env python3
"""Migration step M5: a compact State database without the old Git bundle store.

Design authority: design/state_platform_git_custody.md section 6 (M5). The old
``state_git_bundle_store`` rows are not deleted in place: SQLite has to read
every overflow page of a payload to free it, and the file would only shrink by
a second full copy. This tool reads DB and writes a NEW file that holds
everything except the retired payload rows. DB is opened read-only and is never
changed, so until the files are swapped the way back is to do nothing::

    python tools/retire_old_bundle_store.py DB                       # projection, writes nothing
    python tools/retire_old_bundle_store.py DB --build NEW --actor NAME --reason TEXT
    python tools/retire_old_bundle_store.py DB --compare NEW         # read-only, both files

What is retired: a stored bundle whose one artifact row has a present
``state_git_custody`` row with the same tree in EVERY State project that owns
the commit (the ownership rule of ``tools/migrate_platform_custody.py``). Every
other row stays, and so does the raw keyframe a staying delta needs. Rows are
judged from State metadata only: run ``tools/migrate_platform_custody.py DB
--verify`` first, it is what proves the platform repositories hold the objects.

What NEW holds: every table, index, trigger and view of DB with its exact stored
SQL (the store's own guards included), every row under its original rowid,
``sqlite_sequence``, and one append-only ``state_git_bundle_retirements`` row per
retired digest. The release ledger and the migration marker are not touched.
Before NEW is committed each table is compared with DB by row count and content
hash; afterwards ``integrity_check`` and ``foreign_key_check`` run on NEW. On any
difference NEW is removed and the exit status is 1.

For the real switch every process that opens DB is stopped first. The summary's
``source_changed`` is true when another connection committed to DB during the
build: such a NEW is a rehearsal, never a replacement, and the exit status is 3.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.state_attempt_schema import EXTRA_SCHEMA, _statements  # noqa: E402
from core.state_git_artifacts import BUNDLE_STORE, RETIREMENT_COLUMNS, RETIREMENT_TABLE  # noqa: E402
from core.state_git_custody_migration import _collect  # noqa: E402
from core.state_graph import StateConflict, now  # noqa: E402


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _uri(path, mode):
    return Path(os.path.abspath(path)).as_uri() + "?mode=" + mode


def plan(conn) -> dict:
    """Which store rows leave and which stay, from State metadata only."""
    collected = _collect(conn)
    by_digest = {}
    for item in collected["items"]:
        by_digest.setdefault(item["bundle_sha256"], []).append(item)
    retire, keep = {}, {}
    for digest, info in collected["store_map"].items():
        items = by_digest.get(digest, [])
        item = items[0] if len(items) == 1 else None
        if item is None:
            keep[digest] = f"{len(items)} artifact rows name this bundle"
        elif item["status"] != "already_migrated" or item["release"] is not None:
            keep[digest] = f"artifact status is {item['status']}"
        elif not item["owning_projects"]:
            keep[digest] = "no State project owns the commit"
        elif any(t["status"] != "already_migrated" for t in item["target_statuses"]):
            keep[digest] = "an owning project has no present custody row"
        else:
            retire[digest] = {
                "bundle_sha256": digest, "commit_sha": item["commit_sha"],
                "custody_projects": ",".join(item["present_custody_projects"]),
                **{k: info[k] for k in ("codec", "base_sha256", "raw_size", "payload_bytes")}}
    for digest in list(keep):
        base = collected["store_map"][digest]["base_sha256"]
        if base in retire:
            del retire[base]
            keep[base] = "keyframe of a row that stays"
    return {"retire": retire, "keep": keep}


def _objects(conn, schema):
    return conn.execute(f"SELECT type,name,tbl_name,sql FROM {schema}.sqlite_schema ORDER BY rowid").fetchall()


def _columns(conn, schema, table):
    """``(select list, order)`` reaching every stored value, the rowid included."""
    info = conn.execute(f"PRAGMA {schema}.table_xinfo({_q(table)})").fetchall()
    names = [r[1] for r in info if r[6] == 0]
    without_rowid = conn.execute(
        "SELECT wr FROM pragma_table_list(?) WHERE schema=?", (table, schema)).fetchone()[0]
    keys = [r for r in sorted(info, key=lambda r: r[5]) if r[5]]
    columns = [_q(n) for n in names]
    if without_rowid:
        return columns, ",".join(_q(r[1]) for r in keys)
    if "rowid" in {n.lower() for n in names}:
        raise StateConflict(f"table {table} has a column named rowid; refusing")
    if not (len(keys) == 1 and keys[0][2].upper() == "INTEGER"):
        columns.insert(0, "rowid")  # otherwise the key IS the rowid
    return columns, "rowid"


def _content(conn, schema, table, where=""):
    """``(rows, sha256)`` over every row, storage classes kept apart."""
    columns, order = _columns(conn, schema, table)
    digest, rows = hashlib.sha256(), 0
    # Text as tagged bytes: distinct from a blob, and never a decoding error.
    conn.text_factory = lambda raw: ("text", raw)
    try:
        for row in conn.execute(f"SELECT {','.join(columns)} FROM {schema}.{_q(table)} {where} ORDER BY {order}"):
            digest.update(repr(row).encode())
            rows += 1
    finally:
        conn.text_factory = str
    return rows, digest.hexdigest()


def _tables(objects):
    return [name for kind, name, _tbl, _sql in objects if kind == "table"]


def compare(conn) -> tuple[dict, list]:
    """Compare ``old`` with ``main`` (NEW): ``(per-table counts and hashes, differences)``."""
    old, new = set(_objects(conn, "old")), set(_objects(conn, "main"))
    differences = [f"schema object differs or is missing: {o[0]} {o[1]}" for o in sorted(old - new, key=str)]
    differences += [f"unexpected schema object: {o[0]} {o[1]}"
                    for o in sorted(new - old, key=str) if o[2] != RETIREMENT_TABLE]
    report = {}
    if differences:
        return report, differences
    retired = f"WHERE bundle_sha256 NOT IN (SELECT bundle_sha256 FROM main.{RETIREMENT_TABLE})"
    for table in sorted(set(_tables(old)) - {RETIREMENT_TABLE}):
        a = _content(conn, "old", table, retired if table == BUNDLE_STORE else "")
        b = _content(conn, "main", table)
        report[table] = {"rows": b[0], "sha256": b[1]}
        if a != b:
            differences.append(f"table {table}: DB has {a[0]} rows {a[1]}, NEW has {b[0]} rows {b[1]}")
    # The ledger names exactly the rows that left, with their own metadata.
    shape = "bundle_sha256,codec,base_sha256,raw_size"
    gone = conn.execute(
        f"SELECT count(*) FROM (SELECT {shape},length(payload) FROM old.{BUNDLE_STORE} "
        f"WHERE bundle_sha256 NOT IN (SELECT bundle_sha256 FROM main.{BUNDLE_STORE}) "
        f"INTERSECT SELECT {shape},payload_bytes FROM main.{RETIREMENT_TABLE})").fetchone()[0]
    total = conn.execute(f"SELECT count(*) FROM old.{BUNDLE_STORE}").fetchone()[0]
    kept = report[BUNDLE_STORE]["rows"]
    report[RETIREMENT_TABLE] = {"rows": gone}
    if gone + kept != total:
        differences.append(f"store accounting does not close: {total} rows, {kept} kept, {gone} retired")
    for pragma in ("page_size", "encoding", "auto_vacuum", "user_version", "application_id"):
        a, b = (conn.execute(f"PRAGMA {s}.{pragma}").fetchone()[0] for s in ("old", "main"))
        if a != b:
            differences.append(f"PRAGMA {pragma}: DB {a}, NEW {b}")
    return report, differences


def _copy(conn, objects, decided, actor, reason):
    """Everything except the retired rows, in the caller's transaction."""
    if any(name.startswith("sqlite_stat") for name in _tables(objects)):
        raise StateConflict("DB carries ANALYZE statistics, which this copy does not handle")
    if any((sql or "").upper().startswith("CREATE VIRTUAL") for *_x, sql in objects):
        raise StateConflict("DB has a virtual table, which this copy does not handle")
    plain = [t for t in _tables(objects) if not t.startswith("sqlite_")]
    for kind, _name, _tbl, sql in objects:
        if kind == "table" and _name in plain:
            conn.execute(sql)
    ledger = [s for s in _statements(EXTRA_SCHEMA) if f"EXISTS {RETIREMENT_TABLE}" in s]
    if RETIREMENT_TABLE not in plain:
        conn.execute(next(s for s in ledger if "CREATE TABLE" in s))
    conn.execute("CREATE TEMP TABLE retiring(bundle_sha256 TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO temp.retiring VALUES(?)", [(d,) for d in decided["retire"]])
    for table in plain:
        columns, order = _columns(conn, "old", table)
        where = "WHERE bundle_sha256 NOT IN (SELECT bundle_sha256 FROM temp.retiring)" \
            if table == BUNDLE_STORE else ""
        names = ",".join(columns)
        conn.execute(f"INSERT INTO main.{_q(table)}({names}) "
                     f"SELECT {names} FROM old.{_q(table)} {where} ORDER BY {order}")
    if "sqlite_sequence" in _tables(objects):
        conn.execute("DELETE FROM main.sqlite_sequence")
        conn.execute("INSERT INTO main.sqlite_sequence(rowid,name,seq) "
                     "SELECT rowid,name,seq FROM old.sqlite_sequence ORDER BY rowid")
    retired_at = now()
    conn.executemany(
        f"INSERT INTO main.{RETIREMENT_TABLE}({','.join(RETIREMENT_COLUMNS)}) "
        f"VALUES({','.join('?' * len(RETIREMENT_COLUMNS))})",
        [tuple({**row, "retired_at": retired_at, "actor": actor, "reason": reason}[c]
               for c in RETIREMENT_COLUMNS) for row in decided["retire"].values()])
    for wanted in ("index", "trigger", "view"):
        for kind, _name, _tbl, sql in objects:
            if kind == wanted and sql:
                conn.execute(sql)
    if RETIREMENT_TABLE not in plain:
        for statement in ledger:
            if "CREATE TRIGGER" in statement:
                conn.execute(statement)


def _open_pair(db, new, mode):
    conn = sqlite3.connect(_uri(new, mode), uri=True, timeout=30, isolation_level=None)
    conn.execute("ATTACH DATABASE ? AS old", (_uri(db, "ro"),))
    return conn


def _projection(db):
    conn = sqlite3.connect(_uri(db, "ro"), uri=True, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        decided = plan(conn)
        size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
        return decided, size
    finally:
        conn.close()


def _summary(db, decided, size):
    leaving = sum(r["payload_bytes"] for r in decided["retire"].values())
    return {"database": str(db), "database_bytes": size, "retire_rows": len(decided["retire"]),
            "retire_payload_bytes": leaving, "rest_bytes": size - leaving,
            "keep_rows": len(decided["keep"]), "keep": decided["keep"]}


def build(db, new, *, actor, reason) -> dict:
    if not (actor or "").strip() or not (reason or "").strip():
        raise StateConflict("a retirement must name its actor and its reason")
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.lexists(str(new) + suffix):
            raise StateConflict(f"{new}{suffix} already exists")
    decided, size = _projection(db)
    summary = {"mode": "build", "new": str(new), **_summary(db, decided, size)}
    free = shutil.disk_usage(Path(os.path.abspath(new)).parent).free
    # The rest of the file plus as much again: a copy never needs more than the
    # pages it copies, and the disk must not end full.
    if free < 2 * summary["rest_bytes"]:
        raise StateConflict(f"{free} bytes free, {2 * summary['rest_bytes']} wanted")
    seconds = summary["seconds"] = {}
    os.close(os.open(new, os.O_CREAT | os.O_EXCL | os.O_WRONLY, os.stat(db).st_mode & 0o777))
    conn = None
    try:
        conn = _open_pair(db, new, "rw")
        for pragma in ("page_size", "encoding", "auto_vacuum"):
            value = conn.execute(f"PRAGMA old.{pragma}").fetchone()[0]
            conn.execute(f"PRAGMA main.{pragma}='{value}'")
        conn.execute("PRAGMA main.journal_mode=OFF")
        conn.execute("PRAGMA main.synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA ignore_check_constraints=ON")
        started = time.monotonic()
        conn.execute("BEGIN")
        objects = _objects(conn, "old")
        # Read inside the transaction, so it belongs to the snapshot copied.
        version = conn.execute("PRAGMA old.data_version").fetchone()[0]
        _copy(conn, objects, decided, actor, reason)
        for pragma in ("user_version", "application_id"):
            conn.execute(f"PRAGMA main.{pragma}={conn.execute(f'PRAGMA old.{pragma}').fetchone()[0]}")
        seconds["copy"] = round(time.monotonic() - started, 2)
        started = time.monotonic()
        summary["tables"], differences = compare(conn)
        seconds["compare"] = round(time.monotonic() - started, 2)
        conn.execute("COMMIT")
        summary["source_changed"] = conn.execute("PRAGMA old.data_version").fetchone()[0] != version
        started = time.monotonic()
        integrity = [r[0] for r in conn.execute("PRAGMA main.integrity_check")]
        if integrity != ["ok"]:
            differences.append(f"integrity_check: {integrity[:5]}")
        broken = conn.execute("PRAGMA main.foreign_key_check").fetchall()
        if broken:
            differences.append(f"foreign_key_check: {len(broken)} violations, first {tuple(broken[0])}")
        seconds["checks"] = round(time.monotonic() - started, 2)
        if differences:
            raise StateConflict("NEW differs from DB: " + "; ".join(differences[:10]))
        mode = conn.execute("PRAGMA old.journal_mode").fetchone()[0]
        conn.execute("DETACH DATABASE old")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.close()
        conn = None
        for path in (new, Path(os.path.abspath(new)).parent):
            fd = os.open(path, os.O_RDONLY)
            os.fsync(fd)
            os.close(fd)
    except BaseException:
        if conn is not None:
            conn.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(new) + suffix).unlink(missing_ok=True)
        raise
    summary["new_bytes"] = os.stat(new).st_size
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("db", help="path of the State SQLite database (opened read-only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build", metavar="NEW", help="write the database without the retired rows to NEW")
    mode.add_argument("--compare", metavar="NEW", help="compare DB with an existing NEW, writing nothing")
    parser.add_argument("--actor", help="with --build: who retires the rows (recorded per row)")
    parser.add_argument("--reason", help="with --build: why (recorded per row)")
    args = parser.parse_args(argv)
    if bool(args.build) != bool(args.actor and args.reason):
        parser.error("--build needs --actor and --reason, and only --build takes them")
    try:
        if args.build:
            summary = build(args.db, args.build, actor=args.actor, reason=args.reason)
            status = 3 if summary["source_changed"] else 0
        elif args.compare:
            conn = _open_pair(args.db, args.compare, "ro")
            try:
                conn.execute("BEGIN")
                tables, differences = compare(conn)
            finally:
                conn.close()
            summary = {"mode": "compare", "tables": tables, "differences": differences}
            status = 1 if differences else 0
        else:
            summary = {"mode": "projection", **_summary(args.db, *_projection(args.db))}
            status = 0
    except (StateConflict, sqlite3.Error, OSError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        return 1
    print(json.dumps(summary, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
