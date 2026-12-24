#!/usr/bin/env python3
"""Sweep completed ``todo_finish`` bundles left under driver state directories.

DRY RUN BY DEFAULT. Without ``--apply`` this tool only classifies and reports;
nothing is unlinked. ``--apply`` removes ONLY bundles whose exact path is
``<home>/dsh-drivers/<driver>/todo/finish/<attempt_id>/<attempt_id>.bundle``
and whose classification is ``eligible`` under the shared rules in
``core/todo_bundle_cleanup.py`` (attempt settled ``candidate``, git-sha1
artifact equal to the bundle's single head, present platform custody for the
attempt's project, no symlink in any path component, regular file). Any other
category - not-candidate, owner-mismatch, artifact-mismatch, not-in-custody,
legacy, no-row, released, malformed, unreadable or unsafe - is kept.
``candidate.json`` and anything outside that exact shape are never touched.

Examples::

    python tools/sweep_todo_bundles.py --home ~/.AItelier
    python tools/sweep_todo_bundles.py --home ~/.AItelier --driver dsh-abc
    python tools/sweep_todo_bundles.py --home ~/.AItelier --state-db /path/state.sqlite --apply

The State database defaults to ``--state-db``, else ``$DPE_DB_PATH``, else
``<home>/aitelier.db``; it is opened read-only (``mode=ro`` + query_only).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import todo_bundle_cleanup as cleanup  # noqa: E402

CATEGORIES = (cleanup.ELIGIBLE, *cleanup.KEPT_CATEGORIES)


def _lstat(path: Path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_real_dir(path: Path) -> bool:
    info = _lstat(path)
    return info is not None and stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _scan_home(home: Path, drivers_filter: set[str] | None) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return (candidate (driver, attempt) pairs, pre-classified unsafe path details)."""
    candidates: list[tuple[str, str]] = []
    unsafe: list[tuple[str, str]] = []
    home_info = _lstat(home)
    if home_info is None:
        return candidates, unsafe
    if stat.S_ISLNK(home_info.st_mode) or not stat.S_ISDIR(home_info.st_mode):
        unsafe.append((str(home), "home/root is a symlink or not a directory"))
        return candidates, unsafe
    root = home / cleanup.DRIVERS_DIRNAME
    if _lstat(root) is None:
        return candidates, unsafe
    if not _is_real_dir(root):
        unsafe.append((str(root), "dsh-drivers is a symlink or not a directory"))
        return candidates, unsafe
    try:
        driver_entries = sorted(os.scandir(root), key=lambda entry: entry.name)
    except OSError:
        return candidates, unsafe
    for driver_entry in driver_entries:
        driver = driver_entry.name
        if not cleanup.safe_component(driver):
            continue
        if drivers_filter is not None and driver not in drivers_filter:
            continue
        driver_dir = Path(driver_entry.path)
        info = _lstat(driver_dir)
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode):
            unsafe.append((str(driver_dir), "driver directory is a symlink"))
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        todo_dir = driver_dir / "todo"
        if _lstat(todo_dir) is None:
            continue
        if not _is_real_dir(todo_dir):
            unsafe.append((str(todo_dir), "todo is a symlink or not a directory"))
            continue
        finish_dir = todo_dir / "finish"
        if _lstat(finish_dir) is None:
            continue
        if not _is_real_dir(finish_dir):
            unsafe.append((str(finish_dir), "finish is a symlink or not a directory"))
            continue
        try:
            attempt_entries = sorted(os.scandir(finish_dir), key=lambda entry: entry.name)
        except OSError:
            continue
        for attempt_entry in attempt_entries:
            attempt = attempt_entry.name
            if not cleanup.safe_component(attempt):
                continue
            attempt_dir = Path(attempt_entry.path)
            info = _lstat(attempt_dir)
            if info is None:
                continue
            if stat.S_ISLNK(info.st_mode):
                unsafe.append((str(attempt_dir / f"{attempt}{cleanup.BUNDLE_SUFFIX}"),
                               "attempt directory is a symlink"))
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            bundle = attempt_dir / f"{attempt}{cleanup.BUNDLE_SUFFIX}"
            if _lstat(bundle) is None:
                continue
            candidates.append((driver, attempt))
    return candidates, unsafe


def _open_readonly(db_path: Path) -> sqlite3.Connection | None:
    try:
        resolved = str(db_path.resolve())
        conn = sqlite3.connect(f"file:{quote(resolved)}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def _state_db_for(home: Path, override: str | None) -> Path:
    if override:
        return Path(override)
    env = (os.environ.get("DPE_DB_PATH") or "").strip()
    if env:
        return Path(env)
    return home / "aitelier.db"


def sweep(homes: list[str], *, state_db: str | None = None, drivers: list[str] | None = None,
          apply: bool = False) -> dict:
    drivers_filter = set(drivers) if drivers else None
    categories = {category: {"count": 0, "bytes": 0} for category in CATEGORIES}
    entries: list[dict] = []
    scanned = 0
    total_bytes = 0
    deleted = 0
    deleted_bytes = 0
    for raw_home in homes:
        home = Path(raw_home)
        candidates, unsafe = _scan_home(home, drivers_filter)
        db_path = _state_db_for(home, state_db)
        unsafe_set = {(path, detail) for path, detail in unsafe}
        for detail_path, detail in sorted(unsafe_set):
            entry = {"category": cleanup.UNSAFE, "path": detail_path, "bytes": 0,
                     "detail": detail, "home": str(home)}
            entries.append(entry)
            categories[cleanup.UNSAFE]["count"] += 1
            scanned += 1
        for driver, attempt in candidates:
            conn = _open_readonly(db_path) if db_path.is_file() else None
            try:
                result = cleanup.classify_finish_bundle(conn, home=str(home),
                                                        driver_id=driver, attempt_id=attempt)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
            row = result.as_dict()
            if apply and result.category == cleanup.ELIGIBLE:
                try:
                    cleanup.unlink_eligible(result)
                    row = result.as_dict()
                except OSError as exc:
                    result.unlink_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                    row = result.as_dict()
                    row["category"] = result.category
            entries.append(row)
            categories.setdefault(result.category, {"count": 0, "bytes": 0})
            categories[result.category]["count"] += 1
            categories[result.category]["bytes"] += int(result.bytes or 0)
            scanned += 1
            total_bytes += int(result.bytes or 0)
            if result.deleted:
                deleted += 1
                deleted_bytes += int(result.bytes or 0)
    eligible = categories.get(cleanup.ELIGIBLE, {"count": 0, "bytes": 0})
    kept_count = sum(item["count"] for category, item in categories.items()
                     if category != cleanup.ELIGIBLE)
    kept_bytes = sum(item["bytes"] for category, item in categories.items()
                     if category != cleanup.ELIGIBLE)
    return {
        "applied": bool(apply),
        "dry_run": not bool(apply),
        "homes": [str(home) for home in homes],
        "drivers": sorted(drivers_filter) if drivers_filter else [],
        "state_dbs": {str(Path(home)): str(_state_db_for(Path(home), state_db)) for home in homes},
        "totals": {
            "files": scanned,
            "bytes": total_bytes,
            "eligible_count": eligible["count"],
            "eligible_bytes": eligible["bytes"],
            "kept_count": kept_count,
            "kept_bytes": kept_bytes,
            "deleted_count": deleted,
            "deleted_bytes": deleted_bytes,
        },
        "deleted": {"count": deleted, "bytes": deleted_bytes},
        "categories": {category: categories.get(category, {"count": 0, "bytes": 0})
                       for category in CATEGORIES},
        "entries": sorted(entries, key=lambda entry: entry.get("path", "")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify (and with --apply, remove) completed local todo_finish bundles. "
                    "Dry run by default; only eligible exact-shape regular files are ever unlinked.")
    parser.add_argument("--home", "--root", dest="homes", action="append", default=[],
                        help="AItelier home/root to sweep (repeatable; default: $AITELIER_HOME or ~/.AItelier)")
    parser.add_argument("--driver", dest="drivers", action="append", default=[],
                        help="limit to one driver id under dsh-drivers/ (repeatable)")
    parser.add_argument("--state-db", default=None,
                        help="State SQLite database (default: $DPE_DB_PATH or <home>/aitelier.db)")
    parser.add_argument("--apply", action="store_true",
                        help="actually unlink eligible bundles (default is dry-run: nothing is deleted)")
    args = parser.parse_args(argv)
    homes = args.homes
    if not homes:
        from core.datadir import aitelier_home
        homes = [str(aitelier_home())]
    report = sweep(homes, state_db=args.state_db, drivers=args.drivers, apply=args.apply)
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
