"""Fill core.token_usage with the calls made before the gateway recorded them itself.

Reads each pipeline workspace's trace.db and each driver's session logs (needs the `zstd`
command) and replaces the ledger's `backfill` rows, so it can be run again. Only calls older than
the first live row are taken, so run it after the backend that records is up. Not covered: calls
whose trace or session log is gone, and tools that called a model without tracing its usage.

    python3 scripts/backfill_token_usage.py [--dry-run]
"""
import argparse
import json
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import datadir, token_usage  # noqa: E402


def _trace(path):
    """(key, epoch seconds, prompt, completion, hit, covered) per traced call."""
    out = []
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        for at, payload in conn.execute("SELECT created_at, payload_json FROM skillflow_trace "
                                        "WHERE category='usage' AND event='token_usage'"):
            when = datetime.fromisoformat(at)
            when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
            u = json.loads(payload)
            hit, miss = u.get("cache_hit_tokens"), u.get("cache_miss_tokens")
            out.append((None, when.timestamp(), u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0,
                        hit or 0, (hit or 0) + (miss or 0)))
    return out


def _session(path):
    out = []
    # A log still being written can end in half a frame; the complete ones before it are read.
    with subprocess.Popen(["zstd", "-dcq", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        for line in p.stdout:
            if b'"inputTokens"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            data = event.get("data")
            u = data.get("usage") if isinstance(data, dict) else None
            if not isinstance(u, dict):
                continue
            message = data.get("message") or {}
            # model.mjs reports the uncached part as inputTokens, and no cacheReadTokens at all
            # when the provider said nothing about caching.
            hit = u.get("cacheReadTokens")
            prompt = (u.get("inputTokens") or 0) + (hit or 0)
            out.append((message.get("id") or f"{path}:{event.get('seq')}", event["time"] / 1000, prompt,
                        u.get("outputTokens") or 0, hit or 0, 0 if hit is None else prompt))
    return out


def _read(job):
    kind, path = job
    try:
        return path, (_trace if kind == "trace" else _session)(path), None
    except Exception as e:  # noqa: BLE001 - reported by main
        return path, [], f"{type(e).__name__}: {e}"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the days, write nothing")
    args = parser.parse_args()
    cutoff = datetime.now(timezone.utc)
    if datadir.token_usage_db_path().exists():
        with closing(token_usage.connect()) as conn:
            live = conn.execute("SELECT MIN(first_at) FROM token_usage_daily WHERE source='live'").fetchone()[0]
        cutoff = datetime.fromisoformat(live) if live else cutoff
    home = datadir.aitelier_home()
    jobs = [("trace", p) for p in datadir.workspaces_dir().glob("*/trace.db")]
    jobs += [("session", p) for p in home.glob("dsh-drivers/*/home/sessions/*/*/session.v4.jsonl.zstd")]
    days, seen = defaultdict(lambda: [None, 0, 0, 0, 0, 0]), set()
    with ProcessPoolExecutor(8) as pool:
        for path, calls, error in pool.map(_read, jobs, chunksize=8):
            if error:
                print(f"skipped {path}: {error}", file=sys.stderr)
            for key, at, *figures in calls:
                if at >= cutoff.timestamp() or key in seen:
                    continue
                if key is not None:     # a message copied into a later session counts once
                    seen.add(key)
                when = datetime.fromtimestamp(at, timezone.utc)
                row = days[token_usage.owner_day(when).isoformat()]
                row[0] = min(row[0] or when.isoformat(), when.isoformat())
                row[1] += 1
                for i, n in enumerate(figures):
                    row[i + 2] += n
    for day in sorted(days):
        print(day, *days[day][1:])
    if not args.dry_run:
        with closing(token_usage.connect()) as conn, conn:
            conn.execute("DELETE FROM token_usage_daily WHERE source='backfill'")
            conn.executemany("INSERT INTO token_usage_daily VALUES (?,'backfill',?,?,?,?,?,?)",
                             [(day, *row) for day, row in days.items()])


if __name__ == "__main__":
    main()
